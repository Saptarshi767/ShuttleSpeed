"""Administrator data tools: count, back up and permanently delete business data.

Only the admin views call these, after checking the role, the admin's password and a typed
confirmation (views/admin.py). Users, roles, payment rules, fine reasons and the audit log are
never deleted here.
"""
from __future__ import annotations

import io
from datetime import date

import openpyxl
from openpyxl.styles import Font, PatternFill

from .extensions import db
from .models import ExtraAmount, Fine, Payment, PaymentDay, RevenueFigure, Route, Trip, UploadLog, Vehicle

# key, label, what it removes, in the order deletions run
SCOPES: list[tuple[str, str, str]] = [
    ("fines", "Fines", "Every fine, waiting, deducted or cancelled"),
    ("extras", "Extra amounts", "Every extra amount, waiting, paid or cancelled"),
    ("payments", "Payments and invoices", "Every payment and its invoice lines; paid days become pending again"),
    ("trips", "Trips", "Trips with their passenger counts and revenue (all dates, or only those picked in step 2)"),
    ("vehicles", "Vehicles", "Vehicle setup: terms, Saturday amounts, vendor names, emails and types"),
    ("routes", "Routes", "The route list"),
    ("uploads", "Upload history", "The list of uploaded files, and the passenger counts kept from revenue files"),
]
SCOPE_KEYS = [s[0] for s in SCOPES]
LABELS = {s[0]: s[1] for s in SCOPES}
CONFIRM_WORD = "DELETE"


def _trips_query(start: date | None, end: date | None):
    q = Trip.query
    if start:
        q = q.filter(Trip.trip_date >= start)
    if end:
        q = q.filter(Trip.trip_date <= end)
    return q


def counts(start: date | None = None, end: date | None = None) -> dict[str, int]:
    return {
        "fines": Fine.query.count(),
        "extras": ExtraAmount.query.count(),
        "payments": Payment.query.count(),
        "trips": _trips_query(start, end).count(),
        "vehicles": Vehicle.query.count(),
        "routes": Route.query.count(),
        "uploads": UploadLog.query.count(),
    }


def delete(scopes: list[str], start: date | None = None, end: date | None = None) -> dict[str, int]:
    """Delete the chosen scopes in one transaction. Returns rows deleted per scope."""
    done: dict[str, int] = {}
    chosen = [k for k in SCOPE_KEYS if k in scopes]
    try:
        for key in chosen:
            if key == "fines":
                done[key] = Fine.query.delete(synchronize_session=False)
            elif key == "extras":
                done[key] = ExtraAmount.query.delete(synchronize_session=False)
            elif key == "payments":
                if "fines" not in chosen:  # deducted fines go back to waiting, as when a payment is voided
                    Fine.query.filter(Fine.payment_id.isnot(None)).update({"payment_id": None}, synchronize_session=False)
                if "extras" not in chosen:  # paid extra amounts go back to waiting too
                    ExtraAmount.query.filter(ExtraAmount.payment_id.isnot(None)).update(
                        {"payment_id": None}, synchronize_session=False)
                PaymentDay.query.delete(synchronize_session=False)
                done[key] = Payment.query.delete(synchronize_session=False)
            elif key == "trips":
                done[key] = _trips_query(start, end).delete(synchronize_session=False)
            elif key == "vehicles":
                done[key] = Vehicle.query.delete(synchronize_session=False)
            elif key == "routes":
                done[key] = Route.query.delete(synchronize_session=False)
            elif key == "uploads":
                RevenueFigure.query.delete(synchronize_session=False)
                done[key] = UploadLog.query.delete(synchronize_session=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return done


BACKUP_TABLES = [("Vehicles", Vehicle), ("Trips", Trip), ("Payments", Payment), ("Payment days", PaymentDay),
                 ("Fines", Fine), ("Extra amounts", ExtraAmount), ("Routes", Route), ("Uploads", UploadLog)]


def backup_workbook() -> io.BytesIO:
    """Every row of the business tables, one sheet per table, exactly as stored."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    head_fill, head_font = PatternFill("solid", fgColor="13285A"), Font(bold=True, color="FFFFFF")
    for title, model in BACKUP_TABLES:
        ws = wb.create_sheet(title)
        cols = [c.name for c in model.__table__.columns]
        ws.append(cols)
        for cell in ws[1]:
            cell.fill, cell.font = head_fill, head_font
        for row in model.query.order_by(model.id).yield_per(1000):
            ws.append([getattr(row, c) for c in cols])
        ws.freeze_panes = "A2"
        for i, name in enumerate(cols, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = max(10, min(28, len(name) + 4))
    from .watermark import mark_workbook
    mark_workbook(wb)
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return out
