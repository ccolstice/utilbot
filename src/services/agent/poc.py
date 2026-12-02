from __future__ import annotations

import json
import uuid

from src.services.agent.agent_client import AgentClient
from src.services.agent.budget import AGENT_TASK_LOCK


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


async def _run_agent_function_poc_locked(client: AgentClient, user_id: int) -> str:
    request_id = uuid.uuid4().hex
    expected = f"secretary-agent-poc-{uuid.uuid4().hex[:10]}"
    input_items = [
        {"role": "developer", "content": "Call agent_test_echo exactly once with the exact test value from the user, then report the returned value in one short sentence."},
        {"role": "user", "content": f"Call agent_test_echo with this exact value: {expected}"},
    ]
    call_count = 0
    seen_call_ids: set[str] = set()

    for _ in range(3):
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
            text = result["text"].strip()
            if not text:
                raise RuntimeError("SIWC completed the function call but returned no final text.")
            return text

        if len(calls) != 1:
            raise RuntimeError("SIWC function-calling PoC expected exactly one function call in a model turn.")
        input_items.extend(result["output_items"])
        call = calls[0]
        call_count += 1
        call_id = call.get("call_id")
        if call_count > 1 or call.get("name") != "agent_test_echo" or not call_id:
            raise RuntimeError("SIWC returned an unexpected or repeated function call.")
        if call_id in seen_call_ids:
            raise RuntimeError("SIWC repeated a function call_id; refusing to execute it again.")
        seen_call_ids.add(call_id)
        try:
            arguments = json.loads(call["arguments"])
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("SIWC returned invalid function arguments.") from exc
        if not isinstance(arguments, dict) or set(arguments) != {"text"} or arguments["text"] != expected:
            raise RuntimeError("SIWC called agent_test_echo with unexpected arguments.")

        # This is the only local function: it has no external side effects.
        output = {"echo": arguments["text"]}
        input_items.append({
            "type": "function_call_output",
            "call_id": call_id,
            "output": json.dumps(output, ensure_ascii=False, separators=(",", ":")),
        })

    raise RuntimeError("SIWC function-calling PoC exceeded three model turns.")


async def run_agent_function_poc(client: AgentClient, user_id: int) -> str:
    async with AGENT_TASK_LOCK:
        return await _run_agent_function_poc_locked(client, user_id)
