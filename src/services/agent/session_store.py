"""Encrypted persistence for the owner's Telegram user session and group list."""

from __future__ import annotations

import base64
import os
import time
from datetime import datetime, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.db.database import get_connection
from src.services.agent.reaction_emoji import (
    DEFAULT_OWNER_REACTIONS,
    DEFAULT_TARGET_REACTIONS,
    parse_reaction_emoji_list,
)

_SESSION_AAD = b"utilbot-agent-telegram-session:v1"
_INBOX_MAX_ROWS = 5000
# COUNT(*) scans the inbox on remote Turso. Keep the cap approximate and check
# hourly; pending work is never trimmed, and new rows trigger a fresh check.
_INBOX_TRIM_CHECK_INTERVAL_SECONDS = 60 * 60
_last_inbox_trim_check = 0.0
AGENT_ACCOUNT_LIMIT = 10
AGENT_ACCOUNT_FEATURES = {
    "monitor", "reactions", "archive", "analysis", "replies", "memory",
}


class AgentSessionDecryptionError(RuntimeError):
    """Stored credential is intact but cannot be opened with the configured key."""


def decode_session_key(encoded_key: str) -> bytes:
    value = (encoded_key or "").strip()
    if not value:
        raise RuntimeError("AGENT_SESSION_ENCRYPTION_KEY is not configured.")
    padded = value + "=" * (-len(value) % 4)
    try:
        key = base64.b64decode(padded, altchars=b"-_", validate=True)
    except Exception as exc:
        raise RuntimeError("AGENT_SESSION_ENCRYPTION_KEY must be URL-safe base64 for 32 random bytes.") from exc
    if len(key) != 32:
        raise RuntimeError("AGENT_SESSION_ENCRYPTION_KEY must decode to exactly 32 bytes.")
    return key


def encrypt_session(session_string: str, encoded_key: str) -> str:
    if not isinstance(session_string, str) or not session_string or len(session_string) > 8192:
        raise ValueError("Telethon session is empty or unexpectedly large.")
    nonce = os.urandom(12)
    ciphertext = AESGCM(decode_session_key(encoded_key)).encrypt(nonce, session_string.encode("utf-8"), _SESSION_AAD)
    envelope = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii").rstrip("=")
    return f"v1.{envelope}"


def decrypt_session(envelope: str, encoded_key: str) -> str:
    if not isinstance(envelope, str) or not envelope.startswith("v1."):
        raise AgentSessionDecryptionError("Stored Telegram session has an unsupported envelope version.")
    payload = envelope[3:]
    padded = payload + "=" * (-len(payload) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        if len(raw) < 12 + 16:
            raise ValueError("truncated envelope")
        plaintext = AESGCM(decode_session_key(encoded_key)).decrypt(raw[:12], raw[12:], _SESSION_AAD)
        session = plaintext.decode("utf-8")
    except InvalidTag as exc:
        raise AgentSessionDecryptionError(
            "Stored Telegram session could not be decrypted; check the encryption key."
        ) from exc
    except RuntimeError:
        raise
    except Exception as exc:
        raise AgentSessionDecryptionError("Stored Telegram session envelope is invalid.") from exc
    if not session:
        raise AgentSessionDecryptionError("Stored Telegram session is empty.")
    return session


def _trim_agent_inbox(conn) -> None:
    """Trim only terminal inbox rows; preserve work that may still need recovery."""
    global _last_inbox_trim_check
    now = time.monotonic()
    if now - _last_inbox_trim_check < _INBOX_TRIM_CHECK_INTERVAL_SECONDS:
        return
    _last_inbox_trim_check = now
    count_row = conn.execute("SELECT COUNT(*) AS row_count FROM agent_inbox").fetchone()
    excess = max(0, int(count_row["row_count"] or 0) - _INBOX_MAX_ROWS)
    if not excess:
        return
    conn.execute(
        """DELETE FROM agent_inbox WHERE rowid IN (
               SELECT i.rowid FROM agent_inbox i
               LEFT JOIN agent_archive_refs a
                 ON a.source_peer_id=i.peer_id AND a.source_message_id=i.message_id
               WHERE i.status NOT IN ('archive_pending', 'archive_uncertain')
                 AND i.analysis_status NOT IN ('queued', 'processing')
                 AND i.reaction_status NOT IN ('queued', 'sending')
                 AND NOT (i.analysis_status='classified' AND i.analysis_label='DIGEST')
                 AND (a.copy_status IS NULL OR a.copy_status IN ('copied', 'skipped'))
               ORDER BY i.received_at ASC LIMIT ?
           )""",
        (excess,),
    )


def _clear_unneeded_queued_analysis(conn, owner_user_id: int, peer_id: int) -> None:
    """Release queued rows when no enabled feature will consume their analysis."""
    modes = conn.execute(
        """SELECT auto_analysis, auto_memory, archive_mode FROM agent_groups
           WHERE owner_user_id=? AND peer_id=? AND enabled=1""",
        (int(owner_user_id), int(peer_id)),
    ).fetchone()
    if modes and (bool(modes["auto_analysis"]) or bool(modes["auto_memory"])
                  or str(modes["archive_mode"] or "none") == "important"):
        return
    conn.execute(
        """UPDATE agent_inbox SET analysis_status='idle', analysis_reason=NULL
           WHERE peer_id=? AND analysis_status='queued'""",
        (int(peer_id),),
    )


class AgentSessionStore:
    def __init__(self, encryption_key: str):
        self._encryption_key = encryption_key

    @staticmethod
    def selected_group_settings(owner_user_id: int) -> list[dict[str, object]]:
        """Return the owner's selected groups and their controls in one local DB read."""
        conn = get_connection()
        try:
            rows = conn.execute(
                """SELECT s.chat_id, s.title, COALESCE(g.enabled, 1) AS enabled,
                          COALESCE(g.monitor_enabled, 0) AS monitor_enabled,
                          COALESCE(g.archive_mode, 'none') AS archive_mode,
                          COALESCE(g.auto_analysis, 0) AS auto_analysis,
                          COALESCE(g.auto_memory, 0) AS auto_memory
                   FROM agent_selected_chats s
                   LEFT JOIN agent_groups g
                     ON g.owner_user_id=s.owner_user_id AND g.peer_id=s.chat_id
                   WHERE s.owner_user_id=?
                   ORDER BY LOWER(s.title), s.chat_id LIMIT 300""",
                (int(owner_user_id),),
            ).fetchall()
            return [
                {"chat_id": int(row["chat_id"]), "title": str(row["title"] or "Группа"),
                 "enabled": bool(row["enabled"]), "monitor_enabled": bool(row["monitor_enabled"]),
                 "archive_mode": str(row["archive_mode"] or "none"),
                 "auto_analysis": bool(row["auto_analysis"]), "auto_memory": bool(row["auto_memory"])}
                for row in rows
            ]
        finally:
            conn.close()

    def load_session(self, owner_user_id: int) -> str | None:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT encrypted_session FROM agent_telegram_sessions WHERE owner_user_id = ?",
                (int(owner_user_id),),
            ).fetchone()
            if row is None:
                return None
            return decrypt_session(row["encrypted_session"], self._encryption_key)
        finally:
            conn.close()

    def save_session(self, owner_user_id: int, telegram_user_id: int, username: str | None, session_string: str) -> None:
        encrypted = encrypt_session(session_string, self._encryption_key)
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_telegram_sessions
                   (owner_user_id, telegram_user_id, telegram_username, encrypted_session, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(owner_user_id) DO UPDATE SET
                     telegram_user_id = excluded.telegram_user_id,
                     telegram_username = excluded.telegram_username,
                     encrypted_session = excluded.encrypted_session,
                     updated_at = excluded.updated_at""",
                (int(owner_user_id), int(telegram_user_id), (username or "")[:64] or None, encrypted, time.time()),
            )
            conn.execute(
                """INSERT INTO agent_telegram_accounts
                   (owner_user_id,telegram_user_id,telegram_username,encrypted_session,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,1,?,?)
                   ON CONFLICT(owner_user_id,telegram_user_id) DO UPDATE SET
                     telegram_username=excluded.telegram_username,encrypted_session=excluded.encrypted_session,
                     enabled=1,updated_at=excluded.updated_at""",
                (int(owner_user_id), int(telegram_user_id), (username or "")[:64] or None,
                 encrypted, time.time(), time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    def save_linked_account(
        self, owner_user_id: int, telegram_user_id: int, username: str | None,
        first_name: str | None, session_string: str,
    ) -> None:
        owner_user_id, telegram_user_id = int(owner_user_id), int(telegram_user_id)
        if owner_user_id == telegram_user_id:
            raise ValueError("The primary owner account is already connected.")
        encrypted = encrypt_session(session_string, self._encryption_key)
        now = time.time()
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            primary = conn.execute(
                "SELECT telegram_user_id FROM agent_telegram_sessions WHERE owner_user_id=?",
                (owner_user_id,),
            ).fetchone()
            if primary and int(primary["telegram_user_id"]) == telegram_user_id:
                raise ValueError("This Telegram account is already connected as the primary account.")
            existing = conn.execute(
                "SELECT 1 FROM agent_telegram_accounts WHERE owner_user_id=? AND telegram_user_id=?",
                (owner_user_id, telegram_user_id),
            ).fetchone()
            if existing:
                raise ValueError("Этот Telegram-аккаунт уже подключён.")
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM agent_telegram_accounts WHERE owner_user_id=?",
                (owner_user_id,),
            ).fetchone()
            # Migrate/represent the existing primary session in the same list.
            if primary and not conn.execute(
                "SELECT 1 FROM agent_telegram_accounts WHERE owner_user_id=? AND telegram_user_id=?",
                (owner_user_id, int(primary["telegram_user_id"])),
            ).fetchone():
                conn.execute(
                    "INSERT INTO agent_telegram_accounts(owner_user_id,telegram_user_id,telegram_username,encrypted_session,enabled,created_at,updated_at) "
                    "SELECT owner_user_id,telegram_user_id,telegram_username,encrypted_session,1,updated_at,updated_at "
                    "FROM agent_telegram_sessions WHERE owner_user_id=?",
                    (owner_user_id,),
                )
                count = conn.execute(
                    "SELECT COUNT(*) AS n FROM agent_telegram_accounts WHERE owner_user_id=?",
                    (owner_user_id,),
                ).fetchone()
            if int(count["n"] or 0) >= AGENT_ACCOUNT_LIMIT:
                raise ValueError(f"Можно подключить не больше {AGENT_ACCOUNT_LIMIT} Telegram-аккаунтов.")
            conn.execute(
                """INSERT INTO agent_telegram_accounts
                   (owner_user_id,telegram_user_id,telegram_username,first_name,encrypted_session,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,1,?,?)
                   ON CONFLICT(owner_user_id,telegram_user_id) DO UPDATE SET
                     telegram_username=excluded.telegram_username, first_name=excluded.first_name,
                     encrypted_session=excluded.encrypted_session, enabled=1, updated_at=excluded.updated_at""",
                (owner_user_id, telegram_user_id, (username or "")[:64] or None,
                 (first_name or "")[:128] or None, encrypted, now, now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def load_linked_session(
        self, owner_user_id: int, telegram_user_id: int, *, include_disabled: bool = False,
    ) -> str | None:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT encrypted_session FROM agent_telegram_accounts WHERE owner_user_id=? AND telegram_user_id=? "
                + ("" if include_disabled else "AND enabled=1"),
                (int(owner_user_id), int(telegram_user_id)),
            ).fetchone()
            if row is None:
                return None
            return decrypt_session(row["encrypted_session"], self._encryption_key)
        finally:
            conn.close()

    @staticmethod
    def list_telegram_accounts(owner_user_id: int) -> list[dict[str, object]]:
        owner_user_id = int(owner_user_id)
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT telegram_user_id,telegram_username,first_name,enabled,created_at,updated_at "
                "FROM agent_telegram_accounts WHERE owner_user_id=? ORDER BY created_at,telegram_user_id",
                (owner_user_id,),
            ).fetchall()
            accounts = [{key: row[key] for key in row.keys()} for row in rows]
            if not accounts:
                primary = conn.execute(
                    "SELECT telegram_user_id,telegram_username,updated_at FROM agent_telegram_sessions WHERE owner_user_id=?",
                    (owner_user_id,),
                ).fetchone()
                if primary:
                    accounts.append({
                        "telegram_user_id": int(primary["telegram_user_id"]),
                        "telegram_username": primary["telegram_username"], "first_name": None,
                        "enabled": 1, "created_at": primary["updated_at"],
                        "updated_at": primary["updated_at"],
                    })
            return accounts
        finally:
            conn.close()

    @staticmethod
    def remove_linked_account(owner_user_id: int, telegram_user_id: int) -> bool:
        owner_user_id, telegram_user_id = int(owner_user_id), int(telegram_user_id)
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            primary = conn.execute(
                "SELECT telegram_user_id FROM agent_telegram_sessions WHERE owner_user_id=?",
                (owner_user_id,),
            ).fetchone()
            if telegram_user_id == owner_user_id or (primary and int(primary["telegram_user_id"]) == telegram_user_id):
                raise ValueError("Основной аккаунт нельзя удалить из списка дополнительных аккаунтов.")
            cur = conn.execute(
                "DELETE FROM agent_telegram_accounts WHERE owner_user_id=? AND telegram_user_id=?",
                (owner_user_id, telegram_user_id),
            )
            conn.execute(
                "DELETE FROM agent_account_features WHERE owner_user_id=? AND telegram_user_id=?",
                (owner_user_id, telegram_user_id),
            )
            conn.commit()
            return cur.rowcount == 1
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def set_linked_account_enabled(owner_user_id: int, telegram_user_id: int, enabled: bool) -> bool:
        owner_user_id, telegram_user_id = int(owner_user_id), int(telegram_user_id)
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            primary = conn.execute(
                "SELECT telegram_user_id FROM agent_telegram_sessions WHERE owner_user_id=?",
                (owner_user_id,),
            ).fetchone()
            if telegram_user_id == owner_user_id or (primary and int(primary["telegram_user_id"]) == telegram_user_id):
                raise ValueError("Основной аккаунт нельзя выключить как дополнительный.")
            cur = conn.execute(
                "UPDATE agent_telegram_accounts SET enabled=?,updated_at=? WHERE owner_user_id=? AND telegram_user_id=?",
                (1 if enabled else 0, time.time(), owner_user_id, telegram_user_id),
            )
            if not enabled:
                conn.execute(
                    "DELETE FROM agent_account_features WHERE owner_user_id=? AND telegram_user_id=?",
                    (owner_user_id, telegram_user_id),
                )
            conn.commit()
            return cur.rowcount == 1
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def account_for_feature(owner_user_id: int, feature: str) -> int:
        if feature not in AGENT_ACCOUNT_FEATURES:
            raise ValueError("Unknown Secretary Agent account feature.")
        owner_user_id = int(owner_user_id)
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT telegram_user_id FROM agent_account_features WHERE owner_user_id=? AND feature=?",
                (owner_user_id, feature),
            ).fetchone()
            account_id = int(row["telegram_user_id"]) if row else owner_user_id
            exists = conn.execute(
                "SELECT 1 FROM agent_telegram_accounts WHERE owner_user_id=? AND telegram_user_id=? AND enabled=1",
                (owner_user_id, account_id),
            ).fetchone()
            if exists:
                return account_id
            primary = conn.execute(
                "SELECT telegram_user_id FROM agent_telegram_sessions WHERE owner_user_id=?",
                (owner_user_id,),
            ).fetchone()
            if primary and int(primary["telegram_user_id"]) == account_id:
                return account_id
            return owner_user_id
        finally:
            conn.close()

    @staticmethod
    def account_feature_assignments(owner_user_id: int) -> dict[str, int]:
        """Return all account assignments in one read for the Secretary controls."""
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT feature, telegram_user_id FROM agent_account_features WHERE owner_user_id=?",
                (int(owner_user_id),),
            ).fetchall()
            assignments = {str(row["feature"]): int(row["telegram_user_id"]) for row in rows}
            return {feature: assignments.get(feature, int(owner_user_id)) for feature in AGENT_ACCOUNT_FEATURES}
        finally:
            conn.close()

    @staticmethod
    def set_account_feature(owner_user_id: int, feature: str, telegram_user_id: int) -> None:
        if feature not in AGENT_ACCOUNT_FEATURES:
            raise ValueError("Unknown Secretary Agent account feature.")
        owner_user_id, telegram_user_id = int(owner_user_id), int(telegram_user_id)
        conn = get_connection()
        try:
            linked = conn.execute(
                "SELECT 1 FROM agent_telegram_accounts WHERE owner_user_id=? AND telegram_user_id=? AND enabled=1",
                (owner_user_id, telegram_user_id),
            ).fetchone()
            primary = conn.execute(
                "SELECT 1 FROM agent_telegram_sessions WHERE owner_user_id=? AND telegram_user_id=?",
                (owner_user_id, telegram_user_id),
            ).fetchone()
            if not linked and not primary:
                raise ValueError("Аккаунт не подключён или отключён.")
            if telegram_user_id == owner_user_id or primary:
                conn.execute(
                    "DELETE FROM agent_account_features WHERE owner_user_id=? AND feature=?",
                    (owner_user_id, feature),
                )
            else:
                conn.execute(
                    "INSERT INTO agent_account_features(owner_user_id,feature,telegram_user_id,updated_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(owner_user_id,feature) DO UPDATE SET telegram_user_id=excluded.telegram_user_id,updated_at=excluded.updated_at",
                    (owner_user_id, feature, telegram_user_id, time.time()),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def delete_session(owner_user_id: int) -> bool:
        conn = get_connection()
        try:
            cursor = conn.execute(
                "DELETE FROM agent_telegram_sessions WHERE owner_user_id=?", (int(owner_user_id),),
            )
            conn.execute("DELETE FROM agent_telegram_accounts WHERE owner_user_id=?", (int(owner_user_id),))
            conn.execute("DELETE FROM agent_account_features WHERE owner_user_id=?", (int(owner_user_id),))
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    @staticmethod
    def disable_group_modes(owner_user_id: int, peer_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_groups SET monitor_enabled=0, auto_analysis=0, auto_archive=0, "
                "archive_mode='none', auto_reactions=0, auto_memory=0, updated_at=? "
                "WHERE owner_user_id=? AND peer_id=?",
                (time.time(), int(owner_user_id), int(peer_id)),
            )
            conn.execute("UPDATE agent_inbox SET reaction_status='off' WHERE peer_id=?", (int(peer_id),))
            conn.execute(
                "UPDATE agent_tasks SET status='cancelled', lease_until=NULL, lease_token=NULL, updated_at=? "
                "WHERE owner_user_id=? AND task_type='archive_backfill' AND scope_peer_id=? "
                "AND status IN ('queued','processing')",
                (time.time(), int(owner_user_id), int(peer_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def disable_all_modes(owner_user_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_groups SET monitor_enabled=0, auto_analysis=0, auto_archive=0, "
                "archive_mode='none', auto_reactions=0, auto_memory=0, updated_at=? "
                "WHERE owner_user_id=?",
                (time.time(), int(owner_user_id)),
            )
            conn.execute("UPDATE agent_inbox SET reaction_status='off'")
            conn.execute(
                "UPDATE agent_tasks SET status='cancelled', lease_until=NULL, lease_token=NULL, updated_at=? "
                "WHERE owner_user_id=? AND status IN ('queued','processing')",
                (time.time(), int(owner_user_id)),
            )
            conn.execute(
                "INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_emergency_stop', '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at",
                (time.time(),),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def clear_group_data(owner_user_id: int, peer_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM agent_archive_refs WHERE source_peer_id=?", (int(peer_id),))
            conn.execute(
                "DELETE FROM agent_inbox WHERE peer_id=?", (int(peer_id),),
            )
            conn.execute("DELETE FROM agent_digests WHERE owner_user_id=? AND peer_id=?",
                         (int(owner_user_id), int(peer_id)))
            conn.execute(
                "DELETE FROM agent_tasks WHERE owner_user_id=? AND task_type='archive_backfill' AND scope_peer_id=?",
                (int(owner_user_id), int(peer_id)),
            )
            conn.execute("DELETE FROM agent_actions WHERE owner_user_id=? AND source_peer_id=?",
                         (int(owner_user_id), int(peer_id)))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def clear_all_agent_data(owner_user_id: int) -> None:
        conn = get_connection()
        try:
            for table, owner_column in (
                ("agent_selected_chats", "owner_user_id"), ("agent_groups", "owner_user_id"),
                ("agent_tasks", "owner_user_id"), ("agent_actions", "owner_user_id"),
                ("agent_archive_config", "owner_user_id"), ("agent_digests", "owner_user_id"),
                ("agent_ai_requests", "owner_user_id"), ("agent_telegram_sessions", "owner_user_id"),
                ("agent_telegram_accounts", "owner_user_id"), ("agent_account_features", "owner_user_id"),
            ):
                conn.execute(f"DELETE FROM {table} WHERE {owner_column}=?", (int(owner_user_id),))
            conn.execute("DELETE FROM agent_archive_refs")
            conn.execute("DELETE FROM agent_memory_refs")
            conn.execute("DELETE FROM agent_inbox")
            conn.execute("DELETE FROM agent_settings WHERE key LIKE 'agent_%'")
            conn.execute("DELETE FROM agent_worker_state WHERE worker_name LIKE 'agent_%'")
            conn.execute(
                "INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_emergency_stop', '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at",
                (time.time(),),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def emergency_stopped() -> bool:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM agent_settings WHERE key='agent_emergency_stop'").fetchone()
            return bool(row and str(row["value"]) == "1")
        finally:
            conn.close()

    @staticmethod
    def set_emergency_stop(stopped: bool) -> bool:
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_emergency_stop', ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                ("1" if stopped else "0", time.time()),
            )
            if stopped:
                conn.execute(
                    "UPDATE agent_inbox SET reaction_status='off' WHERE reaction_status='queued'",
                )
            conn.commit()
            return bool(stopped)
        finally:
            conn.close()

    @staticmethod
    def scheduled_summaries_enabled() -> bool:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM agent_settings WHERE key='agent_scheduled_summaries'").fetchone()
            return bool(row and str(row["value"]) == "1")
        finally:
            conn.close()

    @staticmethod
    def set_scheduled_summaries_enabled(enabled: bool) -> bool:
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_scheduled_summaries', ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                ("1" if enabled else "0", time.time()),
            )
            conn.commit()
            return bool(enabled)
        finally:
            conn.close()

    @staticmethod
    def request_budget_enabled() -> bool:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM agent_settings WHERE key='agent_request_budget_enabled'").fetchone()
            # Safe by default: a fresh deployment must not silently run the
            # automatic SIWC queue without daily/hourly request limits.
            return True if row is None else str(row["value"]) == "1"
        finally:
            conn.close()

    @staticmethod
    def reserve_archive_media_bytes(owner_user_id: int, amount: int, daily_limit: int) -> bool:
        """Atomically reserve today's automatic archive upload allowance."""
        amount, daily_limit = int(amount), int(daily_limit)
        if amount <= 0 or daily_limit <= 0 or amount > daily_limit:
            return False
        key = f"agent_archive_media_bytes:{int(owner_user_id)}:{datetime.now(timezone.utc).date().isoformat()}"
        conn = get_connection()
        try:
            row = conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     value=CAST(agent_settings.value AS INTEGER)+?, updated_at=excluded.updated_at
                   WHERE CAST(agent_settings.value AS INTEGER)+? <= ?
                   RETURNING value""",
                (key, str(amount), time.time(), amount, amount, daily_limit),
            ).fetchone()
            conn.commit()
            return row is not None
        finally:
            conn.close()

    @staticmethod
    def set_request_budget_enabled(enabled: bool) -> bool:
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_request_budget_enabled', ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                ("1" if enabled else "0", time.time()),
            )
            conn.commit()
            return bool(enabled)
        finally:
            conn.close()

    @staticmethod
    def owner_interests() -> str:
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM agent_settings WHERE key='agent_owner_interests'").fetchone()
            return str(row["value"] or "")[:800] if row else ""
        finally:
            conn.close()

    @staticmethod
    def set_owner_interests(value: str) -> str:
        clean = " ".join((value or "").split())[:800]
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_owner_interests', ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (clean, time.time()),
            )
            conn.commit()
            return clean
        finally:
            conn.close()

    @staticmethod
    def reaction_preferences(owner_user_id: int) -> dict[str, object]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT key, value FROM agent_settings WHERE key IN (?, ?, ?, ?, ?, ?, ?, ?)",
                ("agent_reaction_target_user_id", "agent_reaction_target_name",
                 "agent_reaction_target_enabled", "agent_reaction_owner_enabled",
                 "agent_reaction_target_emojis", "agent_reaction_owner_emojis",
                 "agent_reaction_target_every", "agent_reaction_owner_every"),
            ).fetchall()
            values = {str(row["key"]): str(row["value"]) for row in rows}
            try:
                target_id = int(values.get("agent_reaction_target_user_id", ""))
            except ValueError:
                target_id = None
            def read_frequency(feature: str) -> int:
                try:
                    return max(1, min(20, int(values.get(f"agent_reaction_{feature}_every", "1") or 1)))
                except (TypeError, ValueError):
                    return 1
            if target_id == int(owner_user_id):
                target_id = None
            return {
                "target_user_id": target_id,
                "target_name": values.get("agent_reaction_target_name"),
                "target_enabled": values.get("agent_reaction_target_enabled") == "1" and target_id is not None,
                "owner_enabled": values.get("agent_reaction_owner_enabled") == "1",
                "target_emojis": tuple(values.get("agent_reaction_target_emojis", "").splitlines()) or DEFAULT_TARGET_REACTIONS,
                "owner_emojis": tuple(values.get("agent_reaction_owner_emojis", "").splitlines()) or DEFAULT_OWNER_REACTIONS,
                "target_every": read_frequency("target"),
                "owner_every": read_frequency("owner"),
            }
        finally:
            conn.close()

    @staticmethod
    def set_reaction_emoji_pool(feature: str, emojis: tuple[str, ...] | None) -> None:
        setting = {
            "target": "agent_reaction_target_emojis",
            "owner": "agent_reaction_owner_emojis",
        }.get(str(feature))
        if not setting:
            raise ValueError("Invalid reaction feature.")
        if emojis is not None:
            emojis = parse_reaction_emoji_list("\n".join(emojis))
        value = "\n".join(emojis or ())
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (setting, value, time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def set_reaction_frequency(owner_user_id: int, feature: str, every: int) -> None:
        if feature not in {"owner", "target"}:
            raise ValueError("Invalid reaction feature.")
        if isinstance(every, bool) or not 1 <= int(every) <= 20:
            raise ValueError("Частота должна быть от 1 до 20 сообщений.")
        key = f"agent_reaction_{feature}_every"
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(int(every)), time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def set_reaction_target(owner_user_id: int, user_id: int | None, display_name: str | None = None) -> None:
        user_id = int(user_id) if user_id is not None else None
        if user_id is not None and (user_id <= 0 or user_id == int(owner_user_id)):
            raise ValueError("Выбери другого пользователя из беседы.")
        conn = get_connection()
        try:
            old = conn.execute(
                "SELECT value FROM agent_settings WHERE key='agent_reaction_target_user_id'",
            ).fetchone()
            old_id = int(old["value"]) if old and str(old["value"]).isdigit() else None
            now = time.time()
            updates = {
                "agent_reaction_target_user_id": str(user_id or ""),
                "agent_reaction_target_name": (str(display_name or "")[:100] if user_id else ""),
            }
            for key, value in updates.items():
                conn.execute(
                    """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (key, value, now),
                )
            if old_id is not None and old_id != user_id:
                conn.execute(
                    "UPDATE agent_inbox SET reaction_status='off', reaction_next_at=NULL "
                    "WHERE sender_id=? AND reaction_status='queued'", (old_id,),
                )
            if old_id != user_id:
                conn.execute(
                    """INSERT INTO agent_settings(key, value, updated_at) VALUES ('agent_reaction_target_enabled', '0', ?)
                       ON CONFLICT(key) DO UPDATE SET value='0', updated_at=excluded.updated_at""",
                    (now,),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def set_reaction_feature(owner_user_id: int, feature: str, enabled: bool) -> None:
        setting = {
            "target": "agent_reaction_target_enabled",
            "owner": "agent_reaction_owner_enabled",
        }.get(str(feature))
        if not setting:
            raise ValueError("Invalid reaction feature.")
        conn = get_connection()
        try:
            if feature == "target" and enabled:
                target = conn.execute(
                    "SELECT value FROM agent_settings WHERE key='agent_reaction_target_user_id'",
                ).fetchone()
                if not target or not str(target["value"]).isdigit() or int(target["value"]) == int(owner_user_id):
                    raise ValueError("Сначала выбери пользователя.")
            now = time.time()
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (setting, "1" if enabled else "0", now),
            )
            if not enabled:
                sender_id = int(owner_user_id)
                if feature == "target":
                    row = conn.execute(
                        "SELECT value FROM agent_settings WHERE key='agent_reaction_target_user_id'",
                    ).fetchone()
                    sender_id = int(row["value"]) if row and str(row["value"]).isdigit() else -1
                conn.execute(
                    "UPDATE agent_inbox SET reaction_status='off', reaction_next_at=NULL "
                    "WHERE sender_id=? AND reaction_status='queued'", (sender_id,),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def clear_pending_reactions(owner_user_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_inbox SET reaction_status='off', reaction_next_at=NULL WHERE reaction_status='queued'",
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def recent_reaction_sender_ids(owner_user_id: int, limit: int = 20, offset: int = 0) -> list[int]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """SELECT i.sender_id, MAX(i.received_at) AS latest
                   FROM agent_inbox i JOIN agent_groups g ON g.peer_id=i.peer_id
                   WHERE g.owner_user_id=? AND g.enabled=1 AND g.monitor_enabled=1
                     AND i.sender_id IS NOT NULL AND i.sender_id<>?
                   GROUP BY i.sender_id ORDER BY latest DESC LIMIT ? OFFSET ?""",
                (int(owner_user_id), int(owner_user_id), max(1, min(int(limit), 50)), max(0, int(offset))),
            ).fetchall()
            return [int(row["sender_id"]) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def is_recent_reaction_sender(owner_user_id: int, user_id: int) -> bool:
        conn = get_connection()
        try:
            row = conn.execute(
                """SELECT 1 FROM agent_inbox i JOIN agent_groups g ON g.peer_id=i.peer_id
                   WHERE g.owner_user_id=? AND g.enabled=1 AND g.monitor_enabled=1 AND i.sender_id=? LIMIT 1""",
                (int(owner_user_id), int(user_id)),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    @staticmethod
    def recent_reaction_sender_count(owner_user_id: int) -> int:
        conn = get_connection()
        try:
            row = conn.execute(
                """SELECT COUNT(DISTINCT i.sender_id) AS count FROM agent_inbox i
                   JOIN agent_groups g ON g.peer_id=i.peer_id
                   WHERE g.owner_user_id=? AND g.enabled=1 AND g.monitor_enabled=1
                     AND i.sender_id IS NOT NULL AND i.sender_id<>?""",
                (int(owner_user_id), int(owner_user_id)),
            ).fetchone()
            return int(row["count"] or 0)
        finally:
            conn.close()

    @staticmethod
    def selected_chat_ids(owner_user_id: int) -> set[int]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT chat_id FROM agent_selected_chats WHERE owner_user_id = ?",
                (int(owner_user_id),),
            ).fetchall()
            return {int(row["chat_id"]) for row in rows}
        finally:
            conn.close()

    @staticmethod
    def selected_chat_title(owner_user_id: int, peer_id: int) -> str | None:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT title FROM agent_selected_chats WHERE owner_user_id=? AND chat_id=?",
                (int(owner_user_id), int(peer_id)),
            ).fetchone()
            return str(row["title"]) if row else None
        finally:
            conn.close()

    @staticmethod
    def toggle_selected_chat(owner_user_id: int, chat_id: int, title: str) -> bool:
        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT 1 FROM agent_selected_chats WHERE owner_user_id = ? AND chat_id = ?",
                (int(owner_user_id), int(chat_id)),
            ).fetchone()
            if existing:
                conn.execute(
                    "DELETE FROM agent_selected_chats WHERE owner_user_id = ? AND chat_id = ?",
                    (int(owner_user_id), int(chat_id)),
                )
                conn.execute(
                    """UPDATE agent_groups SET enabled=0, monitor_enabled=0,
                       auto_analysis=0, auto_archive=0, archive_mode='none',
                       auto_reactions=0, auto_memory=0, updated_at=?
                       WHERE owner_user_id=? AND peer_id=?""",
                    (time.time(), int(owner_user_id), int(chat_id)),
                )
                conn.execute(
                    "UPDATE agent_inbox SET status='archive_skipped' "
                    "WHERE peer_id=? AND status='archive_pending'",
                    (int(chat_id),),
                )
                conn.execute(
                    "UPDATE agent_inbox SET reaction_status='off' WHERE peer_id=? AND reaction_status='queued'",
                    (int(chat_id),),
                )
                _clear_unneeded_queued_analysis(conn, owner_user_id, chat_id)
                selected = False
            else:
                conn.execute(
                    """INSERT INTO agent_selected_chats (owner_user_id, chat_id, title, selected_at)
                       VALUES (?, ?, ?, ?)""",
                    (int(owner_user_id), int(chat_id), (title or "")[:200], time.time()),
                )
                conn.execute(
                    """INSERT INTO agent_groups
                       (owner_user_id, peer_id, title, peer_type, enabled, updated_at)
                       VALUES (?, ?, ?, 'group', 1, ?)
                       ON CONFLICT(owner_user_id, peer_id) DO UPDATE SET
                         title=excluded.title, enabled=1, updated_at=excluded.updated_at""",
                    (int(owner_user_id), int(chat_id), (title or "")[:200], time.time()),
                )
                selected = True
            conn.commit()
            return selected
        finally:
            conn.close()

    @staticmethod
    def toggle_monitoring(owner_user_id: int, chat_id: int) -> bool | None:
        conn = get_connection()
        try:
            selected = conn.execute(
                "SELECT title FROM agent_selected_chats WHERE owner_user_id=? AND chat_id=?",
                (int(owner_user_id), int(chat_id)),
            ).fetchone()
            if not selected:
                return False
            now = time.time()
            conn.execute(
                """INSERT INTO agent_groups
                   (owner_user_id, peer_id, title, peer_type, enabled, updated_at)
                   VALUES (?, ?, ?, 'group', 1, ?)
                   ON CONFLICT(owner_user_id, peer_id) DO UPDATE SET
                     title=excluded.title, enabled=1, updated_at=excluded.updated_at""",
                (int(owner_user_id), int(chat_id), str(selected["title"] or "")[:200], now),
            )
            row = conn.execute(
                "SELECT monitor_enabled FROM agent_groups WHERE owner_user_id=? AND peer_id=?",
                (int(owner_user_id), int(chat_id)),
            ).fetchone()
            enabled = not bool(row["monitor_enabled"] if row else 0)
            if not enabled:
                # Background modes cannot run without message monitoring. Turn
                # them off together so the UI never reports an active reaction
                # or reply mode that is silently unable to receive messages.
                conn.execute(
                    """UPDATE agent_groups SET monitor_enabled=0, auto_analysis=0,
                       auto_reactions=0, auto_memory=0, updated_at=?
                       WHERE owner_user_id=? AND peer_id=?""",
                    (now, int(owner_user_id), int(chat_id)),
                )
                conn.execute(
                    "UPDATE agent_inbox SET reaction_status='off' WHERE peer_id=? AND reaction_status='queued'",
                    (int(chat_id),),
                )
            else:
                conn.execute(
                    "UPDATE agent_groups SET monitor_enabled=1, updated_at=? WHERE owner_user_id=? AND peer_id=?",
                    (now, int(owner_user_id), int(chat_id)),
                )
            conn.commit()
            return enabled
        finally:
            conn.close()

    @staticmethod
    def monitoring_chat_ids(owner_user_id: int) -> set[int]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT peer_id FROM agent_groups WHERE owner_user_id=? AND enabled=1 AND monitor_enabled=1",
                (int(owner_user_id),),
            ).fetchall()
            return {int(row["peer_id"]) for row in rows}
        finally:
            conn.close()

    @staticmethod
    def archive_modes(owner_user_id: int) -> dict[int, str]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT peer_id, archive_mode FROM agent_groups WHERE owner_user_id=? AND enabled=1",
                (int(owner_user_id),),
            ).fetchall()
            return {int(row["peer_id"]): str(row["archive_mode"] or "none") for row in rows}
        finally:
            conn.close()

    @staticmethod
    def set_archive_mode(owner_user_id: int, chat_id: int, mode: str) -> str:
        if mode not in {"none", "important", "all"}:
            raise ValueError("Invalid archive mode.")
        conn = get_connection()
        try:
            selected = conn.execute(
                "SELECT title FROM agent_selected_chats WHERE owner_user_id=? AND chat_id=?",
                (int(owner_user_id), int(chat_id)),
            ).fetchone()
            if not selected:
                raise PermissionError("Group is not selected by the owner.")
            now = time.time()
            conn.execute(
                """INSERT INTO agent_groups (owner_user_id, peer_id, title, enabled, archive_mode,
                   auto_archive, updated_at) VALUES (?, ?, ?, 1, ?, ?, ?)
                   ON CONFLICT(owner_user_id, peer_id) DO UPDATE SET
                     archive_mode=excluded.archive_mode, auto_archive=excluded.auto_archive, updated_at=excluded.updated_at""",
                (int(owner_user_id), int(chat_id), str(selected["title"] or "")[:200], mode,
                 1 if mode != "none" else 0, now),
            )
            if mode == "none":
                conn.execute(
                    "UPDATE agent_inbox SET status='archive_skipped' "
                    "WHERE peer_id=? AND status='archive_pending'",
                    (int(chat_id),),
                )
                _clear_unneeded_queued_analysis(conn, owner_user_id, chat_id)
            elif mode == "important":
                conn.execute(
                    """UPDATE agent_inbox SET status='archive_skipped'
                       WHERE peer_id=? AND status='archive_pending'
                         AND NOT (analysis_status='classified' AND analysis_label IN ('SAVE','HIGH'))""",
                    (int(chat_id),),
                )
            conn.commit()
            return mode
        finally:
            conn.close()

    @staticmethod
    def disable_archive_dependent_modes(owner_user_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_groups SET archive_mode='none', auto_archive=0, auto_memory=0, updated_at=? WHERE owner_user_id=?",
                (time.time(), int(owner_user_id)),
            )
            conn.execute(
                """UPDATE agent_inbox SET status='archive_skipped'
                   WHERE status='archive_pending'""",
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def group_action_modes(owner_user_id: int) -> dict[int, dict[str, bool]]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT peer_id, auto_analysis, auto_memory FROM agent_groups WHERE owner_user_id=? AND enabled=1",
                (int(owner_user_id),),
            ).fetchall()
            return {int(row["peer_id"]): {"auto_analysis": bool(row["auto_analysis"]),
                    "auto_memory": bool(row["auto_memory"])} for row in rows}
        finally:
            conn.close()

    @staticmethod
    def toggle_group_action(owner_user_id: int, chat_id: int, action: str) -> bool:
        column = {"analysis": "auto_analysis", "memory": "auto_memory"}.get(action)
        if not column:
            raise ValueError("Invalid automatic group action.")
        conn = get_connection()
        try:
            selected = conn.execute(
                "SELECT title FROM agent_selected_chats WHERE owner_user_id=? AND chat_id=?",
                (int(owner_user_id), int(chat_id)),
            ).fetchone()
            if not selected:
                raise PermissionError("Group is not selected by the owner.")
            now = time.time()
            conn.execute(
                """INSERT INTO agent_groups (owner_user_id, peer_id, title, enabled, updated_at)
                   VALUES (?, ?, ?, 1, ?) ON CONFLICT(owner_user_id, peer_id) DO NOTHING""",
                (int(owner_user_id), int(chat_id), str(selected["title"] or "")[:200], now),
            )
            row = conn.execute(
                f"SELECT {column} AS enabled, monitor_enabled FROM agent_groups WHERE owner_user_id=? AND peer_id=?",
                (int(owner_user_id), int(chat_id)),
            ).fetchone()
            enabled = not bool(row["enabled"] if row else 0)
            if enabled and not bool(row["monitor_enabled"] if row else 0):
                raise RuntimeError("Сначала включи мониторинг группы.")
            conn.execute(
                f"UPDATE agent_groups SET {column}=?, updated_at=? WHERE owner_user_id=? AND peer_id=?",
                (1 if enabled else 0, now, int(owner_user_id), int(chat_id)),
            )
            if not enabled:
                _clear_unneeded_queued_analysis(conn, owner_user_id, chat_id)
            conn.commit()
            return enabled
        finally:
            conn.close()

    @staticmethod
    def pending_reaction_messages(owner_user_id: int, limit: int = 20) -> list[tuple[int, int, int, int]]:
        now = time.time()
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_inbox SET reaction_status='uncertain' WHERE reaction_status='sending' AND received_at<?",
                (now - 600,),
            )
            settings = conn.execute(
                "SELECT key, value FROM agent_settings WHERE key IN (?, ?, ?, ?, ?)",
                ("agent_reaction_target_user_id", "agent_reaction_target_enabled", "agent_reaction_owner_enabled",
                 "agent_reaction_target_every", "agent_reaction_owner_every"),
            ).fetchall()
            prefs = {str(row["key"]): str(row["value"]) for row in settings}
            try:
                target_user_id = int(prefs.get("agent_reaction_target_user_id", ""))
            except ValueError:
                target_user_id = None
            owner_enabled = prefs.get("agent_reaction_owner_enabled") == "1"
            target_enabled = prefs.get("agent_reaction_target_enabled") == "1" and target_user_id is not None
            try:
                owner_every = max(1, min(20, int(prefs.get("agent_reaction_owner_every", "1") or 1)))
            except (TypeError, ValueError):
                owner_every = 1
            try:
                target_every = max(1, min(20, int(prefs.get("agent_reaction_target_every", "1") or 1)))
            except (TypeError, ValueError):
                target_every = 1
            if not owner_enabled and not target_enabled:
                conn.commit()
                return []
            rows = conn.execute(
                """WITH numbered AS (
                       SELECT i.peer_id, i.message_id, i.sender_id, i.reaction_status, i.reaction_next_at, i.received_at,
                              ROW_NUMBER() OVER (PARTITION BY i.peer_id, i.sender_id ORDER BY i.message_id) AS sender_ordinal
                       FROM agent_inbox i
                       WHERE i.sender_id=? OR i.sender_id=?
                   )
                   SELECT peer_id, message_id, sender_id, sender_ordinal, received_at FROM numbered
                   WHERE reaction_status='queued' AND (reaction_next_at IS NULL OR reaction_next_at<=?)
                   ORDER BY received_at, message_id LIMIT ?""",
                (int(owner_user_id), int(target_user_id or -1), now, max(1, min(int(limit) * 50, 500))),
            ).fetchall()
            result: list[tuple[int, int, int, int]] = []
            disable_keys: list[tuple[int, int]] = []
            for row in rows:
                sender_id = int(row["sender_id"]) if row["sender_id"] is not None else None
                is_owner = owner_enabled and sender_id == int(owner_user_id)
                is_target = target_enabled and sender_id == target_user_id
                every = owner_every if is_owner else target_every
                if not (is_owner or is_target) or int(row["sender_ordinal"]) % every != 0:
                    disable_keys.append((int(row["peer_id"]), int(row["message_id"])))
                    continue
                key = (int(row["peer_id"]), int(row["message_id"]))
                cur = conn.execute(
                    "UPDATE agent_inbox SET reaction_status='sending' WHERE peer_id=? AND message_id=? AND reaction_status='queued'",
                    key,
                )
                if cur.rowcount:
                    # Use a stable sequence among the configured emojis instead
                    # of random sampling. This guarantees the full pool gets a
                    # turn when all its reactions are accepted by Telegram.
                    reaction_ordinal = int(row["sender_ordinal"]) // every
                    result.append((key[0], key[1], sender_id, max(0, reaction_ordinal - 1)))
                if len(result) >= max(1, int(limit)):
                    break
            for offset in range(0, len(disable_keys), 400):
                batch = disable_keys[offset:offset + 400]
                predicates = " OR ".join(["(peer_id=? AND message_id=?)"] * len(batch))
                conn.execute(
                    "UPDATE agent_inbox SET reaction_status='off', reaction_next_at=NULL "
                    f"WHERE reaction_status='queued' AND ({predicates})",
                    [value for key in batch for value in key],
                )
            conn.commit()
            return result
        finally:
            conn.close()

    @staticmethod
    def reaction_status_summary(peer_id: int) -> dict[str, int]:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT reaction_status, COUNT(*) AS count FROM agent_inbox "
                "WHERE peer_id=? GROUP BY reaction_status", (int(peer_id),),
            ).fetchall()
            return {str(row["reaction_status"]): int(row["count"]) for row in rows}
        finally:
            conn.close()

    @staticmethod
    def finish_reaction(peer_id: int, message_id: int, status: str, *, retry_after: int | None = None) -> None:
        if status not in {"sent", "uncertain", "failed", "queued", "off"}:
            raise ValueError("Invalid automatic reaction state.")
        conn = get_connection()
        try:
            next_at = time.time() + max(1, min(int(retry_after or 1), 3600)) if status == "queued" else None
            conn.execute(
                "UPDATE agent_inbox SET reaction_status=?, reaction_next_at=? WHERE peer_id=? AND message_id=? AND reaction_status='sending'",
                (status, next_at, int(peer_id), int(message_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def monitoring_checkpoints(owner_user_id: int) -> dict[int, int]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """SELECT peer_id, last_seen_message_id FROM agent_groups
                   WHERE owner_user_id=? AND enabled=1 AND monitor_enabled=1""",
                (int(owner_user_id),),
            ).fetchall()
            return {int(row["peer_id"]): int(row["last_seen_message_id"] or 0) for row in rows}
        finally:
            conn.close()

    @staticmethod
    def advance_group_cursor(owner_user_id: int, peer_id: int, message_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                """UPDATE agent_groups SET last_seen_message_id=MAX(last_seen_message_id, ?), updated_at=?
                   WHERE owner_user_id=? AND peer_id=? AND enabled=1 AND monitor_enabled=1""",
                (int(message_id), time.time(), int(owner_user_id), int(peer_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def record_incoming_batch(owner_user_id: int, peer_id: int, messages: list[dict], *,
                              advance_cursor: bool = True,
                              queue_automatic_actions: bool = True,
                              queue_reactions: bool = True) -> None:
        if not messages:
            return
        conn = get_connection()
        try:
            monitored = conn.execute(
                """SELECT archive_mode, auto_analysis, auto_memory FROM agent_groups WHERE owner_user_id=? AND peer_id=?
                   AND enabled=1 AND monitor_enabled=1""",
                (int(owner_user_id), int(peer_id)),
            ).fetchone()
            now = time.time()
            max_message_id = 0
            settings = conn.execute(
                "SELECT key, value FROM agent_settings WHERE key IN (?, ?, ?)",
                ("agent_reaction_target_user_id", "agent_reaction_target_enabled", "agent_reaction_owner_enabled"),
            ).fetchall()
            reaction_settings = {str(row["key"]): str(row["value"]) for row in settings}
            try:
                target_sender_id = int(reaction_settings.get("agent_reaction_target_user_id", ""))
            except ValueError:
                target_sender_id = -1
            if target_sender_id == int(owner_user_id):
                target_sender_id = -1
            target_reactions_enabled = reaction_settings.get("agent_reaction_target_enabled") == "1"
            owner_reactions_enabled = reaction_settings.get("agent_reaction_owner_enabled") == "1"
            inbox_rows = []
            for item in messages:
                message_id = int(item["message_id"])
                max_message_id = max(max_message_id, message_id)
                sender_id = int(item["sender_id"]) if item.get("sender_id") is not None else None
                is_owner_message = bool(item.get("is_outgoing")) or sender_id == int(owner_user_id)
                if is_owner_message and sender_id is None:
                    sender_id = int(owner_user_id)
                if not monitored:
                    inbox_status = "observed"
                    analysis_status = "idle"
                elif is_owner_message:
                    inbox_status = "observed"
                    analysis_status = "idle"
                else:
                    inbox_status = "archive_pending" if queue_automatic_actions and str(monitored["archive_mode"] or "none") == "all" else "observed"
                    analysis_status = "queued" if queue_automatic_actions and (
                        bool(monitored["auto_analysis"]) or bool(monitored["auto_memory"])
                        or str(monitored["archive_mode"] or "none") == "important"
                    ) else "idle"
                should_react = queue_automatic_actions and queue_reactions and (
                    (is_owner_message and owner_reactions_enabled)
                    or (not is_owner_message and target_reactions_enabled and sender_id == target_sender_id)
                )
                if not monitored and not should_react:
                    continue
                reaction_status = "queued" if should_react else "off"
                inbox_rows.append(
                    (int(peer_id), message_id, item.get("message_date"), sender_id,
                     (item.get("media_type") or "")[:32] or None, inbox_status,
                     analysis_status, now, reaction_status)
                )

            # Each remote execute is an HTTP request with turso_serverless.
            # Batch safely below SQLite's traditional 999-parameter limit.
            insert_prefix = """INSERT OR IGNORE INTO agent_inbox
                (peer_id, message_id, message_date, sender_id, media_type, status,
                 analysis_status, received_at, reaction_status)
                VALUES """
            for offset in range(0, len(inbox_rows), 100):
                batch = inbox_rows[offset:offset + 100]
                conn.execute(
                    insert_prefix + ",".join(["(?, ?, ?, ?, ?, ?, ?, ?, ?)"] * len(batch)),
                    [value for row in batch for value in row],
                )
            if max_message_id and advance_cursor and monitored:
                conn.execute(
                    """UPDATE agent_groups SET last_seen_message_id=MAX(last_seen_message_id, ?), updated_at=?
                       WHERE owner_user_id=? AND peer_id=? AND enabled=1 AND monitor_enabled=1""",
                    (max_message_id, now, int(owner_user_id), int(peer_id)),
                )
            _trim_agent_inbox(conn)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def monitoring_status(owner_user_id: int) -> set[int]:
        return AgentSessionStore.monitoring_chat_ids(owner_user_id)

    @staticmethod
    def pending_archive_messages(owner_user_id: int, limit: int = 5) -> list[tuple[int, int]]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """SELECT i.peer_id, i.message_id FROM agent_inbox i
                   JOIN agent_groups g ON g.owner_user_id=? AND g.peer_id=i.peer_id
                   WHERE i.status='archive_pending' AND g.enabled=1 AND g.monitor_enabled=1
                     AND (g.archive_mode='all' OR
                          (g.archive_mode='important' AND i.analysis_status IN ('classified','done')
                           AND i.analysis_label IN ('SAVE','HIGH')))
                   ORDER BY i.received_at ASC LIMIT ?""",
                (int(owner_user_id), max(1, min(int(limit), 25))),
            ).fetchall()
            return [(int(row["peer_id"]), int(row["message_id"])) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def set_inbox_status(peer_id: int, message_id: int, status: str) -> None:
        if status not in {"observed", "archive_pending", "archived", "archive_uncertain", "archive_skipped"}:
            raise ValueError("Invalid inbox status.")
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_inbox SET status=? WHERE peer_id=? AND message_id=?",
                (status, int(peer_id), int(message_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def claim_analysis_batch(owner_user_id: int, limit: int = 30) -> list[tuple[int, int]]:
        now = time.time()
        day_key = datetime.now(timezone.utc).strftime("%Y%m%d")
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_inbox SET analysis_status='queued', analysis_reason=NULL "
                "WHERE analysis_status='deferred' AND analysis_reason LIKE 'budget:%' AND analysis_reason<>?",
                (f"budget:{day_key}",),
            )
            conn.execute(
                """UPDATE agent_inbox SET analysis_status='queued'
                   WHERE analysis_status='processing' AND received_at < ?""",
                (now - 600,),
            )
            rows = conn.execute(
                """SELECT i.peer_id, i.message_id FROM agent_inbox i
                   JOIN agent_groups g ON g.owner_user_id=? AND g.peer_id=i.peer_id
                   WHERE i.analysis_status='queued' AND i.received_at<=? AND g.enabled=1 AND g.monitor_enabled=1
                     AND (g.auto_analysis=1 OR g.auto_memory=1 OR g.archive_mode='important')
                   ORDER BY i.received_at ASC LIMIT ?""",
                (int(owner_user_id), now - 15, max(1, min(int(limit), 30))),
            ).fetchall()
            claimed: list[tuple[int, int]] = []
            for row in rows:
                peer_id, message_id = int(row["peer_id"]), int(row["message_id"])
                cursor = conn.execute(
                    "UPDATE agent_inbox SET analysis_status='processing' WHERE peer_id=? AND message_id=? AND analysis_status='queued'",
                    (peer_id, message_id),
                )
                if cursor.rowcount == 1:
                    claimed.append((peer_id, message_id))
            conn.commit()
            return claimed
        finally:
            conn.close()

    @staticmethod
    def finish_analysis(peer_id: int, message_id: int, label: str, reason: str) -> None:
        if label not in {"IGNORE", "SAVE", "DIGEST", "HIGH"}:
            raise ValueError("Invalid agent classification.")
        conn = get_connection()
        try:
            status = "done" if label == "IGNORE" else "classified"
            group = conn.execute(
                "SELECT archive_mode FROM agent_groups WHERE peer_id=? AND enabled=1 LIMIT 1",
                (int(peer_id),),
            ).fetchone()
            archive_mode = str(group["archive_mode"] or "none") if group else "none"
            should_copy = label in {"SAVE", "HIGH"}
            inbox_status = "archive_pending" if should_copy and archive_mode != "none" else "observed"
            conn.execute(
                """UPDATE agent_inbox SET status=?, analysis_status=?, analysis_label=?, analysis_reason=?
                   WHERE peer_id=? AND message_id=? AND analysis_status='processing'""",
                (inbox_status, status, label, (reason or "")[:180], int(peer_id), int(message_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def reset_analysis_batch(items: list[tuple[int, int]]) -> None:
        if not items:
            return
        conn = get_connection()
        try:
            for peer_id, message_id in items:
                conn.execute(
                    "UPDATE agent_inbox SET analysis_status='queued' WHERE peer_id=? AND message_id=? AND analysis_status='processing'",
                    (int(peer_id), int(message_id)),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def defer_analysis_batch(items: list[tuple[int, int]], day_key: str) -> None:
        if not items:
            return
        conn = get_connection()
        try:
            for peer_id, message_id in items:
                conn.execute(
                    "UPDATE agent_inbox SET analysis_status='deferred', analysis_reason=? "
                    "WHERE peer_id=? AND message_id=? AND analysis_status='processing'",
                    (f"budget:{str(day_key)[:8]}", int(peer_id), int(message_id)),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def fail_analysis(peer_id: int, message_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE agent_inbox SET analysis_status='failed' WHERE peer_id=? AND message_id=? AND analysis_status='processing'",
                (int(peer_id), int(message_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def reserve_daily_memory_update(day_key: str, peer_id: int, limit: int = 1) -> bool:
        key = f"agent_memory_update:{day_key}:{int(peer_id)}"
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM agent_settings WHERE key=?", (key,)).fetchone()
            used = int(row["value"]) if row else 0
            if used >= max(0, int(limit)):
                return False
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, str(used + 1), time.time()),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    @staticmethod
    def daily_memory_update_available(day_key: str, peer_id: int, limit: int = 1) -> bool:
        key = f"agent_memory_update:{day_key}:{int(peer_id)}"
        conn = get_connection()
        try:
            row = conn.execute("SELECT value FROM agent_settings WHERE key=?", (key,)).fetchone()
            return (int(row["value"]) if row else 0) < max(0, int(limit))
        finally:
            conn.close()

    @staticmethod
    def reserve_daily_high_notice(day_key: str, peer_id: int, limit: int = 5) -> bool:
        key = f"agent_high_notice:{day_key}:{int(peer_id)}"
        conn = get_connection()
        try:
            conn.execute(
                "DELETE FROM agent_settings WHERE key LIKE 'agent_high_notice:%' AND updated_at<?",
                (time.time() - 60 * 86400,),
            )
            row = conn.execute("SELECT value FROM agent_settings WHERE key=?", (key,)).fetchone()
            used = int(row["value"]) if row else 0
            if used >= max(0, int(limit)):
                return False
            conn.execute(
                """INSERT INTO agent_settings(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, str(used + 1), time.time()),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    @staticmethod
    def disable_all_monitoring(owner_user_id: int) -> int:
        conn = get_connection()
        try:
            cursor = conn.execute(
                """UPDATE agent_groups SET monitor_enabled=0, updated_at=?
                   WHERE owner_user_id=? AND monitor_enabled=1""",
                (time.time(), int(owner_user_id)),
            )
            conn.execute(
                "UPDATE agent_inbox SET reaction_status='off' WHERE reaction_status='queued'",
            )
            conn.commit()
            return max(0, int(cursor.rowcount))
        finally:
            conn.close()

    @staticmethod
    def record_incoming_message(owner_user_id: int, peer_id: int, message_id: int, message_date: float | None,
                                sender_id: int | None, media_type: str | None) -> None:
        conn = get_connection()
        try:
            monitored = conn.execute(
                """SELECT archive_mode, auto_analysis, auto_memory FROM agent_groups WHERE owner_user_id=? AND peer_id=?
                   AND enabled=1 AND monitor_enabled=1""",
                (int(owner_user_id), int(peer_id)),
            ).fetchone()
            if not monitored:
                return
            conn.execute(
                """INSERT OR IGNORE INTO agent_inbox
                   (peer_id, message_id, message_date, sender_id, media_type, status, analysis_status, received_at, reaction_status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (int(peer_id), int(message_id), message_date, sender_id, (media_type or "")[:32] or None,
                 "archive_pending" if str(monitored["archive_mode"] or "none") == "all" else "observed",
                 "queued" if bool(monitored["auto_analysis"]) or bool(monitored["auto_memory"]) or str(monitored["archive_mode"] or "none") == "important" else "idle",
                 time.time(), "off"),
            )
            conn.execute(
                """UPDATE agent_groups SET last_seen_message_id=MAX(last_seen_message_id, ?), updated_at=?
                   WHERE owner_user_id=? AND peer_id=? AND enabled=1 AND monitor_enabled=1""",
                (int(message_id), time.time(), int(owner_user_id), int(peer_id)),
            )
            _trim_agent_inbox(conn)
            conn.commit()
        finally:
            conn.close()
