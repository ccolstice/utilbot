from __future__ import annotations

import os
import sqlite3
import logging
import time
from pathlib import Path

from src.utils.folder_emojis import random_folder_emoji

DATABASE_BACKEND = os.getenv("DATABASE_BACKEND", "sqlite").strip().lower()
DATABASE_FILE = Path(os.getenv("DATABASE_PATH", "data/bot.sqlite3"))
if DATABASE_BACKEND == "sqlite":
    DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)
elif DATABASE_BACKEND != "turso":
    raise RuntimeError("DATABASE_BACKEND must be 'sqlite' or 'turso'")


class _NamedRow:
    """sqlite3.Row-like access for DB-API drivers that return tuples."""
    def __init__(self, names, values):
        self._names = list(names)
        self._values = tuple(values)
        self._mapping = dict(zip(self._names, self._values))

    def __getitem__(self, key):
        return self._mapping[key] if isinstance(key, str) else self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._names


class _TursoCursor:
    def __init__(self, cursor):
        self._cursor = cursor
        description = getattr(cursor, "description", None) or ()
        self._names = [
            column[0] if isinstance(column, (tuple, list))
            else getattr(column, "name", column)
            for column in description
        ]
        self.rowcount = getattr(cursor, "rowcount", -1)
        self.lastrowid = getattr(cursor, "lastrowid", None)

    def fetchone(self):
        row = self._cursor.fetchone()
        return _NamedRow(self._names, row) if row is not None and self._names else row

    def fetchall(self):
        rows = self._cursor.fetchall()
        return [_NamedRow(self._names, row) for row in rows] if self._names else rows

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                break
            yield row


class _TursoConnection:
    """Small DB-API compatibility shim; queries go only to Turso, never local SQLite."""
    def __init__(self, connection):
        self._connection = connection

    def execute(self, sql, parameters=()):
        return _TursoCursor(self._connection.execute(sql, parameters))

    def executescript(self, script):
        # Use the serverless driver's pipeline so schema initialization runs
        # without keeping one remote transaction open across many requests.
        self._connection.executescript(script)

    def commit(self):
        self._connection.commit()

    def close(self):
        self._connection.close()

    def rollback(self):
        self._connection.rollback()


def get_connection():
    if DATABASE_BACKEND == "turso":
        url = os.getenv("TURSO_DATABASE_URL", "").strip()
        token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
        if not url or not token:
            raise RuntimeError("DATABASE_BACKEND=turso requires TURSO_DATABASE_URL and TURSO_AUTH_TOKEN; refusing local fallback")
        try:
            import turso_serverless
        except ImportError as exc:
            raise RuntimeError("Turso driver is missing. Rebuild the deployment with requirements.txt.") from exc
        split = os.getenv("BOT_ROLE", "").strip().lower() in {"utilbot", "secretary"}
        keepalive = os.getenv("TURSO_HTTP_KEEPALIVE", "1" if split else "0").strip().lower()
        if keepalive in {"1", "true", "yes", "on"}:
            from src.db.turso_http import connect
            return _TursoConnection(connect(url, token))
        return _TursoConnection(turso_serverless.connect(url, auth_token=token))
    conn = sqlite3.connect(DATABASE_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row["name"] == column for row in rows)


def _ensure_column(conn: sqlite3.Connection, table: str, column_sql: str):
    column_name = column_sql.split()[0]
    if not _column_exists(conn, table, column_name):
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_sql}")
        except Exception as exc:
            # The two Render roles may initialize the same database concurrently.
            # Only accept a verified duplicate, never swallow quota/network errors.
            if "duplicate column name" not in str(exc).lower() or not _column_exists(conn, table, column_name):
                raise


def init_db():
    conn = get_connection()
    try:
        if DATABASE_BACKEND == "turso":
            # Check actual read access before sending the full DDL pipeline.
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        _initialize_schema(conn)
    finally:
        conn.close()


def _initialize_schema(conn):
    if DATABASE_BACKEND == "turso":
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
        except Exception:
            # Turso does not implement every SQLite PRAGMA; keep the startup
            # explicit and rely on the database's configured FK behavior.
            logging.getLogger(__name__).warning("Turso did not accept PRAGMA foreign_keys; continuing with server defaults")
    else:
        conn.execute("PRAGMA foreign_keys = ON;")

    conn.executescript("""
    CREATE TABLE IF NOT EXISTS vault_folders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        archived_at TIMESTAMP DEFAULT NULL,
        UNIQUE(user_id, name)
    );

    CREATE TABLE IF NOT EXISTS vault_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        folder_id INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'text',
        content TEXT,
        ai_description TEXT,
        ai_tags TEXT,
        ai_previous_description TEXT,
        ai_previous_tags TEXT,
        ai_previous_ai_tags TEXT,
        ai_previous_content TEXT,
        ai_previous_transcript_text TEXT,
        ai_previous_manual_tag TEXT,
        ai_previous_content_set INTEGER NOT NULL DEFAULT 0,
        ai_previous_transcript_set INTEGER NOT NULL DEFAULT 0,
        ai_previous_manual_tag_set INTEGER NOT NULL DEFAULT 0,
        ai_pending_description TEXT,
        ai_pending_tags TEXT,
        ai_pending_transcript TEXT,
        ai_analysis_active INTEGER NOT NULL DEFAULT 0,
        tag TEXT,
        telegram_file_id TEXT,
        media_group_json TEXT,
        archive_chat_id INTEGER,
        archive_message_id INTEGER,
        archive_message_ids TEXT,
        item_state TEXT NOT NULL DEFAULT 'saved',
        dedupe_key TEXT,
        voice_duration INTEGER,
        transcript_text TEXT,
        transcript_status TEXT DEFAULT NULL,
        ocr_text TEXT,
        ocr_results_json TEXT NOT NULL DEFAULT '{}',
        ocr_pending_text TEXT,
        ocr_pending_image_index INTEGER,
        processing_started_at TIMESTAMP DEFAULT NULL,
        processing_completed_at TIMESTAMP DEFAULT NULL,
        sender_name TEXT,
        sender_username TEXT,
        is_forwarded INTEGER NOT NULL DEFAULT 0,
        source_chat_title TEXT,
        source_chat_id INTEGER,
        source_message_id INTEGER,
        file_name TEXT,
        file_size INTEGER,
        mime_type TEXT,
        width INTEGER,
        height INTEGER,
        duration INTEGER,
        media_type TEXT,
        manual_tag TEXT,
        link_url TEXT,
        link_domain TEXT,
        page_title TEXT,
        is_favorite INTEGER DEFAULT 0,
        favorited_at TIMESTAMP DEFAULT NULL,
        context_text TEXT,
        context_message_id INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(folder_id) REFERENCES vault_folders(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        due_at TIMESTAMP NOT NULL,
        repeat_minutes INTEGER DEFAULT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        completed_at TIMESTAMP DEFAULT NULL,
        last_notified_at TIMESTAMP DEFAULT NULL,
        next_retry_at TIMESTAMP DEFAULT NULL,
        retry_count INTEGER DEFAULT 0,
        delivery_failures INTEGER NOT NULL DEFAULT 0,
        source_item_id INTEGER DEFAULT NULL,
        note TEXT DEFAULT NULL
    );

    CREATE TABLE IF NOT EXISTS reminder_notifications (
        reminder_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (reminder_id, chat_id, message_id)
    );

    CREATE TABLE IF NOT EXISTS collections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, name)
    );

    CREATE TABLE IF NOT EXISTS collection_items (
        collection_id INTEGER NOT NULL,
        item_id INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(collection_id, item_id),
        FOREIGN KEY(collection_id) REFERENCES collections(id) ON DELETE CASCADE,
        FOREIGN KEY(item_id) REFERENCES vault_items(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS bot_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    );

    CREATE TABLE IF NOT EXISTS secretary_chats (
        business_connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        chat_type TEXT NOT NULL DEFAULT 'private',
        title TEXT,
        username TEXT,
        first_name TEXT,
        last_name TEXT,
        last_seen_at REAL NOT NULL,
        PRIMARY KEY (business_connection_id, chat_id)
    );

    CREATE TABLE IF NOT EXISTS secretary_sessions (
        owner_id INTEGER PRIMARY KEY,
        business_connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS secretary_ai_modes (
        business_connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        mode TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (business_connection_id, chat_id)
    );

    CREATE TABLE IF NOT EXISTS secretary_jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        business_connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER,
        payload TEXT NOT NULL DEFAULT '{}',
        next_at REAL NOT NULL,
        expires_at REAL,
        status TEXT NOT NULL DEFAULT 'active',
        created_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS secretary_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    );

    CREATE TABLE IF NOT EXISTS secretary_update_failures (
        update_id INTEGER PRIMARY KEY,
        payload TEXT NOT NULL,
        error TEXT,
        attempts INTEGER NOT NULL DEFAULT 1,
        dead_letter INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS secretary_message_snapshots (
        business_connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        sender_id INTEGER,
        sender_name TEXT,
        message_json TEXT NOT NULL,
        ignore_delete INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (business_connection_id, chat_id, message_id)
    );

    CREATE TABLE IF NOT EXISTS secretary_message_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_key TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        business_connection_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        sender_id INTEGER,
        sender_name TEXT,
        chat_title TEXT,
        old_message_json TEXT,
        new_message_json TEXT,
        created_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS rss_feeds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        title TEXT,
        latest_guid TEXT,
        etag TEXT,
        last_modified TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, url)
    );

    CREATE TABLE IF NOT EXISTS rss_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feed_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        guid TEXT NOT NULL,
        title TEXT,
        url TEXT,
        summary TEXT,
        published_at TEXT,
        saved_item_id INTEGER,
        notified INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(feed_id, guid),
        FOREIGN KEY(feed_id) REFERENCES rss_feeds(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS smart_searches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        query TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, name)
    );

    CREATE TABLE IF NOT EXISTS pending_media_group_parts (
        chat_id INTEGER NOT NULL,
        media_group_id TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        message_json TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(chat_id, media_group_id, message_id)
    );
    CREATE INDEX IF NOT EXISTS idx_pending_media_group_created
        ON pending_media_group_parts(created_at);

    CREATE TABLE IF NOT EXISTS agent_telegram_sessions (
        owner_user_id INTEGER PRIMARY KEY,
        telegram_user_id INTEGER NOT NULL,
        telegram_username TEXT,
        encrypted_session TEXT NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS agent_telegram_accounts (
        owner_user_id INTEGER NOT NULL,
        telegram_user_id INTEGER NOT NULL,
        telegram_username TEXT,
        first_name TEXT,
        encrypted_session TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, telegram_user_id)
    );

    CREATE TABLE IF NOT EXISTS agent_account_features (
        owner_user_id INTEGER NOT NULL,
        feature TEXT NOT NULL,
        telegram_user_id INTEGER NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, feature)
    );

    CREATE TABLE IF NOT EXISTS agent_selected_chats (
        owner_user_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        selected_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, chat_id)
    );

    CREATE TABLE IF NOT EXISTS agent_account_groups (
        owner_user_id INTEGER NOT NULL,
        account_user_id INTEGER NOT NULL,
        peer_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        monitor_enabled INTEGER NOT NULL DEFAULT 0,
        auto_analysis INTEGER NOT NULL DEFAULT 0,
        auto_archive INTEGER NOT NULL DEFAULT 0,
        archive_mode TEXT NOT NULL DEFAULT 'none',
        auto_reactions INTEGER NOT NULL DEFAULT 0,
        auto_memory INTEGER NOT NULL DEFAULT 0,
        backfill_days INTEGER NOT NULL DEFAULT 7,
        last_seen_message_id INTEGER NOT NULL DEFAULT 0,
        last_processed_message_id INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, account_user_id, peer_id)
    );

    CREATE TABLE IF NOT EXISTS agent_account_settings (
        owner_user_id INTEGER NOT NULL,
        account_user_id INTEGER NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, account_user_id, key)
    );

    CREATE TABLE IF NOT EXISTS agent_account_inbox (
        account_user_id INTEGER NOT NULL,
        peer_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        message_date REAL,
        sender_id INTEGER,
        media_type TEXT,
        status TEXT NOT NULL DEFAULT 'observed',
        analysis_status TEXT NOT NULL DEFAULT 'idle',
        analysis_label TEXT,
        analysis_reason TEXT,
        received_at REAL NOT NULL,
        reaction_status TEXT NOT NULL DEFAULT 'off',
        reaction_next_at REAL,
        PRIMARY KEY(account_user_id,peer_id,message_id)
    );

    CREATE TABLE IF NOT EXISTS agent_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS agent_ai_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_user_id INTEGER NOT NULL,
        request_kind TEXT NOT NULL,
        created_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS agent_groups (
        owner_user_id INTEGER NOT NULL,
        peer_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        peer_type TEXT NOT NULL DEFAULT 'group',
        enabled INTEGER NOT NULL DEFAULT 0,
        monitor_enabled INTEGER NOT NULL DEFAULT 0,
        auto_analysis INTEGER NOT NULL DEFAULT 0,
        auto_archive INTEGER NOT NULL DEFAULT 0,
        archive_mode TEXT NOT NULL DEFAULT 'none',
        auto_reactions INTEGER NOT NULL DEFAULT 0,
        auto_memory INTEGER NOT NULL DEFAULT 0,
        backfill_days INTEGER NOT NULL DEFAULT 7,
        last_seen_message_id INTEGER NOT NULL DEFAULT 0,
        last_processed_message_id INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, peer_id)
    );

    CREATE TABLE IF NOT EXISTS agent_tasks (
        id TEXT PRIMARY KEY,
        owner_user_id INTEGER NOT NULL,
        source_message_id INTEGER,
        task_type TEXT NOT NULL,
        scope_peer_id INTEGER,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL,
        lease_until REAL,
        lease_token TEXT,
        result_chat_id INTEGER,
        result_message_id INTEGER,
        last_error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE(owner_user_id, source_message_id)
    );

    CREATE TABLE IF NOT EXISTS agent_actions (
        idempotency_key TEXT PRIMARY KEY,
        owner_user_id INTEGER NOT NULL DEFAULT 0,
        action_type TEXT NOT NULL,
        source_peer_id INTEGER,
        source_message_id INTEGER,
        payload_json TEXT NOT NULL DEFAULT '{}',
        payload_hash TEXT NOT NULL,
        status TEXT NOT NULL,
        remote_message_id INTEGER,
        expires_at REAL,
        notification_chat_id INTEGER,
        notification_message_id INTEGER,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS agent_archive_refs (
        source_peer_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        archive_chat_id INTEGER NOT NULL,
        archive_message_id INTEGER,
        media_status TEXT NOT NULL DEFAULT 'text_only',
        copy_status TEXT NOT NULL DEFAULT 'pending',
        search_text TEXT,
        search_text_folded TEXT,
        source_date TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(source_peer_id, source_message_id)
    );

    CREATE TABLE IF NOT EXISTS agent_inbox (
        peer_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        message_date REAL,
        sender_id INTEGER,
        media_type TEXT,
        status TEXT NOT NULL DEFAULT 'observed',
        analysis_status TEXT NOT NULL DEFAULT 'idle',
        analysis_label TEXT,
        analysis_reason TEXT,
        received_at REAL NOT NULL,
        PRIMARY KEY(peer_id, message_id)
    );

    CREATE TABLE IF NOT EXISTS agent_memory_refs (
        scope_type TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        archive_chat_id INTEGER NOT NULL,
        archive_message_id INTEGER NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        tags_json TEXT NOT NULL DEFAULT '[]',
        created_at REAL NOT NULL,
        PRIMARY KEY(scope_type, scope_key, revision)
    );

    CREATE TABLE IF NOT EXISTS agent_digests (
        owner_user_id INTEGER NOT NULL,
        peer_id INTEGER NOT NULL,
        digest_day TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0,
        source_message_ids_json TEXT NOT NULL DEFAULT '[]',
        archive_message_id INTEGER,
        last_error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(owner_user_id, peer_id, digest_day)
    );

    CREATE TABLE IF NOT EXISTS agent_archive_config (
        owner_user_id INTEGER PRIMARY KEY,
        archive_chat_id INTEGER NOT NULL,
        archive_title TEXT NOT NULL,
        test_message_id INTEGER,
        updated_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS agent_worker_state (
        worker_name TEXT PRIMARY KEY,
        cursor_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_due
        ON agent_tasks(status, next_attempt_at, created_at);
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_owner
        ON agent_tasks(owner_user_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_agent_groups_monitor
        ON agent_groups(owner_user_id, monitor_enabled);
    CREATE INDEX IF NOT EXISTS idx_agent_archive_recent
        ON agent_archive_refs(source_peer_id, source_message_id DESC);
    CREATE INDEX IF NOT EXISTS idx_agent_archive_remote
        ON agent_archive_refs(archive_chat_id, archive_message_id);
    CREATE INDEX IF NOT EXISTS idx_agent_ai_requests_owner_time
        ON agent_ai_requests(owner_user_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_agent_inbox_recent
        ON agent_inbox(status, received_at);
    """)

    _ensure_column(conn, "vault_folders", "archived_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "agent_inbox", "analysis_status TEXT NOT NULL DEFAULT 'idle'")
    _ensure_column(conn, "agent_inbox", "analysis_label TEXT")
    _ensure_column(conn, "agent_inbox", "analysis_reason TEXT")
    _ensure_column(conn, "agent_groups", "auto_memory INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "agent_inbox", "reaction_status TEXT NOT NULL DEFAULT 'off'")
    _ensure_column(conn, "agent_inbox", "reaction_next_at REAL")
    migration = conn.execute(
        "SELECT value FROM agent_settings WHERE key='agent_account_profiles_migrated'"
    ).fetchone()
    if not migration:
        # Preserve the existing single-account configuration as the primary
        # account's initial profile. This is a one-time additive migration so
        # startup never rescans the legacy inbox after it has been copied.
        conn.execute(
            """INSERT OR IGNORE INTO agent_account_groups
           (owner_user_id,account_user_id,peer_id,title,enabled,monitor_enabled,auto_analysis,
            auto_archive,archive_mode,auto_reactions,auto_memory,backfill_days,
            last_seen_message_id,last_processed_message_id,updated_at)
           SELECT g.owner_user_id, COALESCE(s.telegram_user_id,g.owner_user_id), g.peer_id,g.title,
                  g.enabled,g.monitor_enabled,g.auto_analysis,g.auto_archive,g.archive_mode,
                  g.auto_reactions,g.auto_memory,g.backfill_days,g.last_seen_message_id,
                  g.last_processed_message_id,g.updated_at
           FROM agent_groups g
           LEFT JOIN agent_telegram_sessions s ON s.owner_user_id=g.owner_user_id
           WHERE EXISTS (SELECT 1 FROM agent_selected_chats c
                         WHERE c.owner_user_id=g.owner_user_id AND c.chat_id=g.peer_id)""")
        conn.execute(
            """INSERT OR IGNORE INTO agent_account_groups
           (owner_user_id,account_user_id,peer_id,title,enabled,monitor_enabled,updated_at)
           SELECT c.owner_user_id, COALESCE(s.telegram_user_id,c.owner_user_id), c.chat_id,c.title,1,0,c.selected_at
           FROM agent_selected_chats c
           LEFT JOIN agent_telegram_sessions s ON s.owner_user_id=c.owner_user_id""")
        conn.execute(
            """INSERT OR IGNORE INTO agent_account_inbox
           (account_user_id,peer_id,message_id,message_date,sender_id,media_type,status,
            analysis_status,analysis_label,analysis_reason,received_at,reaction_status,reaction_next_at)
           SELECT COALESCE(s.telegram_user_id,c.owner_user_id), i.peer_id,i.message_id,
                  i.message_date,i.sender_id,i.media_type,i.status,i.analysis_status,i.analysis_label,
                  i.analysis_reason,i.received_at,i.reaction_status,i.reaction_next_at
           FROM agent_inbox i
           JOIN agent_selected_chats c ON c.chat_id=i.peer_id
           LEFT JOIN agent_telegram_sessions s ON s.owner_user_id=c.owner_user_id""")
        conn.execute(
            """INSERT OR IGNORE INTO agent_account_settings
               (owner_user_id,account_user_id,key,value,updated_at)
               SELECT s.owner_user_id,s.telegram_user_id,a.key,a.value,a.updated_at
               FROM agent_telegram_sessions s CROSS JOIN agent_settings a
               WHERE a.key IN ('agent_reaction_target_user_id','agent_reaction_target_name',
                 'agent_reaction_target_enabled','agent_reaction_owner_enabled',
                 'agent_reaction_target_emojis','agent_reaction_owner_emojis',
                 'agent_reaction_target_every','agent_reaction_owner_every')""")
        conn.execute(
            "INSERT INTO agent_settings(key,value,updated_at) VALUES('agent_account_profiles_migrated','1',?) "
            "ON CONFLICT(key) DO UPDATE SET value='1',updated_at=excluded.updated_at",
            (time.time(),),
        )
    # Older in-flight work has NULL timestamps and keeps its original fallback.
    _ensure_column(conn, "agent_account_inbox", "analysis_started_at REAL")
    _ensure_column(conn, "agent_account_inbox", "reaction_started_at REAL")
    # The monitor polls these queues every few seconds. Without status-leading
    # indexes, each poll scans the entire inbox table and quickly exhausts
    # Turso's rows-read quota even when there is no queued work.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_inbox_analysis_queue "
        "ON agent_inbox(analysis_status, received_at, peer_id, message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_inbox_reaction_queue "
        "ON agent_inbox(reaction_status, received_at, peer_id, message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_inbox_received "
        "ON agent_inbox(received_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_inbox_sender_recent "
        "ON agent_inbox(sender_id, received_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_account_inbox_analysis_queue "
        "ON agent_account_inbox(account_user_id,analysis_status,received_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_account_inbox_reaction_queue "
        "ON agent_account_inbox(account_user_id,reaction_status,reaction_next_at,received_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_account_inbox_peer "
        "ON agent_account_inbox(account_user_id,peer_id,message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_account_inbox_archive_queue "
        "ON agent_account_inbox(account_user_id,status,received_at)"
    )
    _ensure_column(conn, "agent_actions", "owner_user_id INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "agent_actions", "payload_json TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(conn, "agent_actions", "expires_at REAL")
    _ensure_column(conn, "agent_actions", "notification_chat_id INTEGER")
    _ensure_column(conn, "agent_actions", "notification_message_id INTEGER")
    _ensure_column(conn, "vault_folders", "emoji TEXT")
    for row in conn.execute("SELECT id FROM vault_folders WHERE emoji IS NULL OR TRIM(emoji) = ''").fetchall():
        conn.execute("UPDATE vault_folders SET emoji = ? WHERE id = ?", (random_folder_emoji(), row["id"]))
    _ensure_column(conn, "vault_items", "tag TEXT")
    _ensure_column(conn, "vault_items", "telegram_file_id TEXT")
    _ensure_column(conn, "vault_items", "media_group_json TEXT")
    _ensure_column(conn, "vault_items", "archive_chat_id INTEGER")
    _ensure_column(conn, "vault_items", "archive_message_id INTEGER")
    _ensure_column(conn, "vault_items", "archive_message_ids TEXT")
    _ensure_column(conn, "vault_items", "item_state TEXT NOT NULL DEFAULT 'saved'")
    _ensure_column(conn, "vault_items", "dedupe_key TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_vault_items_user_dedupe "
        "ON vault_items(user_id, dedupe_key)"
    )
    _ensure_column(conn, "vault_items", "voice_duration INTEGER")
    _ensure_column(conn, "vault_items", "transcript_text TEXT")
    _ensure_column(conn, "vault_items", "transcript_status TEXT DEFAULT NULL")
    _ensure_column(conn, "vault_items", "ocr_text TEXT")
    _ensure_column(conn, "vault_items", "ocr_results_json TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(conn, "vault_items", "ocr_pending_text TEXT")
    _ensure_column(conn, "vault_items", "ocr_pending_image_index INTEGER")
    _ensure_column(conn, "vault_items", "processing_started_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "vault_items", "processing_completed_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "rss_entries", "notified INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "rss_feeds", "etag TEXT")
    _ensure_column(conn, "rss_feeds", "last_modified TEXT")
    _ensure_column(conn, "vault_items", "sender_name TEXT")
    _ensure_column(conn, "vault_items", "sender_username TEXT")
    _ensure_column(conn, "vault_items", "is_forwarded INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "vault_items", "source_chat_title TEXT")
    _ensure_column(conn, "vault_items", "source_chat_id INTEGER")
    _ensure_column(conn, "vault_items", "source_message_id INTEGER")
    _ensure_column(conn, "vault_items", "file_name TEXT")
    _ensure_column(conn, "vault_items", "file_size INTEGER")
    _ensure_column(conn, "vault_items", "mime_type TEXT")
    _ensure_column(conn, "vault_items", "width INTEGER")
    _ensure_column(conn, "vault_items", "height INTEGER")
    _ensure_column(conn, "vault_items", "duration INTEGER")
    _ensure_column(conn, "vault_items", "media_type TEXT")
    _ensure_column(conn, "vault_items", "manual_tag TEXT")
    _ensure_column(conn, "vault_items", "ai_description TEXT")
    _ensure_column(conn, "vault_items", "ai_tags TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_description TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_tags TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_ai_tags TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_content TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_transcript_text TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_manual_tag TEXT")
    _ensure_column(conn, "vault_items", "ai_previous_content_set INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "vault_items", "ai_previous_transcript_set INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "vault_items", "ai_previous_manual_tag_set INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "vault_items", "ai_pending_description TEXT")
    _ensure_column(conn, "vault_items", "ai_pending_tags TEXT")
    _ensure_column(conn, "vault_items", "ai_pending_transcript TEXT")
    _ensure_column(conn, "vault_items", "ai_analysis_active INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "vault_items", "link_url TEXT")
    _ensure_column(conn, "vault_items", "link_domain TEXT")
    _ensure_column(conn, "vault_items", "page_title TEXT")
    _ensure_column(conn, "vault_items", "is_favorite INTEGER DEFAULT 0")
    _ensure_column(conn, "vault_items", "favorited_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "vault_items", "context_text TEXT")
    _ensure_column(conn, "vault_items", "context_message_id INTEGER")
    _ensure_column(conn, "vault_items", "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
    _ensure_column(conn, "agent_archive_refs", "search_text_folded TEXT")
    _ensure_column(conn, "agent_archive_refs", "search_text TEXT")
    _ensure_column(conn, "agent_archive_refs", "source_date TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_archive_search_group "
        "ON agent_archive_refs(source_peer_id, copy_status, source_date DESC, source_message_id DESC)"
    )
    _ensure_column(conn, "reminders", "repeat_minutes INTEGER DEFAULT NULL")
    _ensure_column(conn, "reminders", "status TEXT NOT NULL DEFAULT 'pending'")
    _ensure_column(conn, "reminders", "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
    _ensure_column(conn, "reminders", "completed_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "reminders", "last_notified_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "reminders", "next_retry_at TIMESTAMP DEFAULT NULL")
    _ensure_column(conn, "reminders", "retry_count INTEGER DEFAULT 0")
    _ensure_column(conn, "reminders", "delivery_failures INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "reminders", "source_item_id INTEGER DEFAULT NULL")
    _ensure_column(conn, "reminders", "note TEXT DEFAULT NULL")

    conn.executescript("""
    CREATE INDEX IF NOT EXISTS idx_vault_items_user_folder
        ON vault_items(user_id, folder_id);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_kind
        ON vault_items(user_id, kind);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_tag
        ON vault_items(user_id, tag);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_content
        ON vault_items(user_id, content);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_transcript
        ON vault_items(user_id, transcript_text);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_created
        ON vault_items(user_id, created_at);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_page
        ON vault_items(user_id, id DESC);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_state
        ON vault_items(user_id, item_state, id DESC);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_favorite
        ON vault_items(user_id, is_favorite, favorited_at);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_manual_tag
        ON vault_items(user_id, manual_tag);

    CREATE INDEX IF NOT EXISTS idx_vault_items_user_link_domain
        ON vault_items(user_id, link_domain);

    CREATE INDEX IF NOT EXISTS idx_vault_folders_user_archived
        ON vault_folders(user_id, archived_at);

    CREATE INDEX IF NOT EXISTS idx_reminders_user_status_due_retry
        ON reminders(user_id, status, due_at, next_retry_at);

    CREATE INDEX IF NOT EXISTS idx_reminders_pending_deadline
        ON reminders(MAX(due_at, COALESCE(next_retry_at, due_at)))
        WHERE status='pending';

    CREATE INDEX IF NOT EXISTS idx_collections_user_name
        ON collections(user_id, name);

    CREATE INDEX IF NOT EXISTS idx_collection_items_item
        ON collection_items(item_id);

    CREATE INDEX IF NOT EXISTS idx_secretary_chats_recent
        ON secretary_chats(last_seen_at DESC);

    CREATE INDEX IF NOT EXISTS idx_secretary_jobs_due
        ON secretary_jobs(status, next_at);

    CREATE INDEX IF NOT EXISTS idx_secretary_message_events_recent
        ON secretary_message_events(event_type, created_at DESC);
    """)

    # Keep the existing primary session visible in the account manager without
    # changing or re-encrypting its legacy storage.
    conn.execute(
        """INSERT OR IGNORE INTO agent_telegram_accounts
           (owner_user_id,telegram_user_id,telegram_username,encrypted_session,enabled,created_at,updated_at)
           SELECT owner_user_id,telegram_user_id,telegram_username,encrypted_session,1,updated_at,updated_at
           FROM agent_telegram_sessions"""
    )

    # Retire the previous per-group mode that reacted to every sender. The new
    # targeted reaction modes must start with an empty queue so no old messages
    # receive an unexpected reaction after deployment.
    reaction_migration = conn.execute(
        "SELECT value FROM agent_settings WHERE key='agent_reaction_target_migration_v1'"
    ).fetchone()
    if not reaction_migration:
        conn.execute("UPDATE agent_groups SET auto_reactions=0 WHERE auto_reactions<>0")
        conn.execute(
            "UPDATE agent_inbox SET reaction_status='off', reaction_next_at=NULL WHERE reaction_status='queued'"
        )
        conn.execute(
            "INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_reaction_target_migration_v1', '1', ?)",
            (time.time(),),
        )

    # Turn off every previously enabled automatic reaction mode and discard
    # queued sends once, so this redesign starts paused after deployment.
    reaction_reset = conn.execute(
        "SELECT value FROM agent_settings WHERE key='agent_reaction_feature_reset_v1'"
    ).fetchone()
    if not reaction_reset:
        now = time.time()
        for key in ("agent_reaction_target_enabled", "agent_reaction_owner_enabled"):
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, '0', ?)
                   ON CONFLICT(key) DO UPDATE SET value='0', updated_at=excluded.updated_at""",
                (key, now),
            )
        conn.execute(
            "UPDATE agent_inbox SET reaction_status='off', reaction_next_at=NULL "
            "WHERE reaction_status IN ('queued', 'sending')"
        )
        conn.execute(
            "INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_reaction_feature_reset_v1', '1', ?)",
            (now,),
        )

    conn.commit()


def create_sqlite_snapshot(destination: Path) -> None:
    """Write a consistent portable SQLite snapshot of the configured database."""
    if DATABASE_BACKEND == "sqlite":
        source = sqlite3.connect(str(DATABASE_FILE))
        target = sqlite3.connect(str(destination))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return

    conn = get_connection()
    target = sqlite3.connect(str(destination))
    try:
        objects = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'view' THEN 2 ELSE 3 END"
        ).fetchall()
        table_names = [row["name"] for row in objects if row["type"] == "table"]
        for row in objects:
            if row["type"] == "table":
                target.execute(row["sql"])
        for table in table_names:
            quoted = '"' + table.replace('"', '""') + '"'
            cursor = conn.execute(f"SELECT * FROM {quoted}")
            rows = cursor.fetchall()
            if not rows:
                continue
            columns = rows[0].keys() if hasattr(rows[0], "keys") else cursor._names
            marks = ",".join("?" for _ in columns)
            target.executemany(f"INSERT INTO {quoted} VALUES ({marks})", [tuple(row) for row in rows])
        for row in objects:
            if row["type"] != "table":
                target.execute(row["sql"])
        target.commit()
    finally:
        target.close()
        conn.close()


def restore_from_sqlite_snapshot(source_path: Path) -> None:
    """Restore a validated SQLite snapshot into the active backend."""
    if DATABASE_BACKEND == "sqlite":
        source = sqlite3.connect(str(source_path))
        destination = sqlite3.connect(str(DATABASE_FILE))
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        return

    source = sqlite3.connect(str(source_path))
    source.row_factory = sqlite3.Row
    remote = get_connection()
    try:
        objects = source.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'view' THEN 2 ELSE 3 END"
        ).fetchall()
        try:
            remote.execute("PRAGMA foreign_keys = OFF")
        except Exception:
            pass
        remote.execute("BEGIN")
        existing_views = remote.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()
        existing = remote.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        for row in existing_views:
            name = row["name"]
            quoted = '"' + name.replace('"', '""') + '"'
            remote.execute(f"DROP VIEW IF EXISTS {quoted}")
        for row in reversed(existing):
            name = row["name"]
            quoted = '"' + name.replace('"', '""') + '"'
            remote.execute(f"DROP TABLE IF EXISTS {quoted}")
        for row in objects:
            if row["type"] == "table":
                remote.execute(row["sql"])
        for row in objects:
            if row["type"] == "table":
                name = row["name"]
                quoted = '"' + name.replace('"', '""') + '"'
                columns = [column[1] for column in source.execute(f"PRAGMA table_info({quoted})").fetchall()]
                marks = ",".join("?" for _ in columns)
                for values in source.execute(f"SELECT * FROM {quoted}"):
                    remote.execute(f"INSERT INTO {quoted} VALUES ({marks})", tuple(values))
        for row in objects:
            if row["type"] != "table":
                remote.execute(row["sql"])
        remote.commit()
    except Exception:
        try:
            remote.rollback()
        except Exception:
            logging.getLogger(__name__).exception("Turso rollback failed after restore error")
        raise
    finally:
        source.close()
        remote.close()
