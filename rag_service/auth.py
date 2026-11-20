import hashlib
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyCookie, APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field

from .config import Settings
from .storage import Store, new_id, now


SESSION_COOKIE = "rag_session"
SESSION_AGE = 7 * 24 * 60 * 60
PASSWORD_ITERATIONS = 600_000
NO_STORE = {"Cache-Control": "private, no-store"}
key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
session_cookie = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=64)
    password: str = Field(max_length=128, repr=False)


@dataclass(frozen=True)
class Principal:
    user: dict | None

    @property
    def user_id(self) -> str:
        if not self.user:
            raise HTTPException(401, "请先登录账号")
        return self.user["id"]


def check_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "请从同一站点提交此操作")


def password_bytes(password: str) -> bytes:
    if not 8 <= len(password) <= 128:
        raise ValueError("密码长度应为 8 到 128 个字符")
    try:
        return password.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError("密码包含无效字符") from exc


def password_hash(password: bytes, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password, salt, PASSWORD_ITERATIONS).hex()


def session_hash(token: str | None) -> str | None:
    if not token or len(token) != 43 or not token.isascii():
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class AccountAuth:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self.attempts: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self.attempts_lock = threading.Lock()

    def rate_limit(self, request: Request) -> None:
        peer = request.client.host if request.client else ""
        current = time.monotonic()
        with self.attempts_lock:
            while self.attempts and next(iter(self.attempts.values()))[0] <= current - 60:
                self.attempts.popitem(last=False)
            since, count = self.attempts.get(peer, (current, 0))
            if count >= 20:
                raise HTTPException(429, "操作过于频繁，请稍后再试", headers={"Retry-After": "60"})
            self.attempts[peer] = (since, count + 1)
            if len(self.attempts) > 4096:
                self.attempts.popitem(last=False)

    def session_user(self, token: str | None) -> dict | None:
        digest = session_hash(token)
        if not digest:
            return None
        with self.store.connect() as db:
            row = db.execute("""
                SELECT u.id,u.username FROM user_sessions s JOIN users u ON u.id=s.user_id
                WHERE s.token_hash=? AND s.expires_at>?
            """, (digest, int(time.time()))).fetchone()
        return dict(row) if row else None

    def key_valid(self, key: str | None) -> bool:
        return bool(self.settings.api_key and key and secrets.compare_digest(key.encode(), self.settings.api_key.encode()))

    def authorize(self, request: Request, response: Response, key: str | None = Depends(key_header),
                  token: str | None = Depends(session_cookie)) -> Principal:
        user = self.session_user(token) if self.settings.require_login else None
        expected_user = request.headers.get("X-Workspace-User")
        if expected_user is not None and (user is None or expected_user != user["id"]):
            raise HTTPException(401, "登录会话已更换，请刷新工作台")
        if user and request.method not in {"GET", "HEAD", "OPTIONS"}:
            check_origin(request)
        if self.settings.require_login or self.settings.api_key:
            response.headers.update(NO_STORE)
            if not user and not self.key_valid(key):
                message = "请先登录" if self.settings.require_login else "请提供有效的 X-API-Key"
                raise HTTPException(401, message)
        return Principal(user)

    def authorize_key(self, request: Request, response: Response, key: str | None = Depends(key_header)) -> Principal:
        return self.authorize(request, response, key, None)

    def start_session(self, db, user_id: str, previous_token: str | None) -> str:
        timestamp = int(time.time())
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM user_sessions WHERE expires_at<=? OR token_hash=?",
                   (timestamp, session_hash(previous_token)))
        db.execute("INSERT INTO user_sessions(token_hash,user_id,expires_at) VALUES (?,?,?)",
                   (session_hash(token), user_id, timestamp + SESSION_AGE))
        return token

    @staticmethod
    def signed_in(request: Request, user: dict, token: str, status: int = 200) -> JSONResponse:
        response = JSONResponse(user, status_code=status, headers=NO_STORE)
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_AGE, httponly=True,
                            secure=request.url.scheme == "https", samesite="lax", path="/v1")
        return response

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/v1/auth", tags=["账号"])

        @router.post("/register", status_code=201, summary="注册账号并登录")
        def register(payload: Credentials, request: Request, token: str | None = Depends(session_cookie)):
            check_origin(request)
            self.rate_limit(request)
            username = unicodedata.normalize("NFKC", payload.username.strip())
            if not 2 <= len(username) <= 32 or not all(c.isalnum() or c in "._-" for c in username):
                raise HTTPException(422, "用户名需为 2 到 32 个字符，可使用中文、字母、数字、点、下划线和连字符")
            try:
                password = password_bytes(payload.password)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            salt = secrets.token_bytes(16)
            digest = salt.hex() + ":" + password_hash(password, salt)
            user = {"id": new_id("user"), "username": username}
            try:
                with self.store.connect() as db:
                    db.execute("INSERT INTO users(id,username,username_key,password_hash,created_at) VALUES (?,?,?,?,?)",
                               (user["id"], username, username.casefold(), digest, now()))
                    new_token = self.start_session(db, user["id"], token)
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "该用户名已被使用") from exc
            return self.signed_in(request, user, new_token, 201)

        @router.post("/login", summary="登录账号")
        def login(payload: Credentials, request: Request, token: str | None = Depends(session_cookie)):
            check_origin(request)
            self.rate_limit(request)
            username_key = unicodedata.normalize("NFKC", payload.username.strip()).casefold()
            try:
                password = password_bytes(payload.password)
            except ValueError as exc:
                raise HTTPException(401, "用户名或密码错误") from exc
            with self.store.connect() as db:
                row = db.execute("SELECT id,username,password_hash FROM users WHERE username_key=?",
                                 (username_key,)).fetchone()
            salt, digest = row["password_hash"].split(":") if row else ("00" * 16, "00" * 32)
            matched = secrets.compare_digest(password_hash(password, bytes.fromhex(salt)), digest)
            if not matched or not row:
                raise HTTPException(401, "用户名或密码错误")
            user = {"id": row["id"], "username": row["username"]}
            with self.store.connect() as db:
                new_token = self.start_session(db, user["id"], token)
            return self.signed_in(request, user, new_token)

        @router.get("/me", summary="读取当前登录账号")
        def me(principal: Principal = Depends(self.authorize)):
            return {"id": principal.user_id, "username": principal.user["username"], "manage_all": True}

        @router.post("/logout", status_code=204, summary="退出当前会话")
        def logout(request: Request, token: str | None = Depends(session_cookie),
                   principal: Principal = Depends(self.authorize)):
            check_origin(request)
            _ = principal.user_id
            with self.store.connect() as db:
                db.execute("DELETE FROM user_sessions WHERE token_hash=?", (session_hash(token),))
            response = Response(status_code=204, headers=NO_STORE)
            response.delete_cookie(SESSION_COOKIE, path="/v1", secure=request.url.scheme == "https",
                                   httponly=True, samesite="lax")
            return response

        return router
