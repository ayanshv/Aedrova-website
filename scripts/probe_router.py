"""Opt-in two-turn synthetic smoke test. Does not read projects or execute model output."""

import argparse
import json
import os
from decimal import Decimal

import httpx

from aedrova_site import openrouter as router


def probe(client, key, model_id, effort):
    model = {
        **router.MODELS[model_id],
        "router_id": model_id,
        "reasoning_efforts": [effort] if effort else [],
    }
    if not model["available"] or "tools" not in model["parameters"]:
        raise ValueError("Model is unavailable or lacks tools")
    if effort and "reasoning" not in model["parameters"]:
        raise ValueError("Reasoning is not advertised")
    items = [
        {"role": "user", "content": "Look up the build status exactly once, then give its code."}
    ]
    tool = {
        "type": "function",
        "name": "build_status",
        "description": "Return the build code.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": True,
    }
    total = Decimal(0)
    for n in range(2):
        body = {"input": items, "max_output_tokens": 2048, "stream": True}
        if n == 0:
            body.update(tools=[tool], tool_choice="required")
        else:
            body["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "status",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                        "additionalProperties": False,
                    },
                }
            }
        wire = router.payload(model, body, effort)
        result = None
        with client.stream(
            "POST", router.URL, headers={"Authorization": "Bearer " + key}, json=wire
        ) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                    continue
                event = json.loads(line[5:])
                if event.get("type") == "response.completed":
                    result = event["response"]
        if not result or result.get("status") != "completed" or result.get("model") != model_id:
            raise ValueError("Missing completion or model identity mismatch")
        charge = router.charge(result.get("usage"))
        if charge is None:
            raise ValueError("Missing metering")
        total += Decimal(charge) / 1000000
        output = result["output"]
        if n == 0:
            calls = [item for item in output if item.get("type") == "function_call"]
            if (
                len(calls) != 1
                or calls[0]["name"] != "build_status"
                or json.loads(calls[0]["arguments"]) != {}
            ):
                raise ValueError("Incorrect function call")
            items.extend(output)
            items.append(
                {"type": "function_call_output", "call_id": calls[0]["call_id"], "output": "B-7419"}
            )
        else:
            answer = "".join(
                p["text"]
                for item in output
                if item.get("type") == "message"
                for p in item["content"]
                if p.get("type") == "output_text"
            )
            if json.loads(answer) != {"code": "B-7419"}:
                raise ValueError("Tool result or schema validation failed")
    return str(total)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", choices=router.MODELS)
    parser.add_argument("--effort", choices=router.EFFORTS)
    parser.add_argument("--live", action="store_true", help="Make two billable requests")
    args = parser.parse_args()
    key = os.environ.get("AEDROVA_OPENROUTER_KEY", "").strip()
    if not args.live or not key:
        parser.error("Requires --live and AEDROVA_OPENROUTER_KEY. No model called.")
    with httpx.Client(timeout=120, follow_redirects=False, trust_env=False) as client:
        print(
            args.model,
            "smoke test passed, reported USD",
            probe(client, key, args.model, args.effort),
        )
