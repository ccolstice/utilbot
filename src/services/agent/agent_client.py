from __future__ import annotations

import json
import asyncio
import logging
from urllib.parse import urlsplit

import aiohttp

from src.services.agent.budget import AgentBudgetExceeded, AgentRequestBudget
from src.services.agent.session_store import AgentSessionStore

class _PriorityRequestGate:
    """Serialize endpoint calls while letting manual owner requests cut in line."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active = False
        self._manual_waiters = 0

    async def acquire(self, request_kind: str) -> float:
        started = asyncio.get_running_loop().time()
        if request_kind == "manual":
            async with self._condition:
                self._manual_waiters += 1
                try:
                    while self._active:
                        await self._condition.wait()
                    self._active = True
                finally:
                    self._manual_waiters -= 1
                    self._condition.notify_all()
        else:
            async with self._condition:
                while self._active or self._manual_waiters:
                    await self._condition.wait()
                self._active = True
        return asyncio.get_running_loop().time() - started

    async def release(self) -> None:
        async with self._condition:
            self._active = False
            self._condition.notify_all()


_GLOBAL_AGENT_REQUEST_LOCK = _PriorityRequestGate()
logger = logging.getLogger(__name__)


class AgentEndpointError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, safe_detail: str = ""):
        super().__init__(message)
        self.retryable = retryable
        self.safe_detail = safe_detail


class AgentClient:
    """Authenticated client for C.C.earch's owner-only agent endpoint."""

    MAX_RESPONSE_BYTES = 768 * 1024

    def __init__(self, url: str, token: str, *, timeout_seconds: float = 240,
                 request_budget_enabled: bool | None = None):
        self.url = url.strip()
        self.token = token.strip()
        self.timeout_seconds = timeout_seconds
        self.request_budget_enabled = (
            None if request_budget_enabled is None else bool(request_budget_enabled)
        )
        parsed = urlsplit(self.url)
        local_http = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if not self.token or parsed.username or parsed.password or not parsed.hostname or (parsed.scheme != "https" and not local_http):
            raise ValueError("Agent endpoint must use HTTPS (or loopback HTTP for local testing) and have a token.")

    async def respond(self, *, user_id: int, request_id: str, input_items: list[dict], tools: list[dict],
                      reasoning_effort: str = "low", request_kind: str = "manual") -> dict:
        # The SIWC account is shared by the existing personal bots. Serialize
        # every request so automatic monitoring cannot flood a manual task.
        queue_wait = await _GLOBAL_AGENT_REQUEST_LOCK.acquire(request_kind)
        if queue_wait >= 1:
            logger.info("Secretary Agent request queue wait request_kind=%s wait_seconds=%.2f",
                        request_kind, queue_wait)
        try:
            return await self._respond_locked(
                user_id=user_id, request_id=request_id, input_items=input_items,
                tools=tools, reasoning_effort=reasoning_effort, request_kind=request_kind,
            )
        finally:
            await _GLOBAL_AGENT_REQUEST_LOCK.release()

    async def _respond_locked(self, *, user_id: int, request_id: str, input_items: list[dict], tools: list[dict],
                              reasoning_effort: str = "low", request_kind: str = "manual") -> dict:
        if not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("A valid Telegram owner ID is required.")
        if not request_id or len(request_id) > 128:
            raise ValueError("Invalid agent request ID.")
        budget_enabled = self.request_budget_enabled
        if budget_enabled is None:
            budget_enabled = await asyncio.to_thread(AgentSessionStore.request_budget_enabled)
        if budget_enabled:
            reserved = await asyncio.to_thread(AgentRequestBudget.reserve, user_id, request_kind)
            if not reserved:
                retry_at = await asyncio.to_thread(AgentRequestBudget.next_available_at, user_id, request_kind)
                raise AgentBudgetExceeded(request_kind, retry_at=retry_at)
        payload = {
            "user_id": user_id,
            "request_id": request_id,
            "input": input_items,
            "tools": tools,
            "reasoning_effort": reasoning_effort,
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request_bytes = len(body)
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds, connect=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                self.url,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
                data=body,
                allow_redirects=False,
            ) as response:
                if response.content_length is not None and response.content_length > self.MAX_RESPONSE_BYTES:
                    raise RuntimeError("C.C.earch returned an oversized agent response.")
                raw = await response.content.read(self.MAX_RESPONSE_BYTES + 1)
                logger.info(
                    "Secretary Agent endpoint transfer request_kind=%s request_bytes=%s response_bytes=%s status=%s",
                    request_kind, request_bytes, len(raw), response.status,
                )
                if len(raw) > self.MAX_RESPONSE_BYTES:
                    raise RuntimeError("C.C.earch returned an oversized agent response.")
                content_type = (response.headers.get("Content-Type") or "missing").split(";", 1)[0].strip().lower()
                retryable_status = response.status in {408, 429, 500, 502, 503, 504}
                try:
                    result = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    detail = (
                        f"C.C.earch returned a non-JSON response "
                        f"(HTTP {response.status}, content-type {content_type})."
                    )
                    if response.status >= 400:
                        raise AgentEndpointError(
                            detail, retryable=retryable_status, safe_detail=detail,
                        ) from exc
                    raise RuntimeError(detail) from exc
                if response.status != 200:
                    message = str(result.get("error") or "Agent request failed.") if isinstance(result, dict) else "Agent request failed."
                    detail = f"C.C.earch returned HTTP {response.status} (content-type {content_type})."
                    raise AgentEndpointError(message[:500], retryable=retryable_status, safe_detail=detail)
                if not isinstance(result, dict) or result.get("ok") is not True or result.get("status") != "completed":
                    raise RuntimeError("C.C.earch returned an incomplete agent response.")
                if result.get("request_id") != request_id or not isinstance(result.get("text"), str):
                    raise RuntimeError("C.C.earch returned a mismatched agent response.")
                if not isinstance(result.get("tool_calls"), list) or not isinstance(result.get("output_items"), list):
                    raise RuntimeError("C.C.earch returned invalid function-call data.")
                return result
