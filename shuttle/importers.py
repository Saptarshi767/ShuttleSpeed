"""Bulk import of trips, revenue and vehicle configuration from .xlsx / .csv files.

Supported layouts (header row is detected automatically, any sheet):
* Trips   - the "admin-trips" export: Trip ID, Route ID, Route Name, Vehicle, Date, Time,
            Status, Seat Capacity, Seats Booked, Driver Name, Fleet Partner Name ...
* Revenue - the "admin-revenue" export: Trip ID, Seats, Realised Revenue incl GST,
            Booking Status ...  (aggregated per Trip ID)
* Vehicles- "Sheet2" (Vehicle, Seat Capacity, Route Name), the "Raw File" payment
            sheet (Vehicle Number, Capacity, Remark, Route) or the app template with
            Payment Status / Fixed Amount / Per Passenger Rate columns.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import openpyxl
from openpyxl.styles import Font, PatternFill

from . import billing
from .extensions import db
from .models import RevenueFigure, Route, Trip, Vehicle, get_rules


class ImportFileError(Exception):
    pass


@dataclass
class ImportResult:
    rows_read: int = 0
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    vehicles_created: int = 0
    routes_created: int = 0
    unmatched: int = 0
    errors: list[str] = field(default_factory=list)

    def note(self, message: str) -> None:
        if len(self.errors) < 25:
            self.errors.append(message)

    def summary(self) -> str:
        parts = [f"{self.rows_read} rows read", f"{self.inserted} added", f"{self.updated} updated"]
        if self.skipped:
            parts.append(f"{self.skipped} skipped")
        if self.vehicles_created:
            parts.append(f"{self.vehicles_created} new vehicles")
        if self.routes_created:
            parts.append(f"{self.routes_created} new routes")
        if self.unmatched:
            parts.append(f"{self.unmatched} trips not found")
        return ", ".join(parts)


# --------------------------------------------------------------------------- parsing


def norm(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").strip().lower()).strip()


def clean_vehicle(value) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def to_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and 20000 < value < 80000:
        return date(1899, 12, 30) + timedelta(days=int(value))
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d",
                "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text[:10]).date()
    except ValueError:
        return None


def to_time(value) -> time | None:
    if value is None or value == "":
        return None
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    if isinstance(value, datetime):
        return value.time().replace(second=0, microsecond=0)
    if isinstance(value, timedelta):
        minutes = int(value.total_seconds() // 60) % (24 * 60)
        return time(minutes // 60, minutes % 60)
    if isinstance(value, (int, float)) and 0 <= value < 1:
        minutes = round(value * 24 * 60) % (24 * 60)
        return time(minutes // 60, minutes % 60)
    text = str(value).strip().upper().replace(".", ":")
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%I:%M:%S %p", "%I %p"):
        try:
            return datetime.strptime(text, fmt).time().replace(second=0)
        except ValueError:
            continue
    return None


def to_int(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(round(float(str(value).replace(",", "").strip())))
    except ValueError:
        return None


def to_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "").replace("\u20b9", "").strip())
    except ValueError:
        return None


def to_text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_status(value) -> str | None:
    text = norm(value)
    if not text:
        return None
    if text.startswith("fix"):
        return billing.FIXED
    if text.startswith("cap") or "passenger" in text or "seat" in text:
        return billing.CAPACITY
    return None


FIXED_REMARK_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(?:/-)?\s*fixed", re.IGNORECASE)


class Table:
    def __init__(self, header: list[str], rows: list[tuple]):
        self.index: dict[str, int] = {}
        for i, name in enumerate(header):
            if name and name not in self.index:
                self.index[name] = i
        self.rows = rows

    def col(self, *names: str) -> int | None:
        for name in names:
            if name in self.index:
                return self.index[name]
        return None

    @staticmethod
    def get(row: tuple, idx: int | None):
        if idx is None or idx >= len(row):
            return None
        return row[idx]


def _matches(header: list[str], required: list[tuple[str, ...]]) -> bool:
    names = set(header)
    return all(any(alt in names for alt in group) for group in required)


def read_table(filename: str, data: bytes, required: list[tuple[str, ...]]) -> Table:
    name = (filename or "").lower()
    if name.endswith(".csv"):
        for encoding in ("utf-8-sig", "cp1252"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ImportFileError("Could not read the CSV file encoding.")
        sheets = [list(csv.reader(io.StringIO(text)))]
    elif name.endswith((".xlsx", ".xlsm")):
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:  # openpyxl raises many types for bad files
            raise ImportFileError(f"Could not open the Excel file ({exc.__class__.__name__}).") from exc
        sheets = []
        for ws in wb.worksheets:
            sheets.append([tuple(r) for r in ws.iter_rows(values_only=True)])
        wb.close()
    elif name.endswith(".xls"):
        raise ImportFileError("Old .xls files are not supported. Open the file in Excel and save it as .xlsx.")
    else:
        raise ImportFileError("Upload an .xlsx or .csv file.")

    for rows in sheets:
        for i, row in enumerate(rows[:20]):
            header = [norm(c) for c in row]
            if _matches(header, required):
                return Table(header, rows[i + 1:])
    wanted = ", ".join(" / ".join(g) for g in required)
    raise ImportFileError(f"Could not find a header row with the columns: {wanted}.")


def split_route(name: str) -> tuple[str | None, str | None]:
    if not name:
        return None, None
    for sep in (" to ", " To ", " TO ", "-", "\u2013"):
        if sep in name:
            a, b = name.split(sep, 1)
            return a.strip() or None, b.strip() or None
    return name.strip(), None


# --------------------------------------------------------------------------- helpers


def _ensure_routes(pairs: dict[str, str | None], result: ImportResult) -> None:
    """pairs: route name -> route code"""
    if not pairs:
        return
    existing = {r.name: r for r in Route.query.all()}
    codes = {r.code for r in existing.values() if r.code}
    for name, code in pairs.items():
        route = existing.get(name)
        if route is None:
            origin, destination = split_route(name)
            route = Route(name=name, code=code if code and code not in codes else None,
                          origin=origin, destination=destination)
            db.session.add(route)
            existing[name] = route
            if route.code:
                codes.add(route.code)
            result.routes_created += 1
        elif not route.code and code and code not in codes:
            route.code = code
            codes.add(code)


def _ensure_vehicles(info: dict[str, dict], result: ImportResult) -> None:
    rules = get_rules()
    existing = {v.number: v for v in Vehicle.query.all()}
    for number, data in info.items():
        capacity = data["capacity"].most_common(1)[0][0] if data["capacity"] else None
        route = data["route"].most_common(1)[0][0] if data["route"] else None
        partner = data["partner"].most_common(1)[0][0] if data["partner"] else None
        vehicle = existing.get(number)
        if vehicle is None:
            db.session.add(Vehicle(
                number=number, capacity=capacity, route_name=route, fleet_partner=partner,
                payment_status=billing.default_status_for_capacity(capacity, rules),
            ))
            result.vehicles_created += 1
        else:
            vehicle.capacity = vehicle.capacity or capacity
            vehicle.route_name = vehicle.route_name or route
            vehicle.fleet_partner = vehicle.fleet_partner or partner


def _load_trips_by_code(codes: list[str]) -> dict[str, Trip]:
    found: dict[str, Trip] = {}
    for i in range(0, len(codes), 500):
        chunk = codes[i:i + 500]
        for trip in Trip.query.filter(Trip.trip_code.in_(chunk)).all():
            found[trip.trip_code] = trip
    return found


# --------------------------------------------------------------------------- importers


def import_trips(filename: str, data: bytes) -> ImportResult:
    table = read_table(filename, data, [("trip id",), ("vehicle", "vehicle number"), ("date", "trip date"), ("time", "trip time")])
    if table.col("booking id") is not None:
        raise ImportFileError("This looks like the revenue (bookings) file. Upload it under Revenue instead.")
    c = {
        "code": table.col("trip id"),
        "route_code": table.col("route id"),
        "route_name": table.col("route name", "route"),
        "vehicle": table.col("vehicle", "vehicle number"),
        "driver": table.col("driver name"),
        "partner": table.col("fleet partner name", "operator name"),
        "date": table.col("date", "trip date"),
        "time": table.col("time", "trip time"),
        "status": table.col("status", "trip status"),
        "capacity": table.col("seat capacity", "capacity"),
        "booked": table.col("seats booked", "passengers", "seats"),
        "remark": table.col("remark", "remarks"),
    }
    g = Table.get
    result = ImportResult()
    parsed: dict[str, dict] = {}
    for line_no, row in enumerate(table.rows, start=2):
        if not any(v not in (None, "") for v in row):
            continue
        result.rows_read += 1
        code = to_text(g(row, c["code"]))
        vehicle = clean_vehicle(g(row, c["vehicle"]))
        trip_date = to_date(g(row, c["date"]))
        trip_time = to_time(g(row, c["time"]))
        if not (code and vehicle and trip_date and trip_time):
            result.skipped += 1
            result.note(f"Row {line_no}: missing Trip ID, Vehicle, Date or Time")
            continue
        parsed[code] = {
            "trip_code": code,
            "route_code": to_text(g(row, c["route_code"])),
            "route_name": to_text(g(row, c["route_name"])),
            "vehicle_number": vehicle,
            "driver_name": to_text(g(row, c["driver"])),
            "fleet_partner": to_text(g(row, c["partner"])),
            "trip_date": trip_date,
            "trip_time": trip_time,
            "status": (to_text(g(row, c["status"])) or "COMPLETED").upper(),
            "seat_capacity": to_int(g(row, c["capacity"])),
            "seats_booked": to_int(g(row, c["booked"])) or 0,
            "remark": to_text(g(row, c["remark"])),
        }

    existing = _load_trips_by_code(list(parsed))
    vehicles: dict[str, dict] = defaultdict(lambda: {"capacity": Counter(), "route": Counter(), "partner": Counter()})
    routes: dict[str, str | None] = {}

    # vehicle-days that are already paid stay exactly as they were invoiced
    locked: set = set()
    if parsed:
        from .payments import paid_days
        keys = [(v["vehicle_number"], v["trip_date"]) for v in parsed.values()]
        keys += [(t.vehicle_number, t.trip_date) for t in existing.values()]
        locked = set(paid_days(min(k[1] for k in keys), max(k[1] for k in keys)))
    held = 0
    for code in list(parsed):
        values, trip = parsed[code], existing.get(code)
        if (values["vehicle_number"], values["trip_date"]) in locked or \
                (trip is not None and (trip.vehicle_number, trip.trip_date) in locked):
            del parsed[code]
            held += 1
    if held:
        result.skipped += held
        result.note(f"{held} trips are on vehicle-days that are already paid and were left unchanged.")

    for code, values in parsed.items():
        info = vehicles[values["vehicle_number"]]
        if values["seat_capacity"]:
            info["capacity"][values["seat_capacity"]] += 1
        if values["route_name"]:
            info["route"][values["route_name"]] += 1
            routes.setdefault(values["route_name"], values["route_code"])
        if values["fleet_partner"]:
            info["partner"][values["fleet_partner"]] += 1

        trip = existing.get(code)
        remark = values.pop("remark")
        if trip is None:
            db.session.add(Trip(**values, remark=remark, source="upload"))
            result.inserted += 1
        else:
            for key, value in values.items():
                setattr(trip, key, value)
            if remark and not trip.remark:
                trip.remark = remark
            result.updated += 1

    _apply_revenue_figures(list(parsed), result)
    _ensure_routes(routes, result)
    _ensure_vehicles(vehicles, result)
    db.session.commit()
    return result


def _pivot_cells(filename: str, data: bytes) -> dict[tuple[str, date, time], tuple[int, float | None]] | None:
    """Read the "Time Wise Data" Sheet1 pivot: vehicle rows with time rows under them, and a
    "Sum of Seats" + "Sum of Realised Revenue" column pair per date. Returns
    {(vehicle, date, time): (seats, revenue)}, or None if no sheet has that layout."""
    if not (filename or "").lower().endswith((".xlsx", ".xlsm")):
        return None
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        return None
    try:
        for ws in wb.worksheets:
            rows = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                rows.append(tuple(row))
                if i == 25 and not any(norm(r[0] if r else None) == "row labels" for r in rows):
                    break
            head = next((i for i, r in enumerate(rows) if r and norm(r[0]) == "row labels"), None)
            if head is None or head == 0:
                continue
            labels = [norm(c) for c in rows[head]]
            dates_row = rows[head - 1]
            pairs = []  # (seats col, revenue col or None, date)
            for i, label in enumerate(labels):
                if label.startswith("sum of seats") and i < len(dates_row):
                    d = to_date(dates_row[i])
                    if d is not None:
                        rev = i + 1 if i + 1 < len(labels) and "revenue" in labels[i + 1] else None
                        pairs.append((i, rev, d))
            if not pairs:
                continue
            rows.extend(tuple(r) for r in ws.iter_rows(min_row=len(rows) + 1, values_only=True))
            cells: dict[tuple[str, date, time], tuple[int, float | None]] = {}
            vehicle = None
            for r in rows[head + 1:]:
                label = r[0] if r else None
                if label in (None, ""):
                    continue
                if norm(label) == "grand total":
                    break
                t = None if isinstance(label, str) and not re.search(r"\d:\d", label) else to_time(label)
                if t is None:
                    vehicle = clean_vehicle(label)
                    continue
                if not vehicle:
                    continue
                for seats_col, rev_col, d in pairs:
                    seats = to_int(r[seats_col]) if seats_col < len(r) else None
                    if seats is None:
                        continue
                    rev = to_float(r[rev_col]) if rev_col is not None and rev_col < len(r) else None
                    cells[(vehicle, d, t)] = (seats, rev)
            return cells
    finally:
        wb.close()
    return None


def import_revenue(filename: str, data: bytes) -> ImportResult:
    """Actual passengers and realised revenue per trip, from the admin-revenue booking rows
    (summed per Trip ID), or from the Time Wise Sheet1 pivot when that is all the file has."""
    try:
        table = read_table(filename, data, [("trip id",), ("seats",), ("realised revenue incl gst", "total revenue incl gst", "payment amount", "revenue")])
    except ImportFileError:
        cells = _pivot_cells(filename, data)
        if cells is None:
            raise
        return _import_revenue_pivot(cells)
    c_code = table.col("trip id")
    c_seats = table.col("seats")
    c_amount = table.col("realised revenue incl gst", "total revenue incl gst", "payment amount", "revenue")
    c_status = table.col("booking status")
    c_date = table.col("trip date", "date")
    g = Table.get
    result = ImportResult()
    totals: dict[str, list] = defaultdict(lambda: [0, 0.0, None])
    for row in table.rows:
        if not any(v not in (None, "") for v in row):
            continue
        result.rows_read += 1
        code = to_text(g(row, c_code))
        status = (to_text(g(row, c_status)) or "").upper()
        if not code or status in ("CANCELLED", "CANCELED", "REFUNDED", "FAILED"):
            result.skipped += 1
            continue
        totals[code][0] += to_int(g(row, c_seats)) or 0
        totals[code][1] += to_float(g(row, c_amount)) or 0.0
        totals[code][2] = totals[code][2] or to_date(g(row, c_date))

    _keep_revenue_figures(totals)
    trips = _load_trips_by_code(list(totals))
    for code, (seats, amount, _) in totals.items():
        trip = trips.get(code)
        if trip is None:
            result.unmatched += 1
            continue
        if trip.revenue is None:
            result.inserted += 1
        else:
            result.updated += 1
        trip.revenue = round(amount, 2)
        trip.paid_passengers = seats
    if result.unmatched:
        result.note(f"{result.unmatched} trip IDs in this file are not uploaded yet. Their passenger counts are kept "
                    "and applied when you upload the Trip Wise file.")
    _zero_missing({t.trip_date for t in trips.values()}, {t.id for t in trips.values()}, result)
    db.session.commit()
    return result


def _keep_revenue_figures(totals: dict[str, list]) -> None:
    """Remember each Trip ID's actual passengers and revenue (RevenueFigure), so trips that are
    uploaded later get them too."""
    codes = list(totals)
    known: dict[str, RevenueFigure] = {}
    for i in range(0, len(codes), 500):
        for figure in RevenueFigure.query.filter(RevenueFigure.trip_code.in_(codes[i:i + 500])):
            known[figure.trip_code] = figure
    for code, (seats, amount, trip_date) in totals.items():
        figure = known.get(code)
        if figure is None:
            figure = RevenueFigure(trip_code=code)
            db.session.add(figure)
        figure.seats, figure.revenue = seats, round(amount, 2)
        figure.trip_date = trip_date or figure.trip_date


def _apply_revenue_figures(codes: list[str], result: ImportResult) -> None:
    """Give just-uploaded trips the actual passengers kept from a revenue file uploaded earlier.
    A trip on a date that file covers but with no bookings in it had no passengers (0), as in
    _zero_missing."""
    if not codes or RevenueFigure.query.first() is None:
        return
    db.session.flush()
    figures: dict[str, RevenueFigure] = {}
    for i in range(0, len(codes), 500):
        for figure in RevenueFigure.query.filter(RevenueFigure.trip_code.in_(codes[i:i + 500])):
            figures[figure.trip_code] = figure
    covered = {d for (d,) in db.session.query(RevenueFigure.trip_date).filter(RevenueFigure.trip_date.isnot(None)).distinct()}
    applied = zeroed = 0
    for code, trip in _load_trips_by_code(codes).items():
        figure = figures.get(code)
        if figure is not None:
            trip.paid_passengers, trip.revenue = figure.seats, figure.revenue
            applied += 1
        elif trip.trip_date in covered and trip.paid_passengers is None:
            trip.paid_passengers = 0
            zeroed += 1
    if applied:
        result.note(f"Actual passengers from the revenue file uploaded earlier were applied to {applied} trips.")
    if zeroed:
        result.note(f"{zeroed} trip{'s' if zeroed != 1 else ''} had no bookings in that revenue file and count 0 actual passengers.")


def _zero_missing(days: set, seen: set, result: ImportResult) -> None:
    """Trips on the days the revenue file covers but with no bookings in it had no passengers.
    Count them as 0 actual passengers (what Sheet1 shows) instead of their seats booked."""
    if not days:
        return
    on_days = Trip.query.filter(Trip.trip_date.in_(sorted(days))).all()
    zeroed = [t for t in on_days if t.id not in seen and t.paid_passengers != 0]
    for t in zeroed:
        t.paid_passengers = 0
    if zeroed:
        shown = ", ".join(f"{t.trip_code} ({t.vehicle_number} {t.trip_date:%d %b} {billing.fmt_time(t.trip_time)}, "
                          f"{t.seats_booked} booked)" for t in zeroed[:5])
        result.note(f"{len(zeroed)} trip{'s' if len(zeroed) != 1 else ''} on these dates had no bookings in the file "
                    f"and now count 0 actual passengers: {shown}{' ...' if len(zeroed) > 5 else ''}")


def _import_revenue_pivot(cells: dict) -> ImportResult:
    """Match pivot cells to trips by vehicle, date and start time."""
    result = ImportResult()
    result.rows_read = len(cells)
    if not cells:
        return result
    days = [k[1] for k in cells]
    trips = Trip.query.filter(Trip.trip_date >= min(days), Trip.trip_date <= max(days)).all()
    by_key: dict[tuple, list[Trip]] = defaultdict(list)
    for trip in trips:
        by_key[(trip.vehicle_number, trip.trip_date, trip.trip_time.replace(second=0, microsecond=0))].append(trip)
    shared = 0
    seen: set[int] = set()
    for key, (seats, revenue) in cells.items():
        matches = by_key.get(key)
        if not matches:
            result.unmatched += 1
            continue
        if len(matches) > 1:  # two trips at the same minute: the pivot cannot tell them apart
            shared += 1
            result.skipped += 1
            seen.update(t.id for t in matches)  # leave them as they are
            continue
        trip = matches[0]
        seen.add(trip.id)
        if trip.paid_passengers is None:
            result.inserted += 1
        else:
            result.updated += 1
        trip.paid_passengers = seats
        if revenue is not None:
            trip.revenue = round(revenue, 2)
    if result.unmatched:
        result.note(f"{result.unmatched} vehicle / date / time cells in the pivot have no matching trip. "
                    "Upload the trips file first.")
    if shared:
        result.note(f"{shared} cells match more than one trip at the same time and were skipped; "
                    "upload the admin-revenue sheet for those.")
    result.note("Read the Sheet1 pivot (passengers per vehicle, date and time).")
    _zero_missing(set(days), seen, result)
    db.session.commit()
    return result


def import_vehicles(filename: str, data: bytes) -> ImportResult:
    table = read_table(filename, data, [("vehicle", "vehicle number", "vehicle no")])
    c = {
        "vehicle": table.col("vehicle number", "vehicle", "vehicle no"),
        "capacity": table.col("seat capacity", "capacity"),
        "route": table.col("route name", "route"),
        "status": table.col("payment status", "payment type"),
        "fixed": table.col("fixed amount", "fixed"),
        "rate": table.col("per passenger rate", "rate", "seat rate"),
        "partner": table.col("vendor name", "vendor", "fleet partner", "fleet partner name"),
        "email": table.col("vendor email", "email", "email id", "vendor email id"),
        "phone": table.col("vendor phone", "vendor phone no", "phone", "phone no", "mobile", "mobile no", "contact no"),
        "remark": table.col("remark", "remarks"),
        "vtype": table.col("vendor type", "vendor category", "constitution", "firm type"),
        "sat": table.col("saturday fixed amount", "saturday amount", "saturday fixed", "saturday"),
        # optional: this vehicle's own fixed-pair cut-offs (blank = Payment rules times)
        "first_by": table.col("first trip by", "first trip must start by", "morning cut off", "morning cutoff"),
        "last_after": table.col("last trip after", "last trip must start after", "evening cut off", "evening cutoff"),
    }
    from .security import normalize_email, normalize_phone
    g = Table.get
    result = ImportResult()
    rows: dict[str, dict] = {}
    routes: dict[str, str | None] = {}
    for row in table.rows:
        number = clean_vehicle(g(row, c["vehicle"]))
        if not number or not re.search(r"\d", number):
            continue
        result.rows_read += 1
        item = rows.setdefault(number, {"capacity": None, "routes": Counter(), "status": None,
                                        "fixed": None, "rate": None, "partner": None, "remark": None,
                                        "email": None, "phone": None, "vtype": None, "sat": None,
                                        "first_by": None, "last_after": None})
        for key, label in (("first_by", "first trip by"), ("last_after", "last trip after")):
            raw_time = g(row, c[key])
            if item[key] is None and raw_time not in (None, ""):
                item[key] = to_time(raw_time)
                if item[key] is None:
                    result.note(f"{number}: {label} \u201c{raw_time}\u201d is not a time such as 10:30 and was skipped")
                    continue
                # own times only widen the Payment rules window (billing.cutoff_window)
                limits = get_rules()
                stricter = (item[key] <= limits.morning_cutoff) if key == "first_by" else (item[key] >= limits.evening_cutoff)
                if stricter:
                    rule = limits.morning_cutoff if key == "first_by" else limits.evening_cutoff
                    result.note(f"{number}: {label} {billing.fmt_time(item[key])} would not widen the Payment rules time "
                                f"({billing.fmt_time(rule)}) and was skipped")
                    item[key] = None
        if item["sat"] is None:
            sat = to_float(g(row, c["sat"]))
            if sat is not None:
                slab = get_rules()
                if slab.saturday_fixed_min <= sat <= slab.saturday_fixed_max:
                    item["sat"] = sat
                else:
                    result.note(f"{number}: Saturday amount \u20b9{sat:,.0f} is outside \u20b9{slab.saturday_fixed_min:,.0f}"
                                f"\u2013\u20b9{slab.saturday_fixed_max:,.0f} and was skipped")
        raw_vtype = to_text(g(row, c["vtype"]))
        if raw_vtype and not item["vtype"]:
            item["vtype"] = parse_vendor_type(raw_vtype)
            if not item["vtype"]:
                result.note(f"{number}: vendor type \u201c{raw_vtype}\u201d is not Individual, Partnership or "
                            "Proprietorship and was skipped")
        raw_email, raw_phone = to_text(g(row, c["email"])), to_text(g(row, c["phone"]))
        if raw_email and not item["email"]:
            item["email"] = normalize_email(raw_email)
            if not item["email"]:
                result.note(f"{number}: vendor email \u201c{raw_email}\u201d is not valid and was skipped")
        if raw_phone and not item["phone"]:
            item["phone"] = normalize_phone(raw_phone)
            if not item["phone"]:
                result.note(f"{number}: vendor phone \u201c{raw_phone}\u201d is not valid and was skipped")
        item["capacity"] = item["capacity"] or to_int(g(row, c["capacity"]))
        route = to_text(g(row, c["route"]))
        if route:
            item["routes"][route] += 1
            routes.setdefault(route, None)
        item["status"] = item["status"] or parse_status(g(row, c["status"]))
        item["fixed"] = item["fixed"] if item["fixed"] is not None else to_float(g(row, c["fixed"]))
        item["rate"] = item["rate"] if item["rate"] is not None else to_float(g(row, c["rate"]))
        item["partner"] = item["partner"] or to_text(g(row, c["partner"]))
        remark = to_text(g(row, c["remark"]))
        if remark:
            item["remark"] = remark
            match = FIXED_REMARK_RE.search(remark)
            if match and item["fixed"] is None:
                item["fixed"] = to_float(match.group(1))
                item["status"] = item["status"] or billing.FIXED

    rules = get_rules()
    existing = {v.number: v for v in Vehicle.query.all()}
    for number, item in rows.items():
        route = item["routes"].most_common(1)[0][0] if item["routes"] else None
        vehicle = existing.get(number)
        if vehicle is None:
            vehicle = Vehicle(number=number,
                              payment_status=item["status"] or billing.default_status_for_capacity(item["capacity"], rules))
            db.session.add(vehicle)
            result.inserted += 1
        else:
            result.updated += 1
        # an administrator's special case (Fixed above the seat limit) is never undone by an upload
        special = bool(vehicle.fixed_above_limit) and vehicle.payment_status == billing.FIXED
        if item["capacity"]:
            vehicle.capacity = item["capacity"]
        if route:
            vehicle.route_name = route
        if item["status"] and not special:
            vehicle.payment_status = item["status"]
        if item["fixed"] is not None:
            vehicle.fixed_amount = item["fixed"]
        if item["rate"] is not None:
            vehicle.seat_rate = item["rate"]
        if item["partner"]:
            vehicle.fleet_partner = item["partner"]
        if item["email"]:
            vehicle.vendor_email = item["email"]
        if item["phone"]:
            vehicle.vendor_phone = item["phone"]
        if item["remark"]:
            vehicle.remark = item["remark"]
        if item["sat"] is not None:
            vehicle.saturday_fixed_amount = item["sat"]
        if item["first_by"] is not None:
            vehicle.morning_cutoff = item["first_by"]
        if item["last_after"] is not None:
            vehicle.evening_cutoff = item["last_after"]
        if item["vtype"]:
            vehicle.vendor_type = item["vtype"]
        elif not vehicle.vendor_type:
            vehicle.vendor_type = "INDIVIDUAL"
        # "Above 27 all vehicles are capacity wise", whatever the file's status or remark says,
        # unless an administrator made the vehicle a Fixed special case
        if not special:
            vehicle.fixed_above_limit = False
        if vehicle.payment_status == billing.FIXED and billing.is_large(vehicle.capacity, rules) and not special:
            vehicle.payment_status = billing.CAPACITY
            result.note(f"{number}: {vehicle.capacity} seats, so paid capacity-wise (above "
                        f"{rules.large_vehicle_threshold} seats)" + (f"; \u201c{item['remark']}\u201d not applied"
                                                                   if item["remark"] and FIXED_REMARK_RE.search(item["remark"]) else ""))
    _ensure_routes(routes, result)
    db.session.commit()
    return result


def parse_vendor_type(raw: str | None) -> str | None:
    """'Individual' / 'Partnership' / 'Proprietorship' (also 'firm', 'proprietor', 'sole prop.')."""
    text = re.sub(r"[^a-z]", "", (raw or "").lower())
    if not text:
        return None
    if text.startswith("indiv"):
        return "INDIVIDUAL"
    if text.startswith("partner") or text in ("firm", "partnershipfirm", "llp"):
        return "PARTNERSHIP"
    if text.startswith("propriet") or text.startswith("soleprop") or text.startswith("prop"):
        return "PROPRIETORSHIP"
    return None


IMPORTERS = {"trips": import_trips, "revenue": import_revenue, "vehicles": import_vehicles}

TEMPLATES = {
    "trips": (["Trip ID", "Route ID", "Route Name", "Vehicle", "Driver Name", "Fleet Partner Name",
               "Date", "Time", "Status", "Seat Capacity", "Seats Booked", "Remark"],
              ["T0001", "R001", "Kadampukur-Joka", "WB19J1839", "Driver name", "Royal Travels",
               "2026-11-23", "07:40", "COMPLETED", 25, 25, ""]),
    "revenue": (["Trip ID", "Booking Status", "Seats", "Realised Revenue incl GST"],
                ["T0001", "COMPLETED", 1, 87]),
    "vehicles": (["Vehicle Number", "Seat Capacity", "Route Name", "Payment Status", "Fixed Amount",
                  "Saturday Fixed Amount", "Per Passenger Rate", "Vendor Name", "Vendor Email", "Vendor Phone",
                  "Vendor Type", "First Trip By", "Last Trip After", "Remark"],
                 ["WB19J1839", 25, "Kadampukur-Joka", "Fixed", 3500, 2500, "", "Royal Travels",
                  "accounts@royaltravels.example", "9800000000", "Proprietorship", "", "", ""]),
}


def template_workbook(kind: str) -> io.BytesIO:
    header, sample = TEMPLATES[kind]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = kind.capitalize()
    ws.append(header)
    ws.append(sample)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1E3A8A")
    for i, name in enumerate(header, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = max(14, len(name) + 4)
    from .watermark import mark_workbook
    mark_workbook(wb)
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return out
