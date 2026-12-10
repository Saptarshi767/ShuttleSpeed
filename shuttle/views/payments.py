from __future__ import annotations

from datetime import date

import io

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from .. import payments as pay
from ..extensions import db
from ..importers import clean_vehicle, to_date
from ..models import Payment, local_today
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
    query = Payment.query
    if q:
        query = query.filter(Payment.vehicle_number.contains(q))
    if show == "active":
        query = query.filter(Payment.voided_at.is_(None))
    elif show == "void":
        query = query.filter(Payment.voided_at.isnot(None))
    items = query.order_by(Payment.paid_on.desc(), Payment.id.desc()).limit(500).all()
    total = round(sum(p.amount for p in items if not p.is_void), 2)
    return render_template("payments/list.html", payments=items, q=q, show=show, total=total)


@bp.route("/payments/new", methods=["GET", "POST"])
@login_required
def new():
    number = clean_vehicle(request.values.get("vehicle"))
    if not number:
        abort(404)
    start, end = resolve_range(request.values)
    if request.method == "POST":
        paid_on = to_date(request.form.get("paid_on")) or local_today()
        reference = (request.form.get("reference") or "").strip()[:80]
        note = (request.form.get("note") or "").strip()[:1000]
        errors = []
        if paid_on > local_today():
            errors.append("The payment date cannot be in the future.")
        if not errors:
            try:
                payment = pay.record_payment(number, start, end, paid_on, reference, note, current_user.id)
            except pay.PaymentError as exc:
                db.session.rollback()
                flash(str(exc), "error")
                return redirect(url_for("main.vehicle_statement", number=number, **{"from": start.isoformat(), "to": end.isoformat()}))
            flash(f"{payment.invoice_no}: \u20b9{payment.amount:,.2f} paid to {payment.vendor_name or number}.", "success")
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
    return render_template("payments/new.html", number=number, period=period, vehicle=vehicle, lines=lines,
                           total=round(sum(c.total for c in lines), 2), mail=pay.mail_status(),
                           today=local_today())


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
        pay.void_payment(payment, current_user.id, reason)
        flash(f"{payment.invoice_no} voided. Its days are pending again and their trips can be changed.", "info")
    return redirect(url_for("payments.detail", payment_id=payment.id))
