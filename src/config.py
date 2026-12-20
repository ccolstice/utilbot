from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str | None) -> set[int]:
    if not raw:
        return set()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            continue
    return out


def _env_bool(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(slots=True)
class Settings:
    bot_token: str
    secretary_bot_token: str
    secretary_owner_user_id: int
    allowed_user_ids: set[int]
    owner_user_ids: set[int]
    database_path: Path
    host: str
    port: int
    enable_file_log: bool
    render_free_mode: bool
    backup_interval_hours: int
    chatgpt_ocr_url: str
    chatgpt_ocr_token: str
    chatgpt_ai_url: str
    chatgpt_ai_token: str
    chatgpt_agent_url: str
    chatgpt_agent_token: str
    agent_enabled: bool
    agent_allow_replies: bool
    agent_allow_reactions: bool
    secretary_agent_poc_enabled: bool
    telethon_readonly_poc_enabled: bool
    telethon_api_id: int
    telethon_api_hash: str
    agent_session_encryption_key: str
    groq_api_key: str
    bot_role: str = "combined"


def get_settings() -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    role = os.getenv("BOT_ROLE", "combined").strip().lower()
    if role not in {"combined", "utilbot", "secretary"}:
        raise RuntimeError("BOT_ROLE must be combined, utilbot or secretary")
    if role != "secretary" and not bot_token:
        raise RuntimeError("BOT_TOKEN is not set")

    if (role != "combined" and os.getenv("RENDER") and
            os.getenv("DATABASE_BACKEND", "sqlite").strip().lower() != "turso"):
        raise RuntimeError("Split Render services require DATABASE_BACKEND=turso to use the existing shared database.")

    db_path = Path(os.getenv("DATABASE_PATH", "data/bot.sqlite3"))
    if os.getenv("DATABASE_BACKEND", "sqlite").strip().lower() == "sqlite":
        db_path.parent.mkdir(parents=True, exist_ok=True)

    render_free_mode = _env_bool("RENDER_FREE_MODE", "0")
    allowed_user_ids = _parse_ids(os.getenv("ALLOWED_USER_IDS"))
    owner_user_ids = _parse_ids(os.getenv("OWNER_USER_IDS"))
    secretary_bot_token = os.getenv("SECRETARY_BOT_TOKEN", "").strip()
    secretary_owner_user_id = _env_int("SECRETARY_OWNER_USER_ID", 0)
    if role == "utilbot":
        secretary_bot_token = ""
        secretary_owner_user_id = 0
    elif role == "secretary":
        if not secretary_bot_token:
            raise RuntimeError("BOT_ROLE=secretary requires SECRETARY_BOT_TOKEN")
        bot_token = ""
        owner_user_ids = {secretary_owner_user_id}
        allowed_user_ids = set()
    if secretary_bot_token and secretary_owner_user_id <= 0:
        raise RuntimeError("SECRETARY_BOT_TOKEN requires SECRETARY_OWNER_USER_ID.")
    chatgpt_ocr_url = os.getenv("CHATGPT_OCR_URL", "").strip().rstrip("/")
    chatgpt_ocr_token = os.getenv("CHATGPT_OCR_TOKEN", "").strip()
    chatgpt_ai_url = os.getenv("CHATGPT_AI_URL", "").strip().rstrip("/")
    chatgpt_ai_token = os.getenv("CHATGPT_AI_TOKEN", "").strip()
    chatgpt_agent_url = os.getenv("CHATGPT_AGENT_URL", "").strip().rstrip("/")
    chatgpt_agent_token = os.getenv("CHATGPT_AGENT_TOKEN", "").strip()
    agent_enabled = _env_bool("AGENT_ENABLED", "0")
    agent_allow_replies = _env_bool("AGENT_ALLOW_REPLIES", "0")
    agent_allow_reactions = _env_bool("AGENT_ALLOW_REACTIONS", "0")
    secretary_agent_poc_enabled = _env_bool("SECRETARY_AGENT_POC_ENABLED", "0")
    telethon_readonly_poc_enabled = _env_bool("TELETHON_READONLY_POC_ENABLED", "0")
    telethon_api_id = _env_int("TELETHON_API_ID", 0)
    telethon_api_hash = os.getenv("TELETHON_API_HASH", "").strip()
    agent_session_encryption_key = os.getenv("AGENT_SESSION_ENCRYPTION_KEY", "").strip()
    if role == "utilbot":
        agent_enabled = agent_allow_replies = agent_allow_reactions = False
        secretary_agent_poc_enabled = telethon_readonly_poc_enabled = False
        chatgpt_agent_url = chatgpt_agent_token = agent_session_encryption_key = telethon_api_hash = ""
        telethon_api_id = 0
    if role == "secretary":
        chatgpt_ocr_url = chatgpt_ocr_token = ""
    if telethon_readonly_poc_enabled:
        if secretary_owner_user_id <= 0:
            raise RuntimeError("TELETHON_READONLY_POC_ENABLED requires SECRETARY_OWNER_USER_ID.")
        if telethon_api_id <= 0 or not telethon_api_hash:
            raise RuntimeError("TELETHON_READONLY_POC_ENABLED requires TELETHON_API_ID and TELETHON_API_HASH.")
    groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
    if bool(chatgpt_ocr_url) != bool(chatgpt_ocr_token):
        raise RuntimeError("Set both CHATGPT_OCR_URL and CHATGPT_OCR_TOKEN to enable OCR.")
    if chatgpt_ocr_url and not chatgpt_ocr_url.startswith("https://"):
        raise RuntimeError("CHATGPT_OCR_URL must use HTTPS.")
    if bool(chatgpt_ai_url) != bool(chatgpt_ai_token):
        raise RuntimeError("Set both CHATGPT_AI_URL and CHATGPT_AI_TOKEN to enable AI processing.")
    if chatgpt_ai_url and not chatgpt_ai_url.startswith("https://"):
        raise RuntimeError("CHATGPT_AI_URL must use HTTPS.")
    if bool(chatgpt_agent_url) != bool(chatgpt_agent_token):
        raise RuntimeError("Set both CHATGPT_AGENT_URL and CHATGPT_AGENT_TOKEN to enable the Secretary Agent.")
    if chatgpt_agent_url:
        parsed_agent_url = urlsplit(chatgpt_agent_url)
        local_http = parsed_agent_url.scheme == "http" and parsed_agent_url.hostname in {"127.0.0.1", "localhost", "::1"}
        if parsed_agent_url.username or parsed_agent_url.password or not parsed_agent_url.hostname or (parsed_agent_url.scheme != "https" and not local_http):
            raise RuntimeError("CHATGPT_AGENT_URL must use HTTPS except for local loopback testing.")

    if render_free_mode and not allowed_user_ids and not owner_user_ids:
        raise RuntimeError(
            "RENDER_FREE_MODE=1 requires ALLOWED_USER_IDS or OWNER_USER_IDS. "
            "Refusing to start an open bot in production."
        )

    return Settings(
        bot_role=role,
        bot_token=bot_token,
        secretary_bot_token=secretary_bot_token,
        secretary_owner_user_id=secretary_owner_user_id,
        allowed_user_ids=allowed_user_ids,
        owner_user_ids=owner_user_ids,
        database_path=db_path,
        host=os.getenv("HOST", "0.0.0.0"),
        port=_env_int("PORT", 8080),
        enable_file_log=_env_bool("ENABLE_FILE_LOG", "0"),
        render_free_mode=render_free_mode,
        backup_interval_hours=max(24, min(_env_int("BACKUP_INTERVAL_HOURS", 24), 48)),
        chatgpt_ocr_url=chatgpt_ocr_url,
        chatgpt_ocr_token=chatgpt_ocr_token,
        chatgpt_ai_url=chatgpt_ai_url,
        chatgpt_ai_token=chatgpt_ai_token,
        chatgpt_agent_url=chatgpt_agent_url,
        chatgpt_agent_token=chatgpt_agent_token,
        agent_enabled=agent_enabled,
        agent_allow_replies=agent_allow_replies,
        agent_allow_reactions=agent_allow_reactions,
        secretary_agent_poc_enabled=secretary_agent_poc_enabled,
        telethon_readonly_poc_enabled=telethon_readonly_poc_enabled,
        telethon_api_id=telethon_api_id,
        telethon_api_hash=telethon_api_hash,
        agent_session_encryption_key=agent_session_encryption_key,
        groq_api_key=groq_api_key,
    )
