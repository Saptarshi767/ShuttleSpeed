"""Outgoing mail: SMTP, or an HTTPS email API (Brevo / Resend).

Settings are one JSON object, from the SHUTTLE_MAIL_JSON environment variable or the file
%USERPROFILE%\\.shuttle\\mail.json (or the path in SHUTTLE_MAIL_CONFIG):

    SMTP   {"host": "smtp.gmail.com", "port": 587, "security": "starttls",
            "username": "...", "password": "app-password", "from": "Name <a@b.com>", "cc": ""}
    Brevo  {"provider": "brevo",  "api_key": "xkeysib-...", "from": "Name <a@b.com>", "cc": ""}
    Resend {"provider": "resend", "api_key": "re_...",      "from": "Name <a@b.com>", "cc": ""}

Render's free instances block outgoing SMTP ports (25/465/587), so a hosted free deploy needs
one of the HTTPS providers, which send over port 443.
"""
from __future__ import annotations

import base64
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from pathlib import Path

API_PROVIDERS = {
    "brevo": "https://api.brevo.com/v3/smtp/email",
    "resend": "https://api.resend.com/emails",
}


class MailError(Exception):
    pass


def config_path() -> Path:
    custom = os.environ.get("SHUTTLE_MAIL_CONFIG")
    return Path(custom) if custom else Path.home() / ".shuttle" / "mail.json"


def config() -> dict | None:
    """SHUTTLE_MAIL_JSON (the JSON itself, for hosted deploys) wins over the mail.json file."""
    raw = os.environ.get("SHUTTLE_MAIL_JSON")
    if not raw:
        path = config_path()
        if not path.exists():
            return None
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
    try:
        cfg = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(cfg, dict) or not cfg.get("from"):
        return None
    provider = (cfg.get("provider") or "smtp").lower()
    if provider in API_PROVIDERS:
        return {**cfg, "provider": provider} if cfg.get("api_key") else None
    return {**cfg, "provider": "smtp"} if cfg.get("host") else None


def status() -> dict:
    cfg = config()
    via = None
    if cfg:
        via = cfg["host"] if cfg["provider"] == "smtp" else cfg["provider"].capitalize()
    return {"ready": cfg is not None, "path": str(config_path()),
            "from_env": bool(os.environ.get("SHUTTLE_MAIL_JSON")),
            "sender": cfg.get("from") if cfg else None, "host": via}


def send(msg: EmailMessage, cfg: dict) -> None:
    """Send `msg` (From/To/Cc/Subject already set). Raises MailError on failure."""
    if cfg["provider"] == "smtp":
        _send_smtp(msg, cfg)
    else:
        _send_api(msg, cfg)


def _send_smtp(msg: EmailMessage, cfg: dict) -> None:
    try:
        port = int(cfg.get("port") or 587)
        security = (cfg.get("security") or "starttls").lower()
        context = ssl.create_default_context()
        if security == "ssl":
            server = smtplib.SMTP_SSL(cfg["host"], port, timeout=25, context=context)
        else:
            server = smtplib.SMTP(cfg["host"], port, timeout=25)
        with server:
            if security == "starttls":
                server.starttls(context=context)
            if cfg.get("username"):
                server.login(cfg["username"], cfg.get("password") or "")
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"{exc.__class__.__name__}: {exc}") from exc


def _parts(msg: EmailMessage) -> tuple[str, str | None, list[tuple[str, bytes]]]:
    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    files = [(part.get_filename() or "attachment", part.get_payload(decode=True) or b"")
             for part in msg.iter_attachments()]
    return (plain.get_content() if plain is not None else ""), (html.get_content() if html is not None else None), files


def _send_api(msg: EmailMessage, cfg: dict) -> None:
    provider = cfg["provider"]
    text, html, files = _parts(msg)
    to = [a for _, a in getaddresses(msg.get_all("To", [])) if a]
    to_named = [(n, a) for n, a in getaddresses(msg.get_all("To", [])) if a]
    cc = [a for _, a in getaddresses(msg.get_all("Cc", [])) if a]
    reply_to = parseaddr(msg["Reply-To"] or "")[1]
    sender = msg["From"] or cfg["from"]
    if provider == "brevo":
        name, email = parseaddr(sender)
        payload = {
            "sender": {"email": email, **({"name": name} if name else {})},
            "to": [{"email": a, **({"name": n} if n else {})} for n, a in to_named],
            "subject": msg["Subject"] or "",
            "textContent": text,
        }
        if html:
            payload["htmlContent"] = html
        if cc:
            payload["cc"] = [{"email": a} for a in cc]
        if reply_to:
            payload["replyTo"] = {"email": reply_to}
        if files:
            payload["attachment"] = [{"name": n, "content": base64.b64encode(b).decode()} for n, b in files]
        headers = {"api-key": cfg["api_key"]}
    else:  # resend
        payload = {"from": sender, "to": to, "subject": msg["Subject"] or "", "text": text}
        if html:
            payload["html"] = html
        if reply_to:
            payload["reply_to"] = reply_to
        if cc:
            payload["cc"] = cc
        if files:
            payload["attachments"] = [{"filename": n, "content": base64.b64encode(b).decode()} for n, b in files]
        headers = {"Authorization": f"Bearer {cfg['api_key']}"}
    request = urllib.request.Request(
        API_PROVIDERS[provider], data=json.dumps(payload).encode(), method="POST",
        headers={**headers, "Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "ShuttleSpeed/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:250]
        raise MailError(f"{provider} HTTP {exc.code}: {detail}") from exc
    except OSError as exc:
        raise MailError(f"{exc.__class__.__name__}: {exc}") from exc
