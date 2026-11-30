from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.services.agent.agent_client import AgentClient


TOOLS = [{
    "type": "function",
    "name": "agent_test_echo",
    "description": "Return the exact text provided. This is a harmless proof-of-concept function.",
    "parameters": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "Text to echo back."}},
        "required": ["text"],
        "additionalProperties": False,
    },
    "strict": True,
}]


async def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    url = os.getenv("CHATGPT_AGENT_URL", "").strip()
    token = os.getenv("CHATGPT_AGENT_TOKEN", "").strip()
    try:
        user_id = int(os.getenv("SECRETARY_OWNER_USER_ID", "0"))
    except ValueError:
        user_id = 0
    if not url or not token or user_id <= 0:
        print("Set CHATGPT_AGENT_URL, CHATGPT_AGENT_TOKEN, and SECRETARY_OWNER_USER_ID in the local environment.")
        return 2

    client = AgentClient(url, token)
    request_id = uuid.uuid4().hex
    expected = f"secretary-agent-poc-{uuid.uuid4().hex[:10]}"
    input_items = [
        {"role": "developer", "content": "For this proof-of-concept, call agent_test_echo exactly once with the exact test value from the user, then report the returned value in one short sentence."},
        {"role": "user", "content": f"Call agent_test_echo with this exact value: {expected}"},
    ]
    call_count = 0
    seen_call_ids: set[str] = set()
    for _ in range(5):
        result = await client.respond(
            user_id=user_id,
            request_id=request_id,
            input_items=input_items,
            tools=TOOLS,
            reasoning_effort="low",
        )
        calls = result["tool_calls"]
        if not calls:
            if call_count != 1:
                raise RuntimeError(
                    "SIWC function-calling PoC expected exactly one agent_test_echo call; "
                    f"received {call_count}."
                )
            print(result["text"])
            print(f"PASS: {call_count} function call(s), request_id={request_id}")
            return 0

        if len(calls) != 1:
            raise RuntimeError("SIWC function-calling PoC expected exactly one function call in a model turn.")
        input_items.extend(result["output_items"])
        for call in calls:
            call_count += 1
            call_id = call.get("call_id")
            if call_count > 1 or call.get("name") != "agent_test_echo" or not call_id:
                raise RuntimeError("SIWC returned an unexpected function call.")
            if call_id in seen_call_ids:
                raise RuntimeError("SIWC repeated a function call_id; refusing to execute it again.")
            seen_call_ids.add(call_id)
            try:
                arguments = json.loads(call["arguments"])
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("SIWC returned invalid function arguments.") from exc
            if not isinstance(arguments, dict) or set(arguments) != {"text"} or arguments["text"] != expected:
                raise RuntimeError("SIWC called agent_test_echo with unexpected arguments.")
            output = {"echo": arguments["text"]}
            input_items.append({
                "type": "function_call_output",
                "call_id": call["call_id"],
                "output": json.dumps(output, ensure_ascii=False, separators=(",", ":")),
            })

    raise RuntimeError("SIWC function-calling PoC exceeded five model turns.")


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        print(f"PoC failed: {exc}")
        raise SystemExit(1)
