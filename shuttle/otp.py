"""One-time email codes for signing in without a password and for resetting a password.

Codes are 6 digits, valid for 10 minutes, single use, and allow 5 wrong guesses. Only an
HMAC of the code (keyed with the app secret) is stored. At most one code per minute and
five per hour are sent to the same account.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from flask import current_app

from . import mailer
from .extensions import db
from .models import AuthCode, User, get_settings, utcnow

CODE_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
RESEND_GAP = timedelta(seconds=60)
HOURLY_LIMIT = 5

SUBJECTS = {"login": "Your sign-in code", "reset": "Your password reset code"}


def _digest(user_id: int, purpose: str, code: str) -> str:
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"{user_id}:{purpose}:{code}".encode(), hashlib.sha256).hexdigest()


def _message(user: User, purpose: str, code: str, sender: str) -> EmailMessage:
    company = get_settings().get("company_name") or "ShuttleSpeed"
    msg = EmailMessage()
    msg["Subject"] = f"{code} is your {company} {'sign-in' if purpose == 'login' else 'password reset'} code"
    msg["From"] = sender
    msg["To"] = formataddr((user.name or "", user.email))
    msg["Message-ID"] = make_msgid(domain="shuttle.local")
    action = "sign in" if purpose == "login" else "reset your password"
    msg.set_content("\n".join([
        f"Hello {user.name},",
        "",
        f"Use this code to {action} to {company} accounts:",
        "",
        f"    {code}",
        "",
        f"It expires in {int(CODE_TTL.total_seconds() // 60)} minutes and works once.",
        "If you didn't ask for it, you can ignore this email; your account is unchanged.",
        "",
        f"{company} accounts",
    ]))
    return msg


def issue(user: User, purpose: str) -> str:
    """Create and email a code. Returns "sent", "saved" (mail not set up), "throttled" or "failed"."""
    assert purpose in AuthCode.PURPOSES
    purge_old()
    now = utcnow()
    recent = (AuthCode.query.filter(AuthCode.user_id == user.id, AuthCode.created_at > now - timedelta(hours=1))
              .order_by(AuthCode.created_at.desc()).all())
    if len(recent) >= HOURLY_LIMIT or (recent and recent[0].created_at > now - RESEND_GAP):
        return "throttled"
    # a new code replaces any earlier unused one for the same purpose
    AuthCode.query.filter_by(user_id=user.id, purpose=purpose, used_at=None).update({"used_at": now})
    code = f"{secrets.randbelow(10 ** 6):06d}"
    db.session.add(AuthCode(user_id=user.id, purpose=purpose, code_hash=_digest(user.id, purpose, code),
                            created_at=now, expires_at=now + CODE_TTL))
    db.session.commit()

    cfg = mailer.config()
    if cfg is None:
        outbox = Path(current_app.instance_path) / "outbox"
        outbox.mkdir(exist_ok=True)
        (outbox / f"{purpose}-code-{user.id}-{now:%Y%m%d%H%M%S}.eml").write_bytes(
            bytes(_message(user, purpose, code, "accounts@localhost")))
        current_app.logger.warning("Mail is not set up: %s code for user %s saved to instance/outbox", purpose, user.id)
        return "saved"
    try:
        mailer.send(_message(user, purpose, code, cfg["from"]), cfg)
    except mailer.MailError as exc:
        current_app.logger.error("Could not email %s code to user %s: %s", purpose, user.id, exc)
        return "failed"
    return "sent"


def verify(user: User, purpose: str, code: str) -> bool:
    """Check a code; a correct one is used up. Wrong guesses count against the live code."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    now = utcnow()
    row = (AuthCode.query.filter(AuthCode.user_id == user.id, AuthCode.purpose == purpose,
                                 AuthCode.used_at.is_(None), AuthCode.expires_at > now)
           .order_by(AuthCode.created_at.desc()).first())
    if row is None:
        return False
    if len(code) == 6 and hmac.compare_digest(row.code_hash, _digest(user.id, purpose, code)):
        row.used_at = now
        db.session.commit()
        return True
    row.attempts += 1
    if row.attempts >= MAX_ATTEMPTS:
        row.used_at = now
    db.session.commit()
    return False


def purge_old() -> None:
    AuthCode.query.filter(AuthCode.created_at < utcnow() - timedelta(days=2)).delete(synchronize_session=False)
    db.session.commit()
