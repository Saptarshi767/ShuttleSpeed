from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from .. import otp
from ..extensions import db
from ..models import User, utcnow
from ..security import (login_throttle, normalize_email, normalize_phone, parse_identifier,
                        password_problems, safe_next)

bp = Blueprint("auth", __name__)


def _find_user(identifier: str) -> User | None:
    kind, value = parse_identifier(identifier)
    if kind == "email":
        return User.query.filter_by(email=value).first()
    if kind == "phone":
        return User.query.filter_by(phone=value).first()
    return None


def validate_user_form(form, user: User | None = None, require_password: bool = True) -> tuple[dict, list[str]]:
    """Shared validation for setup / user management / account forms."""
    errors: list[str] = []
    name = (form.get("name") or "").strip()
    email_raw = (form.get("email") or "").strip()
    phone_raw = (form.get("phone") or "").strip()
    password = form.get("password") or ""
    confirm = form.get("confirm") or ""

    email = normalize_email(email_raw) if email_raw else None
    phone = normalize_phone(phone_raw) if phone_raw else None
    if not name:
        errors.append("Enter a name.")
    if email_raw and not email:
        errors.append("Enter a valid email address.")
    if phone_raw and not phone:
        errors.append("Enter a valid phone number (10 digits).")
    if not email and not phone:
        errors.append("Add an email address or a phone number - either can be used to sign in.")
    own_id = user.id if user is not None else None
    if email:
        clash = User.query.filter(User.email == email).first()
        if clash and clash.id != own_id:
            errors.append("That email is already registered.")
    if phone:
        clash = User.query.filter(User.phone == phone).first()
        if clash and clash.id != own_id:
            errors.append("That phone number is already registered.")
    if require_password or password:
        problems = password_problems(password)
        if problems:
            errors.append("Password needs " + ", ".join(problems) + ".")
        elif password != confirm:
            errors.append("Passwords do not match.")
    return {"name": name, "email": email, "phone": phone, "password": password}, errors


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    if User.query.count() > 0:
        return redirect(url_for("auth.login"))
    form = request.form
    if request.method == "POST":
        data, errors = validate_user_form(form)
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            user = User(name=data["name"], email=data["email"], phone=data["phone"], role="admin")
            user.set_password(data["password"])
            db.session.add(user)
            db.session.commit()
            session.pop("_csrf", None)
            login_user(user)
            flash("Administrator account created. Welcome aboard.", "success")
            return redirect(url_for("main.dashboard"))
    return render_template("auth/setup.html", form=form)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if User.query.count() == 0:
        return redirect(url_for("auth.setup"))
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))

    identifier = (request.form.get("identifier") or "").strip()
    if request.method == "POST":
        password = request.form.get("password") or ""
        throttle_key = f"{request.remote_addr}|{identifier.lower()}"
        if login_throttle.blocked(throttle_key):
            flash("Too many failed attempts. Please wait 10 minutes and try again.", "error")
            return render_template("auth/login.html", identifier=identifier), 429
        user = _find_user(identifier)
        if user is None or not user.check_password(password):
            login_throttle.fail(throttle_key)
            flash("Email / phone number or password is incorrect.", "error")
        elif not user.is_active:
            flash("This account is disabled. Contact your administrator.", "error")
        else:
            login_throttle.reset(throttle_key)
            return _start_session(user)
    return render_template("auth/login.html", identifier=identifier)


def _start_session(user: User):
    """Sign `user` in and return the redirect to where they were going."""
    from ..session_timeout import mark_active
    session.pop("_csrf", None)
    # The session cookie ends when the browser closes, and after the session timeout without activity.
    # No remember-me cookie: it would sign the user back in after the timeout.
    session.permanent = False
    login_user(user, remember=False)
    mark_active()
    user.last_login_at = utcnow()
    db.session.commit()
    if user.must_change_password:
        return redirect(url_for("auth.change_password"))
    from ..rbac import home_url
    return redirect(safe_next(request.args.get("next"), home_url(user)))


def _user_by_email(raw: str | None) -> User | None:
    email = normalize_email(raw)
    if not email:
        return None
    user = User.query.filter_by(email=email).first()
    return user if user is not None and user.is_active else None


CODE_SENT = ("If {email} belongs to an account, a 6-digit code is on its way. It expires in 10 minutes. "
             "Codes can be requested once a minute.")
CODE_FLASH = {
    "saved": ("Email is not set up on this server yet, so the code could not be sent. Ask your administrator.", "error"),
    "failed": ("We couldn't send the email just now. Please try again in a few minutes.", "error"),
}


def _send_code(purpose: str, email_raw: str) -> str | None:
    """Send a code if the email has an account. Always returns the normalised email shown back."""
    email = normalize_email(email_raw)
    if not email:
        flash("Enter a valid email address.", "error")
        return None
    throttle_key = f"send|{request.remote_addr}"
    if login_throttle.blocked(throttle_key):
        flash("Too many requests. Please wait 10 minutes and try again.", "error")
        return None
    login_throttle.fail(throttle_key)  # counts sends per address, 5 per 10 minutes
    user = _user_by_email(email)
    outcome = otp.issue(user, purpose) if user is not None else "sent"
    if outcome in CODE_FLASH:
        flash(*CODE_FLASH[outcome])
    else:
        flash(CODE_SENT.format(email=email), "info")
    return email


@bp.route("/login/code", methods=["GET", "POST"])
def code_login():
    """Sign in with a code emailed to you instead of a password."""
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    email = (request.values.get("email") or "").strip()
    if request.method == "POST":
        if request.form.get("step") == "verify":
            throttle_key = f"code|{request.remote_addr}|{email.lower()}"
            if login_throttle.blocked(throttle_key):
                flash("Too many wrong codes. Please wait 10 minutes and ask for a new one.", "error")
                return render_template("auth/code.html", email=email, step="verify"), 429
            user = _user_by_email(email)
            if user is not None and otp.verify(user, "login", request.form.get("code")):
                login_throttle.reset(throttle_key)
                return _start_session(user)
            login_throttle.fail(throttle_key)
            flash("That code is wrong or has expired. Check the latest email, or ask for a new code.", "error")
            return render_template("auth/code.html", email=email, step="verify")
        sent_to = _send_code("login", email)
        if sent_to:
            return render_template("auth/code.html", email=sent_to, step="verify")
    return render_template("auth/code.html", email=email, step="request")


@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    email = (request.values.get("email") or "").strip()
    if request.method == "POST":
        sent_to = _send_code("reset", email)
        if sent_to:
            return redirect(url_for("auth.reset", email=sent_to))
    return render_template("auth/forgot.html", email=email)


@bp.route("/reset", methods=["GET", "POST"])
def reset():
    """Enter the emailed code and choose a new password."""
    email = (request.values.get("email") or "").strip()
    if request.method == "POST":
        throttle_key = f"reset|{request.remote_addr}|{email.lower()}"
        password, confirm = request.form.get("password") or "", request.form.get("confirm") or ""
        problems = password_problems(password)
        if login_throttle.blocked(throttle_key):
            flash("Too many wrong codes. Please wait 10 minutes and ask for a new one.", "error")
        elif problems:
            flash("Password needs " + ", ".join(problems) + ".", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        else:
            user = _user_by_email(email)
            if user is not None and otp.verify(user, "reset", request.form.get("code")):
                login_throttle.reset(throttle_key)
                user.set_password(password)  # also signs out every other session
                user.must_change_password = False
                db.session.commit()
                if current_user.is_authenticated:
                    session.clear()
                    logout_user()
                flash("Password changed. Sign in with your new password.", "success")
                return redirect(url_for("auth.login"))
            login_throttle.fail(throttle_key)
            flash("That code is wrong or has expired. Check the latest email, or ask for a new code.", "error")
    return render_template("auth/reset.html", email=email)


@bp.route("/password", methods=["GET", "POST"])
@login_required
def change_password():
    """Choose a new password: required after signing in with a starting password.

    Once the password has been changed this page is done; arriving here again (a stale
    ?next=/password link, a second click on Save) goes to the dashboard instead. Day-to-day
    password changes live on the account page."""
    user: User = current_user
    if not user.must_change_password:
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        password, confirm = request.form.get("password") or "", request.form.get("confirm") or ""
        problems = password_problems(password)
        if problems:
            flash("Password needs " + ", ".join(problems) + ".", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        elif user.check_password(password):
            flash("Choose a password different from the current one.", "error")
        else:
            user.set_password(password)
            user.must_change_password = False
            db.session.commit()
            login_user(user)  # refresh the session id after the password change
            flash("Password changed. You're signed in.", "success")
            return redirect(url_for("main.dashboard"))
    return render_template("auth/password.html", user=user)


@bp.before_app_request
def _require_new_password():
    """Keep a user with a starting password on the change-password page until they set one."""
    if (current_user.is_authenticated and current_user.must_change_password
            and request.endpoint not in ("auth.change_password", "auth.logout", "static", "healthz")):
        return redirect(url_for("auth.change_password"))
    return None


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    # Clear first: logout_user() leaves a flag in the session that tells Flask-Login
    # to delete the "keep me signed in" cookie. Clearing afterwards would drop it.
    session.clear()
    logout_user()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))


@bp.route("/account", methods=["GET", "POST"])
@login_required
def account():
    user: User = current_user
    if request.method == "POST":
        if not user.check_password(request.form.get("current_password") or ""):
            flash("Current password is incorrect.", "error")
            return redirect(url_for("auth.account"))
        data, errors = validate_user_form(request.form, user=user, require_password=False)
        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("auth.account"))
        user.name, user.email, user.phone = data["name"], data["email"], data["phone"]
        if data["password"]:
            user.set_password(data["password"])
        db.session.commit()
        if data["password"]:
            login_user(user)  # refresh session id after password change
        flash("Your profile has been updated.", "success")
        return redirect(url_for("auth.account"))
    return render_template("auth/account.html", user=user)
