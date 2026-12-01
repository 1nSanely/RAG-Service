import json
import sqlite3

from pydantic import BaseModel, ConfigDict, Field

from .models import SearchRequest
from .storage import Store, json_text, now


class ConversationNotFound(LookupError):
    pass


class ConversationConflict(ValueError):
    pass


class ConversationTitle(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=120)


class ConversationCreate(ConversationTitle):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    knowledge_base_id: str = Field(default="default", min_length=1, max_length=100)


class ConversationStore:
    def __init__(self, store: Store):
        self.store = store

    def owned(self, db, user_id: str, conversation_id: str):
        row = db.execute("""
            SELECT id,knowledge_base_id,title,created_at,updated_at FROM conversations
            WHERE user_id=? AND id=?
        """, (user_id, conversation_id)).fetchone()
        if not row:
            raise ConversationNotFound("对话不存在或已删除")
        return row

    def list(self, user_id: str, kb: str) -> dict:
        with self.store.connect() as db:
            rows = db.execute("""
                SELECT c.id,c.knowledge_base_id,c.title,c.updated_at,
                       (SELECT COUNT(*) FROM conversation_turns t WHERE t.conversation_id=c.id) AS turn_count
                FROM conversations c WHERE c.user_id=? AND c.knowledge_base_id=?
                ORDER BY c.updated_at DESC,c.id LIMIT 20
            """, (user_id, kb)).fetchall()
        return {"items": [dict(row) for row in rows]}

    def create(self, user_id: str, payload: ConversationCreate) -> dict:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.store.require_knowledge_base(payload.knowledge_base_id, db)
            timestamp = now()
            db.execute("""
                INSERT INTO conversations(id,user_id,knowledge_base_id,title,created_at,updated_at)
                VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING
            """, (payload.id, user_id, payload.knowledge_base_id, payload.title, timestamp, timestamp))
            row = self.owned(db, user_id, payload.id)
            if row["knowledge_base_id"] != payload.knowledge_base_id:
                raise ConversationConflict("该对话属于其他知识库")
            return dict(row)

    def get(self, user_id: str, conversation_id: str) -> dict:
        with self.store.connect() as db:
            db.execute("BEGIN")
            conversation = dict(self.owned(db, user_id, conversation_id))
            rows = db.execute("""
                SELECT id,request,status,result,error,elapsed_seconds FROM conversation_turns
                WHERE conversation_id=? ORDER BY created_at DESC,id DESC LIMIT 20
            """, (conversation_id,)).fetchall()
        conversation["turns"] = [
            {**dict(row), "request": json.loads(row["request"]), "result": json.loads(row["result"]) if row["result"] else None}
            for row in reversed(rows)
        ]
        return conversation

    def rename(self, user_id: str, conversation_id: str, title: str) -> dict:
        with self.store.connect() as db:
            if not db.execute("UPDATE conversations SET title=?,updated_at=? WHERE user_id=? AND id=?",
                              (title, now(), user_id, conversation_id)).rowcount:
                raise ConversationNotFound("对话不存在或已删除")
            return dict(self.owned(db, user_id, conversation_id))

    def delete(self, user_id: str, conversation_id: str) -> None:
        with self.store.connect() as db:
            if not db.execute("DELETE FROM conversations WHERE user_id=? AND id=?",
                              (user_id, conversation_id)).rowcount:
                raise ConversationNotFound("对话不存在或已删除")

    def begin_turn(self, user_id: str, conversation_id: str, turn_id: str, request: SearchRequest, *,
                   instance_id: str) -> None:
        try:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                conversation = self.owned(db, user_id, conversation_id)
                if request.knowledge_base_id != conversation["knowledge_base_id"]:
                    raise ConversationConflict("本次检索的知识库与该对话不一致")
                self.store.require_knowledge_base(conversation["knowledge_base_id"], db)
                timestamp = now()
                db.execute("""
                    INSERT INTO conversation_turns(id,conversation_id,request,status,created_at,instance_id)
                    VALUES (?,?,?,'pending',?,?)
                """, (turn_id, conversation_id, request.model_dump_json(), timestamp, instance_id))
                db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (timestamp, conversation_id))
        except sqlite3.IntegrityError as exc:
            raise ConversationConflict("本次检索已提交，请刷新查看进度") from exc

    def finish_turn(self, conversation_id: str, turn_id: str, elapsed: float, *,
                    result: dict | None = None, error: str | None = None) -> None:
        status = "failed" if error else "complete"
        with self.store.connect() as db:
            db.execute("""
                UPDATE conversation_turns SET status=?,result=?,error=?,elapsed_seconds=?
                WHERE conversation_id=? AND id=? AND status='pending'
            """, (status, json_text(result) if result is not None else None, error,
                  elapsed, conversation_id, turn_id))

    def cancel_turn(self, user_id: str, conversation_id: str, turn_id: str) -> None:
        with self.store.connect() as db:
            db.execute("""
                UPDATE conversation_turns SET status='cancelled',error='已停止本次检索，可以重新提问。'
                WHERE conversation_id=? AND id=? AND status='pending'
                    AND EXISTS(SELECT 1 FROM conversations WHERE id=? AND user_id=?)
            """, (conversation_id, turn_id, conversation_id, user_id))
            self.owned(db, user_id, conversation_id)
