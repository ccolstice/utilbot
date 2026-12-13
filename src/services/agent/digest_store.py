"""Durable per-group daily digest queue and archive pointer."""

from __future__ import annotations

import json
import time

from src.db.database import get_connection


class AgentDigestStore:
    @staticmethod
    def claim_next(owner_user_id: int, digest_day: str, start_ts: float, end_ts: float,
                   max_sources: int = 50, account_user_id: int | None = None) -> dict | None:
        now = time.time()
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE agent_digests SET status='queued', updated_at=?
                   WHERE owner_user_id=? AND status='processing' AND updated_at<? AND attempts<3""",
                (now, int(owner_user_id), now - 900),
            )
            account_filter = " AND g.account_user_id=?" if account_user_id is not None else ""
            params = (int(owner_user_id), int(account_user_id)) if account_user_id is not None else (int(owner_user_id),)
            groups = conn.execute(
                """SELECT g.peer_id,g.account_user_id FROM agent_account_groups g
                   WHERE g.owner_user_id=? AND g.enabled=1 AND g.monitor_enabled=1
                     AND (g.archive_mode='important' OR g.auto_analysis=1)""" + account_filter +
                " ORDER BY g.updated_at",
                params,
            ).fetchall()
            for group in groups:
                peer_id = int(group["peer_id"])
                group_account_id = int(group["account_user_id"])
                recent = conn.execute(
                    """SELECT DISTINCT i.message_id FROM agent_account_inbox i
                       JOIN agent_account_groups g ON g.owner_user_id=? AND g.account_user_id=i.account_user_id AND g.peer_id=i.peer_id
                       WHERE i.account_user_id=? AND i.peer_id=? AND g.enabled=1 AND g.monitor_enabled=1
                       AND i.analysis_label='DIGEST' AND i.analysis_status='classified'
                       AND i.message_date>=? AND i.message_date<?
                       ORDER BY i.message_date ASC LIMIT ?""",
                    (int(owner_user_id), group_account_id, peer_id, float(start_ts), float(end_ts),
                     max(1, min(int(max_sources), 30))),
                ).fetchall()
                source_ids = [int(row["message_id"]) for row in recent]
                if not source_ids:
                    continue
                existing = conn.execute(
                    "SELECT status, attempts FROM agent_digests WHERE owner_user_id=? AND peer_id=? AND digest_day=?",
                    (int(owner_user_id), peer_id, str(digest_day)),
                ).fetchone()
                previous_status = str(existing["status"]) if existing else None
                if existing and (previous_status in {"sent", "uncertain", "empty", "deferred"} or
                                 (previous_status == "processing" and now - float(existing["updated_at"]) < 900) or
                                 int(existing["attempts"] or 0) >= 3):
                    continue
                conn.execute(
                    """INSERT INTO agent_digests
                       (owner_user_id, peer_id, digest_day, status, attempts, source_message_ids_json, created_at, updated_at)
                       VALUES (?, ?, ?, 'processing', 1, ?, ?, ?)
                       ON CONFLICT(owner_user_id, peer_id, digest_day) DO UPDATE SET
                         status='processing', attempts=agent_digests.attempts+1,
                         source_message_ids_json=excluded.source_message_ids_json,
                         last_error=NULL, updated_at=excluded.updated_at""",
                    (int(owner_user_id), peer_id, str(digest_day), json.dumps(source_ids), now, now),
                )
                conn.commit()
                return {"peer_id": peer_id, "digest_day": str(digest_day), "source_message_ids": source_ids,
                        "account_user_id": group_account_id,
                        "attempts": int(existing["attempts"] or 0) + 1 if existing else 1,
                        "previous_status": previous_status}
            conn.commit()
            return None
        finally:
            conn.close()

    @staticmethod
    def retryable_failure(owner_user_id: int, peer_id: int, digest_day: str,
                          error: str) -> None:
        conn = get_connection()
        try:
            conn.execute(
                """UPDATE agent_digests SET status='failed', last_error=?, updated_at=?
                   WHERE owner_user_id=? AND peer_id=? AND digest_day=? AND attempts<3""",
                ((error or "")[:100], time.time(), int(owner_user_id), int(peer_id), str(digest_day)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def mark(owner_user_id: int, peer_id: int, digest_day: str, status: str,
             *, archive_message_id: int | None = None, archive_chat_id: int | None = None,
             error: str | None = None) -> None:
        if status not in {"sent", "uncertain", "failed", "empty", "deferred"}:
            raise ValueError("Invalid digest status.")
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT source_message_ids_json FROM agent_digests "
                "WHERE owner_user_id=? AND peer_id=? AND digest_day=?",
                (int(owner_user_id), int(peer_id), str(digest_day)),
            ).fetchone()
            conn.execute(
                """UPDATE agent_digests SET status=?, archive_message_id=COALESCE(?, archive_message_id),
                   last_error=?, updated_at=? WHERE owner_user_id=? AND peer_id=? AND digest_day=?""",
                (status, int(archive_message_id) if archive_message_id else None,
                 (error or "")[:100] or None, time.time(), int(owner_user_id), int(peer_id), str(digest_day)),
            )
            if status in {"sent", "empty"} and row:
                try:
                    source_ids = [int(value) for value in json.loads(row["source_message_ids_json"] or "[]")]
                except (TypeError, ValueError, json.JSONDecodeError):
                    source_ids = []
                for source_id in source_ids:
                    conn.execute(
                        "UPDATE agent_account_inbox SET analysis_status='done' "
                        "WHERE peer_id=? AND message_id=? AND analysis_status='classified' AND analysis_label='DIGEST'",
                        (int(peer_id), source_id),
                    )
            if status == "sent" and archive_message_id and archive_chat_id:
                scope_key = str(int(peer_id))
                pointer = conn.execute(
                    "SELECT 1 FROM agent_memory_refs WHERE scope_type='group' AND scope_key=? "
                    "AND archive_chat_id=? AND archive_message_id=? LIMIT 1",
                    (scope_key, int(archive_chat_id), int(archive_message_id)),
                ).fetchone()
                if not pointer:
                    latest = conn.execute(
                        "SELECT MAX(revision) AS revision FROM agent_memory_refs WHERE scope_type='group' AND scope_key=?",
                        (scope_key,),
                    ).fetchone()
                    revision = int(latest["revision"] or 0) + 1
                    conn.execute(
                        """INSERT OR IGNORE INTO agent_memory_refs
                           (scope_type, scope_key, archive_chat_id, archive_message_id, revision, tags_json, created_at)
                           VALUES ('group', ?, ?, ?, ?, ?, ?)""",
                        (scope_key, int(archive_chat_id), int(archive_message_id), revision,
                         json.dumps(["сводка", str(digest_day)], ensure_ascii=False), time.time()),
                    )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def source_ids(owner_user_id: int, peer_id: int, digest_day: str) -> list[int]:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT source_message_ids_json FROM agent_digests WHERE owner_user_id=? AND peer_id=? AND digest_day=?",
                (int(owner_user_id), int(peer_id), str(digest_day)),
            ).fetchone()
            try:
                return [int(value) for value in json.loads(row["source_message_ids_json"] or "[]")] if row else []
            except (TypeError, ValueError, json.JSONDecodeError):
                return []
        finally:
            conn.close()
