from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, or_

from .. import billing, payments
from ..extensions import db
from ..importers import clean_vehicle, split_route, to_float, to_int, to_time
from ..models import (VENDOR_TYPES, Fine, Payment, Route, Trip, Vehicle, audit, get_rules, get_settings, tds_rate,
                      vendor_names, vendor_vehicles)
from ..reports import build_period, resolve_range
from ..security import admin_required, normalize_email, normalize_phone

bp = Blueprint("fleet", __name__)


# --------------------------------------------------------------------------- vehicles


@bp.route("/vehicles")
@login_required
def vehicles():
    start, end = resolve_range(request.args)
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or ""
    query = Vehicle.query
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Vehicle.number.ilike(like.replace(" ", "")), Vehicle.route_name.ilike(like),
                                 Vehicle.fleet_partner.ilike(like)))
    if status in billing.PAYMENT_STATUSES:
        query = query.filter(Vehicle.payment_status == status)
    # "missing=email": the vehicles the notification bell lists as having no vendor email
    missing = "email" if request.args.get("missing") == "email" else ""
    if missing:
        query = query.filter(Vehicle.active.is_(True), or_(Vehicle.vendor_email.is_(None), Vehicle.vendor_email == ""))
    vendor = (request.args.get("vendor") or "").strip()
    only = vendor_vehicles(vendor)
    if only is not None:
        query = query.filter(Vehicle.number.in_(only or [""]))
    items = query.order_by(Vehicle.number).all()
    period = build_period(start, end, vendor=vendor or None)
    stats = {s.number: s for s in period.vehicles}
    balances, balance_total = payments.balances(period)
    fines_waiting = payments.outstanding_fine_totals()
    counts = {
        "all": Vehicle.query.count(),
        billing.FIXED: Vehicle.query.filter_by(payment_status=billing.FIXED).count(),
        billing.CAPACITY: Vehicle.query.filter_by(payment_status=billing.CAPACITY).count(),
    }
    return render_template("vehicles/list.html", vehicles=items, stats=stats, period=period,
                           q=q, status=status, counts=counts, settings=get_settings(), rules=period.rules,
                           balances=balances, balance_total=balance_total, fines_waiting=fines_waiting,
                           vendor=vendor, vendors=vendor_names(), missing=missing)


def _vehicle_from_form(vehicle: Vehicle, form) -> list[str]:
    errors = []
    number = clean_vehicle(form.get("number"))
    if not number:
        errors.append("Enter the vehicle number.")
    else:
        clash = Vehicle.query.filter(Vehicle.number == number).first()
        if clash and clash.id != vehicle.id:
            errors.append(f"Vehicle {number} already exists.")
    capacity = to_int(form.get("capacity"))
    if capacity is None or not 1 <= capacity <= 100:
        errors.append("Capacity must be a number of seats between 1 and 100.")
    status = form.get("payment_status")
    if status not in billing.PAYMENT_STATUSES:
        errors.append("Choose a payment status.")
    fixed_raw, rate_raw = form.get("fixed_amount"), form.get("seat_rate")
    fixed = to_float(fixed_raw)
    rate = to_float(rate_raw)
    if fixed_raw and (fixed is None or fixed < 0):
        errors.append("Fixed amount must be a positive number of rupees.")
    if rate_raw and (rate is None or rate < 0):
        errors.append("Per-passenger rate must be a positive number of rupees.")
    email_raw = (form.get("vendor_email") or "").strip()
    phone_raw = (form.get("vendor_phone") or "").strip()
    email = normalize_email(email_raw) if email_raw else None
    phone = normalize_phone(phone_raw) if phone_raw else None
    if email_raw and not email:
        errors.append("Enter a valid vendor email address, e.g. accounts@vendor.com.")
    if phone_raw and not phone:
        errors.append("Enter a valid vendor phone number (10 digits).")
    if number and vehicle.id and number != vehicle.number and Payment.query.filter_by(vehicle_number=vehicle.number).first():
        errors.append(f"{vehicle.number} already has payments, so its number cannot be changed.")
    if number and vehicle.id and number != vehicle.number and Fine.query.filter_by(vehicle_number=vehicle.number).first():
        errors.append(f"{vehicle.number} has fines, so its number cannot be changed.")
    vendor_type = form.get("vendor_type") or "INDIVIDUAL"
    if vendor_type not in VENDOR_TYPES:
        errors.append("Choose the vendor type.")
    rules = get_rules()
    sat_raw = (form.get("saturday_fixed_amount") or "").strip()
    sat = to_float(sat_raw) if sat_raw else None
    if sat_raw:
        if sat is None or not rules.saturday_fixed_min <= sat <= rules.saturday_fixed_max:
            errors.append(f"Saturday fixed amount must be between \u20b9{rules.saturday_fixed_min:,.0f} "
                          f"and \u20b9{rules.saturday_fixed_max:,.0f}.")
    # this vehicle's own fixed-pair times; blank = the Payment rules times. They can only widen the
    # window (billing.cutoff_window), so a time that would not is dropped, with a note saying why.
    t12 = billing.fmt_time
    cutoffs, dropped = {}, []
    for key, label in (("morning_cutoff", "First trip counts as fixed if it starts by"),
                       ("evening_cutoff", "Last trip counts as fixed if it starts after")):
        raw = (form.get(key) or "").strip()
        cutoffs[key] = to_time(raw) if raw else None
        if raw and cutoffs[key] is None:
            errors.append(f"{label}: enter a time such as 11:00 AM, or leave it blank.")
    if cutoffs["morning_cutoff"] is not None and cutoffs["morning_cutoff"] <= rules.morning_cutoff:
        dropped.append(f"first trip by {t12(cutoffs['morning_cutoff'])} (Payment rules already allow a first trip "
                       f"up to {t12(rules.morning_cutoff)})")
        cutoffs["morning_cutoff"] = None
    if cutoffs["evening_cutoff"] is not None and cutoffs["evening_cutoff"] >= rules.evening_cutoff:
        dropped.append(f"last trip after {t12(cutoffs['evening_cutoff'])} (Payment rules already allow a last trip "
                       f"after {t12(rules.evening_cutoff)})")
        cutoffs["evening_cutoff"] = None
    window = billing.cutoff_window(billing.VehicleTerms(morning_cutoff=cutoffs["morning_cutoff"],
                                                        evening_cutoff=cutoffs["evening_cutoff"]), rules)
    if window.morning_cutoff >= window.evening_cutoff:
        errors.append(f"The first trip's time ({t12(window.morning_cutoff)}) must be earlier than the last trip's "
                      f"({t12(window.evening_cutoff)}).")
    if errors:
        return errors
    if dropped:
        flash(f"Own times not kept for {number}: {'; '.join(dropped)}. A vehicle's own times can only make "
              "the fixed amount easier to get.", "info")
    # "Above 27 all vehicles are capacity wise", except a special case that only an administrator can
    # set (user, 13 Dec 2026): a larger vehicle saved as Fixed by an administrator stays Fixed, with no
    # message. Anyone may edit a vehicle that already is such a special case without undoing it.
    large = billing.is_large(capacity, rules)
    was_special = vehicle.is_fixed_special
    special = False
    if status == billing.FIXED and large:
        if current_user.is_admin or was_special:
            special = True
        else:
            status = billing.CAPACITY
            flash(f"{number} has {capacity} seats, so it stays capacity-wise: only an administrator can set a "
                  f"vehicle above {rules.large_vehicle_threshold} seats to Fixed.", "info")
    if special and not was_special:
        audit("vehicle_special_case", f"{number} ({capacity} seats) paid as Fixed as a special case, above "
                                      f"{rules.large_vehicle_threshold} seats",
              {"vehicle": number, "capacity": capacity, "fixed": fixed, "special": True}, commit=False)
    elif was_special and not special and large:
        audit("vehicle_special_case", f"{number} ({capacity} seats) back to capacity-wise (the {rules.large_vehicle_threshold}"
                                      "-seat rule)", {"vehicle": number, "capacity": capacity, "special": False},
              commit=False)
    vehicle.fixed_above_limit = special
    vehicle.vendor_type = vendor_type
    vehicle.saturday_fixed_amount = sat
    vehicle.morning_cutoff = cutoffs["morning_cutoff"]
    vehicle.evening_cutoff = cutoffs["evening_cutoff"]
    vehicle.vendor_email = email
    vehicle.vendor_phone = phone
    vehicle.number = number
    vehicle.capacity = capacity
    vehicle.route_name = (form.get("route_name") or "").strip() or None
    vehicle.payment_status = status
    vehicle.fixed_amount = fixed
    vehicle.seat_rate = rate
    vehicle.fleet_partner = (form.get("fleet_partner") or "").strip() or None
    vehicle.remark = (form.get("remark") or "").strip() or None
    vehicle.active = bool(form.get("active"))
    return []


def _fixed_range_warning(vehicle: Vehicle) -> None:
    if vehicle.payment_status != billing.FIXED or vehicle.fixed_amount is None:
        return
    s = get_settings()
    low, high = float(s["fixed_amount_min"]), float(s["fixed_amount_max"])
    if not low <= vehicle.fixed_amount <= high:
        flash(f"Note: fixed amount \u20b9{vehicle.fixed_amount:,.0f} is outside the usual "
              f"\u20b9{low:,.0f} \u2013 \u20b9{high:,.0f} range.", "warning")


@bp.route("/vehicles/new", methods=["GET", "POST"])
@login_required
def vehicle_new():
    vehicle = Vehicle(payment_status=billing.FIXED, active=True)
    if request.method == "POST":
        errors = _vehicle_from_form(vehicle, request.form)
        if not errors:
            db.session.add(vehicle)
            db.session.commit()
            _fixed_range_warning(vehicle)
            flash(f"Vehicle {vehicle.number} added.", "success")
            return redirect(url_for("fleet.vehicles"))
        for e in errors:
            flash(e, "error")
    return _vehicle_form(vehicle, is_new=True)


@bp.route("/vehicles/<int:vehicle_id>/edit", methods=["GET", "POST"])
@login_required
def vehicle_edit(vehicle_id: int):
    vehicle = db.session.get(Vehicle, vehicle_id) or abort(404)
    old_number = vehicle.number
    if request.method == "POST":
        errors = _vehicle_from_form(vehicle, request.form)
        if not errors:
            if vehicle.number != old_number:
                Trip.query.filter_by(vehicle_number=old_number).update({"vehicle_number": vehicle.number})
            db.session.commit()
            _fixed_range_warning(vehicle)
            flash(f"Vehicle {vehicle.number} saved.", "success")
            return redirect(url_for("fleet.vehicles"))
        db.session.rollback()
        for e in errors:
            flash(e, "error")
    return _vehicle_form(vehicle, is_new=False)


def _usual_times(number: str | None) -> dict | None:
    """When this vehicle's first and last trips of the day start (latest 14 days on file), so the
    own-time fields can be filled in against real trips."""
    if not number:
        return None
    rows = (db.session.query(Trip.trip_date, func.min(Trip.trip_time), func.max(Trip.trip_time))
            .filter(Trip.vehicle_number == number, Trip.excluded.is_(False))
            .group_by(Trip.trip_date).order_by(Trip.trip_date.desc()).limit(14).all())
    if not rows:
        return None

    def describe(times) -> str:
        values = [billing.fmt_time(t) for t in sorted({t.replace(second=0, microsecond=0) for t in times})]
        return ", ".join(values) if len(values) <= 3 else f"{values[0]} to {values[-1]}"

    return {"days": len(rows), "first": describe(r[1] for r in rows), "last": describe(r[2] for r in rows)}


def _vehicle_form(vehicle: Vehicle, is_new: bool):
    settings = get_settings()
    rules = get_rules(settings)
    form = request.form if request.method == "POST" else None
    trip_count = 0 if is_new else Trip.query.filter_by(vehicle_number=vehicle.number).count()
    return render_template("vehicles/form.html", vehicle=vehicle, is_new=is_new, form=form,
                           routes=Route.query.order_by(Route.name).all(), settings=settings,
                           trip_count=trip_count, vendor_types=VENDOR_TYPES, rules=rules,
                           window=billing.cutoff_window(vehicle.terms(), rules),
                           usual=None if is_new else _usual_times(vehicle.number),
                           tds_slab={k: f"{tds_rate(k, settings):g}" for k in VENDOR_TYPES})


@bp.route("/vehicles/<int:vehicle_id>/delete", methods=["POST"])
@admin_required
def vehicle_delete(vehicle_id: int):
    vehicle = db.session.get(Vehicle, vehicle_id) or abort(404)
    db.session.delete(vehicle)
    audit("vehicle_delete", f"Deleted vehicle {vehicle.number}",
          {"vehicle": vehicle.number, "status": vehicle.payment_status, "fixed": vehicle.fixed_amount,
           "vendor": vehicle.fleet_partner}, commit=False)
    db.session.commit()
    flash(f"Vehicle {vehicle.number} removed from configuration. Its trips are kept and will use default rules.", "info")
    return redirect(url_for("fleet.vehicles"))


@bp.route("/vehicles/bulk-delete", methods=["POST"])
@admin_required
def vehicle_bulk_delete():
    """Delete the ticked vehicles. Trips, payments and fines keep their vehicle number."""
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
    vehicles = Vehicle.query.filter(Vehicle.id.in_(ids)).order_by(Vehicle.number).all() if ids else []
    if not vehicles:
        flash("Select at least one vehicle to delete.", "error")
        return redirect(request.referrer or url_for("fleet.vehicles"))
    numbers = [v.number for v in vehicles]
    waiting = Fine.query.filter(Fine.vehicle_number.in_(numbers), Fine.payment_id.is_(None),
                                Fine.cancelled_at.is_(None)).count()
    for v in vehicles:
        db.session.delete(v)
    audit("vehicle_delete", f"Deleted {len(numbers)} vehicles in bulk", {"vehicles": numbers}, commit=False)
    db.session.commit()
    shown = ", ".join(numbers[:8]) + (f" and {len(numbers) - 8} more" if len(numbers) > 8 else "")
    flash(f"Deleted {len(numbers)} vehicle{'s' if len(numbers) != 1 else ''}: {shown}. Their trips and payments are kept"
          " and are now priced with default rules." + (f" {waiting} waiting fine{'s' if waiting != 1 else ''} stay on file."
                                                       if waiting else ""), "info")
    return redirect(request.referrer or url_for("fleet.vehicles"))


@bp.route("/vehicles/bulk", methods=["POST"])
@login_required
def vehicle_bulk():
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
    status = request.form.get("payment_status")
    fixed = to_float(request.form.get("fixed_amount"))
    rate_raw = request.form.get("seat_rate")
    rate = to_float(rate_raw)
    email_raw = (request.form.get("vendor_email") or "").strip()
    email = normalize_email(email_raw) if email_raw else None
    back = redirect(request.referrer or url_for("fleet.vehicles"))
    if not ids:
        flash("Select at least one vehicle.", "error")
        return back
    if email_raw and not email:
        flash(f"\u201c{email_raw}\u201d is not a valid email address. Nothing was changed.", "error")
        return back
    if status not in billing.PAYMENT_STATUSES and fixed is None and rate is None and not email:
        flash("Choose a payment status, fixed amount, rate or vendor email to apply.", "error")
        return back
    rules = get_rules()
    count, kept_capacity, emails, specials = 0, [], [], []
    for vehicle in Vehicle.query.filter(Vehicle.id.in_(ids)).order_by(Vehicle.number).all():
        if status in billing.PAYMENT_STATUSES:
            large = billing.is_large(vehicle.capacity, rules)
            if status == billing.FIXED and large and not (current_user.is_admin or vehicle.is_fixed_special):
                kept_capacity.append(vehicle.number)   # above the seat threshold: Fixed only by an administrator
            else:
                special = status == billing.FIXED and large   # an administrator's special case
                if special and not vehicle.is_fixed_special:
                    specials.append(vehicle.number)
                vehicle.payment_status = status
                vehicle.fixed_above_limit = special
        if fixed is not None and fixed >= 0:
            vehicle.fixed_amount = fixed
        if rate is not None and rate >= 0:
            vehicle.seat_rate = rate
        if email and vehicle.vendor_email != email:
            emails.append((vehicle.number, vehicle.vendor_email))
            vehicle.vendor_email = email
        count += 1
    if emails:
        audit("email_change", f"Vendor email set to {email} on {len(emails)} vehicle{'s' if len(emails) != 1 else ''} "
                              f"in bulk ({', '.join(n for n, _ in emails[:20])})",
              {"new": email, "vehicles": {n: old for n, old in emails}}, commit=False)
    if specials:
        audit("vehicle_special_case", f"Paid as Fixed as a special case, above {rules.large_vehicle_threshold} seats, "
                                      f"in bulk: {', '.join(specials[:20])}", {"vehicles": specials}, commit=False)
    db.session.commit()
    flash(f"Updated {count} vehicle(s)." + (f" Vendor email is now {email} on {len(emails)} of them." if emails else "")
          + (f" Fixed as a special case (above {rules.large_vehicle_threshold} seats): {', '.join(specials)}." if specials else ""),
          "success")
    if kept_capacity:
        flash(f"Kept as capacity: only an administrator can set vehicles above {rules.large_vehicle_threshold} seats "
              f"to Fixed ({', '.join(kept_capacity)}).", "info")
    return redirect(url_for("fleet.vehicles"))


# --------------------------------------------------------------------------- routes


@bp.route("/routes")
@login_required
def routes():
    start, end = resolve_range(request.args)
    q = (request.args.get("q") or "").strip()
    query = Route.query
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Route.name.ilike(like), Route.code.ilike(like)))
    items = query.order_by(Route.code.is_(None), Route.code, Route.name).all()
    period = build_period(start, end)
    stats = {b.key: b for b in period.routes}
    return render_template("routes/list.html", routes=items, stats=stats, period=period, q=q)


def _route_from_form(route: Route, form) -> list[str]:
    errors = []
    name = (form.get("name") or "").strip()
    code = (form.get("code") or "").strip().upper() or None
    if not name:
        errors.append("Enter the route name.")
    else:
        clash = Route.query.filter(Route.name == name).first()
        if clash and clash.id != route.id:
            errors.append("A route with that name already exists.")
    if code:
        clash = Route.query.filter(Route.code == code).first()
        if clash and clash.id != route.id:
            errors.append(f"Route code {code} is already used.")
    distance_raw = form.get("distance_km")
    distance = to_float(distance_raw)
    if distance_raw and (distance is None or distance < 0):
        errors.append("Distance must be a positive number of kilometres.")
    shift = form.get("shift") or None
    if shift and shift not in Route.SHIFTS:
        errors.append("Choose a valid shift.")
    if errors:
        return errors
    origin, destination = split_route(name)
    route.name, route.code = name, code
    route.origin = (form.get("origin") or "").strip() or origin
    route.destination = (form.get("destination") or "").strip() or destination
    route.distance_km, route.shift = distance, shift
    route.active = bool(form.get("active"))
    return []


@bp.route("/routes/new", methods=["GET", "POST"])
@login_required
def route_new():
    route = Route(active=True)
    if request.method == "POST":
        errors = _route_from_form(route, request.form)
        if not errors:
            db.session.add(route)
            db.session.commit()
            flash(f"Route {route.name} added.", "success")
            return redirect(url_for("fleet.routes"))
        for e in errors:
            flash(e, "error")
    return render_template("routes/form.html", route=route, is_new=True,
                           form=request.form if request.method == "POST" else None)


@bp.route("/routes/<int:route_id>/edit", methods=["GET", "POST"])
@login_required
def route_edit(route_id: int):
    route = db.session.get(Route, route_id) or abort(404)
    if request.method == "POST":
        errors = _route_from_form(route, request.form)
        if not errors:
            db.session.commit()
            flash(f"Route {route.name} saved.", "success")
            return redirect(url_for("fleet.routes"))
        db.session.rollback()
        for e in errors:
            flash(e, "error")
    return render_template("routes/form.html", route=route, is_new=False,
                           form=request.form if request.method == "POST" else None)


@bp.route("/routes/<int:route_id>/delete", methods=["POST"])
@admin_required
def route_delete(route_id: int):
    route = db.session.get(Route, route_id) or abort(404)
    db.session.delete(route)
    audit("route_delete", f"Deleted route {route.name}", {"route": route.name, "code": route.code}, commit=False)
    db.session.commit()
    flash(f"Route {route.name} deleted. Trips keep their route name.", "info")
    return redirect(url_for("fleet.routes"))
