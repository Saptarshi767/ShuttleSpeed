"""CSRF protection, login throttling, role checks and identifier helpers."""
from __future__ import annotations

import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from functools import wraps
from urllib.parse import urlparse

from flask import abort, current_app, flash, redirect, request, session, url_for
from flask_login import current_user

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def init_app(app) -> None:
    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def _csrf_protect():
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
            expected = session.get("_csrf") or ""
            if not expected or not hmac.compare_digest(sent, expected):
                abort(400, description="Your session expired or the form was tampered with. Please reload and try again.")

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response


def admin_required(view):
    """Signed in, and allowed by the role (rbac). Pages with no permission of their own
    (users and roles) are for administrators only."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        from . import rbac
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login", next=request.full_path))
        ep = request.endpoint
        ok = rbac.allowed(ep, request.method) if (ep in rbac.ENDPOINTS or ep in rbac.ADMIN_ONLY) else current_user.is_admin
        if not ok:
            flash("Your role does not allow that.", "error")
            return redirect(rbac.home_url())
        return view(*args, **kwargs)
    return wrapper


def safe_next(target: str | None, fallback: str) -> str:
    """Allow only same-site relative redirects, or absolute ones to this app's own subdomains."""
    if not target:
        return fallback
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        hostmap = current_app.extensions.get("shuttle_hosts")
        if (hostmap is not None and parsed.scheme in ("http", "https")
                and parsed.netloc.lower() in hostmap.hosts and "\\" not in target):
            return target
        return fallback
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return fallback
    return target


def normalize_email(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value if value and EMAIL_RE.match(value) else None


def normalize_phone(value: str | None) -> str | None:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if 10 <= len(digits) <= 15 else None


def parse_identifier(raw: str | None) -> tuple[str | None, str | None]:
    """Return ('email', value) or ('phone', value) for a login identifier."""
    raw = (raw or "").strip()
    if "@" in raw:
        email = normalize_email(raw)
        return ("email", email) if email else (None, None)
    phone = normalize_phone(raw)
    return ("phone", phone) if phone else (None, None)


def password_problems(password: str) -> list[str]:
    problems = []
    if len(password or "") < 8:
        problems.append("at least 8 characters")
    if not re.search(r"[A-Za-z]", password or ""):
        problems.append("a letter")
    if not re.search(r"\d", password or ""):
        problems.append("a number")
    return problems


class LoginThrottle:
    """Small in-memory limiter: N failed attempts per key within a window."""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 600):
        self.max_attempts = max_attempts
        self.window = window_seconds
        self._failures: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str) -> deque:
        q = self._failures[key]
        cutoff = time.monotonic() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._trim(key)) >= self.max_attempts

    def fail(self, key: str) -> None:
        with self._lock:
            self._trim(key).append(time.monotonic())

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


login_throttle = LoginThrottle()
