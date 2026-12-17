import logging
import os
import sqlite3

try:  # POSIX only; the containers are Linux
    import fcntl
except ImportError:  # pragma: no cover - Windows dev machines
    fcntl = None
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from typing import Any

try:
    import passlib.hash
    HAS_PASSLIB = True
except ImportError:
    HAS_PASSLIB = False
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from sqlalchemy.sql import func

logger = logging.getLogger(__name__)


def utc_timestamp_str() -> str:
    """Return current UTC time as ISO-8601 string (respects freezegun in tests)."""
    return datetime.now(UTC).isoformat()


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
        parsed = parsed.replace(tzinfo=UTC)
    age_seconds = (datetime.now(UTC) - parsed).total_seconds()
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
    target_path: str | None = None,
    legacy_paths: list[str] | None = None,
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
            with closing(sqlite3.connect(src)) as src_conn, closing(sqlite3.connect(target)) as dst_conn:
                src_conn.backup(dst_conn)
            logger.info(f"[Database] Migrated legacy SQLite database from '{src}' to '{target}'")
            return True
    return False


DATABASE_URL = get_database_url()
get_sqlite_path()

SQLITE_BUSY_TIMEOUT_MS = 10_000


def _is_sqlite_url(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def configure_sqlite_connection(dbapi_conn, busy_timeout_ms: int = SQLITE_BUSY_TIMEOUT_MS) -> None:
    """
    Put a SQLite connection into WAL mode with a busy timeout.

    The API, the Streamlit UI and the seven worker processes share one SQLite file. WAL lets readers
    proceed while one writer commits, and busy_timeout makes writers wait instead of failing with
    "database is locked". journal_mode=WAL is persistent in the file; busy_timeout is per connection.
    """
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def build_engine(url: str):
    """Create the SQLAlchemy engine; file-backed SQLite connections get WAL + busy_timeout."""
    if not _is_sqlite_url(url):
        return create_engine(url)
    new_engine = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": SQLITE_BUSY_TIMEOUT_MS / 1000},
    )
    if make_url(url).database not in (None, "", ":memory:"):

        @event.listens_for(new_engine, "connect")
        def _sqlite_on_connect(dbapi_conn, _record):
            configure_sqlite_connection(dbapi_conn)

    return new_engine


engine = build_engine(DATABASE_URL)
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
        import base64
        import hashlib
        pwd_hash = hashlib.sha256(password.encode("utf-8")).digest()
        b64_pwd = base64.b64encode(pwd_hash).decode("utf-8")
        if HAS_PASSLIB:
            return passlib.hash.bcrypt.verify(b64_pwd, self.password_hash)
        return False

    @staticmethod
    def hash_password(password: str) -> str:
        # Pre-hash with SHA256 and Base64 encode to stay under bcrypt's 72-byte limit
        import base64
        import hashlib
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
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        server_default=func.now(),
    )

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

@contextmanager
def _init_lock(db_path: str):
    """
    Exclusive cross-process lock held while creating/migrating the schema.

    The API, Streamlit and the seven workers all call init_db() at boot against the same bind-mounted
    file; without this they race on CREATE TABLE ("table ... already exists") and on the WAL switch
    ("database is locked"). flock works across containers sharing one host directory.
    """
    if db_path == ":memory:" or fcntl is None:
        yield
        return
    lock_path = f"{db_path}.init.lock"
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def init_db():
    db_path = get_sqlite_path() if _is_sqlite_url(get_database_url()) else ":memory:"
    with _init_lock(db_path):
        _init_db_locked()


def _init_db_locked():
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
