from __future__ import annotations

from datetime import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from .. import billing, payments
from ..extensions import db
from ..importers import to_float, to_int, to_time
from .. import rbac
from ..models import Role, User, get_rules, get_settings, set_settings
from ..security import admin_required, normalize_email
from .auth import validate_user_form

bp = Blueprint("admin", __name__)

SIM_ROWS = 6
DEFAULT_SIM = [("07:40", 25), ("11:30", 23), ("15:20", 23), ("20:10", 25), ("", ""), ("", "")]


def _validate_settings(form) -> tuple[dict, list[str]]:
    errors, values = [], {}
    money = {
        "default_fixed_amount": "Default fixed amount",
        "fixed_amount_min": "Usual fixed minimum",
        "fixed_amount_max": "Usual fixed maximum",
        "middle_trip_rate": "Middle trip rate",
        "capacity_vehicle_rate": "Capacity vehicle rate",
    }
    for key, label in money.items():
        value = to_float(form.get(key))
        if value is None or value < 0:
            errors.append(f"{label} must be a positive amount in rupees.")
        else:
            values[key] = f"{value:g}"
    for key, label in (("morning_cutoff", "Morning cut-off"), ("evening_cutoff", "Evening cut-off")):
        value = to_time(form.get(key))
        if value is None:
            errors.append(f"{label} must be a time like 10:00.")
        else:
            values[key] = value.strftime("%H:%M")
    threshold = to_int(form.get("large_vehicle_threshold"))
    if threshold is None or threshold < 1:
        errors.append("Large vehicle threshold must be a seat count.")
    else:
        values["large_vehicle_threshold"] = str(threshold)
    if form.get("basis") not in billing.BASIS_LABELS:
        errors.append("Choose how capacity-wise trips are counted.")
    else:
        values["basis"] = form["basis"]
    if form.get("single_anchor_policy") not in billing.POLICY_LABELS:
        errors.append("Choose what happens when only one fixed trip qualifies.")
    else:
        values["single_anchor_policy"] = form["single_anchor_policy"]
    statuses = ",".join(s.strip().upper() for s in (form.get("billable_statuses") or "").split(",") if s.strip())
    if not statuses:
        errors.append("Enter at least one billable trip status (e.g. COMPLETED).")
    else:
        values["billable_statuses"] = statuses
    for key, label in (("saturday_fixed_amount", "Saturday fixed amount"), ("saturday_fixed_min", "Saturday slab minimum"),
                       ("saturday_fixed_max", "Saturday slab maximum")):
        value = to_float(form.get(key))
        if value is None or value < 0:
            errors.append(f"{label} must be a positive amount in rupees.")
        else:
            values[key] = f"{value:g}"
    if all(k in values for k in ("saturday_fixed_amount", "saturday_fixed_min", "saturday_fixed_max")):
        lo, hi, amt = (float(values[k]) for k in ("saturday_fixed_min", "saturday_fixed_max", "saturday_fixed_amount"))
        if lo > hi:
            errors.append("Saturday slab minimum cannot be above the maximum.")
        elif not lo <= amt <= hi:
            errors.append(f"Saturday fixed amount must be inside the Saturday slab (\u20b9{lo:,.0f} to \u20b9{hi:,.0f}).")
    name = (form.get("company_name") or "").strip()
    values["company_name"] = name[:60] or "ShuttleSpeed"
    for key, label in (("tds_individual", "TDS for individuals"), ("tds_partnership", "TDS for partnerships"),
                       ("tds_proprietorship", "TDS for proprietorships")):
        value = to_float(form.get(key))
        if value is None or not 0 <= value <= 30:
            errors.append(f"{label} must be a percentage between 0 and 30.")
        else:
            values[key] = f"{value:g}"
    billing_raw = (form.get("billing_email") or "").strip()
    billing_email = normalize_email(billing_raw) if billing_raw else ""
    if billing_raw and not billing_email:
        errors.append("Enter a valid billing email address, or leave it empty.")
    else:
        values["billing_email"] = billing_email
    if not errors and float(values["fixed_amount_min"]) > float(values["fixed_amount_max"]):
        errors.append("Usual fixed minimum cannot be above the maximum.")
    if not errors and values["morning_cutoff"] >= values["evening_cutoff"]:
        errors.append("Morning cut-off must be earlier than the evening cut-off.")
    return values, errors


def _simulate(form):
    status = form.get("sim_status", billing.FIXED)
    if status not in billing.PAYMENT_STATUSES:
        status = billing.FIXED
    terms = billing.VehicleTerms(
        payment_status=status,
        fixed_amount=to_float(form.get("sim_fixed")),
        seat_rate=to_float(form.get("sim_rate")),
        capacity=to_int(form.get("sim_capacity")) or 25,
    )
    trips, rows = [], []
    for i in range(SIM_ROWS):
        t_raw, p_raw = form.get(f"sim_time_{i}", ""), form.get(f"sim_pax_{i}", "")
        rows.append((t_raw, p_raw))
        start = to_time(t_raw)
        if start is None:
            continue
        pax = to_int(p_raw) or 0
        trips.append(billing.TripInput(key=i, start=start, passengers=pax, paid_passengers=pax,
                                       seats=terms.capacity))
    saturday = bool(form.get("sim_saturday"))
    if saturday:  # the "Fixed amount" box is the vehicle's own Saturday amount in this case
        terms = billing.VehicleTerms(payment_status=terms.payment_status, seat_rate=terms.seat_rate,
                                     capacity=terms.capacity, saturday_fixed_amount=terms.fixed_amount)
    result = billing.compute_day(terms, trips, get_rules(), saturday=saturday) if trips else None
    return terms, rows, result


@bp.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    sim_terms, sim_rows, sim_result = None, DEFAULT_SIM, None
    if request.method == "POST" and request.form.get("action") == "save":
        values, errors = _validate_settings(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            set_settings(values)
            flash("Calculation rules saved. All reports now use the new rules.", "success")
            return redirect(url_for("admin.settings"))
    elif request.method == "POST" and request.form.get("action") == "simulate":
        sim_terms, sim_rows, sim_result = _simulate(request.form)
    else:
        sim_terms, sim_rows, sim_result = _simulate({
            **{f"sim_time_{i}": t for i, (t, _) in enumerate(DEFAULT_SIM)},
            **{f"sim_pax_{i}": p for i, (_, p) in enumerate(DEFAULT_SIM)},
        })
    return render_template("settings.html", s=get_settings(), rules=get_rules(), mail=payments.mail_status(),
                           sim_terms=sim_terms, sim_rows=sim_rows, sim_result=sim_result,
                           sim_form=request.form if request.form.get("action") == "simulate" else {})


# --------------------------------------------------------------------------- users


def _role_choices() -> list[Role]:
    return Role.query.order_by(Role.key != "admin", Role.builtin.desc(), Role.name).all()


@bp.route("/users")
@admin_required
def users():
    return render_template("users/list.html", users=User.query.order_by(User.name).all(),
                           role_names={r.key: r.name for r in Role.query.all()})


@bp.route("/users/roles", methods=["GET", "POST"])
@admin_required
def roles():
    return rbac.roles_page(Role, User, db)


@bp.route("/users/new", methods=["GET", "POST"])
@admin_required
def user_new():
    if request.method == "POST":
        data, errors = validate_user_form(request.form)
        role = request.form.get("role", "staff")
        if not Role.query.filter_by(key=role).first():
            errors.append("Choose a role.")
        if not errors:
            user = User(name=data["name"], email=data["email"], phone=data["phone"], role=role, active=True)
            user.set_password(data["password"])
            db.session.add(user)
            db.session.commit()
            flash(f"User {user.name} created. They can sign in with their email or phone number.", "success")
            return redirect(url_for("admin.users"))
        for e in errors:
            flash(e, "error")
    return render_template("users/form.html", user=None, form=request.form, roles=_role_choices())


@bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@admin_required
def user_edit(user_id: int):
    user = db.session.get(User, user_id) or abort(404)
    if request.method == "POST":
        data, errors = validate_user_form(request.form, user=user, require_password=False)
        role = request.form.get("role", user.role)
        active = bool(request.form.get("active"))
        if not Role.query.filter_by(key=role).first():
            errors.append("Choose a role.")
        if user.id == current_user.id and (role != "admin" or not active):
            errors.append("You cannot remove your own administrator access or disable yourself.")
        if not errors and user.is_admin and (role != "admin" or not active):
            remaining = User.query.filter(User.role == "admin", User.active.is_(True), User.id != user.id).count()
            if remaining == 0:
                errors.append("At least one active administrator is required.")
        if not errors:
            user.name, user.email, user.phone = data["name"], data["email"], data["phone"]
            user.role, user.active = role, active
            if data["password"]:
                user.set_password(data["password"])
            db.session.commit()
            flash(f"User {user.name} saved.", "success")
            return redirect(url_for("admin.users"))
        for e in errors:
            flash(e, "error")
    return render_template("users/form.html", user=user, form=request.form, roles=_role_choices())
