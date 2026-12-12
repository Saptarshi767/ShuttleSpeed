"""Fines imposed on vehicles (deducted from the next payment) and the list of fine reasons."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import emails
from ..extensions import db
from ..importers import clean_vehicle, to_date, to_float
from ..models import Fine, FineReason, Vehicle, audit, local_today, utcnow, vendor_names, vendor_vehicles
from ..security import admin_required

bp = Blueprint("fines", __name__)

NOTICE_FLASH = {
    "sent": ("success", "Fine notice emailed to {to}."),
    "saved": ("warning", "Email is not set up, so the vendor was not told about this fine."),
    "failed": ("error", "The fine was saved, but the notice email failed: {err}"),
    "no_email": ("warning", "The fine was saved. This vehicle has no vendor email, so no notice was sent."),
}


def _flash_notice(fine: Fine) -> None:
    if fine.email_status in NOTICE_FLASH:
        category, text = NOTICE_FLASH[fine.email_status]
        vehicle = Vehicle.query.filter_by(number=fine.vehicle_number).first()
        flash(text.format(to=vehicle.vendor_email if vehicle else "", err=fine.email_error), category)


@bp.route("/fines", methods=["GET", "POST"])
@login_required
def fines():
    reasons = FineReason.query.filter_by(active=True).order_by(FineReason.name).all()
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        number = clean_vehicle(form.get("vehicle"))
        fine_date = to_date(form.get("fine_date"))
        amount = to_float(form.get("amount"))
        reason = db.session.get(FineReason, int(form["reason_id"])) if (form.get("reason_id") or "").isdigit() else None
        note = (form.get("note") or "").strip()[:500] or None
        errors = []
        if not number:
            errors.append("Enter the vehicle number.")
        elif not Vehicle.query.filter_by(number=number).first():
            errors.append(f"{number} is not on the Vehicles list. Add the vehicle first.")
        if fine_date is None:
            errors.append("Enter the date of the fine.")
        elif fine_date > local_today():
            errors.append("The fine date cannot be in the future.")
        if reason is None or not reason.active:
            errors.append("Choose a reason.")
        if amount is None and reason is not None and reason.default_amount:
            amount = reason.default_amount
        if amount is None or amount <= 0:
            errors.append("Enter the fine amount in rupees.")
        if not errors:
            fine = Fine(vehicle_number=number, fine_date=fine_date, reason_id=reason.id, reason=reason.name,
                        amount=round(amount, 2), note=note, created_by_id=current_user.id)
            db.session.add(fine)
            db.session.commit()
            flash(f"Fine \u20b9{fine.amount:,.2f} imposed on {number} ({reason.name}). "
                  "It will be deducted from the vehicle's next payment.", "success")
            if form.get("notify"):
                emails.send_fine_notice(fine)
                _flash_notice(fine)
            else:
                fine.email_status = "skipped"
                db.session.commit()
            return redirect(url_for("fines.fines", show="outstanding"))
        for e in errors:
            flash(e, "error")

    q = clean_vehicle(request.args.get("q")) or ""
    show = request.args.get("show", "outstanding")
    vendor = (request.args.get("vendor") or "").strip()
    query = Fine.query
    if q:
        query = query.filter(Fine.vehicle_number.contains(q))
    only = vendor_vehicles(vendor)
    if only is not None:
        query = query.filter(Fine.vehicle_number.in_(only or [""]))
    if show == "outstanding":
        query = query.filter(Fine.payment_id.is_(None), Fine.cancelled_at.is_(None))
    elif show == "deducted":
        query = query.filter(Fine.payment_id.isnot(None))
    elif show == "cancelled":
        query = query.filter(Fine.cancelled_at.isnot(None))
    items = query.order_by(Fine.fine_date.desc(), Fine.id.desc()).limit(500).all()
    outstanding = (db.session.query(func.count(Fine.id), func.coalesce(func.sum(Fine.amount), 0))
                   .filter(Fine.payment_id.is_(None), Fine.cancelled_at.is_(None)).one())
    return render_template("fines/list.html", fines=items, reasons=reasons, q=q, show=show, form=form,
                           vendor=vendor, vendors=vendor_names(),
                           vehicles=[v.number for v in Vehicle.query.order_by(Vehicle.number).all()],
                           outstanding_count=outstanding[0], outstanding_total=float(outstanding[1] or 0),
                           today=local_today(), prefill=clean_vehicle(request.args.get("vehicle")) or "")


@bp.route("/fines/<int:fine_id>/cancel", methods=["POST"])
@admin_required
def cancel(fine_id: int):
    fine = db.session.get(Fine, fine_id) or abort(404)
    reason = (request.form.get("reason") or "").strip()[:200]
    if fine.status == "deducted":
        flash(f"This fine was deducted on {fine.payment.invoice_no}. Void that payment first to change it.", "error")
    elif fine.status == "cancelled":
        flash("This fine is already cancelled.", "info")
    elif not reason:
        flash("Give a reason for cancelling the fine.", "error")
    else:
        fine.cancelled_at, fine.cancelled_by_id, fine.cancel_reason = utcnow(), current_user.id, reason
        audit("fine_cancel", f"Cancelled a \u20b9{fine.amount:,.2f} fine on {fine.vehicle_number} ({fine.reason})",
              {"fine": fine.id, "vehicle": fine.vehicle_number, "amount": fine.amount, "reason": reason}, commit=False)
        db.session.commit()
        flash(f"Fine of \u20b9{fine.amount:,.2f} on {fine.vehicle_number} cancelled. It will not be deducted.", "info")
    return redirect(request.referrer or url_for("fines.fines"))


@bp.route("/fines/<int:fine_id>/notify", methods=["POST"])
@login_required
def notify(fine_id: int):
    fine = db.session.get(Fine, fine_id) or abort(404)
    if fine.status == "cancelled":
        flash("This fine is cancelled, so no notice was sent.", "error")
    else:
        emails.send_fine_notice(fine)
        _flash_notice(fine)
    return redirect(request.referrer or url_for("fines.fines"))


# --------------------------------------------------------------------------- reasons


@bp.route("/fines/reasons", methods=["GET", "POST"])
@admin_required
def reasons():
    if request.method == "POST":
        action = request.form.get("action")
        name = (request.form.get("name") or "").strip()[:120]
        amount_raw = (request.form.get("default_amount") or "").strip()
        amount = to_float(amount_raw) if amount_raw else None
        if action == "add":
            if not name:
                flash("Enter the reason.", "error")
            elif amount_raw and (amount is None or amount < 0):
                flash("The usual amount must be a positive number of rupees.", "error")
            elif FineReason.query.filter(func.lower(FineReason.name) == name.lower()).first():
                flash(f"\u201c{name}\u201d is already on the list.", "error")
            else:
                db.session.add(FineReason(name=name, default_amount=amount, active=True))
                db.session.commit()
                flash(f"Reason \u201c{name}\u201d added.", "success")
        elif action in ("save", "toggle"):
            reason = db.session.get(FineReason, int(request.form.get("id") or 0)) or abort(404)
            if action == "toggle":
                reason.active = not reason.active
                db.session.commit()
                flash(f"\u201c{reason.name}\u201d {'can be chosen again' if reason.active else 'hidden from the fine form'}.", "info")
            elif not name:
                flash("The reason cannot be empty.", "error")
            elif amount_raw and (amount is None or amount < 0):
                flash("The usual amount must be a positive number of rupees.", "error")
            else:
                clash = FineReason.query.filter(func.lower(FineReason.name) == name.lower(), FineReason.id != reason.id).first()
                if clash:
                    flash(f"\u201c{name}\u201d is already on the list.", "error")
                else:
                    reason.name, reason.default_amount = name, amount
                    db.session.commit()
                    flash(f"Reason \u201c{name}\u201d saved. Fines already imposed keep the old wording.", "success")
        return redirect(url_for("fines.reasons"))
    items = FineReason.query.order_by(FineReason.active.desc(), FineReason.name).all()
    used = dict(db.session.query(Fine.reason_id, func.count(Fine.id)).group_by(Fine.reason_id).all())
    return render_template("fines/reasons.html", reasons=items, used=used)
