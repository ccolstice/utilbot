from __future__ import annotations

import json
import hashlib
from datetime import datetime, timedelta
from typing import Iterable

from src.db.database import get_connection
from src.services.tag_service import build_auto_tags, format_tags, merge_user_tags
from src.utils.folder_emojis import random_folder_emoji


class VaultService:
    DEFAULT_FOLDER_NAME = "Inbox"

    @staticmethod
    def _row_to_dict(row):
        return dict(row) if row is not None else None

    @staticmethod
    def create_folder(user_id: int, name: str):
        name = (name or "").strip()
        if not name:
            return None

        conn = get_connection()
        conn.execute(
            """
            INSERT OR IGNORE INTO vault_folders (user_id, name, archived_at, emoji)
            VALUES (?, ?, NULL, ?)
            """,
            (user_id, name, random_folder_emoji()),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT *
            FROM vault_folders
            WHERE user_id = ? AND name = ?
            """,
            (user_id, name),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def get_or_create_default_folder(user_id: int):
        conn = get_connection()
        conn.execute(
            """
            INSERT OR IGNORE INTO vault_folders (user_id, name, archived_at, emoji)
            VALUES (?, ?, NULL, '📥')
            """,
            (user_id, VaultService.DEFAULT_FOLDER_NAME),
        )
        conn.execute(
            """
            UPDATE vault_folders
            SET archived_at = NULL
            WHERE user_id = ? AND name = ?
            """,
            (user_id, VaultService.DEFAULT_FOLDER_NAME),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT *
            FROM vault_folders
            WHERE user_id = ? AND name = ?
            """,
            (user_id, VaultService.DEFAULT_FOLDER_NAME),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def get_folder_by_id(user_id: int, folder_id: int):
        conn = get_connection()
        row = conn.execute(
            """
            SELECT *
            FROM vault_folders
            WHERE user_id = ? AND id = ?
            """,
            (user_id, folder_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def list_folders(user_id: int, include_archived: bool = False):
        conn = get_connection()
        if include_archived:
            rows = conn.execute(
                """
                SELECT *
                FROM vault_folders
                WHERE user_id = ?
                ORDER BY archived_at IS NOT NULL, id ASC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT *
                FROM vault_folders
                WHERE user_id = ? AND archived_at IS NULL
                ORDER BY id ASC
                """,
                (user_id,),
            ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def rename_folder(user_id: int, folder_id: int, new_name: str):
        new_name = (new_name or "").strip()
        if not new_name:
            return None

        conn = get_connection()
        conn.execute(
            """
            UPDATE vault_folders
            SET name = ?
            WHERE user_id = ? AND id = ?
            """,
            (new_name, user_id, folder_id),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT *
            FROM vault_folders
            WHERE user_id = ? AND id = ?
            """,
            (user_id, folder_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def set_folder_archived(user_id: int, folder_id: int, archived: bool):
        conn = get_connection()
        value = datetime.utcnow().isoformat(sep=" ", timespec="seconds") if archived else None
        conn.execute(
            """
            UPDATE vault_folders
            SET archived_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (value, user_id, folder_id),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT *
            FROM vault_folders
            WHERE user_id = ? AND id = ?
            """,
            (user_id, folder_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def archive_folder(user_id: int, folder_id: int):
        return VaultService.set_folder_archived(user_id, folder_id, True)

    @staticmethod
    def restore_folder(user_id: int, folder_id: int):
        return VaultService.set_folder_archived(user_id, folder_id, False)

    @staticmethod
    def delete_folder(user_id: int, folder_id: int):
        conn = get_connection()
        conn.execute(
            """
            DELETE FROM vault_folders
            WHERE user_id = ? AND id = ?
            """,
            (user_id, folder_id),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _media_default_status(kind: str):
        if kind in {"voice", "audio"}:
            return "not_requested"
        return None

    @staticmethod
    def _normalize_tags(tag: str | None, *texts: str | None):
        auto = build_auto_tags(*texts)
        return merge_user_tags(format_tags(tag), auto)

    @staticmethod

    def save_item(
        user_id: int,
        folder_id: int,
        kind: str = "text",
        content: str | None = None,
        tag: str | None = None,
        telegram_file_id: str | None = None,
        media_group_json: str | None = None,
        archive_chat_id: int | None = None,
        archive_message_id: int | None = None,
        archive_message_ids: str | None = None,
        item_state: str = "saved",
        dedupe_key: str | None = None,
        voice_duration: int | None = None,
        transcript_text: str | None = None,
        transcript_status: str | None = None,
        processing_started_at: str | None = None,
        processing_completed_at: str | None = None,
        sender_name: str | None = None,
        sender_username: str | None = None,
        is_forwarded: bool = False,
        source_chat_title: str | None = None,
        source_chat_id: int | None = None,
        source_message_id: int | None = None,
        file_name: str | None = None,
        file_size: int | None = None,
        mime_type: str | None = None,
        width: int | None = None,
        height: int | None = None,
        duration: int | None = None,
        media_type: str | None = None,
        manual_tag: str | None = None,
        link_url: str | None = None,
        link_domain: str | None = None,
        page_title: str | None = None,
        is_favorite: int = 0,
        favorited_at: str | None = None,
    ):
        if transcript_status is None:
            transcript_status = VaultService._media_default_status(kind)

        manual_tag = format_tags(manual_tag if manual_tag is not None else tag)
        tag = VaultService._normalize_tags(tag, content, transcript_text, file_name)

        conn = get_connection()
        cursor = conn.execute(
            """
            INSERT INTO vault_items (
                user_id,
                folder_id,
                kind,
                content,
                tag,
                telegram_file_id,
                media_group_json,
                archive_chat_id,
                archive_message_id,
                archive_message_ids,
                item_state,
                dedupe_key,
                voice_duration,
                transcript_text,
                transcript_status,
                processing_started_at,
                processing_completed_at,
                sender_name,
                sender_username,
                is_forwarded,
                source_chat_title,
                source_chat_id,
                source_message_id,
                file_name,
                file_size,
                mime_type,
                width,
                height,
                duration,
                media_type,
                manual_tag,
                link_url,
                link_domain,
                page_title,
                is_favorite,
                favorited_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                folder_id,
                kind,
                content,
                tag,
                telegram_file_id,
                media_group_json,
                archive_chat_id,
                archive_message_id,
                archive_message_ids,
                item_state,
                dedupe_key,
                voice_duration,
                transcript_text,
                transcript_status,
                processing_started_at,
                processing_completed_at,
                sender_name,
                sender_username,
                int(is_forwarded),
                source_chat_title,
                source_chat_id,
                source_message_id,
                file_name,
                file_size,
                mime_type,
                width,
                height,
                duration,
                media_type,
                manual_tag,
                link_url,
                link_domain,
                page_title,
                is_favorite,
                favorited_at,
            ),
        )
        conn.commit()
        item_id = None
        if archive_chat_id is not None and archive_message_id is not None:
            inserted = conn.execute(
                "SELECT id FROM vault_items WHERE user_id = ? AND archive_chat_id = ? AND archive_message_id = ? ORDER BY id DESC LIMIT 1",
                (user_id, archive_chat_id, archive_message_id),
            ).fetchone()
            item_id = inserted["id"] if inserted else None
        if not item_id:
            item_id = cursor.lastrowid
        if not item_id:
            inserted = conn.execute("SELECT last_insert_rowid() AS id").fetchone()
            item_id = inserted["id"] if inserted else None
        if item_id is None:
            conn.close()
            raise RuntimeError("Database did not return the ID of the saved archive item")
        item_id = int(item_id)
        conn.close()
        return item_id

    @staticmethod
    def list_items(
        user_id: int,
        folder_id: int | None = None,
        include_archived: bool = False,
    ):
        conn = get_connection()
        if folder_id is None:
            if include_archived:
                rows = conn.execute(
                    """
                    SELECT i.*
                    FROM vault_items i
                    JOIN vault_folders f ON f.id = i.folder_id
                    WHERE i.user_id = ?
                    ORDER BY i.id DESC
                    """,
                    (user_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT i.*
                    FROM vault_items i
                    JOIN vault_folders f ON f.id = i.folder_id
                    WHERE i.user_id = ? AND f.archived_at IS NULL
                    ORDER BY i.id DESC
                    """,
                    (user_id,),
                ).fetchall()
        else:
            if include_archived:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM vault_items
                    WHERE user_id = ? AND folder_id = ?
                    ORDER BY id DESC
                    """,
                    (user_id, folder_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT i.*
                    FROM vault_items i
                    JOIN vault_folders f ON f.id = i.folder_id
                    WHERE i.user_id = ? AND i.folder_id = ? AND f.archived_at IS NULL
                    ORDER BY i.id DESC
                    """,
                    (user_id, folder_id),
                ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def get_item(user_id: int, item_id: int):
        conn = get_connection()
        row = conn.execute(
            """
            SELECT *
            FROM vault_items
            WHERE user_id = ? AND id = ?
            """,
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def find_duplicate_item(user_id: int, dedupe_key: str):
        """Return the newest saved item with this user's stable content key."""
        if not dedupe_key:
            return None
        conn = get_connection()
        row = conn.execute(
            """
            SELECT *
            FROM vault_items
            WHERE user_id = ? AND dedupe_key = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id, dedupe_key),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def list_items_by_state(user_id: int, item_state: str, *, limit: int = 200):
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT i.*
            FROM vault_items i
            JOIN vault_folders f ON f.id = i.folder_id
            WHERE i.user_id = ? AND i.item_state = ? AND f.archived_at IS NULL
            ORDER BY i.id DESC
            LIMIT ?
            """,
            (user_id, item_state, limit),
        ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def set_item_state(user_id: int, item_id: int, item_state: str):
        if item_state not in {"inbox", "later", "saved", "done"}:
            return None
        conn = get_connection()
        cursor = conn.execute(
            "UPDATE vault_items SET item_state = ? WHERE user_id = ? AND id = ?",
            (item_state, user_id, item_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone() if cursor.rowcount else None
        conn.close()
        return row

    @staticmethod
    def count_items_by_state(user_id: int, item_state: str) -> int:
        conn = get_connection()
        try:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM vault_items i
                JOIN vault_folders f ON f.id = i.folder_id
                WHERE i.user_id = ? AND i.item_state = ? AND f.archived_at IS NULL
                """,
                (user_id, item_state),
            ).fetchone()
            return int(row["total"] or 0)
        finally:
            conn.close()

    @staticmethod
    def set_all_items_by_state(user_id: int, from_state: str, to_state: str) -> int:
        if from_state not in {"inbox", "later", "saved", "done"} or to_state not in {"inbox", "later", "saved", "done"}:
            return 0
        conn = get_connection()
        try:
            cursor = conn.execute(
                """
                UPDATE vault_items
                SET item_state = ?
                WHERE user_id = ? AND item_state = ?
                  AND folder_id IN (SELECT id FROM vault_folders WHERE user_id = ? AND archived_at IS NULL)
                """,
                (to_state, user_id, from_state, user_id),
            )
            conn.commit()
            return int(cursor.rowcount)
        finally:
            conn.close()

    @staticmethod
    def find_duplicate(user_id: int, dedupe_key: str):
        conn = get_connection()
        row = conn.execute(
            """
            SELECT * FROM vault_items
            WHERE user_id = ? AND dedupe_key = ?
            ORDER BY id DESC LIMIT 1
            """,
            (user_id, dedupe_key),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def random_item(user_id: int):
        conn = get_connection()
        row = conn.execute(
            """
            SELECT i.*
            FROM vault_items i
            JOIN vault_folders f ON f.id = i.folder_id
            WHERE i.user_id = ? AND f.archived_at IS NULL
              AND i.created_at <= datetime('now', '-7 days')
            ORDER BY RANDOM() LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                """
                SELECT i.*
                FROM vault_items i
                JOIN vault_folders f ON f.id = i.folder_id
                WHERE i.user_id = ? AND f.archived_at IS NULL
                ORDER BY RANDOM() LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        conn.close()
        return row

    @staticmethod
    def delete_item(user_id: int, item_id: int):
        conn = get_connection()
        conn.execute(
            """
            DELETE FROM vault_items
            WHERE user_id = ? AND id = ?
            """,
            (user_id, item_id),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def move_item(user_id: int, item_id: int, folder_id: int):
        conn = get_connection()
        conn.execute(
            """
            UPDATE vault_items
            SET folder_id = ?
            WHERE user_id = ? AND id = ?
            """,
            (folder_id, user_id, item_id),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT *
            FROM vault_items
            WHERE user_id = ? AND id = ?
            """,
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def update_item_tag(user_id: int, item_id: int, tag: str | None):
        tag = tag.strip() if tag else None
        if tag == "":
            tag = None

        conn = get_connection()
        conn.execute(
            """
            UPDATE vault_items
            SET tag = ?,
                manual_tag = ?,
                ai_previous_description = NULL,
                ai_previous_tags = NULL,
                ai_previous_ai_tags = NULL,
                ai_analysis_active = 0
            WHERE user_id = ? AND id = ?
            """,
            (tag, tag, user_id, item_id),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT *
            FROM vault_items
            WHERE user_id = ? AND id = ?
            """,
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def update_item_context(
        user_id: int,
        item_id: int,
        context_text: str,
        context_message_id: int,
    ):
        conn = get_connection()
        cursor = conn.execute(
            """
            UPDATE vault_items
            SET context_text = ?, context_message_id = ?
            WHERE user_id = ? AND id = ?
            """,
            (context_text, context_message_id, user_id, item_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone() if cursor.rowcount else None
        conn.close()
        return row

    @staticmethod
    def update_media_processing_started(
        user_id: int | None,
        item_id: int,
        *,
        transcript_status: str | None = None,
    ):
        conn = get_connection()
        now = datetime.utcnow().replace(microsecond=0).isoformat(sep=" ")
        conn.execute(
            """
            UPDATE vault_items
            SET processing_started_at = ?,
                processing_completed_at = NULL,
                transcript_status = COALESCE(?, transcript_status)
            WHERE id = ?
            """,
            (now, transcript_status, item_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM vault_items WHERE id = ?", (item_id,)).fetchone()
        conn.close()
        return row


    @staticmethod
    def update_media_processing_result(
        item_id: int,
        *,
        transcript_text: str | None = None,
        transcript_status: str | None = None,
        processing_completed_at: str | None = None,
    ):
        conn = get_connection()
        current = conn.execute("SELECT * FROM vault_items WHERE id = ?", (item_id,)).fetchone()
        if not current:
            conn.close()
            return None

        if processing_completed_at is None:
            processing_completed_at = datetime.utcnow().replace(microsecond=0).isoformat(sep=" ")

        conn.execute(
            """
            UPDATE vault_items
            SET transcript_text = COALESCE(?, transcript_text),
                transcript_status = COALESCE(?, transcript_status),
                processing_completed_at = ?
            WHERE id = ?
            """,
            (
                transcript_text,
                transcript_status,
                processing_completed_at,
                item_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM vault_items WHERE id = ?", (item_id,)).fetchone()
        conn.close()
        return row

    @staticmethod
    def ocr_revision(text: str, index: int) -> str:
        return hashlib.sha256(f"{index}:{text}".encode("utf-8")).hexdigest()

    @staticmethod
    def propose_item_ocr(user_id: int, item_id: int, text: str, image_index: int, *, only_empty: bool = False) -> bool:
        text = str(text or "").strip()[:20_000]
        if not text:
            return False
        conn = get_connection()
        cursor = conn.execute(
            """UPDATE vault_items SET ocr_pending_text = ?, ocr_pending_image_index = ?
               WHERE user_id = ? AND id = ? AND (?=0 OR coalesce(ocr_pending_text,'')='')""",
            (text, max(0, int(image_index)), user_id, item_id, int(only_empty)),
        )
        conn.commit()
        changed = cursor.rowcount > 0
        conn.close()
        return changed

    @staticmethod
    def accept_item_ocr(user_id: int, item_id: int, *, revision: str | None = None):
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        if not row or not row["ocr_pending_text"]:
            conn.close()
            return None
        try:
            results = json.loads(row["ocr_results_json"] or "{}")
            if not isinstance(results, dict):
                results = {}
        except (TypeError, ValueError, json.JSONDecodeError):
            results = {}
        image_index = max(0, int(row["ocr_pending_image_index"] or 0))
        if revision is not None and revision != VaultService.ocr_revision(row["ocr_pending_text"], image_index):
            conn.close()
            return None
        results[str(image_index)] = str(row["ocr_pending_text"]).strip()[:20_000]
        combined = "\n\n".join(
            f"Фото {int(index) + 1}:\n{value}"
            for index, value in sorted(results.items(), key=lambda entry: int(entry[0]))
            if str(value).strip()
        )[:40_000]
        cursor = conn.execute(
            """UPDATE vault_items SET ocr_text = ?, ocr_results_json = ?,
                      ocr_pending_text = NULL, ocr_pending_image_index = NULL
               WHERE user_id = ? AND id = ? AND ocr_pending_text=? AND coalesce(ocr_pending_image_index,0)=?""",
            (combined, json.dumps(results, ensure_ascii=False), user_id, item_id, row["ocr_pending_text"], image_index),
        )
        conn.commit()
        if not cursor.rowcount:
            conn.close()
            return None
        updated = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return updated

    @staticmethod
    def cancel_item_ocr(user_id: int, item_id: int, *, revision: str | None = None):
        conn = get_connection()
        params = [user_id, item_id]
        guard = ""
        if revision is not None:
            row = conn.execute("SELECT ocr_pending_text,ocr_pending_image_index FROM vault_items WHERE user_id=? AND id=?",
                               (user_id, item_id)).fetchone()
            if not row or not row["ocr_pending_text"]:
                conn.close()
                return None
            index = int(row["ocr_pending_image_index"] or 0)
            if revision != VaultService.ocr_revision(row["ocr_pending_text"], index):
                conn.close()
                return None
            guard = " AND ocr_pending_text=? AND coalesce(ocr_pending_image_index,0)=?"
            params.extend((row["ocr_pending_text"], index))
        cursor = conn.execute(
            """UPDATE vault_items SET ocr_pending_text = NULL, ocr_pending_image_index = NULL
               WHERE user_id = ? AND id = ?""" + guard, tuple(params),
        )
        conn.commit()
        if revision is not None and not cursor.rowcount:
            conn.close()
            return None
        row = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def search_items(
        user_id: int,
        query: str,
        folder_id: int | None = None,
        kind: str | None = None,
        include_archived: bool = False,
        limit: int = 200,
        deep: bool = False,
        tags: list[str] | None = None,
        domain: str | None = None,
        sender: str | None = None,
        before: str | None = None,
        after: str | None = None,
        today: bool = False,
        untagged: bool = False,
    ):
        query = (query or "").strip()
        like = f"%{query.lower()}%"

        clauses = ["i.user_id = ?"]
        params = [user_id]

        if folder_id is not None:
            clauses.append("i.folder_id = ?")
            params.append(folder_id)

        if kind:
            normalized_kind = kind.lower()
            if normalized_kind == "transcript":
                clauses.append("i.kind IN ('voice', 'audio')")
                deep = True
            elif normalized_kind == "link":
                clauses.append("(i.kind = 'link' OR i.media_type = 'link' OR i.link_url IS NOT NULL)")
            elif normalized_kind in {"voice", "audio", "photo", "text", "document", "video", "animation", "sticker", "video_note"}:
                clauses.append("i.kind = ?")
                params.append(normalized_kind)

        if tags:
            for tag in tags:
                clauses.append("LOWER(COALESCE(i.tag, '')) LIKE ?")
                params.append(f"%{tag.lower().lstrip('#')}%")

        if domain:
            clauses.append("LOWER(COALESCE(i.link_domain, '')) LIKE ?")
            params.append(f"%{domain.lower().removeprefix('www.')}%")

        if sender:
            sender_like = f"%{sender.lower().lstrip('@')}%"
            clauses.append(
                "("
                "LOWER(COALESCE(i.sender_username, '')) LIKE ? OR "
                "LOWER(COALESCE(i.sender_name, '')) LIKE ? OR "
                "LOWER(COALESCE(i.source_chat_title, '')) LIKE ?"
                ")"
            )
            params.extend([sender_like, sender_like, sender_like])

        if before:
            clauses.append("DATE(i.created_at) <= DATE(?)")
            params.append(before)

        if after:
            clauses.append("DATE(i.created_at) >= DATE(?)")
            params.append(after)

        if today:
            clauses.append("DATE(i.created_at) = DATE('now')")

        if untagged:
            clauses.append("(i.manual_tag IS NULL OR TRIM(i.manual_tag) = '')")

        if query:
            search_clauses = [
                "LOWER(COALESCE(i.content, '')) LIKE ?",
                "LOWER(COALESCE(i.context_text, '')) LIKE ?",
                "LOWER(COALESCE(i.tag, '')) LIKE ?",
                "LOWER(COALESCE(i.transcript_text, '')) LIKE ?",
                "LOWER(COALESCE(i.file_name, '')) LIKE ?",
                "LOWER(COALESCE(i.page_title, '')) LIKE ?",
                "LOWER(COALESCE(i.link_url, '')) LIKE ?",
                "LOWER(COALESCE(i.link_domain, '')) LIKE ?",
                "LOWER(COALESCE(i.sender_name, '')) LIKE ?",
                "LOWER(COALESCE(i.sender_username, '')) LIKE ?",
                "LOWER(COALESCE(i.source_chat_title, '')) LIKE ?",
                "LOWER(COALESCE(f.name, '')) LIKE ?",
            ]
            search_params = [like] * len(search_clauses)

            if deep:
                search_clauses.extend([
                    "LOWER(COALESCE(i.media_type, '')) LIKE ?",
                ])
                search_params.extend([like])

            clauses.append("(" + " OR ".join(search_clauses) + ")")
            params.extend(search_params)

        if not include_archived:
            clauses.append("f.archived_at IS NULL")

        sql = f"""
            SELECT i.*
            FROM vault_items i
            JOIN vault_folders f ON f.id = i.folder_id
            WHERE {' AND '.join(clauses)}
            ORDER BY i.id DESC
            LIMIT ?
        """
        params.append(limit)

        conn = get_connection()
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return rows

    @staticmethod
    def search_count(
        user_id: int,
        query: str,
        folder_id: int | None = None,
        kind: str | None = None,
        include_archived: bool = False,
        deep: bool = False,
    ) -> int:
        rows = VaultService.search_items(
            user_id=user_id,
            query=query,
            folder_id=folder_id,
            kind=kind,
            include_archived=include_archived,
            limit=100000,
            deep=deep,
        )
        return len(rows)

    @staticmethod
    def list_favorites(user_id: int, include_archived: bool = False):
        conn = get_connection()
        if include_archived:
            rows = conn.execute(
                """
                SELECT i.*
                FROM vault_items i
                WHERE i.user_id = ? AND COALESCE(i.is_favorite, 0) = 1
                ORDER BY COALESCE(i.favorited_at, i.created_at) DESC, i.id DESC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT i.*
                FROM vault_items i
                JOIN vault_folders f ON f.id = i.folder_id
                WHERE i.user_id = ? AND COALESCE(i.is_favorite, 0) = 1 AND f.archived_at IS NULL
                ORDER BY COALESCE(i.favorited_at, i.created_at) DESC, i.id DESC
                """,
                (user_id,),
            ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def toggle_favorite(user_id: int, item_id: int):
        conn = get_connection()
        row = conn.execute(
            """
            SELECT COALESCE(is_favorite, 0) AS is_favorite
            FROM vault_items
            WHERE user_id = ? AND id = ?
            """,
            (user_id, item_id),
        ).fetchone()
        if not row:
            conn.close()
            return None

        new_value = 0 if int(row["is_favorite"] or 0) else 1
        favorited_at = datetime.utcnow().replace(microsecond=0).isoformat(sep=" ") if new_value else None
        conn.execute(
            """
            UPDATE vault_items
            SET is_favorite = ?,
                favorited_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (new_value, favorited_at, user_id, item_id),
        )
        conn.commit()
        out = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return out

    @staticmethod
    def update_item_tags(user_id: int, item_id: int, tags: str | None):
        tags = format_tags(tags)
        conn = get_connection()
        conn.execute(
            """
            UPDATE vault_items
            SET tag = ?,
                manual_tag = ?
            WHERE user_id = ? AND id = ?
            """,
            (tags, tags, user_id, item_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def propose_item_ai_metadata(
        user_id: int,
        item_id: int,
        description: str,
        tags: list[str],
        transcript: str | None = None,
    ):
        transcript = str(transcript).strip()[:20_000] if transcript is not None else None
        description = transcript if transcript is not None else " ".join(str(description or "").split())[:1200]
        ai_tags = format_tags([str(tag).strip().lstrip("#") for tag in tags if str(tag).strip()])
        if not description or not ai_tags:
            return None
        conn = get_connection()
        conn.execute(
            """
            UPDATE vault_items SET ai_pending_description = ?, ai_pending_tags = ?, ai_pending_transcript = ?
            WHERE user_id = ? AND id = ?
            """,
            (description, ai_tags, transcript, user_id, item_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM vault_items WHERE user_id = ? AND id = ?", (user_id, item_id)).fetchone()
        conn.close()
        return row

    @staticmethod
    def accept_item_ai_proposal(user_id: int, item_id: int):
        conn = get_connection()
        existing = conn.execute("SELECT * FROM vault_items WHERE user_id = ? AND id = ?", (user_id, item_id)).fetchone()
        if not existing or not existing["ai_pending_description"] or not existing["ai_pending_tags"]:
            conn.close()
            return None

        active = bool(existing["ai_analysis_active"])
        previous_description = existing["ai_previous_description"] if active else existing["ai_description"]
        previous_tags = existing["ai_previous_tags"] if active else existing["tag"]
        previous_ai_tags = existing["ai_previous_ai_tags"] if active else existing["ai_tags"]
        previous_content = existing["ai_previous_content"] if active and existing["ai_previous_content_set"] else existing["content"]
        previous_transcript = existing["ai_previous_transcript_text"] if active and existing["ai_previous_transcript_set"] else existing["transcript_text"]
        previous_manual_tag = existing["ai_previous_manual_tag"] if active and existing["ai_previous_manual_tag_set"] else existing["manual_tag"]
        is_voice = existing["kind"] == "voice" and existing["ai_pending_transcript"]
        is_forwarded = bool(existing["is_forwarded"])
        replacement_content = existing["content"]
        if not is_voice and not is_forwarded:
            replacement_content = existing["ai_pending_description"]
        ai_description = existing["ai_pending_description"] if is_forwarded else None
        transcript = existing["ai_pending_transcript"] if is_voice else existing["transcript_text"]
        tags = existing["ai_pending_tags"]
        conn.execute(
            """
            UPDATE vault_items SET
                content = ?, transcript_text = ?, ai_description = ?, ai_tags = ?, tag = ?, manual_tag = ?,
                ai_previous_description = ?, ai_previous_tags = ?, ai_previous_ai_tags = ?,
                ai_previous_content = ?, ai_previous_transcript_text = ?, ai_previous_manual_tag = ?,
                ai_previous_content_set = 1, ai_previous_transcript_set = 1, ai_previous_manual_tag_set = 1,
                ai_analysis_active = 1,
                ai_pending_description = NULL, ai_pending_tags = NULL, ai_pending_transcript = NULL
            WHERE user_id = ? AND id = ?
            """,
            (replacement_content, transcript, ai_description, tags, tags, tags,
             previous_description, previous_tags, previous_ai_tags, previous_content, previous_transcript, previous_manual_tag,
             user_id, item_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM vault_items WHERE user_id = ? AND id = ?", (user_id, item_id)).fetchone()
        conn.close()
        return row

    @staticmethod
    def cancel_item_ai_proposal(user_id: int, item_id: int):
        conn = get_connection()
        conn.execute(
            "UPDATE vault_items SET ai_pending_description = NULL, ai_pending_tags = NULL, ai_pending_transcript = NULL WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM vault_items WHERE user_id = ? AND id = ?", (user_id, item_id)).fetchone()
        conn.close()
        return row

    @staticmethod
    def undo_item_ai_metadata(user_id: int, item_id: int):
        conn = get_connection()
        existing = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        if not existing or not existing["ai_analysis_active"]:
            conn.close()
            return None
        conn.execute(
            """
            UPDATE vault_items SET
                ai_description = ai_previous_description,
                tag = ai_previous_tags,
                ai_tags = ai_previous_ai_tags,
                content = CASE WHEN ai_previous_content_set = 1 THEN ai_previous_content ELSE content END,
                transcript_text = CASE WHEN ai_previous_transcript_set = 1 THEN ai_previous_transcript_text ELSE transcript_text END,
                manual_tag = CASE WHEN ai_previous_manual_tag_set = 1 THEN ai_previous_manual_tag ELSE manual_tag END,
                ai_previous_description = NULL,
                ai_previous_tags = NULL,
                ai_previous_ai_tags = NULL,
                ai_previous_content = NULL,
                ai_previous_transcript_text = NULL,
                ai_previous_manual_tag = NULL,
                ai_previous_content_set = 0,
                ai_previous_transcript_set = 0,
                ai_previous_manual_tag_set = 0,
                ai_pending_description = NULL,
                ai_pending_tags = NULL,
                ai_pending_transcript = NULL,
                ai_analysis_active = 0
            WHERE user_id = ? AND id = ?
            """,
            (user_id, item_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM vault_items WHERE user_id = ? AND id = ?",
            (user_id, item_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def count_items(user_id: int | None = None) -> int:
        conn = get_connection()
        if user_id is None:
            row = conn.execute("SELECT COUNT(*) AS n FROM vault_items").fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS n FROM vault_items WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
        return int(row["n"] or 0)

    @staticmethod
    def count_folders(user_id: int | None = None) -> int:
        conn = get_connection()
        if user_id is None:
            row = conn.execute("SELECT COUNT(*) AS n FROM vault_folders").fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS n FROM vault_folders WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
        return int(row["n"] or 0)

    @staticmethod
    def list_links(user_id: int, *, domain: str | None = None, limit: int = 50):
        return VaultService.search_items(
            user_id=user_id,
            query="",
            kind="link",
            domain=domain,
            include_archived=False,
            limit=limit,
        )

    @staticmethod
    def list_untagged(user_id: int, *, limit: int = 50):
        return VaultService.search_items(
            user_id=user_id,
            query="",
            untagged=True,
            include_archived=False,
            limit=limit,
        )

    @staticmethod
    def list_today(user_id: int, *, limit: int = 50):
        return VaultService.search_items(
            user_id=user_id,
            query="",
            today=True,
            include_archived=False,
            limit=limit,
        )

    @staticmethod
    def review_candidates(user_id: int, *, limit: int = 5):
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT i.*
            FROM vault_items i
            JOIN vault_folders f ON f.id = i.folder_id
            WHERE i.user_id = ?
              AND f.archived_at IS NULL
              AND (
                    i.manual_tag IS NULL
                 OR TRIM(i.manual_tag) = ''
                 OR f.name = ?
              )
            ORDER BY
                CASE WHEN i.manual_tag IS NULL OR TRIM(i.manual_tag) = '' THEN 0 ELSE 1 END,
                i.created_at ASC,
                i.id ASC
            LIMIT ?
            """,
            (user_id, VaultService.DEFAULT_FOLDER_NAME, limit),
        ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def source_stats(user_id: int, *, limit: int = 30):
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT
                COALESCE(NULLIF(source_chat_title, ''), NULLIF(sender_username, ''), NULLIF(sender_name, ''), 'direct') AS source,
                COUNT(*) AS total,
                MAX(created_at) AS last_at
            FROM vault_items
            WHERE user_id = ?
            GROUP BY source
            ORDER BY total DESC, last_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def source_items(user_id: int, source_query: str, *, limit: int = 50):
        like = f"%{source_query.lower().lstrip('@')}%"
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT *
            FROM vault_items
            WHERE user_id = ?
              AND (
                    LOWER(COALESCE(source_chat_title, '')) LIKE ?
                 OR LOWER(COALESCE(sender_username, '')) LIKE ?
                 OR LOWER(COALESCE(sender_name, '')) LIKE ?
              )
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, like, like, like, limit),
        ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def get_or_create_collection(user_id: int, name: str):
        name = (name or "").strip()
        if not name:
            return None
        conn = get_connection()
        conn.execute(
            """
            INSERT OR IGNORE INTO collections (user_id, name)
            VALUES (?, ?)
            """,
            (user_id, name),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM collections WHERE user_id = ? AND name = ?",
            (user_id, name),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def list_collections(user_id: int):
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT c.*, COUNT(ci.item_id) AS item_count
            FROM collections c
            LEFT JOIN collection_items ci ON ci.collection_id = c.id
            WHERE c.user_id = ?
            GROUP BY c.id
            ORDER BY c.name COLLATE NOCASE ASC
            """,
            (user_id,),
        ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def get_collection(user_id: int, collection_id: int):
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM collections WHERE user_id = ? AND id = ?",
            (user_id, collection_id),
        ).fetchone()
        conn.close()
        return row

    @staticmethod
    def add_item_to_collection(user_id: int, item_id: int, collection_name: str):
        item = VaultService.get_item(user_id, item_id)
        if not item:
            return None
        collection = VaultService.get_or_create_collection(user_id, collection_name)
        if not collection:
            return None
        conn = get_connection()
        conn.execute(
            """
            INSERT OR IGNORE INTO collection_items (collection_id, item_id)
            VALUES (?, ?)
            """,
            (collection["id"], item_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM collections WHERE id = ?", (collection["id"],)).fetchone()
        conn.close()
        return row

    @staticmethod
    def collection_items(user_id: int, collection_name: str, *, limit: int = 100):
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT i.*
            FROM vault_items i
            JOIN collection_items ci ON ci.item_id = i.id
            JOIN collections c ON c.id = ci.collection_id
            WHERE c.user_id = ? AND LOWER(c.name) = LOWER(?)
            ORDER BY ci.created_at DESC, i.id DESC
            LIMIT ?
            """,
            (user_id, collection_name.strip(), limit),
        ).fetchall()
        conn.close()
        return rows

    def clear_folder(user_id: int, folder_id: int):
        conn = get_connection()
        conn.execute(
            """
            DELETE FROM vault_items
            WHERE user_id = ? AND folder_id = ?
            """,
            (user_id, folder_id),
        )
        conn.commit()
        conn.close()
