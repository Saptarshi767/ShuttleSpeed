from __future__ import annotations

from flask import Blueprint, abort, render_template, request, send_file
from flask_login import login_required

from .. import billing, payments
from ..models import Trip, UploadLog, Vehicle, vendor_names
from ..reports import build_period, data_bounds, export_workbook, resolve_range

bp = Blueprint("main", __name__)


@bp.route("/")
@login_required
def dashboard():
    start, end = resolve_range(request.args)
    period = build_period(start, end)
    top = sorted(period.vehicles, key=lambda s: -s.total)[:8]
    mode_counts = {m: 0 for m in billing.MODE_LABELS}
    for calc in period.days.values():
        mode_counts[calc.result.mode] += 1
    max_day = max((b.total for b in period.dates), default=0) or 1
    low, high = data_bounds()
    balances, balance_total = payments.balances(period)
    return render_template(
        "dashboard.html", period=period, top=top, mode_counts=mode_counts, max_day=max_day,
        balances=balances, balance_total=balance_total,
        vehicles_configured=Vehicle.query.count(), trips_total=Trip.query.count(),
        recent_uploads=UploadLog.query.order_by(UploadLog.created_at.desc()).limit(5).all(),
        data_low=low, data_high=high,
    )


def _report_filters():
    start, end = resolve_range(request.args)
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or None
    if status not in billing.PAYMENT_STATUSES:
        status = None
    vendor = (request.args.get("vendor") or "").strip() or None
    return start, end, q, status, vendor


@bp.route("/reports/payment")
@login_required
def payment_report():
    start, end, q, status, vendor = _report_filters()
    period = build_period(start, end, vehicle_query=q, payment_status=status, vendor=vendor)
    view = request.args.get("view", "payout")
    if view not in ("payout", "trips", "passengers"):
        view = "payout"
    balances, balance_total = payments.balances(period)
    return render_template("reports/payment.html", period=period, q=q, status=status, view=view,
                           balances=balances, balance_total=balance_total, vendor=vendor, vendors=vendor_names())


@bp.route("/reports/payment.xlsx")
@login_required
def payment_export():
    start, end, q, status, vendor = _report_filters()
    period = build_period(start, end, vehicle_query=q, payment_status=status, vendor=vendor)
    safe_vendor = "".join(ch for ch in (vendor or "") if ch.isalnum() or ch in " -_").strip()
    filename = f"Vehicle Payment {start:%d.%m.%Y} to {end:%d.%m.%Y}{' - ' + safe_vendor if safe_vendor else ''}.xlsx"
    return send_file(export_workbook(period), as_attachment=True, download_name=filename,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/reports/vehicle/<number>")
@login_required
def vehicle_statement(number: str):
    start, end = resolve_range(request.args)
    period = build_period(start, end, vehicle_query=number)
    summary = next((s for s in period.vehicles if s.number == number), None)
    vehicle = Vehicle.query.filter_by(number=number).first()
    if summary is None and vehicle is None:
        abort(404)
    period.vehicles = [s for s in period.vehicles if s.number == number]
    balances, _ = payments.balances(period)
    balance = balances.get(number)
    paid = payments.paid_days(start, end, [number])
    fines = payments.outstanding_fines(number)
    # pending = days not paid + extra amounts waiting in these dates; settle them as the Pay page will
    waiting = payments.waiting_extras(number, start, end)
    days_pending = round((balance.pending if balance else 0) - sum(e.amount for e in waiting), 2)
    settlement = payments.settle(days_pending, fines, vehicle.vendor_type if vehicle else None, waiting)
    return render_template("reports/statement.html", period=period, summary=summary,
                           vehicle=vehicle, number=number, balance=balance, fines=fines, s=settlement,
                           paid={day: hit.payment for (_, day), hit in paid.items()},
                           paid_amounts={day: hit.amount for (_, day), hit in paid.items()})
