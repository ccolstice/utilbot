"""Small durable queue for owner-initiated Secretary Agent tasks."""

from __future__ import annotations

import json
import time
import uuid

from src.db.database import get_connection


class AgentTaskStore:
    MAX_ATTEMPTS = 3

    @staticmethod
    def list_recent(conn, owner_user_id: int, limit: int = 12) -> list[dict]:
        rows = conn.execute(
            """SELECT id, task_type, scope_peer_id, metadata_json, status, attempts,
                      last_error, created_at, updated_at
               FROM agent_tasks WHERE owner_user_id=? ORDER BY created_at DESC LIMIT ?""",
            (int(owner_user_id), max(1, min(int(limit), 20))),
        ).fetchall()
        items = []
        for row in rows:
            item = {key: row[key] for key in row.keys()}
            try:
                item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                item["metadata"] = {}
            items.append(item)
        return items

    @staticmethod
    def retry_failed(conn, task_id: str, owner_user_id: int) -> bool:
        cursor = conn.execute(
            """UPDATE agent_tasks SET status='queued', attempts=0, next_attempt_at=?,
               lease_until=NULL, lease_token=NULL, last_error=NULL, updated_at=?
               WHERE id=? AND owner_user_id=? AND status='failed'""",
            (time.time(), time.time(), str(task_id), int(owner_user_id)),
        )
        return cursor.rowcount == 1

    @staticmethod
    def find_by_source_message(conn, owner_user_id: int, source_message_id: int) -> str | None:
        row = conn.execute(
            "SELECT id FROM agent_tasks WHERE owner_user_id=? AND source_message_id=?",
            (int(owner_user_id), int(source_message_id)),
        ).fetchone()
        return str(row["id"]) if row else None

    @staticmethod
    def enqueue_manual_question(conn, owner_user_id: int, source_message_id: int, question: str,
                                chat_id: int, response_message_id: int,
                                scope_peer_id: int | None = None) -> str:
        existing_id = AgentTaskStore.find_by_source_message(conn, owner_user_id, source_message_id)
        if existing_id:
            return existing_id
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM agent_tasks WHERE owner_user_id=? AND status IN ('queued','processing')",
            (int(owner_user_id),),
        ).fetchone()
        if active and int(active["n"] or 0) >= 10:
            raise RuntimeError("Secretary Agent queue is full.")
        task_id = uuid.uuid4().hex
        now = time.time()
        metadata = json.dumps({"question": question[:3000]}, ensure_ascii=False, separators=(",", ":"))
        conn.execute(
            """INSERT INTO agent_tasks
               (id, owner_user_id, source_message_id, task_type, scope_peer_id, metadata_json, status, next_attempt_at,
                result_chat_id, result_message_id, created_at, updated_at)
               VALUES (?, ?, ?, 'manual_question', ?, ?, 'queued', ?, ?, ?, ?, ?)
               ON CONFLICT(owner_user_id, source_message_id) DO NOTHING""",
            (task_id, int(owner_user_id), int(source_message_id),
             int(scope_peer_id) if scope_peer_id is not None else None, metadata, now,
             int(chat_id), int(response_message_id), now, now),
        )
        existing_id = AgentTaskStore.find_by_source_message(conn, owner_user_id, source_message_id)
        if not existing_id:
            raise RuntimeError("Agent task could not be recorded.")
        conn.execute(
            """DELETE FROM agent_tasks WHERE id IN (
                 SELECT id FROM agent_tasks WHERE status IN ('completed','failed','cancelled')
                 ORDER BY updated_at DESC LIMIT -1 OFFSET 200
               )"""
        )
        return existing_id

    @staticmethod
    def enqueue_archive_backfill(conn, owner_user_id: int, scope_peer_id: int, days: int, limit: int,
                                 chat_id: int, response_message_id: int) -> str:
        existing = conn.execute(
            """SELECT id FROM agent_tasks WHERE owner_user_id=?
               AND task_type='archive_backfill' AND status IN ('queued','processing') ORDER BY created_at LIMIT 1""",
            (int(owner_user_id),),
        ).fetchone()
        if existing:
            return str(existing["id"])
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM agent_tasks WHERE owner_user_id=? AND status IN ('queued','processing')",
            (int(owner_user_id),),
        ).fetchone()
        if active and int(active["n"] or 0) >= 10:
            raise RuntimeError("Secretary Agent queue is full.")
        task_id = uuid.uuid4().hex
        now = time.time()
        metadata = json.dumps({"days": max(1, min(int(days), 30)),
                               "limit": max(100, min(int(limit), 3000))}, separators=(",", ":"))
        conn.execute(
            """INSERT INTO agent_tasks
               (id, owner_user_id, task_type, scope_peer_id, metadata_json, status, next_attempt_at,
                result_chat_id, result_message_id, created_at, updated_at)
               VALUES (?, ?, 'archive_backfill', ?, ?, 'queued', ?, ?, ?, ?, ?)""",
            (task_id, int(owner_user_id), int(scope_peer_id), metadata, now,
             int(chat_id), int(response_message_id), now, now),
        )
        return task_id

    @staticmethod
    def is_cancelled(task_id: str, owner_user_id: int) -> bool:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status FROM agent_tasks WHERE id=? AND owner_user_id=?",
                (str(task_id), int(owner_user_id)),
            ).fetchone()
            return not row or str(row["status"]) == "cancelled"
        finally:
            conn.close()

    @staticmethod
    def get_task_metadata(task_id: str) -> dict:
        conn = get_connection()
        try:
            row = conn.execute("SELECT metadata_json FROM agent_tasks WHERE id=?", (str(task_id),)).fetchone()
            if not row:
                return {}
            try:
                value = json.loads(row["metadata_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                return {}
            return value if isinstance(value, dict) else {}
        finally:
            conn.close()

    @staticmethod
    def update_task_progress(task_id: str, **updates) -> bool:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT metadata_json FROM agent_tasks WHERE id=? AND status='processing'", (str(task_id),),
            ).fetchone()
            if not row:
                return False
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            metadata.update(updates)
            cursor = conn.execute(
                "UPDATE agent_tasks SET metadata_json=?, updated_at=? WHERE id=? AND status='processing'",
                (json.dumps(metadata, ensure_ascii=False, separators=(",", ":")), time.time(), str(task_id)),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    @staticmethod
    def claim_next(conn, lease_seconds: int = 3600) -> dict | None:
        now = time.time()
        # Skip two writes, BEGIN and COMMIT when there is nothing to recover or run.
        if not conn.execute(
            """SELECT 1 FROM agent_tasks WHERE
               (status='processing' AND lease_until<?) OR
               (status='queued' AND task_type IN ('manual_question','archive_backfill') AND next_attempt_at<=?)
               LIMIT 1""", (now, now),
        ).fetchone():
            return None
        # A worker that died while holding a lease leaves no long-lived task lock.
        conn.execute(
            """UPDATE agent_tasks SET status='failed', lease_until=NULL, lease_token=NULL,
               last_error='worker_lease_expired', updated_at=?
               WHERE status='processing' AND lease_until IS NOT NULL AND lease_until < ? AND attempts >= ?""",
            (now, now, AgentTaskStore.MAX_ATTEMPTS),
        )
        conn.execute(
            """UPDATE agent_tasks SET status='queued', lease_until=NULL, lease_token=NULL,
               updated_at=? WHERE status='processing' AND lease_until IS NOT NULL
               AND lease_until < ? AND attempts < ?""",
            (now, now, AgentTaskStore.MAX_ATTEMPTS),
        )
        row = conn.execute(
            """SELECT id FROM agent_tasks WHERE status='queued' AND task_type IN ('manual_question','archive_backfill')
               AND next_attempt_at <= ?
               ORDER BY created_at LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return None
        task_id = str(row["id"])
        lease_token = uuid.uuid4().hex
        conn.execute(
            """UPDATE agent_tasks SET status='processing', attempts=attempts+1,
               lease_until=?, lease_token=?, updated_at=? WHERE id=? AND status='queued'""",
            (now + max(30, int(lease_seconds)), lease_token, now, task_id),
        )
        claimed = conn.execute(
            "SELECT * FROM agent_tasks WHERE id=? AND status='processing' AND lease_token=?",
            (task_id, lease_token),
        ).fetchone()
        if not claimed:
            return None
        task = {key: claimed[key] for key in claimed.keys()}
        try:
            task["metadata"] = json.loads(task.pop("metadata_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            task["metadata"] = {}
        return task

    @staticmethod
    def complete(conn, task_id: str, lease_token: str) -> bool:
        cursor = conn.execute(
            """UPDATE agent_tasks SET status='completed', lease_until=NULL, lease_token=NULL,
               last_error=NULL, updated_at=? WHERE id=? AND status='processing' AND lease_token=?""",
            (time.time(), task_id, lease_token),
        )
        return cursor.rowcount == 1

    @staticmethod
    def defer_until(conn, task_id: str, lease_token: str, retry_at: float) -> bool:
        """Return a budget-blocked task to the durable queue without spending retry attempts."""
        now = time.time()
        cursor = conn.execute(
            """UPDATE agent_tasks SET status='queued', next_attempt_at=?, lease_until=NULL,
               lease_token=NULL, last_error='budget_exhausted', updated_at=?
               WHERE id=? AND status='processing' AND lease_token=?""",
            (max(now + 60, float(retry_at)), now, str(task_id), str(lease_token)),
        )
        return cursor.rowcount == 1

    @classmethod
    def retry_or_fail(cls, conn, task_id: str, lease_token: str, attempts: int, error_name: str,
                      *, retry_allowed: bool) -> bool:
        now = time.time()
        attempts = int(attempts)
        if not retry_allowed or attempts >= cls.MAX_ATTEMPTS:
            status, next_at = "failed", now
        else:
            status = "queued"
            next_at = now + min(300, 15 * (2 ** max(0, attempts - 1)))
        cursor = conn.execute(
            """UPDATE agent_tasks SET status=?, next_attempt_at=?, lease_until=NULL,
               lease_token=NULL, last_error=?, updated_at=?
               WHERE id=? AND status='processing' AND lease_token=?""",
            (status, next_at, str(error_name)[:100], now, task_id, lease_token),
        )
        return cursor.rowcount == 1

    @staticmethod
    def cancel(conn, task_id: str, owner_user_id: int) -> bool:
        cursor = conn.execute(
            """UPDATE agent_tasks SET status='cancelled', lease_until=NULL, lease_token=NULL,
               updated_at=? WHERE id=? AND owner_user_id=? AND status IN ('queued','processing')""",
            (time.time(), task_id, int(owner_user_id)),
        )
        return cursor.rowcount == 1
