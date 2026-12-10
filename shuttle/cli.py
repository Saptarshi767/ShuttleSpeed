"""Admin commands.

    flask --app app sole-admin admin@example.com          # this email becomes the only user
    flask --app app set-password admin@example.com --temporary

Point DATABASE_URL at the database first when running them against a hosted deploy.
"""
from __future__ import annotations

import secrets

import click

from .extensions import db
from .models import AuthCode, Payment, UploadLog, User
from .security import normalize_email, password_problems


def init_app(app) -> None:
    @app.cli.command("sole-admin")
    @click.argument("email")
    @click.option("--name", default=None, help="Display name if the account is created.")
    @click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
    def sole_admin(email: str, name: str | None, yes: bool) -> None:
        """Make EMAIL the only account (an active administrator) and remove every other user.

        Payments and uploads they recorded are kept; only the link to the removed user is cleared.
        """
        email = normalize_email(email)
        if not email:
            raise click.BadParameter("not a valid email address")
        others = User.query.filter((User.email != email) | User.email.is_(None)).all()
        click.echo(f"{len(others)} other account(s) will be removed: "
                   + (", ".join(u.email or u.phone or u.name for u in others) or "none"))
        if others and not yes:
            click.confirm("Continue?", abort=True)
        user = User.query.filter_by(email=email).first()
        created = user is None
        if created:
            user = User(name=name or "Administrator", email=email, must_change_password=True)
            user.set_password(secrets.token_urlsafe(32))
            db.session.add(user)
        user.role, user.active = "admin", True
        db.session.flush()
        ids = [u.id for u in others]
        if ids:
            UploadLog.query.filter(UploadLog.user_id.in_(ids)).update({"user_id": None}, synchronize_session=False)
            Payment.query.filter(Payment.paid_by_id.in_(ids)).update({"paid_by_id": None}, synchronize_session=False)
            Payment.query.filter(Payment.voided_by_id.in_(ids)).update({"voided_by_id": None}, synchronize_session=False)
            AuthCode.query.filter(AuthCode.user_id.in_(ids)).delete(synchronize_session=False)
            User.query.filter(User.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()
        click.echo(f"{email} is now the only account ({'created' if created else 'kept'}, administrator).")
        if created:
            click.echo("Set its password with: flask --app app set-password " + email + " --temporary")

    @app.cli.command("set-password")
    @click.argument("email")
    @click.option("--temporary", is_flag=True, help="Ask the user to choose a new password after signing in.")
    @click.password_option()
    def set_password(email: str, temporary: bool, password: str) -> None:
        """Set the password of the account with EMAIL."""
        user = User.query.filter_by(email=normalize_email(email)).first()
        if user is None:
            raise click.ClickException(f"No account with email {email}")
        problems = password_problems(password)
        if problems:
            raise click.ClickException("Password needs " + ", ".join(problems) + ".")
        user.set_password(password)
        user.must_change_password = temporary
        db.session.commit()
        click.echo(f"Password updated for {user.email}" + (" (must be changed at next sign-in)." if temporary else "."))
