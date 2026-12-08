from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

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
            session.pop("_csrf", None)
            remember = bool(request.form.get("remember"))
            # Without "keep me signed in" the session cookie ends when the browser closes,
            # so the next visit starts at the sign-in page.
            session.permanent = remember
            login_user(user, remember=remember)
            user.last_login_at = utcnow()
            db.session.commit()
            return redirect(safe_next(request.args.get("next"), url_for("main.dashboard")))
    return render_template("auth/login.html", identifier=identifier)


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
