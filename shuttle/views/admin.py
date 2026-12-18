from __future__ import annotations

from datetime import time

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user

from .. import billing, datatools, payments
from ..extensions import db
from ..importers import to_date, to_float, to_int, to_time
from .. import rbac
from ..models import AuditLog, Role, User, audit, get_rules, get_settings, set_settings
from ..security import admin_required, login_throttle, normalize_email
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
            errors.append(f"{label} must be a time like 10:35 AM.")
        else:
            values[key] = value.strftime("%H:%M")   # stored on the 24-hour clock; shown as 10:35 AM
    threshold = to_int(form.get("large_vehicle_threshold"))
    if threshold is None or threshold < 1:
        errors.append("Large vehicle threshold must be a seat count.")
    else:
        values["large_vehicle_threshold"] = str(threshold)
    if form.get("basis") not in billing.BASIS_LABELS:
        errors.append("Choose how capacity-wise trips are counted.")
    else:
        values["basis"] = form["basis"]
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
    # the social pages and website on the banner of vendor emails (banner.py); blank leaves one off
    for key, label in (("youtube_url", "YouTube page"), ("facebook_url", "Facebook page"),
                       ("instagram_url", "Instagram page")):
        address = (form.get(key) or "").strip()
        if address and (not address.lower().startswith(("https://", "http://")) or " " in address or len(address) > 200):
            errors.append(f"{label}: paste the full address of the page, starting with https://.")
        else:
            values[key] = address
    website = (form.get("website") or "").strip()
    if len(website) > 60 or " " in website:
        errors.append("Website on the email banner: one address without spaces, e.g. www.shuttlespeed.com.")
    else:
        values["website"] = website
    sender_raw = (form.get("invoice_sender") or "").strip()
    sender = normalize_email(sender_raw) if sender_raw else ""
    if sender_raw and not sender:
        errors.append("Enter a valid address to send invoices from, e.g. noreply.payments@shuttlespeed.in, or leave it empty.")
    else:
        values["invoice_sender"] = sender
    from ..session_timeout import MAX_MINUTES, MIN_MINUTES
    minutes = to_int(form.get("session_timeout_minutes"))
    if minutes is None or not MIN_MINUTES <= minutes <= MAX_MINUTES:
        errors.append(f"Sign out after must be between {MIN_MINUTES} and {MAX_MINUTES} minutes without activity.")
    else:
        values["session_timeout_minutes"] = str(minutes)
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
    from .. import emails, mailer
    cfg = mailer.config()
    return render_template("settings.html", s=get_settings(), rules=get_rules(), mail=payments.mail_status(),
                           vendor_from=emails.vendor_sender(cfg) if cfg else None,
                           sim_terms=sim_terms, sim_rows=sim_rows, sim_result=sim_result,
                           sim_form=request.form if request.form.get("action") == "simulate" else {})


@bp.route("/settings/test-email", methods=["POST"])
@admin_required
def mail_test():
    """Send a short email from the vendor-email sender to the signed-in user, to check that the
    mail service accepts that sender before any invoice depends on it."""
    from email.message import EmailMessage
    from email.utils import formataddr, make_msgid

    from .. import emails, mailer
    back = redirect(url_for("admin.settings") + "#mail")
    from .. import approvals
    if approvals.in_trial_run():   # checked for approval first (approvals.py): it changes nothing, so it then runs
        return back
    cfg = mailer.config()
    if cfg is None:
        flash("Email is not set up on this server, so nothing could be sent.", "error")
        return back
    if not current_user.email:
        flash("Your account has no email address to send the test to.", "error")
        return back
    s = get_settings()
    company = s.get("company_name") or "ShuttleSpeed"
    sender = emails.vendor_sender(cfg)
    msg = EmailMessage()
    msg["Subject"] = f"Test email: {company} invoices and fine notices"
    msg["From"] = sender
    msg["To"] = formataddr((current_user.name or "", current_user.email))
    if s.get("billing_email"):
        msg["Reply-To"] = s["billing_email"]
    msg["Message-ID"] = make_msgid(domain="shuttle.local")
    msg.set_content(f"This is a test from {company} accounts.\n\nInvoices and fine notices to vendors are sent from "
                    f"{sender}.\nIf this arrived, vendors will get their emails from that address."
                    + (f"\nTheir replies go to {s['billing_email']}." if s.get("billing_email") else "") + "\n")
    try:
        mailer.send(msg, cfg)
    except mailer.MailError as exc:
        flash(f"The test email could not be sent from {sender}: {exc}", "error")
    else:
        flash(f"Test email sent from {sender} to {current_user.email}. Check that inbox, and the spam folder.", "success")
    return back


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


# --------------------------------------------------------------------------- data tools (administrators only)


def _require_admin() -> None:
    """Second check inside the views, on top of rbac: these endpoints are administrator-only and
    are refused with 403 for anyone else, however the request was made."""
    if not (current_user.is_authenticated and current_user.is_admin):
        audit("access_denied", f"Refused {request.endpoint}", {"method": request.method})
        abort(403, description="Only administrators can use the data tools.")


@bp.route("/data")
@admin_required
def data_tools():
    _require_admin()
    start, end = to_date(request.args.get("from")), to_date(request.args.get("to"))
    recent = (AuditLog.query.filter(AuditLog.action.in_(("data_delete", "data_delete_refused", "data_backup")))
              .order_by(AuditLog.created_at.desc()).limit(8).all())
    return render_template("admin/data.html", scopes=datatools.SCOPES, counts=datatools.counts(start, end),
                           all_counts=datatools.counts(), start=start, end=end, recent=recent,
                           confirm_word=datatools.CONFIRM_WORD)


@bp.route("/data/backup.xlsx")
@admin_required
def data_backup():
    _require_admin()
    audit("data_backup", "Downloaded a full backup", datatools.counts())
    from ..models import local_now
    return send_file(datatools.backup_workbook(), as_attachment=True,
                     download_name=f"ShuttleSpeed backup {local_now():%Y-%m-%d %H%M}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/data/delete", methods=["POST"])
@admin_required
def data_delete():
    _require_admin()
    form = request.form
    scopes = [k for k in datatools.SCOPE_KEYS if form.get(f"scope_{k}")]
    start, end = to_date(form.get("from")), to_date(form.get("to"))
    password = form.get("password") or ""
    typed = (form.get("confirm") or "").strip()
    throttle_key = f"wipe|{current_user.id}"
    back = redirect(url_for("admin.data_tools", **({"from": start.isoformat()} if start else {}),
                            **({"to": end.isoformat()} if end else {})))

    def refuse(reason: str, message: str):
        audit("data_delete_refused", f"Deletion refused: {reason}",
              {"scopes": scopes, "from": start, "to": end, "reason": reason})
        flash(message, "error")
        return back

    if login_throttle.blocked(throttle_key):
        return refuse("too many wrong passwords", "Too many wrong passwords. Wait 10 minutes and try again.")
    if not scopes:
        return refuse("nothing selected", "Tick what to delete first.")
    if (form.get("from") and start is None) or (form.get("to") and end is None) or (start and end and start > end):
        return refuse("bad dates", "Check the trip dates: use From on or before To.")
    if not current_user.check_password(password):
        login_throttle.fail(throttle_key)
        return refuse("wrong password", "That password is not right: use the one you sign in with"
                      + (f" as {current_user.email}" if current_user.email else "") + ". Nothing was deleted.")
    if typed != datatools.CONFIRM_WORD:
        return refuse("confirmation word missing",
                      f"Type {datatools.CONFIRM_WORD} in capitals to confirm. Nothing was deleted.")
    login_throttle.reset(throttle_key)
    before = datatools.counts(start, end)
    try:
        done = datatools.delete(scopes, start, end)
    except Exception as exc:  # the transaction was rolled back
        current_app.logger.exception("Data deletion failed")
        return refuse(f"error {exc.__class__.__name__}", "Deletion failed and nothing was changed. Try again.")
    span = ""
    if "trips" in scopes and (start or end):
        span = f" (trips {start:%d %b %Y} to {end:%d %b %Y})" if start and end else \
            (f" (trips from {start:%d %b %Y})" if start else f" (trips up to {end:%d %b %Y})")
    summary = ", ".join(f"{done.get(k, 0):,} {datatools.LABELS[k].lower()}" for k in scopes)
    audit("data_delete", f"Deleted {summary}{span}",
          {"scopes": scopes, "from": start, "to": end, "deleted": done, "before": before})
    flash(f"Deleted {summary}{span}. This is recorded in the audit log.", "success")
    return redirect(url_for("admin.data_tools"))


@bp.route("/audit")
@admin_required
def audit_log():
    _require_admin()
    action = request.args.get("action") or ""
    q = AuditLog.query
    if action in AuditLog.LABELS:
        q = q.filter(AuditLog.action == action)
    entries = q.order_by(AuditLog.created_at.desc()).limit(500).all()
    return render_template("admin/audit.html", entries=entries, action=action, labels=AuditLog.LABELS)
