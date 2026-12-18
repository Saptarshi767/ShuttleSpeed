"""Vendor emails: the billing email (sent with each invoice) and the fine notice.

Both are HTML with a plain-text copy, built from templates/emails/*. The billing contact
on the Payment rules page ("billing_email") is shown in each email, set as Reply-To, and
copied on it, so vendor replies reach the accounts team.
"""
from __future__ import annotations

from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid
from pathlib import Path

from flask import current_app, has_request_context, render_template, url_for

from . import mailer
from .extensions import db
from .models import Fine, Payment, Vehicle, get_settings


def _context() -> dict:
    s = get_settings()
    logo = None
    if has_request_context():
        try:
            logo = url_for("static", filename="img/logo-wordmark.png", _external=True)
        except Exception:  # pragma: no cover - url building outside a normal request
            logo = None
    from . import banner
    return {"company": s.get("company_name") or "ShuttleSpeed", "billing_email": (s.get("billing_email") or "").strip(),
            "logo_url": logo,
            # linked under the banner: a picture in an email cannot be clicked
            "socials": banner.socials(s), "website": (s.get("website") or "").strip(),
            "website_url": banner.website_url(s)}


def _headers(msg: EmailMessage, sender: str, to_name: str | None, to_email: str, cc: str | None,
             billing_email: str) -> None:
    msg["From"] = sender
    msg["To"] = formataddr((to_name or "", to_email))
    copies = [a for _, a in getaddresses([cc or ""]) if a]
    if billing_email and billing_email.lower() not in {a.lower() for a in copies} and billing_email.lower() != to_email.lower():
        copies.append(billing_email)
    if copies:
        msg["Cc"] = ", ".join(copies)
    if billing_email:
        msg["Reply-To"] = billing_email
    msg["Message-ID"] = make_msgid(domain="shuttle.local")


def vendor_sender(cfg: dict) -> str:
    """From address of vendor emails (invoices and fine notices): "Send invoices from" on
    Payment rules when set, else the mail settings' sender, which also sends sign-in codes."""
    s = get_settings()
    address = (s.get("invoice_sender") or "").strip()
    if not address:
        return cfg["from"]
    return formataddr((f"{s.get('company_name') or 'ShuttleSpeed'} Payments", address))


def billing_subject(payment: Payment) -> str:
    from . import format_inr
    period = f"{payment.period_start:%d %b} - {payment.period_end:%d %b %Y}"
    extras = " (extra amounts added)" if payment.extra_amount else ""
    fines = " (fines deducted)" if payment.fine_amount else ""
    return (f"Payment \u20b9{format_inr(payment.amount, 2)} for {payment.vehicle_number}, {period}{extras}{fines}"
            f" - {payment.invoice_no}")


def billing_message(payment: Payment, sender: str, cc: str | None) -> EmailMessage:
    from . import banner, format_inr
    ctx = {**_context(), "p": payment, "banner_url": banner.payment_url(payment),
           "banner_alt": (f"Payment sent: \u20b9{format_inr(payment.amount, 2)} paid to "
                          f"{payment.vendor_name or payment.vehicle_number} for {payment.vehicle_number}, "
                          f"{payment.period_start:%d %b} to {payment.period_end:%d %b %Y}, invoice {payment.invoice_no}")}
    msg = EmailMessage()
    msg["Subject"] = billing_subject(payment)
    _headers(msg, sender, payment.vendor_name, payment.vendor_email, cc, ctx["billing_email"])
    msg.set_content(render_template("emails/billing.txt", **ctx))
    msg.add_alternative(render_template("emails/billing.html", **ctx), subtype="html")
    return msg


def test_message(sender: str, to_name: str | None, to_email: str) -> EmailMessage:
    """The test email (Payment rules > Email): from the vendor-email sender to the signed-in user,
    with the banner vendors see: the latest payment's, or example details before the first one."""
    from . import banner
    latest = (Payment.query.filter(Payment.voided_at.is_(None))
              .order_by(Payment.paid_on.desc(), Payment.id.desc()).first())
    ctx = {**_context(), "sender": sender, "latest": latest,
           "banner_url": banner.payment_url(latest) if latest else banner.sample_url(),
           "banner_alt": (f"Banner of payment {latest.invoice_no} to {latest.vendor_name or latest.vehicle_number}"
                          if latest else "Banner with example payment details")}
    msg = EmailMessage()
    msg["Subject"] = f"Test email: {ctx['company']} invoices and fine notices"
    msg["From"] = sender
    msg["To"] = formataddr((to_name or "", to_email))
    if ctx["billing_email"]:
        msg["Reply-To"] = ctx["billing_email"]
    msg["Message-ID"] = make_msgid(domain="shuttle.local")
    msg.set_content(render_template("emails/test.txt", **ctx))
    msg.add_alternative(render_template("emails/test.html", **ctx), subtype="html")
    return msg


def fine_subject(fine: Fine) -> str:
    from . import format_inr
    return f"Fine \u20b9{format_inr(fine.amount, 2)} imposed on {fine.vehicle_number} - {fine.reason}"


def fine_message(fine: Fine, vehicle: Vehicle | None, sender: str, cc: str | None) -> EmailMessage:
    from . import banner, format_inr
    from .models import local_today
    from .payments import outstanding_fines
    pending = outstanding_fines(fine.vehicle_number)
    pending_total = round(sum(x.amount for x in pending), 2)
    ctx = {**_context(), "f": fine, "vehicle": vehicle, "pending": pending, "pending_total": pending_total,
           "banner_url": banner.fine_url(fine, len(pending), pending_total, local_today()),
           "banner_alt": (f"Fine imposed: \u20b9{format_inr(fine.amount, 2)} on {fine.vehicle_number} ({fine.reason}), "
                          "to be deducted from the next payment")}
    msg = EmailMessage()
    msg["Subject"] = fine_subject(fine)
    _headers(msg, sender, vehicle.fleet_partner if vehicle else None, vehicle.vendor_email, cc, ctx["billing_email"])
    msg.set_content(render_template("emails/fine.txt", **ctx))
    msg.add_alternative(render_template("emails/fine.html", **ctx), subtype="html")
    return msg


def send_fine_notice(fine: Fine) -> str:
    """Email the vendor about a fine. Sets and returns fine.email_status."""
    vehicle = Vehicle.query.filter_by(number=fine.vehicle_number).first()
    if vehicle is None or not vehicle.vendor_email:
        fine.email_status, fine.email_error = "no_email", None
        db.session.commit()
        return fine.email_status
    from . import approvals
    if approvals.in_trial_run():   # a change being tried out for approval: send nothing yet
        approvals.note_action(f"Email the fine notice to {vehicle.vendor_email}")
        fine.email_status, fine.email_error = "sent", None
        db.session.commit()
        return fine.email_status
    cfg = mailer.config()
    if cfg is None:
        outbox = Path(current_app.instance_path) / "outbox"
        outbox.mkdir(exist_ok=True)
        (outbox / f"fine-{fine.id}.eml").write_bytes(bytes(fine_message(fine, vehicle, "accounts@localhost", None)))
        fine.email_status = "saved"
        fine.email_error = f"Mail is not set up. Saved to instance/outbox/fine-{fine.id}.eml"
    else:
        try:
            mailer.send(fine_message(fine, vehicle, vendor_sender(cfg), cfg.get("cc") or None), cfg)
        except mailer.MailError as exc:
            fine.email_status, fine.email_error = "failed", str(exc)[:400]
        else:
            fine.email_status, fine.email_error = "sent", None
    db.session.commit()
    return fine.email_status
