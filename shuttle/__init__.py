"""ShuttleSpeed vehicle accounts - Flask application factory."""
from __future__ import annotations

import os
import secrets
from datetime import date, timedelta
from pathlib import Path

from flask import Flask, has_request_context, render_template, request
from sqlalchemy import text
from werkzeug.security import generate_password_hash

from .extensions import db, login_manager


SECRET_FILES_DIR = Path(os.environ.get("SHUTTLE_SECRETS_DIR", "/etc/secrets"))


def _load_secret_files() -> None:
    """Fill unset settings from Render secret files (/etc/secrets/<NAME>), so secrets can be
    uploaded as files instead of typed into environment variables."""
    for name in ("DATABASE_URL", "SHUTTLE_SECRET_KEY", "SHUTTLE_ADMIN_PASSWORD_HASH", "SHUTTLE_MAIL_JSON"):
        path = SECRET_FILES_DIR / name
        if not os.environ.get(name) and path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                os.environ[name] = value


def _secret_key(instance_path: str) -> str:
    env_key = os.environ.get("SHUTTLE_SECRET_KEY")
    if env_key:
        return env_key
    key_file = Path(instance_path) / "secret_key"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    key = secrets.token_hex(32)
    key_file.write_text(key, encoding="utf-8")
    return key


def format_inr(value, decimals: int = 0) -> str:
    """Indian digit grouping: 12,34,567."""
    if value is None or value == "":
        return "\u2014"
    value = float(value)
    negative = value < 0
    text = f"{abs(value):.{decimals}f}"
    whole, _, frac = text.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return ("-" if negative else "") + whole + (f".{frac}" if frac else "")


def database_url(raw: str | None, instance_path: str) -> tuple[str, dict]:
    """SQLAlchemy URL and engine options. Accepts the plain postgres:// URL Supabase/Render show."""
    if not raw:
        return f"sqlite:///{(Path(instance_path) / 'shuttle.db').as_posix()}", {}
    url = raw.strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
            break
    if url.startswith("postgresql+psycopg://"):
        if "sslmode=" not in url:
            url += ("&" if "?" in url else "?") + "sslmode=require"
        # prepare_threshold=None keeps it working behind PgBouncer-style poolers (Supabase port 6543)
        return url, {"pool_pre_ping": True, "pool_recycle": 280, "connect_args": {"prepare_threshold": None}}
    return url, {}


class ShuttleFlask(Flask):
    """Flask whose url_for puts the right subdomain on links when hosts.py is switched on."""

    def url_for(self, /, endpoint: str, *, _anchor=None, _method=None, _scheme=None, _external=None, **values):
        hostmap = self.extensions.get("shuttle_hosts")
        if hostmap is None or not has_request_context():
            return super().url_for(endpoint, _anchor=_anchor, _method=_method, _scheme=_scheme,
                                   _external=_external, **values)
        full = endpoint
        if endpoint.startswith("."):
            full = f"{request.blueprint}{endpoint}" if request.blueprint else endpoint[1:]
        target = hostmap.host_for(full)
        if target is None or (target == request.host.lower() and not _external):
            return super().url_for(endpoint, _anchor=_anchor, _method=_method, _scheme=_scheme,
                                   _external=_external, **values)
        path = super().url_for(endpoint, _anchor=_anchor, _method=_method, **values)
        return f"{_scheme or request.scheme}://{target}{path}"


def _bootstrap_admin(app: Flask) -> None:
    """Make sure the administrator named by SHUTTLE_ADMIN_EMAIL exists (hosted deploys).

    With SHUTTLE_ADMIN_PASSWORD_HASH (a werkzeug hash) that is the starting password and the
    admin must change it after signing in; without it the admin sets one with "Forgot password".
    """
    from .models import User
    from .security import normalize_email
    email = normalize_email(os.environ.get("SHUTTLE_ADMIN_EMAIL"))
    if not email:
        return
    user = User.query.filter_by(email=email).first()
    if user is None:
        user = User(name=os.environ.get("SHUTTLE_ADMIN_NAME") or "Administrator", email=email,
                    role="admin", active=True, must_change_password=True)
        pw_hash = (os.environ.get("SHUTTLE_ADMIN_PASSWORD_HASH") or "").strip()
        user.password_hash = pw_hash or generate_password_hash(secrets.token_urlsafe(32))
        db.session.add(user)
        db.session.commit()
        app.logger.info("Created administrator %s", email)
    elif not user.is_admin or not user.active:
        user.role, user.active = "admin", True
        db.session.commit()


def create_app(config: dict | None = None) -> Flask:
    _load_secret_files()
    app = ShuttleFlask(__name__, instance_relative_config=True)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    db_url, engine_options = database_url(os.environ.get("DATABASE_URL"), app.instance_path)
    app.config.update(
        SECRET_KEY=_secret_key(app.instance_path),
        SQLALCHEMY_DATABASE_URI=db_url,
        SQLALCHEMY_ENGINE_OPTIONS=engine_options,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        MAX_CONTENT_LENGTH=40 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SHUTTLE_SECURE_COOKIES") == "1",
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
        REMEMBER_COOKIE_SECURE=os.environ.get("SHUTTLE_SECURE_COOKIES") == "1",
        REMEMBER_COOKIE_DURATION=timedelta(days=14),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    if config:
        app.config.update(config)

    if os.environ.get("SHUTTLE_BEHIND_PROXY") == "1":
        # Render / Cloudflare terminate HTTPS: trust one proxy hop for client IP and scheme
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    db.init_app(app)
    login_manager.init_app(app)

    # host routing runs before CSRF and sign-in checks, so wrong-host requests move first
    from . import approvals, banner, hosts, notifications, rbac, security, session_timeout
    hosts.init_app(app, hosts.from_env())
    session_timeout.init_app(app)   # an idle session is signed out before any other check
    security.init_app(app)
    rbac.init_app(app)
    approvals.init_app(app)         # after the CSRF and role checks: only allowed changes are held
    notifications.init_app(app)

    banner.init_app(app)            # the picture at the top of vendor emails

    @app.route("/healthz")
    def healthz():
        db.session.execute(text("SELECT 1"))
        return {"status": "ok"}

    from .views import admin, auth, changes, extras, fines, fleet, main, payments, trips
    for module in (auth, main, fleet, trips, payments, fines, extras, changes, admin):
        app.register_blueprint(module.bp)

    from . import billing, models
    with app.app_context():
        db.create_all()
        models.upgrade_schema()
        models.ensure_default_settings()
        models.ensure_default_fine_reasons()
        models.ensure_default_roles()
        _bootstrap_admin(app)

    from . import cli
    cli.init_app(app)

    app.jinja_env.filters["inr"] = format_inr

    def ist(value, date_fmt: str = "%d %b %Y") -> str:
        """{{ stamp|ist }} -> '10 Dec 2026, 10:32 PM IST': a stored (UTC) timestamp in Indian
        Standard Time on the 12-hour clock. {{ stamp|ist('%d %b') }} shortens the date."""
        local = models.to_ist(value)
        return f"{local.strftime(date_fmt)}, {billing.fmt_time(local.time())} IST" if local else ""

    app.jinja_env.filters["ist"] = ist
    # {{ trip.trip_time|t12 }} -> '8:48 AM': clock times on the 12-hour clock everywhere
    app.jinja_env.filters["t12"] = billing.fmt_time
    app.jinja_env.globals.update(billing=billing, today=models.local_today)

    @app.context_processor
    def _brand():
        try:
            name = models.get_settings().get("company_name") or "ShuttleSpeed"
        except Exception:
            name = "ShuttleSpeed"
        return {"brand": name}

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def _error(err):
        code = getattr(err, "code", 500)
        message = {
            404: "We couldn't find that page.",
            413: "That file is too large (limit 40 MB).",
        }.get(code, getattr(err, "description", "Something went wrong."))
        return render_template("error.html", code=code, message=message), code

    return app
