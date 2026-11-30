from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.services.agent.agent_client import AgentClient
from src.services.agent.poc import run_agent_function_poc


async def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    url = os.getenv("CHATGPT_AGENT_URL", "").strip()
    token = os.getenv("CHATGPT_AGENT_TOKEN", "").strip()
    try:
        user_id = int(os.getenv("SECRETARY_OWNER_USER_ID", "0"))
    except ValueError:
        user_id = 0
    if not url or not token or user_id <= 0:
        print("Set CHATGPT_AGENT_URL, CHATGPT_AGENT_TOKEN, and SECRETARY_OWNER_USER_ID in the service environment.")
        return 2

    client = AgentClient(url, token)
    text = await run_agent_function_poc(client, user_id)
    print(text)
    print("PASS: exactly one agent_test_echo function call and a final SIWC response")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        print(f"PoC failed: {exc}")
        raise SystemExit(1)
