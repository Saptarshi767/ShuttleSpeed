"""Role-based access control.

Every page and action belongs to one permission. Roles (table `roles`) hold a set of
permissions, and each user has one role. The built-in "admin" role always has every
permission and is the only role that can manage users and roles. Administrators edit
the other roles on Users and access > Roles and permissions.

Checks run centrally before each request (ENDPOINTS below), so a hidden tab cannot be
reached by typing its address either. Templates use current_user.can("...") to hide
links and buttons.
"""
from __future__ import annotations

from flask import abort, flash, g, redirect, render_template, request, url_for
from flask_login import current_user

ADMIN = "admin"

# (key, group, label, what it allows) in the order shown on the Roles page
PERMISSIONS: list[tuple[str, str, str, str]] = [
    ("view_dashboard", "Settlement", "This period", "The settlement dashboard"),
    ("view_report", "Settlement", "Payment report", "Vehicle-by-day report and its Excel download"),
    ("view_statement", "Settlement", "Vehicle statements", "Day-by-day statement of one vehicle"),
    ("view_trips", "Settlement", "Trip ledger", "See every trip and how it was priced"),
    ("edit_trips", "Settlement", "Change trips", "Add and edit trips, mark trips no pay"),
    ("delete_trips", "Settlement", "Delete trips", "Delete a trip"),
    ("view_payments", "Settlement", "Payments", "Payment history, invoices and email previews"),
    ("make_payments", "Settlement", "Record payments", "Pay vehicles and email invoices"),
    ("void_payments", "Settlement", "Void payments", "Void a payment, unlocking its days"),
    ("view_fines", "Settlement", "Fines imposed", "See fines and their status"),
    ("impose_fines", "Settlement", "Impose fines", "Impose fines and email fine notices"),
    ("cancel_fines", "Settlement", "Cancel fines", "Cancel a fine that is waiting"),
    ("view_extras", "Settlement", "Extra amounts", "See extra amounts added to vehicles and their status"),
    ("add_extras", "Settlement", "Add extra amounts", "Add an extra amount, with a reason, to a vehicle's pay"),
    ("cancel_extras", "Settlement", "Cancel extra amounts", "Cancel an extra amount that is waiting"),
    ("upload_files", "Data", "Upload files", "Upload vehicle, trip and revenue files"),
    ("view_vehicles", "Data", "Vehicles", "See the vehicle list and terms"),
    ("edit_vehicles", "Data", "Change vehicles", "Add, edit and bulk-update vehicles"),
    ("delete_vehicles", "Data", "Delete vehicles", "Remove vehicles, one at a time or in bulk"),
    ("view_routes", "Data", "Routes", "See the route list"),
    ("edit_routes", "Data", "Change routes", "Add and edit routes"),
    ("delete_routes", "Data", "Delete routes", "Delete a route"),
    ("payment_rules", "Administration", "Payment rules", "Rates, cut-offs, Saturday slab, TDS and billing email"),
    ("fine_reasons", "Administration", "Fine reasons", "Edit the list of fine reasons"),
]
PERMISSION_KEYS = [p[0] for p in PERMISSIONS]
LABELS = {p[0]: p[2] for p in PERMISSIONS}

# what "Accounts staff" could do before roles existed
STAFF_DEFAULT = [k for k in PERMISSION_KEYS if k not in
                 ("delete_trips", "void_payments", "cancel_fines", "cancel_extras", "delete_vehicles", "delete_routes",
                  "payment_rules", "fine_reasons")]

# permissions added after roles were set up -> the existing permission that grants them once to
# every role that has it (models.ensure_default_roles)
NEW_PERMISSIONS = {"view_extras": "view_fines", "add_extras": "impose_fines", "cancel_extras": "cancel_fines"}

# endpoint -> permission, or (permission for GET/HEAD, permission for other methods)
ENDPOINTS: dict[str, str | tuple[str, str]] = {
    "main.dashboard": "view_dashboard",
    "main.payment_report": "view_report",
    "main.payment_export": "view_report",
    "main.vehicle_statement": "view_statement",
    "trips.ledger": "view_trips",
    "trips.trip_new": "edit_trips",
    "trips.trip_edit": ("view_trips", "edit_trips"),
    "trips.toggle_exclude": "edit_trips",
    "trips.set_rule": "edit_trips",
    "trips.trip_delete": "delete_trips",
    "trips.uploads": "upload_files",
    "trips.upload_template": "upload_files",
    "payments.history": "view_payments",
    "payments.detail": "view_payments",
    "payments.invoice": "view_payments",
    "payments.email_preview": "view_payments",
    "payments.new": "make_payments",
    "payments.email": "make_payments",
    "payments.change_email": "make_payments",
    "payments.void": "void_payments",
    "fines.fines": ("view_fines", "impose_fines"),
    "fines.notify": "impose_fines",
    "fines.cancel": "cancel_fines",
    "fines.reasons": "fine_reasons",
    "extras.extras": ("view_extras", "add_extras"),
    "extras.cancel": "cancel_extras",
    "fleet.vehicles": "view_vehicles",
    "fleet.vehicle_new": "edit_vehicles",
    "fleet.vehicle_edit": ("view_vehicles", "edit_vehicles"),
    "fleet.vehicle_bulk": "edit_vehicles",
    "fleet.vehicle_delete": "delete_vehicles",
    "fleet.vehicle_bulk_delete": "delete_vehicles",
    "fleet.routes": "view_routes",
    "fleet.route_new": "edit_routes",
    "fleet.route_edit": ("view_routes", "edit_routes"),
    "fleet.route_delete": "delete_routes",
    "admin.settings": "payment_rules",
    "admin.mail_test": "payment_rules",
}
# only the admin role, never grantable: whoever manages access could otherwise give themselves anything
ADMIN_ONLY = {"admin.users", "admin.user_new", "admin.user_edit", "admin.roles",
              "admin.data_tools", "admin.data_backup", "admin.data_delete", "admin.audit_log",
              # approving changes (approvals.py): only administrators decide
              "changes.approve", "changes.reject"}
# refused with a 403 and written to the audit log, never silently redirected
SENSITIVE = {"admin.data_tools", "admin.data_backup", "admin.data_delete"}
# open to every signed-in user (or to everyone)
OPEN = {"static", "healthz", "auth.setup", "auth.login", "auth.code_login", "auth.forgot", "auth.reset",
        "auth.change_password", "auth.logout", "auth.account", "session_status", "session_keep_alive",
        # everyone sees their own change requests (administrators see all), and can withdraw their own
        "changes.requests", "changes.withdraw", "changes.file",
        # the banner picture in vendor emails: opened by the vendor's mail program, signed address (banner.py)
        "email_banner"}

# where to land after signing in, first allowed wins
HOME_ORDER = [("view_dashboard", "main.dashboard"), ("view_report", "main.payment_report"),
              ("view_payments", "payments.history"), ("view_vehicles", "fleet.vehicles"),
              ("view_trips", "trips.ledger"), ("view_fines", "fines.fines"), ("view_extras", "extras.extras"),
              ("upload_files", "trips.uploads"),
              ("view_routes", "fleet.routes"), ("payment_rules", "admin.settings"), ("fine_reasons", "fines.reasons")]


def required(endpoint: str | None, method: str = "GET") -> str | None:
    rule = ENDPOINTS.get(endpoint or "")
    if isinstance(rule, tuple):
        return rule[0] if method in ("GET", "HEAD") else rule[1]
    return rule


def parse(raw: str | None) -> set[str]:
    return {p for p in (raw or "").split(",") if p in LABELS}


def user_permissions(user) -> frozenset[str]:
    """Permissions of `user`, cached for the request."""
    if user is None or not getattr(user, "is_authenticated", False):
        return frozenset()
    if user.role == ADMIN:
        return frozenset(PERMISSION_KEYS)
    cache = g.setdefault("_rbac", {})
    if user.id not in cache:
        from .models import Role
        role = Role.query.filter_by(key=user.role).first()
        cache[user.id] = frozenset(parse(role.permissions) if role else ())
    return cache[user.id]


def home_endpoint(user) -> str:
    perms = user_permissions(user)
    return next((ep for perm, ep in HOME_ORDER if perm in perms), "auth.account")


def home_url(user=None) -> str:
    return url_for(home_endpoint(user if user is not None else current_user))


def allowed(endpoint: str | None, method: str = "GET", user=None) -> bool:
    user = user if user is not None else current_user
    if endpoint in ADMIN_ONLY:
        return bool(user.is_authenticated and user.role == ADMIN)
    perm = required(endpoint, method)
    return perm is None or perm in user_permissions(user)


def init_app(app) -> None:
    @app.before_request
    def _check_access():
        ep = request.endpoint
        if not ep or ep in OPEN or not current_user.is_authenticated:
            return None  # sign-in checks happen in the views
        if allowed(ep, request.method):
            return None
        if ep in SENSITIVE:
            from .models import audit
            audit("access_denied", f"Refused {ep} for {current_user.email or current_user.name} (role {current_user.role})",
                  {"method": request.method, "path": request.path})
            abort(403, description="Only administrators can use the data tools.")
        home = home_endpoint(current_user)
        if ep == "main.dashboard" and home != ep:  # the dashboard is the default landing page
            return redirect(url_for(home))
        if request.method in ("GET", "HEAD"):
            if home == ep:  # nothing else to send them to
                abort(403, description="Your role does not include any page yet. Ask an administrator.")
            flash("Your role does not include that page.", "error")
            return redirect(url_for(home))
        flash("Your role does not allow that action.", "error")
        return redirect(request.referrer or url_for(home))

    app.jinja_env.globals.update(home_url=home_url, rbac_permissions=PERMISSIONS)


def roles_page(Role, User, db):
    """GET/POST handler for Users and access > Roles and permissions (admin only)."""
    import re as _re
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save":
            for role in Role.query.filter(Role.key != ADMIN).all():
                role.permissions = ",".join(k for k in PERMISSION_KEYS
                                            if request.form.get(f"p-{role.id}-{k}"))
            db.session.commit()
            flash("Permissions saved. They apply from the next page each user opens.", "success")
        elif action == "add":
            name = (request.form.get("name") or "").strip()[:60]
            key = _re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:30]
            copy = Role.query.filter_by(key=request.form.get("copy_from") or "").first()
            if not name or not key:
                flash("Enter a name for the role.", "error")
            elif key == ADMIN or Role.query.filter((Role.key == key) | (db.func.lower(Role.name) == name.lower())).first():
                flash(f"A role called \u201c{name}\u201d already exists.", "error")
            else:
                perms = PERMISSION_KEYS if copy and copy.key == ADMIN else sorted(parse(copy.permissions) if copy else ())
                db.session.add(Role(key=key, name=name, permissions=",".join(perms), builtin=False))
                db.session.commit()
                flash(f"Role \u201c{name}\u201d added. Tick what it can see, then save.", "success")
        elif action == "rename":
            role = db.session.get(Role, int(request.form.get("id") or 0)) or abort(404)
            name = (request.form.get("name") or "").strip()[:60]
            if role.key == ADMIN:
                flash("The Administrator role cannot be renamed.", "error")
            elif not name:
                flash("Enter a name for the role.", "error")
            elif Role.query.filter(db.func.lower(Role.name) == name.lower(), Role.id != role.id).first():
                flash(f"A role called \u201c{name}\u201d already exists.", "error")
            else:
                role.name = name
                db.session.commit()
                flash("Role renamed.", "success")
        elif action == "delete":
            role = db.session.get(Role, int(request.form.get("id") or 0)) or abort(404)
            in_use = User.query.filter_by(role=role.key).count()
            if role.builtin:
                flash(f"\u201c{role.name}\u201d is built in and cannot be deleted.", "error")
            elif in_use:
                flash(f"{in_use} user{'s' if in_use != 1 else ''} still {'have' if in_use != 1 else 'has'} the role "
                      f"\u201c{role.name}\u201d. Move them to another role first.", "error")
            else:
                db.session.delete(role)
                db.session.commit()
                flash(f"Role \u201c{role.name}\u201d deleted.", "info")
        return redirect(url_for("admin.roles"))
    roles = Role.query.order_by(Role.key != ADMIN, Role.builtin.desc(), Role.name).all()
    counts = dict(db.session.query(User.role, db.func.count(User.id)).group_by(User.role).all())
    groups: dict[str, list] = {}
    for key, group, label, desc in PERMISSIONS:
        groups.setdefault(group, []).append((key, label, desc))
    return render_template("users/roles.html", roles=roles, counts=counts, groups=groups,
                           role_perms={r.id: (set(PERMISSION_KEYS) if r.key == ADMIN else parse(r.permissions)) for r in roles})
