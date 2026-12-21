"""Bounded text-only views of the existing UtilBot vault for a paired phone."""
import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta

from aiohttp import web

from src.db.database import get_connection
from src.services.reminder_service import ReminderService
from src.services.vault_service import VaultService
from src.utils.filters import is_allowed_user, is_owner_user
from src.services.mini_app_service import _media_group, _is_image_media


def _saved_images(data):
    try:
        results = json.loads(data.get("ocr_results_json") or "{}")
        return results if isinstance(results, dict) else {}
    except (TypeError, ValueError):
        return {}


async def image_request(service, settings, owner: int, body: dict) -> dict:
    if body.get("account") != owner or not is_owner_user(owner, settings) or not is_allowed_user(owner, settings):
        raise web.HTTPForbidden(text="Распознавание доступно только владельцу UtilBot.")
    action, item, value = body.get("action"), body.get("id"), body.get("value")
    if type(item) is not int or not 0 < item < 2**63 or not isinstance(value, str):
        raise web.HTTPBadRequest(text="Выбери материал.")
    if action in ("ocr_accept", "ocr_cancel"):
        change = VaultService.accept_item_ocr if action == "ocr_accept" else VaultService.cancel_item_ocr
        updated = await asyncio.to_thread(change, owner, item, revision=value)
        if not updated:
            raise web.HTTPConflict(text="Результат изменился. Открой материал заново.")
        return {"ok": True}
    if action == "ocr_pending":
        def load():
            with closing(get_connection()) as conn:
                return conn.execute(
                    "SELECT ocr_pending_text,ocr_pending_image_index FROM vault_items WHERE user_id=? AND id=?",
                    (owner, item),
                ).fetchone()
        row = await asyncio.to_thread(load)
        if not row or not row["ocr_pending_text"]:
            raise web.HTTPNotFound(text="Нет результата для подтверждения.")
        text, index = row["ocr_pending_text"], int(row["ocr_pending_image_index"] or 0)
    else:
        if not value.isascii() or not value.isdigit() or len(value) > 3:
            raise web.HTTPBadRequest(text="Выбери фото из списка.")
        index = int(value)
        if action == "ocr_saved":
            row = await asyncio.to_thread(VaultService.get_item, owner, item)
            text = _saved_images(dict(row)).get(value) if row else None
            if not isinstance(text, str) or not text:
                raise web.HTTPNotFound(text="Сохранённый текст не найден.")
            return {"text": text[:20000], "index": index}
        if action != "ocr_run" or service is None:
            raise web.HTTPBadRequest(text="Распознавание недоступно.")
        text = await service.recognize_photo(owner, item, index, only_empty=True)
    return {"text": text, "index": index, "revision": VaultService.ocr_revision(text, index)}


def vault_request(settings, owner: int, body: dict) -> dict:
    if not is_allowed_user(owner, settings) or body.get("account") != owner:
        raise web.HTTPForbidden(text="Открой хранилище из аккаунта владельца UtilBot.")
    action = body.get("action")
    value = body.get("value", "")
    item = body.get("id", 0)
    folder = body.get("folder", 0)
    before = body.get("before", 0)
    if not isinstance(value, str) or any(type(n) is not int or not 0 <= n < 2**63 for n in (item, folder, before)):
        raise web.HTTPBadRequest(text="Некорректные параметры.")
    value = value.strip()
    if action == "list":
        where = ["i.user_id=?", "f.archived_at IS NULL"]
        args = [owner]
        if before:
            where.append("i.id<?")
            args.append(before)
        if folder:
            where.append("i.folder_id=?")
            args.append(folder)
        mode = body.get("mode")
        if mode in ("inbox", "later", "saved", "done"):
            where.append("i.item_state=?")
            args.append(mode)
        elif mode == "favorite":
            where.append("i.is_favorite=1")
        if value:
            # SQLite lower() is ASCII-only. Include both letter cases for Cyrillic.
            pattern = "".join("[" + c.lower() + c.upper() + "]" if c.isalpha()
                              and len(c.lower()) == len(c.upper()) == 1 else
                              {"[": "[[]", "*": "[*]", "?": "[?]"}.get(c, c) for c in value[:120])
            fields = ("content", "tag", "file_name", "page_title", "transcript_text", "ocr_text", "context_text")
            where.append("(" + " OR ".join(f"i.{key} GLOB ?" for key in fields) + ")")
            args.extend(["*" + pattern + "*"] * len(fields))
        with closing(get_connection()) as conn:
            cursor = 0
            if value or folder or mode in ("favorite", "inbox", "later", "saved", "done"):
                # Reuse the same boundary for filtering and continuation, even on empty pages.
                boundary = conn.execute(
                    "SELECT id FROM vault_items WHERE user_id=? AND id<? ORDER BY id DESC LIMIT 2 OFFSET 99",
                    (owner, before or 2**63 - 1),
                ).fetchall()
                if len(boundary) == 2:
                    cursor = int(boundary[0][0])
                    where.append("i.id>=?")
                    args.append(cursor)
            rows = conn.execute(f"""
                SELECT i.id,i.kind,i.item_state,i.is_favorite,substr(f.name,1,60) AS folder,
                       substr(coalesce(nullif(i.page_title,''),nullif(i.content,''),i.file_name,
                              i.transcript_text,i.ocr_text,''),1,150) AS preview
                FROM vault_items i JOIN vault_folders f ON f.id=i.folder_id AND f.user_id=i.user_id
                WHERE {" AND ".join(where)} ORDER BY i.id DESC LIMIT 16""", tuple(args)).fetchall()
        if len(rows) == 16:
            cursor = int(rows[14]["id"])
        return {"items": [dict(row) for row in rows[:15]], "more": cursor > 0, "next_before": cursor}
    if action == "folders":
        with closing(get_connection()) as conn:
            rows = conn.execute("""SELECT id,substr(name,1,80) AS name,emoji FROM vault_folders
                WHERE user_id=? AND archived_at IS NULL AND id>? ORDER BY id LIMIT 41""",
                (owner, before)).fetchall()
        return {"folders": [dict(row) for row in rows[:40]], "more": len(rows) > 40}
    if action == "folder" and 0 < len(value) <= 64:
        row = VaultService.create_folder(owner, value)
        if not row or row["archived_at"]:
            raise web.HTTPConflict(text="Папка с таким именем уже в архиве.")
        return {"id": int(row["id"])}
    if action == "reminders":
        rows = ReminderService.list_reminders(owner, limit=40)
        return {"reminders": [{"id": r["id"], "title": r["title"][:120], "due": r["due_at"],
                                "source": r["source_item_id"]} for r in rows]}
    if action in ("complete", "snooze") and item:
        if not ReminderService.get_reminder(owner, item):
            raise web.HTTPNotFound(text="Напоминание не найдено.")
        if action == "complete":
            ReminderService.mark_done(owner, item)
        else:
            ReminderService.snooze_reminder(owner, item, 60)
        return {"ok": True}
    if action in ("move", "note") and folder:
        target = VaultService.get_folder_by_id(owner, folder)
        if not target or target["archived_at"]:
            raise web.HTTPNotFound(text="Папка недоступна.")
    if action == "note" and 0 < len(value) <= 4000:
        if not folder:
            folder = VaultService.get_or_create_default_folder(owner)["id"]
        return {"id": VaultService.save_item(owner, folder, content=value, item_state="inbox")}
    if not item and action != "random":
        raise web.HTTPBadRequest(text="Выбери материал или введи текст.")
    if action == "state" and value in ("inbox", "later", "saved", "done"):
        row = VaultService.set_item_state(owner, item, value)
    elif action == "move" and folder:
        row = VaultService.move_item(owner, item, folder)
    elif action == "favorite":
        row = VaultService.toggle_favorite(owner, item)
    elif action == "tags" and len(value) <= 250:
        row = VaultService.update_item_tags(owner, item, value)
    elif action == "random":
        # Do not sort the entire archive at random on a remote database.
        with closing(get_connection()) as conn:
            row = conn.execute("""
                SELECT i.* FROM vault_items i JOIN vault_folders f ON f.id=i.folder_id AND f.user_id=i.user_id
                WHERE i.user_id=? AND f.archived_at IS NULL AND i.created_at <= datetime('now','-7 days')
                AND i.id IN (SELECT id FROM vault_items WHERE user_id=? ORDER BY id DESC LIMIT 100)
                ORDER BY random() LIMIT 1""", (owner, owner)).fetchone()
    elif action in ("detail", "remind"):
        row = VaultService.get_item(owner, item)
    else:
        raise web.HTTPBadRequest(text="Проверь выбранное действие и длину текста.")
    if not row:
        raise web.HTTPNotFound(text="Материал не найден.")
    data = dict(row)
    if action == "remind":
        if value not in ("15", "60", "180", "1440", "10080"):
            raise web.HTTPBadRequest(text="Выбери время напоминания.")
        title = data.get("page_title") or data.get("content") or data.get("file_name") or "Материал UtilBot"
        ReminderService.create_reminder(owner, title[:120], datetime.utcnow() + timedelta(minutes=int(value)),
                                        source_item_id=item)
        return {"ok": True}
    result = {k: data.get(k) for k in ("id", "kind", "is_favorite", "item_state", "archive_chat_id", "archive_message_id")}
    for field, cap in (("content", 4000), ("transcript_text", 2000), ("ocr_text", 2000),
                       ("context_text", 500), ("tag", 250), ("file_name", 200), ("link_url", 600)):
        text = str(data.get(field) or "")
        result[field] = text[:cap] + ("…" if len(text) > cap else "")
    if is_owner_user(owner, settings) and action in ("detail", "random"):
        saved = _saved_images(data)
        result["ocr_pending"] = bool(data.get("ocr_pending_text"))
        result["ocr_enabled"] = bool(settings.chatgpt_ocr_url and settings.chatgpt_ocr_token)
        result["images"] = [{"index": n, "saved": bool(saved.get(str(n))),
                             "name": str(media.get("file_name") or "")[:80]}
                            for n, media in enumerate(_media_group(data)[:10]) if _is_image_media(media)]
    return {"item": result}
