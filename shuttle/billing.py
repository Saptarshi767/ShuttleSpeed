"""Vehicle payout rules (pure Python, no Flask / DB dependencies).

Every trip is judged on its own leaving (start) time. Business rules, per vehicle and day:

* Payment status FIXED (vehicles up to the large-vehicle threshold, 27 seats)
  - A trip that leaves after the morning cut-off (10:35 AM) and up to the evening cut-off
    (4:00 PM) is paid capacity-wise: per passenger at the vehicle's rate (default Rs 70).
  - Every other trip (leaving by 10:35 AM, or after 4:00 PM) is a fixed trip. A day with at
    least one fixed trip earns the vehicle's full fixed amount (usually Rs 3,500 - 4,000), once
    for the day; it is never split or halved. It is shown on the day's first fixed trip, and the
    day's other fixed trips are covered by it.
  - On Saturdays the fixed amount comes from the Saturday slab (Rules.saturday_fixed).
  - A vehicle can have its own cut-offs (VehicleTerms). They only ever widen the fixed side
    (a later morning cut-off, an earlier evening one); an own time that would make fewer of
    its trips fixed is ignored (cutoff_window).
* Payment status CAPACITY
  - Every trip is paid per passenger at the vehicle rate (default Rs 75).
* Vehicles with more seats than the large-vehicle threshold (27) are always paid as CAPACITY,
  whatever status is stored for them (effective_status).
* Special cases, per trip (TripInput.rule): RULE_FIXED makes that trip a fixed trip whatever
  its time; RULE_CAPACITY pays it per passenger whatever its time. Both only matter for fixed
  vehicles.
* Trips marked as excluded ("No Payment") are left out before the rules are applied.
* Times are shown on the 12-hour clock (fmt_time), as the accounts team reads them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Any, Iterable

FIXED = "FIXED"
CAPACITY = "CAPACITY"
PAYMENT_STATUSES = {FIXED: "Fixed", CAPACITY: "Capacity"}

BASIS_PASSENGERS = "PASSENGERS"      # "Seats Booked" column of the trip file
BASIS_PAID_PASSENGERS = "PAID"       # actual passengers: bookings in the revenue file (Time Wise Sheet1);
                                     # falls back to seats booked for a trip with no revenue rows
BASIS_SEATS = "SEATS"                # seat capacity of the vehicle
BASIS_LABELS = {
    BASIS_PAID_PASSENGERS: "Actual passengers (revenue file / Time Wise Sheet1)",
    BASIS_PASSENGERS: "Seats booked (trip file)",
    BASIS_SEATS: "Seat capacity of vehicle",
}

CAT_FIXED_MORNING = "FIXED_MORNING"
CAT_FIXED_EVENING = "FIXED_EVENING"
CAT_CAPACITY = "CAPACITY"
CAT_EXCLUDED = "EXCLUDED"
CATEGORY_LABELS = {
    CAT_FIXED_MORNING: "Fixed · Morning",
    CAT_FIXED_EVENING: "Fixed · Evening",
    CAT_CAPACITY: "Capacity-wise",
    CAT_EXCLUDED: "No payment",
}

# special case set on one trip (Trip.pay_rule); None = priced by the rules
RULE_FIXED = "FIXED"
RULE_CAPACITY = "CAPACITY"
TRIP_RULES = {
    RULE_FIXED: "Fixed (time rule waived)",
    RULE_CAPACITY: "Capacity-wise",
}

# how a vehicle-day came out
MODE_FIXED = "FIXED_DAY"                 # every trip a fixed trip: the fixed amount only
MODE_FIXED_PLUS = "FIXED_PLUS"           # the fixed amount plus capacity-wise trips
MODE_CAPACITY_DAY = "CAPACITY_DAY"       # a fixed vehicle with no fixed trip that day
MODE_CAPACITY_VEHICLE = "CAPACITY_VEHICLE"
MODE_NONE = "NONE"
MODE_LABELS = {
    MODE_FIXED: "Fixed",
    MODE_FIXED_PLUS: "Fixed + capacity-wise",
    MODE_CAPACITY_DAY: "Capacity-wise",
    MODE_CAPACITY_VEHICLE: "Capacity vehicle",
    MODE_NONE: "No trips",
}
FIXED_MODES = (MODE_FIXED, MODE_FIXED_PLUS)   # days that earned the fixed amount


@dataclass(frozen=True)
class Rules:
    default_fixed_amount: float = 3500.0
    middle_trip_rate: float = 70.0           # per passenger, capacity-wise trips of fixed vehicles
    capacity_vehicle_rate: float = 75.0
    morning_cutoff: time = time(10, 0)       # trips leaving by this time are fixed
    evening_cutoff: time = time(15, 30)      # trips leaving after this time are fixed
    basis: str = BASIS_PAID_PASSENGERS
    large_vehicle_threshold: int = 27
    # Saturday slab: fixed vehicles get this fixed amount on Saturdays, kept within min..max
    saturday_fixed_amount: float = 2000.0
    saturday_fixed_min: float = 2000.0
    saturday_fixed_max: float = 3000.0

    def saturday_fixed(self, own: float | None) -> float:
        """The vehicle's Saturday fixed amount (or the default), held inside the Saturday slab."""
        amount = own if own is not None else self.saturday_fixed_amount
        return min(max(amount, self.saturday_fixed_min), self.saturday_fixed_max)


@dataclass(frozen=True)
class VehicleTerms:
    payment_status: str = FIXED
    fixed_amount: float | None = None
    seat_rate: float | None = None
    capacity: int | None = None
    saturday_fixed_amount: float | None = None
    # this vehicle's own cut-offs; None = the Payment rules times
    morning_cutoff: time | None = None
    evening_cutoff: time | None = None


@dataclass(frozen=True)
class CutoffWindow:
    """The cut-offs that apply to one vehicle: trips leaving after morning_cutoff and up to
    evening_cutoff are capacity-wise. Same attribute names as Rules, so the day-strip macros
    can draw either."""
    morning_cutoff: time
    evening_cutoff: time
    own_morning: bool = False   # the vehicle's own (later) morning time applies
    own_evening: bool = False   # the vehicle's own (earlier) evening time applies


def cutoff_window(terms: "VehicleTerms | None", rules: "Rules") -> CutoffWindow:
    """A vehicle's own times apply only where they make more of its trips fixed: a morning
    cut-off later than the rules one, an evening cut-off earlier than the rules one."""
    own_m = terms is not None and terms.morning_cutoff is not None and terms.morning_cutoff > rules.morning_cutoff
    own_e = terms is not None and terms.evening_cutoff is not None and terms.evening_cutoff < rules.evening_cutoff
    return CutoffWindow(morning_cutoff=terms.morning_cutoff if own_m else rules.morning_cutoff,
                        evening_cutoff=terms.evening_cutoff if own_e else rules.evening_cutoff,
                        own_morning=own_m, own_evening=own_e)


@dataclass(frozen=True)
class TripInput:
    key: Any
    start: time
    passengers: int = 0
    paid_passengers: int | None = None
    seats: int | None = None
    excluded: bool = False
    remark: str | None = None
    rule: str | None = None   # RULE_FIXED / RULE_CAPACITY special case, None = the rules decide
    rule_note: str | None = None   # why the special case was set


@dataclass
class TripLine:
    key: Any
    start: time
    units: int
    rate: float | None
    amount: float
    category: str
    reason: str
    special: bool = False      # priced by a special case set on the trip

    @property
    def is_fixed(self) -> bool:
        return self.category in (CAT_FIXED_MORNING, CAT_FIXED_EVENING)

    @property
    def label(self) -> str:
        return CATEGORY_LABELS.get(self.category, self.category)


@dataclass
class DayResult:
    lines: list[TripLine] = field(default_factory=list)
    fixed_amount: float = 0.0
    capacity_amount: float = 0.0
    mode: str = MODE_NONE
    note: str = ""

    @property
    def total(self) -> float:
        return round(self.fixed_amount + self.capacity_amount, 2)

    @property
    def billable_trips(self) -> int:
        return sum(1 for line in self.lines if line.category != CAT_EXCLUDED)

    @property
    def mode_label(self) -> str:
        return MODE_LABELS.get(self.mode, self.mode)


def fmt_time(value: time | None) -> str:
    """A clock time on the 12-hour clock, as shown everywhere in the app: 8:48 AM, 12:05 PM.
    Trip times come from the operator's files and are already Indian Standard Time."""
    if value is None:
        return ""
    hour = value.hour % 12 or 12
    return f"{hour}:{value.minute:02d} {'AM' if value.hour < 12 else 'PM'}"


def fmt_money(value: float) -> str:
    if float(value).is_integer():
        return f"\u20b9{value:,.0f}"
    return f"\u20b9{value:,.2f}"


def is_large(capacity: int | None, rules: Rules) -> bool:
    """More seats than the large-vehicle threshold (27): always paid per passenger."""
    return bool(capacity) and capacity > rules.large_vehicle_threshold


def default_status_for_capacity(capacity: int | None, rules: Rules) -> str:
    """Default payment status for a newly discovered vehicle."""
    if is_large(capacity, rules):
        return CAPACITY
    return FIXED


def effective_status(terms: "VehicleTerms", rules: Rules) -> str:
    """How a vehicle is actually paid: above the large-vehicle threshold it is always
    CAPACITY ("Above 27 all vehicles are capacity wise"), whatever status is stored."""
    if is_large(terms.capacity, rules):
        return CAPACITY
    return terms.payment_status


def passenger_count(seats_booked: int | None, actual: int | None, basis: str) -> int:
    """Passengers shown and counted for a trip: the actual (revenue file) count unless the
    rules say to use the trip file's seats booked. Falls back to seats booked when unknown."""
    if basis != BASIS_PASSENGERS and actual is not None:
        return int(actual)
    return int(seats_booked or 0)


def _units(trip: TripInput, terms: VehicleTerms, rules: Rules) -> int:
    if rules.basis == BASIS_SEATS:
        return int(trip.seats or terms.capacity or 0)
    if rules.basis == BASIS_PAID_PASSENGERS and trip.paid_passengers is not None:
        return int(trip.paid_passengers)
    return int(trip.passengers or 0)


def compute_day(terms: VehicleTerms, trips: Iterable[TripInput], rules: Rules, saturday: bool = False) -> DayResult:
    """Apply the payout rules to one vehicle's trips on one day, each trip by its own leaving time.

    On a Saturday a fixed vehicle's fixed amount comes from the Saturday slab
    (Rules.saturday_fixed) instead of its weekday amount. Per-passenger rates are unchanged."""
    ordered = sorted(trips, key=lambda t: (t.start, str(t.key)))
    billable = [t for t in ordered if not t.excluded]
    unit_label = "seats" if rules.basis == BASIS_SEATS else "pax"
    lines: dict[int, TripLine] = {}

    def capacity_line(trip: TripInput, rate: float, reason: str) -> TripLine:
        units = _units(trip, terms, rules)
        return TripLine(
            key=trip.key, start=trip.start, units=units, rate=rate,
            amount=round(units * rate, 2), category=CAT_CAPACITY,
            reason=f"{reason}: {units} {unit_label} x {fmt_money(rate)}",
        )

    def fixed_line(trip: TripInput, amount: float, category: str, reason: str) -> TripLine:
        return TripLine(
            key=trip.key, start=trip.start, units=_units(trip, terms, rules), rate=None,
            amount=round(amount, 2), category=category, reason=reason,
        )

    for trip in ordered:
        if trip.excluded:
            lines[id(trip)] = TripLine(
                key=trip.key, start=trip.start, units=_units(trip, terms, rules), rate=None,
                amount=0.0, category=CAT_EXCLUDED,
                reason="Excluded from payment" + (f": {trip.remark}" if trip.remark else ""),
            )

    mode, note = MODE_NONE, "No billable trips"
    # a vehicle's own cut-offs apply where they make more trips fixed; the reasons say which applied
    window = cutoff_window(terms, rules)
    morning_cutoff, evening_cutoff = window.morning_cutoff, window.evening_cutoff
    morning_cut = fmt_time(morning_cutoff) + (" (this vehicle)" if window.own_morning else "")
    evening_cut = fmt_time(evening_cutoff) + (" (this vehicle)" if window.own_evening else "")

    def special(trip: TripInput) -> str:
        """'special case: reason' for a trip whose pay was set by hand."""
        return f"special case: {trip.rule_note}" if trip.rule_note else "special case"

    if billable and effective_status(terms, rules) == CAPACITY:
        rate = terms.seat_rate if terms.seat_rate is not None else rules.capacity_vehicle_rate
        for trip in billable:
            label = "Capacity vehicle"
            if trip.rule == RULE_FIXED:  # no fixed amount to give: say why the special case did nothing
                label += " (special case ignored: capacity vehicles have no fixed amount)"
            lines[id(trip)] = capacity_line(trip, rate, label)
        mode, note = MODE_CAPACITY_VEHICLE, f"Capacity vehicle: every trip paid at {fmt_money(rate)} per passenger"
        if terms.payment_status != CAPACITY:
            note += f" ({terms.capacity} seats, above {rules.large_vehicle_threshold})"

    elif billable:
        if saturday:
            fixed = rules.saturday_fixed(terms.saturday_fixed_amount)
        else:
            fixed = terms.fixed_amount if terms.fixed_amount is not None else rules.default_fixed_amount
        rate = terms.seat_rate if terms.seat_rate is not None else rules.middle_trip_rate
        fixed_word = "Saturday fixed" if saturday else "fixed"

        # each trip on its own: after the morning cut-off and up to the evening cut-off is
        # capacity-wise, any other time is fixed; a special case on the trip wins over its time
        fixed_trips, capacity_trips = [], []
        for trip in billable:
            leaves = f"Leaves {fmt_time(trip.start)}"
            in_window = morning_cutoff < trip.start <= evening_cutoff
            if trip.rule == RULE_CAPACITY:
                lines[id(trip)] = capacity_line(trip, rate, f"{leaves}, {special(trip)}")
                capacity_trips.append(trip)
            elif in_window and trip.rule != RULE_FIXED:
                lines[id(trip)] = capacity_line(trip, rate, f"{leaves}, after {morning_cut} and up to {evening_cut}")
                capacity_trips.append(trip)
            else:
                fixed_trips.append(trip)

        # the full fixed amount once for the day, shown on its first fixed trip; never halved
        for n, trip in enumerate(fixed_trips):
            leaves = f"Leaves {fmt_time(trip.start)}"
            if trip.start <= morning_cutoff:
                category, why = CAT_FIXED_MORNING, f"{leaves}, by {morning_cut}"
            elif trip.start > evening_cutoff:
                category, why = CAT_FIXED_EVENING, f"{leaves}, after {evening_cut}"
            else:   # inside the window: fixed by a special case
                category = CAT_FIXED_MORNING if trip.start < time(12, 0) else CAT_FIXED_EVENING
                why = f"{leaves}, {special(trip)}"
            if n == 0:
                lines[id(trip)] = fixed_line(trip, fixed, category, f"{why}: {fixed_word} {fmt_money(fixed)} for the day")
            else:
                lines[id(trip)] = fixed_line(trip, 0.0, category, f"{why}: covered by the day's {fixed_word} {fmt_money(fixed)}")

        def trips_word(n: int) -> str:
            return f"{n} trip{'s' if n != 1 else ''}"

        if fixed_trips:
            mode = MODE_FIXED_PLUS if capacity_trips else MODE_FIXED
            note = (f"{'Saturday fixed' if saturday else 'Fixed'} {fmt_money(fixed)} for the day "
                    f"({trips_word(len(fixed_trips))} fixed)")
            if capacity_trips:
                note += f"; {trips_word(len(capacity_trips))} capacity-wise"
        else:
            mode = MODE_CAPACITY_DAY
            if any(t.rule == RULE_CAPACITY for t in billable):
                note = "No fixed trip: every trip capacity-wise"
            else:
                note = f"No fixed trip: every trip leaves after {morning_cut} and up to {evening_cut}"

    specials = [t for t in billable if t.rule in TRIP_RULES]
    for trip in specials:
        lines[id(trip)].special = True
    if specials:
        note += f"; special case on {', '.join(fmt_time(t.start) for t in specials)}"

    result_lines = [lines[id(t)] for t in ordered]
    fixed_total = round(sum(l.amount for l in result_lines if l.is_fixed), 2)
    capacity_total = round(sum(l.amount for l in result_lines if l.category == CAT_CAPACITY), 2)
    return DayResult(lines=result_lines, fixed_amount=fixed_total,
                     capacity_amount=capacity_total, mode=mode, note=note)
