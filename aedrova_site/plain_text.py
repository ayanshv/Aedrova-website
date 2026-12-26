"""Terminal control characters in the text of a model request.

A build sends back what its commands printed, and a live terminal prints backspaces, bells and
colour codes. They are spelled out the way a terminal shows them (a backspace becomes ^H), so
nothing is erased, joined or hidden, and the model provider gets ordinary text. Only fields that
carry text are changed. Names, ids, types and keys never need one, so there it is refused.
"""

import json
import re

UNSAFE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
TEXT_FIELDS = {"text", "content", "output", "input", "instructions", "arguments", "system"}


def unsafe(text):
    """True when the text holds a control character other than tab and line endings."""
    return bool(CONTROL.search(text))


def visible(text):
    """The text with every control character spelled out and every half character replaced."""
    if not UNSAFE.search(text):
        return text
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return CONTROL.sub(lambda found: "^" + chr(ord(found[0]) + 64), text)


def clean_request(body):
    """A model request with its text made safe, and whether anything changed."""
    changed = False

    def text(value):
        nonlocal changed
        result = visible(value)
        changed = changed or result != value
        return result

    def everything(value):
        if isinstance(value, str):
            return text(value)
        if isinstance(value, list):
            return [everything(part) for part in value]
        if isinstance(value, dict):
            return {key: everything(part) for key, part in value.items()}
        return value

    def fields(value, carries_text=False):
        if isinstance(value, str):
            return text(value) if carries_text else value
        if isinstance(value, list):
            return [fields(part, carries_text) for part in value]
        if isinstance(value, dict):
            tool_arguments = value.get("type") == "tool_use"
            return {
                key: everything(part)
                if tool_arguments and key == "input"
                else fields(part, key in TEXT_FIELDS)
                for key, part in value.items()
            }
        return value

    return fields(body), changed


def dump(value):
    """JSON bytes for a parsed request, never larger than the request they came from."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8", "surrogatepass")
