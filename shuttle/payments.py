"""Paying vendors: paid / pending balances, recording a payment, the invoice PDF and the email.

A vehicle-day is either pending (priced, not paid) or paid (covered by a non-void Payment).
Paid days are locked: their trips cannot be edited, re-imported or marked "no payment"
until the payment is voided. The invoice always uses the amounts snapshotted at payment time.

Email goes through shuttle.mailer (SMTP, or the Brevo / Resend HTTPS APIs); see that module
for the settings. Without mail settings, the email is written to instance/outbox/<invoice>.eml.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from flask import current_app

from . import mailer
from .extensions import db
from .models import (VENDOR_TYPES, ExtraAmount, Fine, Payment, PaymentDay, Vehicle, get_settings, tds_rate,
                     utcnow)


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
    waiting_extras: int = 0                         # extra amounts in the period not paid yet

    @property
    def payout(self) -> float:
        return round(self.paid + self.pending, 2)


def balances(period) -> tuple[dict[str, Balance], Balance]:
    """Paid and pending per vehicle for a reports.Period, plus the overall total. The period's extra
    amounts (every pending one, and the ones paid with these dates) count like a day: pending until
    a payment takes them, then paid."""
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
        for extra in s.extras:
            if extra.payment_id:
                b.paid += extra.amount
            else:
                b.pending += extra.amount
                b.waiting_extras += 1
    total = Balance()
    for b in out.values():
        b.paid, b.pending = round(b.paid, 2), round(b.pending, 2)
        b.unpaid_days.sort()
        total.paid += b.paid
        total.pending += b.pending
        total.waiting_extras += b.waiting_extras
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


def outstanding_fines(number: str | None = None) -> list[Fine]:
    """Fines not yet deducted from a payment and not cancelled, oldest first."""
    q = Fine.query.filter(Fine.payment_id.is_(None), Fine.cancelled_at.is_(None))
    if number is not None:
        q = q.filter(Fine.vehicle_number == number)
    return q.order_by(Fine.fine_date, Fine.id).all()


def outstanding_fine_totals(numbers: list[str] | None = None) -> dict[str, float]:
    totals: dict[str, float] = {}
    for f in outstanding_fines():
        if numbers is None or f.vehicle_number in numbers:
            totals[f.vehicle_number] = round(totals.get(f.vehicle_number, 0) + f.amount, 2)
    return totals


def waiting_extras(number: str) -> list[ExtraAmount]:
    """Extra amounts of `number` that are not paid or cancelled, whatever their date. The vehicle's
    next payment adds them all to its gross billing, the way waiting fines are deducted from it."""
    return (ExtraAmount.query.filter(ExtraAmount.vehicle_number == number, ExtraAmount.payment_id.is_(None),
                                     ExtraAmount.cancelled_at.is_(None))
            .order_by(ExtraAmount.extra_date, ExtraAmount.id).all())


@dataclass
class Settlement:
    """Billing for the days, plus extra amounts (= gross billing), less fines and TDS, for one payment."""
    gross: float
    fines: list
    fine_total: float
    vendor_type: str
    tds_rate: float
    tds: float
    extras: list = field(default_factory=list)
    extra_total: float = 0.0

    @property
    def days_total(self) -> float:
        return round(self.gross - self.extra_total, 2)

    @property
    def net(self) -> float:
        return round(self.gross - self.fine_total - self.tds, 2)


def settle(billing_total: float, fines: list[Fine], vendor_type: str | None,
           extras: list[ExtraAmount] | None = None) -> Settlement:
    """Gross billing = the days' billing + extra amounts. TDS is worked out on the gross billing
    (before fines) and rounded to the rupee."""
    vtype = vendor_type if vendor_type in VENDOR_TYPES else "INDIVIDUAL"
    rate = tds_rate(vtype)
    extras = list(extras or [])
    extra_total = round(sum(e.amount for e in extras), 2)
    gross = round(billing_total + extra_total, 2)
    return Settlement(gross=gross, fines=fines, fine_total=round(sum(f.amount for f in fines), 2),
                      vendor_type=vtype, tds_rate=rate, tds=float(round(gross * rate / 100)),
                      extras=extras, extra_total=extra_total)


def record_payment(number: str, start: date, end: date, paid_on: date, reference: str | None,
                   note: str | None, user_id: int | None, fine_ids: list[int] | None = None,
                   extras_only: bool = False, payment_mode: str | None = None) -> Payment:
    """Pay the pending days of `number` between start and end, plus ALL its pending extra amounts
    (whatever their date). `extras_only` pays just the extra amounts and leaves the days pending,
    e.g. when the days are already paid or will be paid later. `fine_ids` are the outstanding fines
    to deduct (None deducts all of them)."""
    _, _, vehicle, lines = unpaid_lines(number, start, end)
    if extras_only:
        lines = []
    extras = waiting_extras(number)
    if extras_only and not extras:
        raise PaymentError(f"{number} has no pending extra amounts to pay.")
    if not lines and not extras:
        raise PaymentError(f"Nothing left to pay for {number} between {start:%d %b} and {end:%d %b %Y}.")
    fines = outstanding_fines(number)
    if fine_ids is not None:
        fines = [f for f in fines if f.id in set(fine_ids)]
    # the payment covers the days it pays; a payment of extra amounts alone covers their own dates
    covered = [c.day for c in lines] or [e.extra_date for e in extras]
    payment = Payment(
        vehicle_number=number,
        vendor_name=vehicle.fleet_partner if vehicle else None,
        vendor_email=vehicle.vendor_email if vehicle else None,
        vendor_phone=vehicle.vendor_phone if vehicle else None,
        route_name=vehicle.route_name if vehicle else None,
        period_start=min(covered), period_end=max(covered),
        paid_on=paid_on, reference=reference or None, note=note or None, paid_by_id=user_id,
        payment_mode=payment_mode or None,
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
    s = settle(sum(d.amount for d in payment.days), fines, vehicle.vendor_type if vehicle else None, extras)
    if s.net < 0:
        raise PaymentError(f"Fines (\u20b9{s.fine_total:,.2f}) and TDS (\u20b9{s.tds:,.2f}) are more than the "
                           f"billing (\u20b9{s.gross:,.2f}). Untick some fines to deduct them from a later payment.")
    payment.gross_amount, payment.fine_amount, payment.extra_amount = s.gross, s.fine_total, s.extra_total
    payment.vendor_type, payment.tds_rate, payment.tds_amount = s.vendor_type, s.tds_rate, s.tds
    payment.amount = s.net
    db.session.add(payment)
    db.session.flush()
    for f in fines:
        f.payment_id = payment.id
    for e in extras:
        e.payment_id = payment.id
    payment.invoice_no = f"INV-{paid_on:%Y%m}-{_next_invoice_serial():04d}"
    db.session.commit()
    return payment


def _next_invoice_serial() -> int:
    """The running number on the next invoice: one more than the highest so far, so invoices are
    numbered without gaps. (Database ids can skip: a change tried out for approval and rolled back
    still uses one up.)"""
    best = 0
    for (number,) in db.session.query(Payment.invoice_no).filter(Payment.invoice_no.isnot(None)):
        tail = number.rsplit("-", 1)[-1]
        if tail.isdigit():
            best = max(best, int(tail))
    return best + 1


def void_payment(payment: Payment, user_id: int, reason: str) -> None:
    """Void a payment: its days become pending again, its fines outstanding again and its extra
    amounts waiting again."""
    payment.voided_at = utcnow()
    payment.voided_by_id = user_id
    payment.void_reason = reason[:200] or None
    for f in list(payment.fines):
        f.payment_id = None
    for e in list(payment.extras):
        e.payment_id = None
    db.session.commit()


# --------------------------------------------------------------------------- invoice PDF


def _inr(value: float, rupee: str) -> str:
    from . import format_inr
    return f"{rupee}{format_inr(value, 2)}"


def invoice_pdf(payment: Payment) -> bytes:
    from fpdf import FPDF

    from .watermark import invoice_stamp

    company = get_settings().get("company_name") or "ShuttleSpeed"
    # "PAID" across every page of the invoice ("VOID" once the payment is voided); other prints and
    # downloads carry "ShuttleSpeed Confidential" instead (watermark.py)
    stamp_text, stamp_colour = invoice_stamp(payment)
    mark = {"face": "helvetica"}   # set below, once the font is known

    class _MarkedPDF(FPDF):
        def header(self):
            """The stamp across the middle of every page, in a rounded box like a rubber stamp, drawn
            first so the invoice sits on top."""
            with self.local_context():
                self.set_font(mark["face"], "B", 120)
                self.set_text_color(*stamp_colour)
                self.set_draw_color(*stamp_colour)
                self.set_line_width(2.4)
                width = self.get_string_width(stamp_text)
                cap = 120 / 72 * 25.4 * 0.72   # height of the 120 pt capitals, in mm
                x0, base = self.w / 2 - width / 2, self.h / 2 + cap / 2   # letters centred on the page
                pad_x, pad_y = 9, 8
                with self.rotation(38, x=self.w / 2, y=self.h / 2):
                    self.text(x0, base, stamp_text)
                    self.rect(x0 - pad_x, base - cap - pad_y, width + 2 * pad_x, cap + 2 * pad_y,
                              style="D", round_corners=True, corner_radius=7)

    pdf = _MarkedPDF(format="A4", unit="mm")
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
    # ShuttleSpeed logo colours: navy ink, red accent
    ink, muted, navy, red = (18, 26, 46), (92, 100, 119), (19, 40, 90), (215, 38, 28)
    mark["face"] = face
    pdf.add_page()

    # header: the logo (name + tagline) on the left, "Invoice" and its number on the right
    logo = Path(__file__).parent / "static" / "img" / "logo-wordmark.png"
    top = pdf.get_y()
    if logo.exists():
        pdf.image(str(logo), x=16, y=top, w=62)
    else:
        pdf.set_font(face, "B", 18); pdf.set_text_color(*navy)
        pdf.cell(110, 9, company)
    pdf.set_xy(110, top)
    pdf.set_font(face, "B", 18); pdf.set_text_color(*navy)
    pdf.cell(0, 9, "Invoice", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(110)
    pdf.set_font(face, "", 9.5); pdf.set_text_color(*muted)
    pdf.cell(0, 5, payment.invoice_no or "", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(110)
    pdf.cell(0, 5, f"{company} vehicle accounts", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(top + 19)
    pdf.set_draw_color(*navy); pdf.set_line_width(0.5); pdf.line(16, pdf.get_y(), 194, pdf.get_y())
    pdf.set_draw_color(*red); pdf.line(16, pdf.get_y(), 40, pdf.get_y())
    pdf.set_line_width(0.2); pdf.ln(5)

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
    y1 = block(16, "Paid to", [("Vendor", payment.vendor_name), ("Vendor type", payment.vendor_type_label or None),
                               ("Email", payment.vendor_email), ("Phone", payment.vendor_phone),
                               ("Vehicle", payment.vehicle_number), ("Route", payment.route_name)])
    y2 = block(110, "Payment", [("Invoice no.", payment.invoice_no),
                                ("Period", f"{payment.period_start:%d %b %Y} to {payment.period_end:%d %b %Y}"),
                                ("Paid on", f"{payment.paid_on:%d %b %Y}"),
                                ("Payment mode", payment.payment_mode_label or None),
                                ("Reference", payment.reference)])
    pdf.set_y(max(y1, y2) + 6)

    # day lines
    widths = [30, 14, 20, 58, 0]
    pdf.set_fill_color(240, 243, 249); pdf.set_font(face, "B", 9); pdf.set_text_color(*navy)
    if payment.days:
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
        pdf.set_draw_color(224, 228, 237); pdf.line(16, pdf.get_y(), 194, pdf.get_y())

    # extra amounts added on this invoice
    if payment.extras:
        pdf.ln(5)
        if pdf.get_y() + 14 + 7 * len(payment.extras) > pdf.page_break_trigger:
            pdf.add_page()
        pdf.set_font(face, "B", 10); pdf.set_text_color(*navy)
        pdf.cell(0, 6, "Extra amounts added", new_x="LMARGIN", new_y="NEXT")
        pdf.set_fill_color(240, 243, 249); pdf.set_font(face, "B", 9); pdf.set_text_color(*navy)
        for w, h, align in zip([30, 52, 70, 0], ["Date", "Reason", "Details", "Amount"], ["L", "L", "L", "R"]):
            pdf.cell(w or 0, 7, h, fill=True, align=align, new_x="RIGHT" if w else "LMARGIN", new_y="TOP" if w else "NEXT")
        for e in payment.extras:
            pdf.set_font(face, "", 9.5); pdf.set_text_color(*ink)
            pdf.cell(30, 7, f"{e.extra_date:%d %b %Y}")
            pdf.cell(52, 7, (e.reason or "")[:34])
            pdf.set_font(face, "", 8.5); pdf.set_text_color(*muted)
            pdf.cell(70, 7, (e.note or "")[:52])
            pdf.set_font(face, "B", 9.5); pdf.set_text_color(*navy)
            pdf.cell(0, 7, "+ " + _inr(e.amount, rupee), align="R", new_x="LMARGIN", new_y="NEXT")
            pdf.set_draw_color(224, 228, 237); pdf.line(16, pdf.get_y(), 194, pdf.get_y())

    # fines deducted on this invoice
    if payment.fines:
        pdf.ln(5)
        if pdf.get_y() + 14 + 7 * len(payment.fines) > pdf.page_break_trigger:
            pdf.add_page()
        pdf.set_font(face, "B", 10); pdf.set_text_color(*red)
        pdf.cell(0, 6, "Fines deducted", new_x="LMARGIN", new_y="NEXT")
        pdf.set_fill_color(253, 236, 235); pdf.set_font(face, "B", 9); pdf.set_text_color(*navy)
        for w, h, align in zip([30, 52, 70, 0], ["Date", "Reason", "Details", "Amount"], ["L", "L", "L", "R"]):
            pdf.cell(w or 0, 7, h, fill=True, align=align, new_x="RIGHT" if w else "LMARGIN", new_y="TOP" if w else "NEXT")
        for f in payment.fines:
            pdf.set_font(face, "", 9.5); pdf.set_text_color(*ink)
            pdf.cell(30, 7, f"{f.fine_date:%d %b %Y}")
            pdf.cell(52, 7, (f.reason or "")[:34])
            pdf.set_font(face, "", 8.5); pdf.set_text_color(*muted)
            pdf.cell(70, 7, (f.note or "")[:52])
            pdf.set_font(face, "B", 9.5); pdf.set_text_color(*red)
            pdf.cell(0, 7, "- " + _inr(f.amount, rupee), align="R", new_x="LMARGIN", new_y="NEXT")
            pdf.set_draw_color(224, 228, 237); pdf.line(16, pdf.get_y(), 194, pdf.get_y())

    # totals: gross billing, less fines and TDS, net paid
    pdf.ln(3)
    if pdf.get_y() + 50 > pdf.page_break_trigger:
        pdf.add_page()
    tds_label = f"Less TDS @ {payment.tds_rate:g}%" + (f" ({payment.vendor_type_label})" if payment.vendor_type else "")
    rows = [("Fixed amounts", payment.fixed_amount, "plain"),
            ("Capacity-wise", payment.capacity_amount, "plain")]
    if payment.extra_amount:
        rows.append((f"Extra amounts ({len(payment.extras)})", payment.extra_amount, "plain"))
    rows.append(("Gross billing", payment.gross, "sub"))
    if payment.fine_amount:
        rows.append((f"Less fines ({len(payment.fines)})", -payment.fine_amount, "minus"))
    if payment.tds_amount or payment.vendor_type:
        rows.append((tds_label, -payment.tds_amount, "minus"))
    rows.append(("Net paid", payment.amount, "total"))
    for label, value, kind in rows:
        pdf.set_x(100)
        if kind in ("sub", "total"):
            pdf.set_draw_color(*navy); pdf.line(100, pdf.get_y(), 194, pdf.get_y()); pdf.ln(1.5); pdf.set_x(100)
        pdf.set_font(face, "B" if kind in ("sub", "total") else "", 11 if kind == "total" else 9.5)
        pdf.set_text_color(*(navy if kind in ("sub", "total") else muted))
        pdf.cell(54, 7, label)
        pdf.set_text_color(*(red if kind == "minus" else navy if kind == "total" else ink))
        text = ("- " + _inr(-value, rupee)) if kind == "minus" else _inr(value, rupee)
        pdf.cell(0, 7, text, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(100); pdf.set_font(face, "", 9); pdf.set_text_color(*muted)
    pdf.cell(0, 5, f"{payment.trips} trips, {payment.passengers} passengers", new_x="LMARGIN", new_y="NEXT")
    if payment.tds_amount:
        pdf.set_x(100)
        pdf.cell(0, 5, "TDS is worked out on the gross billing, rounded to the rupee.", new_x="LMARGIN", new_y="NEXT")

    if payment.note:
        pdf.ln(6); pdf.set_font(face, "B", 9); pdf.set_text_color(*muted); pdf.cell(0, 5, "Note", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(face, "", 9.5); pdf.set_text_color(*ink); pdf.multi_cell(0, 5.2, payment.note)
    pdf.ln(10)
    pdf.set_font(face, "", 8.5); pdf.set_text_color(*muted)
    pdf.multi_cell(0, 4.6, "Fixed vehicles are paid a fixed amount for the first and last trip of the day and a "
                           "per-passenger rate for other trips. Vehicles above "
                           f"{get_settings().get('large_vehicle_threshold') or 27} seats are paid per passenger on every "
                           "trip. A trip-by-trip breakdown is available on request.")
    return bytes(pdf.output())


# --------------------------------------------------------------------------- email


mail_config_path = mailer.config_path
mail_config = mailer.config
mail_status = mailer.status


def _message(payment: Payment, sender: str, cc: str | None) -> EmailMessage:
    """The billing email (see emails.py), with the invoice PDF attached."""
    from . import emails
    msg = emails.billing_message(payment, sender, cc)
    msg.add_attachment(invoice_pdf(payment), maintype="application", subtype="pdf",
                       filename=f"{payment.invoice_no}.pdf")
    return msg


def send_invoice(payment: Payment) -> str:
    """Email the invoice to the vendor. Updates and returns payment.email_status."""
    if not payment.vendor_email:
        payment.email_status, payment.email_error = "no_email", None
        db.session.commit()
        return payment.email_status
    from . import approvals
    if approvals.in_trial_run():   # a change being tried out for approval: send nothing yet
        approvals.note_action(f"Email invoice {payment.invoice_no} to {payment.vendor_email}")
        payment.email_status, payment.email_error = "sent", None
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
    from .emails import vendor_sender
    msg = _message(payment, vendor_sender(cfg), cfg.get("cc") or None)
    try:
        mailer.send(msg, cfg)
    except mailer.MailError as exc:
        payment.email_status = "failed"
        payment.email_error = str(exc)[:400]
    else:
        payment.email_status, payment.email_error = "sent", None
        payment.emailed_at = utcnow()
    db.session.commit()
    return payment.email_status
