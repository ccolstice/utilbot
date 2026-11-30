from __future__ import annotations

import asyncio
import io
import logging
from datetime import timezone
from typing import Any

import qrcode
from aiogram import Bot
from aiogram.types import BufferedInputFile
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import MemorySession

from src.config import Settings

logger = logging.getLogger(__name__)


class TelethonReadonlyPoc:
    """Owner-only, read-only Telegram account inspection for a Render PoC.

    The authorization key lives only in Telethon's MemorySession. It is never
    serialized to disk, the UtilBot database, or logs.
    """

    LOGIN_TIMEOUT_SECONDS = 300
    QR_REFRESH_SECONDS = 20
    MESSAGE_WAIT_SECONDS = 120

    def __init__(self, settings: Settings):
        self._settings = settings
        self._client: TelegramClient | None = None
        self._login_task: asyncio.Task | None = None
        self._qr_message_id: int | None = None
        self._dialogs: dict[int, Any] = {}
        self._operation_lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self._settings.telethon_readonly_poc_enabled

    def _client_or_create(self) -> TelegramClient:
        if self._client is None:
            self._client = TelegramClient(
                MemorySession(),
                self._settings.telethon_api_id,
                self._settings.telethon_api_hash,
                system_version="UtilBot Render PoC",
                device_model="UtilBot read-only PoC",
                app_version="0.1",
            )
        return self._client

    async def authorized(self) -> bool:
        if not self.enabled:
            return False
        client = self._client_or_create()
        if not client.is_connected():
            await client.connect()
        return await client.is_user_authorized()

    async def start_login(self, bot: Bot, chat_id: int) -> str:
        """Begin a short-lived QR flow; returns a user-safe status string."""
        async with self._operation_lock:
            if not self.enabled:
                return "PoC отключён. Включи TELETHON_READONLY_POC_ENABLED в Render Environment."
            client = self._client_or_create()
            if not client.is_connected():
                await client.connect()
            if await client.is_user_authorized():
                return "already_authorized"
            if self._login_task and not self._login_task.done():
                return "QR-вход уже запущен. Открой последнее QR-сообщение в этом чате."
            self._login_task = asyncio.create_task(self._run_qr_login(bot, chat_id))
            return "QR-вход запускается. Сейчас пришлю код для сканирования."

    async def _send_qr(self, bot: Bot, chat_id: int, url: str) -> int:
        image = qrcode.make(url)
        stream = io.BytesIO()
        image.save(stream, format="PNG")
        sent = await bot.send_photo(
            chat_id,
            BufferedInputFile(stream.getvalue(), filename="telegram-login-qr.png"),
            caption=(
                "QR для входа в ваш Telegram-аккаунт. Сканируй только в официальном Telegram "
                "на своём устройстве. QR даёт доступ к аккаунту: не пересылай его. "
                "Код удалится после входа или через 5 минут."
            ),
        )
        return sent.message_id

    async def _delete_qr(self, bot: Bot, chat_id: int) -> None:
        if self._qr_message_id is None:
            return
        message_id = self._qr_message_id
        self._qr_message_id = None
        try:
            await bot.delete_message(chat_id, message_id)
        except Exception as exc:
            logger.info("Telethon PoC QR cleanup failed (%s)", type(exc).__name__)

    async def _run_qr_login(self, bot: Bot, chat_id: int) -> None:
        client = self._client_or_create()
        deadline = asyncio.get_running_loop().time() + self.LOGIN_TIMEOUT_SECONDS
        try:
            qr = await client.qr_login()
            while asyncio.get_running_loop().time() < deadline:
                self._qr_message_id = await self._send_qr(bot, chat_id, qr.url)
                try:
                    user = await qr.wait(timeout=self.QR_REFRESH_SECONDS)
                    await self._delete_qr(bot, chat_id)
                    label = " ".join(part for part in (user.first_name, user.last_name) if part)
                    await bot.send_message(
                        chat_id,
                        f"✅ Telegram-аккаунт авторизован{': ' + label if label else ''}.\n"
                        "Сессия хранится только в памяти Render и пропадёт при перезапуске.\n"
                        "Теперь отправь /telethonpoc, чтобы выбрать группу.",
                    )
                    return
                except asyncio.TimeoutError:
                    await self._delete_qr(bot, chat_id)
                    qr = await qr.recreate()
                except SessionPasswordNeededError:
                    await self._delete_qr(bot, chat_id)
                    await bot.send_message(
                        chat_id,
                        "Telegram запросил пароль двухэтапной проверки. Я не принимаю пароли в чате; "
                        "PoC остановлен без сохранения сессии.",
                    )
                    return
            await self._delete_qr(bot, chat_id)
            await bot.send_message(chat_id, "⌛ QR-вход истёк. Отправь /telethonpoc, чтобы начать заново.")
        except asyncio.CancelledError:
            await self._delete_qr(bot, chat_id)
            raise
        except Exception as exc:
            await self._delete_qr(bot, chat_id)
            logger.warning("Telethon PoC QR login failed (%s)", type(exc).__name__)
            await bot.send_message(
                chat_id,
                f"❌ Не удалось войти ({type(exc).__name__}). Повтори /telethonpoc; подробности без секретов в Render Logs.",
            )
        finally:
            self._login_task = None

    async def list_groups(self) -> list[tuple[int, str]]:
        client = self._client_or_create()
        if not client.is_connected():
            await client.connect()
        if not await client.is_user_authorized():
            return []
        dialogs = await client.get_dialogs(limit=200)
        self._dialogs.clear()
        groups: list[tuple[int, str]] = []
        for dialog in dialogs:
            entity = dialog.entity
            # Exclude one-to-one chats and broadcast channels; list actual groups only.
            if not dialog.is_group:
                continue
            marked_id = int(dialog.id)
            self._dialogs[marked_id] = entity
            title = (dialog.name or f"Группа {marked_id}").strip()
            groups.append((marked_id, title[:48]))
        return groups[:30]

    async def recent_messages(self, group_id: int) -> tuple[str, list[dict[str, Any]]]:
        client = self._client_or_create()
        if not client.is_connected():
            await client.connect()
        entity = self._dialogs.get(group_id)
        if entity is None:
            raise ValueError("Список групп устарел. Открой /telethonpoc ещё раз.")
        messages = await client.get_messages(entity, limit=10)
        result: list[dict[str, Any]] = []
        for message in reversed(messages):
            text = (message.message or "[сообщение без текста]").strip()
            date = message.date
            if date and date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            result.append({
                "sender_id": message.sender_id,
                "date": date.strftime("%d.%m %H:%M UTC") if date else "время неизвестно",
                "text": text[:450],
            })
        return str(getattr(entity, "title", "Группа")), result

    async def wait_for_one_message(self, group_id: int) -> dict[str, Any] | None:
        client = self._client_or_create()
        async with self._operation_lock:
            if not client.is_connected():
                await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Сессия закончилась. Отправь /telethonpoc для нового QR-входа.")
            entity = self._dialogs.get(group_id)
            if entity is None:
                raise ValueError("Список групп устарел. Открой /telethonpoc ещё раз.")

            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

            async def capture(event: events.NewMessage.Event) -> None:
                if not future.done():
                    message = event.message
                    future.set_result({
                        "sender_id": message.sender_id,
                        "date": message.date.strftime("%d.%m %H:%M UTC") if message.date else "время неизвестно",
                        "text": (message.message or "[сообщение без текста]").strip()[:1500],
                    })

            client.add_event_handler(capture, events.NewMessage(chats=entity))
            try:
                try:
                    captured = await asyncio.wait_for(future, timeout=self.MESSAGE_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    captured = None
                # The final stage proves the authorized client can reconnect after listening.
                await client.disconnect()
                await client.connect()
                me = await client.get_me()
                if me is None:
                    raise RuntimeError("Не удалось восстановить авторизованное соединение.")
                if captured is not None:
                    captured["reconnected"] = True
                return captured
            finally:
                client.remove_event_handler(capture)
                if not future.done():
                    future.cancel()

    async def close(self) -> None:
        login_task = self._login_task
        if login_task and not login_task.done():
            login_task.cancel()
            try:
                await login_task
            except asyncio.CancelledError:
                pass
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception as exc:
                logger.info("Telethon PoC disconnect failed (%s)", type(exc).__name__)
            self._client = None
        self._dialogs.clear()
