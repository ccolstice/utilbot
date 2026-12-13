"""Small pointer/config store for the private Telegram archive."""

from __future__ import annotations

import time
import re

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
                        *, archive_message_id: int | None = None, media_status: str | None = None,
                        search_text: str | None = None, source_date: str | None = None) -> None:
        allowed = {"sending", "copied", "uncertain", "skipped"}
        if status not in allowed:
            raise ValueError("Invalid archive copy status.")
        conn = get_connection()
        try:
            conn.execute(
                """UPDATE agent_archive_refs SET copy_status=?,
                   archive_message_id=COALESCE(?, archive_message_id),
                   search_text=COALESCE(?, search_text),
                   search_text_folded=COALESCE(?, search_text_folded),
                   source_date=COALESCE(?, source_date),
                   media_status=COALESCE(?, media_status), updated_at=?
                   WHERE source_peer_id=? AND source_message_id=?""",
                (status, int(archive_message_id) if archive_message_id else None,
                 str(search_text)[:4000] if search_text is not None else None,
                 str(search_text).casefold()[:4000] if search_text is not None else None,
                 str(source_date)[:64] if source_date is not None else None,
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
    def search_index(owner_user_id: int, query: str, limit: int = 20, offset: int = 0,
                     peer_id: int | None = None) -> list[dict]:
        query = str(query or "").strip().casefold()
        if len(query) >= 2 and query[0] == query[-1] and query[0] in {"'", '"'}:
            # Quoted input asks for this exact phrase, including spaces.
            terms = [query[1:-1].strip()]
        else:
            # Unquoted input is an AND search: every word must occur, in any
            # order. This makes short multi-keyword queries useful without
            # adding an external search service or pretending to be semantic.
            terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query, flags=re.UNICODE)))
        terms = [term for term in terms if term]
        if not terms:
            return []
        predicates = " AND ".join("instr(r.search_text_folded, ?) > 0" for _ in terms)
        conn = get_connection()
        try:
            rows = conn.execute(
                """SELECT r.source_peer_id, r.source_message_id, r.archive_chat_id,
                          r.archive_message_id, r.source_date, r.search_text,
                          (SELECT s.title FROM agent_account_groups s
                           WHERE s.peer_id=r.source_peer_id AND s.owner_user_id=?
                           ORDER BY s.updated_at DESC LIMIT 1) AS title
                   FROM agent_archive_refs r
                   WHERE r.copy_status='copied' AND r.search_text_folded IS NOT NULL
                     AND EXISTS (SELECT 1 FROM agent_account_groups s
                                 WHERE s.peer_id=r.source_peer_id AND s.owner_user_id=?)
                     AND (? IS NULL OR r.source_peer_id=?) AND """ + predicates + """
                   ORDER BY r.source_date DESC, r.source_message_id DESC LIMIT ? OFFSET ?""",
                (int(owner_user_id), int(owner_user_id), int(peer_id) if peer_id is not None else None,
                 int(peer_id) if peer_id is not None else None, *terms, max(1, min(int(limit), 21)),
                 max(0, min(int(offset), 10000))),
            ).fetchall()
            return [{key: row[key] for key in row.keys()} for row in rows]
        finally:
            conn.close()

    @staticmethod
    def unindexed_copy_count(owner_user_id: int, peer_id: int | None = None) -> int:
        conn = get_connection()
        try:
            row = conn.execute(
                """SELECT COUNT(*) AS count FROM agent_archive_refs r
                   WHERE r.copy_status='copied' AND r.search_text_folded IS NULL
                     AND EXISTS (SELECT 1 FROM agent_account_groups s
                                 WHERE s.peer_id=r.source_peer_id AND s.owner_user_id=?)
                     AND (? IS NULL OR r.source_peer_id=?)""",
                (int(owner_user_id), int(peer_id) if peer_id is not None else None,
                 int(peer_id) if peer_id is not None else None),
            ).fetchone()
            return int(row["count"] or 0) if row else 0
        finally:
            conn.close()

    @staticmethod
    def unresolved_copy_count(peer_id: int | None = None) -> int:
        conn = get_connection()
        try:
            query = "SELECT COUNT(*) AS count FROM agent_archive_refs WHERE copy_status IN ('sending','pending','uncertain')"
            params: tuple = ()
            if peer_id is not None:
                query += " AND source_peer_id=?"
                params = (int(peer_id),)
            row = conn.execute(query, params).fetchone()
            return int(row["count"] or 0) if row else 0
        finally:
            conn.close()

    @staticmethod
    def unresolved_copies(peer_id: int | None = None) -> list[dict]:
        conn = get_connection()
        try:
            query = "SELECT source_peer_id, source_message_id, archive_chat_id FROM agent_archive_refs WHERE copy_status IN ('sending','pending','uncertain')"
            params: tuple = ()
            if peer_id is not None:
                query += " AND source_peer_id=?"
                params = (int(peer_id),)
            return [{key: row[key] for key in row.keys()} for row in conn.execute(query, params).fetchall()]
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
