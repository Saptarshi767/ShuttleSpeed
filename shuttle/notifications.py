"""The bell at the top right of every page: what needs someone's attention.

First, change requests (approvals.py): for an administrator, changes other users sent that wait
for approval; for anyone else, the answers (approved / rejected / not applied) to their own
requests that they have not seen yet. Opening Change requests clears those answers.

Then four kinds, each shown only to roles that can open the page it links to:

* Passenger counts missing (upload_files): billable trips on unpaid days with no actual
  passenger count from a revenue (Time Wise) file, so they are paid on seats booked. Only
  when Payment rules count actual passengers.
* Payment on hold (view_trips): trips marked "No payment" on vehicle-days that are not paid
  yet. Once a day is paid it is settled, so its excluded trips stop showing here.
* Fines imposed (view_fines): fines waiting to be deducted from the vehicle's next payment.
* Vendor email missing (view_vehicles): active vehicles without a vendor email, whose invoices
  and fine notices cannot be emailed.

Everything is worked out on each page view from the live tables (a few small queries); nothing
is stored, so a notice goes away as soon as the underlying thing is fixed.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from flask import current_app, g, url_for
from flask_login import current_user
from sqlalchemy import and_, exists, func, or_
from sqlalchemy.exc import SQLAlchemyError

from . import billing
from .extensions import db
from .models import Fine, Payment, PaymentDay, Trip, Vehicle, billable_statuses, get_rules

SHOW = 3  # entries listed per kind (keeps every kind in view); the kind's link opens the full list


@dataclass
class Item:
    plate: str          # vehicle number (first column), unless `tag` or `when` is given
    detail: str
    href: str
    amount: float | None = None
    tag: str | None = None    # a status word in the first column instead, e.g. "Approved"
    tone: str = "plain"       # its tag colour: plain | fixed | capacity | danger
    when: str | None = None   # or the time it happened, e.g. "14 Dec"


@dataclass
class Group:
    key: str
    title: str
    summary: str
    href: str
    link_text: str
    count: int
    items: list[Item] = field(default_factory=list)
    more: bool = True   # the link opens the full list of these items, so it says how many there are


@dataclass
class Notifications:
    groups: list[Group]
    watching: list[str]   # what this user's bell covers, for the "all clear" text

    @property
    def total(self) -> int:
        return sum(grp.count for grp in self.groups)

    @property
    def badge(self) -> str:
        return "99+" if self.total > 99 else str(self.total)

    @property
    def watching_text(self) -> str:
        w = self.watching
        joined = w[0] if len(w) == 1 else ", ".join(w[:-1]) + " and " + w[-1]
        return joined[0].upper() + joined[1:] + " show up here."


def _n(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _settled():
    """True for a trip whose vehicle-day is covered by a payment that is not void."""
    return exists().where(and_(PaymentDay.payment_id == Payment.id, Payment.voided_at.is_(None),
                               PaymentDay.vehicle_number == Trip.vehicle_number,
                               PaymentDay.day == Trip.trip_date)).correlate(Trip)


def missing_count_filter() -> tuple | None:
    """Filter for trips that are paid on seats booked because no revenue (Time Wise) file has
    given their actual passengers: billable, not marked No payment, on a day not paid yet. None
    when Payment rules don't count actual passengers, so there is nothing to warn about."""
    if get_rules().basis != billing.BASIS_PAID_PASSENGERS:
        return None
    statuses = sorted(billable_statuses())
    if not statuses:
        return None
    return (Trip.paid_passengers.is_(None), Trip.excluded.is_(False), func.upper(Trip.status).in_(statuses),
            ~_settled())


def _missing_counts() -> Group | None:
    missing = missing_count_filter()
    if missing is None:
        return None
    count = Trip.query.filter(*missing).count()
    if not count:
        return None
    first, last = db.session.query(func.min(Trip.trip_date), func.max(Trip.trip_date)).filter(*missing).one()
    days = db.session.query(Trip.vehicle_number, Trip.trip_date).filter(*missing).distinct().count()
    latest = (db.session.query(Trip.vehicle_number, Trip.trip_date, func.count(Trip.id)).filter(*missing)
              .group_by(Trip.vehicle_number, Trip.trip_date)
              .order_by(Trip.trip_date.desc(), Trip.vehicle_number).limit(SHOW).all())
    span = f"{first:%d %b}" if first == last else f"{first:%d %b} to {last:%d %b}"
    one = count == 1
    return Group(
        key="counts", title="Passenger counts missing",
        summary=f"{_n(count, 'trip', 'trips')} on {_n(days, 'vehicle-day', 'vehicle-days')} {'has' if one else 'have'} "
                f"no actual passenger count, so {'it is' if one else 'they are'} paid on seats booked. "
                f"Upload the Time Wise file for {span}.",
        href=url_for("trips.uploads") + "#revenue", link_text="Upload the Time Wise file", count=count, more=False,
        items=[Item(plate=number, detail=f"{day:%a %d %b} · {_n(n, 'trip', 'trips')} on seats booked",
                    href=url_for("trips.ledger", vehicle=number, **{"from": day.isoformat(), "to": day.isoformat()}))
               for number, day, n in latest],
    )


def _holds() -> Group | None:
    on_hold = (Trip.excluded.is_(True), ~_settled())
    count = Trip.query.filter(*on_hold).count()
    if not count:
        return None
    first, last = db.session.query(func.min(Trip.trip_date), func.max(Trip.trip_date)).filter(*on_hold).one()
    days = db.session.query(Trip.vehicle_number, Trip.trip_date).filter(*on_hold).distinct().count()
    latest = (Trip.query.filter(*on_hold)
              .order_by(Trip.trip_date.desc(), Trip.vehicle_number, Trip.trip_time).limit(SHOW).all())
    return Group(
        key="hold", title="Payment on hold",
        summary=f"{_n(count, 'trip', 'trips')} marked No payment on "
                f"{_n(days, 'vehicle-day', 'vehicle-days')} not paid yet.",
        href=url_for("trips.ledger", category="excluded", **{"from": first.isoformat(), "to": last.isoformat()}),
        link_text="Open in the trip ledger", count=count,
        items=[Item(plate=t.vehicle_number,
                    detail=f"{t.trip_date:%a %d %b}, {billing.fmt_time(t.trip_time)}" + (f" · {t.remark}" if t.remark else ""),
                    href=url_for("trips.ledger", vehicle=t.vehicle_number,
                                 **{"from": t.trip_date.isoformat(), "to": t.trip_date.isoformat()}))
               for t in latest],
    )


def _fines() -> Group | None:
    from . import format_inr
    waiting = Fine.query.filter(Fine.payment_id.is_(None), Fine.cancelled_at.is_(None))
    count, total = (db.session.query(func.count(Fine.id), func.coalesce(func.sum(Fine.amount), 0))
                    .filter(Fine.payment_id.is_(None), Fine.cancelled_at.is_(None)).one())
    if not count:
        return None
    vehicles = db.session.query(func.count(func.distinct(Fine.vehicle_number))).filter(
        Fine.payment_id.is_(None), Fine.cancelled_at.is_(None)).scalar()
    return Group(
        key="fines", title="Fines imposed",
        summary=f"{_n(count, 'fine', 'fines')} on {_n(vehicles, 'vehicle', 'vehicles')}, "
                f"\u20b9{format_inr(float(total))} in total, to come off the next payment.",
        href=url_for("fines.fines", show="outstanding"), link_text="Open fines imposed", count=count,
        items=[Item(plate=f.vehicle_number, detail=f"{f.fine_date:%d %b} · {f.reason}", amount=f.amount,
                    href=url_for("fines.fines", show="outstanding", q=f.vehicle_number))
               for f in waiting.order_by(Fine.fine_date.desc(), Fine.id.desc()).limit(SHOW)],
    )


def _missing_email() -> Group | None:
    missing = Vehicle.query.filter(Vehicle.active.is_(True),
                                   or_(Vehicle.vendor_email.is_(None), Vehicle.vendor_email == ""))
    count = missing.count()
    if not count:
        return None
    return Group(
        key="email", title="Vendor email missing",
        summary=f"{_n(count, 'vehicle has', 'vehicles have')} no vendor email, so invoices and fine notices "
                "can't be emailed.",
        href=url_for("fleet.vehicles", missing="email"), link_text="Open these vehicles", count=count,
        items=[Item(plate=v.number, detail=v.fleet_partner or "No vendor name",
                    href=url_for("fleet.vehicle_edit", vehicle_id=v.id))
               for v in missing.order_by(Vehicle.number).limit(SHOW)],
    )


def _short_when(stamp) -> str:
    """'2:15 PM' today, '14 Dec' before that (IST)."""
    from .models import local_today, to_ist
    local = to_ist(stamp)
    if local is None:
        return ""
    return billing.fmt_time(local.time()) if local.date() == local_today() else f"{local:%d %b}"


def _change_requests() -> Group | None:
    """Administrators: changes sent by other users, waiting for approval (approvals.py)."""
    from .models import ChangeRequest
    waiting = ChangeRequest.query.filter_by(status="pending")
    count = waiting.count()
    if not count:
        return None
    people = db.session.query(func.count(func.distinct(ChangeRequest.user_id))).filter(
        ChangeRequest.status == "pending").scalar()
    href = url_for("changes.requests", show="waiting")
    return Group(
        key="approvals", title="Change requests",
        summary=f"{_n(count, 'change waits', 'changes wait')} for your approval"
                + (f", from {_n(people, 'user', 'users')}" if people > 1 else "")
                + ". Nothing changes until you approve. You can approve or reject each one.",
        href=href, link_text="Open change requests", count=count,
        items=[Item(plate="", when=_short_when(r.created_at), detail=f"{r.user_name}: {r.headline}",
                    href=f"{href}#cr-{r.id}")
               for r in waiting.order_by(ChangeRequest.created_at.desc()).limit(SHOW)],
    )


ANSWER_TAGS = {"approved": ("Approved", "fixed"), "failed": ("Not applied", "capacity"),
               "rejected": ("Rejected", "danger")}


def _answers() -> Group | None:
    """Anyone else: answers to their own change requests they have not seen yet."""
    from .models import ChangeRequest
    unseen = ChangeRequest.query.filter_by(user_id=current_user.id, seen_by_requester=False)
    count = unseen.count()
    if not count:
        return None
    rows = unseen.order_by(ChangeRequest.decided_at.desc()).limit(SHOW).all()
    if count == 1:
        summary = {"approved": "An administrator approved your change request. It is applied.",
                   "failed": "An administrator approved your change request, but it could not be applied.",
                   "rejected": "An administrator rejected your change request. Nothing was changed."
                   }.get(rows[0].status, "An administrator answered your change request.")
    else:
        per = dict(unseen.with_entities(ChangeRequest.status, func.count(ChangeRequest.id))
                   .group_by(ChangeRequest.status).all())
        parts = [f"{per[s]:,} {word}" for s, word in (("approved", "approved"), ("rejected", "rejected"),
                                                      ("failed", "approved but not applied")) if per.get(s)]
        summary = f"An administrator answered {count:,} of your change requests: " + ", ".join(parts) + "."
    href = url_for("changes.requests", show="decided")
    return Group(
        key="answers", title="Your change requests",
        summary=summary,
        href=href, link_text="Open change requests", count=count,
        items=[Item(plate="", tag=ANSWER_TAGS.get(r.status, (r.status_label, "plain"))[0],
                    tone=ANSWER_TAGS.get(r.status, (r.status_label, "plain"))[1],
                    detail=r.headline + (f" \u00b7 {r.decision_note}" if r.status == "rejected" and r.decision_note else ""),
                    href=f"{href}#cr-{r.id}")
               for r in rows],
    )


KINDS = (("upload_files", _missing_counts, "trips without an actual passenger count"),
         ("view_trips", _holds, "trips on payment hold"),
         ("view_fines", _fines, "fines waiting to be deducted"),
         ("view_vehicles", _missing_email, "vehicles without a vendor email"))


def for_current_user() -> Notifications | None:
    """None when signed out. Change requests come first: changes waiting for approval for an
    administrator, answers to their own requests for anyone else."""
    if not current_user.is_authenticated:
        return None
    if "_notifications" in g:
        return g._notifications
    if current_user.is_admin:
        allowed = [(_change_requests, "changes other users send for your approval")]
    else:
        allowed = [(_answers, "answers to the changes you send for approval")]
    allowed += [(build, phrase) for perm, build, phrase in KINDS if current_user.can(perm)]
    result = None
    try:
        result = Notifications(groups=[grp for grp in (build() for build, _ in allowed) if grp],
                               watching=[phrase for _, phrase in allowed])
    except SQLAlchemyError:  # never let the bell take a page down with it
        db.session.rollback()
        current_app.logger.exception("Notifications could not be loaded")
    g._notifications = result
    return result


def init_app(app) -> None:
    app.jinja_env.globals["notifications"] = for_current_user
