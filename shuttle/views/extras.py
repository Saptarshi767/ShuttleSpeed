"""Extra amounts added to a vehicle's pay, each with a reason. An extra amount counts in its
vehicle's total for its date and is paid with the payment that covers that date."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import payments
from ..extensions import db
from ..importers import clean_vehicle, to_date, to_float
from ..models import ExtraAmount, Vehicle, audit, local_today, utcnow, vendor_names, vendor_vehicles
from ..security import admin_required

bp = Blueprint("extras", __name__)


def _past_reasons() -> list[str]:
    """Reasons used before, most used first, offered as suggestions in the form."""
    rows = (db.session.query(ExtraAmount.reason, func.count(ExtraAmount.id))
            .group_by(ExtraAmount.reason).order_by(func.count(ExtraAmount.id).desc()).limit(30).all())
    return [r[0] for r in rows if r[0]]


@bp.route("/extras", methods=["GET", "POST"])
@login_required
def extras():
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        number = clean_vehicle(form.get("vehicle"))
        extra_date = to_date(form.get("extra_date"))
        amount = to_float(form.get("amount"))
        reason = " ".join((form.get("reason") or "").split())[:120]
        note = (form.get("note") or "").strip()[:500] or None
        errors = []
        if not number:
            errors.append("Enter the vehicle number.")
        elif not Vehicle.query.filter_by(number=number).first():
            errors.append(f"{number} is not on the Vehicles list. Add the vehicle first.")
        if extra_date is None:
            errors.append("Enter the date the extra amount is for.")
        elif extra_date > local_today():
            errors.append("The date cannot be in the future.")
        if amount is None or amount <= 0:
            errors.append("Enter the extra amount in rupees.")
        if not reason:
            errors.append("Give the reason for the extra amount.")
        if not errors:
            extra = ExtraAmount(vehicle_number=number, extra_date=extra_date, reason=reason,
                                amount=round(amount, 2), note=note, created_by_id=current_user.id)
            db.session.add(extra)
            db.session.commit()
            flash(f"Extra amount \u20b9{extra.amount:,.2f} added to {number} for {extra_date:%d %b %Y} ({reason}). "
                  "It is part of the vehicle's total for that date and is paid with it.", "success")
            hit = payments.paid_day(number, extra_date)
            if hit is not None:  # still payable: a payment for that date picks up just the extra amount
                flash(f"{number} on {extra_date:%d %b %Y} is already paid ({hit.payment.invoice_no}), so this extra "
                      "amount is pending on its own. Pay it from the vehicle's statement for that date.", "warning")
            return redirect(url_for("extras.extras", show="waiting"))
        for e in errors:
            flash(e, "error")

    q = clean_vehicle(request.args.get("q")) or ""
    show = request.args.get("show", "waiting")
    vendor = (request.args.get("vendor") or "").strip()
    query = ExtraAmount.query
    if q:
        query = query.filter(ExtraAmount.vehicle_number.contains(q))
    only = vendor_vehicles(vendor)
    if only is not None:
        query = query.filter(ExtraAmount.vehicle_number.in_(only or [""]))
    if show == "waiting":
        query = query.filter(ExtraAmount.payment_id.is_(None), ExtraAmount.cancelled_at.is_(None))
    elif show == "paid":
        query = query.filter(ExtraAmount.payment_id.isnot(None))
    elif show == "cancelled":
        query = query.filter(ExtraAmount.cancelled_at.isnot(None))
    items = query.order_by(ExtraAmount.extra_date.desc(), ExtraAmount.id.desc()).limit(500).all()
    waiting = (db.session.query(func.count(ExtraAmount.id), func.coalesce(func.sum(ExtraAmount.amount), 0))
               .filter(ExtraAmount.payment_id.is_(None), ExtraAmount.cancelled_at.is_(None)).one())
    return render_template("extras/list.html", extras=items, q=q, show=show, form=form,
                           vendor=vendor, vendors=vendor_names(), reasons=_past_reasons(),
                           vehicles=[v.number for v in Vehicle.query.order_by(Vehicle.number).all()],
                           waiting_count=waiting[0], waiting_total=float(waiting[1] or 0),
                           today=local_today(), prefill=clean_vehicle(request.args.get("vehicle")) or "",
                           prefill_date=to_date(request.args.get("date")))


@bp.route("/extras/<int:extra_id>/cancel", methods=["POST"])
@admin_required
def cancel(extra_id: int):
    extra = db.session.get(ExtraAmount, extra_id) or abort(404)
    reason = (request.form.get("reason") or "").strip()[:200]
    if extra.status == "paid":
        flash(f"This extra amount was paid on {extra.payment.invoice_no}. Void that payment first to change it.", "error")
    elif extra.status == "cancelled":
        flash("This extra amount is already cancelled.", "info")
    elif not reason:
        flash("Give a reason for cancelling the extra amount.", "error")
    else:
        extra.cancelled_at, extra.cancelled_by_id, extra.cancel_reason = utcnow(), current_user.id, reason
        audit("extra_cancel", f"Cancelled a \u20b9{extra.amount:,.2f} extra amount on {extra.vehicle_number} "
                              f"({extra.reason}, {extra.extra_date:%d %b %Y})",
              {"extra": extra.id, "vehicle": extra.vehicle_number, "amount": extra.amount, "reason": reason},
              commit=False)
        db.session.commit()
        flash(f"Extra amount of \u20b9{extra.amount:,.2f} on {extra.vehicle_number} cancelled. It will not be paid.", "info")
    return redirect(request.referrer or url_for("extras.extras"))
