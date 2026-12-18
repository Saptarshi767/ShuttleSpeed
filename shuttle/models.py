from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from . import billing
from .extensions import db, login_manager


IST = timezone(timedelta(hours=5, minutes=30), "IST")  # India has no daylight saving


def utcnow() -> datetime:
    """Timestamps are stored as naive UTC; show them with to_ist()."""
    return datetime.utcnow()


def to_ist(value: datetime | None) -> datetime | None:
    """A stored (naive UTC) timestamp as Indian Standard Time."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST)


def local_now() -> datetime:
    return datetime.now(IST)


def local_today() -> date:
    """Today's date in India; the server clock runs on UTC."""
    return local_now().date()


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=True, index=True)
    phone = db.Column(db.String(20), unique=True, nullable=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="staff")
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)
    # set for a starting password; the user must choose a new one after signing in
    must_change_password = db.Column(db.Boolean, nullable=False, default=False)

    @property
    def is_active(self) -> bool:  # used by Flask-Login
        return bool(self.active)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def role_name(self) -> str:
        role = Role.query.filter_by(key=self.role).first()
        return role.name if role else (self.role or "No role")

    def can(self, permission: str) -> bool:
        """True if this user's role includes `permission` (see rbac.PERMISSIONS)."""
        from .rbac import user_permissions
        return permission in user_permissions(self)

    @property
    def initials(self) -> str:
        parts = [p for p in (self.name or "").split() if p]
        return "".join(p[0] for p in parts[:2]).upper() or "U"

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    def get_id(self) -> str:
        # Session id includes a fragment of the password hash so that changing the
        # password signs out every other session / remember-me cookie.
        return f"{self.id}:{self.password_hash[-16:]}"


class AuditLog(db.Model):
    """Who did what to the data: deletions, voids, data wipes and refused attempts.
    The user's name and email are copied in, so entries survive the user being removed."""
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    user_id = db.Column(db.Integer, nullable=True)
    user_name = db.Column(db.String(120), nullable=True)
    user_email = db.Column(db.String(255), nullable=True)
    action = db.Column(db.String(40), nullable=False, index=True)
    summary = db.Column(db.String(500), nullable=False)
    details = db.Column(db.Text, nullable=True)     # JSON
    ip = db.Column(db.String(64), nullable=True)

    LABELS = {
        "data_delete": "Data deleted",
        "data_delete_refused": "Data deletion refused",
        "data_backup": "Backup downloaded",
        "trip_delete": "Trip deleted",
        "vehicle_delete": "Vehicle deleted",
        "route_delete": "Route deleted",
        "payment_void": "Payment voided",
        "fine_cancel": "Fine cancelled",
        "extra_cancel": "Extra amount cancelled",
        "trip_rule": "Trip payment changed",
        "vehicle_special_case": "Vehicle special case",
        "change_requested": "Change sent for approval",
        "change_approved": "Change approved",
        "change_rejected": "Change rejected",
        "change_failed": "Change approved, not applied",
        "change_withdrawn": "Change request withdrawn",
        "email_change": "Vendor email changed",
        "access_denied": "Access refused",
    }

    @property
    def label(self) -> str:
        return self.LABELS.get(self.action, self.action)


def audit(action: str, summary: str, details: dict | None = None, commit: bool = True) -> None:
    """Record an audit entry for the signed-in user (call inside a request)."""
    import json
    from flask import has_request_context, request
    from flask_login import current_user
    user = current_user if has_request_context() and current_user.is_authenticated else None
    db.session.add(AuditLog(
        user_id=user.id if user else None, user_name=user.name if user else None,
        user_email=user.email if user else None, action=action, summary=summary[:500],
        details=json.dumps(details, default=str) if details else None,
        ip=(request.remote_addr if has_request_context() else None)))
    if commit:
        db.session.commit()


class ChangeRequest(db.Model):
    """A change sent by a user who is not an administrator, held until an administrator approves it
    (approvals.py). It keeps the form exactly as sent (uploaded files in ChangeRequestFile) and what
    a trial run of it showed it would change, so the administrator can see before -> after.

    pending:   waiting for an administrator
    applying:  approved a moment ago and being applied (it cannot be approved twice)
    approved:  approved and applied
    failed:    approved, but it could not be applied any more (e.g. the days were paid meanwhile)
    rejected:  rejected by an administrator (decision_note = the reason)
    withdrawn: taken back by the user who sent it
    """
    __tablename__ = "change_requests"

    STATUS_LABELS = {"pending": "Waiting for approval", "applying": "Being applied", "approved": "Approved",
                     "failed": "Approved, not applied", "rejected": "Rejected", "withdrawn": "Withdrawn"}

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    user_name = db.Column(db.String(120), nullable=True)
    user_email = db.Column(db.String(255), nullable=True)
    endpoint = db.Column(db.String(80), nullable=False)
    method = db.Column(db.String(10), nullable=False, default="POST")
    path = db.Column(db.String(500), nullable=False)
    query_string = db.Column(db.Text, nullable=True)
    view_args = db.Column(db.Text, nullable=True)      # JSON
    form = db.Column(db.Text, nullable=True)           # JSON list of [name, value], as sent
    title = db.Column(db.String(200), nullable=False)
    target = db.Column(db.String(300), nullable=True)  # what it is about, e.g. "Vehicle WB13C0657"
    notes = db.Column(db.Text, nullable=True)          # JSON list: what the page said it would do
    changes = db.Column(db.Text, nullable=True)        # JSON: {"items": [...], "counts": [...]}
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    decided_by_name = db.Column(db.String(120), nullable=True)
    decision_note = db.Column(db.String(500), nullable=True)   # why it was rejected
    result = db.Column(db.Text, nullable=True)                 # JSON list: what applying it said
    # False once decided, until the user who sent it has seen the answer (bell)
    seen_by_requester = db.Column(db.Boolean, nullable=False, default=True)

    user = db.relationship("User", foreign_keys=[user_id])
    decided_by = db.relationship("User", foreign_keys=[decided_by_id])
    files = db.relationship("ChangeRequestFile", back_populates="request", cascade="all, delete-orphan",
                            order_by="ChangeRequestFile.id")

    @staticmethod
    def _json(raw, default):
        import json
        try:
            return json.loads(raw) if raw else default
        except ValueError:
            return default

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def note_list(self) -> list[str]:
        return self._json(self.notes, [])

    @property
    def change_list(self) -> dict:
        return self._json(self.changes, {"items": [], "counts": []})

    @property
    def result_list(self) -> list[str]:
        return self._json(self.result, [])

    @property
    def headline(self) -> str:
        return f"{self.title}: {self.target}" if self.target else self.title


class ChangeRequestFile(db.Model):
    """A file uploaded with a change request (e.g. a Trip Wise file), kept until it is decided."""
    __tablename__ = "change_request_files"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("change_requests.id"), nullable=False, index=True)
    field = db.Column(db.String(60), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    mimetype = db.Column(db.String(120), nullable=True)
    size = db.Column(db.Integer, nullable=False, default=0)
    data = db.Column(db.LargeBinary, nullable=False)

    request = db.relationship("ChangeRequest", back_populates="files")


class Role(db.Model):
    """A set of permissions (rbac.PERMISSIONS keys, comma separated). User.role holds Role.key.
    The built-in "admin" role always has every permission; its stored list is ignored."""
    __tablename__ = "roles"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(30), unique=True, nullable=False, index=True)
    name = db.Column(db.String(60), unique=True, nullable=False)
    permissions = db.Column(db.Text, nullable=False, default="")
    builtin = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


def ensure_default_roles() -> None:
    from .rbac import NEW_PERMISSIONS, PERMISSION_KEYS, STAFF_DEFAULT
    roles = {r.key: r for r in Role.query.all()}
    if "admin" not in roles:
        db.session.add(Role(key="admin", name="Administrator", permissions=",".join(PERMISSION_KEYS), builtin=True))
    if "staff" not in roles:
        db.session.add(Role(key="staff", name="Accounts staff", permissions=",".join(STAFF_DEFAULT), builtin=True))
    # once per new permission: roles that had the matching older one get it too, so e.g. staff who
    # impose fines can add extra amounts without an administrator ticking it first
    done = db.session.get(Setting, "permissions_added")
    seen = set((done.value if done else "").split(","))
    for new, like in NEW_PERMISSIONS.items():
        if new in seen:
            continue
        for role in roles.values():
            perms = [p for p in (role.permissions or "").split(",") if p]
            if like in perms and new not in perms:
                role.permissions = ",".join(perms + [new])
        seen.add(new)
    value = ",".join(sorted(p for p in seen if p))
    if done is None:
        db.session.add(Setting(key="permissions_added", value=value))
    else:
        done.value = value
    db.session.commit()


@login_manager.user_loader
def load_user(raw_id: str):
    try:
        user_id, fragment = raw_id.split(":", 1)
        user = db.session.get(User, int(user_id))
    except (ValueError, TypeError):
        return None
    if user is None or user.password_hash[-16:] != fragment:
        return None
    return user


VENDOR_TYPES = {"INDIVIDUAL": "Individual", "PARTNERSHIP": "Partnership", "PROPRIETORSHIP": "Proprietorship"}
# how a payment was made (Pay page), shown on the invoice, the billing email and its banner
PAYMENT_MODES = {"NEFT": "NEFT", "RTGS": "RTGS", "IMPS": "IMPS", "UPI": "UPI", "CHEQUE": "Cheque", "CASH": "Cash"}
TDS_SETTING = {"INDIVIDUAL": "tds_individual", "PARTNERSHIP": "tds_partnership", "PROPRIETORSHIP": "tds_proprietorship"}


class FineReason(db.Model):
    """A reason a fine can be imposed for, with an optional usual amount (Fine reasons page)."""
    __tablename__ = "fine_reasons"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    default_amount = db.Column(db.Float, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class Fine(db.Model):
    """A fine imposed on a vehicle. It is deducted from the vehicle's next payment.

    outstanding: not cancelled and payment_id is None
    deducted:    payment_id set (locked; voiding that payment makes it outstanding again)
    cancelled:   cancelled_at set (only while outstanding)
    """
    __tablename__ = "fines"

    id = db.Column(db.Integer, primary_key=True)
    vehicle_number = db.Column(db.String(20), nullable=False, index=True)
    fine_date = db.Column(db.Date, nullable=False)
    reason_id = db.Column(db.Integer, db.ForeignKey("fine_reasons.id"), nullable=True)
    reason = db.Column(db.String(120), nullable=False)       # snapshot of the reason name
    amount = db.Column(db.Float, nullable=False)
    note = db.Column(db.String(500), nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"), nullable=True, index=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancelled_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    cancel_reason = db.Column(db.String(200), nullable=True)
    # notice email to the vendor: sent | saved | failed | no_email | skipped
    email_status = db.Column(db.String(20), nullable=True)
    email_error = db.Column(db.String(400), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    cancelled_by = db.relationship("User", foreign_keys=[cancelled_by_id])
    payment = db.relationship("Payment", back_populates="fines")

    @property
    def status(self) -> str:
        if self.cancelled_at is not None:
            return "cancelled"
        return "deducted" if self.payment_id else "outstanding"


class ExtraAmount(db.Model):
    """An extra amount added to a vehicle's pay, with a reason (Extra amounts tab). While pending it
    is in the vehicle's total on every page and goes into the vehicle's next payment, whatever its
    date; once paid it belongs to the dates of that payment.

    waiting:   not cancelled and payment_id is None (shown as "Pending")
    paid:      payment_id set (locked; voiding that payment makes it pending again)
    cancelled: cancelled_at set (only while pending)
    """
    __tablename__ = "extra_amounts"

    id = db.Column(db.Integer, primary_key=True)
    vehicle_number = db.Column(db.String(20), nullable=False, index=True)
    extra_date = db.Column(db.Date, nullable=False, index=True)
    reason = db.Column(db.String(120), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    note = db.Column(db.String(500), nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"), nullable=True, index=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancelled_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    cancel_reason = db.Column(db.String(200), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    cancelled_by = db.relationship("User", foreign_keys=[cancelled_by_id])
    payment = db.relationship("Payment", back_populates="extras")

    @property
    def status(self) -> str:
        if self.cancelled_at is not None:
            return "cancelled"
        return "paid" if self.payment_id else "waiting"


class AuthCode(db.Model):
    """A one-time 6-digit code sent by email, for signing in or resetting a password.
    Only an HMAC of the code is stored."""
    __tablename__ = "auth_codes"

    PURPOSES = ("login", "reset")

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    purpose = db.Column(db.String(10), nullable=False)
    code_hash = db.Column(db.String(64), nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)


class Vehicle(db.Model):
    __tablename__ = "vehicles"

    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(20), unique=True, nullable=False, index=True)
    capacity = db.Column(db.Integer, nullable=True)
    route_name = db.Column(db.String(200), nullable=True)
    payment_status = db.Column(db.String(20), nullable=False, default=billing.FIXED)
    fixed_amount = db.Column(db.Float, nullable=True)
    seat_rate = db.Column(db.Float, nullable=True)
    fleet_partner = db.Column(db.String(120), nullable=True)   # shown as "Vendor name"
    vendor_email = db.Column(db.String(255), nullable=True)
    vendor_phone = db.Column(db.String(20), nullable=True)
    # decides the TDS rate (Payment rules > TDS slab)
    vendor_type = db.Column(db.String(20), nullable=False, default="INDIVIDUAL")
    # fixed amount on Saturdays; None = the Saturday default. Always kept inside the Saturday slab.
    saturday_fixed_amount = db.Column(db.Float, nullable=True)
    # this vehicle's own fixed-pair cut-offs (e.g. a route whose first trip is at 10:30);
    # None = the Payment rules times
    morning_cutoff = db.Column(db.Time, nullable=True)
    evening_cutoff = db.Column(db.Time, nullable=True)
    # special case: paid as Fixed although it has more seats than the large-vehicle threshold (27).
    # Only an administrator can set it (Vehicles > Edit or bulk); uploads never undo it.
    fixed_above_limit = db.Column(db.Boolean, nullable=False, default=False)
    remark = db.Column(db.Text, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    @property
    def status_label(self) -> str:
        return billing.PAYMENT_STATUSES.get(self.payment_status, self.payment_status)

    @property
    def vendor_type_label(self) -> str:
        return VENDOR_TYPES.get(self.vendor_type or "INDIVIDUAL", self.vendor_type)

    def terms(self) -> billing.VehicleTerms:
        return billing.VehicleTerms(
            payment_status=self.payment_status,
            fixed_amount=self.fixed_amount,
            seat_rate=self.seat_rate,
            capacity=self.capacity,
            saturday_fixed_amount=self.saturday_fixed_amount,
            morning_cutoff=self.morning_cutoff,
            evening_cutoff=self.evening_cutoff,
            fixed_above_limit=bool(self.fixed_above_limit),
        )

    @property
    def is_fixed_special(self) -> bool:
        """Paid as Fixed above the seat limit, as a special case set by an administrator."""
        return bool(self.fixed_above_limit) and self.payment_status == billing.FIXED


class Route(db.Model):
    __tablename__ = "routes"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), unique=True, nullable=True, index=True)
    name = db.Column(db.String(200), unique=True, nullable=False, index=True)
    origin = db.Column(db.String(120), nullable=True)
    destination = db.Column(db.String(120), nullable=True)
    distance_km = db.Column(db.Float, nullable=True)
    shift = db.Column(db.String(20), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    SHIFTS = ["Morning", "Evening", "Both"]


class Trip(db.Model):
    __tablename__ = "trips"

    id = db.Column(db.Integer, primary_key=True)
    trip_code = db.Column(db.String(40), unique=True, nullable=False, index=True)
    route_code = db.Column(db.String(20), nullable=True)
    route_name = db.Column(db.String(200), nullable=True, index=True)
    vehicle_number = db.Column(db.String(20), nullable=False, index=True)
    driver_name = db.Column(db.String(120), nullable=True)
    fleet_partner = db.Column(db.String(120), nullable=True)
    trip_date = db.Column(db.Date, nullable=False, index=True)
    trip_time = db.Column(db.Time, nullable=False)
    status = db.Column(db.String(30), nullable=False, default="COMPLETED")
    seat_capacity = db.Column(db.Integer, nullable=True)
    seats_booked = db.Column(db.Integer, nullable=False, default=0)
    revenue = db.Column(db.Float, nullable=True)
    paid_passengers = db.Column(db.Integer, nullable=True)
    excluded = db.Column(db.Boolean, nullable=False, default=False)
    remark = db.Column(db.Text, nullable=True)
    # special case set by hand (billing.RULE_FIXED / RULE_CAPACITY); None = the payment rules decide.
    # Uploads never change it.
    pay_rule = db.Column(db.String(20), nullable=True)
    rule_note = db.Column(db.String(200), nullable=True)
    source = db.Column(db.String(20), nullable=False, default="upload")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (db.Index("ix_trips_vehicle_date", "vehicle_number", "trip_date"),)


class Setting(db.Model):
    __tablename__ = "settings"

    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.String(500), nullable=False)


class UploadLog(db.Model):
    __tablename__ = "upload_logs"

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    rows_read = db.Column(db.Integer, nullable=False, default=0)
    inserted = db.Column(db.Integer, nullable=False, default=0)
    updated = db.Column(db.Integer, nullable=False, default=0)
    skipped = db.Column(db.Integer, nullable=False, default=0)
    message = db.Column(db.Text, nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship("User")


class RevenueFigure(db.Model):
    """Actual passengers and revenue per Trip ID from the revenue (Time Wise) files, kept so a
    trip uploaded after its revenue file still gets its count: the upload order doesn't matter."""
    __tablename__ = "revenue_figures"

    id = db.Column(db.Integer, primary_key=True)
    trip_code = db.Column(db.String(40), unique=True, nullable=False, index=True)
    trip_date = db.Column(db.Date, nullable=True, index=True)
    seats = db.Column(db.Integer, nullable=False, default=0)
    revenue = db.Column(db.Float, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class Payment(db.Model):
    """A payout made to a vehicle's vendor. Amounts are a snapshot taken when it was paid."""
    __tablename__ = "payments"

    id = db.Column(db.Integer, primary_key=True)
    invoice_no = db.Column(db.String(30), unique=True, nullable=True, index=True)
    vehicle_number = db.Column(db.String(20), nullable=False, index=True)
    vendor_name = db.Column(db.String(120), nullable=True)
    vendor_email = db.Column(db.String(255), nullable=True)
    vendor_phone = db.Column(db.String(20), nullable=True)
    route_name = db.Column(db.String(200), nullable=True)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    trips = db.Column(db.Integer, nullable=False, default=0)
    passengers = db.Column(db.Integer, nullable=False, default=0)
    fixed_amount = db.Column(db.Float, nullable=False, default=0.0)
    capacity_amount = db.Column(db.Float, nullable=False, default=0.0)
    # amount = net paid to the vendor = gross billing - fines - TDS; gross billing includes extra amounts
    gross_amount = db.Column(db.Float, nullable=True)       # None on payments made before deductions existed
    extra_amount = db.Column(db.Float, nullable=False, default=0.0)
    fine_amount = db.Column(db.Float, nullable=False, default=0.0)
    vendor_type = db.Column(db.String(20), nullable=True)
    tds_rate = db.Column(db.Float, nullable=False, default=0.0)   # percent
    tds_amount = db.Column(db.Float, nullable=False, default=0.0)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    paid_on = db.Column(db.Date, nullable=False)
    payment_mode = db.Column(db.String(20), nullable=True)   # PAYMENT_MODES key; None on older payments
    reference = db.Column(db.String(80), nullable=True)
    note = db.Column(db.Text, nullable=True)
    paid_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # email: sent | saved (mail not set up, .eml kept in instance/outbox) | failed | no_email | skipped
    email_status = db.Column(db.String(20), nullable=True)
    email_error = db.Column(db.String(400), nullable=True)
    emailed_at = db.Column(db.DateTime, nullable=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    voided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    void_reason = db.Column(db.String(200), nullable=True)

    paid_by = db.relationship("User", foreign_keys=[paid_by_id])
    voided_by = db.relationship("User", foreign_keys=[voided_by_id])
    days = db.relationship("PaymentDay", back_populates="payment", order_by="PaymentDay.day",
                           cascade="all, delete-orphan")
    fines = db.relationship("Fine", back_populates="payment", order_by="Fine.fine_date")
    extras = db.relationship("ExtraAmount", back_populates="payment", order_by="ExtraAmount.extra_date")

    @property
    def gross(self) -> float:
        return self.gross_amount if self.gross_amount is not None else self.amount

    @property
    def trip_amount(self) -> float:
        """What the days on the invoice came to, before extra amounts."""
        return round(self.gross - (self.extra_amount or 0), 2)

    @property
    def vendor_type_label(self) -> str:
        return VENDOR_TYPES.get(self.vendor_type or "", self.vendor_type or "")

    @property
    def payment_mode_label(self) -> str:
        return PAYMENT_MODES.get(self.payment_mode or "", self.payment_mode or "")

    @property
    def deductions(self) -> float:
        return round((self.fine_amount or 0) + (self.tds_amount or 0), 2)

    EMAIL_LABELS = {
        "sent": "Emailed",
        "saved": "Not emailed: mail not set up",
        "failed": "Email failed",
        "no_email": "No vendor email",
        "skipped": "Not emailed",
    }

    @property
    def is_void(self) -> bool:
        return self.voided_at is not None

    @property
    def email_label(self) -> str:
        return self.EMAIL_LABELS.get(self.email_status or "skipped", self.email_status or "")


class PaymentDay(db.Model):
    """One vehicle-day covered by a payment. A day with an active payment is locked."""
    __tablename__ = "payment_days"

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"), nullable=False, index=True)
    vehicle_number = db.Column(db.String(20), nullable=False)
    day = db.Column(db.Date, nullable=False)
    trips = db.Column(db.Integer, nullable=False, default=0)
    passengers = db.Column(db.Integer, nullable=False, default=0)
    fixed_amount = db.Column(db.Float, nullable=False, default=0.0)
    capacity_amount = db.Column(db.Float, nullable=False, default=0.0)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    rule = db.Column(db.String(200), nullable=True)

    payment = db.relationship("Payment", back_populates="days")

    __table_args__ = (db.Index("ix_payment_days_vehicle_day", "vehicle_number", "day"),)


def upgrade_schema() -> None:
    """Add columns introduced after the first release to an existing database."""
    inspector = db.inspect(db.engine)
    added = {
        "vehicles": (("vendor_email", "VARCHAR(255)"), ("vendor_phone", "VARCHAR(20)"),
                     ("vendor_type", "VARCHAR(20) NOT NULL DEFAULT 'INDIVIDUAL'"),
                     ("saturday_fixed_amount", "FLOAT"), ("morning_cutoff", "TIME"), ("evening_cutoff", "TIME"),
                     ("fixed_above_limit", "BOOLEAN NOT NULL DEFAULT FALSE")),
        "users": (("must_change_password", "BOOLEAN NOT NULL DEFAULT FALSE"),),
        "payments": (("gross_amount", "FLOAT"), ("fine_amount", "FLOAT NOT NULL DEFAULT 0"),
                     ("vendor_type", "VARCHAR(20)"), ("tds_rate", "FLOAT NOT NULL DEFAULT 0"),
                     ("tds_amount", "FLOAT NOT NULL DEFAULT 0"), ("extra_amount", "FLOAT NOT NULL DEFAULT 0"),
                     ("payment_mode", "VARCHAR(20)")),
        "trips": (("pay_rule", "VARCHAR(20)"), ("rule_note", "VARCHAR(200)")),
    }
    with db.engine.begin() as conn:
        for table, columns in added.items():
            have = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns:
                if name not in have:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


DEFAULT_SETTINGS = {
    "company_name": "ShuttleSpeed",
    "default_fixed_amount": "3500",
    "fixed_amount_min": "3500",
    "fixed_amount_max": "4000",
    "middle_trip_rate": "70",
    "capacity_vehicle_rate": "75",
    "morning_cutoff": "10:00",
    "evening_cutoff": "15:30",
    "basis": billing.BASIS_PAID_PASSENGERS,
    "large_vehicle_threshold": "27",
    "billable_statuses": "COMPLETED",
    # Saturday slab for fixed vehicles
    "saturday_fixed_amount": "2000",
    "saturday_fixed_min": "2000",
    "saturday_fixed_max": "3000",
    # TDS slab, percent of gross billing, by vendor type
    "tds_individual": "1",
    "tds_partnership": "2",
    "tds_proprietorship": "1",
    # accounts contact shown in vendor emails, used as Reply-To and copied on them
    "billing_email": "",
    # From address of vendor emails (invoices, fine notices); blank = the mail settings' sender
    "invoice_sender": "",
    # bottom line of the banner at the top of vendor emails (banner.py), linked under it in the email
    "youtube_url": "https://www.youtube.com/@shuttlespeed-k7o",
    "facebook_url": "https://www.facebook.com/people/Shuttle-Speed/61578917690628/",
    "instagram_url": "https://www.instagram.com/shuttlespeed2026/",
    "website": "www.shuttlespeed.com",
    # sign a user out after this many minutes without activity (session_timeout.py)
    "session_timeout_minutes": "30",
}

DEFAULT_FINE_REASONS = [
    ("Late reporting", 500), ("Trip missed", 1000), ("Vehicle not clean", 300),
    ("Driver misconduct", 1000), ("Over speeding", 1000), ("Unauthorised driver", 2000),
]


def ensure_default_fine_reasons() -> None:
    if FineReason.query.count() == 0:
        for name, amount in DEFAULT_FINE_REASONS:
            db.session.add(FineReason(name=name, default_amount=amount, active=True))
        db.session.commit()


def tds_rate(vendor_type: str | None, settings: dict[str, str] | None = None) -> float:
    """TDS percent for a vendor type, from the slab on the Payment rules page."""
    s = settings or get_settings()
    key = TDS_SETTING.get(vendor_type or "INDIVIDUAL", "tds_individual")
    try:
        return float(s.get(key) or 0)
    except ValueError:
        return 0.0


def ensure_default_settings() -> None:
    existing = {s.key: s for s in Setting.query.all()}
    for key, value in DEFAULT_SETTINGS.items():
        if key not in existing:
            db.session.add(Setting(key=key, value=value))
    # once: databases set up before Dec 2026 counted the trip file's seats booked; switch them to
    # the actual passenger count (revenue file / Time Wise Sheet1). A later manual choice is kept.
    if "basis_actual_migrated" not in existing:
        basis = existing.get("basis")
        if basis is not None and basis.value == billing.BASIS_PASSENGERS:
            basis.value = billing.BASIS_PAID_PASSENGERS
        db.session.add(Setting(key="basis_actual_migrated", value="1"))
    db.session.commit()


def get_settings() -> dict[str, str]:
    values = dict(DEFAULT_SETTINGS)
    values.update({s.key: s.value for s in Setting.query.all()})
    return values


def set_settings(values: dict[str, str]) -> None:
    for key, value in values.items():
        row = db.session.get(Setting, key)
        if row is None:
            db.session.add(Setting(key=key, value=str(value)))
        else:
            row.value = str(value)
    db.session.commit()


def _parse_hhmm(value: str, fallback: time) -> time:
    try:
        hours, minutes = value.strip().split(":")[:2]
        return time(int(hours), int(minutes))
    except (ValueError, AttributeError):
        return fallback


def get_rules(settings: dict[str, str] | None = None) -> billing.Rules:
    s = settings or get_settings()
    return billing.Rules(
        default_fixed_amount=float(s["default_fixed_amount"]),
        middle_trip_rate=float(s["middle_trip_rate"]),
        capacity_vehicle_rate=float(s["capacity_vehicle_rate"]),
        morning_cutoff=_parse_hhmm(s["morning_cutoff"], time(10, 0)),
        evening_cutoff=_parse_hhmm(s["evening_cutoff"], time(15, 30)),
        basis=s["basis"],
        large_vehicle_threshold=int(float(s["large_vehicle_threshold"])),
        saturday_fixed_amount=float(s["saturday_fixed_amount"]),
        saturday_fixed_min=float(s["saturday_fixed_min"]),
        saturday_fixed_max=float(s["saturday_fixed_max"]),
    )


def vendor_names() -> list[str]:
    """Distinct vendor names on the Vehicles list, for the vendor filters."""
    rows = db.session.query(Vehicle.fleet_partner).filter(Vehicle.fleet_partner.isnot(None)).distinct().all()
    return sorted({r[0].strip() for r in rows if r[0] and r[0].strip()}, key=str.lower)


def vendor_vehicles(vendor: str | None) -> set[str] | None:
    """Vehicle numbers of one vendor (case-insensitive), or None when no vendor is chosen."""
    vendor = (vendor or "").strip()
    if not vendor:
        return None
    return {v.number for v in Vehicle.query.filter(db.func.lower(db.func.trim(Vehicle.fleet_partner)) == vendor.lower()).all()}


def billable_statuses(settings: dict[str, str] | None = None) -> set[str]:
    s = settings or get_settings()
    return {x.strip().upper() for x in s["billable_statuses"].split(",") if x.strip()}
