import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, List, Optional

try:
    import passlib.hash
    HAS_PASSLIB = True
except ImportError:
    HAS_PASSLIB = False
from sqlalchemy import create_engine, Column, Integer, String, Text, ForeignKey, DateTime, Boolean
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from sqlalchemy.sql import func

logger = logging.getLogger(__name__)


def utc_timestamp_str() -> str:
    """Return current UTC time as ISO-8601 string (respects freezegun in tests)."""
    return datetime.now(timezone.utc).isoformat()


def get_cache_ttl_hours(env_var: str, default: float = 24.0) -> float:
    """Read cache TTL in hours from env var with safe numeric fallback."""
    try:
        return float(os.getenv(env_var, str(default)))
    except (TypeError, ValueError):
        return default


def is_cache_fresh(ts_value: Any, ttl_hours: float) -> bool:
    """Return True if SQLite timestamp is within ttl_hours of current UTC time."""
    if not ts_value or ttl_hours <= 0:
        return False
    raw = str(ts_value).strip()
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age_seconds = (datetime.now(timezone.utc) - parsed).total_seconds()
    return 0 <= age_seconds <= ttl_hours * 3600.0


def get_database_url() -> str:
    """Resolve DATABASE_URL with a default pointing to data/sentinelarc.db (or /app/data in container)."""
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return env_url
    if os.path.isdir("/app/data"):
        return "sqlite:////app/data/sentinelarc.db"
    return "sqlite:///data/sentinelarc.db"


def get_sqlite_path() -> str:
    """Derive the local SQLite filesystem path from DATABASE_URL and ensure its parent exists."""
    url_str = get_database_url()
    url = make_url(url_str)
    db_path = url.database or "data/sentinelarc.db"
    if db_path != ":memory:":
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    return db_path


def migrate_legacy_db_if_needed(
    target_path: Optional[str] = None,
    legacy_paths: Optional[List[str]] = None,
) -> bool:
    """Copy legacy output/sentinelarc.db to the new data/ path once if target is missing."""
    target = target_path or get_sqlite_path()
    if target == ":memory:" or os.path.exists(target):
        return False

    # Only auto-copy from legacy output/ when targeting the real data DB location
    if legacy_paths is None:
        allowed_targets = {
            os.path.abspath("/app/data/sentinelarc.db"),
            os.path.abspath(os.path.join("data", "sentinelarc.db")),
        }
        if os.path.abspath(target) not in allowed_targets:
            return False
        candidates = ["/app/output/sentinelarc.db", os.path.join("output", "sentinelarc.db")]
    else:
        candidates = legacy_paths

    for src in candidates:
        if os.path.exists(src) and os.path.isfile(src):
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            src_conn = sqlite3.connect(src)
            dst_conn = sqlite3.connect(target)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
            logger.info(f"[Database] Migrated legacy SQLite database from '{src}' to '{target}'")
            return True
    return False


DATABASE_URL = get_database_url()
get_sqlite_path()

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    reports = relationship("Report", back_populates="owner", cascade="all, delete-orphan")
    sessions = relationship("UserSession", back_populates="user", cascade="all, delete-orphan")

    def verify_password(self, password: str) -> bool:
        # Pre-hash with SHA256 and Base64 encode to stay under bcrypt's 72-byte limit
        import hashlib, base64
        pwd_hash = hashlib.sha256(password.encode("utf-8")).digest()
        b64_pwd = base64.b64encode(pwd_hash).decode("utf-8")
        if HAS_PASSLIB:
            return passlib.hash.bcrypt.verify(b64_pwd, self.password_hash)
        return False

    @staticmethod
    def hash_password(password: str) -> str:
        # Pre-hash with SHA256 and Base64 encode to stay under bcrypt's 72-byte limit
        import hashlib, base64
        if not HAS_PASSLIB:
            raise RuntimeError("passlib is required to hash passwords; refusing to store insecure fallback.")
        pwd_hash = hashlib.sha256(password.encode("utf-8")).digest()
        b64_pwd = base64.b64encode(pwd_hash).decode("utf-8")
        return passlib.hash.bcrypt.hash(b64_pwd)

class UserSession(Base):
    __tablename__ = "user_sessions"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    token = Column(String(255), unique=True, index=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="sessions")


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"
    name = Column(String(128), primary_key=True)
    applied_at = Column(DateTime(timezone=True), server_default=func.now())


class LoginAttempt(Base):
    __tablename__ = "login_attempts"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(100), index=True, nullable=False)
    success = Column(Boolean, nullable=False, default=False)
    attempted_at = Column(DateTime(timezone=True), nullable=False)


class RegistrationAttempt(Base):
    __tablename__ = "registration_attempts"
    id = Column(Integer, primary_key=True, index=True)
    ip_address = Column(String(100), index=True, nullable=False)
    attempted_at = Column(DateTime(timezone=True), nullable=False)


class Workflow(Base):
    __tablename__ = "workflows"
    task_id = Column(String(64), primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    query = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="in_progress", index=True)
    stage = Column(String(32), nullable=False, default="search")
    error = Column(Text, nullable=True)
    stage_started_at = Column(DateTime(timezone=True), nullable=True)
    search_retries = Column(Integer, nullable=False, default=0)
    fallback_dispatched = Column(Boolean, nullable=False, default=False)
    search_results_json = Column(Text, nullable=True)
    extracted_content_json = Column(Text, nullable=True)
    synthesis_report_json = Column(Text, nullable=True)
    grounding_results_json = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), server_default=func.now())

class Report(Base):
    __tablename__ = "reports"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    file_path = Column(String(500), nullable=False)
    query = Column(Text, nullable=False)
    file_size = Column(Integer, nullable=True, default=0)
    checksum = Column(String(64), nullable=True)
    meta_file_path = Column(String(500), nullable=True)
    format = Column(String(20), nullable=True, default="markdown")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    owner = relationship("User", back_populates="reports")

def init_db():
    migrate_legacy_db_if_needed()
    Base.metadata.create_all(bind=engine)
    # Automatic migration: ensure newly added columns exist in older SQLite DB files
    try:
        from sqlalchemy import text
        with engine.connect() as conn:
            res = conn.execute(text("PRAGMA table_info(reports)"))
            cols = {row[1] for row in res.fetchall()}
            if "file_size" not in cols:
                conn.execute(text("ALTER TABLE reports ADD COLUMN file_size INTEGER DEFAULT 0"))
            if "checksum" not in cols:
                conn.execute(text("ALTER TABLE reports ADD COLUMN checksum VARCHAR(64)"))
            if "meta_file_path" not in cols:
                conn.execute(text("ALTER TABLE reports ADD COLUMN meta_file_path VARCHAR(500)"))
            if "format" not in cols:
                conn.execute(text("ALTER TABLE reports ADD COLUMN format VARCHAR(20) DEFAULT 'markdown'"))

            sess_res = conn.execute(text("PRAGMA table_info(user_sessions)"))
            sess_cols = {row[1] for row in sess_res.fetchall()}
            if "expires_at" not in sess_cols:
                conn.execute(text("ALTER TABLE user_sessions ADD COLUMN expires_at DATETIME"))

            wf_res = conn.execute(text("PRAGMA table_info(workflows)"))
            wf_cols = {row[1] for row in wf_res.fetchall()}
            workflow_alterations = {
                "stage_started_at": "DATETIME",
                "search_retries": "INTEGER DEFAULT 0",
                "fallback_dispatched": "BOOLEAN DEFAULT 0",
                "search_results_json": "TEXT",
                "extracted_content_json": "TEXT",
                "synthesis_report_json": "TEXT",
                "grounding_results_json": "TEXT",
            }
            for col_name, col_def in workflow_alterations.items():
                if col_name not in wf_cols:
                    conn.execute(text(f"ALTER TABLE workflows ADD COLUMN {col_name} {col_def}"))

            # One-time migration: purge pre-hardening plaintext/non-expiring session tokens
            mig_name = "s4_purge_plaintext_sessions_v1"
            mig_row = conn.execute(
                text("SELECT 1 FROM schema_migrations WHERE name = :name"),
                {"name": mig_name},
            ).fetchone()
            if not mig_row:
                conn.execute(text("DELETE FROM user_sessions"))
                conn.execute(
                    text("INSERT INTO schema_migrations (name) VALUES (:name)"),
                    {"name": mig_name},
                )

            # One-time migration (C1): purge mock MCP placeholder entries from document_cache
            doc_table = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_cache'")
            ).fetchone()
            if doc_table:
                c1_mig = "c1_purge_mock_document_cache_v1"
                c1_row = conn.execute(
                    text("SELECT 1 FROM schema_migrations WHERE name = :name"),
                    {"name": c1_mig},
                ).fetchone()
                if not c1_row:
                    del_res = conn.execute(
                        text("DELETE FROM document_cache WHERE content LIKE '%This is extracted content from%'")
                    )
                    removed_count = del_res.rowcount if del_res.rowcount is not None and del_res.rowcount >= 0 else 0
                    logger.info(
                        "[Database] Migration %s: removed %d mock document_cache row(s).",
                        c1_mig,
                        removed_count,
                    )
                    conn.execute(
                        text("INSERT INTO schema_migrations (name) VALUES (:name)"),
                        {"name": c1_mig},
                    )
            conn.commit()
    except Exception as e:
        print(f"[Database] Migration check: {e}")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
