from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import suppress
from typing import Any

import aiohttp

from src.config import Settings
from src.db.database import DATABASE_BACKEND, get_connection
from src.services.chatgpt_ai_service import ChatGptAiService
from src.services.agent.task_store import AgentTaskStore
from src.services.agent.session_store import AgentSessionStore, decode_session_key
from src.services.agent.reaction_emoji import (
    DEFAULT_OWNER_REACTIONS,
    DEFAULT_TARGET_REACTIONS,
    parse_reaction_emoji_list,
)
from src.services.agent.budget import AgentBudgetExceeded
from src.services.secretary_commands import (
    COMMAND_RE,
    FLIP_MAP,
    TINY_CYRILLIC_MAP,
    TINY_MAP,
    TYPE_CHARACTER_INTERVAL,
    TYPE_GRAPHEMES_PER_UPDATE,
    graphemes as _graphemes,
    parse_duration,
)

logger = logging.getLogger(__name__)
_DB_LOCK = threading.Lock()

AI_MODE_COMMANDS = {
    ".быдло": "bydlo",
    ".троль": "troll",
    ".офис": "office",
    ".решала": "reshala",
    ".все": None,
}
TELEGRAM_TEXT_LIMIT = 4096


def _telegram_text_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _truncate_telegram_text(text: str, max_units: int = 3900) -> str:
    parts: list[str] = []
    units = 0
    for cluster in _graphemes(text):
        width = _telegram_text_units(cluster)
        if units + width > max_units:
            break
        parts.append(cluster)
        units += width
    return "".join(parts)


class TelegramApiError(RuntimeError):
    def __init__(self, method: str, payload: dict[str, Any]):
        self.method = method
        self.code = payload.get("error_code")
        self.retry_after = (payload.get("parameters") or {}).get("retry_after")
        super().__init__(str(payload.get("description") or f"Telegram API {method} failed"))


class SecretaryPollingConflict(RuntimeError):
    """Another process is already polling this secretary bot token."""


def _db(callable_):
    with _DB_LOCK:
        return _db_with_retries(callable_)


def _db_with_retries(callable_):
    # A failed Turso interactive transaction is rolled back remotely. Retry
    # the complete database-only callback on a fresh connection so a transient
    # Hrana SQLITE_BUSY does not strand time-sensitive jobs such as .type.
    delays = (0.15, 0.35, 0.75, 1.5)
    for attempt in range(len(delays) + 1):
        conn = get_connection()
        try:
            result = callable_(conn)
            conn.commit()
            return result
        except Exception as error:
            message = str(error).lower()
            retryable = (
                "sqlite_busy" in message
                or "database is locked" in message
                or "stream not found" in message
            )
            if not retryable or attempt >= len(delays):
                raise
            with suppress(Exception):
                conn.rollback()
            delay = delays[attempt] + random.uniform(0, 0.1)
            logger.warning("Secretary DB transaction busy; retrying attempt=%s/%s in %.2fs",
                           attempt + 1, len(delays), delay)
            time.sleep(delay)
        finally:
            with suppress(Exception):
                conn.close()


def _row_to_dict(row) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


class SecretaryService:
    """Small raw Bot API poller for the second, Business-enabled bot token."""

    def __init__(self, settings: Settings, agent_question_handler=None,
                 agent_groups_handler=None, agent_group_toggle_handler=None,
                 agent_monitor_toggle_handler=None, agent_archive_groups_handler=None,
                 agent_group_action_modes_handler=None, agent_group_action_toggle_handler=None,
                 agent_archive_config_handler=None, agent_archive_clear_handler=None,
                 agent_delete_group_data_handler=None, agent_clear_all_data_handler=None,
                 agent_revoke_session_handler=None,
                 agent_archive_configure_handler=None, agent_archive_modes_handler=None,
                 agent_archive_mode_set_handler=None, agent_backfill_handler=None,
                 agent_memory_write_handler=None, agent_confirm_action_handler=None,
                 agent_reject_action_handler=None, agent_reaction_candidates_handler=None,
                 agent_reaction_preferences_changed_handler=None,
                 agent_account_feature_validate_handler=None,
                 agent_account_feature_changed_handler=None, account_update_handler=None, ccgram_changed=None):
        self.account_update_handler = account_update_handler
        self.account_location = "в этом чате" if account_update_handler else "в Утилботе"
        self.settings = settings
        self.token = settings.secretary_bot_token
        self.owner_id = settings.secretary_owner_user_id
        self.ccgram_enabled = False
        self._ccgram_key = f"ccgram:{self.owner_id}"
        self._ccgram_changed = ccgram_changed
        self._ccgram_lock = asyncio.Lock()
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self.session: aiohttp.ClientSession | None = None
        self.active_mutes: dict[tuple[str, int], float] = {}
        self.scheduler_task: asyncio.Task | None = None
        self.scheduler_wakeup = asyncio.Event()
        self.agent_task_wakeup = asyncio.Event()
        self.chat_write_times: dict[tuple[str, int], float] = {}
        self.ai_modes: dict[tuple[str, int], str | None] = {}
        self.ai_reply_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self.ai_reply_tasks: set[asyncio.Task] = set()
        self.ai_reply_current: dict[tuple[str, int], asyncio.Task] = {}
        self.ai_reply_semaphore = asyncio.Semaphore(2)
        self.ai_album_pending: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
        self.ai_album_tasks: dict[tuple[str, int, str], asyncio.Task] = {}
        self.recent_snapshots: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
        self.background_tasks: set[asyncio.Task] = set()
        self.last_history_cleanup = 0.0
        self.agent_question_handler = agent_question_handler
        self.agent_groups_handler = agent_groups_handler
        self.agent_group_toggle_handler = agent_group_toggle_handler
        self.agent_monitor_toggle_handler = agent_monitor_toggle_handler
        self.agent_group_action_modes_handler = agent_group_action_modes_handler
        self.agent_group_action_toggle_handler = agent_group_action_toggle_handler
        self.agent_archive_groups_handler = agent_archive_groups_handler
        self.agent_archive_config_handler = agent_archive_config_handler
        self.agent_archive_clear_handler = agent_archive_clear_handler
        self.agent_delete_group_data_handler = agent_delete_group_data_handler
        self.agent_clear_all_data_handler = agent_clear_all_data_handler
        self.agent_revoke_session_handler = agent_revoke_session_handler
        self.agent_archive_configure_handler = agent_archive_configure_handler
        self.agent_archive_modes_handler = agent_archive_modes_handler
        self.agent_archive_mode_set_handler = agent_archive_mode_set_handler
        self.agent_backfill_handler = agent_backfill_handler
        self.agent_memory_write_handler = agent_memory_write_handler
        self.agent_confirm_action_handler = agent_confirm_action_handler
        self.agent_reject_action_handler = agent_reject_action_handler
        self.agent_reaction_candidates_handler = agent_reaction_candidates_handler
        self.agent_reaction_preferences_changed_handler = agent_reaction_preferences_changed_handler
        self.agent_account_feature_validate_handler = agent_account_feature_validate_handler
        self.agent_account_feature_changed_handler = agent_account_feature_changed_handler
        self.agent_waiting_for_question = False
        self.agent_waiting_for_reaction_emoji: str | None = None
        self.agent_question_scope_peer: int | None = None
        self.pending_quick_action: dict[str, Any] | None = None
        self.pending_quick_confirmation: dict[str, Any] | None = None
        self.agent_memory_input_state: dict[str, str] | None = None
        self.agent_emergency_stopped = False
        self.agent_task_worker: asyncio.Task | None = None
        self.agent_active_task_id: str | None = None

    async def _api(self, method: str, data: dict[str, Any] | None = None, *, timeout: int = 40):
        if self.session is None:
            raise RuntimeError("Secretary Bot API session is not ready")
        async with self.session.post(
            f"{self.base_url}/{method}",
            json=data or {},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            try:
                payload = await response.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                payload = {}
            if response.status != 200 or not payload.get("ok"):
                raise TelegramApiError(method, payload)
            return payload.get("result")

    async def send_agent_notification(self, text: str) -> None:
        """Deliver owner-only agent notices through this existing Secretary bot."""
        await self._api("sendMessage", {"chat_id": self.owner_id, "text": (text or "")[:3800]})

    async def send_agent_action_proposal(self, proposal: dict[str, Any]) -> None:
        action_type = proposal.get("action_type")
        payload = proposal.get("payload") or {}
        title = "Ответ в группу" if action_type == "reply" else "Реакция в группе"
        draft = str(payload.get("text") if action_type == "reply" else payload.get("emoji") or "")
        status = "Отправка разрешена только после нажатия кнопки подтверждения." if proposal.get("allowed") else (
            "Действие сейчас отключено настройкой AGENT_ALLOW_REPLIES/AGENT_ALLOW_REACTIONS; кнопка подтверждения недоступна."
        )
        buttons = []
        if proposal.get("allowed"):
            buttons.append({"text": "Подтвердить отправку", "callback_data": f"agent:actok:{proposal['id']}"})
        buttons.append({"text": "Отклонить", "callback_data": f"agent:actno:{proposal['id']}"})
        await self._api("sendMessage", {
            "chat_id": self.owner_id,
            "text": (f"📝 Черновик: {title}\nГруппа: {proposal.get('group_title')}\n"
                     f"Ответ на сообщение {proposal.get('message_id')}:\n"
                     f"{str(proposal.get('source_text') or '')[:800]}\n\nЧерновик:\n{draft[:1000]}\n\n{status}"),
            "reply_markup": {"inline_keyboard": [buttons]},
        })

    async def _save_agent_memory_command(self, chat_id: int, command_text: str) -> None:
        value = command_text.partition(" ")[2].strip()
        declaration, separator, content = value.partition("|")
        fields = declaration.strip().split(maxsplit=1)
        if not separator or not content.strip() or not fields:
            await self._api("sendMessage", {"chat_id": chat_id,
                "text": "Формат: /agentremember <group|user|topic|general> <ключ> | <заметка>\nПример: /agentremember general default | Проект запускается в одном сервисе UtilBot."})
            return
        scope_type = fields[0].lower()
        scope_key = fields[1].strip() if len(fields) > 1 else "default"
        if scope_type not in {"group", "user", "topic", "general"}:
            await self._api("sendMessage", {"chat_id": chat_id, "text": "Допустимые типы: group, user, topic, general."})
            return
        if not self.agent_memory_write_handler:
            await self._api("sendMessage", {"chat_id": chat_id, "text": "Запись долговременной памяти пока не подключена."})
            return
        try:
            result = await self.agent_memory_write_handler(scope_type, scope_key, content.strip())
            await self._api("sendMessage", {"chat_id": chat_id,
                "text": f"Память сохранена ({scope_type}: {scope_key}, редакция {result['revision']})."})
        except Exception as exc:
            logger.warning("Secretary Agent memory write failed (%s)", type(exc).__name__)
            await self._api("sendMessage", {"chat_id": chat_id, "text": f"Не удалось сохранить память ({type(exc).__name__})."})

    async def _db(self, callable_):
        return await asyncio.to_thread(_db, callable_)

    async def _remember_chat(self, connection_id: str, chat: dict[str, Any], message_date: int | None = None):
        chat_id = chat.get("id")
        chat_type = str(chat.get("type") or "")
        if not chat_id or (not connection_id and chat_type not in {"group", "supergroup"}):
            return
        connection_id = str(connection_id or "")
        now = time.time()
        key = (connection_id, int(chat_id))
        if now - self.chat_write_times.get(key, 0) < 60:
            return
        self.chat_write_times[key] = now
        seen_at = float(message_date or now)

        def save(conn):
            conn.execute(
                """INSERT INTO secretary_chats
                   (business_connection_id, chat_id, chat_type, title, username, first_name, last_name, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(business_connection_id, chat_id) DO UPDATE SET
                     chat_type=excluded.chat_type, title=excluded.title, username=excluded.username,
                     first_name=excluded.first_name, last_name=excluded.last_name,
                     last_seen_at=MAX(secretary_chats.last_seen_at, excluded.last_seen_at)""",
                (connection_id, int(chat_id), chat_type or "private", chat.get("title"),
                 chat.get("username"), chat.get("first_name"), chat.get("last_name"), seen_at),
            )

        await self._db(save)

    async def _remember_chat_safely(self, connection_id: str, chat: dict[str, Any], message_date: int | None = None):
        try:
            await self._remember_chat(connection_id, chat, message_date)
        except Exception:
            logger.exception("Secretary could not update recent-chat list chat_id=%s", chat.get("id"))

    async def _create_job(self, kind: str, connection_id: str, chat_id: int, *, message_id: int | None = None,
                          payload: dict[str, Any] | None = None, next_at: float | None = None,
                          expires_at: float | None = None, job_id: str | None = None):
        job_id = job_id or uuid.uuid4().hex
        created = time.time()
        encoded = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))

        def insert(conn):
            if kind in {"mute", "typing"}:
                conn.execute(
                    "UPDATE secretary_jobs SET status='done' WHERE kind=? AND business_connection_id=? "
                    "AND chat_id=? AND status='active'",
                    (kind, connection_id, int(chat_id)),
                )
            elif kind in {"type", "hack"}:
                conn.execute(
                    "UPDATE secretary_jobs SET status='done' WHERE kind IN ('type','hack') "
                    "AND business_connection_id=? AND chat_id=? AND status='active'",
                    (connection_id, int(chat_id)),
                )
            conn.execute(
                "INSERT OR REPLACE INTO secretary_jobs "
                "(id, kind, business_connection_id, chat_id, message_id, payload, next_at, expires_at, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (job_id, kind, connection_id, int(chat_id), message_id, encoded,
                 float(next_at if next_at is not None else created), expires_at, created),
            )

        await self._db(insert)
        self.scheduler_wakeup.set()
        return job_id

    async def _finish_job(self, job_id: str):
        await self._db(lambda conn: conn.execute(
            "UPDATE secretary_jobs SET status='done' WHERE id=?", (job_id,)
        ))

    async def _update_job(self, job_id: str, *, payload: dict[str, Any] | None = None,
                          next_at: float | None = None, expires_at: float | None = None,
                          message_id: int | None = None):
        fields, values = [], []
        if payload is not None:
            fields.append("payload=?")
            values.append(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        if next_at is not None:
            fields.append("next_at=?")
            values.append(float(next_at))
        if expires_at is not None:
            fields.append("expires_at=?")
            values.append(float(expires_at))
        if message_id is not None:
            fields.append("message_id=?")
            values.append(int(message_id))
        if not fields:
            return
        values.append(job_id)
        await self._db(lambda conn: conn.execute(
            f"UPDATE secretary_jobs SET {', '.join(fields)} WHERE id=? AND status='active'", tuple(values)
        ))
        if next_at is not None:
            self.scheduler_wakeup.set()

    async def _load_startup_state(self):
        def load(conn):
            conn.execute("DELETE FROM secretary_jobs WHERE status='done' AND created_at<?", (time.time() - 30 * 86400,))
            self._prune_history_conn(conn)
            jobs = conn.execute(
                "SELECT * FROM secretary_jobs WHERE status='active' ORDER BY next_at"
            ).fetchall()
            meta = {row["key"]: row["value"] for row in conn.execute(
                "SELECT key, value FROM secretary_meta WHERE key IN ('last_update_id', ?)", (self._ccgram_key,)
            ).fetchall()}
            offset = int(meta["last_update_id"]) + 1 if "last_update_id" in meta else None
            return [_row_to_dict(row) for row in jobs], offset, meta.get(self._ccgram_key) == "1"

        jobs, offset, enabled = await self._db(load)
        self._apply_ccgram(enabled)
        self.last_history_cleanup = time.time()
        for job in jobs:
            if not enabled and job["kind"] == "mute" and job.get("expires_at"):
                self.active_mutes[(job["business_connection_id"], int(job["chat_id"]))] = float(job["expires_at"])
        return jobs, offset

    @staticmethod
    def _prune_history_conn(conn):
        conn.execute(
            "DELETE FROM secretary_message_snapshots WHERE rowid IN (SELECT rowid FROM secretary_message_snapshots WHERE updated_at<? LIMIT 5000)",
            (time.time() - 90 * 86400,),
        )
        conn.execute(
            "DELETE FROM secretary_message_events WHERE id IN (SELECT id FROM secretary_message_events WHERE created_at<? LIMIT 5000)",
            (time.time() - 365 * 86400,),
        )

    async def _prune_history(self):
        await self._db(self._prune_history_conn)
        self.last_history_cleanup = time.time()

    def _spawn_background(self, coroutine, *, name: str):
        task = asyncio.create_task(coroutine, name=name)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    async def _save_offset(self, update_id: int, *, success: bool):
        # Acknowledge and clear a recovered failure in one transaction. Keep
        # dead letters available for explicit retry after advancing the offset.
        def acknowledge(conn):
            if success:
                conn.execute("DELETE FROM secretary_update_failures WHERE update_id=?", (update_id,))
            conn.execute(
                "INSERT INTO secretary_meta(key, value) VALUES('last_update_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(update_id),)
            )
        await self._db(acknowledge)

    async def _record_update_failure(self, update: dict[str, Any], error: Exception) -> int:
        update_id = int(update.get("update_id") or 0)
        encoded = json.dumps(update, ensure_ascii=False, separators=(",", ":"))
        message = str(error)[:1000]
        def save(conn):
            conn.execute(
                """INSERT INTO secretary_update_failures(update_id, payload, error, attempts, dead_letter, updated_at)
                   VALUES (?, ?, ?, 1, 0, ?)
                   ON CONFLICT(update_id) DO UPDATE SET payload=excluded.payload, error=excluded.error,
                     attempts=secretary_update_failures.attempts+1, updated_at=excluded.updated_at""",
                (update_id, encoded, message, time.time()),
            )
            row = conn.execute(
                "SELECT attempts FROM secretary_update_failures WHERE update_id=?", (update_id,)
            ).fetchone()
            conn.execute(
                """DELETE FROM secretary_update_failures
                   WHERE dead_letter=1 AND update_id NOT IN (
                     SELECT update_id FROM secretary_update_failures
                     WHERE dead_letter=1 ORDER BY updated_at DESC LIMIT 1000
                   )"""
            )
            return int(row["attempts"] or 1)
        return await self._db(save)

    async def _clear_update_failure(self, update_id: int):
        await self._db(lambda conn: conn.execute(
            "DELETE FROM secretary_update_failures WHERE update_id=?", (update_id,)
        ))

    async def _list_update_failures(self, limit: int = 20):
        def load(conn):
            rows = conn.execute(
                "SELECT update_id, error, attempts, updated_at FROM secretary_update_failures "
                "WHERE dead_letter=1 ORDER BY updated_at DESC LIMIT ?", (max(1, min(50, limit)),)
            ).fetchall()
            return [_row_to_dict(row) for row in rows]
        return await self._db(load)

    async def _get_update_failure(self, update_id: int):
        return await self._db(lambda conn: _row_to_dict(conn.execute(
            "SELECT payload FROM secretary_update_failures WHERE update_id=? AND dead_letter=1",
            (int(update_id),),
        ).fetchone()))

    async def _show_update_failures(self, chat_id: int, message_id: int | None = None):
        failures = await self._list_update_failures()
        if not failures:
            await self._render_control_panel(chat_id, "Очередь отказавших обновлений пуста.", [
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ], message_id)
            return
        keyboard = []
        for row in failures:
            error = str(row.get("error") or "ошибка")[:42]
            keyboard.append([{"text": f"↻ #{row['update_id']} · {error}",
                              "callback_data": f"fail:retry:{int(row['update_id'])}"}])
        keyboard.append([{"text": "🔄 Обновить", "callback_data": "fail:list"}])
        keyboard.append([{"text": "🏠 Меню", "callback_data": "hist:menu"}])
        await self._render_control_panel(chat_id,
            "Обновления, которые трижды завершились ошибкой. Нажатие «повторить» запускает их обработчик ещё раз; если ошибка была после внешнего действия, возможен повтор этого действия.",
            keyboard, message_id)

    async def _retry_update_failure(self, update_id: int) -> bool:
        row = await self._get_update_failure(update_id)
        if not row:
            return False
        update = json.loads(row["payload"])
        await self._handle_update(update)
        await self._clear_update_failure(update_id)
        return True

    async def _list_chats(self):
        def load(conn):
            rows = conn.execute(
                "SELECT business_connection_id, chat_id, chat_type, title, username, first_name, last_name "
                "FROM secretary_chats WHERE chat_type IN ('private','group','supergroup') "
                "ORDER BY last_seen_at DESC LIMIT 20"
            ).fetchall()
            return [_row_to_dict(row) for row in rows]
        return await self._db(load)

    async def miniapp_business_chats(self) -> list[dict[str, Any]]:
        """Owner Mini App view: Business private chats with their current reply mode."""
        def load(conn):
            rows = conn.execute(
                """SELECT c.business_connection_id, c.chat_id, c.title, c.username,
                          c.first_name, c.last_name, m.mode
                   FROM secretary_chats c
                   LEFT JOIN secretary_ai_modes m
                     ON m.business_connection_id=c.business_connection_id AND m.chat_id=c.chat_id
                   WHERE c.chat_type='private' AND c.business_connection_id<>''
                   ORDER BY c.last_seen_at DESC LIMIT 100"""
            ).fetchall()
            return [_row_to_dict(row) for row in rows]
        return await self._db(load)

    async def miniapp_set_business_mode(self, connection_id: str, chat_id: int,
                                        mode: str | None) -> None:
        if mode not in {None, "bydlo", "troll", "office", "reshala"}:
            raise ValueError("Неизвестный режим секретаря.")
        exists = await self._db(lambda conn: conn.execute(
            "SELECT 1 FROM secretary_chats WHERE business_connection_id=? AND chat_id=? AND chat_type='private'",
            (str(connection_id), int(chat_id)),
        ).fetchone())
        if not exists:
            raise PermissionError("Этот чат не найден среди подключённых Business-диалогов.")
        await self._set_ai_mode(str(connection_id), int(chat_id), mode)

    async def _get_chat(self, chat_id: int):
        return await self._db(lambda conn: _row_to_dict(conn.execute(
            "SELECT * FROM secretary_chats WHERE chat_id=? ORDER BY last_seen_at DESC LIMIT 1", (int(chat_id),)
        ).fetchone()))

    async def _set_session(self, owner_id: int, connection_id: str, chat_id: int):
        await self._db(lambda conn: conn.execute(
            "INSERT INTO secretary_sessions(owner_id, business_connection_id, chat_id, updated_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(owner_id) DO UPDATE SET business_connection_id=excluded.business_connection_id, "
            "chat_id=excluded.chat_id, updated_at=excluded.updated_at",
            (int(owner_id), connection_id, int(chat_id), time.time()),
        ))

    async def _get_session(self, owner_id: int):
        return await self._db(lambda conn: _row_to_dict(conn.execute(
            "SELECT c.* FROM secretary_sessions s JOIN secretary_chats c "
            "ON c.business_connection_id=s.business_connection_id AND c.chat_id=s.chat_id WHERE s.owner_id=?",
            (int(owner_id),),
        ).fetchone()))

    @staticmethod
    def _chat_label(chat: dict[str, Any]) -> str:
        title = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
        if not title:
            title = f"Чат {chat.get('chat_id')}"
        if chat.get("username"):
            title += f" (@{chat['username']})"
        return title[:60]

    async def _show_chats(self, chat_id: int):
        chats = await self._list_chats()
        if not chats:
            await self._render_control_panel(chat_id,
                "Пока не видел чатов через Secretary Mode. Сначала включи секретаря для нужного чата и отправь там сообщение.",
                [[{"text": "🏠 Меню", "callback_data": "hist:menu"}]])
            return
        keyboard = []
        for chat in chats:
            keyboard.append([{"text": self._chat_label(chat), "callback_data": f"sec:{chat['chat_id']}"}])
        keyboard.append([{"text": "🏠 Меню", "callback_data": "hist:menu"}])
        await self._render_control_panel(chat_id,
            "Выбери чат для команд. Команды из этой лички не отправляются собеседнику; `.type текст` отправляет только сам текст.",
            keyboard)

    async def _render_control_panel(self, chat_id: int, text: str, keyboard: list[list[dict[str, str]]],
                                   message_id: int | None = None, *,
                                   reply_markup: dict[str, Any] | None = None):
        """Send the current control panel last and remove the previous one."""
        await self._clear_history_media(chat_id)
        key = f"control_panel:{self.owner_id}"
        saved = await self._db(lambda conn: conn.execute(
            "SELECT value FROM secretary_meta WHERE key=?", (key,)
        ).fetchone())
        old_id = int(saved["value"]) if saved and str(saved["value"]).isdigit() else None
        sent = await self._api("sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "reply_markup": reply_markup or {"inline_keyboard": keyboard},
        })
        new_id = int(sent["message_id"])
        await self._db(lambda conn: conn.execute(
            "INSERT INTO secretary_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(new_id)),
        ))
        for stale_id in {old_id, message_id} - {None, new_id}:
            with suppress(Exception):
                await self._api("deleteMessage", {"chat_id": chat_id, "message_id": stale_id})

    async def _clear_history_media(self, chat_id: int):
        key = f"history_media:{self.owner_id}"
        saved = await self._db(lambda conn: conn.execute(
            "SELECT value FROM secretary_meta WHERE key=?", (key,)
        ).fetchone())
        if saved and str(saved["value"]).isdigit():
            with suppress(Exception):
                await self._api("deleteMessage", {"chat_id": chat_id, "message_id": int(saved["value"])})
            await self._db(lambda conn: conn.execute("DELETE FROM secretary_meta WHERE key=?", (key,)))

    async def _show_history_media(self, chat_id: int, message: dict[str, Any] | None):
        media = self._message_media(message)
        if not media:
            return
        method, field, file_id = media
        sent = await self._api(method, {"chat_id": chat_id, field: file_id})
        await self._db(lambda conn: conn.execute(
            "INSERT INTO secretary_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"history_media:{self.owner_id}", str(sent["message_id"])),
        ))

    async def _command_feedback(self, control_chat_id: int, target_chat_id: int, status: str):
        target = await self._get_chat(target_chat_id)
        label = self._chat_label(target) if target else f"Чат {target_chat_id}"
        await self._render_control_panel(control_chat_id, f"{status}\nЧат: {label}", [
            [{"text": "💬 Выбрать чат", "callback_data": "hist:chats"}],
            [{"text": "🗂 Архив", "callback_data": "hist:root"}],
            [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
        ])

    def _apply_ccgram(self, enabled: bool) -> None:
        self.ccgram_enabled = enabled
        self.pending_quick_action = self.pending_quick_confirmation = None
        if enabled:
            self.active_mutes.clear()
        if self._ccgram_changed:
            self._ccgram_changed(enabled)

    async def _set_ccgram(self, enabled: bool) -> None:
        async with self._ccgram_lock:
            if enabled == self.ccgram_enabled:
                return

            def save(conn):
                conn.execute(
                    "INSERT INTO secretary_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (self._ccgram_key, "1" if enabled else "0"),
                )
                if enabled:
                    # Preserve promised deletions and edits already in progress.
                    conn.execute("UPDATE secretary_jobs SET status='done' WHERE status='active' "
                                 "AND kind IN ('mute','typing','spam')")

            await self._db(save)
            self._apply_ccgram(enabled)

    async def _ccgram_panel(self, chat_id: int, message_id: int | None = None):
        if chat_id != self.owner_id:
            return
        enabled = self.ccgram_enabled
        state = "включён" if enabled else "выключен"
        button = "Вернуть команды боту" if enabled else "Использую c.c.gram"
        target = "off" if enabled else "on"
        await self._render_control_panel(chat_id,
            f"Режим c.c.gram {state}\n\n"
            "В этом режиме запускай команды через ⋮ → Секретарь в нужном чате. "
            "Текст с точкой в обычном поле виден собеседнику.\n\n"
            "Для твоего аккаунта бот перестанет выполнять .type, .typing, .del, .spam, .hack, "
            ".flip, .tiny, .mute и .unmute. При включении остановятся удаление входящих, "
            "повторы и индикатор печати на сервере. Уже начатые правки и удаления по таймеру завершатся.\n\n"
            "ИИ, архив, реакции и другие подключённые аккаунты продолжат работать.", [
                [{"text": button, "callback_data": f"hist:ccgram:{target}"}],
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ], message_id)

    async def _send_dm_help(self, chat_id: int):
        if self.ccgram_enabled:
            await self._ccgram_panel(chat_id)
            return
        await self._render_control_panel(chat_id,
            "Быстрые действия в выбранном чате:\n"
            "Нажми «⚡ Действия» внизу чата — выбери действие, срок и введи текст только там, где он нужен. Перед отправкой бот покажет предпросмотр.\n\n"
            "Команды вручную (если удобнее):\n"
            "`.mute` — удалить сообщения собеседника минуту; `.unmute` — снять режим\n"
            "`.typing 30min` — показывать «печатает» заданное время\n"
            "`.type текст` — показать текст поэтапно\n"
            "`.del 100 текст` — отправить текст и удалить его через 100 секунд\n"
            "`.spam 5 текст` — отправить текст 5 раз\n"
            "`.hack`, `.flip текст`, `.tiny текст`\n\n"
            "Команды `.mute`, `.unmute` и `.typing` не отправляют текст собеседнику.\n"
            "/deleted — архив удалённых сообщений по авторам\n"
            "/edited — архив изменений по авторам\n"
            "/failures — очередь ошибок\n"
            "/agent — личные задачи Secretary Agent\n"
            "/chats — выбрать чат заново", [
                [{"text": "🤖 Агент", "callback_data": "agent:menu"}],
                [{"text": "🧾 Ошибки", "callback_data": "fail:list"}],
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ])

    async def _send_dm_menu(self, chat_id: int, message_id: int | None = None):
        keyboard = [
            [{"text": "🤖 Агент"}, {"text": "💬 Чаты"}],
            ([{"text": "📱 c.c.gram"}] if self.ccgram_enabled else
             [{"text": "⚡ Действия"}, {"text": "📱 c.c.gram"}]),
            [{"text": "🗂 Архив"}, {"text": "🧾 Ошибки"}],
            [{"text": "❔ HELP"}, {"text": "🏠 Меню"}],
        ]
        mini_app_url = self._mini_app_url()
        if mini_app_url:
            keyboard.insert(0, [{"text": "✨ Панель управления", "web_app": {"url": mini_app_url}}])
        await self._render_control_panel(chat_id,
            ("Команды выполняет c.c.gram. В чате нажми ⋮ → Секретарь." if self.ccgram_enabled else
             "Секретарь. Выбери раздел кнопками внизу чата."), [], message_id,
            reply_markup={
                "keyboard": keyboard,
                "resize_keyboard": True,
                "is_persistent": True,
            })

    @staticmethod
    def _mini_app_url() -> str:
        value = os.getenv("SECRETARY_MINI_APP_URL", "").strip()
        if not value:
            render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
            if render_url.startswith("https://"):
                value = f"{render_url}/secretary/"
        return value if value.startswith("https://") else ""

    async def _quick_actions_menu(self, chat_id: int, message_id: int | None = None):
        if self.ccgram_enabled:
            await self._ccgram_panel(chat_id)
            return
        selected = await self._get_session(self.owner_id)
        if not selected:
            await self._render_control_panel(chat_id,
                "Сначала выбери чат, где секретарь уже включён. После выбора вернись сюда и нажми «⚡ Действия».", [
                    [{"text": "💬 Выбрать чат", "callback_data": "hist:chats"}],
                    [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
                ], message_id)
            return
        label = self._chat_label(selected)
        await self._render_control_panel(chat_id,
            f"⚡ Быстрые действия\n\nЧат: {label}\n\nВыбери действие. Для отправки текста будет отдельный понятный шаг и предпросмотр.", [
                [{"text": "🔇 Mute · 1 минута", "callback_data": "hist:quick:mute"},
                 {"text": "🔊 Снять mute", "callback_data": "hist:quick:unmute"}],
                [{"text": "⌨️ Печатает · 30 сек", "callback_data": "hist:quick:typing:30s"},
                 {"text": "⌨️ Печатает · 2 мин", "callback_data": "hist:quick:typing:2m"}],
                [{"text": "⌨️ Печать · 5 мин", "callback_data": "hist:quick:typing:5m"},
                 {"text": "⏹ Остановить печать", "callback_data": "hist:quick:typing:off"}],
                [{"text": "⌨️ Напечатать текст", "callback_data": "hist:quick:text:type"}],
                [{"text": "🕒 Отправить и удалить", "callback_data": "hist:quick:del_menu"}],
                [{"text": "🔁 Повторить текст", "callback_data": "hist:quick:spam_menu"}],
                [{"text": "🙃 Перевернуть текст", "callback_data": "hist:quick:text:flip"},
                 {"text": "ᴛɪɴʏ Преобразовать", "callback_data": "hist:quick:text:tiny"}],
                [{"text": "🎭 Сценка «хакер»", "callback_data": "hist:quick:confirm:hack"}],
                [{"text": "💬 Сменить чат", "callback_data": "hist:chats"},
                 {"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ], message_id)

    async def _quick_action_text_prompt(self, chat_id: int, action: str, argument: str = "",
                                        message_id: int | None = None):
        prompts = {
            "type": "Введи текст, который секретарь постепенно напечатает в выбранном чате.",
            "flip": "Введи фразу, которую нужно перевернуть и отправить в выбранный чат.",
            "tiny": "Введи фразу, которую нужно преобразовать в маленький шрифт и отправить.",
            "del": "Введи текст. Секретарь отправит его в выбранный чат и удалит через выбранное время.",
            "spam": "Введи текст. Секретарь отправит его в выбранный чат выбранное число раз.",
        }
        self.pending_quick_action = {"action": action, "argument": argument}
        self.pending_quick_confirmation = None
        await self._render_control_panel(chat_id,
            f"{prompts[action]}\n\nПросто отправь следующим сообщением только нужный текст (до 3800 символов). Ничего не уйдёт собеседнику, пока ты не нажмёшь «Отправить». Для выхода нажми «Отмена ввода».", [
                [{"text": "Отмена ввода", "callback_data": "hist:quick_cancel"}],
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ], message_id)

    async def _quick_action_preview(self, chat_id: int, command_text: str, preview: str,
                                    description: str, message_id: int | None = None,
                                    action: str | None = None, argument: str = ""):
        self.pending_quick_action = None
        self.pending_quick_confirmation = {
            "command_text": command_text, "action": action, "argument": argument,
        }
        await self._render_control_panel(chat_id,
            f"Проверь перед отправкой\n\n{description}\n\nТекст:\n{preview[:1800]}", [
                [{"text": "✅ Отправить", "callback_data": "hist:quick_confirm"}],
                [{"text": "✏️ Изменить текст", "callback_data": "hist:quick_edit"},
                 {"text": "Отмена", "callback_data": "hist:quick_cancel"}],
            ], message_id)

    async def _run_quick_action(self, chat_id: int, command_text: str):
        if self.ccgram_enabled:
            await self._ccgram_panel(chat_id)
            return
        selected = await self._get_session(self.owner_id)
        if not selected:
            self.pending_quick_confirmation = None
            await self._quick_actions_menu(chat_id)
            return
        await self._execute(command_text, str(selected.get("business_connection_id") or ""),
                            int(selected["chat_id"]), source=None, operator_chat_id=chat_id)

    def _agent_preflight_message(self) -> str | None:
        if self.agent_emergency_stopped:
            return "Аварийная остановка включена. Очереди и мониторинг агента приостановлены. Нажми «Возобновить агента», чтобы продолжить."
        if not self.settings.agent_enabled:
            return "Агент пока выключен. Его функции не выполняются."
        if not self.settings.telethon_readonly_poc_enabled:
            return "Доступ к Telegram-группам ещё не включён в конфигурации сервиса."
        if DATABASE_BACKEND != "turso" or not self.settings.agent_session_encryption_key:
            return "Для постоянной сессии аккаунта нужны Turso и AGENT_SESSION_ENCRYPTION_KEY."
        if not os.getenv("TURSO_DATABASE_URL", "").strip() or not os.getenv("TURSO_AUTH_TOKEN", "").strip():
            return "Не заданы TURSO_DATABASE_URL и TURSO_AUTH_TOKEN."
        try:
            decode_session_key(self.settings.agent_session_encryption_key)
        except RuntimeError as exc:
            return str(exc)
        if not self.settings.chatgpt_agent_url or not self.settings.chatgpt_agent_token:
            return "SIWC endpoint агента ещё не настроен."
        if self.agent_question_handler is None:
            return "Ядро агента ещё не подключено к этому Secretary."
        return None

    async def _agent_menu(self, chat_id: int, message_id: int | None = None):
        preflight = self._agent_preflight_message()
        if preflight:
            status = preflight
            rows = [[{"text": "🏠 Меню", "callback_data": "hist:menu"}]]
        else:
            archive = None
            if self.agent_archive_config_handler:
                try:
                    archive = await self.agent_archive_config_handler()
                except Exception as exc:
                    logger.warning("Secretary Agent archive status failed (%s)", type(exc).__name__)
            archive_status = f"Архив: {archive['archive_title']}" if archive else "Архив: не подключён"
            digest_enabled = await asyncio.to_thread(AgentSessionStore.scheduled_summaries_enabled)
            request_budget_enabled = await asyncio.to_thread(AgentSessionStore.request_budget_enabled)
            budget_label = "вкл" if request_budget_enabled else "выкл"
            status = ("Личный агент · выбери раздел кнопками ниже.\n"
                      f"Сводки за вчера: {'вкл' if digest_enabled else 'выкл'} · лимит запросов: {budget_label} · {archive_status}\n"
                      "Сводки собирают обсуждения, помеченные ИИ как DIGEST, и отправляют их в архив.")
            rows = [
                [{"text": "📝 Новая задача", "callback_data": "agent:new"},
                 {"text": "👥 Группы", "callback_data": "agent:groups"}],
                [{"text": "📋 Задачи", "callback_data": "agent:tasks"},
                 {"text": "📚 Архив", "callback_data": "agent:archive"}],
                [{"text": "💞 Реакции", "callback_data": "agent:reactions"}],
                [{"text": "👤 Telegram-аккаунты", "callback_data": "agent:accounts"}],
                [{"text": "🧠 Память агента", "callback_data": "agent:memory"},
                 {"text": "❔ HELP", "callback_data": "agent:help"}],
                [{"text": f"🗓 Сводки: {'вкл' if digest_enabled else 'выкл'}",
                  "callback_data": "agent:digest_toggle"},
                 {"text": f"⏱ Лимит: {'выключить' if request_budget_enabled else 'включить'}",
                  "callback_data": "agent:request_budget_toggle"}],
                [{"text": "🧹 Данные и подключение", "callback_data": "agent:data"}],
                [{"text": "🏠 Главное меню", "callback_data": "hist:menu"}],
            ]
        stop_label = "▶️ Возобновить агента" if self.agent_emergency_stopped else "🛑 Аварийно остановить агента"
        rows.append([{"text": stop_label, "callback_data": "agent:stop"}])
        await self._render_control_panel(chat_id, f"🤖 Secretary Agent\n\n{status}", rows, message_id)

    async def _agent_accounts(self, chat_id: int, message_id: int | None = None):
        accounts = await asyncio.to_thread(AgentSessionStore.list_telegram_accounts, self.owner_id)
        if not accounts:
            text = f"Telegram-аккаунты не подключены. Подключи основной через /telethonpoc, затем дополнительные через /telethonaccounts {self.account_location}."
            await self._render_control_panel(chat_id, text, [[{"text": "⬅️ Агент", "callback_data": "agent:menu"}]], message_id)
            return
        rows = []
        for account in accounts:
            account_id = int(account["telegram_user_id"])
            primary = bool(account.get("primary"))
            enabled = bool(account.get("enabled", 1))
            name = account.get("first_name") or account.get("telegram_username") or str(account_id)
            marker = "✅" if account.get("active") else "⭐" if primary else "🟢" if enabled else "⏸"
            rows.append([{"text": f"{marker} {str(name)[:28]} · {account_id}",
                          "callback_data": f"agent:account:{account_id}"}])
        rows.append([{"text": "⬅️ Агент", "callback_data": "agent:menu"}])
        await self._render_control_panel(
            chat_id,
            f"👤 Telegram-аккаунты\n\nВыбери аккаунт, чтобы открыть его отдельный профиль. Новые аккаунты подключаются через /telethonaccounts {self.account_location}.",
            rows, message_id,
        )

    async def _agent_account_detail(self, chat_id: int, message_id: int | None, account_id: int):
        accounts = await asyncio.to_thread(AgentSessionStore.list_telegram_accounts, self.owner_id)
        account = next((row for row in accounts if int(row["telegram_user_id"]) == account_id), None)
        if not account:
            await self._agent_accounts(chat_id, message_id)
            return
        primary = bool(account.get("primary"))
        if not primary and not bool(account.get("enabled", 1)):
            await self._render_control_panel(chat_id, f"Этот аккаунт выключен. Включи его через /telethonaccounts {self.account_location}.",
                [[{"text": "⬅️ К аккаунтам", "callback_data": "agent:accounts"}]], message_id)
            return
        account_id = await asyncio.to_thread(
            AgentSessionStore.set_active_profile_account, self.owner_id, account_id,
        )
        if self.agent_account_feature_changed_handler:
            self.agent_account_feature_changed_handler()
        groups = await asyncio.to_thread(AgentSessionStore.selected_group_settings, self.owner_id, account_id)
        monitored = sum(1 for group in groups if group["monitor_enabled"])
        rows = [
            [{"text": f"👥 Группы профиля · {len(groups)}", "callback_data": "agent:groups"}],
            [{"text": "💞 Реакции профиля", "callback_data": "agent:reactions"}],
            [{"text": "📚 Архив и автопамять", "callback_data": "agent:archive"}],
            [{"text": "⬅️ К аккаунтам", "callback_data": "agent:accounts"}],
        ]
        name = account.get("first_name") or account.get("telegram_username") or str(account_id)
        await self._render_control_panel(chat_id,
            f"👤 Профиль выбран: {name} · {account_id}\n\n"
            f"В нём {len(groups)} групп, мониторинг включён в {monitored}. "
            "Теперь кнопки «Группы», «Реакции» и «Архив» настраивают именно этот аккаунт. "
            "Профили других аккаунтов хранятся отдельно.",
            rows, message_id)

    async def _agent_question_group_picker(self, chat_id: int, message_id: int | None, page: int = 0):
        groups = await self.agent_groups_handler() if self.agent_groups_handler else []
        selected = [item for item in groups if item[2]]
        if not selected:
            await self._render_control_panel(chat_id, "Сначала выбери группы для агента.", [
                [{"text": "👥 Выбрать группы", "callback_data": "agent:groups"}],
                [{"text": "⬅️ Агент", "callback_data": "agent:menu"}],
            ], message_id)
            return
        page_size = 8
        pages = max(1, (len(selected) + page_size - 1) // page_size)
        page = max(0, min(int(page), pages - 1))
        rows: list[list[dict[str, str]]] = []
        visible = selected[page * page_size:(page + 1) * page_size]
        for index in range(0, len(visible), 2):
            rows.append([{"text": f"📌 {item[1][:32]}",
                          "callback_data": f"agent:new_scope:{int(item[0])}"}
                         for item in visible[index:index + 2]])
        navigation = []
        if page:
            navigation.append({"text": "⬅️", "callback_data": f"agent:new_page:{page - 1}"})
        if page + 1 < pages:
            navigation.append({"text": "➡️", "callback_data": f"agent:new_page:{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "🌐 Все выбранные группы", "callback_data": "agent:new_scope:all"}])
        rows.append([{"text": "Отмена", "callback_data": "agent:menu"}])
        await self._render_control_panel(
            chat_id,
            f"Где искать? Выбери одну группу — так агент сделает меньше запросов.\nСтраница {page + 1}/{pages}.",
            rows, message_id,
        )

    async def _agent_help(self, chat_id: int, message_id: int | None = None):
        text = (
            "Коротко о кнопках\n\n"
            "• Новая задача — вопрос по одной выбранной группе или по всем подключённым.\n"
            "• Группы — подключить чаты и отдельно включить мониторинг.\n"
            "• Мониторинг получает новые сообщения. Без него групповые фоновые режимы не работают.\n"
            "• Автоанализ классифицирует сообщения: HIGH присылает уведомление, SAVE/HIGH копируются в архив при режиме «Важное», DIGEST может попасть в дневную сводку.\n"
            "• Автопамять ищет устойчивые факты и решения и записывает их как заметки агента в подключённый Telegram-архив; максимум одна новая заметка на группу в сутки. Это не копия всей переписки.\n"
            "• Архив «Важное» копирует только SAVE и HIGH. Обычные обсуждения и DIGEST отдельными сообщениями не копируются; «Всё» копирует каждое новое сообщение.\n"
            "• Загрузить историю — копирует старые сообщения в архив без AI-анализа.\n"
            "• Автосводки — дневные итоги сообщений с меткой DIGEST.\n"
            "• Реакции работают только в выбранных чатах с включённым мониторингом и при AGENT_ALLOW_REACTIONS=1.\n"
            "• «Память агента» — твои заметки, темы интереса и объяснение автопамяти.\n"
            "• «Данные и подключение» — удалить данные группы/агента либо отозвать подключённые Telegram-сессии.\n\n"
            "Для большого периода выбери конкретную группу и задай короткий вопрос. Агент ограничивает число чтений, чтобы задача не зациклилась."
        )
        await self._render_control_panel(chat_id, text, [
            [{"text": "📝 Новая задача", "callback_data": "agent:new"},
             {"text": "👥 Группы", "callback_data": "agent:groups"}],
            [{"text": "⬅️ Агент", "callback_data": "agent:menu"}],
        ], message_id)

    async def _agent_groups_page(self, chat_id: int, message_id: int | None, page: int = 0):
        """Compact, paginated group picker. Per-group switches live on a detail screen."""
        groups = await self.agent_groups_handler() if self.agent_groups_handler else []
        accounts = await asyncio.to_thread(AgentSessionStore.list_telegram_accounts, self.owner_id)
        current_account = next((row for row in accounts if row.get("active")), None)
        account_id = int(current_account["telegram_user_id"]) if current_account else self.owner_id
        account_name = (current_account.get("first_name") or current_account.get("telegram_username")
                        or str(account_id)) if current_account else str(account_id)
        page_size = 10
        page_count = max(1, (len(groups) + page_size - 1) // page_size)
        page = max(0, min(int(page), page_count - 1))
        rows: list[list[dict[str, str]]] = []
        for peer_id, title, selected, _monitoring in groups[page * page_size:(page + 1) * page_size]:
            row = [{"text": f"{'✅' if selected else '▫️'} {title[:32]}",
                    "callback_data": f"agent:group:{peer_id}:{page}"}]
            if selected:
                row.append({"text": "⚙️", "callback_data": f"agent:group_settings:{peer_id}:{page}"})
            rows.append(row)
        navigation = []
        if page > 0:
            navigation.append({"text": "⬅️", "callback_data": f"agent:groups_page:{page - 1}"})
        if (page + 1) * page_size < len(groups):
            navigation.append({"text": "➡️", "callback_data": f"agent:groups_page:{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "👤 Сменить аккаунт", "callback_data": "agent:accounts"}])
        rows.append([{"text": "⬅️ Агент", "callback_data": "agent:menu"}])
        body = (f"Профиль: {account_name} · {account_id}\n"
                f"Группы · страница {page + 1}/{page_count}\n"
                "Нажми название, чтобы добавить или убрать группу. ⚙️ открывает её режимы.\n"
                "Мониторинг, архивирование, ответы и реакции настраиваются отдельно.")
        await self._render_control_panel(chat_id, body, rows, message_id)

    async def _agent_group_settings(self, chat_id: int, message_id: int | None,
                                    peer_id: int, page: int = 0):
        groups = await self.agent_groups_handler() if self.agent_groups_handler else []
        group = next((item for item in groups if int(item[0]) == int(peer_id)), None)
        if not group or not group[2]:
            await self._agent_groups_page(chat_id, message_id, page)
            return
        _, title, _selected, monitoring = group
        modes = await self.agent_group_action_modes_handler() if self.agent_group_action_modes_handler else {}
        actions = modes.get(int(peer_id), {})
        archive_modes = await self.agent_archive_modes_handler() if self.agent_archive_modes_handler else {}
        archive_mode = archive_modes.get(int(peer_id), "none")
        archive_config = await self.agent_archive_config_handler() if self.agent_archive_config_handler else None
        mode_label = {"none": "выкл", "important": "важное", "all": "всё"}.get(archive_mode, "выкл")
        rows = [
            [{"text": "⌨️ Команды секретаря в группе", "callback_data": f"agent:group_commands:{peer_id}:{page}"}],
            [{"text": f"👁 Мониторинг: {'вкл' if monitoring else 'выкл'}",
              "callback_data": f"agent:monitor:{peer_id}:{page}"}],
            [{"text": f"🧠 Анализ сообщений: {'вкл' if actions.get('auto_analysis') else 'выкл'}",
              "callback_data": f"agent:auto_analysis:{peer_id}:{page}"}],
            [{"text": f"📚 Автопамять: {'вкл' if actions.get('auto_memory') else 'выкл'} · что это?",
              "callback_data": f"agent:auto_memory_info:{peer_id}:{page}"}],
            [{"text": f"🗂 Сохранение сообщений: {mode_label}",
              "callback_data": f"agent:archive_mode:{peer_id}:{page}"}],
        ]
        if archive_config:
            rows.append([{"text": "⏳ Загрузить историю",
                          "callback_data": f"agent:backfill:{peer_id}:{page}"}])
        else:
            rows.append([{"text": "➕ Подключить архивную группу", "callback_data": "agent:archive"}])
        rows.append([{"text": "⬅️ К группам", "callback_data": f"agent:groups_page:{page}"}])
        monitor_note = ("Мониторинг включён." if monitoring else
                        "Мониторинг выключен; при выключении фоновые режимы сбрасываются. Включи мониторинг, затем нужные режимы.")
        archive_title = archive_config['archive_title'] if archive_config else 'не подключена'
        status = (
            f"⚙️ {title}\n\n{monitor_note}\n\n"
            "АНАЛИЗ — разбирает новые сообщения через ИИ. HIGH = срочное уведомление; SAVE = сохранить отдельное сообщение; DIGEST = тема для дневной сводки; IGNORE = пропустить.\n\n"
            "АВТОПАМЯТЬ — нажми её, чтобы сначала посмотреть объяснение и решить, включать ли сохранение фактов из этой группы.\n\n"
            "СОХРАНЕНИЕ: «важное» копирует только сообщения с метками SAVE или HIGH. DIGEST не копируется по одному, а может войти в сводку. «всё» копирует каждое новое сообщение.\n\n"
            f"Куда сохранять: {archive_title}. Для памяти, режимов архива и сводок нужна подключённая архивная группа. "
            "Реакции настраиваются отдельно: Агент → Реакции."
        )
        await self._render_control_panel(chat_id, status, rows, message_id)

    async def _agent_auto_memory_info(self, chat_id: int, message_id: int | None,
                                     peer_id: int, page: int = 0):
        groups = await self.agent_groups_handler() if self.agent_groups_handler else []
        group = next((item for item in groups if int(item[0]) == int(peer_id) and item[2]), None)
        if not group:
            await self._agent_groups_page(chat_id, message_id, page)
            return
        modes = await self.agent_group_action_modes_handler() if self.agent_group_action_modes_handler else {}
        enabled = bool(modes.get(int(peer_id), {}).get("auto_memory"))
        archive = await self.agent_archive_config_handler() if self.agent_archive_config_handler else None
        _peer_id, title, _selected, monitoring = group
        status = (
            f"📚 Автопамять группы «{title}» сейчас {'включена' if enabled else 'выключена'}.\n\n"
            "Что она делает: ИИ иногда находит в новых сообщениях устойчивый факт или принятое решение и сохраняет короткую заметку. "
            "Не больше одной новой заметки в сутки. Это не копия сообщений и не полный архив переписки.\n\n"
            f"Куда: в подключённую приватную архивную группу ({archive['archive_title'] if archive else 'архив пока не подключён'}). "
            "Позже агент может учитывать эти заметки в ответах.\n\n"
            f"Для работы нужен мониторинг: {'включён' if monitoring else 'выключен'}. "
            "Если не хочешь, чтобы агент сам создавал такие заметки, просто оставь функцию выключенной."
        )
        rows = []
        if enabled:
            rows.append([{"text": "⏸ Выключить автопамять", "callback_data": f"agent:auto_memory_set:{peer_id}:0:{page}"}])
        elif archive:
            rows.append([{"text": "✅ Включить автопамять", "callback_data": f"agent:auto_memory_set:{peer_id}:1:{page}"}])
        else:
            rows.append([{"text": "➕ Сначала подключить архив", "callback_data": "agent:archive"}])
        rows.extend([
            [{"text": "Не надо · назад", "callback_data": f"agent:group_settings:{peer_id}:{page}"}],
        ])
        await self._render_control_panel(chat_id, status, rows, message_id)

    async def _agent_reactions(self, chat_id: int, message_id: int | None = None):
        preferences = await asyncio.to_thread(AgentSessionStore.reaction_preferences, self.owner_id)
        target_id = preferences.get("target_user_id")
        target_name = preferences.get("target_name") or (f"ID {target_id}" if target_id else "не выбран")
        target_on = bool(preferences.get("target_enabled"))
        owner_on = bool(preferences.get("owner_enabled"))
        target_every = int(preferences.get("target_every", 1))
        owner_every = int(preferences.get("owner_every", 1))
        target_emojis = tuple(preferences.get("target_emojis") or DEFAULT_TARGET_REACTIONS)
        owner_emojis = tuple(preferences.get("owner_emojis") or DEFAULT_OWNER_REACTIONS)
        policy_note = ("Разрешены в Render." if self.settings.agent_allow_reactions else
                       "Сейчас выключены в Render: для отправки нужно AGENT_ALLOW_REACTIONS=1.")
        status = (
            "💞 Реакции\n\n"
            f"На пользователя: {'вкл' if target_on else 'выкл'} · {target_name}\n"
            f"Эмодзи: {' '.join(target_emojis)} · только сообщения выбранного пользователя; частота — каждое {target_every}-е сообщение.\n\n"
            f"На твои сообщения: {'вкл' if owner_on else 'выкл'}\n"
            f"Эмодзи: {' '.join(owner_emojis)} · случайный выбор; частота — каждое {owner_every}-е твоё сообщение.\n\n"
            "Число сообщений для частоты считается отдельно в каждой группе; приватный архив исключён.\n"
            f"{policy_note}"
        )
        rows = [
            [{"text": f"{'✅' if target_on else '▫️'} Реакции выбранному пользователю",
              "callback_data": "agent:reaction_target_toggle"}],
            [{"text": "👤 Выбрать пользователя", "callback_data": "agent:reaction_targets"}],
            [{"text": "🎨 Эмодзи выбранному", "callback_data": "agent:reaction_emojis_target"}],
            [{"text": f"{('✅ ' if target_every == n else '')}{n}", "callback_data": f"agent:reaction_every:target:{n}"}
             for n in (1, 2, 3, 5, 10, 20)],
            [{"text": "🧹 Сбросить пользователя", "callback_data": "agent:reaction_target_clear"}],
            [{"text": f"{'✅' if owner_on else '▫️'} Милые реакции на мои сообщения",
              "callback_data": "agent:reaction_owner_toggle"}],
            [{"text": "🎨 Эмодзи на мои сообщения", "callback_data": "agent:reaction_emojis_owner"}],
            [{"text": f"{('✅ ' if owner_every == n else '')}{n}", "callback_data": f"agent:reaction_every:owner:{n}"}
             for n in (1, 2, 3, 5, 10, 20)],
            [{"text": "⬅️ Агент", "callback_data": "agent:menu"}],
        ]
        await self._render_control_panel(chat_id, status, rows, message_id)

    async def _agent_reaction_targets(self, chat_id: int, message_id: int | None = None, page: int = 0):
        total = await asyncio.to_thread(AgentSessionStore.recent_reaction_sender_count, self.owner_id)
        if total <= 0:
            await self._render_control_panel(
                chat_id,
                "Пока нет списка участников из отслеживаемых сообщений. Включи мониторинг нужного чата и дождись сообщения от этого человека.",
                [[{"text": "⬅️ Реакции", "callback_data": "agent:reactions"}]], message_id,
            )
            return
        page_size = 10
        page_count = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page), page_count - 1))
        if not self.agent_reaction_candidates_handler:
            candidates = []
        else:
            candidates = await self.agent_reaction_candidates_handler(page)
        if not candidates:
            await self._render_control_panel(
                chat_id, "На этой странице никого не удалось разрешить. Попробуй другую страницу или открой список позже.",
                [[{"text": "⬅️ Реакции", "callback_data": "agent:reactions"}]], message_id,
            )
            return
        preferences = await asyncio.to_thread(AgentSessionStore.reaction_preferences, self.owner_id)
        selected_id = preferences.get("target_user_id")
        rows = []
        for item in candidates[:page_size]:
            user_id = int(item["user_id"])
            selected = user_id == selected_id
            rows.append([{"text": f"{'✅ ' if selected else ''}{str(item['display_name'])[:55]}",
                          "callback_data": f"agent:reaction_select:{user_id}:{page}"}])
        navigation = []
        if page:
            navigation.append({"text": "⬅️", "callback_data": f"agent:reaction_targets:{page - 1}"})
        if page + 1 < page_count:
            navigation.append({"text": "➡️", "callback_data": f"agent:reaction_targets:{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "⬅️ Реакции", "callback_data": "agent:reactions"}])
        await self._render_control_panel(
            chat_id,
            f"Выбери участника из недавно замеченных в отслеживаемых чатах · страница {page + 1}/{page_count}. После выбора настроенные эмодзи будут ставиться только на его новые сообщения во всех чатах аккаунта.",
            rows, message_id,
        )

    async def _run_agent_question(self, chat_id: int, question: str, source_message_id: int,
                                  scope_peer_id: int | None = None):
        question = question.strip()
        if not question or len(question) > 3000:
            await self._api("sendMessage", {"chat_id": chat_id, "text": "Вопрос должен содержать от 1 до 3000 символов."})
            return
        preflight = self._agent_preflight_message()
        if preflight:
            await self._api("sendMessage", {"chat_id": chat_id, "text": preflight})
            return
        try:
            existing_id = await self._db(lambda conn: AgentTaskStore.find_by_source_message(
                conn, self.owner_id, source_message_id,
            ))
            if existing_id:
                return
            target = "выбранной группы" if scope_peer_id is not None else "всех выбранных групп"
            progress = await self._api("sendMessage", {
                "chat_id": chat_id, "text": f"Задача создана. Читаю {target}; при необходимости попрошу сузить запрос…",
            })
            task_id = await self._db(lambda conn: AgentTaskStore.enqueue_manual_question(
                conn, self.owner_id, source_message_id, question, chat_id, int(progress["message_id"]),
                scope_peer_id=scope_peer_id,
            ))
            self.agent_task_wakeup.set()
            await self._api("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": int(progress["message_id"]),
                "reply_markup": {"inline_keyboard": [[{"text": "Отменить", "callback_data": f"agent:cancel:{task_id}"}]]},
            })
        except Exception as exc:
            logger.warning("Secretary Agent task failed (%s)", type(exc).__name__)
            await self._api("sendMessage", {"chat_id": chat_id,
                "text": "Не удалось поставить задачу в очередь. Возможно, уже есть 10 незавершённых задач."})

    async def _agent_task_worker_loop(self):
        consecutive_errors = 0
        while True:
            try:
                if self._agent_preflight_message():
                    await asyncio.sleep(5)
                    continue
                self.agent_task_wakeup.clear()
                task = await self._db(AgentTaskStore.claim_next)
                consecutive_errors = 0
                if not task:
                    try:
                        # Every in-process enqueue sets this event. A longer
                        # idle poll avoids 2,880 empty Turso claims per day.
                        await asyncio.wait_for(self.agent_task_wakeup.wait(), timeout=300)
                    except asyncio.TimeoutError:
                        pass
                    continue
                task_id = str(task["id"])
                lease_token = str(task["lease_token"])
                self.agent_active_task_id = task_id
                try:
                    metadata = task.get("metadata") or {}
                    if task.get("task_type") == "archive_backfill":
                        if self.agent_backfill_handler is None:
                            raise RuntimeError("Archive history loader is not connected.")
                        counts = await self.agent_backfill_handler(
                            int(task["scope_peer_id"]), int(metadata["days"]), int(metadata["limit"]), task_id,
                        )
                        answer = (f"Загрузка истории закончена: просмотрено {counts['total']}, "
                                  f"сохранено {counts['copied']}, пропущено {counts['skipped']}, "
                                  f"неопределённых отправок {counts['uncertain']}, недоступно {counts['missing']}. "
                                  "Массовый AI-анализ не запускался.")
                    else:
                        question = str(metadata.get("question") or "")
                        answer = await self.agent_question_handler(
                            question, task_id=task_id, scope_peer_id=task.get("scope_peer_id"),
                        )
                    completed = await self._db(lambda conn: AgentTaskStore.complete(conn, task_id, lease_token))
                    if completed:
                        await self._api("editMessageText", {
                            "chat_id": int(task["result_chat_id"]),
                            "message_id": int(task["result_message_id"]),
                            "text": _truncate_telegram_text(answer),
                            "reply_markup": {"inline_keyboard": [[{"text": "🤖 Ещё задача", "callback_data": "agent:new"},
                                                                    {"text": "🏠 Агент", "callback_data": "agent:menu"}]]},
                        })
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    safe_detail = str(getattr(exc, "safe_detail", "") or "").strip()[:240]
                    if not safe_detail and type(exc) is RuntimeError:
                        safe_detail = " ".join(str(exc).split())[:240]
                    if safe_detail:
                        logger.warning(
                            "Secretary Agent task failed task_id=%s error_type=%s detail=%s",
                            task_id, type(exc).__name__, safe_detail,
                        )
                    else:
                        logger.warning(
                            "Secretary Agent task failed task_id=%s error_type=%s",
                            task_id, type(exc).__name__,
                        )
                    if isinstance(exc, AgentBudgetExceeded):
                        retry_at = float(exc.retry_at or (time.time() + 3600))
                        deferred = await self._db(lambda conn: AgentTaskStore.defer_until(
                            conn, task_id, lease_token, retry_at,
                        ))
                        if deferred:
                            with suppress(Exception):
                                await self._api("editMessageText", {
                                    "chat_id": int(task["result_chat_id"]),
                                    "message_id": int(task["result_message_id"]),
                                    "text": "Внутренний лимит запросов агента временно исчерпан. Задача осталась в очереди и продолжится позже.",
                                    "reply_markup": {"inline_keyboard": [[{"text": "Отменить", "callback_data": f"agent:cancel:{task_id}"}]]},
                                })
                        continue
                    retry_allowed = isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError)) or bool(
                        getattr(exc, "retryable", False)
                    )
                    failed = await self._db(lambda conn: AgentTaskStore.retry_or_fail(
                        conn, task_id, lease_token, int(task["attempts"]), type(exc).__name__,
                        retry_allowed=retry_allowed,
                    ))
                    if failed:
                        retrying = retry_allowed and int(task["attempts"]) < AgentTaskStore.MAX_ATTEMPTS
                        if retrying:
                            status = "Временная ошибка. Повторю задачу автоматически."
                        elif isinstance(exc, AgentBudgetExceeded) or type(exc).__name__ in {"AgentSessionOwnerMismatch", "AgentSessionStorageNotConfigured", "AgentSessionDecryptionError"}:
                            status = str(exc)[:700]
                        elif safe_detail:
                            status = f"Не удалось выполнить задачу: {safe_detail}"
                        else:
                            status = f"Не удалось выполнить задачу ({type(exc).__name__})."
                        with suppress(Exception):
                            await self._api("editMessageText", {
                                "chat_id": int(task["result_chat_id"]),
                                "message_id": int(task["result_message_id"]),
                                "text": status,
                                "reply_markup": {"inline_keyboard": [[{"text": "Отменить", "callback_data": f"agent:cancel:{task_id}"}]]},
                            })
                finally:
                    self.agent_active_task_id = None
            except asyncio.CancelledError:
                raise
            except Exception:
                consecutive_errors += 1
                delay = min(60, 3 * (2 ** min(consecutive_errors - 1, 5)))
                logger.exception("Secretary Agent task worker iteration failed")
                await asyncio.sleep(delay)

    @staticmethod
    def _sender_name(sender: dict[str, Any]) -> str:
        name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")]))
        if sender.get("username"):
            name += f" (@{sender['username']})"
        return name or ("Бот" if sender.get("is_bot") else "Участник чата")

    @staticmethod
    def _message_content(message: dict[str, Any] | None) -> str:
        if not message:
            return "[предыдущая версия недоступна]"
        text = str(message.get("text") or message.get("caption") or "").strip()
        media_names = {
            "photo": "фото", "video": "видео", "animation": "анимация", "voice": "голосовое",
            "audio": "аудио", "video_note": "видеосообщение", "document": "файл",
            "sticker": "стикер", "location": "геопозиция", "venue": "место",
            "contact": "контакт", "poll": "опрос", "dice": "кубик",
        }
        labels = [f"[{label}]" for field, label in media_names.items() if message.get(field)]
        if text and labels:
            return f"{text}\n{' '.join(labels)}"
        return text or " ".join(labels) or "[сообщение без текста]"

    @staticmethod
    def _message_media(message: dict[str, Any] | None) -> tuple[str, str, str] | None:
        if not message:
            return None
        for field, method, parameter in (
            ("photo", "sendPhoto", "photo"), ("video", "sendVideo", "video"),
            ("animation", "sendAnimation", "animation"), ("voice", "sendVoice", "voice"),
            ("audio", "sendAudio", "audio"), ("video_note", "sendVideoNote", "video_note"),
            ("document", "sendDocument", "document"), ("sticker", "sendSticker", "sticker"),
        ):
            value = message.get(field)
            if isinstance(value, list) and value:
                value = value[-1]
            if isinstance(value, dict) and value.get("file_id"):
                return method, parameter, str(value["file_id"])
        return None

    async def _save_message_snapshot(self, message: dict[str, Any], *, ignore_delete: bool = False):
        connection_id = str(message.get("business_connection_id") or "")
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = int(chat.get("id") or 0)
        message_id = int(message.get("message_id") or 0)
        if (not connection_id or chat.get("type") != "private" or not chat_id or not message_id
                or not int(sender.get("id") or 0)):
            return
        cache_key = (connection_id, chat_id, message_id)
        self.recent_snapshots[cache_key] = {"message": message, "ignore_delete": ignore_delete,
                                            "updated_at": time.time()}
        self.recent_snapshots.move_to_end(cache_key)
        while len(self.recent_snapshots) > 2000:
            self.recent_snapshots.popitem(last=False)
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        await self._db(lambda conn: conn.execute(
            "INSERT INTO secretary_message_snapshots "
            "(business_connection_id, chat_id, message_id, sender_id, sender_name, message_json, ignore_delete, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(business_connection_id, chat_id, message_id) DO UPDATE SET "
            "sender_id=excluded.sender_id, sender_name=excluded.sender_name, message_json=excluded.message_json, "
            "ignore_delete=excluded.ignore_delete, updated_at=excluded.updated_at",
            (connection_id, chat_id, message_id, int(sender.get("id") or 0), self._sender_name(sender),
             encoded, int(ignore_delete), time.time()),
        ))

    async def _save_message_snapshot_safely(self, message: dict[str, Any], *, ignore_delete: bool = False):
        try:
            await self._save_message_snapshot(message, ignore_delete=ignore_delete)
        except Exception:
            logger.exception("Secretary could not persist message snapshot chat_id=%s message_id=%s",
                             (message.get("chat") or {}).get("id"), message.get("message_id"))

    async def _set_ai_mode(self, connection_id: str, chat_id: int, mode: str | None):
        key = (connection_id, int(chat_id))
        if mode is None:
            await self._db(lambda conn: conn.execute(
                "DELETE FROM secretary_ai_modes WHERE business_connection_id=? AND chat_id=?", key,
            ))
        else:
            await self._db(lambda conn: conn.execute(
                "INSERT INTO secretary_ai_modes(business_connection_id, chat_id, mode, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(business_connection_id, chat_id) DO UPDATE SET "
                "mode=excluded.mode, updated_at=excluded.updated_at",
                (connection_id, int(chat_id), mode, time.time()),
            ))
        self.ai_modes[key] = mode

    async def _get_ai_mode(self, connection_id: str, chat_id: int) -> str | None:
        key = (connection_id, int(chat_id))
        if key not in self.ai_modes:
            row = await self._db(lambda conn: conn.execute(
                "SELECT mode FROM secretary_ai_modes WHERE business_connection_id=? AND chat_id=?",
                key,
            ).fetchone())
            self.ai_modes[key] = str(row["mode"]) if row else None
        return self.ai_modes[key]

    async def _ai_context(self, connection_id: str, chat_id: int, message_id: int) -> tuple[str, dict[str, Any] | None]:
        rows = await self._db(lambda conn: conn.execute(
            "SELECT message_id, message_json FROM secretary_message_snapshots "
            "WHERE business_connection_id=? AND chat_id=? AND message_id<=? AND updated_at>=? "
            "ORDER BY message_id DESC LIMIT 12",
            (connection_id, int(chat_id), int(message_id), time.time() - 6 * 60 * 60),
        ).fetchall())
        lines = []
        trigger_message = None
        for row in reversed(rows):
            try:
                message = json.loads(row["message_json"])
            except (TypeError, ValueError):
                continue
            if int(row["message_id"]) == int(message_id):
                trigger_message = message
            sender = message.get("from") or {}
            text = str(message.get("text") or message.get("caption") or "").strip()
            if int(sender.get("id") or 0) == self.owner_id and text.startswith("."):
                continue
            if not text:
                text = self._message_content(message)
            lines.append(f"{self._sender_name(sender)}: {text[:1200]}")
        return "\n".join(lines)[-9000:], trigger_message

    async def _secretary_images(self, messages: list[dict[str, Any]]) -> list[dict[str, str]]:
        if self.session is None:
            raise RuntimeError("Secretary Telegram session is not ready")
        result: list[dict[str, str]] = []
        total_bytes = 0
        seen_file_ids: set[str] = set()
        for message in messages:
            photos = message.get("photo") or []
            if not photos or not isinstance(photos[-1], dict) or not photos[-1].get("file_id"):
                continue
            file_id = str(photos[-1]["file_id"])
            if file_id in seen_file_ids:
                continue
            seen_file_ids.add(file_id)
            file_info = await self._api("getFile", {"file_id": file_id})
            if int(file_info.get("file_size") or 0) > 15 * 1024 * 1024:
                raise ValueError("Фото больше 15 МБ и не передано в ИИ-режим.")
            file_path = str(file_info.get("file_path") or "")
            if not file_path:
                continue
            async with self.session.get(f"https://api.telegram.org/file/bot{self.token}/{file_path}") as response:
                if response.status != 200:
                    raise RuntimeError(f"Telegram не отдал фото (HTTP {response.status}).")
                image = await response.content.read(15 * 1024 * 1024 + 1)
            total_bytes += len(image)
            if not image or len(image) > 15 * 1024 * 1024 or total_bytes > 15 * 1024 * 1024:
                raise ValueError("Общий размер изображений больше 15 МБ; альбом не передан в ИИ-режим.")
            lowered = file_path.lower()
            mime_type = "image/png" if lowered.endswith(".png") else "image/webp" if lowered.endswith(".webp") else "image/jpeg"
            result.append({"image_base64": base64.b64encode(image).decode("ascii"), "mime_type": mime_type})
            if len(result) >= 5:
                break
        return result

    async def _queue_ai_album_piece(self, connection_id: str, chat_id: int,
                                    message: dict[str, Any], mode: str):
        media_group_id = str(message.get("media_group_id") or "")
        key = (connection_id, int(chat_id), media_group_id)
        self.ai_album_pending.setdefault(key, []).append(message)
        previous = self.ai_album_tasks.get(key)
        if previous and not previous.done():
            previous.cancel()

        async def flush():
            try:
                await asyncio.sleep(1.5)
                messages = sorted(self.ai_album_pending.pop(key, []), key=lambda item: int(item.get("message_id") or 0))
                if not messages:
                    return
                trigger = dict(messages[-1])
                trigger["_secretary_album"] = messages[:5]
                self._start_ai_reply(connection_id, chat_id, trigger, mode)
            except asyncio.CancelledError:
                return
            finally:
                if self.ai_album_tasks.get(key) is asyncio.current_task():
                    self.ai_album_tasks.pop(key, None)

        self.ai_album_tasks[key] = asyncio.create_task(flush())

    async def _queue_ai_reply(self, connection_id: str, chat_id: int, message: dict[str, Any], mode: str):
        async with self.ai_reply_semaphore:
            await self._queue_ai_reply_limited(connection_id, chat_id, message, mode)

    async def _queue_ai_reply_limited(self, connection_id: str, chat_id: int, message: dict[str, Any], mode: str):
        message_id = int(message.get("message_id") or 0)
        key = (connection_id, int(chat_id))
        task = asyncio.current_task()
        if self.ai_reply_current.get(key) is not task:
            return
        lock = self.ai_reply_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if self.ai_reply_current.get(key) is not task:
                return
            if await self._get_ai_mode(connection_id, chat_id) != mode:
                return
            try:
                context, trigger_message = await self._ai_context(connection_id, chat_id, message_id)
                if trigger_message is None:
                    trigger_message = message
                    sender = message.get("from") or {}
                    trigger_text = str(message.get("text") or message.get("caption") or "").strip()
                    if not trigger_text:
                        trigger_text = self._message_content(message)
                    line = f"{self._sender_name(sender)}: {trigger_text[:1200]}"
                    if line not in context.splitlines():
                        context = f"{context}\n{line}".strip()
                if not context:
                    return
                started_at = time.perf_counter()
                album_messages = message.get("_secretary_album")
                image_sources = album_messages if isinstance(album_messages, list) else [trigger_message]
                images = await self._secretary_images(image_sources)
                reply = await ChatGptAiService.generate_secretary_reply(
                    self.settings, self.owner_id, mode, context,
                    images=images,
                )
                elapsed_ms = int((time.perf_counter() - started_at) * 1000)
                if self.ai_reply_current.get(key) is not task:
                    return
                if await self._get_ai_mode(connection_id, chat_id) != mode:
                    logger.info("Secretary AI reply discarded after mode changed chat_id=%s", chat_id)
                    return
                sent = await self._api("sendMessage", self._with_business(connection_id, {
                    "chat_id": int(chat_id), "text": reply[:3900],
                    "reply_parameters": {"message_id": int(message_id), "allow_sending_without_reply": True},
                }))
                logger.info("Secretary AI reply delivered chat_id=%s mode=%s elapsed_ms=%s message_id=%s",
                            chat_id, mode, elapsed_ms, sent.get("message_id"))
            except Exception:
                logger.exception("Secretary AI auto-reply failed chat_id=%s mode=%s", chat_id, mode)

    def _start_ai_reply(self, connection_id: str, chat_id: int, message: dict[str, Any], mode: str):
        key = (connection_id, int(chat_id))
        previous = self.ai_reply_current.get(key)
        if previous is None and len(self.ai_reply_current) >= 8:
            logger.warning("Secretary AI reply queue full; dropping newest trigger chat_id=%s", chat_id)
            return
        if previous and not previous.done():
            previous.cancel()
        task = asyncio.create_task(self._queue_ai_reply(connection_id, chat_id, message, mode))
        self.ai_reply_current[key] = task
        self.ai_reply_tasks.add(task)
        def cleanup(done_task):
            self.ai_reply_tasks.discard(done_task)
            if self.ai_reply_current.get(key) is done_task:
                self.ai_reply_current.pop(key, None)
        task.add_done_callback(cleanup)

    async def _save_edited_message(self, update_id: int, message: dict[str, Any]):
        connection_id = str(message.get("business_connection_id") or "")
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = int(chat.get("id") or 0)
        message_id = int(message.get("message_id") or 0)
        if not connection_id or chat.get("type") != "private" or not chat_id or not message_id:
            return
        sender_id = int(sender.get("id") or 0)
        if not sender_id or sender.get("is_bot"):
            return
        sender_name = self._sender_name(sender)
        current_json = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        chat_title = self._chat_label({**chat, "chat_id": chat_id})
        event_key = f"edit:{update_id}"

        def save(conn):
            previous = conn.execute(
                "SELECT * FROM secretary_message_snapshots WHERE business_connection_id=? AND chat_id=? AND message_id=?",
                (connection_id, chat_id, message_id),
            ).fetchone()
            previous_json = previous["message_json"] if previous else None
            old_sender_id = int(previous["sender_id"] or 0) if previous else sender_id
            added = False
            if old_sender_id != self.owner_id and sender_id != self.owner_id:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO secretary_message_events "
                    "(event_key, event_type, business_connection_id, chat_id, message_id, sender_id, sender_name, chat_title, old_message_json, new_message_json, created_at) "
                    "VALUES (?, 'edited', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (event_key, connection_id, chat_id, message_id, sender_id, sender_name, chat_title,
                     previous_json, current_json, time.time()),
                )
                added = cursor.rowcount > 0
            conn.execute(
                "INSERT INTO secretary_message_snapshots "
                "(business_connection_id, chat_id, message_id, sender_id, sender_name, message_json, ignore_delete, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?) ON CONFLICT(business_connection_id, chat_id, message_id) DO UPDATE SET "
                "sender_id=excluded.sender_id, sender_name=excluded.sender_name, message_json=excluded.message_json, "
                "ignore_delete=0, updated_at=excluded.updated_at",
                (connection_id, chat_id, message_id, sender_id, sender_name, current_json, time.time()),
            )
            if not added:
                return None
            row = conn.execute("SELECT * FROM secretary_message_events WHERE event_key=?", (event_key,)).fetchone()
            return _row_to_dict(row)

        await self._db(save)

    async def _consume_deleted_message(self, connection_id: str, chat: dict[str, Any], message_id: int):
        chat_id = int(chat.get("id") or 0)
        cached = self.recent_snapshots.pop((connection_id, chat_id, int(message_id)), None)
        if cached and cached.get("ignore_delete"):
            return None
        event_key = f"delete:{connection_id}:{chat_id}:{message_id}"
        chat_title = self._chat_label({**chat, "chat_id": chat_id})

        def consume(conn):
            snapshot = conn.execute(
                "SELECT * FROM secretary_message_snapshots WHERE business_connection_id=? AND chat_id=? AND message_id=?",
                (connection_id, chat_id, message_id),
            ).fetchone()
            if snapshot is None:
                return None
            conn.execute(
                "DELETE FROM secretary_message_snapshots WHERE business_connection_id=? AND chat_id=? AND message_id=?",
                (connection_id, chat_id, message_id),
            )
            if bool(snapshot["ignore_delete"]) or int(snapshot["sender_id"] or 0) == self.owner_id:
                return None
            cursor = conn.execute(
                "INSERT OR IGNORE INTO secretary_message_events "
                "(event_key, event_type, business_connection_id, chat_id, message_id, sender_id, sender_name, chat_title, old_message_json, new_message_json, created_at) "
                "VALUES (?, 'deleted', ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (event_key, connection_id, chat_id, message_id, snapshot["sender_id"], snapshot["sender_name"],
                 chat_title, snapshot["message_json"], time.time()),
            )
            if cursor.rowcount <= 0:
                return None
            return _row_to_dict(conn.execute(
                "SELECT * FROM secretary_message_events WHERE event_key=?", (event_key,)
            ).fetchone())

        return await self._db(consume)

    async def _show_history(self, chat_id: int, event_type: str, page: int = 0,
                            sender_id: int | None = None):
        page_size = 8
        label = "Удалённые" if event_type == "deleted" else "Изменённые"
        if sender_id is None:
            folders = await self._db(lambda conn: [
                _row_to_dict(row) for row in conn.execute(
                    "SELECT sender_id, MAX(sender_name) AS sender_name, COUNT(*) AS count, MAX(created_at) AS latest "
                    "FROM secretary_message_events WHERE event_type=? GROUP BY sender_id "
                    "ORDER BY latest DESC LIMIT ? OFFSET ?", (event_type, page_size, page * page_size),
                ).fetchall()
            ])
            total = await self._db(lambda conn: conn.execute(
                "SELECT COUNT(DISTINCT sender_id) AS count FROM secretary_message_events WHERE event_type=?",
                (event_type,),
            ).fetchone()["count"])
            keyboard = [[{"text": f"👤 {row['sender_name']} · {row['count']}",
                          "callback_data": f"hist:user:{event_type}:{row['sender_id']}:0"}]
                        for row in folders]
            body = f"{label} · папки авторов ({total})\nВыбери автора:" if total else f"{label}\nПока записей нет."
            back = "hist:root"
            if (page + 1) * page_size < total:
                keyboard.append([{"text": "➡️", "callback_data": f"hist:{event_type}:{page + 1}"}])
            if page > 0:
                keyboard.append([{"text": "⬅️ Назад", "callback_data": f"hist:{event_type}:{page - 1}"}])
        else:
            total = await self._db(lambda conn: conn.execute(
                "SELECT COUNT(*) AS count FROM secretary_message_events WHERE event_type=? AND sender_id=?",
                (event_type, sender_id),
            ).fetchone()["count"])
            rows = await self._db(lambda conn: [
                _row_to_dict(row) for row in conn.execute(
                    "SELECT id, sender_name, chat_title, old_message_json, new_message_json "
                    "FROM secretary_message_events WHERE event_type=? AND sender_id=? "
                    "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (event_type, sender_id, page_size, page * page_size),
                ).fetchall()
            ])
            keyboard = []
            for row in rows:
                raw = row.get("old_message_json") if event_type == "deleted" else row.get("new_message_json")
                snippet = self._message_content(json.loads(raw or "{}"))[:30]
                keyboard.append([{"text": f"{row['chat_title']} · {snippet}"[:60],
                                  "callback_data": f"hist:item:{event_type}:{row['id']}:{page}:{sender_id}"}])
            body = f"{label} · {total}\n{rows[0]['sender_name'] if rows else 'Автор'}" if total else f"{label}\nУ этого автора записей нет."
            back = f"hist:{event_type}:0"
            if (page + 1) * page_size < total:
                keyboard.append([{"text": "➡️", "callback_data": f"hist:user:{event_type}:{sender_id}:{page + 1}"}])
            if page > 0:
                keyboard.append([{"text": "⬅️", "callback_data": f"hist:user:{event_type}:{sender_id}:{page - 1}"}])
        keyboard.append([{"text": "⬅️ Папки", "callback_data": back},
                         {"text": "🏠 Меню", "callback_data": "hist:menu"}])
        await self._render_control_panel(chat_id, body, keyboard)

    async def _show_history_item(self, chat_id: int, event_type: str, event_id: int, page: int,
                                sender_id: int | None = None):
        row = await self._db(lambda conn: _row_to_dict(conn.execute(
            "SELECT * FROM secretary_message_events WHERE id=? AND event_type=?", (event_id, event_type)
        ).fetchone()))
        if not row:
            await self._render_control_panel(chat_id, "Запись не найдена.", [[{"text": "🏠 Меню", "callback_data": "hist:menu"}]])
            return
        old_message = json.loads(row.get("old_message_json") or "{}") or None
        new_message = json.loads(row.get("new_message_json") or "{}") or None
        old_text = self._message_content(old_message)
        if event_type == "deleted":
            body = f"🗑 Удалено в «{row['chat_title']}»\nАвтор: {row['sender_name']}\n\n{old_text}"
        else:
            body = (f"✏️ Изменено в «{row['chat_title']}»\nАвтор: {row['sender_name']}\n\n"
                    f"Было:\n{old_text}\n\nСтало:\n{self._message_content(new_message)}")
        back = f"hist:user:{event_type}:{sender_id}:{page}" if sender_id is not None else f"hist:{event_type}:{page}"
        await self._render_control_panel(chat_id, body[:4000], [[
            {"text": "⬅️ К списку", "callback_data": back},
            {"text": "🏠 Меню", "callback_data": "hist:menu"},
        ]])
        await self._show_history_media(chat_id, old_message if event_type == "deleted" else new_message)

    async def _callback(self, update: dict[str, Any]):
        query = update.get("callback_query") or {}
        sender = query.get("from") or {}
        message = query.get("message") or {}
        callback_data = str(query.get("data") or "")
        if int(sender.get("id") or 0) != self.owner_id:
            await self._api("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Нет доступа", "show_alert": True})
            return
        if callback_data.startswith("agent:"):
            parts = callback_data.split(":")
            await self._api("answerCallbackQuery", {"callback_query_id": query.get("id")})
            chat_id = int((message.get("chat") or {}).get("id") or self.owner_id)
            message_id = int(message.get("message_id") or 0) or None
            if len(parts) == 3 and parts[1] in {"actok", "actno"}:
                action_id = parts[2]
                if chat_id != self.owner_id:
                    await self._api("answerCallbackQuery", {"callback_query_id": query.get("id"),
                                                              "text": "Нет доступа", "show_alert": True})
                    return
                try:
                    if parts[1] == "actno":
                        status = await self.agent_reject_action_handler(action_id) if self.agent_reject_action_handler else "unavailable"
                        text = "Действие отклонено." if status == "rejected" else f"Действие не выполнено: {status}."
                    else:
                        result = await self.agent_confirm_action_handler(action_id) if self.agent_confirm_action_handler else {"status": "unavailable"}
                        status = result.get("status")
                        text = {
                            "sent": "✅ Подтверждённое действие выполнено.",
                            "already_sent": "Это действие уже было выполнено ранее; повтор не отправлялся.",
                            "uncertain": "⚠️ Результат отправки неопределён. Автоматический повтор не выполнялся.",
                            "expired": "Срок подтверждения истёк.",
                            "not_found": "Черновик не найден.",
                        }.get(status, f"Действие не выполнено: {status}.")
                    await self._api("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                        "text": (str(message.get("text") or "")[:1800] + "\n\n" + text)[:3900],
                        "reply_markup": {"inline_keyboard": []}})
                except Exception as exc:
                    logger.warning("Secretary Agent action confirmation failed (%s)", type(exc).__name__)
                    with suppress(Exception):
                        await self._api("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                            "text": (str(message.get("text") or "")[:1800] +
                                     "\n\nДействие не выполнено: выключено политикой или Telegram отклонил запрос.")[:3900],
                            "reply_markup": {"inline_keyboard": []}})
                return
            action = parts[1] if len(parts) >= 2 else ""
            if action == "stop":
                try:
                    stopped = not self.agent_emergency_stopped
                    self.agent_emergency_stopped = await asyncio.to_thread(AgentSessionStore.set_emergency_stop, stopped)
                    if self.agent_reaction_preferences_changed_handler:
                        self.agent_reaction_preferences_changed_handler()
                    await self._agent_menu(chat_id, message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent emergency stop update failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, "Не удалось изменить аварийную остановку.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                return
            if action in {"accounts", "account", "account_set"}:
                if chat_id != self.owner_id:
                    await self._render_control_panel(chat_id, "Настройки Telegram-аккаунтов доступны только в личном чате с ботом.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                    return
                try:
                    if action == "accounts":
                        await self._agent_accounts(chat_id, message_id)
                    elif action == "account" and len(parts) == 3:
                        await self._agent_account_detail(chat_id, message_id, int(parts[2]))
                    elif action == "account_set" and len(parts) == 4:
                        account_id = int(parts[3])
                        await self._agent_account_detail(chat_id, message_id, account_id)
                    else:
                        await self._agent_accounts(chat_id, message_id)
                except Exception as exc:
                    await self._render_control_panel(chat_id, f"Не удалось назначить аккаунт: {str(exc)[:240]}",
                        [[{"text": "↻ Повторить", "callback_data": f"agent:account:{parts[-1]}"},
                          {"text": "⬅️ К аккаунтам", "callback_data": "agent:accounts"}]], message_id)
                return
            if action == "menu":
                self.agent_waiting_for_question = False
                self.agent_memory_input_state = None
                self.agent_waiting_for_reaction_emoji = None
                self.agent_question_scope_peer = None
                await self._agent_menu(chat_id, message_id)
            elif action == "reactions":
                self.agent_waiting_for_reaction_emoji = None
                await self._agent_reactions(chat_id, message_id)
            elif action in {"reaction_emojis_target", "reaction_emojis_owner"}:
                feature = "target" if action.endswith("target") else "owner"
                self.agent_waiting_for_reaction_emoji = feature
                await self._render_control_panel(
                    chat_id,
                    "Введи эмодзи, которые бот будет выбирать случайно. Можно отправить их подряд или по одному в строке; запятые не нужны.\n\n"
                    "Пример: 💖 ✨ 🌸 🥰\n\nНажми кнопку ниже, чтобы вернуть стандартный набор.",
                    [[{"text": "♻️ Вернуть стандартный набор", "callback_data": f"agent:reaction_emojis_reset:{feature}"}],
                     [{"text": "Отмена", "callback_data": "agent:reactions"}]], message_id,
                )
            elif action == "reaction_targets":
                try:
                    await self._agent_reaction_targets(chat_id, message_id, int(parts[2]) if len(parts) == 3 else 0)
                except Exception as exc:
                    logger.warning("Secretary Agent reaction candidate lookup failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, "Не удалось получить участников. Проверь подключение Telegram-аккаунта.",
                        [[{"text": "↻ Повторить", "callback_data": "agent:reaction_targets"},
                          {"text": "⬅️ Реакции", "callback_data": "agent:reactions"}]], message_id)
            elif action == "reaction_select" and len(parts) in {3, 4}:
                user_id = int(parts[2])
                is_candidate = await asyncio.to_thread(AgentSessionStore.is_recent_reaction_sender, self.owner_id, user_id)
                if not is_candidate:
                    await self._render_control_panel(chat_id, "Этого пользователя уже нет среди недавно замеченных. Открой список ещё раз.",
                        [[{"text": "👤 Выбрать пользователя", "callback_data": "agent:reaction_targets"}]], message_id)
                    return
                display_name = f"Пользователь {user_id}"
                try:
                    page = int(parts[3]) if len(parts) == 4 else 0
                    candidates = await self.agent_reaction_candidates_handler(page) if self.agent_reaction_candidates_handler else []
                    display_name = next((str(item["display_name"]) for item in candidates
                                         if int(item["user_id"]) == user_id), display_name)
                except Exception as exc:
                    logger.info("Reaction target label lookup skipped (%s)", type(exc).__name__)
                await asyncio.to_thread(AgentSessionStore.set_reaction_target, self.owner_id, user_id, display_name)
                if self.agent_reaction_preferences_changed_handler:
                    self.agent_reaction_preferences_changed_handler()
                await self._agent_reactions(chat_id, message_id)
            elif action == "reaction_target_clear":
                await asyncio.to_thread(AgentSessionStore.set_reaction_target, self.owner_id, None)
                if self.agent_reaction_preferences_changed_handler:
                    self.agent_reaction_preferences_changed_handler()
                await self._agent_reactions(chat_id, message_id)
            elif action in {"reaction_target_toggle", "reaction_owner_toggle"}:
                feature = "target" if action == "reaction_target_toggle" else "owner"
                preferences = await asyncio.to_thread(AgentSessionStore.reaction_preferences, self.owner_id)
                key = "target_enabled" if feature == "target" else "owner_enabled"
                enabled = not bool(preferences.get(key))
                if enabled and not self.settings.agent_allow_reactions:
                    await self._render_control_panel(chat_id,
                        "Отправка реакций выключена настройкой Render. Сначала включи AGENT_ALLOW_REACTIONS=1.",
                        [[{"text": "⬅️ Реакции", "callback_data": "agent:reactions"}]], message_id)
                    return
                try:
                    await asyncio.to_thread(AgentSessionStore.set_reaction_feature, self.owner_id, feature, enabled)
                except ValueError as exc:
                    await self._render_control_panel(chat_id, str(exc),
                        [[{"text": "👤 Выбрать пользователя", "callback_data": "agent:reaction_targets"},
                          {"text": "⬅️ Реакции", "callback_data": "agent:reactions"}]], message_id)
                    return
                if self.agent_reaction_preferences_changed_handler:
                    self.agent_reaction_preferences_changed_handler()
                await self._agent_reactions(chat_id, message_id)
            elif action == "reaction_every" and len(parts) == 4:
                feature = parts[2]
                try:
                    await asyncio.to_thread(AgentSessionStore.set_reaction_frequency, self.owner_id, feature, int(parts[3]))
                    await self._agent_reactions(chat_id, message_id)
                except Exception as exc:
                    await self._render_control_panel(chat_id, f"Не удалось изменить частоту: {str(exc)[:200]}",
                        [[{"text": "⬅️ Реакции", "callback_data": "agent:reactions"}]], message_id)
            elif action == "new":
                if self._agent_preflight_message():
                    await self._agent_menu(chat_id, message_id)
                else:
                    self.agent_waiting_for_question = False
                    await self._agent_question_group_picker(chat_id, message_id)
            elif action == "new_page" and len(parts) == 3:
                await self._agent_question_group_picker(chat_id, message_id, int(parts[2]))
            elif action == "new_scope" and len(parts) == 3:
                self.agent_question_scope_peer = None if parts[2] == "all" else int(parts[2])
                self.agent_waiting_for_question = True
                groups = await self.agent_groups_handler() if self.agent_groups_handler else []
                chosen = next((item[1] for item in groups
                               if self.agent_question_scope_peer is not None and int(item[0]) == self.agent_question_scope_peer), None)
                target = f"«{chosen}»" if chosen else "все подключённые группы"
                await self._render_control_panel(chat_id,
                    f"Выбрано: {target}. Нажми готовый вопрос или выбери свой и напиши его.", [
                        [{"text": "🕐 Что обсуждали за последний час?", "callback_data": "agent:new_prompt:1h"}],
                        [{"text": "🕛 Что важного за 12 часов?", "callback_data": "agent:new_prompt:12h"}],
                        [{"text": "📅 Кратко за сутки", "callback_data": "agent:new_prompt:24h"}],
                        [{"text": "🗓 Кратко за 3 дня", "callback_data": "agent:new_prompt:3d"}],
                        [{"text": "✍️ Свой вопрос", "callback_data": "agent:new_custom_question"}],
                        [{"text": "Отмена", "callback_data": "agent:cancel"}],
                    ], message_id)
            elif action == "new_prompt" and len(parts) == 3:
                questions = {
                    "1h": "Что обсуждали за последний час? Коротко перечисли главное.",
                    "12h": "Что важного обсуждали за последние 12 часов? Выдели решения и открытые вопросы.",
                    "24h": "Сделай краткую сводку интересных обсуждений за последние сутки.",
                    "3d": "Сделай краткую сводку важных обсуждений за последние 3 дня.",
                }
                question = questions.get(parts[2])
                if not question:
                    await self._agent_question_group_picker(chat_id, message_id, 0)
                else:
                    scope_peer_id = self.agent_question_scope_peer
                    self.agent_question_scope_peer = None
                    self.agent_waiting_for_question = False
                    await self._run_agent_question(
                        chat_id, question, message_id or int(time.time() * 1000), scope_peer_id,
                    )
            elif action == "new_custom_question":
                self.agent_waiting_for_question = True
                await self._render_control_panel(chat_id,
                    "Введи одним сообщением, что именно нужно узнать о переписке. Например: «Какие решения приняли?» или «Что обсуждали за последний час?».",
                    [[{"text": "Отмена", "callback_data": "agent:cancel"}]], message_id)
            elif action == "digest_toggle":
                if self._agent_preflight_message():
                    await self._agent_menu(chat_id, message_id)
                else:
                    enabled = not await asyncio.to_thread(AgentSessionStore.scheduled_summaries_enabled)
                    if enabled and self.agent_archive_config_handler and not await self.agent_archive_config_handler():
                        await self._render_control_panel(chat_id,
                            "Сначала подключи приватную группу в разделе «Архив».",
                            [[{"text": "📚 Архив", "callback_data": "agent:archive"},
                              {"text": "⬅️ Агент", "callback_data": "agent:menu"}]], message_id)
                        return
                    await asyncio.to_thread(AgentSessionStore.set_scheduled_summaries_enabled, enabled)
                    await self._agent_menu(chat_id, message_id)
            elif action == "request_budget_toggle":
                enabled = not await asyncio.to_thread(AgentSessionStore.request_budget_enabled)
                await asyncio.to_thread(AgentSessionStore.set_request_budget_enabled, enabled)
                await self._agent_menu(chat_id, message_id)
            elif action == "tasks":
                tasks = await self._db(lambda conn: AgentTaskStore.list_recent(conn, self.owner_id, 12))
                labels = {"manual_question": "вопрос", "archive_backfill": "загрузка истории"}
                states = {"queued": "в очереди", "processing": "выполняется", "completed": "готово",
                          "failed": "ошибка", "cancelled": "отменена"}
                lines = ["📋 Последние задачи агента", ""]
                rows = []
                for index, task in enumerate(tasks, start=1):
                    metadata = task.get("metadata") or {}
                    detail = str(metadata.get("question") or "")
                    if not detail and task.get("task_type") == "archive_backfill":
                        detail = f"Группа {task.get('scope_peer_id')}, {metadata.get('days', '?')} дн., до {metadata.get('limit', '?')} сообщений"
                    lines.append(f"{index}. {labels.get(task['task_type'], 'задача')} — {states.get(task['status'], task['status'])}; попыток {task['attempts']}/{AgentTaskStore.MAX_ATTEMPTS}")
                    if detail:
                        detail = " ".join(detail.split())
                        lines.append(f"   {detail[:110]}")
                    if task.get("last_error"):
                        lines.append(f"   Ошибка: {str(task['last_error'])[:70]}")
                    task_id = str(task["id"])
                    if task["status"] in {"queued", "processing"}:
                        rows.append([{"text": f"Отменить #{index}", "callback_data": f"agent:cancel:{task_id}"}])
                    elif task["status"] == "failed":
                        rows.append([{"text": f"Повторить #{index}", "callback_data": f"agent:retry:{task_id}"}])
                if not tasks:
                    lines.append("Пока задач нет.")
                rows.append([{"text": "↻ Обновить", "callback_data": "agent:tasks"},
                             {"text": "⬅️ Агент", "callback_data": "agent:menu"}])
                await self._render_control_panel(chat_id, "\n".join(lines)[:3800], rows, message_id)
            elif action == "retry" and len(parts) == 3:
                retried = await self._db(lambda conn: AgentTaskStore.retry_failed(conn, parts[2], self.owner_id))
                if retried:
                    self.agent_task_wakeup.set()
                await self._render_control_panel(chat_id,
                    "Задача возвращена в очередь." if retried else "Эту задачу уже нельзя повторить.",
                    [[{"text": "📋 Задачи", "callback_data": "agent:tasks"},
                      {"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
            elif action in {"groups", "groups_page", "group", "group_settings", "group_commands", "monitor", "auto_analysis", "auto_memory_info", "auto_memory_set", "archive_mode", "backfill", "backfill_custom", "backfill_custom_page", "backfill_days", "backfill_run", "archive", "archive_page", "archive_set", "archive_clear", "memory", "memory_about", "memory_add", "memory_interests", "memory_actions", "memory_scope", "memory_interests_clear", "reaction_emojis_reset", "new_prompt", "new_custom_question"} and self._agent_preflight_message():
                await self._agent_menu(chat_id, message_id)
            elif action == "reaction_emojis_reset" and len(parts) == 3 and parts[2] in {"target", "owner"}:
                self.agent_waiting_for_reaction_emoji = None
                await asyncio.to_thread(AgentSessionStore.set_reaction_emoji_pool, parts[2], None,
                                        self.owner_id, None)
                await self._agent_reactions(chat_id, message_id)
            elif action == "groups" and self.agent_groups_handler:
                try:
                    await self._agent_groups_page(chat_id, message_id, 0)
                except Exception as exc:
                    logger.warning("Secretary Agent group list failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, "Не удалось загрузить список групп. Проверь подключение Telegram-аккаунта.",
                        [[{"text": "⬅️ Агент", "callback_data": "agent:menu"}]], message_id)
            elif action == "groups_page" and len(parts) == 3:
                await self._agent_groups_page(chat_id, message_id, int(parts[2]))
            elif action == "group_settings" and len(parts) in {3, 4}:
                await self._agent_group_settings(chat_id, message_id, int(parts[2]), int(parts[3]) if len(parts) == 4 else 0)
            elif action == "group_commands" and len(parts) in {3, 4}:
                if self.ccgram_enabled:
                    await self._ccgram_panel(chat_id, message_id)
                    return
                peer_id = int(parts[2])
                page = int(parts[3]) if len(parts) == 4 else 0
                await self._render_control_panel(chat_id,
                    "⌨️ Команды секретаря в группе\n\n"
                    "Сначала выбери группу в разделе «Группы» и включи для неё мониторинг. Потом отправляй команды в самой группе от своего Telegram-аккаунта. Личный секретарь эти группы не обрабатывает.\n\n"
                    "• .mute — удалять новые сообщения остальных участников 1 минуту. Нужны права администратора на удаление.\n"
                    "• .unmute — остановить mute.\n"
                    "• .typing 30s, .typing 2m или .typing 5m — включить индикатор печати; .typing off — остановить.\n"
                    "• .type текст — постепенно напечатать текст.\n"
                    "• .del 60 текст — отправить текст и удалить через указанное число секунд.\n"
                    "• .spam 3 текст — отправить от 1 до 5 раз.\n"
                    "• .flip текст, .tiny текст, .hack.\n"
                    "• .help — показать эту памятку в группе.\n\n"
                    "Команды обрабатываются только в выбранных группах с включённым мониторингом и только если их отправил ты.", [
                        [{"text": "⚙️ Настройки группы", "callback_data": f"agent:group_settings:{peer_id}:{page}"}],
                        [{"text": "⬅️ Группы", "callback_data": f"agent:groups_page:{page}"}],
                    ], message_id)
            elif action == "group" and len(parts) in {3, 4} and self.agent_group_toggle_handler:
                try:
                    await self.agent_group_toggle_handler(int(parts[2]))
                    await self._agent_groups_page(chat_id, message_id, int(parts[3]) if len(parts) == 4 else 0)
                except Exception as exc:
                    logger.warning("Secretary Agent group selection failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, f"Не удалось изменить список: {str(exc)[:250]}",
                        [[{"text": "👥 Повторить", "callback_data": "agent:groups"}]], message_id)
            elif action == "monitor" and len(parts) in {3, 4} and self.agent_monitor_toggle_handler:
                try:
                    enabled = await self.agent_monitor_toggle_handler(int(parts[2]))
                    await self._agent_group_settings(chat_id, message_id, int(parts[2]), int(parts[3]) if len(parts) == 4 else 0)
                except Exception as exc:
                    logger.warning("Secretary Agent monitor toggle failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, f"Не удалось изменить мониторинг: {str(exc)[:250]}",
                        [[{"text": "👥 Повторить", "callback_data": "agent:groups"}]], message_id)
            elif action in {"auto_analysis", "auto_memory_info", "auto_memory_set"} and len(parts) in {3, 4, 5} and self.agent_group_action_toggle_handler:
                try:
                    peer_id = int(parts[2])
                    page = int(parts[-1]) if len(parts) >= 4 else 0
                    if action == "auto_memory_info":
                        await self._agent_auto_memory_info(chat_id, message_id, peer_id, page)
                    elif action == "auto_memory_set":
                        desired = parts[3] == "1"
                        modes = await self.agent_group_action_modes_handler() if self.agent_group_action_modes_handler else {}
                        current = bool(modes.get(peer_id, {}).get("auto_memory"))
                        archive = await self.agent_archive_config_handler() if self.agent_archive_config_handler else None
                        if desired and not archive:
                            await self._render_control_panel(chat_id,
                                "Автопамять не включена: сначала подключи группу для архива. Туда будут записываться найденные заметки.",
                                [[{"text": "➕ Подключить архив", "callback_data": "agent:archive"},
                                  {"text": "⬅️ Назад", "callback_data": f"agent:auto_memory_info:{peer_id}:{page}"}]], message_id)
                            return
                        if desired != current:
                            await self.agent_group_action_toggle_handler(peer_id, "memory")
                        await self._agent_group_settings(chat_id, message_id, peer_id, page)
                    else:
                        await self.agent_group_action_toggle_handler(peer_id, "analysis")
                        await self._agent_group_settings(chat_id, message_id, peer_id, page)
                except Exception as exc:
                    logger.warning("Secretary Agent group action toggle failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, f"Не включено: {str(exc)[:300]}",
                        [[{"text": "⚙️ Настройки группы", "callback_data": f"agent:group_settings:{parts[2]}:{parts[-1] if len(parts) >= 4 else 0}"},
                          {"text": "⬅️ Группы", "callback_data": "agent:groups"}]], message_id)
            elif action == "archive_mode" and len(parts) in {3, 4} and self.agent_archive_mode_set_handler:
                try:
                    modes = await self.agent_archive_modes_handler() if self.agent_archive_modes_handler else {}
                    current = modes.get(int(parts[2]), "none")
                    next_mode = {"none": "important", "important": "all", "all": "none"}.get(current, "important")
                    if next_mode != "none" and self.agent_archive_config_handler and not await self.agent_archive_config_handler():
                        await self._render_control_panel(
                            chat_id,
                            "Режим сохранения не включён: сначала подключи приватную Telegram-группу для архива. "
                            "Иначе сообщения будут анализироваться, но сохранять их будет некуда.",
                            [[{"text": "➕ Подключить архив", "callback_data": "agent:archive"},
                              {"text": "⚙️ Настройки группы", "callback_data": f"agent:group_settings:{parts[2]}:{parts[3] if len(parts) == 4 else 0}"}]], message_id)
                        return
                    await self.agent_archive_mode_set_handler(int(parts[2]), next_mode)
                    await self._agent_group_settings(chat_id, message_id, int(parts[2]), int(parts[3]) if len(parts) == 4 else 0)
                except Exception as exc:
                    logger.warning("Secretary Agent archive mode update failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, f"Не удалось изменить режим архива: {str(exc)[:300]}",
                        [[{"text": "📚 Подключить архив", "callback_data": "agent:archive"},
                          {"text": "⚙️ Настройки группы", "callback_data": f"agent:group_settings:{parts[2]}:{parts[3] if len(parts) == 4 else 0}"}]], message_id)
            elif action == "backfill" and len(parts) in {3, 4}:
                peer_id = int(parts[2])
                page = int(parts[3]) if len(parts) == 4 else 0
                rows = [
                    [{"text": "24 часа", "callback_data": f"agent:backfill_days:{peer_id}:1:{page}"}],
                    [{"text": "7 дней", "callback_data": f"agent:backfill_days:{peer_id}:7:{page}"}],
                    [{"text": "30 дней", "callback_data": f"agent:backfill_days:{peer_id}:30:{page}"}],
                    [{"text": "Другой период", "callback_data": f"agent:backfill_custom:{peer_id}:{page}"}],
                    [{"text": "Отмена", "callback_data": f"agent:group_settings:{peer_id}:{page}"}],
                ]
                await self._render_control_panel(chat_id,
                    "Выбери период. Загрузка только сохраняет найденные сообщения в Telegram-архив; AI-анализ истории не запускается.",
                    rows, message_id)
            elif ((action == "backfill_custom" and len(parts) in {3, 4})
                  or (action == "backfill_custom_page" and len(parts) in {4, 5})):
                peer_id = int(parts[2])
                group_page = (int(parts[3]) if action == "backfill_custom" and len(parts) == 4
                              else int(parts[4]) if action == "backfill_custom_page" and len(parts) == 5
                              else 0)
                page = max(0, min(2, int(parts[3]) if action == "backfill_custom_page" else 0))
                days = list(range(page * 10 + 1, page * 10 + 11))
                rows = [[{"text": f"{day} дн.",
                          "callback_data": f"agent:backfill_days:{peer_id}:{day}:{group_page}"}
                         for day in days[index:index + 2]] for index in range(0, len(days), 2)]
                navigation = []
                if page:
                    navigation.append({"text": "⬅️", "callback_data": f"agent:backfill_custom_page:{peer_id}:{page - 1}:{group_page}"})
                if page < 2:
                    navigation.append({"text": "➡️", "callback_data": f"agent:backfill_custom_page:{peer_id}:{page + 1}:{group_page}"})
                if navigation:
                    rows.append(navigation)
                rows.append([{"text": "⬅️ Настройки группы", "callback_data": f"agent:group_settings:{peer_id}:{group_page}"}])
                await self._render_control_panel(chat_id,
                    "Выбери число дней кнопкой. Потом выберешь предел сообщений; ручной ввод не нужен.",
                    rows, message_id)
            elif action == "backfill_days" and len(parts) in {4, 5}:
                peer_id, days = int(parts[2]), int(parts[3])
                page = int(parts[4]) if len(parts) == 5 else 0
                if not 1 <= days <= 30:
                    raise ValueError("Invalid archive period.")
                rows = [[{"text": f"До {limit} сообщений", "callback_data": f"agent:backfill_run:{peer_id}:{days}:{limit}:{page}"}]
                        for limit in (100, 500, 1000, 3000)]
                rows.append([{"text": "⬅️ Период", "callback_data": f"agent:backfill:{peer_id}:{page}"}])
                await self._render_control_panel(chat_id,
                    f"Период: {days} дн. Выбери максимальное число сообщений. Работа выполняется последовательно.",
                    rows, message_id)
            elif action == "backfill_run" and len(parts) in {5, 6}:
                progress = None
                try:
                    peer_id, days, limit = int(parts[2]), int(parts[3]), int(parts[4])
                    if not 1 <= days <= 30 or limit not in {100, 500, 1000, 3000}:
                        raise ValueError("Invalid archive backfill settings.")
                    progress = await self._api("sendMessage", {
                        "chat_id": chat_id,
                        "text": f"Добавил загрузку истории: до {limit} сообщений за {days} дн. AI-анализ не запускаю.",
                    })
                    task_id = await self._db(lambda conn: AgentTaskStore.enqueue_archive_backfill(
                        conn, self.owner_id, peer_id, days, limit, chat_id, int(progress["message_id"]),
                    ))
                    self.agent_task_wakeup.set()
                    await self._api("editMessageReplyMarkup", {
                        "chat_id": chat_id, "message_id": int(progress["message_id"]),
                        "reply_markup": {"inline_keyboard": [[{"text": "Отменить", "callback_data": f"agent:cancel:{task_id}"}]]},
                    })
                except Exception as exc:
                    logger.warning("Secretary Agent backfill enqueue failed (%s)", type(exc).__name__)
                    if progress:
                        with suppress(Exception):
                            await self._api("editMessageText", {
                                "chat_id": chat_id, "message_id": int(progress["message_id"]),
                                "text": "Не удалось поставить загрузку истории в очередь.",
                            })
                    else:
                        await self._render_control_panel(chat_id, "Не удалось поставить загрузку истории в очередь.",
                            [[{"text": "👥 Группы", "callback_data": "agent:groups"}]], message_id)
            elif action in {"archive", "archive_page"} and self.agent_archive_groups_handler:
                try:
                    candidates = await self.agent_archive_groups_handler()
                    config = await self.agent_archive_config_handler() if self.agent_archive_config_handler else None
                    page = int(parts[2]) if action == "archive_page" and len(parts) == 3 else 0
                    page_size = 10
                    page_count = max(1, (len(candidates) + page_size - 1) // page_size)
                    page = max(0, min(page, page_count - 1))
                    rows = [[{"text": f"📚 {title[:40]}", "callback_data": f"agent:archive_set:{peer_id}"}]
                            for peer_id, title in candidates[page * page_size:(page + 1) * page_size]]
                    navigation = []
                    if page > 0:
                        navigation.append({"text": "⬅️", "callback_data": f"agent:archive_page:{page - 1}"})
                    if (page + 1) * page_size < len(candidates):
                        navigation.append({"text": "➡️", "callback_data": f"agent:archive_page:{page + 1}"})
                    if navigation:
                        rows.append(navigation)
                    if config:
                        rows.append([{"text": "Отключить архив", "callback_data": "agent:archive_clear"}])
                    elif not candidates:
                        rows.append([{"text": "↻ Обновить список", "callback_data": "agent:archive"}])
                    rows.append([{"text": "⬅️ Агент", "callback_data": "agent:menu"}])
                    body = (f"Приватная группа для архива · страница {page + 1}/{page_count}.\n"
                            "Выбери группу, куда твой Telegram-аккаунт может отправлять сообщения. "
                            "Бот сначала отправит туда проверочное сообщение.")
                    if not candidates:
                        body += "\nСписок пуст: создай приватную группу, добавь туда свой аккаунт и напиши в ней любое сообщение, затем обнови список."
                    if config:
                        body += f"\n\nСейчас подключён: {config['archive_title']}"
                    await self._render_control_panel(chat_id, body, rows, message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent archive candidates failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, f"Не удалось получить группы для архива: {str(exc)[:250]}",
                        [[{"text": "⬅️ Агент", "callback_data": "agent:menu"}]], message_id)
            elif action == "memory":
                await self._render_control_panel(chat_id,
                    "🧠 Память агента\n\nВыбери, что хочешь сделать. Это заметки для ответов агента, а не копия переписки.",
                    [[{"text": "➕ Добавить заметку", "callback_data": "agent:memory_add"}],
                     [{"text": "🏷️ Настроить темы интереса", "callback_data": "agent:memory_interests"}],
                [{"text": "❔ Что такое память?", "callback_data": "agent:memory_about"}],
                [{"text": "✋ Как работают подтверждения?", "callback_data": "agent:memory_actions"}],
                     [{"text": "⬅️ Назад", "callback_data": "agent:menu"}]], message_id)
            elif action == "memory_about":
                await self._render_control_panel(chat_id,
                    "Память — короткие факты, которые агент может учитывать в будущих ответах. Например, важная особенность проекта.\n\n"
                    "Ручную заметку добавляешь ты сам. Автопамять в настройках группы может сама добавить найденный факт или решение (не больше одной записи в сутки на группу).\n\n"
                    "Заметки хранятся в подключённой приватной группе Telegram. Это не архив сообщений и не полный бэкап переписки.",
                    [[{"text": "➕ Добавить заметку", "callback_data": "agent:memory_add"}],
                     [{"text": "⬅️ Память агента", "callback_data": "agent:memory"}]], message_id)
            elif action == "memory_add":
                self.agent_memory_input_state = None
                await self._render_control_panel(chat_id,
                    "Выбери тип заметки. Дальше я попрошу ввести только её текст.", [
                        [{"text": "📝 Общая заметка", "callback_data": "agent:memory_scope:general"}],
                        [{"text": "🏷️ Заметка по теме", "callback_data": "agent:memory_scope:topic"}],
                        [{"text": "⬅️ Назад", "callback_data": "agent:memory"}],
                    ], message_id)
            elif action == "memory_interests":
                self.agent_memory_input_state = {"kind": "interests"}
                await self._render_control_panel(chat_id,
                    "Введи темы, которые агенту важно замечать. Напиши их через запятую или каждую с новой строки.\n\n"
                    "Пример: Telegram, проекты, важные решения. Это не включает архивирование.", [
                        [{"text": "🧹 Очистить темы", "callback_data": "agent:memory_interests_clear"}],
                        [{"text": "Отмена", "callback_data": "agent:memory_cancel"}],
                    ], message_id)
            elif action == "memory_scope" and len(parts) == 3 and parts[2] in {"general", "topic"}:
                if parts[2] == "general":
                    self.agent_memory_input_state = {"kind": "note", "scope": "general", "key": "default"}
                    prompt = "Введи короткий факт или решение, которое агент должен помнить. Например: «Проект развёрнут в одном сервисе UtilBot»."
                else:
                    self.agent_memory_input_state = {"kind": "topic_key"}
                    prompt = "Введи название темы для заметки одним коротким сообщением. Например: Telegram. Следующим шагом попрошу саму заметку."
                await self._render_control_panel(chat_id,
                    f"{prompt}\n\nНичего не сохранится, пока ты не отправишь текст.", [
                        [{"text": "Отмена", "callback_data": "agent:memory_cancel"}],
                    ], message_id)
            elif action == "memory_interests_clear":
                await asyncio.to_thread(AgentSessionStore.set_owner_interests, "")
                self.agent_memory_input_state = None
                await self._render_control_panel(chat_id, "Список тем интереса очищен.", [
                    [{"text": "🧠 Память агента", "callback_data": "agent:memory"}],
                    [{"text": "🤖 Агент", "callback_data": "agent:menu"}],
                ], message_id)
            elif action == "memory_cancel":
                self.agent_memory_input_state = None
                await self._render_control_panel(chat_id, "Ввод отменён. Ничего не сохранено.", [
                    [{"text": "🧠 Память агента", "callback_data": "agent:memory"}],
                ], message_id)
            elif action == "memory_actions":
                await self._render_control_panel(chat_id,
                    "Агент не отправляет сообщения автоматически — эта функция удалена.\n\n"
                    "Если во время твоей ручной задачи он подготовит ответ или реакцию, пришлёт отдельный черновик. "
                    "Нажатие «Подтвердить отправку» выполнит действие; «Отклонить» отклонит предложение.",
                    [[{"text": "⬅️ Назад", "callback_data": "agent:memory"}]], message_id)
            elif action == "help":
                await self._agent_help(chat_id, message_id)
            elif action == "data":
                groups = await self.agent_groups_handler() if self.agent_groups_handler else []
                rows = [[{"text": f"🧹 {title[:42]}", "callback_data": f"agent:data_group_confirm:{int(peer_id)}"}]
                        for peer_id, title, selected, _monitoring in groups[:30] if selected]
                rows.extend([
                    [{"text": "🗑 Очистить все данные агента", "callback_data": "agent:data_all_confirm"}],
                    [{"text": "🔐 Отозвать Telegram-сессию", "callback_data": "agent:data_session_confirm"}],
                    [{"text": "⬅️ Агент", "callback_data": "agent:menu"}],
                ])
                await self._render_control_panel(chat_id,
                    "🧹 Удалить данные группы — удалит известные копии этой группы из приватного архива, её заметки и сводки. Исходные сообщения в Telegram-группе останутся.\n\n"
                    "🗑 Очистить все данные агента — удалит архивные копии, заметки, сводки, задачи, настройки и сохранённые сессии.\n\n"
                    "🔐 Отозвать Telegram-сессию — отключит аккаунт агента и остановит мониторинг, но сохранит архив и заметки. Это не удаляет аккаунт Telegram.\n\n"
                    "Сначала проверь, что выбрано: очистка данных необратима.",
                    rows, message_id)
            elif action == "data_group_confirm" and len(parts) == 3:
                peer_id = int(parts[2])
                await self._render_control_panel(chat_id,
                    f"Удалить зарегистрированные архивные копии и автопамять агента для группы {peer_id}? Это не удалит сообщения из самой группы.",
                    [[{"text": "🗑 Удалить данные группы", "callback_data": f"agent:data_group_run:{peer_id}"}],
                     [{"text": "Отмена", "callback_data": "agent:data"}]], message_id)
            elif action == "data_group_run" and len(parts) == 3:
                try:
                    result = await self.agent_delete_group_data_handler(int(parts[2])) if self.agent_delete_group_data_handler else {}
                    await self._render_control_panel(chat_id,
                        f"Данные агента для группы очищены. Удалено архивных сообщений: {int(result.get('deleted_archive_messages', 0))}. Настройки выбора группы сохранены, фоновые режимы выключены.",
                        [[{"text": "🧹 Данные", "callback_data": "agent:data"},
                          {"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent group data clear failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id,
                        "Не удалось полностью очистить данные. Фоновые режимы группы выключены; проверь Telegram-сессию и повтори очистку.",
                        [[{"text": "↻ Повторить", "callback_data": f"agent:data_group_run:{int(parts[2])}"},
                          {"text": "⬅️ Данные", "callback_data": "agent:data"}]], message_id)
            elif action == "data_all_confirm":
                await self._render_control_panel(chat_id,
                    "Подтверди полную очистку: будут удалены известные архивные копии и медиа в приватной группе, память, сводки, задачи, настройки и все зашифрованные Telethon-сессии. Агент отзовёт подключённые Telegram-аккаунты. Исходные сообщения в группах останутся. Очистку нельзя отменить.",
                    [[{"text": "🗑 Да, очистить всё", "callback_data": "agent:data_all_run"}],
                     [{"text": "Отмена", "callback_data": "agent:data"}]], message_id)
            elif action == "data_all_run":
                try:
                    result = await self.agent_clear_all_data_handler() if self.agent_clear_all_data_handler else {}
                    self.agent_emergency_stopped = True
                    if self.agent_reaction_preferences_changed_handler:
                        self.agent_reaction_preferences_changed_handler()
                    revoked = bool(result.get("session_revoked"))
                    had_authorized_sessions = bool(result.get("session_was_authorized"))
                    status = (
                        "Полная очистка завершена; Telegram подтвердил отзыв всех активных сессий."
                        if revoked and had_authorized_sessions else
                        "Полная очистка завершена; сохранённые сессии уже были неактивны."
                        if revoked else
                        "Данные агента очищены, локальные сессии удалены. Проверь подключённые устройства Telegram."
                    )
                    await self._render_control_panel(chat_id,
                        f"{status}\nУдалено архивных сообщений: {int(result.get('deleted_archive_messages', 0))}. Аварийная остановка включена.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent full data clear failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id,
                        "Очистка не завершилась. Режимы агента остановлены; часть уже удалённых архивных копий может потребовать повторной очистки.",
                        [[{"text": "↻ Повторить", "callback_data": "agent:data_all_confirm"},
                          {"text": "⬅️ Данные", "callback_data": "agent:data"}]], message_id)
            elif action == "data_session_confirm":
                await self._render_control_panel(chat_id,
                    "Отозвать все подключённые Telegram-сессии Secretary? Мониторинг и автоматические режимы остановятся, зашифрованные сессии будут удалены. Архив и память останутся.",
                    [[{"text": "🔐 Отозвать сессии", "callback_data": "agent:data_session_run"}],
                     [{"text": "Отмена", "callback_data": "agent:data"}]], message_id)
            elif action == "data_session_run":
                try:
                    result = await self.agent_revoke_session_handler() if self.agent_revoke_session_handler else {}
                    self.agent_emergency_stopped = True
                    if self.agent_reaction_preferences_changed_handler:
                        self.agent_reaction_preferences_changed_handler()
                    if result.get("session_revoked") and result.get("session_was_authorized"):
                        status = "Telegram подтвердил отзыв подключённых активных сессий."
                    elif result.get("session_revoked"):
                        status = "Сохранённые сессии уже не были авторизованы в Telegram."
                    elif result.get("session_was_authorized"):
                        status = "Telegram не подтвердил отзыв. Зашифрованная копия удалена; проверь Настройки → Устройства в Telegram."
                    else:
                        status = "Сессия уже не была авторизована в Telegram."
                    await self._render_control_panel(chat_id,
                        f"{status} Мониторинг выключен. Архив и память сохранены.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent session revoke failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id,
                        "Не удалось отозвать Telegram-сессию; данные и сохранённый ключ оставлены для безопасного повтора.",
                        [[{"text": "↻ Повторить", "callback_data": "agent:data_session_confirm"},
                          {"text": "⬅️ Данные", "callback_data": "agent:data"}]], message_id)
            elif action == "archive_set" and len(parts) == 3 and self.agent_archive_configure_handler:
                try:
                    config = await self.agent_archive_configure_handler(int(parts[2]))
                    await self._render_control_panel(chat_id,
                        f"✅ Архив подключён: {config['title']}\nВ выбранную группу отправлено проверочное сообщение. Автоматическое архивирование пока выключено.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent archive configure failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id,
                        f"Не удалось подключить архив: {str(exc)[:300]}",
                        [[{"text": "📚 Выбрать другую группу", "callback_data": "agent:archive"}]], message_id)
            elif action == "archive_clear" and self.agent_archive_clear_handler:
                try:
                    await self.agent_archive_clear_handler()
                    await self._render_control_panel(chat_id,
                        "Архив отключён; режимы автосохранения и обновления памяти тоже выключены. Уже отправленные в Telegram записи не удалены.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
                except Exception as exc:
                    logger.warning("Secretary Agent archive clear failed (%s)", type(exc).__name__)
                    await self._render_control_panel(chat_id, "Не удалось отключить архив.",
                        [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
            elif action == "cancel":
                self.agent_waiting_for_question = False
                self.agent_question_scope_peer = None
                if len(parts) == 3 and message_id:
                    task_id = parts[2]
                    cancelled = await self._db(lambda conn: AgentTaskStore.cancel(conn, task_id, self.owner_id))
                    if cancelled:
                        await self._api("editMessageText", {
                            "chat_id": chat_id, "message_id": message_id,
                            "text": "Задача отменена. Если запрос уже отправлен, он завершится в фоне, но ответ будет отброшен.",
                            "reply_markup": {"inline_keyboard": [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]]},
                        })
                    else:
                        await self._agent_menu(chat_id, message_id)
                else:
                    await self._agent_menu(chat_id, message_id)
            else:
                await self._render_control_panel(chat_id, "Кнопка устарела.",
                    [[{"text": "🤖 Агент", "callback_data": "agent:menu"}]], message_id)
            return
        if callback_data.startswith("hist:"):
            parts = callback_data.split(":")
            await self._api("answerCallbackQuery", {"callback_query_id": query.get("id")})
            chat_id = int((message.get("chat") or {}).get("id") or self.owner_id)
            message_id = int(message.get("message_id") or 0)
            if parts[1] == "ccgram":
                control = message.get("chat") or {}
                if control.get("type") != "private" or control.get("id") != self.owner_id:
                    return
                if callback_data in {"hist:ccgram:on", "hist:ccgram:off"}:
                    await self._set_ccgram(parts[2] == "on")
                    await self._send_dm_menu(chat_id, message_id or None)
                else:
                    await self._ccgram_panel(chat_id, message_id or None)
                return
            if self.ccgram_enabled and parts[1].startswith("quick"):
                await self._ccgram_panel(chat_id, message_id or None)
                return
            if parts[1] == "menu":
                self.pending_quick_action = None
                self.pending_quick_confirmation = None
                await self._send_dm_menu(chat_id, message_id or None)
            elif parts[1] == "actions":
                await self._quick_actions_menu(chat_id, message_id or None)
            elif parts[1] == "quick_cancel":
                self.pending_quick_action = None
                self.pending_quick_confirmation = None
                await self._quick_actions_menu(chat_id, message_id or None)
            elif parts[1] == "quick_edit":
                pending = self.pending_quick_confirmation or {}
                action = pending.get("action")
                if action in {"type", "flip", "tiny", "del", "spam"}:
                    await self._quick_action_text_prompt(
                        chat_id, str(action), str(pending.get("argument") or ""), message_id or None,
                    )
                else:
                    self.pending_quick_confirmation = None
                    await self._quick_actions_menu(chat_id, message_id or None)
            elif parts[1] == "quick_confirm":
                pending = self.pending_quick_confirmation
                if not pending:
                    await self._quick_actions_menu(chat_id, message_id or None)
                else:
                    self.pending_quick_confirmation = None
                    await self._run_quick_action(chat_id, str(pending["command_text"]))
            elif parts[1] == "quick" and len(parts) >= 3:
                action = parts[2]
                if action == "typing" and len(parts) == 4 and parts[3] in {"30s", "2m", "5m", "off"}:
                    await self._run_quick_action(chat_id, f".typing {parts[3]}")
                elif action in {"mute", "unmute"}:
                    await self._run_quick_action(chat_id, f".{action}")
                elif action == "text" and len(parts) == 4 and parts[3] in {"type", "flip", "tiny"}:
                    await self._quick_action_text_prompt(chat_id, parts[3], message_id=message_id or None)
                elif action == "del_menu":
                    await self._render_control_panel(chat_id,
                        "Выбери, через сколько секунд сообщение удалить. Потом введёшь текст и увидишь предпросмотр.", [
                            [{"text": "30 секунд", "callback_data": "hist:quick:del:30"},
                             {"text": "2 минуты", "callback_data": "hist:quick:del:120"}],
                            [{"text": "5 минут", "callback_data": "hist:quick:del:300"}],
                            [{"text": "⬅️ Действия", "callback_data": "hist:actions"}],
                        ], message_id or None)
                elif action == "spam_menu":
                    await self._render_control_panel(chat_id,
                        "Выбери число отправок. Перед отправкой покажу текст и попрошу подтвердить.", [
                            [{"text": "2 раза", "callback_data": "hist:quick:spam:2"},
                             {"text": "3 раза", "callback_data": "hist:quick:spam:3"}],
                            [{"text": "5 раз", "callback_data": "hist:quick:spam:5"}],
                            [{"text": "⬅️ Действия", "callback_data": "hist:actions"}],
                        ], message_id or None)
                elif action in {"del", "spam"} and len(parts) == 4:
                    options = {"del": {"30", "120", "300"}, "spam": {"2", "3", "5"}}
                    if parts[3] in options[action]:
                        await self._quick_action_text_prompt(chat_id, action, parts[3], message_id or None)
                elif action == "confirm" and len(parts) == 4 and parts[3] == "hack":
                    await self._quick_action_preview(
                        chat_id, ".hack",
                        "Подключаюсь к серверу… → Проверяю уровень доступа… → Загружаю мемы…",
                        "Секретарь отправит короткую шуточную сценку в выбранный чат.",
                        message_id or None, action="hack",
                    )
                else:
                    await self._quick_actions_menu(chat_id, message_id or None)
            elif parts[1] == "chats":
                await self._show_chats(chat_id)
            elif parts[1] == "help":
                await self._send_dm_help(chat_id)
            elif parts[1] == "root":
                await self._render_control_panel(chat_id, "Архив сообщений. Выбери тип:", [
                    [{"text": "🗑 Удалённые", "callback_data": "hist:deleted:0"}],
                    [{"text": "✏️ Изменённые", "callback_data": "hist:edited:0"}],
                    [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
                ])
            elif parts[1] == "item" and len(parts) in {5, 6}:
                sender_id = int(parts[5]) if len(parts) == 6 else None
                await self._show_history_item(chat_id, parts[2], int(parts[3]), int(parts[4]), sender_id)
            elif parts[1] == "user" and len(parts) == 5:
                await self._show_history(chat_id, parts[2], max(0, int(parts[4])), int(parts[3]))
            elif parts[1] in {"deleted", "edited"} and len(parts) == 3:
                await self._show_history(chat_id, parts[1], max(0, int(parts[2])))
            return
        if callback_data.startswith("fail:"):
            parts = callback_data.split(":")
            await self._api("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Обрабатываю…"})
            chat_id = int((message.get("chat") or {}).get("id") or self.owner_id)
            message_id = int(message.get("message_id") or 0) or None
            if len(parts) == 2 and parts[1] == "list":
                await self._show_update_failures(chat_id, message_id)
            elif len(parts) == 3 and parts[1] == "retry":
                try:
                    succeeded = await self._retry_update_failure(int(parts[2]))
                except Exception:
                    logger.exception("Secretary manual update replay failed update_id=%s", parts[2])
                    await self._render_control_panel(chat_id,
                        f"Повтор #{parts[2]} снова завершился ошибкой. Запись оставлена в очереди.", [
                            [{"text": "↻ Повторить", "callback_data": f"fail:retry:{int(parts[2])}"}],
                            [{"text": "⬅️ К отказам", "callback_data": "fail:list"}],
                        ], message_id)
                else:
                    status = "Обновление обработано и удалено из очереди." if succeeded else "Обновление уже обработано или отсутствует в очереди."
                    await self._render_control_panel(chat_id, status, [
                        [{"text": "🧾 Очередь отказов", "callback_data": "fail:list"}],
                        [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
                    ], message_id)
            return
        if not callback_data.startswith("sec:"):
            await self._api("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Некорректная кнопка"})
            return
        try:
            target_id = int(callback_data.split(":", 1)[1])
        except ValueError:
            await self._api("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Некорректный чат"})
            return
        # Telegram expires callback queries quickly; acknowledge before any
        # remote Turso reads/writes so database latency cannot invalidate it.
        await self._api("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Открываю чат…"})
        target = await self._get_chat(target_id)
        if not target:
            await self._render_control_panel(int((message.get("chat") or {}).get("id") or self.owner_id),
                "Этот чат уже недоступен. Выбери другой.", [[
                    {"text": "💬 Выбрать чат", "callback_data": "hist:chats"},
                    {"text": "🏠 Меню", "callback_data": "hist:menu"},
                ]])
            return
        await self._set_session(self.owner_id, target["business_connection_id"], target_id)
        await self._render_control_panel(int((message.get("chat") or {}).get("id") or self.owner_id),
            f"Выбран чат: {self._chat_label(target)}.", [
                *([[{"text": "📱 c.c.gram", "callback_data": "hist:ccgram"}]] if self.ccgram_enabled else [
                    [{"text": "⚡ Быстрые действия", "callback_data": "hist:actions"}],
                    [{"text": "❔ Команды", "callback_data": "hist:help"}],
                ]),
                [{"text": "💬 Выбрать другой чат", "callback_data": "hist:chats"}],
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ], int(message.get("message_id") or 0) or None)

    async def _handle_dm(self, message: dict[str, Any]):
        sender = message.get("from") or {}
        if int(sender.get("id") or 0) != self.owner_id:
            return
        control_chat = message.get("chat") or {}
        if control_chat.get("type") != "private":
            return
        chat_id = int(control_chat.get("id") or 0)
        raw_text = str(message.get("text") or "")
        text = raw_text.strip()
        if not chat_id or not text:
            return
        # Slash/dot commands may include arguments, so route by their first
        # token. Reply-keyboard buttons are ordinary text and often contain
        # spaces (for example "🤖 Агент"), so compare the complete label.
        command = (
            text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            if text.startswith(("/", "."))
            else text.casefold()
        )
        # Reply-keyboard buttons arrive as ordinary user messages. Remove the
        # button echo before rendering the next control panel so the chat does
        # not accumulate navigation labels between Secretary screens.
        if command in {
            "🤖 агент", "💬 чаты", "⚡ действия", "📱 c.c.gram", "🗂 архив", "🧾 ошибки", "❔ help", "🏠 меню",
        }:
            with suppress(Exception):
                await self._api("deleteMessage", {
                    "chat_id": chat_id,
                    "message_id": int(message["message_id"]),
                })
        if text.startswith(("/", ".")):
            with suppress(Exception):
                await self._api("deleteMessage", {"chat_id": chat_id, "message_id": int(message["message_id"])})
        if command == "/start":
            self.pending_quick_action = None
            self.pending_quick_confirmation = None
            self.agent_memory_input_state = None
            self.agent_waiting_for_question = False
            self.agent_waiting_for_reaction_emoji = None
            await self._send_dm_menu(chat_id)
            return
        if command in {"/agent", "🤖 агент"}:
            self.pending_quick_action = None
            self.pending_quick_confirmation = None
            self.agent_memory_input_state = None
            self.agent_waiting_for_question = False
            self.agent_waiting_for_reaction_emoji = None
            await self._agent_menu(chat_id)
            return
        # Persistent reply-keyboard actions must be handled before the
        # free-form agent question state, or they would become task prompts.
        if command in {"💬 чаты", "💬 выбрать чат", "/chats"}:
            await self._show_chats(chat_id)
            return
        if command in {"📱 c.c.gram", "/ccgram"} or (self.ccgram_enabled and COMMAND_RE.match(text)):
            self.pending_quick_action = self.pending_quick_confirmation = None
            await self._ccgram_panel(chat_id)
            return
        if command in {"⚡ действия", "/actions"}:
            self.pending_quick_action = None
            self.pending_quick_confirmation = None
            await self._quick_actions_menu(chat_id)
            return
        if command in {"🗂 архив", "/archive"}:
            await self._render_control_panel(chat_id, "Архив сообщений. Выбери тип:", [
                [{"text": "🗑 Удалённые", "callback_data": "hist:deleted:0"}],
                [{"text": "✏️ Изменённые", "callback_data": "hist:edited:0"}],
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ])
            return
        if command in {"🧾 ошибки", "🧾 отказавшие обновления", "/failures"}:
            await self._show_update_failures(chat_id)
            return
        if command in {"❔ help", "/help"}:
            await self._send_dm_help(chat_id)
            return
        if command == "🏠 меню":
            self.pending_quick_action = None
            self.pending_quick_confirmation = None
            self.agent_memory_input_state = None
            self.agent_waiting_for_question = False
            self.agent_waiting_for_reaction_emoji = None
            await self._send_dm_menu(chat_id)
            return
        if self.pending_quick_action is not None:
            if command == "/cancel":
                self.pending_quick_action = None
                await self._quick_actions_menu(chat_id)
                return
            pending = self.pending_quick_action
            if len(text) > 3800:
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": "Слишком длинно: максимум 3800 символов. Пришли короткий текст или нажми «Отмена ввода».",
                    "reply_markup": {"inline_keyboard": [[{
                        "text": "Отмена ввода", "callback_data": "hist:quick_cancel",
                    }]]},
                })
                return
            action = str(pending["action"])
            argument = str(pending.get("argument") or "")
            command_text = (f".{action} {argument} {text}".strip()
                            if action in {"del", "spam"} else f".{action} {text}")
            description = {
                "type": "Секретарь постепенно напечатает этот текст в выбранном чате.",
                "flip": "Секретарь перевернёт этот текст и отправит результат.",
                "tiny": "Секретарь преобразует этот текст и отправит результат.",
                "del": f"Сообщение будет отправлено и удалено через {argument} сек.",
                "spam": f"Сообщение будет отправлено {argument} раза.",
            }[action]
            if action == "flip":
                preview = text.translate(FLIP_MAP)[::-1]
            elif action == "tiny":
                preview = text.translate(TINY_CYRILLIC_MAP).translate(TINY_MAP)
            else:
                preview = text
            await self._quick_action_preview(
                chat_id, command_text, preview, description,
                action=action, argument=argument,
            )
            return
        if self.agent_memory_input_state is not None:
            if command == "/cancel":
                self.agent_memory_input_state = None
                await self._render_control_panel(chat_id, "Ввод отменён. Ничего не сохранено.", [
                    [{"text": "🧠 Память агента", "callback_data": "agent:memory"}],
                ])
                return
            state = self.agent_memory_input_state
            if len(text) > 2000:
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": "Слишком длинно: максимум 2000 символов. Сократи текст или нажми «Отмена».",
                    "reply_markup": {"inline_keyboard": [[{"text": "Отмена", "callback_data": "agent:memory_cancel"}]]},
                })
                return
            if state["kind"] == "topic_key":
                self.agent_memory_input_state = {"kind": "note", "scope": "topic", "key": text[:100].strip()}
                await self._render_control_panel(chat_id,
                    f"Тема: {text[:100].strip()}\n\nТеперь введи одним сообщением сам факт или решение для памяти.", [
                        [{"text": "Отмена", "callback_data": "agent:memory_cancel"}],
                    ])
                return
            if state["kind"] == "interests":
                try:
                    interests = await asyncio.to_thread(AgentSessionStore.set_owner_interests, text)
                    self.agent_memory_input_state = None
                    await self._render_control_panel(chat_id,
                        f"Темы интереса сохранены: {interests or 'список очищен'}.", [
                            [{"text": "🧠 Память агента", "callback_data": "agent:memory"}],
                            [{"text": "🤖 Агент", "callback_data": "agent:menu"}],
                        ])
                except Exception as exc:
                    logger.warning("Secretary Agent interests update failed (%s)", type(exc).__name__)
                    await self._api("sendMessage", {"chat_id": chat_id,
                        "text": "Не удалось сохранить темы. Попробуй ещё раз или нажми «Отмена».",
                        "reply_markup": {"inline_keyboard": [[{"text": "Отмена", "callback_data": "agent:memory_cancel"}]]}})
                return
            if state["kind"] == "note":
                if not self.agent_memory_write_handler:
                    self.agent_memory_input_state = None
                    await self._api("sendMessage", {"chat_id": chat_id,
                        "text": "Запись долговременной памяти пока не подключена."})
                    return
                try:
                    result = await self.agent_memory_write_handler(state["scope"], state["key"], text)
                    self.agent_memory_input_state = None
                    await self._render_control_panel(chat_id,
                        f"Заметка сохранена в память (редакция {result['revision']}).", [
                            [{"text": "🧠 Память агента", "callback_data": "agent:memory"}],
                            [{"text": "🤖 Агент", "callback_data": "agent:menu"}],
                        ])
                except Exception as exc:
                    logger.warning("Secretary Agent memory write failed (%s)", type(exc).__name__)
                    await self._api("sendMessage", {"chat_id": chat_id,
                        "text": "Не удалось сохранить заметку. Попробуй ещё раз или нажми «Отмена».",
                        "reply_markup": {"inline_keyboard": [[{"text": "Отмена", "callback_data": "agent:memory_cancel"}]]}})
                return
        if command == "/agentremember":
            self.agent_waiting_for_question = False
            await self._save_agent_memory_command(chat_id, text)
            return
        if command == "/cancel" and self.agent_waiting_for_reaction_emoji is not None:
            self.agent_waiting_for_reaction_emoji = None
            await self._agent_reactions(chat_id)
            return
        if command == "/agentinterests":
            value = text.partition(" ")[2].strip()
            try:
                interests = await asyncio.to_thread(AgentSessionStore.set_owner_interests, value)
                message_text = (f"Темы интересов сохранены: {interests}" if interests
                                else "Список тем интересов очищен.")
            except Exception as exc:
                logger.warning("Secretary Agent interests update failed (%s)", type(exc).__name__)
                message_text = "Не удалось сохранить темы интересов."
            await self._api("sendMessage", {"chat_id": chat_id, "text": message_text})
            return
        if command in {"/agentask"}:
            question = text.partition(" ")[2].strip()
            if question:
                self.agent_waiting_for_question = False
                self.agent_question_scope_peer = None
                await self._run_agent_question(chat_id, question, int(message.get("message_id") or 0))
            else:
                await self._agent_menu(chat_id)
            return
        if self.agent_waiting_for_reaction_emoji is not None and not text.startswith("/"):
            feature = self.agent_waiting_for_reaction_emoji
            try:
                emojis = None if text.strip().casefold() == "сброс" else parse_reaction_emoji_list(text)
                await asyncio.to_thread(AgentSessionStore.set_reaction_emoji_pool, feature, emojis,
                                        self.owner_id, None)
            except ValueError as exc:
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"{exc}\nПопробуй ещё раз или нажми «Отмена».",
                    "reply_markup": {"inline_keyboard": [[{"text": "Отмена", "callback_data": "agent:reactions"}]]},
                })
                return
            except Exception as exc:
                self.agent_waiting_for_reaction_emoji = None
                logger.warning("Secretary Agent reaction emoji update failed (%s)", type(exc).__name__)
                await self._api("sendMessage", {"chat_id": chat_id, "text": "Не удалось сохранить список эмодзи."})
                return
            self.agent_waiting_for_reaction_emoji = None
            await self._agent_reactions(chat_id)
            return
        if self.agent_waiting_for_question and not text.startswith("/"):
            self.agent_waiting_for_question = False
            scope_peer_id = self.agent_question_scope_peer
            self.agent_question_scope_peer = None
            await self._run_agent_question(chat_id, text, int(message.get("message_id") or 0), scope_peer_id)
            return
        if command in {"/deleted", "🗑 удалённые сообщения"}:
            await self._show_history(chat_id, "deleted")
            return
        if command in {"/edited", "✏️ изменённые сообщения"}:
            await self._show_history(chat_id, "edited")
            return
        if command in {"/cancel", "🏠 меню"}:
            if command == "🏠 меню":
                await self._send_dm_menu(chat_id)
                return
            self.agent_waiting_for_question = False
            await self._db(lambda conn: conn.execute("DELETE FROM secretary_sessions WHERE owner_id=?", (self.owner_id,)))
            await self._render_control_panel(chat_id, "Выбор чата сброшен.", [
                [{"text": "💬 Выбрать чат", "callback_data": "hist:chats"}],
                [{"text": "🏠 Меню", "callback_data": "hist:menu"}],
            ])
            return
        if not text.startswith("."):
            return
        target = await self._get_session(self.owner_id)
        if not target:
            await self._show_chats(chat_id)
            return
        await self._execute(raw_text, target["business_connection_id"], int(target["chat_id"]),
                            source=None, operator_chat_id=chat_id)

    async def _handle_business_message(self, message: dict[str, Any]):
        connection_id = str(message.get("business_connection_id") or "")
        chat = message.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        sender = message.get("from") or {}
        sender_id = int(sender.get("id") or 0)
        if not connection_id or not chat_id or chat.get("type") != "private":
            return
        # Even with Bot-to-Bot mode enabled, automated actions only react to
        # messages from human participants, never to another bot's output.
        if sender.get("is_bot"):
            return

        # Keep the latest message body so Telegram's deletion update (which
        # contains only message IDs) can be resolved to its original content.
        # Messages removed by .mute are marked so they do not trigger a reply.
        mute_key = (connection_id, chat_id)
        mute_expiry = self.active_mutes.get(mute_key)
        muted_contact_message = sender_id != self.owner_id and bool(mute_expiry and mute_expiry > time.time())
        # Deletion is handled from the in-memory timer map so no Turso round-trip
        # sits in front of the fastest path.
        if sender_id != self.owner_id and mute_expiry:
            if mute_expiry > time.time():
                # Cache the suppression marker and persist it in the background;
                # the Telegram delete request does not wait for Turso.
                cache_key = (connection_id, chat_id, int(message.get("message_id") or 0))
                self.recent_snapshots[cache_key] = {"message": message, "ignore_delete": True,
                                                    "updated_at": time.time()}
                self.recent_snapshots.move_to_end(cache_key)
                while len(self.recent_snapshots) > 2000:
                    self.recent_snapshots.popitem(last=False)
                self._spawn_background(
                    self._save_message_snapshot_safely(message, ignore_delete=True),
                    name=f"mute-snapshot-{chat_id}-{message.get('message_id')}",
                )
                try:
                    await self._api("deleteBusinessMessages", {
                        "business_connection_id": connection_id, "message_ids": [int(message["message_id"])],
                    })
                except TelegramApiError as error:
                    logger.warning("Secretary mute delete failed chat_id=%s: %s", chat_id, error)
                return
            self.active_mutes.pop(mute_key, None)

        await self._save_message_snapshot(message, ignore_delete=muted_contact_message)

        asyncio.create_task(self._remember_chat_safely(connection_id, chat, message.get("date")))
        if sender_id == self.owner_id and not sender.get("is_bot"):
            text = str(message.get("text") or "").strip()
            mode_command = text.lower()
            if mode_command in AI_MODE_COMMANDS:
                mode = AI_MODE_COMMANDS[mode_command]
                await self._set_ai_mode(connection_id, chat_id, mode)
                try:
                    await self._delete_message(connection_id, chat_id, int(message["message_id"]))
                except TelegramApiError as error:
                    logger.warning("Secretary AI mode command could not be removed chat_id=%s code=%s: %s",
                                   chat_id, error.code, error)
                logger.info("Secretary AI mode changed chat_id=%s mode=%s", chat_id, mode or "off")
                return
            if text.startswith("."):
                await self._execute(text, connection_id, chat_id, source=message)
            return
        if sender.get("is_bot"):
            return
        mode = await self._get_ai_mode(connection_id, chat_id)
        if mode:
            if message.get("media_group_id"):
                await self._queue_ai_album_piece(connection_id, chat_id, message, mode)
            else:
                self._start_ai_reply(connection_id, chat_id, message, mode)

    async def _handle_group_message(self, message: dict[str, Any]):
        chat = message.get("chat") or {}
        chat_type = str(chat.get("type") or "")
        if chat_type not in {"group", "supergroup"}:
            return
        sender = message.get("from") or {}
        if sender.get("is_bot"):
            return
        chat_id = int(chat.get("id") or 0)
        sender_id = int(sender.get("id") or 0)
        if not chat_id:
            return

        mute_key = ("", chat_id)
        mute_expiry = self.active_mutes.get(mute_key)
        if sender_id and sender_id != self.owner_id and mute_expiry:
            if mute_expiry > time.time():
                try:
                    await self._api("deleteMessage", {
                        "chat_id": chat_id, "message_id": int(message["message_id"]),
                    })
                except TelegramApiError as error:
                    logger.warning("Secretary group mute delete failed chat_id=%s: %s", chat_id, error)
                return
            self.active_mutes.pop(mute_key, None)

        asyncio.create_task(self._remember_chat_safely("", chat, message.get("date")))
        if sender_id != self.owner_id:
            return
        text = str(message.get("text") or "")
        if text.startswith("."):
            await self._execute(text, "", chat_id, source=message)

    @staticmethod
    def _with_business(connection_id: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"business_connection_id": connection_id, **params} if connection_id else params

    async def _delete_message(self, connection_id: str, chat_id: int, message_id: int):
        if connection_id:
            await self._api("deleteBusinessMessages", {
                "business_connection_id": connection_id, "message_ids": [int(message_id)],
            })
        else:
            await self._api("deleteMessage", {"chat_id": int(chat_id), "message_id": int(message_id)})

    async def _send_message(self, connection_id: str, chat_id: int, text: str) -> int:
        sent = await self._api("sendMessage", self._with_business(connection_id, {
            "chat_id": int(chat_id), "text": text,
        }))
        return int(sent["message_id"])

    async def _edit_message(self, connection_id: str, chat_id: int, message_id: int, text: str):
        await self._api("editMessageText", self._with_business(connection_id, {
            "chat_id": int(chat_id), "message_id": int(message_id), "text": text,
        }))

    async def _handle_update(self, update: dict[str, Any]):
        if self.account_update_handler and await self.account_update_handler(update):
            return
        if update.get("business_connection"):
            connection = update["business_connection"]
            connection_id = str(connection.get("id") or "")
            rights = connection.get("rights") or {}
            logger.info(
                "Secretary business connection enabled=%s can_reply=%s can_delete_all_messages=%s",
                bool(connection.get("is_enabled")), bool(rights.get("can_reply")),
                bool(rights.get("can_delete_all_messages")),
            )
            if connection_id and not connection.get("is_enabled"):
                for key in [key for key in self.active_mutes if key[0] == connection_id]:
                    self.active_mutes.pop(key, None)
                await self._db(lambda conn: conn.execute(
                    "UPDATE secretary_jobs SET status='done' WHERE business_connection_id=? AND status='active'",
                    (connection_id,),
                ))
            return
        if update.get("business_message"):
            await self._handle_business_message(update["business_message"])
        elif update.get("edited_business_message"):
            await self._save_edited_message(int(update.get("update_id") or 0), update["edited_business_message"])
        elif update.get("deleted_business_messages"):
            deleted = update["deleted_business_messages"]
            connection_id = str(deleted.get("business_connection_id") or "")
            chat = deleted.get("chat") or {}
            chat_id = int(chat.get("id") or 0)
            public_lines = []
            for message_id in deleted.get("message_ids") or []:
                event = await self._consume_deleted_message(connection_id, chat, int(message_id))
                if not event:
                    continue
                old_message = json.loads(event.get("old_message_json") or "{}") or None
                removed_text = self._message_content(old_message).replace("\n", " ")
                public_lines.append(f"Зачем ты удалил сообщение «{removed_text[:220]}»?")
            if connection_id and chat_id and public_lines:
                notice = "\n".join(public_lines[:5])
                if len(public_lines) > 5:
                    notice += f"\n…и ещё {len(public_lines) - 5} удалённых сообщений."
                try:
                    await self._send_message(connection_id, chat_id, notice[:4000])
                except Exception:
                    logger.exception("Secretary could not post deletion notice in chat_id=%s", chat_id)
        elif update.get("message"):
            message = update["message"]
            if (message.get("chat") or {}).get("type") in {"group", "supergroup"}:
                await self._handle_group_message(message)
            else:
                await self._handle_dm(message)
        elif update.get("callback_query"):
            await self._callback(update)

    @staticmethod
    def _duration(raw: str) -> int | None:
        return parse_duration(raw)

    async def _edit_or_send(self, connection_id: str, chat_id: int, source: dict[str, Any] | None,
                            text: str, *, delete_source: bool = False) -> int | None:
        if source:
            message_id = int(source["message_id"])
            if delete_source:
                await self._delete_message(connection_id, chat_id, message_id)
                return None
            if connection_id:
                try:
                    await self._edit_message(connection_id, chat_id, message_id, text)
                    return message_id
                except TelegramApiError as error:
                    if error.code != 400 or "message_id_invalid" not in str(error).lower():
                        raise
                    # A duplicate/stale update can arrive after another
                    # polling process already edited or removed this command.
                    # Preserve the requested action by sending its replacement.
                    logger.warning("Secretary source message is no longer editable; sending replacement chat_id=%s message_id=%s",
                                   chat_id, message_id)
                    try:
                        await self._delete_message(connection_id, chat_id, message_id)
                    except TelegramApiError as delete_error:
                        if delete_error.code != 400 or "message_id_invalid" not in str(delete_error).lower():
                            raise
                    return await self._send_message(connection_id, chat_id, text)
            # Group messages belong to their sender: delete the command and
            # send the replacement from the secretary bot itself.
            await self._delete_message("", chat_id, message_id)
        return await self._send_message(connection_id, chat_id, text)

    async def _execute(self, command_text: str, connection_id: str, chat_id: int, *,
                       source: dict[str, Any] | None, operator_chat_id: int | None = None):
        if self.ccgram_enabled:
            return
        match = COMMAND_RE.match(command_text)
        if not match:
            return
        command = match.group(1).lower()
        args = (match.group(2) or "").strip()
        if command == "type":
            type_match = re.match(r"^\.type(?:\s([\s\S]*))?$", command_text, re.IGNORECASE)
            args = (type_match.group(1) or "") if type_match else args
        now = time.time()
        mute_key = (connection_id, chat_id)

        async def feedback(text: str):
            if source:
                await self._edit_or_send(connection_id, chat_id, source, text)
            elif operator_chat_id:
                await self._command_feedback(operator_chat_id, chat_id, text)

        try:
            if command == "mute":
                expires = now + 60
                self.active_mutes[mute_key] = expires
                if source:
                    await self._edit_or_send(connection_id, chat_id, source, "Тише зайка")
                await self._create_job("mute", connection_id, chat_id, next_at=expires, expires_at=expires)
                if operator_chat_id:
                    await feedback("Режим mute включён на 1 минуту. Собеседнику ничего не отправлено.")
                return

            if command == "unmute":
                self.active_mutes.pop(mute_key, None)
                if source:
                    await self._edit_or_send(connection_id, chat_id, source, "Можно говорить 🙂")
                await self._db(lambda conn: conn.execute(
                    "UPDATE secretary_jobs SET status='done' WHERE kind='mute' AND business_connection_id=? AND chat_id=? AND status='active'",
                    (connection_id, chat_id),
                ))
                if operator_chat_id:
                    await feedback("Режим mute выключен. Собеседнику ничего не отправлено.")
                return

            if command == "typing":
                if args.lower() in {"stop", "off", "0"}:
                    if source:
                        await self._edit_or_send(connection_id, chat_id, source, "Печать остановлена")
                    await self._db(lambda conn: conn.execute(
                        "UPDATE secretary_jobs SET status='done' WHERE kind='typing' AND business_connection_id=? AND chat_id=? AND status='active'",
                        (connection_id, chat_id),
                    ))
                    if operator_chat_id:
                        await feedback("Индикатор печати остановлен. Собеседнику текст не отправлен.")
                    return
                duration = self._duration(args) if args else None
                if not duration:
                    await feedback("Формат: .typing 30min")
                    return
                expires = now + duration
                if source:
                    await self._edit_or_send(connection_id, chat_id, source, "ща чо расскажу вам")
                await self._api("sendChatAction", self._with_business(connection_id, {
                    "chat_id": chat_id, "action": "typing",
                }))
                await self._create_job("typing", connection_id, chat_id, next_at=now + 4, expires_at=expires)
                if operator_chat_id:
                    await feedback(f"Индикатор печати включён на {args}. Собеседнику текст не отправлен.")
                return

            if command in {"type", "del", "flip", "tiny"} and not args:
                await feedback(f"Формат: .{command} текст")
                return

            if command == "type":
                text = args
                first = (_graphemes(text) or [""])[0]
                message_id = await self._edit_or_send(connection_id, chat_id, source, first)
                if len(first) < len(text) and message_id:
                    await self._create_job("type", connection_id, chat_id, message_id=message_id,
                        payload={"text": text, "cursor": 1, "segment_start": 0, "unit_version": 1},
                        next_at=now + TYPE_CHARACTER_INTERVAL)
                if operator_chat_id:
                    await feedback("Текст передан в выбранный чат.")
                return

            if command == "del":
                delete_match = re.match(r"^(?:(\d+)\s+)?([\s\S]+)$", args)
                seconds = int(delete_match.group(1) or 100) if delete_match else 100
                text = (delete_match.group(2) if delete_match else args).strip()[:4096]
                if not text:
                    await feedback("Формат: .del 100 текст")
                    return
                message_id = await self._edit_or_send(connection_id, chat_id, source, text)
                if message_id:
                    await self._create_job("delete", connection_id, chat_id, message_id=message_id,
                        next_at=now + max(1, seconds), expires_at=now + max(1, seconds))
                return

            if command == "spam":
                spam_match = re.match(r"^(\d+)\s+([\s\S]+)$", args)
                if not spam_match:
                    await feedback("Формат: .spam 5 текст")
                    return
                count, text = int(spam_match.group(1)), spam_match.group(2).strip()[:4096]
                if count < 1 or not text:
                    await feedback("Формат: .spam 5 текст")
                    return
                if source:
                    await self._edit_or_send(connection_id, chat_id, source, "", delete_source=True)
                await self._create_job("spam", connection_id, chat_id,
                    payload={"text": text, "remaining": count}, next_at=now)
                if operator_chat_id:
                    await feedback(f"Запущена отправка: {count} раз(а).")
                return

            if command == "hack":
                stages = ["Подключаюсь к серверу…", "Проверяю уровень доступа…", "Загружаю мемы…"]
                message_id = await self._edit_or_send(connection_id, chat_id, source, stages[0])
                if message_id:
                    await self._create_job("hack", connection_id, chat_id, message_id=message_id,
                        payload={"stages": stages, "index": 1}, next_at=now + 0.45)
                if operator_chat_id:
                    await feedback("Сценка запущена в выбранном чате.")
                return

            if command == "flip":
                result = args.translate(FLIP_MAP)[::-1]
                await self._edit_or_send(connection_id, chat_id, source, result[:4096])
                if operator_chat_id:
                    await feedback("Преобразованный текст отправлен.")
                return

            if command == "tiny":
                tiny_text = args.translate(TINY_CYRILLIC_MAP).translate(TINY_MAP)
                await self._edit_or_send(connection_id, chat_id, source, tiny_text[:4096])
                if operator_chat_id:
                    await feedback("Преобразованный текст отправлен.")
                return
        except TelegramApiError as error:
            logger.warning("Secretary action failed command=%s chat_id=%s code=%s: %s", command, chat_id, error.code, error)
            if operator_chat_id:
                with suppress(Exception):
                    await feedback(f"Не получилось выполнить .{command}: {error}")
            if source and error.code in {400, 403}:
                # Do not expose technical details in the target chat; the failed
                # API request itself leaves the original command available.
                pass
        except Exception:
            logger.exception("Secretary action failed command=%s chat_id=%s", command, chat_id)
            if operator_chat_id:
                with suppress(Exception):
                    await feedback(f"Ошибка при выполнении .{command}; подробности сохранены в логах.")

    async def _run_job(self, job: dict[str, Any]):
        job_id = job["id"]
        kind = job["kind"]
        if self.ccgram_enabled and kind in {"mute", "typing", "spam"}:
            await self._finish_job(job_id)
            return
        connection_id = job["business_connection_id"]
        chat_id = int(job["chat_id"])
        message_id = int(job["message_id"] or 0)
        payload = json.loads(job.get("payload") or "{}")
        try:
            if kind == "mute":
                key = (connection_id, chat_id)
                if float(job.get("expires_at") or 0) <= time.time():
                    self.active_mutes.pop(key, None)
                    await self._finish_job(job_id)
                else:
                    await self._update_job(job_id, next_at=float(job["expires_at"]))
                return

            if kind == "typing":
                expires = float(job.get("expires_at") or 0)
                if expires <= time.time():
                    await self._finish_job(job_id)
                    return
                await self._api("sendChatAction", self._with_business(connection_id, {
                    "chat_id": chat_id, "action": "typing",
                }))
                await self._update_job(job_id, next_at=min(time.time() + 4, expires))
                return

            if kind == "delete":
                if float(job.get("expires_at") or 0) <= time.time():
                    await self._delete_message(connection_id, chat_id, message_id)
                    await self._finish_job(job_id)
                return

            if kind == "spam":
                remaining = int(payload.get("remaining") or 0)
                if remaining <= 0:
                    await self._finish_job(job_id)
                    return
                await self._send_message(connection_id, chat_id, str(payload.get("text") or "")[:4096])
                remaining -= 1
                if remaining <= 0:
                    await self._finish_job(job_id)
                else:
                    payload["remaining"] = remaining
                    await self._update_job(job_id, payload=payload, next_at=time.time() + 1.05)
                return

            if kind == "type":
                text = str(payload.get("text") or "")
                units = _graphemes(text)
                cursor = int(payload.get("cursor") or 0)
                segment_start = int(payload.get("segment_start") or 0)
                if int(payload.get("unit_version") or 0) != 1:
                    # Older queued jobs stored Python code-point offsets.
                    def to_unit_offset(codepoint_offset: int) -> int:
                        consumed = 0
                        for unit_index, unit in enumerate(units):
                            if consumed + len(unit) > codepoint_offset:
                                return unit_index
                            consumed += len(unit)
                        return len(units)
                    cursor = to_unit_offset(cursor)
                    segment_start = to_unit_offset(segment_start)
                    payload["unit_version"] = 1
                if cursor >= len(units):
                    await self._finish_job(job_id)
                    return

                current_segment = "".join(units[segment_start:cursor])
                next_text = "".join(units[cursor:cursor + TYPE_GRAPHEMES_PER_UPDATE])
                if _telegram_text_units(current_segment) + _telegram_text_units(next_text) > TELEGRAM_TEXT_LIMIT:
                    # Telegram limits each message to 4096 characters. Continue
                    # longer input in another message while preserving the type effect.
                    message_id = await self._send_message(connection_id, chat_id, next_text)
                    segment_start = cursor
                else:
                    try:
                        await self._edit_message(
                            connection_id, chat_id, message_id, current_segment + next_text
                        )
                    except TelegramApiError as error:
                        # If Telegram applied an edit but its response was lost,
                        # retrying the same step returns this 400. Treat it as an
                        # acknowledgement so the persisted cursor can move forward.
                        if error.code != 400 or "message is not modified" not in str(error).lower():
                            raise
                cursor += len(next_text)
                if cursor >= len(units):
                    await self._finish_job(job_id)
                else:
                    payload["cursor"] = cursor
                    payload["segment_start"] = segment_start
                    payload.pop("retry_attempts", None)
                    await self._update_job(job_id, payload=payload,
                                           next_at=time.time() + TYPE_CHARACTER_INTERVAL,
                                           message_id=message_id)
                return

            if kind == "hack":
                stages = payload.get("stages") or []
                index = int(payload.get("index") or 0)
                if index >= len(stages):
                    await self._edit_message(connection_id, chat_id, message_id,
                                             "Взлом завершён: доступ к мемам получен 😎")
                    await self._finish_job(job_id)
                else:
                    await self._edit_message(connection_id, chat_id, message_id, str(stages[index]))
                    payload["index"] = index + 1
                    await self._update_job(job_id, payload=payload, next_at=time.time() + 0.45)
        except TelegramApiError as error:
            attempts = int(payload.get("retry_attempts") or 0) + 1
            payload["retry_attempts"] = attempts
            if attempts >= 5:
                logger.error("Secretary scheduled action exhausted retries kind=%s chat_id=%s code=%s",
                             kind, chat_id, error.code)
                if kind == "mute":
                    self.active_mutes.pop((connection_id, chat_id), None)
                await self._finish_job(job_id)
                return
            if error.retry_after:
                await self._update_job(job_id, payload=payload,
                                       next_at=time.time() + min(3600, int(error.retry_after) + 1))
                return
            if kind == "type" and isinstance(error.code, int) and error.code >= 500:
                await self._update_job(job_id, payload=payload,
                                       next_at=time.time() + min(30, 2 ** min(attempts, 5)))
                logger.warning("Retrying .type after Telegram server error chat_id=%s code=%s attempt=%s",
                               chat_id, error.code, attempts)
                return
            logger.warning("Secretary scheduled action failed kind=%s chat_id=%s: %s", kind, chat_id, error)
            if kind == "mute":
                self.active_mutes.pop((connection_id, chat_id), None)
            await self._finish_job(job_id)
        except Exception:
            logger.exception("Secretary scheduled action failed kind=%s chat_id=%s", kind, chat_id)
            attempts = int(payload.get("retry_attempts") or 0) + 1
            if attempts >= 5:
                logger.error("Secretary scheduled action exhausted unexpected retries kind=%s chat_id=%s",
                             kind, chat_id)
                await self._finish_job(job_id)
            else:
                payload["retry_attempts"] = attempts
                await self._update_job(job_id, payload=payload,
                                       next_at=time.time() + min(15 * 60, 10 * (2 ** (attempts - 1))))

    async def _scheduler(self):
        while True:
            try:
                self.scheduler_wakeup.clear()
                now = time.time()
                schedule = await self._db(lambda conn: conn.execute(
                    """WITH next_job AS (
                         SELECT MIN(next_at) AS next_due FROM secretary_jobs WHERE status='active'
                       ), due_jobs AS (
                         SELECT * FROM secretary_jobs WHERE status='active' AND next_at<=?
                         ORDER BY next_at LIMIT 20
                       )
                       SELECT next_job.next_due, due_jobs.*
                       FROM next_job LEFT JOIN due_jobs ON 1=1
                       ORDER BY due_jobs.next_at""",
                    (now,),
                ).fetchall())
                next_due = schedule[0]["next_due"] if schedule else None
                # Job creation and rescheduling wake this worker immediately;
                # idle databases need only a five-minute safety poll.
                delay = 300 if next_due is None else max(0, min(300, float(next_due) - time.time()))
                if delay > 0:
                    try:
                        await asyncio.wait_for(self.scheduler_wakeup.wait(), timeout=delay)
                        continue
                    except asyncio.TimeoutError:
                        pass
                due = [_row_to_dict(row) for row in schedule if row["id"] is not None]
                for job in due:
                    await self._run_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Secretary scheduler iteration failed")
                await asyncio.sleep(10)
            # Timed actions schedule their own next_at. A fixed one-second sleep
            # here made every .type character wait an extra second.

    async def _poll(self, offset: int | None):
        info = await self._api("getWebhookInfo")
        if info and info.get("url"):
            raise RuntimeError("Secretary bot has a webhook configured; remove it in Telegram before enabling polling.")
        mini_app_url = self._mini_app_url()
        if mini_app_url:
            try:
                await self._api("setChatMenuButton", {
                    "chat_id": int(self.owner_id),
                    "menu_button": {"type": "web_app", "text": "Панель", "web_app": {"url": mini_app_url}},
                })
            except TelegramApiError as error:
                logger.warning("Secretary Mini App menu button setup failed: %s", error)
        else:
            logger.info("Secretary Mini App menu button is not configured; set SECRETARY_MINI_APP_URL on Render")
        for method, data in [
            ("setMyCommands", {"commands": [
                {"command": "start", "description": "Открыть секретаря"},
                {"command": "ccgram", "description": "Где выполнять команды чатов"},
                {"command": "agent", "description": "Secretary Agent"},
                *([
                    {"command": "pair_device", "description": "Привязать c.c.gram"},
                    {"command": "unpair_devices", "description": "Отключить устройства"},
                    {"command": "telethonaccounts", "description": "Аккаунты Secretary"},
                    {"command": "telethonpoc", "description": "Подключить Telegram или открыть группы"},
                    {"command": "telethonpocstop", "description": "Остановить мониторинг"},
                ] if self.account_update_handler else []),
                {"command": "agentremember", "description": "Сохранить заметку в памяти агента"},
                {"command": "agentinterests", "description": "Настроить интересы агента"},
                {"command": "chats", "description": "Выбрать чат"},
                {"command": "deleted", "description": "Архив удалённых по авторам"},
                {"command": "edited", "description": "Архив изменений по авторам"},
                {"command": "failures", "description": "Очередь отказавших обновлений"},
                {"command": "help", "description": "Помощь"},
                {"command": "cancel", "description": "Сбросить выбранный чат"},
            ]}),
            ("setMyDescription", {"description": "Личный секретарь для быстрых команд в выбранных Telegram-чатах."}),
            ("setMyShortDescription", {"short_description": "Личный Telegram-секретарь"}),
        ]:
            try:
                await self._api(method, data)
            except TelegramApiError as error:
                logger.warning("Secretary bot profile setup failed method=%s: %s", method, error)
        if self.scheduler_task is None or self.scheduler_task.done():
            self.scheduler_task = asyncio.create_task(self._scheduler(), name="secretary-scheduler")
        if not self._agent_preflight_message() and (self.agent_task_worker is None or self.agent_task_worker.done()):
            self.agent_task_worker = asyncio.create_task(
                self._agent_task_worker_loop(), name="secretary-agent-task-worker",
            )
        while True:
            try:
                if time.time() - self.last_history_cleanup >= 24 * 60 * 60:
                    await self._prune_history()
                params: dict[str, Any] = {"timeout": 45, "allowed_updates": [
                    "message", "callback_query", "business_connection", "business_message", "edited_business_message",
                    "deleted_business_messages",
                ]}
                if offset is not None:
                    params["offset"] = offset
                updates = await self._api("getUpdates", params, timeout=60)
                for update in updates or []:
                    update_id = int(update.get("update_id", 0))
                    success = False
                    try:
                        await self._handle_update(update)
                        success = True
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        logger.exception("Secretary update handler failed update_id=%s", update_id)
                        attempts = await self._record_update_failure(update, error)
                        if attempts < 3:
                            # Preserve offset so Telegram delivers this update again.
                            await asyncio.sleep(min(2 * attempts, 5))
                            break
                        await self._db(lambda conn: conn.execute(
                            "UPDATE secretary_update_failures SET dead_letter=1 WHERE update_id=?",
                            (update_id,),
                        ))
                        logger.error("Secretary update moved to durable failure queue update_id=%s attempts=%s",
                                     update_id, attempts)
                    await self._save_offset(update_id, success=success)
                    offset = update_id + 1
            except asyncio.CancelledError:
                raise
            except TelegramApiError as error:
                if error.retry_after:
                    await asyncio.sleep(int(error.retry_after) + 1)
                elif error.code == 409:
                    logger.error(
                        "Secretary polling stopped: another process is using getUpdates for this bot token; "
                        "keep one Render instance and stop any local/duplicate deployment"
                    )
                    raise SecretaryPollingConflict from error
                else:
                    logger.error("Secretary polling failed code=%s: %s", error.code, error)
                    await asyncio.sleep(5)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.warning("Secretary polling network error; retrying")
                await asyncio.sleep(3)
            except Exception:
                logger.exception("Secretary polling loop failed")
                await asyncio.sleep(5)

    async def run(self):
        if not self.token:
            return
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=20, ttl_dns_cache=300),
            headers={"User-Agent": "UtilBot-Secretary/1.0"},
        )
        try:
            self.agent_emergency_stopped = await asyncio.to_thread(AgentSessionStore.emergency_stopped)
            _, offset = await self._load_startup_state()
            while True:
                try:
                    me = await self._api("getMe")
                    self.public_bot_username = me.get("username") or ""
                    logger.info("Secretary bot started username=@%s owner_id=%s", me.get("username"), self.owner_id)
                    await self._poll(offset)
                except asyncio.CancelledError:
                    raise
                except SecretaryPollingConflict:
                    # Retrying would make duplicate pollers alternately evict
                    # each other and cause repeated command failures.
                    return
                except RuntimeError as error:
                    if "webhook configured" in str(error):
                        logger.error("Secretary bot cannot start polling: %s", error)
                        return
                    logger.exception("Secretary bot startup failed; retrying")
                    await asyncio.sleep(10)
                except Exception:
                    logger.exception("Secretary bot polling stopped unexpectedly; retrying")
                    await asyncio.sleep(5)
        finally:
            if self.scheduler_task:
                self.scheduler_task.cancel()
                try:
                    await self.scheduler_task
                except asyncio.CancelledError:
                    pass
            if self.agent_task_worker:
                self.agent_task_worker.cancel()
                try:
                    await self.agent_task_worker
                except asyncio.CancelledError:
                    pass
            await self.session.close()
            self.session = None
