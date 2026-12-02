"""Small pointer/config store for the private Telegram archive."""

from __future__ import annotations

import time

from src.db.database import get_connection


class AgentArchiveStore:
    # Telegram is an external side effect. A row is reserved before sending, so
    # a crash cannot silently cause the same source message to be sent twice.
    @staticmethod
    def reserve_copy(source_peer_id: int, source_message_id: int, archive_chat_id: int) -> str:
        conn = get_connection()
        try:
            prior = conn.execute(
                "SELECT copy_status, archive_chat_id FROM agent_archive_refs WHERE source_peer_id=? AND source_message_id=?",
                (int(source_peer_id), int(source_message_id)),
            ).fetchone()
            conn.execute(
                """INSERT OR IGNORE INTO agent_archive_refs
                   (source_peer_id, source_message_id, archive_chat_id, media_status, copy_status, created_at, updated_at)
                   VALUES (?, ?, ?, 'pending', 'sending', ?, ?)""",
                (int(source_peer_id), int(source_message_id), int(archive_chat_id), time.time(), time.time()),
            )
            row = conn.execute(
                "SELECT copy_status, archive_chat_id FROM agent_archive_refs WHERE source_peer_id=? AND source_message_id=?",
                (int(source_peer_id), int(source_message_id)),
            ).fetchone()
            conn.commit()
            if not row:
                return "error"
            if int(row["archive_chat_id"]) != int(archive_chat_id):
                return "archive_changed"
            if prior is None:
                return "reserved"
            return str(row["copy_status"])
        finally:
            conn.close()

    @staticmethod
    def set_copy_status(source_peer_id: int, source_message_id: int, status: str,
                        *, archive_message_id: int | None = None, media_status: str | None = None) -> None:
        allowed = {"sending", "copied", "uncertain", "skipped"}
        if status not in allowed:
            raise ValueError("Invalid archive copy status.")
        conn = get_connection()
        try:
            conn.execute(
                """UPDATE agent_archive_refs SET copy_status=?,
                   archive_message_id=COALESCE(?, archive_message_id),
                   media_status=COALESCE(?, media_status), updated_at=?
                   WHERE source_peer_id=? AND source_message_id=?""",
                (status, int(archive_message_id) if archive_message_id else None,
                 (media_status or None), time.time(), int(source_peer_id), int(source_message_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def get_config(owner_user_id: int) -> dict | None:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT archive_chat_id, archive_title, test_message_id, updated_at "
                "FROM agent_archive_config WHERE owner_user_id=?",
                (int(owner_user_id),),
            ).fetchone()
            return {key: row[key] for key in row.keys()} if row else None
        finally:
            conn.close()

    @staticmethod
    def source_for_archive_message(archive_chat_id: int, archive_message_id: int) -> tuple[int, int] | None:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT source_peer_id, source_message_id FROM agent_archive_refs "
                "WHERE archive_chat_id=? AND archive_message_id=? AND copy_status='copied'",
                (int(archive_chat_id), int(archive_message_id)),
            ).fetchone()
            return (int(row["source_peer_id"]), int(row["source_message_id"])) if row else None
        finally:
            conn.close()

    @staticmethod
    def archive_message_ids(peer_id: int | None = None) -> dict[int, list[int]]:
        conn = get_connection()
        try:
            query = "SELECT archive_chat_id, archive_message_id FROM agent_archive_refs WHERE copy_status='copied' AND archive_message_id IS NOT NULL"
            params: tuple = ()
            if peer_id is not None:
                query += " AND source_peer_id=?"
                params = (int(peer_id),)
            rows = conn.execute(query, params).fetchall()
            result: dict[int, list[int]] = {}
            for row in rows:
                result.setdefault(int(row["archive_chat_id"]), []).append(int(row["archive_message_id"]))
            return result
        finally:
            conn.close()

    @staticmethod
    def delete_source_refs(peer_id: int | None = None) -> None:
        conn = get_connection()
        try:
            if peer_id is None:
                conn.execute("DELETE FROM agent_archive_refs")
            else:
                conn.execute("DELETE FROM agent_archive_refs WHERE source_peer_id=?", (int(peer_id),))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def save_config(owner_user_id: int, chat_id: int, title: str, test_message_id: int | None) -> None:
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO agent_archive_config
                   (owner_user_id, archive_chat_id, archive_title, test_message_id, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(owner_user_id) DO UPDATE SET
                     archive_chat_id=excluded.archive_chat_id,
                     archive_title=excluded.archive_title,
                     test_message_id=excluded.test_message_id,
                     updated_at=excluded.updated_at""",
                (int(owner_user_id), int(chat_id), (title or "Telegram архив")[:200],
                 int(test_message_id) if test_message_id else None, time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def clear_config(owner_user_id: int) -> bool:
        conn = get_connection()
        try:
            cursor = conn.execute(
                "DELETE FROM agent_archive_config WHERE owner_user_id=?", (int(owner_user_id),),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()
