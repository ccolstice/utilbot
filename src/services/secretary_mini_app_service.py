from __future__ import annotations

import hashlib
import hmac
import json
import time
import asyncio
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web

from src.config import Settings
from src.services.agent.archive_store import AgentArchiveStore
from src.services.agent.reaction_emoji import parse_reaction_emoji_list
from src.services.agent.session_store import AgentSessionStore

SECRETARY_MINI_APP_DIR = Path(__file__).resolve().parents[2] / "secretary_miniapp"
BUSINESS_MODES = {
    None: "Выключен", "bydlo": "Быдло", "troll": "Тролль",
    "office": "Офис", "reshala": "Решала",
}


class SecretaryMiniAppService:
    """Owner-only Telegram Mini App for Business chats and Secretary Agent groups."""

    def __init__(self, settings: Settings, secretary, agent):
        self.settings = settings
        self.secretary = secretary
        self.agent = agent

    def register(self, app: web.Application) -> None:
        app.router.add_get("/secretary", self.redirect_to_app)
        app.router.add_get("/secretary/", self.serve_index)
        app.router.add_static("/secretary/", str(SECRETARY_MINI_APP_DIR), show_index=False)
        app.router.add_get("/api/secretary/state", self.get_state)
        app.router.add_get("/api/secretary/reaction-candidates", self.reaction_candidates)
        app.router.add_post("/api/secretary/business/{chat_id:\\d+}", self.set_business_mode)
        app.router.add_post("/api/secretary/groups/{chat_id:\\d+}", self.set_group_feature)
        app.router.add_post("/api/secretary/reactions", self.set_reactions)

    async def redirect_to_app(self, _: web.Request) -> web.Response:
        raise web.HTTPFound("/secretary/")

    async def serve_index(self, _: web.Request) -> web.Response:
        return web.FileResponse(SECRETARY_MINI_APP_DIR / "index.html",
                                headers={"Cache-Control": "no-cache"})

    def _authenticate(self, request: web.Request) -> int:
        raw = request.headers.get("X-Telegram-Init-Data", "")
        if not raw or len(raw) > 8192:
            raise web.HTTPUnauthorized(text="Открой Mini App из Telegram-бота секретаря.")
        try:
            values = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=True))
            received_hash = values.pop("hash")
            auth_date = int(values["auth_date"])
            user = json.loads(values["user"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            raise web.HTTPUnauthorized(text="Не удалось проверить вход через Telegram.")
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret_key = hmac.new(b"WebAppData", self.settings.secretary_bot_token.encode(), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            raise web.HTTPUnauthorized(text="Подпись Telegram не прошла проверку.")
        now = int(time.time())
        if auth_date > now + 30 or now - auth_date > 86400:
            raise web.HTTPUnauthorized(text="Сеанс устарел. Закрой и заново открой Mini App.")
        try:
            user_id = int(user["id"])
        except (KeyError, TypeError, ValueError):
            raise web.HTTPUnauthorized(text="Telegram не передал данные пользователя.")
        if user_id != int(self.settings.secretary_owner_user_id):
            raise web.HTTPForbidden(text="Эта панель доступна только владельцу секретаря.")
        return user_id

    @staticmethod
    def _no_store(payload: dict) -> web.Response:
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def get_state(self, request: web.Request) -> web.Response:
        owner_id = self._authenticate(request)
        business = await self.secretary.miniapp_business_chats()
        groups = await asyncio.to_thread(AgentSessionStore.selected_group_settings, owner_id)
        reactions = await asyncio.to_thread(AgentSessionStore.reaction_preferences, owner_id)
        archive = await asyncio.to_thread(AgentArchiveStore.get_config, owner_id)
        return self._no_store({
            "business_chats": [
                {"chat_id": int(row["chat_id"]), "connection_id": row["business_connection_id"],
                 "title": row.get("title") or " ".join(filter(None, [row.get("first_name"), row.get("last_name")])) or "Личный чат",
                 "username": row.get("username"), "mode": row.get("mode")}
                for row in business
            ],
            "groups": groups,
            "reactions": {key: (list(value) if isinstance(value, tuple) else value)
                          for key, value in reactions.items()},
            "agent": {"enabled": bool(self.agent.enabled),
                      "analysis_enabled": bool(self.settings.agent_enabled),
                      "emergency_stop": await asyncio.to_thread(AgentSessionStore.emergency_stopped),
                      "reactions_allowed": bool(self.settings.agent_allow_reactions),
                      "archive_configured": bool(archive)},
        })

    async def set_business_mode(self, request: web.Request) -> web.Response:
        self._authenticate(request)
        body = await self._json_body(request)
        mode = body.get("mode")
        mode = str(mode) if mode is not None else None
        if mode not in BUSINESS_MODES:
            raise web.HTTPBadRequest(text="Выбери один из предложенных режимов.")
        try:
            await self.secretary.miniapp_set_business_mode(
                str(body.get("connection_id") or ""), int(request.match_info["chat_id"]), mode,
            )
        except PermissionError as exc:
            raise web.HTTPForbidden(text=str(exc))
        return self._no_store({"ok": True, "mode": mode, "label": BUSINESS_MODES[mode]})

    async def set_group_feature(self, request: web.Request) -> web.Response:
        owner_id = self._authenticate(request)
        body = await self._json_body(request)
        try:
            chat_id = int(request.match_info["chat_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректная группа.")
        rows = await __import__("asyncio").to_thread(AgentSessionStore.selected_group_settings, owner_id)
        group = next((item for item in rows if item["chat_id"] == chat_id), None)
        if not group:
            raise web.HTTPForbidden(text="Группа не выбрана в Secretary Agent.")
        action, value = body.get("action"), body.get("value")
        try:
            if action == "monitor" and isinstance(value, bool):
                if bool(group["monitor_enabled"]) != value:
                    result = await self.secretary.agent_monitor_toggle_handler(chat_id)
                    if result is False:
                        raise RuntimeError("Не удалось изменить мониторинг группы.")
            elif action == "archive_mode" and value in {"none", "important", "all"}:
                await self.secretary.agent_archive_mode_set_handler(chat_id, value)
            elif action in {"analysis", "memory"} and isinstance(value, bool):
                current = bool(group["auto_analysis"] if action == "analysis" else group["auto_memory"])
                if current != value:
                    await self.secretary.agent_group_action_toggle_handler(chat_id, action)
            else:
                raise web.HTTPBadRequest(text="Неизвестная настройка группы.")
        except web.HTTPException:
            raise
        except Exception as exc:
            raise web.HTTPBadRequest(text=str(exc)[:300])
        return self._no_store({"ok": True})

    async def set_reactions(self, request: web.Request) -> web.Response:
        owner_id = self._authenticate(request)
        body = await self._json_body(request)
        feature = body.get("feature")
        try:
            if feature in {"owner", "target"} and isinstance(body.get("enabled"), bool):
                if body["enabled"] and (not self.settings.agent_allow_reactions or not self.settings.agent_enabled):
                    raise ValueError("В Render выключены AGENT_ENABLED или AGENT_ALLOW_REACTIONS.")
                await asyncio.to_thread(
                    AgentSessionStore.set_reaction_feature, owner_id, feature, body["enabled"],
                )
                self.secretary.agent_reaction_preferences_changed_handler()
            elif feature in {"owner", "target"} and isinstance(body.get("emojis"), str):
                emojis = parse_reaction_emoji_list(body["emojis"])
                await asyncio.to_thread(
                    AgentSessionStore.set_reaction_emoji_pool, feature, emojis,
                )
                self.secretary.agent_reaction_preferences_changed_handler()
            elif feature == "target_user":
                target_id = int(body.get("user_id") or 0)
                is_recent = await asyncio.to_thread(
                    AgentSessionStore.is_recent_reaction_sender, owner_id, target_id,
                )
                if not is_recent:
                    raise ValueError("Выбери пользователя из недавних участников группы.")
                display_name = str(body.get("display_name") or target_id)[:80]
                await asyncio.to_thread(
                    AgentSessionStore.set_reaction_target, owner_id, target_id, display_name,
                )
                self.secretary.agent_reaction_preferences_changed_handler()
            else:
                raise web.HTTPBadRequest(text="Некорректная настройка реакций.")
        except web.HTTPException:
            raise
        except Exception as exc:
            raise web.HTTPBadRequest(text=str(exc)[:300])
        return self._no_store({"ok": True})

    async def reaction_candidates(self, request: web.Request) -> web.Response:
        self._authenticate(request)
        candidates = await self.secretary.agent_reaction_candidates_handler(0)
        return self._no_store({"users": candidates[:10]})

    @staticmethod
    async def _json_body(request: web.Request) -> dict:
        try:
            body = await request.json()
        except (ValueError, json.JSONDecodeError):
            raise web.HTTPBadRequest(text="Некорректный запрос.")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Некорректный запрос.")
        return body
