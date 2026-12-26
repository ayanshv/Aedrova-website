"""Bound request bodies even when a client omits Content-Length."""

import asyncio
import json
import math

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse

from aedrova_site import discovery, plain_text

MALFORMED = "Malformed request or excessive nesting. Check your input."
CONTROL_CHARACTER = (
    "Malformed request: a field holds a hidden control character. Remove it and send it again."
)


class ControlCharacter(ValueError):
    pass


def reject_constant(_value):
    raise ValueError("Non-finite JSON number")


def strings_with_controls(value):
    """True when any key or value holds a control character. The value is already bounded."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if plain_text.unsafe(item):
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


class BodyLimit:
    def __init__(self, app, maximum=8 * 1024 * 1024):
        self.app, self.maximum = app, maximum

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            await self.app(scope, receive, send)
            return
        maximum = (
            self.maximum
            if scope["path"].startswith("/gateway/")
            else (
                2 * 1024 * 1024
                if scope["path"] == "/api/meetings/transcript/confirm"
                else (
                    1281000
                    if scope["path"] == "/api/chat/speech"
                    else (
                        512 * 1024
                        if scope["path"] == "/api/meetings/speech"
                        else (1024 * 1024 if scope["path"] == "/stripe/webhook" else 64 * 1024)
                    )
                )
            )
        )
        chunks, length = [], 0
        try:
            async with asyncio.timeout(30):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    length += len(chunk)
                    if length > maximum:
                        await JSONResponse({"error": "Request too large."}, status_code=413)(
                            scope, receive, send
                        )
                        return
                    chunks.append(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            await JSONResponse(
                {"error": "Request upload timed out. Retry when connected."}, status_code=408
            )(scope, receive, send)
            return
        body = b"".join(chunks)
        chunks.clear()
        headers = dict(scope.get("headers", []))
        media_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        gateway = scope["path"].startswith("/gateway/")
        if (
            media_type == b"application/json"
            or (media_type.startswith(b"application/") and media_type.endswith(b"+json"))
            or gateway
        ):
            try:
                value = json.loads(body, parse_constant=reject_constant)
                pending = [(value, 0)]
                count = 0
                unsafe = False
                while pending:
                    item, depth = pending.pop()
                    count += 1
                    if isinstance(item, float) and not math.isfinite(item):
                        raise ValueError("Non-finite JSON number")
                    if depth > 64 or count > 20000:
                        raise ValueError("structure")
                    if isinstance(item, str) and plain_text.UNSAFE.search(item):
                        unsafe = True
                    if isinstance(item, dict):
                        pending.extend((entry, depth + 1) for entry in item.keys())
                        pending.extend((entry, depth + 1) for entry in item.values())
                    elif isinstance(item, list):
                        pending.extend((entry, depth + 1) for entry in item)
                if unsafe:
                    # What a command printed may hold them. Everything else stays strict.
                    if gateway:
                        value, changed = plain_text.clean_request(value)
                        if changed:
                            body = plain_text.dump(value)
                    if strings_with_controls(value):
                        raise ControlCharacter
            except (ValueError, RecursionError, UnicodeError) as error:
                refused = isinstance(error, ControlCharacter)
                await JSONResponse(
                    {"error": CONTROL_CHARACTER if refused else MALFORMED},
                    status_code=403 if gateway else 422,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
                return
        supplied = False

        async def buffered():
            nonlocal supplied
            if not supplied:
                supplied = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, buffered, send)


class ResponseHeaders:
    """Protect early rejects and unmatched routes as well as successful handlers."""

    def __init__(self, app, config):
        self.app, self.config = app, config

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def protected(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers["X-Frame-Options"] = "DENY"

                headers.setdefault(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "img-src 'self' data:; font-src 'self'; media-src 'self'; "
                    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
                    "form-action 'self'",
                )
                headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                path = scope.get("path", "")
                if not path.startswith("/static/") or message["status"] >= 400:
                    headers["Cache-Control"] = "no-store"
                if (
                    message["status"] >= 400
                    or not discovery.public_deployment(self.config)
                    or path
                    not in {
                        *discovery.PUBLIC_PAGES,
                        *discovery.PUBLIC_ICONS,
                        "/robots.txt",
                        "/llms.txt",
                        "/sitemap.xml",
                    }
                ):
                    headers["X-Robots-Tag"] = "noindex"
                if self.config.production:
                    headers["Strict-Transport-Security"] = "max-age=31536000"
            await send(message)

        await self.app(scope, receive, protected)
