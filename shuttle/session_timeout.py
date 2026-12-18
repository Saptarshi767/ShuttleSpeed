"""Session timeout: sign a user out after a stretch without activity.

* Activity is any page or form request. The time of the last one is kept in the signed session
  cookie as "_seen". A request that comes later than the timeout (Payment rules > Sign-in, default
  30 minutes) signs the user out and sends them to the sign-in page, which says why.
* Signed-in pages carry the timeout (base.html, data-session-timeout). app.js shows the time left
  beside the bell and, warning_seconds() before the end, a popup asking "Do you want to continue?"
  (the countdown also goes in the tab title, so it shows from another tab). When the time is up it
  asks /session/status, which does not count as activity, and goes to the sign-in page, so a page
  left open on a screen does not stay readable. It asks again when the tab is shown again, because a
  sleeping tab or a locked computer runs its timers late.
  Another tab in use keeps the session alive: the status answer then says how long is really left.
* There is no "keep me signed in" any more: a remember-me cookie would sign the user back in after
  the timeout. A session restored from an older remember-me cookie is signed out, and the cookie deleted.
"""
from __future__ import annotations

import time

from flask import flash, jsonify, redirect, request, session, url_for
from flask_login import current_user, logout_user

DEFAULT_MINUTES = 30
MIN_MINUTES, MAX_MINUTES = 5, 480
STATUS, KEEP_ALIVE = "session_status", "session_keep_alive"   # app-level endpoints, answered on any host
SKIP = {"static", "healthz", "email_banner"}   # an email picture opening is not activity


def _now() -> float:
    return time.time()


def timeout_minutes() -> int:
    """The timeout from Payment rules, kept between 5 minutes and 8 hours."""
    from .models import get_settings
    try:
        minutes = int(float(get_settings().get("session_timeout_minutes") or DEFAULT_MINUTES))
    except (TypeError, ValueError):
        minutes = DEFAULT_MINUTES
    return max(MIN_MINUTES, min(MAX_MINUTES, minutes))


WARN_MAX_SECONDS = 5 * 60


def warning_seconds(minutes: int | None = None) -> int:
    """How long before the sign-out the "Do you want to continue?" popup opens: 5 minutes, or a
    third of a short timeout. (2 minutes was too short to be seen from another tab or program.)"""
    total = (minutes or timeout_minutes()) * 60
    return min(WARN_MAX_SECONDS, total // 3)


def mark_active() -> None:
    session["_seen"] = _now()


def _expired(limit_seconds: int) -> bool:
    seen = session.get("_seen")
    if seen is None:
        # Signed in before the timeout existed, or by a path that did not mark it: start counting now.
        # Signed back in by an old "keep me signed in" cookie (Flask-Login marks that not fresh): sign out.
        return not session.get("_fresh", False)
    return _now() - float(seen) > limit_seconds


def _login_url(target: str | None) -> str:
    from .security import safe_next
    target = safe_next(target, "") if target else ""
    return url_for("auth.login", next=target) if target else url_for("auth.login")


def init_app(app) -> None:
    @app.before_request
    def _session_timeout():
        ep = request.endpoint
        if ep is None or ep in SKIP or not current_user.is_authenticated:
            return None
        minutes = timeout_minutes()
        if _expired(minutes * 60):
            session.clear()
            logout_user()   # after clear(): it leaves the flag that deletes a remember-me cookie
            flash(f"You were signed out after {minutes} minutes without activity. Sign in again to continue.", "warning")
            if ep in (STATUS, KEEP_ALIVE):
                return jsonify(expired=True, login=_login_url(request.args.get("page")))
            return redirect(_login_url(request.full_path if request.method in ("GET", "HEAD") else None))
        if ep != STATUS:   # asking how long is left is not activity
            mark_active()
        return None

    @app.route("/session/status")
    def session_status():
        if not current_user.is_authenticated:
            return jsonify(expired=True, login=_login_url(request.args.get("page")))
        limit = timeout_minutes() * 60
        left = limit - (_now() - float(session.get("_seen") or _now()))
        return jsonify(expired=False, remaining=max(0, int(left)), timeout=limit)

    @app.route("/session/keep-alive", methods=["POST"])
    def session_keep_alive():
        if not current_user.is_authenticated:
            return jsonify(expired=True, login=_login_url(request.args.get("page"))), 401
        return jsonify(expired=False, remaining=timeout_minutes() * 60)   # this request was the activity

    app.jinja_env.globals["session_timeout_minutes"] = timeout_minutes
    app.jinja_env.globals["session_warning_seconds"] = warning_seconds
