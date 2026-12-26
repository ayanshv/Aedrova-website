"""How many input tokens a model request may use, measured before it is sent.

The router has no endpoint that counts tokens, and most of its models publish no tokenizer, so
the service works out two figures from the request itself:

- `estimate` prices the hold and checks the plan's input limit. It is set above what a real
  tokenizer gives for prose, code, JSON and other languages.
- `ceiling` checks the model's own context window. A token always covers at least one byte of
  text, so a request that passes cannot overflow the window whatever the tokenizer does.
"""

import base64
import json
import math
import re

# Text the provider adds: the tool-use system prompt (up to 804 tokens on Claude) and separators.
FIXED_TOKENS = 1024
ITEM_TOKENS = 16  # role and boundary markers around one message or tool
VALUE_TOKENS = 3  # quotes, colon and comma around one JSON key or value
CEILING_SPARE = 8192

# Unbroken runs such as base64 and hashes come close to one token a character.
PIECES = re.compile(
    r"(?P<dense>[A-Za-z0-9+/=]{24,})"
    r"|(?P<word>[A-Z]?[a-z]+|[A-Z]+)"
    r"|(?P<joined> (?=[^\d\s]))"  # one space is part of the next word, but not of a digit
    r"|(?P<space>[ \t]+)"
    r"|(?P<line>[\r\n]+)"
    r"|(?P<other>[^\x00-\x7f]+)"
    r"|(?P<symbol>[\x00-\x7f])"
)

# Vision models bill by area. The densest published grid is one token for each 28 px square, and
# OpenAI multiplies its patches by 1.2. Some models bill a small image at a fixed size.
IMAGE_PATCH = 28
IMAGE_MULTIPLIER = 1.2
IMAGE_MINIMUM = 2500
# A model's private reasoning comes back encrypted, and is billed as the reasoning inside it. In
# saved builds that was one token for every 28 to 104 characters.
SEALED_CHARACTERS = 3
PNG_PREFIX = "data:image/png;base64,"
PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def text_tokens(value):
    total = 0
    for piece in PIECES.finditer(value):
        kind, size = piece.lastgroup, piece.end() - piece.start()
        if kind == "word":
            total += math.ceil(size / 3)
        elif kind == "space":
            total += math.ceil(size / 4)
        elif kind == "joined":
            continue
        elif kind == "line":
            total += math.ceil(size / 2)
        elif kind == "other":
            total += len(piece.group().encode("utf-8", "surrogatepass"))
        else:
            total += size
    return total


def image_tokens(item):
    """The most a PNG image item can cost, or None when it is not one we can read."""
    url = item.get("image_url")
    if item.get("type") != "input_image" or not isinstance(url, str):
        return None
    if not url.startswith(PNG_PREFIX):
        return None
    try:
        start = base64.b64decode(url[len(PNG_PREFIX) : len(PNG_PREFIX) + 32], validate=True)
    except ValueError:
        return None
    if len(start) < 24 or not start.startswith(PNG_HEADER):
        return None
    width, height = (int.from_bytes(start[i : i + 4], "big") for i in (16, 20))
    patches = math.ceil(width / IMAGE_PATCH) * math.ceil(height / IMAGE_PATCH)
    return max(IMAGE_MINIMUM, math.ceil(patches * IMAGE_MULTIPLIER))


def sealed_tokens(value):
    return math.ceil(len(value) / SEALED_CHARACTERS)


def sealed(item):
    """The tokens counted for the encrypted reasoning in one history item."""
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return 0
    value = item.get("encrypted_content")
    return sealed_tokens(value) if isinstance(value, str) else 0


def added(items):
    """The estimate for history items on their own, without the fixed allowance."""
    return estimate({"input": items}) - FIXED_TOKENS


def estimate(body):
    """A conservative token count for a request body."""
    total = FIXED_TOKENS
    for key in ("input", "messages", "tools"):
        if isinstance(body.get(key), list):
            total += ITEM_TOKENS * len(body[key])
    stack = [body]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            image = image_tokens(value)
            if image is not None:
                total += image
                continue
            private = sealed(value)
            for key, item in value.items():
                total += VALUE_TOKENS + text_tokens(key)
                if private and key == "encrypted_content":
                    total += VALUE_TOKENS + private
                    continue
                stack.append(item)
        elif isinstance(value, list):
            stack.extend(value)
        else:
            text = value if isinstance(value, str) else json.dumps(value)
            total += VALUE_TOKENS + text_tokens(text)
    return total


def ceiling(body):
    """More tokens than any tokenizer could make of a request body."""
    images = 0

    def without_images(value):
        nonlocal images
        if isinstance(value, dict):
            image = image_tokens(value)
            if image is not None:
                images += image
                return None
            return {key: without_images(item) for key, item in value.items()}
        if isinstance(value, list):
            return [without_images(item) for item in value]
        return value

    text = json.dumps(without_images(body), ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8", "surrogatepass")) + images + CEILING_SPARE
