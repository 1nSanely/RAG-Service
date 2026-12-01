import json
import logging
import re
import shutil
import sqlite3
import unicodedata
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import count
from pathlib import Path

from .asset_storage import AssetStorage, AssetStorageUnavailable
from .config import Settings
from .image_diagnostics import image_diagnostic, restore_image_provenance, update_image_summary
from .models import Chunk
from .process_lock import ProcessLock
from .retrieval import INDEX_VERSION, bm25_query, index_text
from .search_cache import RunSearchCache
from .vector_index import MilvusIndex, VectorIndexUnavailable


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


class ImageRetryInProgress(DocumentConflict):
    pass


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class Store:
    def __init__(self, data_dir: Path, settings: Settings | None = None):
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files = AssetStorage(self.data_dir, settings)
        self.path = self.data_dir / "rag.sqlite3"
        cache_settings = settings or Settings()
        self.run_search_cache = RunSearchCache(cache_settings.snapshot_cache_max_runs,
                                               cache_settings.snapshot_cache_max_mb * 1024 * 1024)
        with ProcessLock(self.data_dir / ".schema.lock").held(timeout=60), self.connect() as db:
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
                    elapsed_seconds REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, instance_id TEXT
                );
                CREATE INDEX IF NOT EXISTS conversation_turns_by_conversation ON conversation_turns(conversation_id, created_at);
                CREATE TABLE IF NOT EXISTS knowledge_bases (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, owner_id TEXT REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS cleanup_jobs (
                    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                    directories TEXT NOT NULL, created_at TEXT NOT NULL, minio INTEGER NOT NULL DEFAULT 0,
                    milvus INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                    filename TEXT NOT NULL, active_run_id TEXT, created_at TEXT NOT NULL, owner_id TEXT REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS directory_sources (
                    knowledge_base_id TEXT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
                    source_key TEXT NOT NULL, relative_path TEXT NOT NULL,
                    document_id TEXT NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
                    missing_at TEXT, PRIMARY KEY(knowledge_base_id, source_key, relative_path)
                );
                CREATE TABLE IF NOT EXISTS versions (
                    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
                    version INTEGER NOT NULL, sha256 TEXT NOT NULL,
                    source_asset_id TEXT NOT NULL, UNIQUE(document_id, version)
                );
                CREATE TABLE IF NOT EXISTS pending_originals (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE,
                    version_id TEXT NOT NULL REFERENCES versions(id),
                    signature TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL,
                    snapshot TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT,
                    UNIQUE(version_id, signature)
                );
                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY, version_id TEXT NOT NULL REFERENCES versions(id),
                    parse_run_id TEXT REFERENCES runs(id), path TEXT NOT NULL,
                    filename TEXT NOT NULL, content_type TEXT NOT NULL, kind TEXT NOT NULL,
                    backend TEXT NOT NULL DEFAULT 'local'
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
                CREATE INDEX IF NOT EXISTS documents_active_run ON documents(active_run_id,knowledge_base_id);
                CREATE TABLE IF NOT EXISTS image_diagnostics (
                    id TEXT PRIMARY KEY,
                    knowledge_base_id TEXT NOT NULL,
                    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    parse_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    element_id TEXT NOT NULL, asset_id TEXT NOT NULL, status TEXT NOT NULL,
                    error_code TEXT, error_message TEXT, retryable INTEGER NOT NULL DEFAULT 0,
                    source_fact TEXT NOT NULL DEFAULT 'normal', display_supported INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL, UNIQUE(parse_run_id, element_id)
                );
                CREATE INDEX IF NOT EXISTS image_diagnostics_kb_status
                    ON image_diagnostics(knowledge_base_id, parse_run_id, status);
                CREATE INDEX IF NOT EXISTS image_diagnostics_doc_run ON image_diagnostics(document_id, parse_run_id);
                CREATE TABLE IF NOT EXISTS image_vector_cleanup (
                    chunk_id TEXT PRIMARY KEY, parse_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    collection TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS image_vector_cleanup_run ON image_vector_cleanup(parse_run_id);
                CREATE TABLE IF NOT EXISTS search_metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS vector_metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS vector_sync (
                    parse_run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
                    collection TEXT NOT NULL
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
            if not any(row["name"] == "instance_id" for row in db.execute("PRAGMA table_info(conversation_turns)")):
                db.execute("ALTER TABLE conversation_turns ADD COLUMN instance_id TEXT")
            db.execute("""
                CREATE INDEX IF NOT EXISTS pending_turns_by_instance
                ON conversation_turns(instance_id) WHERE status='pending'
            """)
            for table in ("knowledge_bases", "documents"):
                if not any(row["name"] == "owner_id" for row in db.execute(f"PRAGMA table_info({table})")):
                    db.execute(f"ALTER TABLE {table} ADD COLUMN owner_id TEXT REFERENCES users(id)")
            if not any(row["name"] == "backend" for row in db.execute("PRAGMA table_info(assets)")):
                db.execute("ALTER TABLE assets ADD COLUMN backend TEXT NOT NULL DEFAULT 'local'")
            if not any(row["name"] == "started_at" for row in db.execute("PRAGMA table_info(runs)")):
                db.execute("ALTER TABLE runs ADD COLUMN started_at TEXT")
            if not any(row["name"] == "minio" for row in db.execute("PRAGMA table_info(cleanup_jobs)")):
                db.execute("ALTER TABLE cleanup_jobs ADD COLUMN minio INTEGER NOT NULL DEFAULT 0")
            if not any(row["name"] == "milvus" for row in db.execute("PRAGMA table_info(cleanup_jobs)")):
                db.execute("ALTER TABLE cleanup_jobs ADD COLUMN milvus INTEGER NOT NULL DEFAULT 0")
            db.execute("INSERT OR IGNORE INTO vector_metadata VALUES ('dataset_id',?)", (new_id("rag"),))
            dataset_id = db.execute("SELECT value FROM vector_metadata WHERE key='dataset_id'").fetchone()[0]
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
        self.vectors = MilvusIndex(dataset_id, settings) if settings and settings.vector_backend == "milvus" else None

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
                 sha: str, signature: str, content_type: str, *, owner_id: str | None = None,
                 directory_source: tuple[str, str] | None = None) -> dict:
        args = (temp_path, filename, kb, document_id, sha, signature, content_type, owner_id, directory_source)
        registered = self._register(*args)
        if registered is not None:
            return registered

        asset_id = new_id("asset")
        lock = self._original_lock(asset_id)
        lock.acquire()
        try:
            with self.connect() as db:
                db.execute("INSERT INTO pending_originals VALUES (?)", (asset_id,))
            # Transfer before the metadata transaction. The object key belongs to
            # this upload, so competing commits and document deletions cannot reuse it.
            self.files.write(self._original_object_key(asset_id, filename), temp_path, content_type)
            registered = self._register(*args, uploaded_asset_id=asset_id)
            assert registered is not None
            return registered
        finally:
            self._finish_original(lock)

    @staticmethod
    def _original_object_key(asset_id: str, filename: str) -> str:
        return f"originals/{asset_id}/original{Path(filename).suffix.lower()}"

    def _original_lock(self, asset_id: str) -> ProcessLock:
        if not re.fullmatch(r"asset_[0-9a-f]{32}", asset_id):
            raise ValueError("临时原文件标识无效")
        directory = self.data_dir / "runtime" / "uploads"
        directory.mkdir(parents=True, exist_ok=True)
        return ProcessLock(directory / asset_id)

    def _finish_original(self, lock: ProcessLock) -> None:
        asset_id = lock.path.name
        try:
            with self.connect() as db:
                pending = db.execute("SELECT 1 FROM pending_originals WHERE id=?", (asset_id,)).fetchone()
            if pending:
                self.files.delete_prefix(f"originals/{asset_id}")
                with self.connect() as db:
                    db.execute("DELETE FROM pending_originals WHERE id=?", (asset_id,))
        except (OSError, sqlite3.Error):
            logger.exception("Pending original cleanup failed: %s", asset_id)
            return
        finally:
            lock.release()
        try:
            lock.path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Upload lock cleanup pending: %s", asset_id)

    def _register(self, temp_path: Path, filename: str, kb: str, document_id: str | None,
                  sha: str, signature: str, content_type: str, owner_id: str | None,
                  directory_source: tuple[str, str] | None, *, uploaded_asset_id: str | None = None) -> dict | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_knowledge_base(kb, db)
            if directory_source is not None:
                source = db.execute("""
                    SELECT document_id FROM directory_sources
                    WHERE knowledge_base_id=? AND source_key=? AND relative_path=?
                """, (kb, *directory_source)).fetchone()
                document_id = source["document_id"] if source else None
                version = db.execute(
                    "SELECT * FROM versions WHERE document_id=? ORDER BY version DESC LIMIT 1", (document_id,),
                ).fetchone() if source else None
                # A file can revert to older bytes. Compare only the latest version
                # so the worker publishes a new version in that case.
                if version and version["sha256"] != sha:
                    version = None
            elif document_id:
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
                            "UPDATE runs SET status='accepted',stage='registered',error=NULL,started_at=NULL,updated_at=? WHERE id=?",
                            (now(), existing["id"]),
                        )
                    return {"parse_run_id": existing["id"], "deduplicated": True}
            if not version and self.files.backend == "minio" and uploaded_asset_id is None:
                return None
            if not document_id:
                document_id = new_id("doc")
                db.execute(
                    "INSERT INTO documents(id,knowledge_base_id,filename,created_at,owner_id) VALUES (?,?,?,?,?)",
                    (document_id, kb, filename, now(), owner_id),
                )
                if directory_source is not None:
                    db.execute("""
                        INSERT INTO directory_sources(knowledge_base_id,source_key,relative_path,document_id)
                        VALUES (?,?,?,?)
                    """, (kb, *directory_source, document_id))
            target = None
            if not version:
                number = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM versions WHERE document_id=?", (document_id,)).fetchone()[0]
                version_id = new_id("version")
                asset_id = uploaded_asset_id or new_id("asset")
                if uploaded_asset_id is not None:
                    target = self._original_object_key(asset_id, filename)
                    db.execute("DELETE FROM pending_originals WHERE id=?", (asset_id,))
                else:
                    target = f"originals/{document_id}/{version_id}{Path(filename).suffix.lower()}"
                db.execute("INSERT INTO versions VALUES (?,?,?,?,?)", (version_id, document_id, number, sha, asset_id))
                db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)", (
                    asset_id, version_id, None, target, filename, content_type, "original", self.files.backend,
                ))
            else:
                version_id = version["id"]
            run_id = new_id("parse")
            timestamp = now()
            db.execute("""
                INSERT INTO runs(id,task_id,version_id,signature,status,stage,snapshot,error,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                run_id, new_id("task"), version_id, signature, "accepted", "registered",
                None, None, timestamp, timestamp,
            ))
            if target is not None and uploaded_asset_id is None:
                self.files.write(target, temp_path, content_type)
            return {"parse_run_id": run_id, "deduplicated": False}

    def reconcile_directory(self, kb: str, source_key: str, seen_paths: set[str], *, complete: bool) -> list[dict]:
        missing = []
        updates = []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.require_knowledge_base(kb, db)
            sources = db.execute("""
                SELECT relative_path, document_id, missing_at FROM directory_sources
                WHERE knowledge_base_id=? AND source_key=? ORDER BY relative_path
            """, (kb, source_key))
            timestamp = now()
            for source in sources:
                if source["relative_path"] in seen_paths:
                    if source["missing_at"] is not None:
                        updates.append((None, source["document_id"]))
                elif complete:
                    missing.append({**dict(source), "missing_at": source["missing_at"] or timestamp})
                    if source["missing_at"] is None:
                        updates.append((timestamp, source["document_id"]))
            db.executemany("UPDATE directory_sources SET missing_at=? WHERE document_id=?", updates)
        return missing

    def startup_lock(self):
        return ProcessLock(self.data_dir / ".init.lock").held(timeout=600)

    def runtime_lock(self, kind: str, identifier: str) -> ProcessLock:
        directory = self.data_dir / "runtime" / kind
        directory.mkdir(parents=True, exist_ok=True)
        return ProcessLock(directory / f"{identifier}.lock")

    def recover_pending_turns(self, *, legacy_lock_held: bool = False) -> None:
        with self.connect() as db:
            owners = [row[0] for row in db.execute(
                "SELECT DISTINCT instance_id FROM conversation_turns WHERE status='pending'"
            )]
        if not owners:
            return
        interrupted = []
        for owner in owners:
            if owner is not None:
                lock = self.runtime_lock("api", owner)
                if lock.try_acquire():
                    interrupted.append(owner)
                    lock.release()
        # A pre-upgrade API holds this lock while its unowned turns are running.
        legacy = ProcessLock(self.data_dir / ".service.lock")
        recover_unowned = None in owners and (legacy_lock_held or legacy.try_acquire())
        try:
            if interrupted or recover_unowned:
                with self.connect() as db:
                    db.execute("""
                        UPDATE conversation_turns SET status='failed',error='服务重启中断了本次检索，可以重试。'
                        WHERE status='pending' AND ((? AND instance_id IS NULL)
                            OR instance_id IN (SELECT value FROM json_each(?)))
                    """, (recover_unowned, json_text(interrupted)))
        finally:
            legacy.release()

    def recover(self, *, legacy_lock_held: bool = False) -> dict | None:
        with self.connect() as db:
            if self.files.backend == "local" and db.execute(
                "SELECT 1 FROM assets WHERE backend='minio' LIMIT 1"
            ).fetchone():
                raise AssetStorageUnavailable("当前数据目录含 MinIO 资产，请启用对应的对象存储配置")
            jobs = [dict(row) for row in db.execute("SELECT * FROM cleanup_jobs")]
            staged = [row[0] for row in db.execute("SELECT id FROM pending_originals")] if self.files.backend == "minio" else []
        for job in jobs:
            self._cleanup_job(job)
        for asset_id in staged:
            lock = self._original_lock(asset_id)
            if lock.try_acquire():
                self._finish_original(lock)
        self.recover_pending_turns(legacy_lock_held=legacy_lock_held)
        self.backfill_image_diagnostics()
        self.ensure_search_index()
        if self.vectors:
            report = self.sync_vectors()
            self.cleanup_image_vectors()
            return report
        return None

    def sync_vectors(self) -> dict:
        report = {"rebuilt_runs": 0, "unchanged_runs": 0, "busy_runs": 0}
        if self.vectors is None:
            return report
        collections = self.vectors.collections()
        with self.connect() as db:
            active = db.execute("""
                SELECT r.id,s.collection,c.embedding_fingerprint,json_array_length(c.vector) AS dimension
                FROM documents d JOIN runs r ON r.id=d.active_run_id
                JOIN chunks c ON c.id=(SELECT id FROM chunks WHERE parse_run_id=r.id LIMIT 1)
                LEFT JOIN vector_sync s ON s.parse_run_id=r.id WHERE r.status='indexed' ORDER BY r.id
            """).fetchall()
        for run in active:
            target = self.vectors.collection(run["embedding_fingerprint"], run["dimension"])
            if run["collection"] == target and target in collections:
                report["unchanged_runs"] += 1
                continue
            lock = self._run_processing_lock(run["id"])
            if not lock.try_acquire():
                report["busy_runs"] += 1
                continue
            try:
                if self._sync_run_vectors(run["id"]):
                    report["rebuilt_runs"] += 1
            finally:
                lock.release()
        if report["busy_runs"]:
            logger.warning("Milvus vector synchronization deferred for %d busy runs", report["busy_runs"])
        return report

    def _sync_run_vectors(self, run_id: str) -> bool:
        with self.connect() as db:
            rows = db.execute("""
                SELECT c.id,c.element_type,c.vector,c.embedding_fingerprint FROM chunks c
                JOIN documents d ON d.active_run_id=c.parse_run_id
                WHERE c.parse_run_id=? ORDER BY c.id
            """, (run_id,)).fetchall()
        if not rows:
            return False
        fingerprint = rows[0]["embedding_fingerprint"]
        if any(row["embedding_fingerprint"] != fingerprint for row in rows):
            raise ValueError("同一解析批次包含不同的 Embedding 配置")
        entries = [(row["id"], row["element_type"], json.loads(row["vector"])) for row in rows]
        collection = self.vectors.upsert(run_id, fingerprint, entries)
        visible = self.vectors.count_run(collection, run_id)
        if visible > len(entries):
            # A previous, unpublished copy may contain images replaced in SQLite.
            self.vectors.delete_collection_runs(collection, [run_id])
            self.vectors.upsert(run_id, fingerprint, entries)
            visible = self.vectors.count_run(collection, run_id)
        if visible != len(entries):
            raise VectorIndexUnavailable("Milvus 重建后的分块未全部可见，保留原检索集合")
        with self.connect() as db:
            # A newer document version may have been published while copying.
            return bool(db.execute("""
                INSERT OR REPLACE INTO vector_sync(parse_run_id,collection)
                SELECT ?,? WHERE EXISTS (SELECT 1 FROM documents WHERE active_run_id=?)
            """, (run_id, collection, run_id)).rowcount)

    def drop_unused_vector_collections(self) -> int:
        with self.connect() as db:
            retained = {row[0] for row in db.execute("""
                SELECT s.collection FROM vector_sync s JOIN documents d ON d.active_run_id=s.parse_run_id
                UNION SELECT collection FROM image_vector_cleanup
            """)}
        unused = self.vectors.collections() - retained
        for collection in sorted(unused):
            self.vectors.drop_collection(collection)
            with self.connect() as db:
                db.execute("DELETE FROM vector_sync WHERE collection=?", (collection,))
        return len(unused)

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

    @contextmanager
    def claim_next(self):
        lock = None
        run = None
        try:
            with self.connect() as db:
                if db.execute("SELECT 1 FROM runs WHERE status IN ('accepted','processing') LIMIT 1").fetchone():
                    db.execute("BEGIN IMMEDIATE")
                    tasks = db.execute("""
                        SELECT id FROM runs WHERE status IN ('accepted','processing') ORDER BY created_at,id
                    """)
                    for row in tasks:
                        candidate = self._run_processing_lock(row["id"])
                        if not candidate.try_acquire():
                            continue
                        lock = candidate
                        timestamp = now()
                        db.execute("""
                            UPDATE runs SET status='processing',stage='registered',started_at=?,updated_at=? WHERE id=?
                        """, (timestamp, timestamp, row["id"]))
                        run = self.get_run(row["id"], db)
                        break
            # A crashed process releases its lock. Any worker can then claim the
            # unfinished run again, while a living worker keeps exclusive ownership.
            yield run
        finally:
            if lock:
                lock.release()

    def _run_processing_lock(self, run_id: str) -> ProcessLock:
        directory = self._managed_directory(f"derived/{run_id}")
        directory.mkdir(parents=True, exist_ok=True)
        return ProcessLock(directory / ".processing.lock")

    def _has_locked_runs(self, run_ids) -> bool:
        for run_id in run_ids:
            path = self._managed_directory(f"derived/{run_id}") / ".processing.lock"
            if path.is_file():
                lock = ProcessLock(path)
                if not lock.try_acquire():
                    return True
                lock.release()
        return False

    def active_document_run(self, document_id: str, db=None) -> dict:
        if db is None:
            with self.connect() as connection:
                return self.active_document_run(document_id, connection)
        row = db.execute("SELECT active_run_id FROM documents WHERE id=?", (document_id,)).fetchone()
        if row is None:
            raise LookupError("文档不存在")
        run = self.get_run(row["active_run_id"], db) if row["active_run_id"] else None
        if run is None or run["status"] != "indexed" or not run["snapshot"]:
            raise DocumentConflict("文档尚未发布解析结果")
        return run

    def image_retry_in_progress(self, document_id: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT active_run_id FROM documents WHERE id=?", (document_id,)).fetchone()
        if row is None:
            raise LookupError("文档不存在")
        try:
            return bool(row[0]) and self._has_locked_runs((row[0],))
        except FileNotFoundError:
            return False

    @contextmanager
    def lock_image_retry(self, document_id: str):
        lock = None
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                run = self.active_document_run(document_id, db)
                if db.execute("""
                    SELECT 1 FROM runs r JOIN versions v ON v.id=r.version_id
                    WHERE v.document_id=? AND r.status IN ('accepted','processing') LIMIT 1
                """, (document_id,)).fetchone():
                    raise DocumentConflict("文档还有排队或处理中的任务，请等待完成后重试图片")
                candidate = self._run_processing_lock(run["id"])
                if not candidate.try_acquire():
                    raise ImageRetryInProgress("这份文档正在处理图片，请等待当前操作结束。")
                lock = candidate
            yield run
        finally:
            if lock:
                lock.release()

    @contextmanager
    def worker_slot(self):
        with self.startup_lock():
            for slot in count(1):
                lock = self.runtime_lock("workers", str(slot))
                if lock.try_acquire():
                    break
        try:
            yield
        finally:
            lock.release()

    def active_workers(self) -> int:
        return self._locked_processes("workers")

    def active_apis(self) -> int:
        return self._locked_processes("api")

    def _locked_processes(self, kind: str) -> int:
        total = 0
        for path in (self.data_dir / "runtime" / kind).glob("*.lock"):
            lock = ProcessLock(path)
            if lock.try_acquire():
                lock.release()
            else:
                total += 1
        return total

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

    def active_indexed_runs(self, parse_run_ids: Iterable[str],
                            db: sqlite3.Connection | None = None) -> dict[str, str]:
        if db is None:
            with self.connect() as connection:
                return self.active_indexed_runs(parse_run_ids, connection)
        # A retry replaces this path in the publication transaction. For legacy
        # runs without an export, fall back to the timestamp stored past the snapshot.
        return {row[0]: row[1] for row in db.execute("""
            SELECT r.id,COALESCE(a.path,r.updated_at)
            FROM runs r JOIN versions v ON v.id=r.version_id JOIN documents d ON d.id=v.document_id
            LEFT JOIN assets a ON a.id=r.id||'_json' AND a.parse_run_id=r.id
            WHERE r.id IN (SELECT value FROM json_each(?)) AND d.active_run_id=r.id AND r.status='indexed'
        """, (json_text(list(parse_run_ids)),))}

    @staticmethod
    def search_chunk_ids(chunk_ids: list[str], db: sqlite3.Connection) -> set[str]:
        return {row[0] for row in db.execute("SELECT id FROM chunks WHERE id IN (SELECT value FROM json_each(?))",
                                            (json_text(chunk_ids),))}

    @staticmethod
    def read_search_snapshot(run_id: str, db: sqlite3.Connection) -> str | None:
        row = db.execute("SELECT snapshot FROM runs WHERE id=?", (run_id,)).fetchone()
        return row[0] if row else None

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

    def migrate_local_assets(self) -> dict:
        if self.files.backend != "minio":
            raise ValueError("迁移资产前请启用 MinIO")
        self.files.prepare()
        with self.connect() as db:
            asset_ids = [row[0] for row in db.execute("SELECT id FROM assets WHERE backend='local' ORDER BY id")]
        copied = 0
        errors = []
        for asset_id in asset_ids:
            try:
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    asset = db.execute("SELECT * FROM assets WHERE id=? AND backend='local'", (asset_id,)).fetchone()
                    if asset is None:
                        continue
                    self.files.migrate(dict(asset))
                    db.execute("UPDATE assets SET backend='minio' WHERE id=?", (asset_id,))
                copied += 1
            except (OSError, ValueError) as exc:
                errors.append({"asset_id": asset_id, "error": str(exc)})
        return {"copied": copied, "errors": errors}

    def cache_office_preview(self, run_id: str, preview_updates: dict, images: list[tuple[str, Path]]) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT version_id FROM runs WHERE id=? AND status='indexed'", (run_id,)).fetchone()
            if run is None:
                return False
            for asset_id, staged in images:
                relative = f"derived/{run_id}/{staged.name}"
                self.files.write(relative, staged, "image/png")
                db.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?)", (
                    asset_id, run["version_id"], run_id, relative, staged.name, "image/png", "preview_image",
                    self.files.backend,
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
        pairs = list(zip(chunks, vectors, strict=True))
        collection = None
        if self.vectors:
            entries = [(chunk.id, types[chunk.element_ids[0]], vector) for chunk, vector in pairs]
            collection = self.vectors.upsert(run["id"], fingerprint, entries)
        invalidated = [run["id"]]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM chunks WHERE parse_run_id=?", (run["id"],))
            for asset in assets:
                db.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?)", (
                    asset["id"], run["version_id"], run["id"], asset["path"], asset["filename"],
                    asset["content_type"], asset["kind"], self.files.backend,
                ))
            for chunk, vector in pairs:
                db.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?)", (
                    chunk.id, run["id"], types[chunk.element_ids[0]], json_text(chunk.model_dump()),
                    json_text(vector), fingerprint,
                ))
            if collection:
                db.execute("INSERT OR REPLACE INTO vector_sync VALUES (?,?)", (run["id"], collection))
            else:
                db.execute("DELETE FROM vector_sync WHERE parse_run_id=?", (run["id"],))
            db.execute("UPDATE runs SET status='indexed',stage='complete',snapshot=?,error=NULL,updated_at=? WHERE id=?", (
                json_text(snapshot), now(), run["id"],
            ))
            db.execute("DELETE FROM image_diagnostics WHERE parse_run_id=?", (run["id"],))
            self._write_image_diagnostics(db, run, snapshot["elements"])
            # Workers may finish out of order, including reprocessing a version.
            active = db.execute("""
                SELECT v.version,r.created_at,r.id FROM documents d JOIN runs r ON r.id=d.active_run_id
                JOIN versions v ON v.id=r.version_id WHERE d.id=?
            """, (run["document_id"],)).fetchone()
            if active is None or tuple(active) <= (run["document_version"], run["created_at"], run["id"]):
                db.execute("""
                    DELETE FROM chunk_search_index WHERE chunk_id IN (
                        SELECT c.id FROM chunks c JOIN documents d ON d.active_run_id=c.parse_run_id WHERE d.id=?
                    )
                """, (run["document_id"],))
                db.execute("UPDATE documents SET active_run_id=? WHERE id=?", (run["id"], run["document_id"]))
                for chunk in chunks:
                    self._index_chunk(db, chunk.id, chunk.search_text)
                if active is not None:
                    invalidated.append(active["id"])
        self.run_search_cache.invalidate(invalidated)

    @staticmethod
    def _write_image_diagnostics(db, run: dict, elements: list[dict]) -> None:
        timestamp = now()
        rows = []
        for element in elements:
            if element["type"] != "image":
                continue
            image = image_diagnostic(element)
            rows.append((f"{run['id']}:{image['element_id']}", run["knowledge_base_id"], run["document_id"],
                         run["id"], image["element_id"], image["asset_id"], image["status"], image["error_code"],
                         image["error_message"], image["retryable"], image["source_fact"], image["display_supported"], timestamp))
        db.executemany("""
            INSERT INTO image_diagnostics(id,knowledge_base_id,document_id,parse_run_id,element_id,asset_id,status,
                                          error_code,error_message,retryable,source_fact,display_supported,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(parse_run_id,element_id) DO UPDATE SET
                asset_id=excluded.asset_id,status=excluded.status,error_code=excluded.error_code,
                error_message=excluded.error_message,retryable=excluded.retryable,source_fact=excluded.source_fact,
                display_supported=excluded.display_supported,updated_at=excluded.updated_at
        """, rows)

    @staticmethod
    def _restore_image_diagnostics(db, run: dict, snapshot: dict) -> None:
        content_types = {row["id"]: row["content_type"] for row in db.execute(
            "SELECT id,content_type FROM assets WHERE parse_run_id=? AND kind='image'", (run["id"],)
        )}
        for element in snapshot["elements"]:
            if element["type"] == "image":
                restore_image_provenance(element, content_types.get(element["payload"]["asset_id"]))
        update_image_summary(snapshot)

    def document_image_snapshot(self, run: dict) -> dict:
        snapshot = json.loads(run["snapshot"])
        if "image_vision" not in snapshot["counts"]:
            with self.connect() as db:
                self._restore_image_diagnostics(db, run, snapshot)
        return snapshot

    def backfill_image_diagnostics(self) -> None:
        with self.connect() as db:
            run_ids = [row[0] for row in db.execute("""
                SELECT r.id FROM documents d JOIN runs r ON r.id=d.active_run_id
                WHERE r.status='indexed' AND r.snapshot IS NOT NULL AND (
                    json_type(r.snapshot,'$.counts.image_vision') IS NULL OR (
                        json_extract(r.snapshot,'$.counts.image_vision.total') > 0 AND NOT EXISTS (
                            SELECT 1 FROM image_diagnostics i WHERE i.parse_run_id=r.id
                        )
                    )
                )
            """)]
        for run_id in run_ids:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                run = self.get_run(run_id, db)
                if run is None or run["active_run_id"] != run_id:
                    continue
                snapshot = json.loads(run["snapshot"])
                if "image_vision" not in snapshot["counts"]:
                    self._restore_image_diagnostics(db, run, snapshot)
                    db.execute("UPDATE runs SET snapshot=? WHERE id=?", (json_text(snapshot), run_id))
                self._write_image_diagnostics(db, run, snapshot["elements"])
        self.run_search_cache.invalidate(run_ids)

    def summarize_run_images(self, parse_run_ids: list[str], db: sqlite3.Connection | None = None) -> list[dict]:
        if not parse_run_ids:
            return []
        if db is None:
            with self.connect() as connection:
                return self.summarize_run_images(parse_run_ids, connection)
        return [dict(row) for row in db.execute("""
            SELECT i.document_id,a.filename,i.status,i.error_code,i.source_fact,COUNT(DISTINCT i.asset_id) AS count
            FROM image_diagnostics i
            JOIN runs r ON r.id=i.parse_run_id
            JOIN versions v ON v.id=r.version_id
            JOIN assets a ON a.id=v.source_asset_id
            WHERE i.parse_run_id IN (SELECT value FROM json_each(?)) AND r.status='indexed'
            GROUP BY i.document_id,a.filename,i.status,i.error_code,i.source_fact
            ORDER BY a.filename,i.document_id,i.status,i.error_code,i.source_fact
        """, (json_text(parse_run_ids),))]

    def summarize_kb_images(self, kb: str, db: sqlite3.Connection | None = None) -> dict:
        if db is None:
            with self.connect() as connection:
                return self.summarize_kb_images(kb, connection)
        return dict(db.execute("""
            SELECT COUNT(DISTINCT i.asset_id) AS total_images,
                   COUNT(DISTINCT CASE WHEN i.status<>'completed' THEN i.asset_id END) AS abnormal_total
            FROM documents d
            JOIN runs r ON r.id=d.active_run_id
            JOIN image_diagnostics i ON i.knowledge_base_id=d.knowledge_base_id AND i.parse_run_id=r.id
            WHERE d.knowledge_base_id=? AND r.status='indexed'
        """, (kb,)).fetchone())

    def image_chunks(self, run_id: str) -> list[Chunk]:
        with self.connect() as db:
            return [Chunk.model_validate_json(row[0]) for row in db.execute(
                "SELECT payload FROM chunks WHERE parse_run_id=? AND element_type='image'", (run_id,)
            )]

    def excluded_image_vectors(self, run_ids: list[str]) -> dict[str, list[str]]:
        exclusions: dict[str, list[str]] = {}
        with self.connect() as db:
            for row in db.execute("""
                SELECT parse_run_id,chunk_id FROM image_vector_cleanup
                WHERE parse_run_id IN (SELECT value FROM json_each(?))
            """, (json_text(run_ids),)):
                exclusions.setdefault(row["parse_run_id"], []).append(row["chunk_id"])
        return exclusions

    def cleanup_image_vectors(self, run_id: str | None = None) -> None:
        if self.vectors is None:
            return
        try:
            if run_id is None:
                with self.connect() as db:
                    pending = [row[0] for row in db.execute("SELECT DISTINCT parse_run_id FROM image_vector_cleanup")]
                for pending_run in pending:
                    lock = self._run_processing_lock(pending_run)
                    if lock.try_acquire():
                        try:
                            self.cleanup_image_vectors(pending_run)
                        finally:
                            lock.release()
                return
            with self.connect() as db:
                rows = db.execute("SELECT chunk_id,collection FROM image_vector_cleanup WHERE parse_run_id=?",
                                  (run_id,)).fetchall()
            if not rows:
                return
            groups: dict[str, list[str]] = {}
            for row in rows:
                groups.setdefault(row["collection"], []).append(row["chunk_id"])
            collections = self.vectors.collections()
            for collection, ids in groups.items():
                if collection in collections:
                    self.vectors.delete_chunks(collection, ids)
                with self.connect() as db:
                    db.executemany("DELETE FROM image_vector_cleanup WHERE chunk_id=?", ((item,) for item in ids))
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Image vector cleanup deferred for run %s: %s", run_id or "startup", type(exc).__name__)

    def _check_image_retry_run(self, db, run: dict) -> None:
        if self.active_document_run(run["document_id"], db)["id"] != run["id"]:
            raise DocumentConflict("文档已发布其他解析批次，请刷新后重试")

    def publish_image_retry(self, run: dict, snapshot: dict, assets: list[dict], elements: list[dict],
                            old_ids: list[str], pairs: list[tuple[Chunk, list[float]]], fingerprint: str) -> None:
        run_id = run["id"]
        new_ids = [chunk.id for chunk, _ in pairs]
        collection = None
        if old_ids or new_ids:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._check_image_retry_run(db, run)
                if db.execute("""
                    SELECT 1 FROM chunks WHERE parse_run_id=? AND embedding_fingerprint<>? LIMIT 1
                """, (run_id, fingerprint)).fetchone():
                    raise DocumentConflict("文档的嵌入模型与当前配置不同，请按当前配置重新入库")
                if self.vectors:
                    index = db.execute("SELECT collection FROM vector_sync WHERE parse_run_id=?", (run_id,)).fetchone()
                    if index is None or (pairs and not self.vectors.matches_collection(index[0], fingerprint, len(pairs[0][1]))):
                        raise DocumentConflict("文档的 Milvus 向量集合尚未同步或维度不一致")
                    collection = index[0]
                    # Hide new vector IDs until the SQLite publication commits.
                    db.executemany("INSERT INTO image_vector_cleanup VALUES (?,?,?)",
                                   ((chunk_id, run_id, collection) for chunk_id in new_ids))
        try:
            if collection and pairs:
                self.vectors.upsert(run_id, fingerprint, [(chunk.id, "image", vector) for chunk, vector in pairs],
                                    target_collection=collection)
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._check_image_retry_run(db, run)
                db.executemany("DELETE FROM chunks WHERE parse_run_id=? AND id=?", ((run_id, item) for item in old_ids))
                for chunk, vector in pairs:
                    db.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?)", (
                        chunk.id, run_id, "image", json_text(chunk.model_dump()), json_text(vector), fingerprint,
                    ))
                    self._index_chunk(db, chunk.id, chunk.search_text)
                for asset in assets:
                    db.execute("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?)", (
                        asset["id"], run["version_id"], run_id, asset["path"], asset["filename"], asset["content_type"],
                        asset["kind"], self.files.backend,
                    ))
                self._write_image_diagnostics(db, run, elements)
                changes = {key: snapshot[key] for key in ("elements", "outputs", "counts", "warnings")}
                db.execute("UPDATE runs SET snapshot=json_patch(snapshot,?),updated_at=? WHERE id=?",
                           (json_text(changes), now(), run_id))
                if collection:
                    db.executemany("DELETE FROM image_vector_cleanup WHERE chunk_id=?", ((item,) for item in new_ids))
                    db.executemany("INSERT INTO image_vector_cleanup VALUES (?,?,?)",
                                   ((chunk_id, run_id, collection) for chunk_id in old_ids))
            self.run_search_cache.invalidate((run_id,))
        finally:
            if collection:
                self.cleanup_image_vectors(run_id)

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

    def candidates(self, kb: str, document_ids: list[str], types: list[str], db=None, *,
                   chunk_ids: list[str] | None = None, parse_run_ids: list[str] | None = None) -> list[dict]:
        if db is None:
            with self.connect() as connection:
                return self.candidates(kb, document_ids, types, connection, chunk_ids=chunk_ids, parse_run_ids=parse_run_ids)
        self.require_knowledge_base(kb, db)
        filters, parameters = self._search_filters(kb, document_ids, types)
        fields = "c.*"
        if chunk_ids is not None:
            if not chunk_ids:
                return []
            fields = "c.id,c.parse_run_id,c.element_type,c.payload"
            filters += " AND c.id IN (" + ",".join("?" for _ in chunk_ids) + ")"
            parameters.extend(chunk_ids)
        if parse_run_ids is not None:
            filters += " AND c.parse_run_id IN (SELECT value FROM json_each(?))"
            parameters.append(json_text(parse_run_ids))
        rows = db.execute(f"""
            SELECT {fields},d.id AS document_id,a.filename,v.source_asset_id
            FROM documents d JOIN runs r ON r.id=d.active_run_id
            JOIN versions v ON v.id=r.version_id JOIN assets a ON a.id=v.source_asset_id
            JOIN chunks c ON c.parse_run_id=r.id
            WHERE """ + filters, parameters).fetchall()
        return [dict(row) for row in rows]

    def small_vector_scope(self, kb: str, document_ids: list[str], types: list[str], parse_run_ids: list[str],
                           max_chunks: int) -> list[dict] | None:
        filters, parameters = self._search_filters(kb, document_ids, types)
        with self.connect() as db:
            db.execute("BEGIN")
            size = db.execute("""
                SELECT COUNT(*) FROM (
                    SELECT 1 FROM documents d JOIN runs r ON r.id=d.active_run_id JOIN chunks c ON c.parse_run_id=r.id
                    WHERE """ + filters + """ AND c.parse_run_id IN (SELECT value FROM json_each(?)) LIMIT ?
                )
            """, (*parameters, json_text(parse_run_ids), max_chunks + 1)).fetchone()[0]
            if size > max_chunks:
                return None
            return self.candidates(kb, document_ids, types, db, parse_run_ids=parse_run_ids)

    def vector_scope(self, kb: str, document_ids: list[str], types: list[str], db) -> list[dict]:
        filters, parameters = self._search_filters(kb, document_ids, types)
        rows = db.execute("""
            SELECT DISTINCT r.id AS parse_run_id,c.embedding_fingerprint,s.collection
            FROM documents d JOIN runs r ON r.id=d.active_run_id JOIN chunks c ON c.parse_run_id=r.id
            LEFT JOIN vector_sync s ON s.parse_run_id=r.id
            WHERE """ + filters, parameters)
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
            vector = []
            if method != "bm25":
                candidates = self.vector_scope if self.vectors else self.candidates
                vector = candidates(kb, document_ids, types, db)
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
                       json_extract(active.snapshot,'$.counts.image_vision') AS active_image_vision,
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
                item["active_image_vision"] = json.loads(item["active_image_vision"] or "null")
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
        prefix = r"(?:doc|asset)" if parts[0] == "originals" else "parse"
        if not re.fullmatch(prefix + r"_[0-9a-f]{32}", parts[1]):
            raise ValueError("清理目录标识无效")
        root = (self.data_dir / parts[0]).resolve()
        target = (root / parts[1]).resolve()
        if root.parent != self.data_dir or target.parent != root or target.name != parts[1]:
            raise ValueError("资产目录解析后超出指定范围")
        return target

    def _cleanup_job(self, job: dict) -> bool:
        lock = None
        try:
            # Validate the entire job before deleting any directory, including on Windows.
            targets = [(item, self._managed_directory(item)) for item in json.loads(job["directories"])]
            lock = self.runtime_lock("cleanup", job["id"])
            if not lock.try_acquire():
                return False
            with self.connect() as db:
                if not db.execute("SELECT 1 FROM cleanup_jobs WHERE id=?", (job["id"],)).fetchone():
                    return True
            if job.get("milvus"):
                if self.vectors is None:
                    raise VectorIndexUnavailable("向量清理需要 Milvus 配置")
                self.vectors.delete_runs([target.name for relative, target in targets
                                          if relative.replace("\\", "/").startswith("derived/")])
            for relative, target in targets:
                if job.get("minio"):
                    self.files.delete_prefix(relative)
                if target.exists():
                    shutil.rmtree(target)
            with self.connect() as db:
                db.execute("DELETE FROM cleanup_jobs WHERE id=?", (job["id"],))
            return True
        except (OSError, ValueError):
            logger.exception("Document asset cleanup pending: %s", job["id"])
            return False
        finally:
            if lock:
                lock.release()

    def _schedule_cleanup(self, db, kb: str, directories: list[str], version_query: str, scope_id: str) -> dict:
        uploaded = db.execute(f"""
            SELECT path FROM assets WHERE version_id IN ({version_query}) AND kind='original'
            AND path GLOB 'originals/asset_*/*'
        """, (scope_id,))
        directories.extend(row["path"].rsplit("/", 1)[0] for row in uploaded)
        run_ids = []
        for directory in directories:
            target = self._managed_directory(directory)
            if directory.replace("\\", "/").startswith("derived/"):
                run_ids.append(target.name)
        remote_vectors = self.vectors is not None
        if not remote_vectors and run_ids:
            remote_vectors = db.execute("""
                SELECT 1 FROM vector_sync WHERE parse_run_id IN (SELECT value FROM json_each(?)) LIMIT 1
            """, (json_text(run_ids),)).fetchone() is not None
        job = {"id": new_id("cleanup"), "knowledge_base_id": kb, "directories": json_text(directories),
               "minio": self.files.backend == "minio", "milvus": remote_vectors}
        db.execute("INSERT INTO cleanup_jobs(id,knowledge_base_id,directories,created_at,minio,milvus) VALUES (?,?,?,?,?,?)",
                   (job["id"], kb, job["directories"], now(), job["minio"], job["milvus"]))
        return job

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
            if self._has_locked_runs(row["id"] for row in runs):
                raise DocumentConflict("文档正在处理图片，请等待完成后再删除")
            version_count = db.execute("SELECT COUNT(*) FROM versions WHERE document_id=?", (document_id,)).fetchone()[0]
            chunk_count = db.execute(f"SELECT COUNT(*) FROM chunks WHERE parse_run_id IN (SELECT id FROM runs WHERE version_id IN ({version_query}))", (document_id,)).fetchone()[0]
            directories = [str(Path("originals") / document_id)] + [str(Path("derived") / row["id"]) for row in runs]
            job = self._schedule_cleanup(db, kb, directories, version_query, document_id)
            db.execute(f"DELETE FROM chunks WHERE parse_run_id IN (SELECT id FROM runs WHERE version_id IN ({version_query}))", (document_id,))
            db.execute(f"DELETE FROM assets WHERE version_id IN ({version_query})", (document_id,))
            db.execute(f"DELETE FROM runs WHERE version_id IN ({version_query})", (document_id,))
            db.execute("DELETE FROM versions WHERE document_id=?", (document_id,))
            db.execute("DELETE FROM documents WHERE id=?", (document_id,))
        self.run_search_cache.invalidate(row["id"] for row in runs)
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
            if self._has_locked_runs(runs):
                raise KnowledgeBaseConflict("知识库正在处理图片，请等待完成后再删除")
            directories = [str(Path("originals") / item) for item in documents] + [str(Path("derived") / item) for item in runs]
            version_query = "SELECT v.id FROM versions v JOIN documents d ON d.id=v.document_id WHERE d.knowledge_base_id=?"
            job = self._schedule_cleanup(db, kb, directories, version_query, kb)
            db.execute(f"DELETE FROM chunks WHERE parse_run_id IN (SELECT id FROM runs WHERE version_id IN ({version_query}))", (kb,))
            db.execute(f"DELETE FROM assets WHERE version_id IN ({version_query})", (kb,))
            db.execute(f"DELETE FROM runs WHERE version_id IN ({version_query})", (kb,))
            db.execute("DELETE FROM versions WHERE document_id IN (SELECT id FROM documents WHERE knowledge_base_id=?)", (kb,))
            db.execute("DELETE FROM documents WHERE knowledge_base_id=?", (kb,))
            db.execute("DELETE FROM knowledge_bases WHERE id=?", (kb,))
        self.run_search_cache.invalidate(runs)
        # The persistent cleanup job survives interruption after the database commit.
        complete = self._cleanup_job(job)
        return {"id": kb, "status": "deleted", "deleted_documents": len(documents), "cleanup_pending": not complete}
