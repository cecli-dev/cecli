"""SQLite database schema and helpers for the Memorizer fact store.

Schema
------

Facts (id_fact INTEGER PRIMARY KEY, date TIMESTAMP, fact TEXT,
       score REAL NOT NULL DEFAULT 1.0,
       access_count INTEGER NOT NULL DEFAULT 0,
       last_accessed TIMESTAMP,
       last_reviewed TIMESTAMP,
       first_accessed TIMESTAMP,
       window_access_count INTEGER NOT NULL DEFAULT 0)
Tags  (id_tag  INTEGER PRIMARY KEY, tag TEXT UNIQUE)
FactTags (id_tag INTEGER, id_fact INTEGER, PRIMARY KEY (id_tag, id_fact))

A virtual FTS5 table (facts_fts) is kept in sync with the Facts table
for full-text search, and an optional sqlite-vec virtual table (facts_vec)
stores 384-dimensional cosine embeddings for semantic and hybrid RRF search.

Multi-process safety is achieved via WAL journal mode and BEGIN IMMEDIATE
transactions.
"""

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Optional

from cecli.helpers.embeddings import EMBEDDING_DIM, load_sqlite_vec

logger = logging.getLogger(__name__)

# Increment this when the schema changes in an incompatible way
SCHEMA_VERSION = 1

# Thread-local storage mapping resolved db_path -> sqlite3.Connection
_local = threading.local()

# Resolved DB paths already initialised in this process
_INIT_COMPLETED: set[Path] = set()


def get_schema_version() -> int:
    """Return the current schema version."""

    return SCHEMA_VERSION


def get_db_path(root: Path | str | None = None) -> Path:
    """Return the filesystem path of the SQLite database.

    If *root* is provided (e.g. ``coder.root``), the database lives at
    ``{root}/.cecli/memory.v{SCHEMA_VERSION}/cache.db``.  Otherwise the
    current working directory is used.
    """
    base = Path(root) if root is not None else Path.cwd()
    return base / ".cecli" / f"memory.v{SCHEMA_VERSION}" / "cache.db"


def is_vec_enabled(root: Path | str | None = None) -> bool:
    """Return whether the sqlite-vec extension is loaded for *root*."""
    db_path = get_db_path(root).resolve()
    vec_enabled: dict[Path, bool] | None = getattr(_local, "vec_enabled", None)

    if vec_enabled is None or db_path not in vec_enabled:
        _get_connection(root)
        vec_enabled = getattr(_local, "vec_enabled", {})

    return bool(vec_enabled.get(db_path, False))


def init_db(root: Path | str | None = None) -> None:
    """Create the schema (tables, indexes, FTS) if it does not exist.

    Also applies backward-compatible column migrations on existing databases.
    Runs once per resolved database path in this process.
    """
    global _INIT_COMPLETED

    # Handle legacy test fixtures that reset _INIT_COMPLETED = False
    if not isinstance(_INIT_COMPLETED, set):
        _INIT_COMPLETED = set()

    db_path = get_db_path(root).resolve()

    if db_path in _INIT_COMPLETED:
        return

    conn = _get_connection(root)

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS Facts (
            id_fact       INTEGER PRIMARY KEY AUTOINCREMENT,
            date          TIMESTAMP NOT NULL DEFAULT (datetime('now')),
            fact          TEXT NOT NULL,
            score         REAL NOT NULL DEFAULT 1.0,
            access_count  INTEGER NOT NULL DEFAULT 0,
            last_accessed TIMESTAMP,
            last_reviewed TIMESTAMP,
            first_accessed TIMESTAMP,
            window_access_count INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS Tags (
            id_tag INTEGER PRIMARY KEY AUTOINCREMENT,
            tag    TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS FactTags (
            id_tag  INTEGER NOT NULL REFERENCES Tags(id_tag),
            id_fact INTEGER NOT NULL REFERENCES Facts(id_fact),
            PRIMARY KEY (id_tag, id_fact)
        );

        CREATE TABLE IF NOT EXISTS MemoryMeta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
            fact,
            content='Facts',
            content_rowid='id_fact',
            tokenize='porter unicode61'
        );

        -- Triggers to keep FTS in sync
        CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON Facts BEGIN
            INSERT INTO facts_fts(rowid, fact) VALUES (new.id_fact, new.fact);
        END;

        CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON Facts BEGIN
            INSERT INTO facts_fts(facts_fts, rowid, fact) VALUES('delete', old.id_fact, old.fact);
        END;

        CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON Facts BEGIN
            INSERT INTO facts_fts(facts_fts, rowid, fact) VALUES('delete', old.id_fact, old.fact);
            INSERT INTO facts_fts(rowid, fact) VALUES (new.id_fact, new.fact);
        END;
        """)

    _migrate_facts_columns(conn)

    if is_vec_enabled(root):
        conn.execute(f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS facts_vec USING vec0(
                id_fact INTEGER PRIMARY KEY,
                embedding float[{EMBEDDING_DIM}] distance_metric=cosine
            );
            """)

    conn.commit()

    _INIT_COMPLETED.add(db_path)

    logger.debug("Memory DB initialised at %s", db_path)


def get_meta(root: Path | str | None, key: str) -> Optional[str]:
    """Read a value from the ``MemoryMeta`` key/value store."""

    init_db(root=root)
    conn = _get_connection(root=root)
    row = conn.execute("SELECT value FROM MemoryMeta WHERE key = ?", (key,)).fetchone()

    return row["value"] if row else None


def set_meta(root: Path | str | None, key: str, value: str) -> None:
    """Write a value into the ``MemoryMeta`` key/value store."""

    init_db(root=root)
    conn = _get_connection(root=root)

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(
            "INSERT OR REPLACE INTO MemoryMeta (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()

        raise


def _get_connection(root: Path | str | None = None) -> sqlite3.Connection:
    """Return a thread-local, write-optimised SQLite connection keyed by path."""
    db_path = get_db_path(root).resolve()
    conns: dict[Path, sqlite3.Connection] | None = getattr(_local, "conns", None)

    if conns is None:
        conns = {}
        _local.conns = conns

    vec_enabled: dict[Path, bool] | None = getattr(_local, "vec_enabled", None)

    if vec_enabled is None:
        vec_enabled = {}
        _local.vec_enabled = vec_enabled

    conn = conns.get(db_path)

    if conn is None:
        db_path.parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.execute("PRAGMA busy_timeout=10000;")
        # Simultaneous cold-start processes can race on switching journal_mode to WAL.
        for attempt in range(5):
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 4:
                    raise

                import time

                time.sleep(0.05 * (attempt + 1))
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.row_factory = sqlite3.Row

        vec_ok = False

        try:
            vec_ok = bool(load_sqlite_vec(conn))
        except Exception:
            logger.debug("sqlite-vec unavailable for %s", db_path, exc_info=True)

        conns[db_path] = conn
        vec_enabled[db_path] = vec_ok

    return conn


def _migrate_facts_columns(conn: sqlite3.Connection) -> None:
    """Add scoring and access-tracking columns to pre-existing Facts tables."""
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(Facts)").fetchall()}
    migrations = [
        ("score", "ALTER TABLE Facts ADD COLUMN score REAL NOT NULL DEFAULT 1.0"),
        (
            "access_count",
            "ALTER TABLE Facts ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0",
        ),
        ("last_accessed", "ALTER TABLE Facts ADD COLUMN last_accessed TIMESTAMP"),
        ("last_reviewed", "ALTER TABLE Facts ADD COLUMN last_reviewed TIMESTAMP"),
        ("first_accessed", "ALTER TABLE Facts ADD COLUMN first_accessed TIMESTAMP"),
        (
            "window_access_count",
            "ALTER TABLE Facts ADD COLUMN window_access_count INTEGER NOT NULL DEFAULT 0",
        ),
    ]

    for col_name, ddl in migrations:
        if col_name not in existing_columns:
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise


def _ensure_tags(cursor: sqlite3.Cursor, tags: list[str]) -> dict[str, int]:
    """Ensure every tag in *tags* exists in the Tags table.

    Returns a mapping ``{tag_name: id_tag}`` for all requested tags.
    """
    tag_ids: dict[str, int] = {}

    for t in tags:
        cursor.execute("INSERT OR IGNORE INTO Tags (tag) VALUES (?)", (t,))
        cursor.execute("SELECT id_tag FROM Tags WHERE tag = ?", (t,))
        row = cursor.fetchone()

        if row:
            tag_ids[t] = row["id_tag"]

    return tag_ids


def _link_fact_tags(
    cursor: sqlite3.Cursor, id_fact: int, tags: list[str], tag_ids: dict[str, int]
) -> None:
    """Link *id_fact* to each tag in *tags* via the FactTags table."""
    for t in tags:
        id_tag = tag_ids.get(t)

        if id_tag is not None:
            cursor.execute(
                "INSERT OR IGNORE INTO FactTags (id_tag, id_fact) VALUES (?, ?)",
                (id_tag, id_fact),
            )
