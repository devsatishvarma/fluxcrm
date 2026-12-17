"""Request correlation and response security headers."""

import logging
import re
import secrets
import time
import uuid

from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect

from core.logging import request_id_context

logger = logging.getLogger(__name__)

_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


class RequestIdMiddleware:
    """Provide a safe request ID to responses and structured logs."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        supplied_id = request.headers.get("X-Request-ID", "")
        request_id = (
            supplied_id if _SAFE_REQUEST_ID.fullmatch(supplied_id) else uuid.uuid4().hex
        )
        request.request_id = request_id
        token = request_id_context.set(request_id)
        started_at = time.monotonic()
        try:
            response = self.get_response(request)
            duration_ms = (time.monotonic() - started_at) * 1000
            response.headers["X-Request-ID"] = request_id
            response.headers["Server-Timing"] = f"app;dur={duration_ms:.2f}"
            log_path = request.path
            if "/password-reset/" in log_path and log_path.count("/") >= 4:
                log_path = "/password-reset/<redacted>/"
            logger.info(
                "Request completed",
                extra={
                    "http_method": request.method,
                    "http_path": log_path,
                    "http_status": response.status_code,
                    "duration_ms": round(duration_ms, 2),
                },
            )
            return response
        finally:
            request_id_context.reset(token)


class SecurityHeadersMiddleware:
    """Content-Security-Policy and related headers on every response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not getattr(request, "csp_nonce", None):
            request.csp_nonce = secrets.token_urlsafe(16)
        response = self.get_response(request)
        nonce = request.csp_nonce
        policy = (
            "default-src 'self'; "
            "base-uri 'self'; "
            "object-src 'none'; "
            "frame-ancestors 'none'; "
            "form-action 'self'; "
            "img-src 'self' data:; "
            "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
            "style-src 'self' "
            f"'nonce-{nonce}' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
            "script-src 'self' "
            f"'nonce-{nonce}' https://cdn.jsdelivr.net; "
            "script-src-attr 'none'; "
            "connect-src 'self'"
        )
        response.headers["Content-Security-Policy"] = policy
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        # Browsers ignore this on plain HTTP. Scanners still require the header.
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
        return response


_AUTH_POST_PREFIXES = ("/login/", "/setup/", "/mfa/", "/password-reset/")
_INPUT_LIMIT = 10000


def _auth_post(request) -> bool:
    return request.method == "POST" and request.path.startswith(_AUTH_POST_PREFIXES)


def _rate_headers(response, remaining: int) -> None:
    from core.services import AUTH_POST_LIMIT

    response["RateLimit-Limit"] = str(AUTH_POST_LIMIT)
    response["RateLimit-Remaining"] = str(max(0, remaining))
    response["RateLimit-Reset"] = "900"


class AuthRateLimitMiddleware:
    """Limit anonymous sign-in posts before CSRF can turn them into 403s."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        from core.services import (
            AUTH_POST_LIMIT,
            attempt_count,
            client_ip,
            is_throttled,
            record_attempt,
        )

        limited = _auth_post(request) and not request.user.is_authenticated
        address = client_ip(request) if limited else ""
        if limited and is_throttled("auth-post", address):
            response = HttpResponse(
                "Too many attempts. Wait and try again.",
                status=429,
                content_type="text/plain; charset=utf-8",
            )
            response["Retry-After"] = "900"
            _rate_headers(response, 0)
            return response
        if limited:
            record_attempt("auth-post", address)
        response = self.get_response(request)
        if limited:
            remaining = AUTH_POST_LIMIT - attempt_count("auth-post", address)
            _rate_headers(response, remaining)
        return response


def _rejected_input(value) -> bool:
    text = value if isinstance(value, str) else str(value)
    if "\x00" in text or "<" in text or ">" in text:
        return True
    return len(text) > _INPUT_LIMIT


class RequestValidationMiddleware:
    """Reject stored-markup characters before a view can save them."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if _rejected_input(request.path):
            return _invalid()
        for source in (request.GET, request.POST):
            for key, values in source.lists():
                rejected = _rejected_input(key) or any(
                    _rejected_input(item) for item in values
                )
                if rejected:
                    return _invalid()
        return self.get_response(request)


def _invalid() -> HttpResponse:
    return HttpResponse(
        "That input is not allowed.",
        status=422,
        content_type="text/plain; charset=utf-8",
    )


class AccessDenialMiddleware:
    """Write denial rows after the request transaction has finished."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        from core.policy import begin_denial_scope, end_denial_scope, flush_denials

        token = begin_denial_scope()
        try:
            response = self.get_response(request)
        finally:
            pending = end_denial_scope(token)
            flush_denials(pending, getattr(request, "request_id", ""))
        return response


class SetupRequiredMiddleware:
    """Send an unconfigured installation to first-run setup."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.path.startswith(
            ("/health", "/ready", "/setup", "/static", "/brand/")
        ):
            return self.get_response(request)
        from identity.models import User

        if not User.objects.exists():
            return redirect("core:setup")
        return self.get_response(request)


class MFAEnforcementMiddleware:
    """Require TOTP enrollment and verification when MFA_REQUIRED is on."""

    _PUBLIC_PREFIXES = (
        "/health",
        "/ready",
        "/setup",
        "/static",
        "/brand/",
        "/login",
        "/logout",
        "/password-reset",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        from core.mfa import mfa_enabled, user_has_mfa, user_is_mfa_verified

        if not mfa_enabled():
            return self.get_response(request)
        path = request.path
        if path.startswith(self._PUBLIC_PREFIXES):
            return self.get_response(request)
        user = request.user
        if not user.is_authenticated:
            return self.get_response(request)
        if user_is_mfa_verified(request):
            return self.get_response(request)
        if user_has_mfa(user):
            if path.startswith("/mfa/verify"):
                return self.get_response(request)
            return redirect("core:mfa_verify")
        if path.startswith("/mfa/enroll") or path.startswith("/mfa/backup-codes"):
            return self.get_response(request)
        return redirect("core:mfa_enroll")
