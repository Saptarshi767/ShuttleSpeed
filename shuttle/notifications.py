"""The bell at the top right of every page: what needs someone's attention.

Three kinds, each shown only to roles that can open the page it links to:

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

from .extensions import db
from .models import Fine, Payment, PaymentDay, Trip, Vehicle

SHOW = 3  # entries listed per kind (keeps all three kinds in view); the kind's link opens the full list


@dataclass
class Item:
    plate: str
    detail: str
    href: str
    amount: float | None = None


@dataclass
class Group:
    key: str
    title: str
    summary: str
    href: str
    link_text: str
    count: int
    items: list[Item] = field(default_factory=list)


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


def _holds() -> Group | None:
    # a trip's vehicle-day is settled once a payment that is not void covers it
    settled = exists().where(and_(PaymentDay.payment_id == Payment.id, Payment.voided_at.is_(None),
                                  PaymentDay.vehicle_number == Trip.vehicle_number,
                                  PaymentDay.day == Trip.trip_date)).correlate(Trip)
    on_hold = (Trip.excluded.is_(True), ~settled)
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
                    detail=f"{t.trip_date:%a %d %b}, {t.trip_time:%H:%M}" + (f" · {t.remark}" if t.remark else ""),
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


KINDS = (("view_trips", _holds, "trips on payment hold"),
         ("view_fines", _fines, "fines waiting to be deducted"),
         ("view_vehicles", _missing_email, "vehicles without a vendor email"))


def for_current_user() -> Notifications | None:
    """None when the bell should not be shown: signed out, or a role that sees none of the kinds."""
    if not current_user.is_authenticated:
        return None
    if "_notifications" in g:
        return g._notifications
    allowed = [(build, phrase) for perm, build, phrase in KINDS if current_user.can(perm)]
    result = None
    if allowed:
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
