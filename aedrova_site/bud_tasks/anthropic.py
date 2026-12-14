"""Adapt the Bud task loop's tool history to Anthropic Messages."""

import json


def messages(items):
    result = []
    for item in items:
        kind = item.get("type", "message")
        if kind == "function_call":
            role = "assistant"
            blocks = [
                {
                    "type": "tool_use",
                    "id": item["call_id"],
                    "name": item["name"],
                    "input": json.loads(item["arguments"]),
                }
            ]
        elif kind == "function_call_output":
            role = "user"
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": item["call_id"],
                    "content": item["output"],
                }
            ]
        elif kind == "reasoning":
            if not item.get("anthropic_thinking"):
                continue
            role = "assistant"
            blocks = item["anthropic_thinking"]
        elif kind == "message":
            role = item.get("role", "user")
            content = item["content"]
            if isinstance(content, str):
                blocks = [{"type": "text", "text": content}]
            else:
                blocks = [
                    {"type": "text", "text": block["text"]}
                    for block in content
                    if block.get("text")
                ]
        else:
            continue
        if not blocks:
            continue
        if result and result[-1]["role"] == role:
            result[-1]["content"].extend(blocks)
        else:
            result.append({"role": role, "content": list(blocks)})
    return result


def normalise(payload):
    if payload.get("stop_reason") not in ("end_turn", "tool_use", "stop_sequence"):
        return {"status": "incomplete", "usage": payload.get("usage", {})}
    items = []
    for block in payload["content"]:
        kind = block["type"]
        if kind in ("thinking", "redacted_thinking"):
            items.append({"type": "reasoning", "anthropic_thinking": [block]})
        elif kind == "text":
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": block["text"]}],
                }
            )
        elif kind == "tool_use":
            items.append(
                {
                    "type": "function_call",
                    "call_id": block["id"],
                    "name": block["name"],
                    "arguments": json.dumps(block["input"]),
                }
            )
    return {"status": "completed", "usage": payload["usage"], "output": items}
