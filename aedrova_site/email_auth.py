"""Server-side email authentication for the website address and password forms."""

import base64
import hashlib
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from aedrova_site.policy import PLAN_POLICY
from aedrova_site.services import IdentityRejected, random_token
from aedrova_site.store import Denied, RateLimited

BROWSER_SESSION = 3600
REMEMBER_SESSION = 30 * 86400
PLAN_SESSION = 7 * 86400
RECOVERY_SESSION = 600
PLAN_COOKIE = "aedrova_plan"
RECOVERY_COOKIE = "aedrova_recovery"

ERRORS = {
    "credentials": "That email and password don’t match. Try again or reset your password.",
    "unconfirmed": "Confirm your email first. We sent you a link when you signed up.",
    "rate": "Too many attempts. Wait a minute and try again.",
    "provider": "Sign-in didn’t finish. Please try again.",
    "validation": "Check your name, email and password, and agree to the terms to continue.",
    "confirmed": "This confirmation link expired or was already used. Try signing in again.",
    "reset": "This reset link expired or was already used. Request a new link to continue.",
    "password": "Use at least 8 characters for your new password.",
}


def normalize_plan(value):
    plan = {"monthly": "pro_monthly", "annual": "power_annual"}.get(value, value)
    return plan if plan in PLAN_POLICY or plan == "free" else ""


def destination(path, plan="", **params):
    if plan and plan != "free":
        params["plan"] = plan
    return path + ("?" + urlencode(params) if params else "")


def redirect(path, plan="", **params):
    return RedirectResponse(destination(path, plan, **params), status_code=303)


def secure_cookies(config):
    return config.production or config.origin.startswith("https://")


def set_cookie(response, config, key, value, *, lifetime=None, path="/"):
    response.set_cookie(
        key,
        value,
        max_age=lifetime,
        httponly=True,
        secure=secure_cookies(config),
        samesite="lax",
        path=path,
    )


def session_response(
    store, identity, config, result, target, *, persistent=BROWSER_SESSION, email_auth=False
):
    access = result["access_token"]
    user = identity.user(access)
    token = random_token()
    payload = {"access_token": access, "user": user["id"], "csrf": random_token()}
    if email_auth and result.get("refresh_token"):
        payload.update(
            refresh_token=result["refresh_token"],
            access_expires=time.time() + int(result.get("expires_in", BROWSER_SESSION)),
        )
    store.session(token, payload, lifetime=persistent or BROWSER_SESSION)
    response = redirect(target)
    set_cookie(response, config, "aedrova_session", token, lifetime=persistent)
    return response


def refresh_access(identity, store, token, session):
    if not session.get("refresh_token") or session["access_expires"] > time.time() + 30:
        return session["access_token"]

    def refresh(current):
        if current["access_expires"] > time.time() + 30:
            return current
        result = identity.request(
            "/auth/v1/token?grant_type=refresh_token",
            method="POST",
            data={"refresh_token": current["refresh_token"]},
        )
        current.update(
            access_token=result["access_token"],
            refresh_token=result["refresh_token"],
            access_expires=time.time() + int(result.get("expires_in", BROWSER_SESSION)),
        )
        return current

    return store.update_session(token, refresh)["access_token"]


def auth_form(request, config, page, name, title, **context):
    csrf = request.cookies.get(csrf_cookie(config), "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,100}", csrf):
        csrf = random_token()
    response = page(
        request,
        name,
        title,
        csrf=csrf,
        email_auth_enabled=config.email_auth_enabled,
        **context,
    )
    # A no-referrer policy can serialize the Origin of a native form POST as null.
    response.headers["Referrer-Policy"] = "same-origin"
    set_cookie(response, config, csrf_cookie(config), csrf)
    return response


def csrf_cookie(config):
    return "__Host-aedrova_email_csrf" if secure_cookies(config) else "aedrova_email_csrf"


def install(app, config, store, identity, page):
    def available():
        if config.waitlist_only and not config.email_auth_enabled:
            return redirect("/waitlist")
        if not config.email_auth_enabled:
            raise HTTPException(404, "Not found.")
        return None

    def read_session(request, key):
        token = request.cookies.get(key, "")
        try:
            return token, store.session(token)
        except Denied:
            return "", {}

    def limit(request, email):
        address = request.client.host if request.client else "unknown"
        principal = hashlib.sha256(email.lower().encode()).hexdigest()
        store.rate_limit("email-auth:ip:" + address, limit=30)
        store.rate_limit(f"email-auth:{address}:{principal}", limit=10)

    async def post(request, operation):
        if (unavailable := available()) is not None:
            return unavailable
        if request.headers.get("origin", config.origin.rstrip("/")) != config.origin.rstrip("/"):
            raise HTTPException(403, "Refresh this page before submitting.")
        media_type = request.headers.get("content-type", "").split(";")[0]
        if media_type != "application/x-www-form-urlencoded":
            raise HTTPException(415, "Submit the form on the Aedrova website.")
        body = await request.body()
        if len(body) > 16_384:
            raise HTTPException(413, "Form is too large.")
        try:
            values = parse_qs(body.decode(), max_num_fields=16, keep_blank_values=True)
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(400, "Invalid form.") from exc
        form = {key: items[0] for key, items in values.items()}
        csrf = request.cookies.get(csrf_cookie(config), "")
        if not csrf or not secrets.compare_digest(csrf.encode(), form.get("csrf", "").encode()):
            raise HTTPException(403, "Refresh this page before submitting.")
        email = form.get("email", "").strip().lower()
        plan = normalize_plan(form.get("plan", ""))
        return await run_in_threadpool(operation, request, form, email, plan)

    def sign_in(request, form, email, plan):
        try:
            limit(request, email)
            password = form.get("password", "")
            if not valid_email(email) or not 0 < len(password) <= 1024:
                return redirect("/signin", plan, error="credentials")
            result = identity.request(
                "/auth/v1/token?grant_type=password",
                method="POST",
                data={"email": email, "password": password},
            )
            return session_response(
                store,
                identity,
                config,
                result,
                destination("/account", plan),
                persistent=REMEMBER_SESSION if form.get("remember") == "1" else None,
                email_auth=True,
            )
        except RateLimited:
            return redirect("/signin", plan, error="rate")
        except IdentityRejected as exc:
            return redirect(
                "/signin", plan, error="unconfirmed" if exc.unconfirmed else "credentials"
            )
        except (Denied, KeyError, TypeError):
            return redirect("/signin", plan, error="credentials")

    def sign_up(request, form, email, plan):
        try:
            limit(request, email)
        except RateLimited:
            return redirect("/signup", plan, error="rate")
        name, password = form.get("name", "").strip(), form.get("password", "")
        if (
            form.get("terms") != "1"
            or not 1 <= len(name) <= 80
            or not valid_email(email)
            or not valid_password(password)
        ):
            return redirect("/signup", plan, error="validation")
        verifier, challenge = pkce()
        target = confirm_target(config, plan)
        try:
            identity.request(
                "/auth/v1/signup?" + urlencode({"redirect_to": target}),
                method="POST",
                data={
                    "email": email,
                    "password": password,
                    "data": {"full_name": name},
                    "code_challenge": challenge,
                    "code_challenge_method": "s256",
                },
            )
        except Denied:
            # A duplicate account must see the same next screen.
            pass
        token = random_token()
        store.session(
            token,
            {"email": email, "plan": plan, "verifier": verifier},
            lifetime=PLAN_SESSION,
        )
        response = redirect("/signup/check-email", plan)
        set_cookie(response, config, PLAN_COOKIE, token, lifetime=PLAN_SESSION)
        return response

    def resend(request, _form, _email, plan):
        _, pending = read_session(request, PLAN_COOKIE)
        if not pending.get("email"):
            return redirect("/signup", plan)
        plan = pending["plan"]
        try:
            limit(request, pending["email"])
            identity.request(
                "/auth/v1/resend?" + urlencode({"redirect_to": confirm_target(config, plan)}),
                method="POST",
                data={"email": pending["email"], "type": "signup"},
            )
        except RateLimited:
            return redirect("/signup/check-email", plan, error="rate")
        except Denied:
            pass
        return redirect("/signup/check-email", plan, resent="1")

    def recover(request, _form, email, plan):
        try:
            limit(request, email)
            if valid_email(email):
                identity.request(
                    "/auth/v1/recover?"
                    + urlencode({"redirect_to": config.origin.rstrip("/") + "/auth/reset"}),
                    method="POST",
                    data={"email": email},
                )
        except RateLimited:
            return redirect("/signin", plan, error="rate")
        except Denied:
            pass
        return redirect("/signin", plan, recovery="1")

    @app.post("/auth/email/sign-in")
    async def email_sign_in(request: Request):
        return await post(request, sign_in)

    @app.post("/auth/email/sign-up")
    async def email_sign_up(request: Request):
        return await post(request, sign_up)

    @app.post("/auth/email/recover")
    async def email_recover(request: Request):
        return await post(request, recover)

    @app.post("/auth/email/resend")
    async def email_resend(request: Request):
        return await post(request, resend)

    @app.get("/signup/check-email")
    def check_email(request: Request):
        if (unavailable := available()) is not None:
            return unavailable
        _, pending = read_session(request, PLAN_COOKIE)
        if not pending.get("email"):
            return redirect("/signup", normalize_plan(request.query_params.get("plan", "")))
        resent = request.query_params.get("resent") == "1"
        message = "We sent another confirmation link." if resent else ""
        if request.query_params.get("error") == "rate":
            message = ERRORS["rate"]
        return auth_form(
            request,
            config,
            page,
            "auth-follow-up",
            "Check your email",
            follow_up="email",
            email=pending["email"],
            selected_plan=pending["plan"],
            message=message,
        )

    @app.get("/auth/confirmed")
    def confirmed(request: Request):
        if (unavailable := available()) is not None:
            return unavailable
        token, pending = read_session(request, PLAN_COOKIE)
        plan = normalize_plan(request.query_params.get("plan", "")) or pending.get("plan", "")
        code = request.query_params.get("code", "")
        try:
            if code and len(code) <= 2000 and pending.get("verifier"):
                result = identity.request(
                    "/auth/v1/token?grant_type=pkce",
                    method="POST",
                    data={"auth_code": code, "code_verifier": pending["verifier"]},
                )
            else:
                result = verify(identity, request, "email")
            response = session_response(
                store,
                identity,
                config,
                result,
                destination("/account", plan),
                persistent=None,
                email_auth=True,
            )
        except (Denied, KeyError, TypeError):
            return redirect("/signin", plan, error="confirmed")
        if token:
            store.delete_session(token)
        response.delete_cookie(PLAN_COOKIE)
        return response

    @app.get("/auth/reset")
    def reset_page(request: Request):
        if (unavailable := available()) is not None:
            return unavailable
        old_token, recovery = read_session(request, RECOVERY_COOKIE)
        if request.query_params.get("token_hash"):
            try:
                result = verify(identity, request, "recovery")
                token = random_token()
                store.session(
                    token, {"recovery_access": result["access_token"]}, lifetime=RECOVERY_SESSION
                )
            except (Denied, KeyError, TypeError):
                return redirect("/signin", error="reset")
            if old_token:
                store.delete_session(old_token)
            response = redirect("/auth/reset")
            set_cookie(
                response,
                config,
                RECOVERY_COOKIE,
                token,
                lifetime=RECOVERY_SESSION,
                path="/auth/reset",
            )
            return response
        if not recovery.get("recovery_access"):
            return redirect("/signin", error="reset")
        return auth_form(
            request,
            config,
            page,
            "auth-follow-up",
            "Choose a new password",
            follow_up="reset",
            message=ERRORS["password"] if request.query_params.get("error") else "",
        )

    def reset(request, form, _email, _plan):
        token, recovery = read_session(request, RECOVERY_COOKIE)
        if not recovery.get("recovery_access"):
            return redirect("/signin", error="reset")
        password = form.get("password", "")
        if not valid_password(password):
            return redirect("/auth/reset", error="password")

        def use_recovery(current):
            identity.request(
                "/auth/v1/user",
                current["recovery_access"],
                method="PUT",
                data={"password": password},
            )
            return None

        try:
            limit(request, "")
            store.update_session(token, use_recovery)
        except RateLimited:
            return redirect("/signin", error="rate")
        except Denied:
            return redirect("/auth/reset", error="password")
        response = redirect("/signin", reset="1")
        response.delete_cookie(RECOVERY_COOKIE, path="/auth/reset")
        return response

    @app.post("/auth/reset")
    async def reset_password(request: Request):
        return await post(request, reset)


def valid_email(email):
    return len(email) <= 254 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) is not None


def valid_password(password):
    return 8 <= len(password) <= 1024


def pkce():
    verifier = random_token()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.decode().rstrip("=")


def confirm_target(config, plan):
    return config.origin.rstrip("/") + "/auth/confirmed?" + urlencode({"plan": plan or "free"})


def verify(identity, request, kind):
    token_hash = request.query_params.get("token_hash", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token_hash):
        raise Denied("Invalid verification link.")
    return identity.request(
        "/auth/v1/verify",
        method="POST",
        data={"token_hash": token_hash, "type": kind},
    )
