"""Change requests: every change made by a user who is not an administrator waits for an
administrator's approval (user, 14 Dec 2026: "anything that any user changes should go through
admin approval").

How it works
------------
A before_request hook, registered after the CSRF and role checks, catches every form a signed-in
non-administrator sends (POST and the other write methods), on every tab. Signing in and out, the
user's own account and password, the session keep-alive and the change-request pages themselves are
not held.

The page's own code first runs as a trial: nothing is committed (commit only flushes, and the whole
trial is rolled back) and no email is sent or saved. Then:

* the page refused it (an error message or an error page): the user sees that, as before, and
  nothing is stored, so a request with a mistake in it never reaches the administrator;
* it would not change anything (e.g. "Try a day" on Payment rules, the test email): it runs for
  real, as before;
* otherwise it is stored as a ChangeRequest: the form exactly as sent (uploaded files too), what the
  trial run showed it would change (before -> after), and what the page said it would do. The user
  is told it waits for approval; administrators see it in the bell and on Change requests.

Approving runs the same form again, for real, as the user who sent it. If that no longer works
(e.g. the days were paid in the meantime) the request is marked "Approved, not applied" with the
reason. Rejecting stores the reason. Either way the user who sent it sees the answer in the bell.
Administrators' own changes are applied straight away: they are the approvers.
"""
from __future__ import annotations

import io
import json
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time
from urllib.parse import urlparse

from flask import current_app, flash, g, has_request_context, redirect, request, session, url_for
from flask.globals import request_ctx
from flask.signals import message_flashed
from flask_login import current_user
from sqlalchemy import event, inspect
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import HTTPException

from .extensions import db

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# never held: signing in / out, own account and password, keep-alive, and these pages themselves
EXEMPT_BLUEPRINTS = {"auth", "changes"}
EXEMPT_ENDPOINTS = {"static", "healthz", "session_status", "session_keep_alive"}

# what a request does, by the page it came from
ACTIONS = {
    "fleet.vehicle_new": "Add a vehicle",
    "fleet.vehicle_edit": "Change a vehicle",
    "fleet.vehicle_bulk": "Change vehicles in bulk",
    "fleet.vehicle_delete": "Remove a vehicle",
    "fleet.vehicle_bulk_delete": "Remove vehicles",
    "fleet.route_new": "Add a route",
    "fleet.route_edit": "Change a route",
    "fleet.route_delete": "Delete a route",
    "trips.trip_new": "Add a trip",
    "trips.trip_edit": "Change a trip",
    "trips.trip_delete": "Delete a trip",
    "trips.set_rule": "Special case on a trip",
    "trips.toggle_exclude": "No payment on a trip",
    "trips.uploads": "Upload a file",
    "payments.new": "Record a payment",
    "payments.email": "Email an invoice",
    "payments.change_email": "Correct a vendor email",
    "payments.void": "Void a payment",
    "fines.fines": "Impose a fine",
    "fines.notify": "Email a fine notice",
    "fines.cancel": "Cancel a fine",
    "fines.reasons": "Change fine reasons",
    "extras.extras": "Add an extra amount",
    "extras.cancel": "Cancel an extra amount",
    "admin.settings": "Change payment rules",
}
UPLOAD_KINDS = {"trips": "Trip Wise file", "revenue": "Time Wise file", "vehicles": "vehicle sheet"}

# ------------------------------------------------------------------ how changes are described

# tables that are bookkeeping, not something the administrator decides on
SKIP_TABLES = {"audit_logs", "change_requests", "change_request_files", "auth_codes"}
# rows that belong to another row: counted, not listed one by one
COUNT_ONLY = {"payment_days": ("day in the payment", "days in the payment"),
              "revenue_figures": ("revenue figure", "revenue figures"),
              "upload_logs": ("upload record", "upload records")}
TABLE_NAMES = {"vehicles": ("vehicle", "vehicles"), "trips": ("trip", "trips"), "routes": ("route", "routes"),
               "payments": ("payment", "payments"), "fines": ("fine", "fines"),
               "extra_amounts": ("extra amount", "extra amounts"), "settings": ("payment rule", "payment rules"),
               "fine_reasons": ("fine reason", "fine reasons")}
IGNORE_COLUMNS = {"id", "created_at", "updated_at", "created_by_id", "paid_by_id", "user_id", "source"}
LIST_LIMIT = 25   # listed one by one; beyond this only counted

COLUMN_LABELS = {
    "number": "Vehicle number", "capacity": "Seats", "route_name": "Route", "payment_status": "Paid as",
    "fixed_amount": "Fixed amount", "seat_rate": "Rate per passenger", "fleet_partner": "Vendor name",
    "vendor_email": "Vendor email", "vendor_phone": "Vendor phone", "vendor_type": "Vendor type",
    "saturday_fixed_amount": "Saturday fixed amount", "morning_cutoff": "Own morning time",
    "evening_cutoff": "Own evening time", "fixed_above_limit": "Fixed above the seat limit", "remark": "Remark",
    "active": "Active", "trip_code": "Trip", "vehicle_number": "Vehicle", "trip_date": "Date", "trip_time": "Time",
    "seats_booked": "Seats booked", "paid_passengers": "Passengers", "seat_capacity": "Seat capacity",
    "excluded": "No payment", "pay_rule": "Special case", "rule_note": "Reason", "status": "Status",
    "driver_name": "Driver", "route_code": "Route code", "revenue": "Revenue", "amount": "Amount",
    "reason": "Reason", "note": "Details", "fine_date": "Fine date", "extra_date": "Date",
    "invoice_no": "Invoice", "period_start": "From", "period_end": "To", "paid_on": "Paid on",
    "reference": "Payment reference", "payment_mode": "Payment mode", "gross_amount": "Gross billing", "fine_amount": "Fines",
    "tds_amount": "TDS", "tds_rate": "TDS rate", "extra_amount": "Extra amounts", "email_status": "Invoice email",
    "cancel_reason": "Cancel reason", "void_reason": "Void reason", "value": "Value", "default_amount": "Usual amount",
    "name": "Name", "code": "Code",
}
MONEY_COLUMNS = {"fixed_amount", "seat_rate", "saturday_fixed_amount", "revenue", "amount", "gross_amount",
                 "fine_amount", "tds_amount", "extra_amount", "default_amount", "fixed_amount_total",
                 "capacity_amount"}
SETTING_LABELS = {
    "default_fixed_amount": "Default fixed amount per day", "middle_trip_rate": "Rate for other trips",
    "capacity_vehicle_rate": "Rate for capacity vehicles", "morning_cutoff": "First trip must start by",
    "evening_cutoff": "Last trip must start after", "large_vehicle_threshold": "Capacity-wise for vehicles above",
    "basis": "Count passengers using", "billable_statuses": "Trip statuses that are paid",
    "saturday_fixed_amount": "Default Saturday fixed amount", "saturday_fixed_min": "Saturday slab minimum",
    "saturday_fixed_max": "Saturday slab maximum", "fixed_amount_min": "Usual fixed minimum",
    "fixed_amount_max": "Usual fixed maximum", "tds_individual": "TDS for individuals",
    "tds_partnership": "TDS for partnerships", "tds_proprietorship": "TDS for proprietorships",
    "billing_email": "Billing email", "invoice_sender": "Send invoices from", "company_name": "Company name",
    "session_timeout_minutes": "Sign out after (minutes)",
    "youtube_url": "YouTube page", "facebook_url": "Facebook page", "instagram_url": "Instagram page",
    "website": "Website on email banners",
}


def _fmt(value, column: str = "") -> str:
    from . import billing, format_inr
    from .models import to_ist
    if value is None or value == "":
        return "\u2014"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, datetime):
        local = to_ist(value)
        return f"{local:%d %b %Y}, {billing.fmt_time(local.time())}"
    if isinstance(value, date):
        return f"{value:%d %b %Y}"
    if isinstance(value, time):
        return billing.fmt_time(value)
    if isinstance(value, float) and column in MONEY_COLUMNS:
        return "\u20b9" + format_inr(value, 0 if value.is_integer() else 2)
    if isinstance(value, float):
        return f"{value:g}"
    if column in ("payment_status", "pay_rule") and value in billing.PAYMENT_STATUSES:
        return billing.PAYMENT_STATUSES[value]
    text = str(value)
    return text if len(text) <= 120 else text[:117] + "\u2026"


def _label(obj) -> str:
    """What a row is, in words, e.g. "Vehicle WB13C0657"."""
    from . import billing
    table = obj.__table__.name
    get = lambda name: getattr(obj, name, None)  # noqa: E731
    if table == "vehicles":
        return f"Vehicle {get('number')}"
    if table == "trips":
        when = " ".join(x for x in (f"{get('trip_date'):%d %b}" if get("trip_date") else "",
                                    billing.fmt_time(get("trip_time")) if get("trip_time") else "") if x)
        return f"Trip {get('trip_code') or ''} ({get('vehicle_number')}{', ' + when if when else ''})".replace("Trip  (", "Trip (")
    if table == "payments":
        return f"Payment to {get('vehicle_number')}" + (f" ({get('invoice_no')})" if get("invoice_no") else "")
    if table == "fines":
        return f"Fine on {get('vehicle_number')} ({get('reason')})"
    if table == "extra_amounts":
        return f"Extra amount on {get('vehicle_number')} ({get('reason')})"
    if table == "settings":
        return f"Payment rule \u201c{SETTING_LABELS.get(get('key'), get('key'))}\u201d"
    if table == "routes":
        return f"Route {get('name')}"
    if table == "fine_reasons":
        return f"Fine reason \u201c{get('name')}\u201d"
    one = TABLE_NAMES.get(table, (table.replace("_", " "),))[0]
    return f"{one.capitalize()} #{get('id')}" if get("id") else one.capitalize()


class ChangeTracker:
    """Collects what a trial run would add, change and delete, from SQLAlchemy's flush events."""

    def __init__(self):
        self.items: dict[int, dict] = {}       # id(obj) -> description, for the listed rows
        self.kinds: dict[int, tuple] = {}      # id(obj) -> (table, first kind seen), for the counts
        # the rows themselves, so none is garbage-collected during the trial and its id() reused by a
        # later row (the session only keeps weak references to rows it has flushed)
        self._rows: list = []
        self.listed = Counter()                # rows listed per table
        self.bulk = Counter()                  # bulk UPDATE / DELETE statements per table (e.g. renumbering trips)
        self.actions: list[str] = []           # what else it would do, e.g. "Email invoice ... to ..."
        self.writes = 0

    # SQLAlchemy events -----------------------------------------------------------------
    def before_flush(self, sess, _ctx, _instances):
        for obj in list(sess.new):
            self._note(obj, "add")
        for obj in list(sess.dirty):
            if sess.is_modified(obj, include_collections=False):
                self._note(obj, "change")
        for obj in list(sess.deleted):
            self._note(obj, "delete")

    def on_execute(self, state):
        if state.is_update or state.is_delete or getattr(state, "is_insert", False):
            table = getattr(getattr(state.statement, "table", None), "name", None)
            if table in SKIP_TABLES:
                return
            self.writes += 1
            self.bulk[table or "rows"] += 1

    # ----------------------------------------------------------------------------------
    @staticmethod
    def _changed_fields(state, table: str) -> list[list]:
        """[label, before, after] for each column whose value really changes in this flush
        (setting a field to the value it already has is not a change)."""
        fields = []
        for attr in state.mapper.column_attrs:
            if attr.key in IGNORE_COLUMNS:
                continue
            hist = state.attrs[attr.key].history
            if not hist.has_changes():
                continue
            old = _fmt(hist.deleted[0] if hist.deleted else None, attr.key)
            new = _fmt(hist.added[0] if hist.added else None, attr.key)
            if old != new:
                name = "Value" if table == "settings" and attr.key == "value" else \
                    COLUMN_LABELS.get(attr.key, attr.key.replace("_", " ").capitalize())
                fields.append([name, old, new])
        return fields

    def _note(self, obj, kind: str) -> None:
        table = getattr(getattr(obj, "__table__", None), "name", None)
        if table is None or table in SKIP_TABLES:
            return
        key = id(obj)
        first = self.kinds.get(key)
        changed = None
        if kind == "change" and (first is None or first[1] != "add"):
            changed = self._changed_fields(inspect(obj), table)
            if not changed:   # saved with the values it already had: nothing to approve
                return
        if first is None:
            self.kinds[key] = (table, kind)
            self._rows.append(obj)
            self.writes += 1
        elif kind == "delete" and first[1] != "add":
            self.kinds[key] = (table, "delete")
        if table in COUNT_ONLY:
            return
        item = self.items.get(key)
        if item is None and self.listed[table] >= LIST_LIMIT:
            return
        state = inspect(obj)
        if kind == "delete":
            if item is not None and item["kind"] == "add":   # added and removed again: nothing to show
                self.items.pop(key, None)
                self.listed[table] -= 1
                return
            self.items[key] = {"kind": "delete", "table": table, "label": _label(obj), "fields": []}
        elif kind == "add" or (item is not None and item["kind"] == "add"):
            fields = []
            for attr in state.mapper.column_attrs:
                if attr.key in IGNORE_COLUMNS:
                    continue
                value = getattr(obj, attr.key, None)
                if value is None or value == "" or value is False:
                    continue
                fields.append([COLUMN_LABELS.get(attr.key, attr.key.replace("_", " ").capitalize()), None,
                               _fmt(value, attr.key)])
            self.items[key] = {"kind": "add", "table": table, "label": _label(obj), "fields": fields}
        else:
            known = {f[0]: f for f in (item or {}).get("fields", [])}
            for name, old, new in changed or []:
                if name in known:   # changed again in a later flush: keep the value it had to start with
                    known[name][2] = new
                else:
                    known[name] = [name, old, new]
            fields = [f for f in known.values() if f[1] != f[2]]
            if not fields:
                return
            self.items[key] = {"kind": "change", "table": table, "label": _label(obj), "fields": fields}
        if item is None:
            self.listed[table] += 1

    def result(self) -> dict:
        """{"items": [rows listed one by one (up to LIST_LIMIT per table)],
            "counts": ["1,689 trips added", "3 vehicles changed", ...], "complete": every row is listed,
            "bulk": ["Bulk change to trips ..."], "actions": ["Email invoice ... to ..."]}"""
        from . import format_inr
        per = Counter()
        for table, kind in self.kinds.values():
            per[(table, kind)] += 1
        tables = sorted({t for t, _ in per}, key=lambda t: (t in COUNT_ONLY, t))
        counts = []
        for table in tables:
            one, many = COUNT_ONLY.get(table) or TABLE_NAMES.get(table, (table.replace("_", " "),) * 2)
            parts = []
            for kind, word in (("add", "added"), ("change", "changed"), ("delete", "removed")):
                n = per[(table, kind)]
                if n:
                    parts.append(f"{format_inr(n)} {one if n == 1 else many} {word}")
            if parts:
                counts.append(", ".join(parts))
        # every row is listed one by one, so the counts add nothing (the page shows them for big changes)
        complete = not any(t in COUNT_ONLY for t in tables) and all(
            per[(t, k)] == sum(1 for i in self.items.values() if i["table"] == t and i["kind"] == k) for t, k in per)
        renamed = any(f[0] == COLUMN_LABELS["number"] for i in self.items.values() for f in i["fields"])
        bulk = [f"Bulk change to {TABLE_NAMES.get(t, (None, t.replace('_', ' ')))[1]}"
                + (" (they move to the new vehicle number)" if t == "trips" and renamed else "")
                for t in sorted(self.bulk)]
        return {"items": list(self.items.values()), "counts": counts, "complete": complete, "bulk": bulk,
                "actions": list(self.actions)}


# ------------------------------------------------------------------ trial runs

def in_trial_run() -> bool:
    """True while a held change is being tried out: nothing may leave the app (no email, no files)."""
    try:
        return bool(g.get("trial_run"))
    except RuntimeError:   # outside an app context
        return False


def note_action(text: str) -> None:
    """During a trial run: something the change would do besides changing data (e.g. send an
    email). It is shown to the administrator and makes the request one that needs approval."""
    tracker = g.get("trial_tracker") if in_trial_run() else None
    if tracker is not None:
        tracker.actions.append(text)
        tracker.writes += 1


# per-request caches other modules keep on g; a trial run's answers are thrown away with it
G_CACHES = ("_notifications", "_rbac", "_change_count")


class Trial:
    def __init__(self, response, flashes, tracker, shown):
        self.response, self.flashes, self.tracker = response, flashes, tracker
        self.shown = shown   # the page displayed its messages itself (it rendered a template)

    @property
    def errors(self) -> list[str]:
        return [message for category, message in self.flashes if category == "error"]

    @property
    def notes(self) -> list[str]:
        return [message for category, message in self.flashes if category != "error"]


@contextmanager
def _recording_flashes(app):
    """Collect every message the page flashes, even ones a rendered template has already taken."""
    recorded: list[tuple[str, str]] = []

    def _record(_sender, message, category, **_extra):
        recorded.append((category, message))

    with message_flashed.connected_to(_record, app):
        yield recorded


def _trial_run(view, view_args: dict) -> Trial:
    """Run the page's own code without keeping anything: commit only flushes, and the whole
    transaction is rolled back afterwards. Errors from the page (404 etc.) are raised as usual.
    The user's waiting messages are left as they were, unless the page displayed them."""
    app = current_app._get_current_object()
    sess = db.session()
    tracker = ChangeTracker()
    ctx = request_ctx._get_current_object()
    flashes_before = list(session.get("_flashes", []))
    shown_before = ctx.flashes
    event.listen(sess, "before_flush", tracker.before_flush)
    event.listen(sess, "do_orm_execute", tracker.on_execute)
    sess.commit = sess.flush   # the page's commit()s keep everything in the open transaction
    g.trial_run, g.trial_tracker = True, tracker
    try:
        with _recording_flashes(app) as flashes:
            response = app.make_response(view(**view_args))
    finally:
        g.trial_run = False
        g.pop("trial_tracker", None)
        sess.__dict__.pop("commit", None)
        sess.rollback()
        event.remove(sess, "before_flush", tracker.before_flush)
        event.remove(sess, "do_orm_execute", tracker.on_execute)
        for key in G_CACHES:
            g.pop(key, None)
    shown = ctx.flashes is not shown_before
    ctx.flashes = shown_before
    if flashes_before:
        session["_flashes"] = flashes_before
    else:
        session.pop("_flashes", None)
    return Trial(response, flashes, tracker, shown)


def _back_url() -> str:
    """The page the user sent the form from (same site only), or Change requests."""
    ref = request.referrer
    if ref:
        parsed = urlparse(ref)
        if not parsed.netloc or parsed.netloc.lower() == request.host.lower():
            path = parsed.path or "/"
            if path.startswith("/") and not path.startswith("//"):
                return path + (f"?{parsed.query}" if parsed.query else "")
        from .security import safe_next
        target = safe_next(ref, "")
        if target:
            return target
    return url_for("changes.requests")


def _target_from_args(view_args: dict) -> str | None:
    """What a request is about when the trial run changed no row it lists, from the address
    (e.g. /payments/12/email -> "Payment to WB19L9754 (INV-202612-0012)")."""
    from . import models
    for key, model in (("payment_id", models.Payment), ("fine_id", models.Fine), ("extra_id", models.ExtraAmount),
                       ("trip_id", models.Trip), ("vehicle_id", models.Vehicle), ("route_id", models.Route)):
        if key in view_args:
            obj = db.session.get(model, view_args[key])
            return _label(obj) if obj is not None else None
    return None


def _hold(view):
    """Try the change out, then store it for approval (or let it through, see the module docstring)."""
    from .models import ChangeRequest, ChangeRequestFile, audit
    files = []
    for field, storage in request.files.items(multi=True):
        if storage and storage.filename:
            data = storage.read()
            storage.stream.seek(0)
            files.append((field, storage.filename, storage.mimetype, data))
    trial = _trial_run(view, request.view_args or {})
    if trial.errors or trial.response.status_code >= 400:
        # the page refused it: the user sees why, as before, and nothing is kept
        if trial.shown:   # its page already displays the messages (and any that were waiting)
            session.pop("_flashes", None)
        else:             # e.g. a redirect: the next page shows them
            for category, message in trial.flashes:
                flash(message, category)
        return trial.response
    if not trial.tracker.writes:   # not a change (e.g. "Try a day", a test email): run it for real
        for field, storage in request.files.items(multi=True):
            if storage:
                storage.stream.seek(0)
        return None

    endpoint = request.endpoint
    form = json.dumps([[k, v] for k, v in request.form.items(multi=True) if k != "_csrf"])
    query_string = request.query_string.decode("utf-8", "replace") or None
    same = ChangeRequest.query.filter_by(user_id=current_user.id, status="pending", endpoint=endpoint,
                                         path=request.path, query_string=query_string, form=form).first()
    if same is not None and not files:   # sent twice (e.g. the button clicked again): keep one
        flash(f"This change is already waiting for approval: {same.headline}. Nothing changes until it is approved.",
              "info")
        return redirect(_back_url())
    title = ACTIONS.get(endpoint, endpoint.split(".")[-1].replace("_", " ").capitalize())
    changes = trial.tracker.result()
    labels = [i["label"] for i in changes["items"]]
    if endpoint == "trips.uploads":
        kind = UPLOAD_KINDS.get(request.form.get("kind"), "file")
        names = ", ".join(f[1] for f in files)
        title, target = f"Upload a {kind}", names or None
    elif labels:
        distinct = list(dict.fromkeys(labels))
        target = distinct[0] + (f" and {len(distinct) - 1} more" if len(distinct) > 1 else "")
    else:
        target = _target_from_args(request.view_args or {}) or (changes["counts"] or [None])[0]
    req = ChangeRequest(
        user_id=current_user.id, user_name=current_user.name, user_email=current_user.email,
        endpoint=endpoint, method=request.method, path=request.path, query_string=query_string,
        view_args=json.dumps(request.view_args or {}, default=str), form=form,
        title=title[:200], target=(target or "")[:300] or None,
        notes=json.dumps(trial.notes), changes=json.dumps(changes), status="pending")
    for field, filename, mimetype, data in files:
        req.files.append(ChangeRequestFile(field=field[:60], filename=filename[:255], mimetype=(mimetype or "")[:120] or None,
                                           size=len(data), data=data))
    db.session.add(req)
    db.session.flush()
    audit("change_requested", f"#{req.id} {current_user.name}: {req.headline}"[:500],
          {"request": req.id, "endpoint": endpoint}, commit=False)
    db.session.commit()
    flash(f"Sent to an administrator for approval: {req.headline}. Nothing changes until it is approved. "
          "The answer shows under the bell and on Change requests.", "info")
    # the page's notes and warnings still apply (e.g. "stays capacity-wise", "outside the usual range").
    # Its notes are often what it did ("Trip deleted"), which is only true once approved; its success
    # messages ("saved") are left out, the line above says what happens.
    for category, message in trial.flashes:
        if category == "info":
            flash(f"Once approved: {message}", "info")
        elif category == "warning":
            flash(message, "warning")
    return redirect(_back_url())


# ------------------------------------------------------------------ applying an approved request

def apply(req) -> tuple[bool, list[str]]:
    """Run an approved request for real, as the user who sent it. (ok, what the page said)

    It runs in its own app context, so it has its own database session. The approver's session is
    committed first: on SQLite an open read would otherwise block the change from being saved.
    `req` is expired afterwards; reload it before changing it."""
    from .models import User
    app = current_app._get_current_object()
    request_id, endpoint, path, method = req.id, req.endpoint, req.path, req.method
    query_string, user_id = req.query_string or "", req.user_id
    data = MultiDict([(k, v) for k, v in json.loads(req.form or "[]")])
    for f in req.files:
        data.add(f.field, (io.BytesIO(f.data), f.filename, f.mimetype or "application/octet-stream"))
    view_args = json.loads(req.view_args or "{}")
    db.session.commit()
    view = app.view_functions.get(endpoint)
    if view is None:
        return False, ["This kind of change no longer exists in the app."]
    # on the approver's address, so links built on the way (e.g. the email banner) point at this site
    base_url = request.host_url if has_request_context() else None
    with app.app_context(), app.test_request_context(path, base_url=base_url, method=method,
                                                     query_string=query_string, data=data):
        user = db.session.get(User, user_id) if user_id else None
        if user is None or not user.active:
            return False, ["The user who sent it no longer has an active account."]
        g._login_user = user
        g.applying_change = request_id
        with _recording_flashes(app) as flashes:
            try:
                response = app.make_response(view(**view_args))
            except HTTPException as exc:
                db.session.rollback()
                if exc.code == 404:
                    return False, ["What it changes is no longer there (it may have been deleted)."]
                return False, [exc.description or exc.name]
            except Exception as exc:  # noqa: BLE001 - report, never take the approval page down
                db.session.rollback()
                app.logger.exception("Applying change request %s failed", request_id)
                return False, [f"It stopped with an error ({exc.__class__.__name__}). Check the page it changes "
                               "before sending it again."]
    errors = [m for c, m in flashes if c == "error"]
    if errors or response.status_code >= 400:
        return False, errors or [f"The page answered {response.status_code}."]
    return True, [m for _, m in flashes]


# ------------------------------------------------------------------ set-up

def pending_count() -> int:
    """For the menu: waiting requests (all for an administrator, own for anyone else)."""
    from .models import ChangeRequest
    if not current_user.is_authenticated:
        return 0
    if "_change_count" in g:
        return g._change_count
    query = ChangeRequest.query.filter_by(status="pending")
    if not current_user.is_admin:
        query = query.filter_by(user_id=current_user.id)
    try:
        g._change_count = query.count()
    except Exception:  # noqa: BLE001 - the menu must not take a page down
        db.session.rollback()
        g._change_count = 0
    return g._change_count


def init_app(app) -> None:
    @app.before_request
    def _hold_for_approval():
        if request.method not in WRITE_METHODS:
            return None
        endpoint = request.endpoint
        if not endpoint or endpoint in EXEMPT_ENDPOINTS or endpoint.split(".", 1)[0] in EXEMPT_BLUEPRINTS:
            return None
        if not current_user.is_authenticated or current_user.is_admin:
            return None
        view = current_app.view_functions.get(endpoint)
        if view is None:
            return None
        return _hold(view)

    app.jinja_env.globals["change_request_count"] = pending_count
