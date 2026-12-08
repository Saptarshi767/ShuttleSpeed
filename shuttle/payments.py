"""Paying vendors: paid / pending balances, recording a payment, the invoice PDF and the email.

A vehicle-day is either pending (priced, not paid) or paid (covered by a non-void Payment).
Paid days are locked: their trips cannot be edited, re-imported or marked "no payment"
until the payment is voided. The invoice always uses the amounts snapshotted at payment time.

Email is sent over SMTP using a JSON file kept outside the app folder:
    %USERPROFILE%\\.shuttle\\mail.json   (or the path in SHUTTLE_MAIL_CONFIG)
    {"host": "smtp.gmail.com", "port": 587, "security": "starttls",
     "username": "accounts@example.com", "password": "app-password",
     "from": "ShuttleSpeed Accounts <accounts@example.com>", "cc": ""}
On a host, put the same JSON in the SHUTTLE_MAIL_JSON environment variable instead.
Without either, the email is written to instance/outbox/<invoice>.eml instead of being sent.
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from flask import current_app

from .extensions import db
from .models import Payment, PaymentDay, Vehicle, get_settings, utcnow


# --------------------------------------------------------------------------- balances


def paid_days(start: date, end: date, numbers: list[str] | None = None) -> dict[tuple[str, date], PaymentDay]:
    q = (PaymentDay.query.join(Payment)
         .filter(Payment.voided_at.is_(None), PaymentDay.day >= start, PaymentDay.day <= end))
    if numbers is not None:
        if not numbers:
            return {}
        q = q.filter(PaymentDay.vehicle_number.in_(numbers))
    return {(d.vehicle_number, d.day): d for d in q.all()}


def paid_day(number: str, day: date) -> PaymentDay | None:
    return paid_days(day, day, [number]).get((number, day))


@dataclass
class Balance:
    paid: float = 0.0
    pending: float = 0.0
    unpaid_days: list = field(default_factory=list)
    invoices: dict = field(default_factory=dict)   # day -> invoice_no

    @property
    def payout(self) -> float:
        return round(self.paid + self.pending, 2)


def balances(period) -> tuple[dict[str, Balance], Balance]:
    """Paid and pending per vehicle for a reports.Period, plus the overall total."""
    paid = paid_days(period.start, period.end, [s.number for s in period.vehicles])
    out: dict[str, Balance] = {}
    for s in period.vehicles:
        b = out.setdefault(s.number, Balance())
        for day, calc in s.days.items():
            hit = paid.get((s.number, day))
            if hit is not None:
                b.paid += hit.amount
                b.invoices[day] = hit.payment.invoice_no
            elif calc.total > 0:
                b.pending += calc.total
                b.unpaid_days.append(day)
    total = Balance()
    for b in out.values():
        b.paid, b.pending = round(b.paid, 2), round(b.pending, 2)
        b.unpaid_days.sort()
        total.paid += b.paid
        total.pending += b.pending
    total.paid, total.pending = round(total.paid, 2), round(total.pending, 2)
    return out, total


# --------------------------------------------------------------------------- recording a payment


class PaymentError(Exception):
    pass


def unpaid_lines(number: str, start: date, end: date):
    """(summary, vehicle, [DayCalc]) for the days of `number` that can still be paid."""
    from .reports import build_period
    period = build_period(start, end, vehicle_query=number)
    summary = next((s for s in period.vehicles if s.number == number), None)
    vehicle = Vehicle.query.filter_by(number=number).first()
    if summary is None:
        return period, None, vehicle, []
    paid = paid_days(start, end, [number])
    lines = [calc for day, calc in sorted(summary.days.items())
             if (number, day) not in paid and calc.total > 0]
    return period, summary, vehicle, lines


def record_payment(number: str, start: date, end: date, paid_on: date, reference: str | None,
                   note: str | None, user_id: int | None) -> Payment:
    _, _, vehicle, lines = unpaid_lines(number, start, end)
    if not lines:
        raise PaymentError(f"Nothing left to pay for {number} between {start:%d %b} and {end:%d %b %Y}.")
    payment = Payment(
        vehicle_number=number,
        vendor_name=vehicle.fleet_partner if vehicle else None,
        vendor_email=vehicle.vendor_email if vehicle else None,
        vendor_phone=vehicle.vendor_phone if vehicle else None,
        route_name=vehicle.route_name if vehicle else None,
        period_start=lines[0].day, period_end=lines[-1].day,
        paid_on=paid_on, reference=reference or None, note=note or None, paid_by_id=user_id,
    )
    for calc in lines:
        payment.days.append(PaymentDay(
            vehicle_number=number, day=calc.day, trips=calc.result.billable_trips,
            passengers=calc.passengers, fixed_amount=calc.result.fixed_amount,
            capacity_amount=calc.result.capacity_amount, amount=calc.total,
            rule=calc.result.note[:200],
        ))
    payment.trips = sum(d.trips for d in payment.days)
    payment.passengers = sum(d.passengers for d in payment.days)
    payment.fixed_amount = round(sum(d.fixed_amount for d in payment.days), 2)
    payment.capacity_amount = round(sum(d.capacity_amount for d in payment.days), 2)
    payment.amount = round(sum(d.amount for d in payment.days), 2)
    db.session.add(payment)
    db.session.flush()
    payment.invoice_no = f"INV-{paid_on:%Y%m}-{payment.id:04d}"
    db.session.commit()
    return payment


def void_payment(payment: Payment, user_id: int, reason: str) -> None:
    payment.voided_at = utcnow()
    payment.voided_by_id = user_id
    payment.void_reason = reason[:200] or None
    db.session.commit()


# --------------------------------------------------------------------------- invoice PDF


def _inr(value: float, rupee: str) -> str:
    from . import format_inr
    return f"{rupee}{format_inr(value, 2)}"


def invoice_pdf(payment: Payment) -> bytes:
    from fpdf import FPDF

    company = get_settings().get("company_name") or "ShuttleSpeed"
    pdf = FPDF(format="A4", unit="mm")
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_margins(16, 16, 16)
    # Segoe UI on Windows, otherwise the bundled DejaVu Sans (both have the rupee sign)
    win = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    bundled = Path(__file__).parent / "fonts"
    for regular, bold in ((win / "segoeui.ttf", win / "segoeuib.ttf"),
                          (bundled / "DejaVuSans.ttf", bundled / "DejaVuSans-Bold.ttf")):
        if regular.exists() and bold.exists():
            pdf.add_font("ui", "", str(regular))
            pdf.add_font("ui", "B", str(bold))
            face, rupee = "ui", "\u20b9"
            break
    else:  # core fonts cannot draw the rupee sign
        face, rupee = "helvetica", "Rs. "
    ink, muted, green = (27, 34, 32), (100, 107, 103), (31, 90, 70)
    pdf.add_page()

    # header
    pdf.set_font(face, "B", 18); pdf.set_text_color(*ink)
    pdf.cell(110, 9, company)
    pdf.set_font(face, "B", 18); pdf.set_text_color(*green)
    pdf.cell(0, 9, "Invoice", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(face, "", 9.5); pdf.set_text_color(*muted)
    pdf.cell(110, 5, "Vehicle accounts")
    pdf.cell(0, 5, payment.invoice_no or "", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    pdf.set_draw_color(203, 197, 184); pdf.line(16, pdf.get_y(), 194, pdf.get_y()); pdf.ln(5)

    # parties and terms
    def block(x, title, rows):
        pdf.set_xy(x, top)
        pdf.set_font(face, "B", 9); pdf.set_text_color(*muted)
        pdf.cell(85, 5, title, new_x="LEFT", new_y="NEXT")
        for label, value in rows:
            pdf.set_x(x)
            pdf.set_font(face, "", 9.5); pdf.set_text_color(*muted)
            pdf.cell(30, 5.6, label)
            pdf.set_font(face, "B" if label in ("Vendor", "Vehicle") else "", 9.5); pdf.set_text_color(*ink)
            pdf.multi_cell(55, 5.6, value or "-", new_x="LEFT", new_y="NEXT")
            pdf.set_x(x)
        return pdf.get_y()

    top = pdf.get_y()
    y1 = block(16, "Paid to", [("Vendor", payment.vendor_name), ("Email", payment.vendor_email),
                               ("Phone", payment.vendor_phone), ("Vehicle", payment.vehicle_number),
                               ("Route", payment.route_name)])
    y2 = block(110, "Payment", [("Invoice no.", payment.invoice_no),
                                ("Period", f"{payment.period_start:%d %b %Y} to {payment.period_end:%d %b %Y}"),
                                ("Paid on", f"{payment.paid_on:%d %b %Y}"),
                                ("Reference", payment.reference)])
    pdf.set_y(max(y1, y2) + 6)

    # day lines
    widths = [30, 14, 20, 58, 0]
    pdf.set_fill_color(250, 249, 246); pdf.set_font(face, "B", 9); pdf.set_text_color(*muted)
    for w, h, align in zip(widths, ["Date", "Trips", "Passengers", "How the day was priced", "Amount"],
                           ["L", "R", "R", "L", "R"]):
        pdf.cell(w or 0, 7, h, fill=True, align=align, new_x="RIGHT" if w else "LMARGIN", new_y="TOP" if w else "NEXT")
    pdf.set_text_color(*ink)
    for d in payment.days:
        pdf.set_font(face, "", 8.5)
        rule_lines = pdf.multi_cell(56, 4.4, d.rule or "", dry_run=True, output="LINES")
        row_h = max(7.0, 4.4 * len(rule_lines) + 2.6)
        if pdf.get_y() + row_h > pdf.page_break_trigger:
            pdf.add_page()
        y = pdf.get_y()
        pdf.set_font(face, "", 9.5); pdf.set_text_color(*ink)
        pdf.cell(30, 7, f"{d.day:%a %d %b %Y}")
        pdf.cell(14, 7, str(d.trips), align="R")
        pdf.cell(20, 7, str(d.passengers), align="R")
        pdf.set_xy(pdf.get_x() + 2, y + 1.3)
        pdf.set_font(face, "", 8.5); pdf.set_text_color(*muted)
        pdf.multi_cell(56, 4.4, d.rule or "")
        pdf.set_xy(16 + 30 + 14 + 20 + 58, y)
        pdf.set_font(face, "B", 9.5); pdf.set_text_color(*ink)
        pdf.cell(0, 7, _inr(d.amount, rupee), align="R")
        pdf.set_y(y + row_h)
        pdf.set_draw_color(228, 224, 215); pdf.line(16, pdf.get_y(), 194, pdf.get_y())

    # totals
    pdf.ln(3)
    for label, value, bold in (("Fixed amounts", payment.fixed_amount, False),
                               ("Capacity-wise", payment.capacity_amount, False),
                               ("Total paid", payment.amount, True)):
        pdf.set_x(110)
        if bold:
            pdf.set_draw_color(*ink); pdf.line(110, pdf.get_y(), 194, pdf.get_y()); pdf.ln(1.5); pdf.set_x(110)
        pdf.set_font(face, "B" if bold else "", 11 if bold else 9.5)
        pdf.set_text_color(*(ink if bold else muted))
        pdf.cell(44, 7, label)
        pdf.set_text_color(*ink)
        pdf.cell(0, 7, _inr(value, rupee), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(110); pdf.set_font(face, "", 9); pdf.set_text_color(*muted)
    pdf.cell(0, 5, f"{payment.trips} trips, {payment.passengers} passengers", new_x="LMARGIN", new_y="NEXT")

    if payment.note:
        pdf.ln(6); pdf.set_font(face, "B", 9); pdf.set_text_color(*muted); pdf.cell(0, 5, "Note", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(face, "", 9.5); pdf.set_text_color(*ink); pdf.multi_cell(0, 5.2, payment.note)
    pdf.ln(10)
    pdf.set_font(face, "", 8.5); pdf.set_text_color(*muted)
    pdf.multi_cell(0, 4.6, "Fixed vehicles are paid a fixed amount for the first and last trip of the day and a "
                           "per-passenger rate for other trips. A trip-by-trip breakdown is available on request.")
    return bytes(pdf.output())


# --------------------------------------------------------------------------- email


def mail_config_path() -> Path:
    custom = os.environ.get("SHUTTLE_MAIL_CONFIG")
    return Path(custom) if custom else Path.home() / ".shuttle" / "mail.json"


def mail_config() -> dict | None:
    """SHUTTLE_MAIL_JSON (the JSON itself, for hosted deploys) wins over the mail.json file."""
    raw = os.environ.get("SHUTTLE_MAIL_JSON")
    if not raw:
        path = mail_config_path()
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
    return cfg if isinstance(cfg, dict) and cfg.get("host") and cfg.get("from") else None


def mail_status() -> dict:
    cfg = mail_config()
    return {"ready": cfg is not None, "path": str(mail_config_path()),
            "from_env": bool(os.environ.get("SHUTTLE_MAIL_JSON")),
            "sender": cfg.get("from") if cfg else None, "host": cfg.get("host") if cfg else None}


def _message(payment: Payment, sender: str, cc: str | None) -> EmailMessage:
    from . import format_inr
    company = get_settings().get("company_name") or "ShuttleSpeed"
    amount = f"\u20b9{format_inr(payment.amount, 2)}"
    period = f"{payment.period_start:%d %b %Y} to {payment.period_end:%d %b %Y}"
    msg = EmailMessage()
    msg["Subject"] = f"Payment {amount} for {payment.vehicle_number} ({period}) - {payment.invoice_no}"
    msg["From"] = sender
    msg["To"] = formataddr((payment.vendor_name or "", payment.vendor_email))
    if cc:
        msg["Cc"] = cc
    msg["Message-ID"] = make_msgid(domain="shuttle.local")
    lines = [
        f"Hello {payment.vendor_name or ''},".replace(" ,", ","),
        "",
        f"We have paid {amount} for vehicle {payment.vehicle_number} for {period}.",
        f"Paid on: {payment.paid_on:%d %b %Y}",
    ]
    if payment.reference:
        lines.append(f"Payment reference: {payment.reference}")
    lines += [f"Trips: {payment.trips}, passengers: {payment.passengers}", "",
              f"The invoice {payment.invoice_no} is attached with the amount for each day.", "",
              "Regards,", f"{company} accounts"]
    msg.set_content("\n".join(lines))
    msg.add_attachment(invoice_pdf(payment), maintype="application", subtype="pdf",
                       filename=f"{payment.invoice_no}.pdf")
    return msg


def send_invoice(payment: Payment) -> str:
    """Email the invoice to the vendor. Updates and returns payment.email_status."""
    if not payment.vendor_email:
        payment.email_status, payment.email_error = "no_email", None
        db.session.commit()
        return payment.email_status
    cfg = mail_config()
    if cfg is None:
        outbox = Path(current_app.instance_path) / "outbox"
        outbox.mkdir(exist_ok=True)
        msg = _message(payment, "accounts@localhost", None)
        (outbox / f"{payment.invoice_no}.eml").write_bytes(bytes(msg))
        payment.email_status = "saved"
        payment.email_error = f"Mail is not set up. Saved to instance/outbox/{payment.invoice_no}.eml"
        db.session.commit()
        return payment.email_status
    msg = _message(payment, cfg["from"], cfg.get("cc") or None)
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
        payment.email_status = "failed"
        payment.email_error = f"{exc.__class__.__name__}: {exc}"[:400]
    else:
        payment.email_status, payment.email_error = "sent", None
        payment.emailed_at = utcnow()
    db.session.commit()
    return payment.email_status
