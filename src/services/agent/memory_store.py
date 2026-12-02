"""Turso index for durable memory messages stored in the private Telegram archive."""

from __future__ import annotations

import json
import time

from src.db.database import get_connection

MEMORY_SCOPES = {"group", "user", "topic", "general"}


class AgentMemoryStore:
    @staticmethod
    def archive_message_ids(peer_id: int | None = None) -> dict[int, list[int]]:
        conn = get_connection()
        try:
            if peer_id is None:
                rows = conn.execute(
                    "SELECT archive_chat_id, archive_message_id FROM agent_memory_refs",
                ).fetchall()
            else:
                peer = str(int(peer_id))
                rows = conn.execute(
                    "SELECT archive_chat_id, archive_message_id FROM agent_memory_refs "
                    "WHERE (scope_type='group' AND scope_key=?) OR (scope_type='topic' AND scope_key LIKE ?)",
                    (peer, f"{peer}:%"),
                ).fetchall()
            result: dict[int, list[int]] = {}
            for row in rows:
                result.setdefault(int(row["archive_chat_id"]), []).append(int(row["archive_message_id"]))
            return result
        finally:
            conn.close()

    @staticmethod
    def delete_refs(peer_id: int | None = None) -> None:
        conn = get_connection()
        try:
            if peer_id is None:
                conn.execute("DELETE FROM agent_memory_refs")
            else:
                peer = str(int(peer_id))
                conn.execute(
                    "DELETE FROM agent_memory_refs WHERE (scope_type='group' AND scope_key=?) "
                    "OR (scope_type='topic' AND scope_key LIKE ?)",
                    (peer, f"{peer}:%"),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def list_refs(scope_type: str | None = None, scope_key: str | None = None, limit: int = 100) -> list[dict]:
        if scope_type is not None and scope_type not in MEMORY_SCOPES:
            raise ValueError("Invalid memory scope.")
        conn = get_connection()
        try:
            query = "SELECT m.* FROM agent_memory_refs m WHERE 1=1"
            params: list = []
            if scope_type:
                query += " AND m.scope_type=?"
                params.append(scope_type)
            if scope_key:
                query += " AND m.scope_key=?"
                params.append(str(scope_key)[:120])
            query += " ORDER BY m.created_at DESC LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            rows = conn.execute(query, tuple(params)).fetchall()
            result = []
            for row in rows:
                item = {key: row[key] for key in row.keys()}
                try:
                    item["tags"] = json.loads(item.pop("tags_json") or "[]")
                except (TypeError, json.JSONDecodeError):
                    item["tags"] = []
                result.append(item)
            return result
        finally:
            conn.close()

    @staticmethod
    def latest_revision(scope_type: str, scope_key: str) -> int:
        if scope_type not in MEMORY_SCOPES:
            raise ValueError("Invalid memory scope.")
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT MAX(revision) AS revision FROM agent_memory_refs WHERE scope_type=? AND scope_key=?",
                (scope_type, str(scope_key)[:120]),
            ).fetchone()
            return int(row["revision"] or 0) if row else 0
        finally:
            conn.close()

    @staticmethod
    def save_ref(scope_type: str, scope_key: str, archive_chat_id: int,
                 archive_message_id: int, revision: int, tags: list[str]) -> None:
        if scope_type not in MEMORY_SCOPES or not 1 <= int(revision) <= 1_000_000:
            raise ValueError("Invalid memory reference.")
        clean_tags = [str(tag).strip()[:40] for tag in tags if str(tag).strip()][:12]
        conn = get_connection()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO agent_memory_refs
                   (scope_type, scope_key, archive_chat_id, archive_message_id, revision, tags_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (scope_type, str(scope_key)[:120], int(archive_chat_id), int(archive_message_id), int(revision),
                 json.dumps(clean_tags, ensure_ascii=False), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
