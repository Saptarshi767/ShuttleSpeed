from __future__ import annotations

import secrets

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from .. import billing, payments
from ..extensions import db
from ..importers import (IMPORTERS, ImportFileError, clean_vehicle, template_workbook, to_date, to_int,
                         to_time)
from ..models import (Route, Trip, UploadLog, Vehicle, audit, billable_statuses, get_rules, vendor_names,
                      vendor_vehicles)
from ..reports import build_period, resolve_range
from ..security import admin_required, safe_next

bp = Blueprint("trips", __name__)

DAYS_PER_PAGE = 50   # vehicle-days per ledger page
CATEGORY_FILTERS = {
    "pending": "Waiting for payment",
    "paid": "Paid",
    "fixed": "Fixed trips",
    "capacity": "Capacity-wise",
    "special": "Special cases",
    "excluded": "No payment",
    "nonbillable": "Not billable (status)",
}
PAY_CHOICES = ("rules", "none", *billing.TRIP_RULES)   # how one trip is paid: rules, no payment, special case


def _pay_label(trip: Trip) -> str:
    if trip.excluded:
        return "No payment"
    if trip.pay_rule in billing.TRIP_RULES:
        return f"Special case: {billing.TRIP_RULES[trip.pay_rule].lower()}"
    return "As per the payment rules"


def _trip_name(trip: Trip) -> str:
    return f"{trip.trip_code} ({trip.vehicle_number}, {trip.trip_date:%d %b %Y} {billing.fmt_time(trip.trip_time)})"


def _locked_message(trip: Trip, hit) -> str:
    return (f"{trip.vehicle_number} on {trip.trip_date:%d %b %Y} is already paid ({hit.payment.invoice_no}), "
            "so its trips cannot be changed. An administrator can void that payment first.")


@bp.route("/trips")
@login_required
def ledger():
    start, end = resolve_range(request.args)
    vehicle_q = clean_vehicle(request.args.get("vehicle"))
    route_q = (request.args.get("route") or "").strip()
    category = request.args.get("category") or ""
    vendor = (request.args.get("vendor") or "").strip()
    period = build_period(start, end, vehicle_query=vehicle_q or None, vendor=vendor or None)

    query = Trip.query.filter(Trip.trip_date >= start, Trip.trip_date <= end)
    if vehicle_q:
        query = query.filter(Trip.vehicle_number.contains(vehicle_q))
    only = vendor_vehicles(vendor)
    if only is not None:
        query = query.filter(Trip.vehicle_number.in_(only or [""]))
    if route_q:
        query = query.filter(Trip.route_name.ilike(f"%{route_q}%"))
    trips = query.order_by(Trip.trip_date.desc(), Trip.vehicle_number, Trip.trip_time).all()
    paid = payments.paid_days(start, end)
    # how many trips in these dates have a special case, for the line above the table
    special_count = sum(1 for t in trips if t.pay_rule in billing.TRIP_RULES)

    rows = []
    for trip in trips:
        line = period.lines.get(trip.id)
        calc = period.days.get((trip.vehicle_number, trip.trip_date))
        is_paid = (trip.vehicle_number, trip.trip_date) in paid
        if category == "paid" and not is_paid:
            continue
        if category == "pending" and (is_paid or not line or line.amount <= 0):
            continue
        if category == "fixed" and not (line and line.is_fixed):
            continue
        if category == "capacity" and not (line and line.category == billing.CAT_CAPACITY):
            continue
        if category == "special" and trip.pay_rule not in billing.TRIP_RULES:
            continue
        if category == "excluded" and not trip.excluded:
            continue
        if category == "nonbillable" and line is not None:
            continue
        rows.append((trip, line, calc))

    total_amount = round(sum(line.amount for _, line, _ in rows if line), 2)

    # one block per vehicle-day (the unit a vehicle is paid for), trips in time order inside it
    vehicles = {v.number: v for v in Vehicle.query.all()}
    groups: list[dict] = []
    for trip, line, calc in rows:
        key = (trip.trip_date, trip.vehicle_number)
        if not groups or groups[-1]["key"] != key:
            groups.append({"key": key, "day": trip.trip_date, "number": trip.vehicle_number, "calc": calc,
                           "vehicle": vehicles.get(trip.vehicle_number), "hit": paid.get((trip.vehicle_number, trip.trip_date)),
                           "rows": [], "amount": 0.0})
        groups[-1]["rows"].append((trip, line, calc))
        groups[-1]["amount"] = round(groups[-1]["amount"] + (line.amount if line else 0), 2)
    for g in groups:
        g["rows"].sort(key=lambda r: (r[0].trip_time, r[0].trip_code))
    page = max(1, request.args.get("page", 1, type=int))
    pages = max(1, (len(groups) + DAYS_PER_PAGE - 1) // DAYS_PER_PAGE)
    page = min(page, pages)
    visible = groups[(page - 1) * DAYS_PER_PAGE: page * DAYS_PER_PAGE]
    return render_template(
        "trips/ledger.html", groups=visible, rows=rows, count=len(rows), day_count=len(groups),
        total_amount=total_amount, page=page, pages=pages, per_page=DAYS_PER_PAGE,
        period=period, vehicle_q=vehicle_q, route_q=route_q,
        category=category, categories=CATEGORY_FILTERS, paid=paid, vendor=vendor, vendors=vendor_names(),
        routes=[r.name for r in Route.query.order_by(Route.name).all()], special_count=special_count,
    )


@bp.route("/trips/<int:trip_id>/exclude", methods=["POST"])
@login_required
def toggle_exclude(trip_id: int):
    trip = db.session.get(Trip, trip_id) or abort(404)
    hit = payments.paid_day(trip.vehicle_number, trip.trip_date)
    if hit is not None:
        flash(_locked_message(trip, hit), "error")
        return redirect(safe_next(request.form.get("next"), url_for("trips.ledger")))
    trip.excluded = not trip.excluded
    remark = (request.form.get("remark") or "").strip()
    if remark:
        trip.remark = remark
    db.session.commit()
    state = "marked as No Payment" if trip.excluded else "included in payment again"
    flash(f"Trip {trip.trip_code} ({trip.vehicle_number}, {trip.trip_date:%d-%m-%Y} {billing.fmt_time(trip.trip_time)}) {state}.", "success")
    return redirect(safe_next(request.form.get("next"), url_for("trips.ledger")))


@bp.route("/trips/<int:trip_id>/rule", methods=["POST"])
@login_required
def set_rule(trip_id: int):
    """Special case for one trip: pay it as the rules say, as fixed whatever its start time, as
    capacity-wise, or not at all. Everything but the rules needs a reason; each change is audited."""
    trip = db.session.get(Trip, trip_id) or abort(404)
    back = redirect(safe_next(request.form.get("next"), url_for("trips.ledger")))
    hit = payments.paid_day(trip.vehicle_number, trip.trip_date)
    if hit is not None:
        flash(_locked_message(trip, hit), "error")
        return back
    choice = request.form.get("payment") or "rules"
    reason = " ".join((request.form.get("reason") or "").split())[:200]
    if choice not in PAY_CHOICES:
        flash("Choose how this trip is paid.", "error")
        return back
    if choice != "rules" and not reason:
        flash("Give the reason for this special case, e.g. approved late start.", "error")
        return back
    before = _pay_label(trip)
    if choice == "rules":
        trip.pay_rule, trip.rule_note, trip.excluded = None, None, False
    elif choice == "none":
        trip.pay_rule, trip.rule_note, trip.excluded, trip.remark = None, None, True, reason
    else:
        trip.pay_rule, trip.rule_note, trip.excluded = choice, reason, False
    after = _pay_label(trip)
    if before == after and choice == "rules":
        db.session.rollback()
        flash(f"Trip {_trip_name(trip)} is already paid as the payment rules say.", "info")
        return back
    audit("trip_rule", f"{_trip_name(trip)}: {before} -> {after}" + (f" ({reason})" if reason else ""),
          {"trip": trip.trip_code, "vehicle": trip.vehicle_number, "date": trip.trip_date, "time": trip.trip_time,
           "before": before, "after": after, "reason": reason}, commit=False)
    db.session.commit()
    flash(f"Trip {_trip_name(trip)}: {after.lower() if choice != 'rules' else 'paid as the payment rules say again'}. "
          "The day is re-priced to match.", "success")
    return back


def _trip_from_form(trip: Trip, form) -> list[str]:
    errors = []
    vehicle = clean_vehicle(form.get("vehicle_number"))
    trip_date = to_date(form.get("trip_date"))
    trip_time = to_time(form.get("trip_time"))
    booked = to_int(form.get("seats_booked"))
    capacity = to_int(form.get("seat_capacity"))
    code = (form.get("trip_code") or "").strip().upper()
    if not vehicle:
        errors.append("Enter the vehicle number.")
    if not trip_date:
        errors.append("Enter the trip date.")
    if not trip_time:
        errors.append("Enter the start time, e.g. 8:30 AM.")
    choice = form.get("payment")   # absent on older forms, which send the "excluded" checkbox
    rule_note = " ".join((form.get("rule_note") or "").split())[:200] or None
    if choice is not None and choice not in PAY_CHOICES:
        errors.append("Choose how this trip is paid.")
    elif choice in billing.TRIP_RULES and not rule_note:
        errors.append("Give the reason for the special case.")
    if booked is None or booked < 0:
        errors.append("Seats booked must be zero or more.")
    actual_raw = (form.get("paid_passengers") or "").strip()
    actual = to_int(actual_raw) if actual_raw else None
    if actual_raw and (actual is None or actual < 0):
        errors.append("Actual passengers must be zero or more, or left blank.")
    if capacity is not None and capacity < 1:
        errors.append("Seat capacity must be at least 1.")
    if code:
        clash = Trip.query.filter(Trip.trip_code == code).first()
        if clash and clash.id != trip.id:
            errors.append(f"Trip ID {code} already exists.")
    if not errors:
        for number, day in {(trip.vehicle_number, trip.trip_date), (vehicle, trip_date)}:
            hit = payments.paid_day(number, day) if number and day else None
            if hit is not None:
                errors.append(f"{number} on {day:%d %b %Y} is already paid ({hit.payment.invoice_no}). "
                              "Trips on a paid day cannot be added, moved or changed.")
    if errors:
        return errors
    trip.trip_code = code or trip.trip_code or f"M-{secrets.token_hex(3).upper()}"
    trip.vehicle_number = vehicle
    trip.trip_date, trip.trip_time = trip_date, trip_time
    trip.seats_booked = booked
    trip.paid_passengers = actual
    trip.seat_capacity = capacity
    trip.route_name = (form.get("route_name") or "").strip() or None
    route = Route.query.filter_by(name=trip.route_name).first() if trip.route_name else None
    trip.route_code = route.code if route else trip.route_code
    trip.driver_name = (form.get("driver_name") or "").strip() or None
    trip.status = (form.get("status") or "COMPLETED").strip().upper()
    before = _pay_label(trip) if trip.id else None
    if choice is None:
        trip.excluded = bool(form.get("excluded"))
    else:
        trip.excluded = choice == "none"
        trip.pay_rule = choice if choice in billing.TRIP_RULES else None
        trip.rule_note = rule_note if choice in billing.TRIP_RULES else None
    trip.remark = (form.get("remark") or "").strip() or None
    if before is not None and before != _pay_label(trip):
        audit("trip_rule", f"{_trip_name(trip)}: {before} -> {_pay_label(trip)}" + (f" ({rule_note})" if rule_note else ""),
              {"trip": trip.trip_code, "vehicle": trip.vehicle_number, "before": before, "after": _pay_label(trip),
               "reason": rule_note}, commit=False)
    if not Vehicle.query.filter_by(number=vehicle).first():
        db.session.add(Vehicle(number=vehicle, capacity=capacity, route_name=trip.route_name,
                               payment_status=billing.default_status_for_capacity(capacity, get_rules())))
        flash(f"New vehicle {vehicle} was added to Vehicle Configuration with default settings.", "info")
    return []


@bp.route("/trips/new", methods=["GET", "POST"])
@login_required
def trip_new():
    trip = Trip(status="COMPLETED", source="manual")
    if request.method == "POST":
        errors = _trip_from_form(trip, request.form)
        if not errors:
            db.session.add(trip)
            db.session.commit()
            flash(f"Trip {trip.trip_code} added.", "success")
            return redirect(url_for("trips.ledger", **{"from": trip.trip_date.isoformat(), "to": trip.trip_date.isoformat(), "vehicle": trip.vehicle_number}))
        for e in errors:
            flash(e, "error")
    return _trip_form(trip, True)


@bp.route("/trips/<int:trip_id>/edit", methods=["GET", "POST"])
@login_required
def trip_edit(trip_id: int):
    trip = db.session.get(Trip, trip_id) or abort(404)
    if request.method == "POST":
        errors = _trip_from_form(trip, request.form)
        if not errors:
            db.session.commit()
            flash(f"Trip {trip.trip_code} saved.", "success")
            return redirect(url_for("trips.ledger", **{"from": trip.trip_date.isoformat(), "to": trip.trip_date.isoformat(), "vehicle": trip.vehicle_number}))
        db.session.rollback()
        for e in errors:
            flash(e, "error")
    return _trip_form(trip, False)


def _trip_form(trip: Trip, is_new: bool):
    locked = None if is_new or not trip.trip_date else payments.paid_day(trip.vehicle_number, trip.trip_date)
    return render_template(
        "trips/form.html", trip=trip, is_new=is_new, locked=locked,
        form=request.form if request.method == "POST" else None,
        vehicles=[v.number for v in Vehicle.query.order_by(Vehicle.number).all()],
        routes=[r.name for r in Route.query.order_by(Route.name).all()],
        statuses=sorted(billable_statuses() | {"COMPLETED", "CANCELLED"}),
    )


@bp.route("/trips/<int:trip_id>/delete", methods=["POST"])
@admin_required
def trip_delete(trip_id: int):
    trip = db.session.get(Trip, trip_id) or abort(404)
    hit = payments.paid_day(trip.vehicle_number, trip.trip_date)
    if hit is not None:
        flash(_locked_message(trip, hit), "error")
        return redirect(url_for("trips.trip_edit", trip_id=trip.id))
    info = {"trip": trip.trip_code, "vehicle": trip.vehicle_number, "date": trip.trip_date, "time": trip.trip_time,
            "route": trip.route_name, "seats_booked": trip.seats_booked, "actual": trip.paid_passengers}
    db.session.delete(trip)
    audit("trip_delete", f"Deleted trip {trip.trip_code} ({trip.vehicle_number}, {trip.trip_date:%d %b %Y} "
                         f"{billing.fmt_time(trip.trip_time)})", info, commit=False)
    db.session.commit()
    flash(f"Trip {trip.trip_code} deleted. Upload the trip file again to bring it back.", "info")
    return redirect(url_for("trips.ledger"))


# --------------------------------------------------------------------------- uploads

UPLOAD_KINDS = {
    "trips": ("Trip data", "admin-trips export: Trip ID, Vehicle, Date, Time, Seats Booked ..."),
    "revenue": ("Actual passengers and revenue", "admin-revenue bookings (Trip ID, Seats, Realised Revenue incl GST) or the Sheet1 pivot (passengers per vehicle, date and time)"),
    "vehicles": ("Vehicle configuration", "Vehicle, Seat Capacity, Route, Vendor Name, Vendor Email, Vendor Phone (Sheet2 / Raw File / template)"),
}


@bp.route("/uploads", methods=["GET", "POST"])
@login_required
def uploads():
    if request.method == "POST":
        kind = request.form.get("kind")
        file = request.files.get("file")
        if kind not in IMPORTERS:
            flash("Choose what kind of file you are uploading.", "error")
        elif not file or not file.filename:
            flash("Choose a file to upload.", "error")
        else:
            data = file.read()
            try:
                result = IMPORTERS[kind](file.filename, data)
            except ImportFileError as exc:
                db.session.rollback()
                flash(f"{file.filename}: {exc}", "error")
            else:
                db.session.add(UploadLog(kind=kind, filename=file.filename[:255], rows_read=result.rows_read,
                                         inserted=result.inserted, updated=result.updated,
                                         skipped=result.skipped, message=result.summary(),
                                         user_id=current_user.id))
                db.session.commit()
                flash(f"{UPLOAD_KINDS[kind][0]} imported from {file.filename}: {result.summary()}.", "success")
                for note in result.errors[:5]:
                    flash(note, "warning")
        return redirect(url_for("trips.uploads"))
    logs = UploadLog.query.order_by(UploadLog.created_at.desc()).limit(30).all()
    return render_template("trips/uploads.html", kinds=UPLOAD_KINDS, logs=logs)


@bp.route("/uploads/template/<kind>.xlsx")
@login_required
def upload_template(kind: str):
    if kind not in IMPORTERS:
        abort(404)
    return send_file(template_workbook(kind), as_attachment=True, download_name=f"{kind}_template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
