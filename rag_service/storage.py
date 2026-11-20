import json
import logging
import re
import shutil
import sqlite3
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .retrieval import INDEX_VERSION, bm25_query, index_text


logger = logging.getLogger(__name__)


def same_processing_config(previous: str, current: str, suffix: str) -> bool:
    if previous == current:
        return True
    # Historical signatures include every parser. Only this file's parser
    # version and the shared indexing/vision settings affect its output.
    try:
        old, new = json.loads(previous), json.loads(current)
    except (ValueError, TypeError):
        return False
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    old_parsers, new_parsers = old.pop("parser", {}), new.pop("parser", {})
    return (isinstance(old_parsers, dict) and isinstance(new_parsers, dict)
            and suffix in new_parsers and old_parsers.get(suffix) == new_parsers[suffix] and old == new)


class KnowledgeBaseConflict(ValueError):
    pass


class KnowledgeBaseNotFound(LookupError):
    pass


class DocumentConflict(ValueError):
    pass


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "rag.sqlite3"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL, username_key TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_sessions (
                    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS user_sessions_expiry ON user_sessions(expires_at);
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    knowledge_base_id TEXT NOT NULL, title TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS conversations_owner ON conversations(user_id, knowledge_base_id, updated_at);
                CREATE TABLE IF NOT EXISTS conversation_turns (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    request TEXT NOT NULL, status TEXT NOT NULL, result TEXT, error TEXT,
                    elapsed_seconds REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS conversation_turns_by_conversation ON conversation_turns(conversation_id, created_at);
                CREATE TABLE IF NOT EXISTS knowledge_bases (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, owner_id TEXT REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS cleanup_jobs (
                    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                    directories TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                    filename TEXT NOT NULL, active_run_id TEXT, created_at TEXT NOT NULL, owner_id TEXT REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS versions (
                    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
                    version INTEGER NOT NULL, sha256 TEXT NOT NULL,
                    source_asset_id TEXT NOT NULL, UNIQUE(document_id, version)
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE,
                    version_id TEXT NOT NULL REFERENCES versions(id),
                    signature TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL,
                    snapshot TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(version_id, signature)
                );
                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY, version_id TEXT NOT NULL REFERENCES versions(id),
                    parse_run_id TEXT REFERENCES runs(id), path TEXT NOT NULL,
                    filename TEXT NOT NULL, content_type TEXT NOT NULL, kind TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    id TEXT PRIMARY KEY, parse_run_id TEXT NOT NULL REFERENCES runs(id),
                    element_type TEXT NOT NULL, payload TEXT NOT NULL, vector TEXT NOT NULL,
                    embedding_fingerprint TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS versions_hash ON versions(sha256);
                CREATE INDEX IF NOT EXISTS runs_status ON runs(status);
                CREATE INDEX IF NOT EXISTS chunks_run ON chunks(parse_run_id);
                CREATE INDEX IF NOT EXISTS documents_knowledge_base ON documents(knowledge_base_id);
                CREATE TABLE IF NOT EXISTS search_metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunk_search_index (
                    id INTEGER PRIMARY KEY,
                    chunk_id TEXT NOT NULL UNIQUE REFERENCES chunks(id) ON DELETE CASCADE
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(tokens);
                CREATE TRIGGER IF NOT EXISTS chunk_search_index_delete AFTER DELETE ON chunk_search_index BEGIN
                    DELETE FROM chunks_fts WHERE rowid=old.id;
                END;
            """)
            db.execute("BEGIN IMMEDIATE")
            for table in ("knowledge_bases", "documents"):
                if not any(row["name"] == "owner_id" for row in db.execute(f"PRAGMA table_info({table})")):
                    db.execute(f"ALTER TABLE {table} ADD COLUMN owner_id TEXT REFERENCES users(id)")
            timestamp = now()
            db.execute("INSERT OR IGNORE INTO knowledge_bases(id,name,description,created_at,updated_at) VALUES (?,?,?,?,?)", (
                "default", "默认知识库", "用于首次体验和通用资料", timestamp, timestamp,
            ))
            # Upgrade existing data without changing document IDs or source references.
            db.execute("""
                INSERT OR IGNORE INTO knowledge_bases(id,name,description,created_at,updated_at)
                SELECT knowledge_base_id,knowledge_base_id,'',MIN(created_at),MAX(created_at)
                FROM documents GROUP BY knowledge_base_id
            """)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def register(self, temp_path: Path, filename: str, kb: str, document_id: str | None,
                 sha: str, signature: str, content_type: str, *, owner_id: str | None = None) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_knowledge_base(kb, db)
            if document_id:
                document = db.execute(
                    "SELECT * FROM documents WHERE id=? AND knowledge_base_id=?", (document_id, kb),
                ).fetchone()
                if not document:
                    raise LookupError("指定文档不存在或不属于该知识库")
                version = db.execute(
                    "SELECT * FROM versions WHERE document_id=? AND sha256=? ORDER BY version DESC LIMIT 1",
                    (document_id, sha),
                ).fetchone()
            else:
                version = db.execute(
                    """SELECT v.* FROM versions v JOIN documents d ON d.id=v.document_id
                       WHERE d.knowledge_base_id=? AND v.sha256=? ORDER BY v.version DESC LIMIT 1""",
                    (kb, sha),
                ).fetchone()
                if version:
                    document_id = version["document_id"]
            if version:
                runs = db.execute("SELECT id,status,signature FROM runs WHERE version_id=? ORDER BY created_at DESC",
                                  (version["id"],))
                suffix = Path(filename).suffix.lower()
                existing = next((r for r in runs if same_processing_config(r["signature"], signature, suffix)), None)
                if existing:
                    if existing["status"] == "failed":
                        db.execute(
                            "UPDATE runs SET status='accepted',stage='registered',error=NULL,updated_at=? WHERE id=?",
                            (now(), existing["id"]),
                        )
                    return {"parse_run_id": existing["id"], "deduplicated": True}
            if not document_id:
                document_id = new_id("doc")
                db.execute(
                    "INSERT INTO documents(id,knowledge_base_id,filename,created_at,owner_id) VALUES (?,?,?,?,?)",
                    (document_id, kb, filename, now(), owner_id),
                )
            if not version:
                number = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM versions WHERE document_id=?", (document_id,)).fetchone()[0]
                version_id = new_id("version")
                asset_id = new_id("asset")
                directory = self.data_dir / "originals" / document_id
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / f"{version_id}{Path(filename).suffix.lower()}"
                temp_path.replace(target)
                db.execute("INSERT INTO versions VALUES (?,?,?,?,?)", (version_id, document_id, number, sha, asset_id))
                db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?)", (
                    asset_id, version_id, None, str(target.relative_to(self.data_dir)), filename,
                    content_type, "original",
                ))
            else:
                version_id = version["id"]
            run_id = new_id("parse")
            timestamp = now()
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?)", (
                run_id, new_id("task"), version_id, signature, "accepted", "registered",
                None, None, timestamp, timestamp,
            ))
            return {"parse_run_id": run_id, "deduplicated": False}

    def recover(self) -> None:
        with self.connect() as db:
            jobs = [dict(row) for row in db.execute("SELECT * FROM cleanup_jobs")]
        for job in jobs:
            self._cleanup_job(job)
        with self.connect() as db:
            db.execute("UPDATE runs SET status='accepted',stage='registered' WHERE status='processing'")
            db.execute("""
                UPDATE conversation_turns SET status='failed',error='服务重启中断了本次检索，可以重试。'
                WHERE status='pending'
            """)
        # Called only after the service owns the data-directory process lock.
        self.ensure_search_index()

    @staticmethod
    def _index_chunk(db, chunk_id: str, text: str) -> None:
        cursor = db.execute("INSERT INTO chunk_search_index(chunk_id) VALUES (?)", (chunk_id,))
        db.execute("INSERT INTO chunks_fts(rowid,tokens) VALUES (?,?)", (cursor.lastrowid, index_text(text)))

    def ensure_search_index(self) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            expected = {row[0] for row in db.execute("""
                SELECT c.id FROM chunks c JOIN documents d ON d.active_run_id=c.parse_run_id
                JOIN runs r ON r.id=c.parse_run_id WHERE r.status='indexed'
            """)}
            mappings = db.execute("SELECT id,chunk_id FROM chunk_search_index").fetchall()
            indexed = {row["chunk_id"] for row in mappings}
            fts_ids = {row[0] for row in db.execute("SELECT rowid FROM chunks_fts")}
            version = db.execute("SELECT value FROM search_metadata WHERE key='tokenizer_version'").fetchone()
            if version and version[0] == INDEX_VERSION and expected == indexed and fts_ids == {row["id"] for row in mappings}:
                return
            db.execute("DELETE FROM chunk_search_index")
            db.execute("DELETE FROM chunks_fts")
            for row in db.execute("""
                SELECT c.id,json_extract(c.payload,'$.search_text') AS search_text
                FROM chunks c JOIN documents d ON d.active_run_id=c.parse_run_id
                JOIN runs r ON r.id=c.parse_run_id WHERE r.status='indexed' ORDER BY c.id
            """).fetchall():
                self._index_chunk(db, row["id"], row["search_text"])
            db.execute("INSERT OR REPLACE INTO search_metadata VALUES ('tokenizer_version',?)", (INDEX_VERSION,))

    def claim_next(self) -> dict | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM runs WHERE status='accepted' ORDER BY created_at LIMIT 1").fetchone()
            if not row:
                return None
            db.execute("UPDATE runs SET status='processing',updated_at=? WHERE id=?", (now(), row["id"]))
            return self.get_run(row["id"], db)

    def get_run(self, run_id: str, db=None) -> dict | None:
        if db is None:
            with self.connect() as connection:
                return self.get_run(run_id, connection)
        row = db.execute("""
            SELECT r.*,v.document_id,v.version AS document_version,v.source_asset_id,v.sha256,
                   d.knowledge_base_id,d.filename,d.active_run_id
            FROM runs r JOIN versions v ON v.id=r.version_id JOIN documents d ON d.id=v.document_id
            WHERE r.id=?
        """, (run_id,)).fetchone()
        return dict(row) if row else None

    def find_run(self, document_id: str, task_id: str | None = None, version: int | None = None) -> dict | None:
        with self.connect() as db:
            filters = ["v.document_id=?"]
            parameters: list = [document_id]
            if task_id:
                filters.append("r.task_id=?")
                parameters.append(task_id)
            if version is not None:
                filters.append("v.version=?")
                parameters.append(version)
            row = db.execute(
                "SELECT r.id FROM runs r JOIN versions v ON v.id=r.version_id WHERE " +
                " AND ".join(filters) + " ORDER BY r.created_at DESC LIMIT 1", parameters,
            ).fetchone()
            return self.get_run(row["id"], db) if row else None

    def asset(self, asset_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
            return dict(row) if row else None

    def cache_office_preview(self, run_id: str, preview_updates: dict, images: list[tuple[str, Path]]) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT version_id FROM runs WHERE id=? AND status='indexed'", (run_id,)).fetchone()
            if run is None:
                return False
            directory = self._managed_directory(str(Path("derived") / run_id))
            directory.mkdir(parents=True, exist_ok=True)
            for asset_id, staged in images:
                path = directory / staged.name
                staged.replace(path)
                db.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?)", (
                    asset_id, run["version_id"], run_id, str(path.relative_to(self.data_dir)),
                    path.name, "image/png", "preview_image",
                ))
            if "word_preview" in preview_updates:
                db.execute("UPDATE runs SET snapshot=json_set(snapshot, '$.word_preview', json(?)) WHERE id=?",
                           (json_text(preview_updates["word_preview"]), run_id))
            else:
                db.execute("UPDATE runs SET snapshot=json_patch(snapshot, ?) WHERE id=?",
                           (json_text(preview_updates), run_id))
            return True

    def stage(self, run_id: str, stage: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE runs SET stage=?,updated_at=? WHERE id=?", (stage, now(), run_id))

    def fail(self, run_id: str, error: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE runs SET status='failed',error=?,updated_at=? WHERE id=?", (error, now(), run_id))

    def publish(self, run: dict, snapshot: dict, assets: list[dict], chunks: list, vectors: list, fingerprint: str) -> None:
        types = {element["id"]: element["type"] for element in snapshot["elements"]}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM chunks WHERE parse_run_id=?", (run["id"],))
            for asset in assets:
                db.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?)", (
                    asset["id"], run["version_id"], run["id"], asset["path"], asset["filename"], asset["content_type"], asset["kind"],
                ))
            for chunk, vector in zip(chunks, vectors, strict=True):
                db.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?)", (
                    chunk.id, run["id"], types[chunk.element_ids[0]], json_text(chunk.model_dump()),
                    json_text(vector), fingerprint,
                ))
            db.execute("UPDATE runs SET status='indexed',stage='complete',snapshot=?,error=NULL,updated_at=? WHERE id=?", (
                json_text(snapshot), now(), run["id"],
            ))
            # Publishing an older version must not displace a newer version
            # which has already become active.
            active = db.execute("""
                SELECT v.version FROM documents d JOIN runs r ON r.id=d.active_run_id
                JOIN versions v ON v.id=r.version_id WHERE d.id=?
            """, (run["document_id"],)).fetchone()
            if active is None or active["version"] <= run["document_version"]:
                db.execute("""
                    DELETE FROM chunk_search_index WHERE chunk_id IN (
                        SELECT c.id FROM chunks c JOIN documents d ON d.active_run_id=c.parse_run_id WHERE d.id=?
                    )
                """, (run["document_id"],))
                db.execute("UPDATE documents SET active_run_id=? WHERE id=?", (run["id"], run["document_id"]))
                for chunk in chunks:
                    self._index_chunk(db, chunk.id, chunk.search_text)

    @staticmethod
    def _search_filters(kb: str, document_ids: list[str], types: list[str]) -> tuple[str, list]:
        filters = ["d.knowledge_base_id=?", "r.status='indexed'"]
        parameters: list = [kb]
        if document_ids:
            filters.append("d.id IN (" + ",".join("?" for _ in document_ids) + ")")
            parameters.extend(document_ids)
        if types:
            filters.append("c.element_type IN (" + ",".join("?" for _ in types) + ")")
            parameters.extend(types)
        return " AND ".join(filters), parameters

    def candidates(self, kb: str, document_ids: list[str], types: list[str], db=None) -> list[dict]:
        if db is None:
            with self.connect() as connection:
                return self.candidates(kb, document_ids, types, connection)
        self.require_knowledge_base(kb, db)
        filters, parameters = self._search_filters(kb, document_ids, types)
        rows = db.execute("""
            SELECT c.*,d.id AS document_id,a.filename,v.source_asset_id
            FROM documents d JOIN runs r ON r.id=d.active_run_id
            JOIN versions v ON v.id=r.version_id JOIN assets a ON a.id=v.source_asset_id
            JOIN chunks c ON c.parse_run_id=r.id
            WHERE """ + filters, parameters).fetchall()
        return [dict(row) for row in rows]

    def bm25_candidates(self, query: str, kb: str, document_ids: list[str], types: list[str], limit: int, db=None) -> list[dict]:
        if db is None:
            with self.connect() as connection:
                return self.bm25_candidates(query, kb, document_ids, types, limit, connection)
        self.require_knowledge_base(kb, db)
        match = bm25_query(query)
        if not match:
            return []
        filters, parameters = self._search_filters(kb, document_ids, types)
        rows = db.execute("""
            SELECT c.id,c.parse_run_id,c.element_type,c.payload,c.embedding_fingerprint,
                   d.id AS document_id,a.filename,v.source_asset_id,bm25(chunks_fts) AS bm25_raw
            FROM chunks_fts JOIN chunk_search_index m ON m.id=chunks_fts.rowid
            JOIN chunks c ON c.id=m.chunk_id JOIN runs r ON r.id=c.parse_run_id
            JOIN documents d ON d.active_run_id=r.id
            JOIN versions v ON v.id=r.version_id JOIN assets a ON a.id=v.source_asset_id
            WHERE chunks_fts MATCH ? AND """ + filters + " ORDER BY bm25_raw ASC,c.id ASC LIMIT ?", [match, *parameters, limit]).fetchall()
        return [dict(row) for row in rows]

    def retrieval_candidates(self, query: str, kb: str, document_ids: list[str], types: list[str], method: str, limit: int) -> tuple[list[dict], list[dict]]:
        # The two routes must see the same published versions. Release the read
        # transaction before making a potentially slow embedding API request.
        with self.connect() as db:
            db.execute("BEGIN")
            self.require_knowledge_base(kb, db)
            vector = self.candidates(kb, document_ids, types, db) if method != "bm25" else []
            lexical = self.bm25_candidates(query, kb, document_ids, types, limit, db) if method != "vector" else []
            return vector, lexical

    def list_documents(self, kb: str, limit: int, offset: int, query: str = "") -> dict:
        keywords = unicodedata.normalize("NFKC", query).casefold().split()

        def filename_matches(filename: str) -> bool:
            name = unicodedata.normalize("NFKC", filename).casefold()
            return all(keyword in name for keyword in keywords)

        latest_documents = """
            FROM documents d
            JOIN runs r ON r.id=(
                SELECT candidate.id FROM runs candidate
                JOIN versions candidate_version ON candidate_version.id=candidate.version_id
                WHERE candidate_version.document_id=d.id ORDER BY candidate.created_at DESC LIMIT 1
            )
            JOIN versions v ON v.id=r.version_id JOIN assets a ON a.id=v.source_asset_id
        """
        condition = "WHERE d.knowledge_base_id=?"
        with self.connect() as db:
            db.execute("BEGIN")
            self.require_knowledge_base(kb, db)
            if keywords:
                db.create_function("filename_matches", 1, filename_matches, deterministic=True)
                condition += " AND filename_matches(a.filename)"
            rows = db.execute("""
                SELECT d.id AS document_id,d.knowledge_base_id,d.created_at,d.active_run_id,d.owner_id,
                       a.filename,r.id AS parse_run_id,r.task_id,r.status,r.stage,r.error,r.updated_at,
                       v.version AS document_version,v.source_asset_id,
                       active.task_id AS active_task_id,active_version.version AS active_version,
                       json_extract(r.snapshot,'$.counts') AS counts,
                       json_extract(r.snapshot,'$.outputs') AS outputs
            """ + latest_documents + """
                LEFT JOIN runs active ON active.id=d.active_run_id
                LEFT JOIN versions active_version ON active_version.id=active.version_id
            """ + condition + " ORDER BY r.updated_at DESC,d.id LIMIT ? OFFSET ?", (kb, limit, offset)).fetchall()
            summary = db.execute("""
                SELECT COUNT(*) AS documents,
                       SUM(CASE WHEN d.active_run_id IS NOT NULL THEN 1 ELSE 0 END) AS indexed,
                       SUM(CASE WHEN latest.status IN ('accepted','processing') THEN 1 ELSE 0 END) AS processing,
                       (SELECT COUNT(*) FROM chunks c JOIN documents source ON source.active_run_id=c.parse_run_id
                        WHERE source.knowledge_base_id=?) AS chunks
                FROM documents d LEFT JOIN runs latest ON latest.id=(
                    SELECT candidate.id FROM runs candidate
                    JOIN versions candidate_version ON candidate_version.id=candidate.version_id
                    WHERE candidate_version.document_id=d.id ORDER BY candidate.created_at DESC LIMIT 1
                ) WHERE d.knowledge_base_id=?
            """, (kb, kb)).fetchone()
            total = summary["documents"]
            if keywords:
                total = db.execute("SELECT COUNT(*) " + latest_documents + condition, (kb,)).fetchone()[0]
            items = []
            for row in rows:
                item = dict(row)
                item["counts"] = json.loads(item["counts"] or "{}")
                item["outputs"] = json.loads(item["outputs"] or "{}")
                item["source_uri"] = f"/v1/assets/{item.pop('source_asset_id')}"
                item["status_url"] = f"/v1/documents/{item['document_id']}?task_id={item['task_id']}"
                item["is_active"] = item["active_run_id"] == item["parse_run_id"]
                items.append(item)
            return {"total": total, "limit": limit, "offset": offset, "items": items,
                    "summary": {key: summary[key] or 0 for key in summary.keys()}}

    def require_knowledge_base(self, kb: str, db=None) -> dict:
        if db is None:
            with self.connect() as connection:
                return self.require_knowledge_base(kb, connection)
        row = db.execute("SELECT * FROM knowledge_bases WHERE id=?", (kb,)).fetchone()
        if not row:
            raise KnowledgeBaseNotFound("知识库不存在，请先创建或从列表中选择知识库")
        return dict(row)

    def list_knowledge_bases(self) -> dict:
        with self.connect() as db:
            rows = db.execute("""
                SELECT k.*,
                    (SELECT COUNT(*) FROM documents d WHERE d.knowledge_base_id=k.id) AS document_count,
                    (SELECT COUNT(*) FROM documents d WHERE d.knowledge_base_id=k.id AND d.active_run_id IS NOT NULL) AS indexed_count,
                    (SELECT COUNT(*) FROM runs r JOIN versions v ON v.id=r.version_id
                     JOIN documents d ON d.id=v.document_id
                     WHERE d.knowledge_base_id=k.id AND r.status IN ('accepted','processing')) AS processing_count,
                    (SELECT COUNT(*) FROM chunks c JOIN documents d ON d.active_run_id=c.parse_run_id
                     WHERE d.knowledge_base_id=k.id) AS chunk_count
                FROM knowledge_bases k ORDER BY (k.id='default') DESC,k.created_at,k.id
            """).fetchall()
        items = [{**dict(row), "is_default": row["id"] == "default"} for row in rows]
        return {"total": len(items), "items": items}

    def knowledge_base(self, kb: str) -> dict:
        for item in self.list_knowledge_bases()["items"]:
            if item["id"] == kb:
                return item
        raise KnowledgeBaseNotFound("知识库不存在")

    def create_knowledge_base(self, name: str, description: str, kb: str | None = None, *, owner_id: str | None = None) -> dict:
        kb = kb or new_id("kb")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM knowledge_bases WHERE id=?", (kb,)).fetchone():
                raise KnowledgeBaseConflict("知识库标识已存在")
            timestamp = now()
            db.execute("INSERT INTO knowledge_bases(id,name,description,created_at,updated_at,owner_id) VALUES (?,?,?,?,?,?)",
                       (kb, name, description, timestamp, timestamp, owner_id))
        return self.knowledge_base(kb)

    def update_knowledge_base(self, kb: str, values: dict) -> dict:
        values = {key: value for key, value in values.items() if key in {"name", "description"} and value is not None}
        if not values:
            raise ValueError("请填写要修改的名称或说明")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_knowledge_base(kb, db)
            assignments = ",".join(key + "=?" for key in values)
            db.execute(f"UPDATE knowledge_bases SET {assignments},updated_at=? WHERE id=?", [*values.values(), now(), kb])
        return self.knowledge_base(kb)

    def _managed_directory(self, relative: str) -> Path:
        parts = Path(relative.replace("\\", "/")).parts
        if len(parts) != 2 or parts[0] not in {"originals", "derived"}:
            raise ValueError("清理路径不属于文档资产目录")
        prefix = "doc" if parts[0] == "originals" else "parse"
        if not re.fullmatch(prefix + r"_[0-9a-f]{32}", parts[1]):
            raise ValueError("清理目录标识无效")
        root = (self.data_dir / parts[0]).resolve()
        target = (root / parts[1]).resolve()
        if root.parent != self.data_dir or target.parent != root or target.name != parts[1]:
            raise ValueError("资产目录解析后超出指定范围")
        return target

    def _cleanup_job(self, job: dict) -> bool:
        try:
            # Validate the entire job before deleting any directory, including on Windows.
            targets = [self._managed_directory(item) for item in json.loads(job["directories"])]
            for target in targets:
                if target.exists():
                    shutil.rmtree(target)
            with self.connect() as db:
                db.execute("DELETE FROM cleanup_jobs WHERE id=?", (job["id"],))
            return True
        except (OSError, ValueError):
            logger.exception("Document asset cleanup pending: %s", job["id"])
            return False

    def delete_document(self, document_id: str, kb: str, confirmation: str) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_knowledge_base(kb, db)
            document = db.execute("SELECT * FROM documents WHERE id=? AND knowledge_base_id=?", (document_id, kb)).fetchone()
            if not document:
                raise LookupError("文档不存在或不属于指定知识库")
            if confirmation != document_id:
                raise ValueError("删除确认标识与文档不一致")
            version_query = "SELECT id FROM versions WHERE document_id=?"
            runs = db.execute(f"SELECT id,status FROM runs WHERE version_id IN ({version_query})", (document_id,)).fetchall()
            if any(row["status"] in {"accepted", "processing"} for row in runs):
                raise DocumentConflict("文档还有排队或处理中的任务，请等待完成后再删除")
            version_count = db.execute("SELECT COUNT(*) FROM versions WHERE document_id=?", (document_id,)).fetchone()[0]
            chunk_count = db.execute(f"SELECT COUNT(*) FROM chunks WHERE parse_run_id IN (SELECT id FROM runs WHERE version_id IN ({version_query}))", (document_id,)).fetchone()[0]
            directories = [str(Path("originals") / document_id)] + [str(Path("derived") / row["id"]) for row in runs]
            # Validate every resolved target before committing the deletion or touching files.
            for directory in directories:
                self._managed_directory(directory)
            job = {"id": new_id("cleanup"), "knowledge_base_id": kb, "directories": json_text(directories)}
            db.execute("INSERT INTO cleanup_jobs VALUES (?,?,?,?)", (job["id"], kb, job["directories"], now()))
            db.execute(f"DELETE FROM chunks WHERE parse_run_id IN (SELECT id FROM runs WHERE version_id IN ({version_query}))", (document_id,))
            db.execute(f"DELETE FROM assets WHERE version_id IN ({version_query})", (document_id,))
            db.execute(f"DELETE FROM runs WHERE version_id IN ({version_query})", (document_id,))
            db.execute("DELETE FROM versions WHERE document_id=?", (document_id,))
            db.execute("DELETE FROM documents WHERE id=?", (document_id,))
        complete = self._cleanup_job(job)
        return {"document_id": document_id, "knowledge_base_id": kb, "status": "deleted",
                "deleted_versions": version_count, "deleted_parse_runs": len(runs),
                "deleted_chunks": chunk_count, "cleanup_pending": not complete}

    def delete_knowledge_base(self, kb: str, confirmation: str) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_knowledge_base(kb, db)
            if kb == "default":
                raise KnowledgeBaseConflict("默认知识库不能删除，可编辑名称和说明")
            if confirmation != kb:
                raise ValueError("删除确认标识与知识库不一致")
            active = db.execute("""
                SELECT COUNT(*) FROM runs r JOIN versions v ON v.id=r.version_id
                JOIN documents d ON d.id=v.document_id
                WHERE d.knowledge_base_id=? AND r.status IN ('accepted','processing')
            """, (kb,)).fetchone()[0]
            if active:
                raise KnowledgeBaseConflict("知识库还有排队或处理中的任务，请等待完成后再删除")
            documents = [row[0] for row in db.execute("SELECT id FROM documents WHERE knowledge_base_id=?", (kb,))]
            runs = [row[0] for row in db.execute("""
                SELECT r.id FROM runs r JOIN versions v ON v.id=r.version_id
                JOIN documents d ON d.id=v.document_id WHERE d.knowledge_base_id=?
            """, (kb,))]
            directories = [str(Path("originals") / item) for item in documents] + [str(Path("derived") / item) for item in runs]
            for directory in directories:
                self._managed_directory(directory)
            job = {"id": new_id("cleanup"), "knowledge_base_id": kb, "directories": json_text(directories)}
            db.execute("INSERT INTO cleanup_jobs VALUES (?,?,?,?)", (job["id"], kb, job["directories"], now()))
            version_query = "SELECT v.id FROM versions v JOIN documents d ON d.id=v.document_id WHERE d.knowledge_base_id=?"
            db.execute(f"DELETE FROM chunks WHERE parse_run_id IN (SELECT id FROM runs WHERE version_id IN ({version_query}))", (kb,))
            db.execute(f"DELETE FROM assets WHERE version_id IN ({version_query})", (kb,))
            db.execute(f"DELETE FROM runs WHERE version_id IN ({version_query})", (kb,))
            db.execute("DELETE FROM versions WHERE document_id IN (SELECT id FROM documents WHERE knowledge_base_id=?)", (kb,))
            db.execute("DELETE FROM documents WHERE knowledge_base_id=?", (kb,))
            db.execute("DELETE FROM knowledge_bases WHERE id=?", (kb,))
        # The persistent cleanup job survives interruption after the database commit.
        complete = self._cleanup_job(job)
        return {"id": kb, "status": "deleted", "deleted_documents": len(documents), "cleanup_pending": not complete}
