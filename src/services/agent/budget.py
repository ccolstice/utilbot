"""Shared per-owner request budget for every SIWC call made by Secretary Agent."""

from __future__ import annotations

import asyncio
import time

from src.db.database import get_connection

AGENT_TASK_LOCK = asyncio.Lock()


class AgentBudgetExceeded(RuntimeError):
    """The local safety budget is exhausted; this is not an OpenAI quota report."""

    def __init__(self, request_kind: str, retry_at: float | None = None):
        label = "автоматических" if request_kind == "automatic" else "ручных"
        super().__init__(f"Внутренний лимит {label} запросов SIWC исчерпан. Повтори позже.")
        self.retry_at = float(retry_at) if retry_at is not None else None


class AgentRequestBudget:
    DAILY_TOTAL = 30
    DAILY_AUTOMATIC = 20
    DAILY_MANUAL = 10
    HOURLY_TOTAL = 5

    @classmethod
    def reserve(cls, owner_user_id: int, request_kind: str, *, now: float | None = None) -> bool:
        if request_kind not in {"automatic", "manual"}:
            raise ValueError("Invalid agent request budget category.")
        now = float(now if now is not None else time.time())
        utc_day_start = int(now // 86400) * 86400
        conn = get_connection()
        try:
            conn.execute("DELETE FROM agent_ai_requests WHERE created_at < ?", (now - 8 * 86400,))
            # A single conditional INSERT keeps the count-and-reserve operation atomic.
            cursor = conn.execute(
                """INSERT INTO agent_ai_requests(owner_user_id, request_kind, created_at)
                   SELECT ?, ?, ?
                   WHERE (SELECT COUNT(*) FROM agent_ai_requests
                          WHERE owner_user_id=? AND created_at>=?) < ?
                     AND (SELECT COUNT(*) FROM agent_ai_requests
                          WHERE owner_user_id=? AND request_kind=? AND created_at>=?) < ?
                     AND (SELECT COUNT(*) FROM agent_ai_requests
                          WHERE owner_user_id=? AND created_at>=?) < ?""",
                (int(owner_user_id), request_kind, now,
                 int(owner_user_id), utc_day_start, cls.DAILY_TOTAL,
                 int(owner_user_id), request_kind, utc_day_start,
                 cls.DAILY_AUTOMATIC if request_kind == "automatic" else cls.DAILY_MANUAL,
                 int(owner_user_id), now - 3600, cls.HOURLY_TOTAL),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    @classmethod
    def next_available_at(cls, owner_user_id: int, request_kind: str, *, now: float | None = None) -> float:
        """Return the earliest reset that can satisfy every currently exhausted cap."""
        now = float(now if now is not None else time.time())
        day_start = int(now // 86400) * 86400
        conn = get_connection()
        try:
            total_today = int(conn.execute(
                "SELECT COUNT(*) AS n FROM agent_ai_requests WHERE owner_user_id=? AND created_at>=?",
                (int(owner_user_id), day_start),
            ).fetchone()["n"])
            category_today = int(conn.execute(
                "SELECT COUNT(*) AS n FROM agent_ai_requests WHERE owner_user_id=? AND request_kind=? AND created_at>=?",
                (int(owner_user_id), request_kind, day_start),
            ).fetchone()["n"])
            recent = conn.execute(
                "SELECT created_at FROM agent_ai_requests WHERE owner_user_id=? AND created_at>=? ORDER BY created_at ASC",
                (int(owner_user_id), now - 3600),
            ).fetchall()
            resets = []
            daily_kind_limit = cls.DAILY_AUTOMATIC if request_kind == "automatic" else cls.DAILY_MANUAL
            if total_today >= cls.DAILY_TOTAL or category_today >= daily_kind_limit:
                resets.append(day_start + 86400)
            if len(recent) >= cls.HOURLY_TOTAL and recent:
                resets.append(float(recent[0]["created_at"]) + 3600)
            return max(resets) if resets else now + 60
        finally:
            conn.close()
