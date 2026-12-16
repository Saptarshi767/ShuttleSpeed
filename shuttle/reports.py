"""Period calculations (vehicle x day payouts) and Excel export."""
from __future__ import annotations

import io
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import func

from . import billing
from .extensions import db
from .models import (VENDOR_TYPES, ExtraAmount, Payment, Trip, Vehicle, billable_statuses, get_rules, get_settings,
                     local_now, local_today, tds_rate)


@dataclass
class DayCalc:
    vehicle: str
    day: date
    trips: list[Trip]
    result: billing.DayResult
    passengers: int
    revenue: float

    @property
    def total(self) -> float:
        return self.result.total


@dataclass
class VehicleSummary:
    number: str
    vehicle: Vehicle | None
    days: dict[date, DayCalc] = field(default_factory=dict)
    trips: int = 0
    passengers: int = 0
    fixed: float = 0.0
    capacity: float = 0.0
    revenue: float = 0.0
    fixed_days: int = 0
    # extra amounts dated in the period (not cancelled), added to the vehicle's total
    extras: list = field(default_factory=list)
    extra: float = 0.0

    @property
    def trip_total(self) -> float:
        """What the trips came to: fixed + capacity-wise."""
        return round(self.fixed + self.capacity, 2)

    @property
    def total(self) -> float:
        """The vehicle's total for the period: its trips plus its extra amounts."""
        return round(self.fixed + self.capacity + self.extra, 2)

    @property
    def margin(self) -> float:
        return round(self.revenue - self.total, 2)

    @property
    def vendor_type(self) -> str:
        """The vendor type on the Vehicles page, which sets the TDS rate (Individual when not set)."""
        vtype = self.vehicle.vendor_type if self.vehicle is not None else None
        return vtype if vtype in VENDOR_TYPES else "INDIVIDUAL"

    @property
    def vendor(self) -> str:
        """Vendor name from the Vehicles page; for a vehicle not set up there, the fleet partner
        its trips name in the trip file. Empty when neither is known."""
        if self.vehicle is not None and self.vehicle.fleet_partner:
            return self.vehicle.fleet_partner
        partners = Counter(t.fleet_partner for c in self.days.values() for t in c.trips if t.fleet_partner)
        return partners.most_common(1)[0][0] if partners else ""


NO_VENDOR = "No vendor name"


@dataclass
class Bucket:
    key: object
    trips: int = 0
    passengers: int = 0
    fixed: float = 0.0
    capacity: float = 0.0
    revenue: float = 0.0
    vehicles: set = field(default_factory=set)

    @property
    def total(self) -> float:
        return round(self.fixed + self.capacity, 2)


@dataclass
class Period:
    start: date
    end: date
    rules: billing.Rules
    days: dict[tuple[str, date], DayCalc] = field(default_factory=dict)
    vehicles: list[VehicleSummary] = field(default_factory=list)
    dates: list[Bucket] = field(default_factory=list)
    routes: list[Bucket] = field(default_factory=list)
    lines: dict[int, billing.TripLine] = field(default_factory=dict)
    totals: Bucket = field(default_factory=lambda: Bucket("total"))
    non_billable: int = 0
    excluded: int = 0
    has_revenue: bool = False
    extras: list = field(default_factory=list)   # ExtraAmount rows of the vehicles shown
    tds_rates: dict = field(default_factory=dict)   # vendor type -> TDS percent (Payment rules)

    @property
    def date_list(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range((self.end - self.start).days + 1)]

    @property
    def extra_total(self) -> float:
        return round(sum(e.amount for e in self.extras), 2)

    @property
    def grand_total(self) -> float:
        """Trips (totals.total, also the sum of the by-date and by-route tables) plus extra amounts."""
        return round(self.totals.total + self.extra_total, 2)

    @property
    def margin(self) -> float:
        return round(self.totals.revenue - self.grand_total, 2)

    def tds_for(self, s: VehicleSummary) -> float:
        """TDS on one vehicle's total at its vendor's rate, rounded to the rupee, the way a payment
        works it out (payments.settle): on the gross billing, days + extra amounts, before fines."""
        return float(round(s.total * self.tds_rates.get(s.vendor_type, 0.0) / 100))

    @property
    def tds_total(self) -> float:
        """TDS on every vehicle's total in these dates (Rishi, 16 Dec 2026: "show the amount - TDS")."""
        return round(sum(self.tds_for(s) for s in self.vehicles), 2)

    @property
    def after_tds(self) -> float:
        """The total payable less TDS. Fines are not in it: they come off each vehicle's next payment."""
        return round(self.grand_total - self.tds_total, 2)

    @property
    def tds_note(self) -> str:
        """The rates in words, e.g. "1% individual and proprietorship, 2% partnership"."""
        by_rate: dict[float, list[str]] = defaultdict(list)
        for key, label in VENDOR_TYPES.items():
            by_rate[self.tds_rates.get(key, 0.0)].append(label.lower())
        return ", ".join(f"{rate:g}% {' and '.join(names)}" for rate, names in sorted(by_rate.items()))

    @property
    def fixed_share(self) -> float:
        return round(100 * self.totals.fixed / self.totals.total, 1) if self.totals.total else 0.0


def data_bounds() -> tuple[date | None, date | None]:
    return db.session.query(func.min(Trip.trip_date), func.max(Trip.trip_date)).one()


def resolve_range(args) -> tuple[date, date]:
    def parse(value):
        try:
            return datetime.strptime(value, "%Y-%m-%d").date() if value else None
        except ValueError:
            return None

    start, end = parse(args.get("from")), parse(args.get("to"))
    if start and end:
        return (start, end) if start <= end else (end, start)
    low, high = data_bounds()
    if end is None:
        end = high or local_today()
    if start is None:
        start = max(low or end, end - timedelta(days=6))
    if start > end:
        start = end
    return start, end


def trip_input(trip: Trip) -> billing.TripInput:
    return billing.TripInput(
        key=trip.id, start=trip.trip_time, passengers=trip.seats_booked or 0,
        paid_passengers=trip.paid_passengers, seats=trip.seat_capacity,
        excluded=trip.excluded, remark=trip.remark,
        rule=trip.pay_rule if trip.pay_rule in billing.TRIP_RULES else None, rule_note=trip.rule_note,
    )


def build_period(start: date, end: date, vehicle_query: str | None = None,
                 payment_status: str | None = None, vendor: str | None = None) -> Period:
    from .models import vendor_vehicles
    only = vendor_vehicles(vendor)  # None = every vendor
    settings = get_settings()
    rules = get_rules(settings)
    statuses = billable_statuses(settings)
    period = Period(start=start, end=end, rules=rules,
                    tds_rates={key: tds_rate(key, settings) for key in VENDOR_TYPES})

    vehicles = {v.number: v for v in Vehicle.query.all()}
    trips = (Trip.query.filter(Trip.trip_date >= start, Trip.trip_date <= end)
             .order_by(Trip.vehicle_number, Trip.trip_date, Trip.trip_time).all())

    grouped: dict[tuple[str, date], list[Trip]] = defaultdict(list)
    for trip in trips:
        if trip.status.upper() not in statuses:
            period.non_billable += 1
            continue
        grouped[(trip.vehicle_number, trip.trip_date)].append(trip)

    query = (vehicle_query or "").strip().upper().replace(" ", "")
    summaries: dict[str, VehicleSummary] = {}
    by_date: dict[date, Bucket] = {d: Bucket(d) for d in period.date_list}
    by_route: dict[str, Bucket] = {}

    for (number, day), day_trips in grouped.items():
        vehicle = vehicles.get(number)
        if vehicle is not None:
            terms = vehicle.terms()
        else:
            capacity = max((t.seat_capacity or 0) for t in day_trips) or None
            terms = billing.VehicleTerms(billing.default_status_for_capacity(capacity, rules), capacity=capacity)
        status = billing.effective_status(terms, rules)
        if query and query not in number:
            continue
        if only is not None and number not in only:
            continue
        if payment_status and status != payment_status:
            continue

        result = billing.compute_day(terms, [trip_input(t) for t in day_trips], rules,
                                     saturday=day.weekday() == 5)
        line_by_key = {line.key: line for line in result.lines}
        billed = [t for t in day_trips if not t.excluded]
        calc = DayCalc(
            vehicle=number, day=day, trips=day_trips, result=result,
            passengers=sum(billing.passenger_count(t.seats_booked, t.paid_passengers, rules.basis) for t in billed),
            revenue=round(sum(t.revenue or 0 for t in billed), 2),
        )
        period.days[(number, day)] = calc
        period.lines.update(line_by_key)
        period.excluded += len(day_trips) - len(billed)
        if any(t.revenue is not None for t in day_trips):
            period.has_revenue = True

        summary = summaries.setdefault(number, VehicleSummary(number=number, vehicle=vehicle))
        summary.days[day] = calc
        summary.trips += result.billable_trips
        summary.passengers += calc.passengers
        summary.fixed += result.fixed_amount
        summary.capacity += result.capacity_amount
        summary.revenue += calc.revenue
        if result.mode in (billing.MODE_FIXED_PAIR, billing.MODE_HALF_FIXED):
            summary.fixed_days += 1

        for bucket in (by_date.setdefault(day, Bucket(day)), period.totals):
            bucket.trips += result.billable_trips
            bucket.passengers += calc.passengers
            bucket.fixed += result.fixed_amount
            bucket.capacity += result.capacity_amount
            bucket.revenue += calc.revenue
            bucket.vehicles.add(number)

        for trip in billed:
            line = line_by_key[trip.id]
            bucket = by_route.setdefault(trip.route_name or "Unassigned", Bucket(trip.route_name or "Unassigned"))
            bucket.trips += 1
            bucket.passengers += billing.passenger_count(trip.seats_booked, trip.paid_passengers, rules.basis)
            if line.is_fixed:
                bucket.fixed += line.amount
            else:
                bucket.capacity += line.amount
            bucket.revenue += trip.revenue or 0
            bucket.vehicles.add(number)

    # extra amounts in a vehicle's total, under the same filters as trips: every pending one, whatever
    # its date (it is added to the vehicle's next payment, like a fine is deducted from it), and the
    # paid ones whose payment covers these dates
    extras = (ExtraAmount.query.outerjoin(Payment, ExtraAmount.payment_id == Payment.id)
              .filter(ExtraAmount.cancelled_at.is_(None),
                      db.or_(ExtraAmount.payment_id.is_(None),
                             db.and_(Payment.period_start <= end, Payment.period_end >= start)))
              .order_by(ExtraAmount.extra_date, ExtraAmount.id).all())
    for extra in extras:
        number = extra.vehicle_number
        vehicle = vehicles.get(number)
        if query and query not in number:
            continue
        if only is not None and number not in only:
            continue
        if payment_status and (billing.effective_status(vehicle.terms(), rules) if vehicle else billing.FIXED) != payment_status:
            continue
        summary = summaries.setdefault(number, VehicleSummary(number=number, vehicle=vehicle))
        summary.extras.append(extra)
        summary.extra += extra.amount
        period.extras.append(extra)

    for s in summaries.values():
        s.fixed, s.capacity, s.revenue = round(s.fixed, 2), round(s.capacity, 2), round(s.revenue, 2)
        s.extra = round(s.extra, 2)
    for b in [period.totals, *by_date.values(), *by_route.values()]:
        b.fixed, b.capacity, b.revenue = round(b.fixed, 2), round(b.capacity, 2), round(b.revenue, 2)

    period.vehicles = sorted(summaries.values(), key=lambda s: s.number)
    period.dates = [by_date[d] for d in sorted(by_date)]
    period.routes = sorted(by_route.values(), key=lambda b: -b.total)
    return period


# --------------------------------------------------------------------------- Excel export

HEADER_FILL = PatternFill("solid", fgColor="13285A")   # ShuttleSpeed navy
SUB_FILL = PatternFill("solid", fgColor="E6EAF4")
TOTAL_FILL = PatternFill("solid", fgColor="FEF3C7")
WHITE_BOLD = Font(bold=True, color="FFFFFF")
BOLD = Font(bold=True)
THIN = Side(style="thin", color="CBD5E1")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
MONEY = '"\u20b9"#,##0.00'


def _style_range(ws, row, first_col, last_col, fill=None, font=None):
    for col in range(first_col, last_col + 1):
        cell = ws.cell(row=row, column=col)
        cell.border = BORDER
        if fill:
            cell.fill = fill
        if font:
            cell.font = font


def vendor_sheet(wb, period: Period) -> None:
    """'Vendor Summary' sheet: trips, passengers and payout per vendor, alphabetical, with the
    vehicles each vendor's figures come from. Vehicles without a vendor name are grouped last."""
    groups: dict[str, list[VehicleSummary]] = defaultdict(list)
    for s in period.vehicles:
        groups[s.vendor or NO_VENDOR].append(s)
    sheet = wb.create_sheet("Vendor Summary")
    cols = ["Vendor Name", "Vehicles", "Trips", "Passengers", "Fixed", "Capacity-wise", "Extra Amount", "Payout",
            "Revenue", "Vehicle Numbers"]
    sheet.append(cols)
    _style_range(sheet, 1, 1, len(cols), HEADER_FILL, WHITE_BOLD)
    for name in sorted(groups, key=lambda n: (n == NO_VENDOR, n.lower())):
        rows = groups[name]
        sheet.append([name, len(rows), sum(s.trips for s in rows), sum(s.passengers for s in rows),
                      round(sum(s.fixed for s in rows), 2), round(sum(s.capacity for s in rows), 2),
                      round(sum(s.extra for s in rows), 2), round(sum(s.total for s in rows), 2),
                      round(sum(s.revenue for s in rows), 2), ", ".join(s.number for s in rows)])
    t = period.totals
    sheet.append(["TOTAL", len(period.vehicles), t.trips, t.passengers, t.fixed, t.capacity, period.extra_total,
                  period.grand_total, t.revenue, None])
    _style_range(sheet, sheet.max_row, 1, len(cols), TOTAL_FILL, BOLD)
    for r in range(2, sheet.max_row + 1):
        for c in (5, 6, 7, 8, 9):
            sheet.cell(row=r, column=c).number_format = MONEY
    for letter, width in zip("ABCDEFGHIJ", (30, 10, 10, 12, 14, 14, 14, 14, 14, 60)):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "B2"


def extras_sheet(wb, period: Period) -> None:
    """'Extra Amounts' sheet: the extra amounts in these totals (every pending one, and the ones paid
    with these dates), with reason and status. Their total is the Extra Amount column of the other sheets."""
    sheet = wb.create_sheet("Extra Amounts")
    cols = ["Date", "Vehicle", "Vendor Name", "Reason", "Details", "Amount", "Status", "Invoice", "Added By"]
    sheet.append(cols)
    _style_range(sheet, 1, 1, len(cols), HEADER_FILL, WHITE_BOLD)
    vendors = {s.number: s.vendor or None for s in period.vehicles}
    for e in sorted(period.extras, key=lambda x: (x.extra_date, x.vehicle_number, x.id)):
        sheet.append([e.extra_date, e.vehicle_number, vendors.get(e.vehicle_number), e.reason, e.note, e.amount,
                      "Paid" if e.payment_id else "Pending (next payment)", e.payment.invoice_no if e.payment else None,
                      e.created_by.name if e.created_by else None])
    sheet.append(["TOTAL", None, None, None, None, period.extra_total, None, None, None])
    _style_range(sheet, sheet.max_row, 1, len(cols), TOTAL_FILL, BOLD)
    for r in range(2, sheet.max_row + 1):
        if r < sheet.max_row:
            sheet.cell(row=r, column=1).number_format = "dd-mm-yyyy"
        sheet.cell(row=r, column=6).number_format = MONEY
    for letter, width in zip("ABCDEFGHI", (12, 13, 26, 30, 40, 14, 10, 18, 18)):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"


def export_workbook(period: Period) -> io.BytesIO:
    wb = openpyxl.Workbook()
    dates = period.date_list

    # Sheet 1: vehicle x date payment summary (mirrors the "Raw File" layout)
    ws = wb.active
    ws.title = "Payment Summary"
    fixed_cols = ["Vehicle Number", "Vendor Name", "Capacity", "Payment Status", "Fixed Amount", "Route"]
    per_day = ["Trips", "Passengers", "Fixed", "Capacity-wise", "Payout"]
    # the Total block also carries the extra amounts, and its Payout is the vehicle's total with them
    total_cols = ["Trips", "Passengers", "Fixed", "Capacity-wise", "Extra Amount", "Payout"]
    for i, name in enumerate(fixed_cols, start=1):
        ws.cell(row=1, column=i, value=name)
        ws.merge_cells(start_row=1, start_column=i, end_row=2, end_column=i)
    col = len(fixed_cols) + 1
    for d in dates + ["Total"]:
        names = per_day if isinstance(d, date) else total_cols
        ws.cell(row=1, column=col, value=d.strftime("%d-%b-%Y (%a)") if isinstance(d, date) else d)
        ws.merge_cells(start_row=1, start_column=col, end_row=1, end_column=col + len(names) - 1)
        for j, name in enumerate(names):
            ws.cell(row=2, column=col + j, value=name)
        col += len(names)
    last_col = col - 1
    _style_range(ws, 1, 1, last_col, HEADER_FILL, WHITE_BOLD)
    _style_range(ws, 2, 1, last_col, SUB_FILL, BOLD)
    for r in (1, 2):
        for c in range(1, last_col + 1):
            ws.cell(row=r, column=c).alignment = CENTER

    row = 3
    for s in period.vehicles:
        v = s.vehicle
        values = [s.number, s.vendor or None, v.capacity if v else None, v.status_label if v else "Not configured",
                  (v.fixed_amount if v and v.fixed_amount is not None else period.rules.default_fixed_amount)
                  if (not v or v.payment_status == billing.FIXED) else None,
                  v.route_name if v else None]
        for d in dates:
            calc = s.days.get(d)
            if calc:
                values += [calc.result.billable_trips, calc.passengers, calc.result.fixed_amount,
                           calc.result.capacity_amount, calc.total]
            else:
                values += [0, None, None, None, None]
        values += [s.trips, s.passengers, s.fixed, s.capacity, s.extra or None, s.total]
        ws.append(values)
        _style_range(ws, row, 1, last_col)
        row += 1

    totals = ["TOTAL"] + [None] * (len(fixed_cols) - 1)
    for b in period.dates:
        totals += [b.trips, b.passengers, b.fixed, b.capacity, b.total]
    t = period.totals
    totals += [t.trips, t.passengers, t.fixed, t.capacity, period.extra_total, period.grand_total]
    ws.append(totals)
    _style_range(ws, row, 1, last_col, TOTAL_FILL, BOLD)

    fixed_amount_col = fixed_cols.index("Fixed Amount") + 1
    total_base = len(fixed_cols) + 1 + len(dates) * len(per_day)
    for r in range(3, row + 1):
        ws.cell(row=r, column=fixed_amount_col).number_format = MONEY
        for k in range(len(dates)):
            base = len(fixed_cols) + 1 + k * len(per_day)
            for off in (2, 3, 4):
                ws.cell(row=r, column=base + off).number_format = MONEY
        for off in (2, 3, 4, 5):
            ws.cell(row=r, column=total_base + off).number_format = MONEY
    for letter, width in zip("ABCDEF", (14, 26, 9, 14, 13, 34)):
        ws.column_dimensions[letter].width = width
    for c in range(len(fixed_cols) + 1, last_col + 1):
        ws.column_dimensions[get_column_letter(c)].width = 12
    ws.freeze_panes = f"{get_column_letter(len(fixed_cols) + 1)}3"

    # Sheet 2: one row per vendor, with the vehicles it covers
    vendor_sheet(wb, period)
    time_format = "h:mm AM/PM"   # 12-hour clock, as everywhere in the app

    # Sheet 2: trip audit
    audit = wb.create_sheet("Trip Audit")
    head = ["Date", "Vehicle", "Vendor Name", "Trip ID", "Start", "Route", "Status", "Seat Capacity",
            "Seats Booked (trip file)", "Actual Passengers (revenue file)", "Billed Units", "Category", "Rate", "Amount",
            "Revenue", "Rule Applied", "Remark"]
    audit.append(head)
    _style_range(audit, 1, 1, len(head), HEADER_FILL, WHITE_BOLD)
    vendors = {s.number: s.vendor or None for s in period.vehicles}
    for (number, day), calc in sorted(period.days.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        for trip in sorted(calc.trips, key=lambda t: t.trip_time):
            line = period.lines[trip.id]
            audit.append([day, number, vendors.get(number), trip.trip_code, trip.trip_time,
                          trip.route_name, trip.status, trip.seat_capacity, trip.seats_booked, trip.paid_passengers,
                          line.units, line.label + (" (special case)" if line.special else ""), line.rate, line.amount,
                          trip.revenue, line.reason, trip.remark])
    money_cols = [head.index(name) + 1 for name in ("Rate", "Amount", "Revenue")]
    start_col = head.index("Start") + 1
    for r in range(2, audit.max_row + 1):
        audit.cell(row=r, column=1).number_format = "dd-mm-yyyy"
        audit.cell(row=r, column=start_col).number_format = time_format
        for c in money_cols:
            audit.cell(row=r, column=c).number_format = MONEY
    for i, w in enumerate([12, 13, 24, 10, 10, 34, 12, 8, 8, 8, 8, 16, 10, 12, 12, 70, 30], start=1):
        audit.column_dimensions[get_column_letter(i)].width = w
    audit.freeze_panes = "A2"
    audit.auto_filter.ref = f"A1:{get_column_letter(len(head))}{audit.max_row}"

    # Sheet 4: the extra amounts in these totals
    extras_sheet(wb, period)

    # Sheet 3/4: daily and route summaries
    for title, buckets, label in (("Daily Summary", period.dates, "Date"), ("Route Summary", period.routes, "Route")):
        sheet = wb.create_sheet(title)
        cols = [label, "Vehicles", "Trips", "Passengers", "Fixed", "Capacity-wise", "Payout", "Revenue"]
        sheet.append(cols)
        _style_range(sheet, 1, 1, len(cols), HEADER_FILL, WHITE_BOLD)
        for b in buckets:
            sheet.append([b.key, len(b.vehicles), b.trips, b.passengers, b.fixed, b.capacity, b.total, b.revenue])
        sheet.append(["TOTAL", len(period.totals.vehicles), period.totals.trips, period.totals.passengers,
                      period.totals.fixed, period.totals.capacity, period.totals.total, period.totals.revenue])
        _style_range(sheet, sheet.max_row, 1, len(cols), TOTAL_FILL, BOLD)
        for r in range(2, sheet.max_row + 1):
            if label == "Date":
                sheet.cell(row=r, column=1).number_format = "dd-mm-yyyy (ddd)"
            for c in (5, 6, 7, 8):
                sheet.cell(row=r, column=c).number_format = MONEY
        sheet.column_dimensions["A"].width = 40 if label == "Route" else 18
        for c in range(2, len(cols) + 1):
            sheet.column_dimensions[get_column_letter(c)].width = 14

    # Sheet 5: rules used
    rules = wb.create_sheet("Rules Applied")
    r = period.rules
    now = local_now()
    for item in [
        ("Period", f"{period.start:%d-%m-%Y} to {period.end:%d-%m-%Y}"),
        ("Default fixed amount per day (first + last trip)", r.default_fixed_amount),
        ("Each fixed trip gets", "half of the day's fixed amount"),
        ("Morning fixed trip must start by", billing.fmt_time(r.morning_cutoff)),
        ("Evening fixed trip must start after", billing.fmt_time(r.evening_cutoff)),
        ("Middle trips, and a first / last trip outside its time", "capacity-wise"),
        ("Capacity-wise rate for fixed vehicles", r.middle_trip_rate),
        ("Rate for Capacity vehicles", r.capacity_vehicle_rate),
        ("Vehicles above this many seats are paid per passenger on every trip", r.large_vehicle_threshold),
        ("... unless an administrator set the vehicle to Fixed (special case)",
         ", ".join(sorted(s.number for s in period.vehicles if s.vehicle is not None and s.vehicle.is_fixed_special
                          and billing.is_large(s.vehicle.capacity, r))) or "none"),
        ("Capacity-wise basis", billing.BASIS_LABELS.get(r.basis, r.basis)),
        ("Extra amounts (pending ones, and the ones paid with these dates)", period.extra_total),
        ("Generated at (IST)", f"{now:%d-%m-%Y} {billing.fmt_time(now.time())}"),
    ]:
        rules.append(list(item))
    rules.column_dimensions["A"].width = 48
    rules.column_dimensions["B"].width = 40
    for c in rules["A"]:
        c.font = BOLD

    from .watermark import mark_workbook
    mark_workbook(wb)
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return out
