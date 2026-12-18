from __future__ import annotations

from datetime import date

import io

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from .. import billing
from .. import payments as pay
from ..extensions import db
from ..importers import clean_vehicle, to_date
from ..models import PAYMENT_MODES, Payment, audit, local_today, vendor_names, vendor_vehicles
from ..reports import resolve_range
from ..security import admin_required

bp = Blueprint("payments", __name__)

EMAIL_FLASH = {
    "sent": ("success", "Invoice {inv} emailed to {to}."),
    "saved": ("warning", "Payment recorded, but email is not set up yet, so the invoice was not sent. "
                         "It was saved in instance/outbox. Set up email on the Payment rules page."),
    "failed": ("error", "Payment recorded, but the email to {to} failed: {err}. Use \u201cEmail invoice again\u201d."),
    "no_email": ("warning", "Payment recorded. This vehicle has no vendor email, so nothing was sent. "
                            "Add one on the vehicle page, then email the invoice from here."),
}


def _flash_email(payment: Payment) -> None:
    if payment.email_status in EMAIL_FLASH:
        category, text = EMAIL_FLASH[payment.email_status]
        flash(text.format(inv=payment.invoice_no, to=payment.vendor_email, err=payment.email_error), category)


@bp.route("/payments")
@login_required
def history():
    q = clean_vehicle(request.args.get("q"))
    show = request.args.get("show", "active")
    vendor = (request.args.get("vendor") or "").strip()
    # paid-on date range for a statement; both blank = every payment
    date_from, date_to = to_date(request.args.get("from")), to_date(request.args.get("to"))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    query = Payment.query
    if date_from:
        query = query.filter(Payment.paid_on >= date_from)
    if date_to:
        query = query.filter(Payment.paid_on <= date_to)
    if q:
        query = query.filter(Payment.vehicle_number.contains(q))
    only = vendor_vehicles(vendor)
    if only is not None:  # the vendor's vehicles now, or the vendor named on the invoice when it was paid
        query = query.filter(db.or_(Payment.vehicle_number.in_(only or [""]),
                                    db.func.lower(db.func.trim(Payment.vendor_name)) == vendor.lower()))
    if show == "active":
        query = query.filter(Payment.voided_at.is_(None))
    elif show == "void":
        query = query.filter(Payment.voided_at.isnot(None))
    # no row limit: a statement and its totals must cover every payment that matches the filters
    items = query.order_by(Payment.paid_on.desc(), Payment.id.desc()).all()
    live = [p for p in items if not p.is_void]
    totals = {"net": round(sum(p.amount for p in live), 2), "gross": round(sum(p.gross for p in live), 2),
              "extras": round(sum(p.extra_amount or 0 for p in live), 2),
              "fines": round(sum(p.fine_amount or 0 for p in live), 2), "tds": round(sum(p.tds_amount or 0 for p in live), 2)}
    return render_template("payments/list.html", payments=items, q=q, show=show, total=totals["net"], totals=totals,
                           vendor=vendor, vendors=vendor_names(), date_from=date_from, date_to=date_to)


@bp.route("/payments/<int:payment_id>/email-preview")
@login_required
def email_preview(payment_id: int):
    """The billing email exactly as the vendor gets it (without the PDF attachment)."""
    from .. import emails
    payment = db.session.get(Payment, payment_id) or abort(404)
    msg = emails.billing_message(payment, "preview@localhost", None)
    html = msg.get_body(preferencelist=("html",)).get_content()
    return html, 200, {"Content-Type": "text/html; charset=utf-8",
                       "Content-Security-Policy": "default-src 'none'; img-src * data:; style-src 'unsafe-inline'"}


@bp.route("/payments/new", methods=["GET", "POST"])
@login_required
def new():
    number = clean_vehicle(request.values.get("vehicle"))
    if not number:
        abort(404)
    start, end = resolve_range(request.values)
    # ?only=extras: pay just the pending extra amounts, any time, and leave the days for later
    extras_only = request.values.get("only") == "extras"
    if request.method == "POST":
        paid_on = to_date(request.form.get("paid_on")) or local_today()
        reference = (request.form.get("reference") or "").strip()[:80]
        note = (request.form.get("note") or "").strip()[:1000]
        # the Pay page always sends it (blank until chosen); a request without the field records none
        payment_mode = request.form.get("payment_mode")
        errors = []
        if paid_on > local_today():
            errors.append("The payment date cannot be in the future.")
        if payment_mode is not None and payment_mode not in PAYMENT_MODES:
            errors.append("Choose the payment mode: NEFT, RTGS, IMPS, UPI, cheque or cash.")
        fine_ids = [int(i) for i in request.form.getlist("fine_ids") if i.isdigit()]
        if not errors:
            try:
                payment = pay.record_payment(number, start, end, paid_on, reference, note, current_user.id,
                                             fine_ids=fine_ids, extras_only=extras_only, payment_mode=payment_mode)
            except pay.PaymentError as exc:
                db.session.rollback()
                flash(str(exc), "error")
                return redirect(url_for("main.vehicle_statement", number=number, **{"from": start.isoformat(), "to": end.isoformat()}))
            less = []
            if payment.fine_amount:
                less.append(f"fines \u20b9{payment.fine_amount:,.2f}")
            if payment.tds_amount:
                less.append(f"TDS \u20b9{payment.tds_amount:,.2f}")
            extra = f", with extra amounts \u20b9{payment.extra_amount:,.2f}" if payment.extra_amount else ""
            flash(f"{payment.invoice_no}: \u20b9{payment.amount:,.2f} paid to {payment.vendor_name or number}"
                  + (f" (billing \u20b9{payment.gross:,.2f}{extra}, less {' and '.join(less)})." if less else
                     (f" (billing \u20b9{payment.gross:,.2f}{extra})." if extra else ".")), "success")
            if request.form.get("send_email"):
                pay.send_invoice(payment)
                _flash_email(payment)
            else:
                payment.email_status = "skipped"
                db.session.commit()
            return redirect(url_for("payments.detail", payment_id=payment.id))
        for e in errors:
            flash(e, "error")
    period, summary, vehicle, lines = pay.unpaid_lines(number, start, end)
    if summary is None and vehicle is None:
        abort(404)
    days_pending = len(lines)
    days_total = round(sum(c.total for c in lines), 2)
    if extras_only:
        lines = []
    fines = pay.outstanding_fines(number)
    extras = pay.waiting_extras(number)
    settlement = pay.settle(sum(c.total for c in lines), fines, vehicle.vendor_type if vehicle else None, extras)
    # trips priced on seats booked because no revenue (Time Wise) file has given their actual count
    no_count = []
    if period.rules.basis == billing.BASIS_PAID_PASSENGERS:
        no_count = [t for c in lines for t in c.trips if not t.excluded and t.paid_passengers is None]
    # payment mode: as just sent, else how this vehicle was paid last time, else not chosen yet
    mode = request.form.get("payment_mode") if request.method == "POST" else None
    if mode is None:
        last = (Payment.query.filter(Payment.vehicle_number == number, Payment.payment_mode.isnot(None))
                .order_by(Payment.paid_on.desc(), Payment.id.desc()).first())
        mode = last.payment_mode if last else ""
    return render_template("payments/new.html", number=number, period=period, vehicle=vehicle, lines=lines,
                           total=settlement.gross, s=settlement, mail=pay.mail_status(),
                           today=local_today(), no_count=no_count,
                           no_count_days=sorted({t.trip_date for t in no_count}),
                           extras_only=extras_only, days_pending=days_pending, days_total=days_total,
                           payment_modes=PAYMENT_MODES, payment_mode=mode)


@bp.route("/payments/<int:payment_id>")
@login_required
def detail(payment_id: int):
    payment = db.session.get(Payment, payment_id) or abort(404)
    return render_template("payments/detail.html", payment=payment, mail=pay.mail_status())


@bp.route("/payments/<int:payment_id>/invoice.pdf")
@login_required
def invoice(payment_id: int):
    payment = db.session.get(Payment, payment_id) or abort(404)
    return send_file(io.BytesIO(pay.invoice_pdf(payment)), mimetype="application/pdf",
                     as_attachment=request.args.get("download") == "1",
                     download_name=f"{payment.invoice_no}.pdf")


@bp.route("/payments/<int:payment_id>/email", methods=["POST"])
@login_required
def email(payment_id: int):
    payment = db.session.get(Payment, payment_id) or abort(404)
    if payment.is_void:
        flash("This payment was voided, so its invoice cannot be emailed.", "error")
    else:
        # pick up a vendor email added on the vehicle since the payment was made
        if not payment.vendor_email:
            from ..models import Vehicle
            vehicle = Vehicle.query.filter_by(number=payment.vehicle_number).first()
            if vehicle and vehicle.vendor_email:
                payment.vendor_email = vehicle.vendor_email
                payment.vendor_name = payment.vendor_name or vehicle.fleet_partner
        pay.send_invoice(payment)
        _flash_email(payment)
    return redirect(url_for("payments.detail", payment_id=payment.id))


@bp.route("/payments/<int:payment_id>/change-email", methods=["POST"])
@admin_required
def change_email(payment_id: int):
    """Correct the vendor email an invoice goes to, optionally on the vehicle (and the vendor's other
    vehicles that had the same wrong address) too, and email the invoice again."""
    from ..models import Vehicle
    from ..security import normalize_email
    payment = db.session.get(Payment, payment_id) or abort(404)
    back = redirect(url_for("payments.detail", payment_id=payment.id))
    raw = (request.form.get("vendor_email") or "").strip()
    email = normalize_email(raw)
    if payment.is_void:
        flash("This payment was voided, so its email cannot be changed.", "error")
        return back
    if not email:
        flash("Enter a valid email address, e.g. accounts@vendor.com.", "error")
        return back
    old = payment.vendor_email
    changed = []
    if old != email:
        payment.vendor_email = email
        changed.append(f"invoice {payment.invoice_no}")
    vehicles = []
    if request.form.get("update_vehicle") and current_user.can("edit_vehicles"):
        vehicle = Vehicle.query.filter_by(number=payment.vehicle_number).first()
        if vehicle is not None:
            vehicles.append(vehicle)
            # the vendor's other vehicles that still have the old (wrong or missing) address
            if request.form.get("update_vendor") and vehicle.fleet_partner:
                same = Vehicle.query.filter(db.func.lower(db.func.trim(Vehicle.fleet_partner)) == vehicle.fleet_partner.strip().lower(),
                                            Vehicle.id != vehicle.id).all()
                vehicles += [v for v in same if (v.vendor_email or "") == (old or "") or not v.vendor_email]
        moved = [v for v in vehicles if v.vendor_email != email]
        for v in moved:
            v.vendor_email = email
        if moved:
            changed.append(f"vehicle{'s' if len(moved) != 1 else ''} {', '.join(v.number for v in moved)}")
    if not changed:
        flash(f"The email is already {email}.", "info")
    else:
        audit("email_change", f"Vendor email for {payment.vehicle_number} changed from {old or 'none'} to {email} "
                              f"({'; '.join(changed)})",
              {"payment": payment.invoice_no, "old": old, "new": email, "changed": changed}, commit=False)
        db.session.commit()
        flash(f"Email changed to {email} on {' and '.join(changed)}.", "success")
    if request.form.get("send"):
        pay.send_invoice(payment)
        _flash_email(payment)
    return back


@bp.route("/payments/<int:payment_id>/void", methods=["POST"])
@admin_required
def void(payment_id: int):
    payment = db.session.get(Payment, payment_id) or abort(404)
    reason = (request.form.get("reason") or "").strip()
    if payment.is_void:
        flash("This payment is already void.", "info")
    elif not reason:
        flash("Give a reason for voiding the payment.", "error")
    else:
        had_fines = len(payment.fines)
        pay.void_payment(payment, current_user.id, reason)
        audit("payment_void", f"Voided {payment.invoice_no} ({payment.vehicle_number}, \u20b9{payment.amount:,.2f})",
              {"invoice": payment.invoice_no, "vehicle": payment.vehicle_number, "amount": payment.amount, "reason": reason})
        flash(f"{payment.invoice_no} voided. Its days are pending again and their trips can be changed."
              + (f" Its {had_fines} fine{'s' if had_fines != 1 else ''} will be deducted from the next payment instead." if had_fines else "")
              + (" Its extra amounts are pending again and go into the vehicle's next payment." if payment.extra_amount else ""),
              "info")
    return redirect(url_for("payments.detail", payment_id=payment.id))
