"""Owner-confirmed Telegram action proposals with durable idempotency state."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone

from src.db.database import get_connection


class AgentActionStore:
    ALLOWED = {"reply", "reaction"}

    @staticmethod
    def create_auto_reply(owner_user_id: int, peer_id: int, source_message_id: int,
                          payload: dict, *, max_per_day: int = 5, cooldown_seconds: int = 600) -> dict:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        key = hashlib.sha256(
            f"{int(owner_user_id)}:auto_reply:{int(peer_id)}:{int(source_message_id)}:{digest}".encode("utf-8")
        ).hexdigest()[:32]
        now = time.time()
        day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        conn = get_connection()
        try:
            prior = conn.execute(
                "SELECT * FROM agent_actions WHERE idempotency_key=?", (key,),
            ).fetchone()
            if prior:
                return {"status": str(prior["status"]), "idempotency_key": key, "duplicate": True}
            group = conn.execute(
                "SELECT auto_reply, enabled, monitor_enabled FROM agent_groups WHERE owner_user_id=? AND peer_id=?",
                (int(owner_user_id), int(peer_id)),
            ).fetchone()
            if not group or not all(bool(group[name]) for name in ("auto_reply", "enabled", "monitor_enabled")):
                return {"status": "disabled"}
            count = conn.execute(
                """SELECT COUNT(*) AS n FROM agent_actions WHERE owner_user_id=? AND source_peer_id=?
                   AND action_type='auto_reply' AND created_at>=? AND status IN ('proposed','sending','sent','uncertain')""",
                (int(owner_user_id), int(peer_id), day_start),
            ).fetchone()
            if int(count["n"] or 0) >= max(1, min(int(max_per_day), 5)):
                return {"status": "daily_limit"}
            recent = conn.execute(
                """SELECT MAX(created_at) AS latest FROM agent_actions WHERE owner_user_id=? AND source_peer_id=?
                   AND action_type='auto_reply' AND status IN ('proposed','sending','sent','uncertain')""",
                (int(owner_user_id), int(peer_id)),
            ).fetchone()
            latest = recent["latest"] if recent else None
            if latest is not None and now - float(latest) < max(600, int(cooldown_seconds)):
                return {"status": "cooldown"}
            conn.execute(
                """INSERT INTO agent_actions
                   (idempotency_key, owner_user_id, action_type, source_peer_id, source_message_id,
                    payload_json, payload_hash, status, expires_at, created_at, updated_at)
                   VALUES (?, ?, 'auto_reply', ?, ?, ?, ?, 'proposed', ?, ?, ?)""",
                (key, int(owner_user_id), int(peer_id), int(source_message_id), canonical, digest,
                 now + 900, now, now),
            )
            conn.commit()
            return {"status": "proposed", "idempotency_key": key, "duplicate": False}
        finally:
            conn.close()

    @staticmethod
    def create_proposal(owner_user_id: int, action_type: str, peer_id: int,
                        source_message_id: int, payload: dict, ttl_seconds: int = 900) -> dict:
        if action_type not in AgentActionStore.ALLOWED:
            raise ValueError("Unsupported agent action.")
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        key = hashlib.sha256(
            f"{int(owner_user_id)}:{action_type}:{int(peer_id)}:{int(source_message_id)}:{digest}".encode("utf-8")
        ).hexdigest()[:32]
        now = time.time()
        conn = get_connection()
        try:
            prior = conn.execute(
                "SELECT 1 FROM agent_actions WHERE idempotency_key=?", (key,),
            ).fetchone()
            conn.execute(
                """INSERT OR IGNORE INTO agent_actions
                   (idempotency_key, owner_user_id, action_type, source_peer_id, source_message_id,
                    payload_json, payload_hash, status, expires_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?)""",
                (key, int(owner_user_id), action_type, int(peer_id), int(source_message_id),
                 canonical, digest, now + max(60, min(int(ttl_seconds), 3600)), now, now),
            )
            row = conn.execute(
                "SELECT * FROM agent_actions WHERE idempotency_key=?", (key,),
            ).fetchone()
            conn.commit()
            if not row:
                raise RuntimeError("Agent action proposal could not be stored.")
            result = {name: row[name] for name in row.keys()}
            result["duplicate"] = prior is not None
            return result
        finally:
            conn.close()

    @staticmethod
    def get_for_owner(action_id: str, owner_user_id: int) -> dict | None:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM agent_actions WHERE idempotency_key=? AND owner_user_id=?",
                (str(action_id)[:200], int(owner_user_id)),
            ).fetchone()
            if not row:
                return None
            result = {name: row[name] for name in row.keys()}
            try:
                result["payload"] = json.loads(result.pop("payload_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                result["payload"] = {}
            return result
        finally:
            conn.close()

    @staticmethod
    def claim_for_send(action_id: str, owner_user_id: int) -> dict:
        now = time.time()
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM agent_actions WHERE idempotency_key=? AND owner_user_id=?",
                (str(action_id)[:200], int(owner_user_id)),
            ).fetchone()
            if not row:
                return {"status": "not_found"}
            if row["status"] == "sent":
                return {"status": "sent", "remote_message_id": row["remote_message_id"]}
            if row["status"] == "sending":
                return {"status": "uncertain"}
            if row["status"] != "proposed":
                return {"status": str(row["status"])}
            if row["expires_at"] is not None and float(row["expires_at"]) < now:
                conn.execute(
                    "UPDATE agent_actions SET status='expired', updated_at=? WHERE idempotency_key=? AND status='proposed'",
                    (now, str(action_id)),
                )
                conn.commit()
                return {"status": "expired"}
            cursor = conn.execute(
                "UPDATE agent_actions SET status='sending', updated_at=? WHERE idempotency_key=? AND owner_user_id=? AND status='proposed'",
                (now, str(action_id), int(owner_user_id)),
            )
            if cursor.rowcount != 1:
                conn.commit()
                return {"status": "uncertain"}
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                payload = {}
            conn.commit()
            return {"status": "claimed", "action_type": str(row["action_type"]),
                    "source_peer_id": int(row["source_peer_id"]),
                    "source_message_id": int(row["source_message_id"]), "payload": payload}
        finally:
            conn.close()

    @staticmethod
    def finish(action_id: str, status: str, remote_message_id: int | None = None) -> None:
        if status not in {"sent", "uncertain", "failed"}:
            raise ValueError("Invalid action completion state.")
        conn = get_connection()
        try:
            conn.execute(
                """UPDATE agent_actions SET status=?, remote_message_id=COALESCE(?, remote_message_id), updated_at=?
                   WHERE idempotency_key=? AND status='sending'""",
                (status, int(remote_message_id) if remote_message_id else None, time.time(), str(action_id)),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def reject(action_id: str, owner_user_id: int) -> str:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status FROM agent_actions WHERE idempotency_key=? AND owner_user_id=?",
                (str(action_id), int(owner_user_id)),
            ).fetchone()
            if not row:
                return "not_found"
            if row["status"] != "proposed":
                return str(row["status"])
            conn.execute(
                "UPDATE agent_actions SET status='rejected', updated_at=? WHERE idempotency_key=? AND status='proposed'",
                (time.time(), str(action_id)),
            )
            conn.commit()
            return "rejected"
        finally:
            conn.close()
