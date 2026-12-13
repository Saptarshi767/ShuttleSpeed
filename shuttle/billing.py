"""Vehicle payout rules (pure Python, no Flask / DB dependencies).

The rules, in the order compute_day applies them to one vehicle's trips on one day. They all
apply together; there is no setting that switches one off (user, 13 Dec 2026).

1. Trips that count. Trips marked "No payment" (excluded) are left out first. Passengers are the
   actual count (basis PAID: the Time Wise file), or seats booked while there is no count yet.
2. Capacity vehicles. A vehicle set to CAPACITY, and every vehicle with more seats than the
   large-vehicle threshold (27) whatever its stored status (effective_status), is paid per
   passenger on every trip, at its own rate or the capacity rate (Rs 75). Nothing below applies.
   Special case: an administrator can set a vehicle above 27 seats to Fixed (fixed_above_limit);
   it is then priced by rules 3-7 like any fixed vehicle.
3. Fixed vehicles. The day's trips are taken in time order:
   a. the first trip is fixed if it leaves by the morning cut-off (Payment rules, now 10:35 AM);
      later than that it is capacity-wise;
   b. the last trip is fixed if it leaves after the evening cut-off (now 4:00 PM); at the
      cut-off or earlier it is capacity-wise;
   c. every trip in between (2nd, 3rd, ...) is capacity-wise, whatever its time;
   d. on a day with one trip, that trip is fixed if it leaves by the morning cut-off or after
      the evening one.
4. Amounts. Each fixed trip gets half of the day's fixed amount: Rs 3,500 a day is Rs 1,750 for
   the first trip and Rs 1,750 for the last ("3500 per day trip price means 1 trip 1750 2nd trip
   1750"). A vehicle's own fixed amount (usually Rs 3,500 - 4,000) replaces the default. A
   capacity-wise trip is its passengers x the vehicle's own rate, or the middle-trip rate (Rs 70).
5. Saturday. A fixed vehicle's fixed amount is its own Saturday amount or the Saturday default
   (Rs 2,000), held inside the Saturday slab (Rs 2,000 - 3,000); each fixed trip gets half of it.
6. Special cases, per trip (TripInput.rule, set by hand with a reason): RULE_FIXED skips the time
   check in 3a, 3b and 3d, so a first or last trip outside its time still takes its half; a middle
   trip stays capacity-wise. RULE_CAPACITY pays that trip per passenger even when 3 would make it
   fixed. Both only matter for fixed vehicles.
7. Own cut-offs. A vehicle can have its own morning and/or evening cut-off (VehicleTerms), for a
   route whose first trip is scheduled later than the usual cut-off or whose last trip leaves
   earlier. Own times only ever widen the window (a later morning cut-off, an earlier evening
   one); an own time that would make a trip harder to fix is ignored (cutoff_window).

A vehicle's total for a period adds its extra amounts (reports); a payment then takes off waiting
fines and TDS (payments.settle). Times are shown on the 12-hour clock (fmt_time).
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

# how a vehicle-day came out. The codes are stored nowhere; only the labels are shown.
MODE_FIXED_PAIR = "FIXED_PAIR"          # first and last trip both fixed
MODE_HALF_FIXED = "HALF_FIXED"          # one of them fixed (or the day's only trip)
MODE_CAPACITY_DAY = "CAPACITY_DAY"      # a fixed vehicle with no fixed trip that day
MODE_CAPACITY_VEHICLE = "CAPACITY_VEHICLE"
MODE_NONE = "NONE"
MODE_LABELS = {
    MODE_FIXED_PAIR: "First + last fixed",
    MODE_HALF_FIXED: "One trip fixed",
    MODE_CAPACITY_DAY: "Capacity-wise",
    MODE_CAPACITY_VEHICLE: "Capacity vehicle",
    MODE_NONE: "No trips",
}


@dataclass(frozen=True)
class Rules:
    default_fixed_amount: float = 3500.0
    middle_trip_rate: float = 70.0
    capacity_vehicle_rate: float = 75.0
    morning_cutoff: time = time(10, 0)
    evening_cutoff: time = time(15, 30)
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
    # this vehicle's own cut-offs for its first / last trip; None = the Payment rules times
    morning_cutoff: time | None = None
    evening_cutoff: time | None = None
    # special case set by an administrator: paid as its status says (Fixed) although it is above
    # the large-vehicle threshold (rule 2)
    fixed_above_limit: bool = False


@dataclass(frozen=True)
class CutoffWindow:
    """The fixed-pair cut-offs that apply to one vehicle. Same attribute names as Rules, so
    the day-strip macros can draw either."""
    morning_cutoff: time
    evening_cutoff: time
    own_morning: bool = False   # the vehicle's own (later) morning time applies
    own_evening: bool = False   # the vehicle's own (earlier) evening time applies


def cutoff_window(terms: "VehicleTerms | None", rules: "Rules") -> CutoffWindow:
    """A vehicle's own times apply only where they widen the Payment rules window: a morning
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
    """How a vehicle is actually paid: above the large-vehicle threshold it is CAPACITY ("Above 27
    all vehicles are capacity wise"), whatever status is stored, unless an administrator made it a
    Fixed special case (fixed_above_limit)."""
    if is_large(terms.capacity, rules) and not terms.fixed_above_limit:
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
    """Apply the payout rules to one vehicle's trips on one day.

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
    # a vehicle's own cut-offs apply where they widen the Payment rules window; the reasons say which applied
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
        # rules 3-5: a fixed vehicle. Its fixed amount for the day is split in half, one half for the
        # first trip and one for the last, each paid only if that trip is fixed.
        if saturday:
            fixed = rules.saturday_fixed(terms.saturday_fixed_amount)
        else:
            fixed = terms.fixed_amount if terms.fixed_amount is not None else rules.default_fixed_amount
        rate = terms.seat_rate if terms.seat_rate is not None else rules.middle_trip_rate
        half = round(fixed / 2, 2)
        of_fixed = f"half of {'the Saturday ' if saturday else ''}{fmt_money(fixed)}"
        first, last = billable[0], billable[-1]
        only = first is last

        def can_be_fixed(trip: TripInput, on_time: bool) -> bool:
            # rule 6: a special case on the trip wins over its leaving time
            if trip.rule == RULE_CAPACITY:
                return False
            return trip.rule == RULE_FIXED or on_time

        # 3a / 3b / 3d: the first trip by the morning cut-off, the last after the evening one.
        # A day's only trip is both its first and its last, so either time makes it fixed.
        morning = first if can_be_fixed(first, first.start <= morning_cutoff) else None
        evening = last if (last is not morning and can_be_fixed(last, last.start > evening_cutoff)) else None

        def fixed_reason(trip: TripInput, on_time: bool, when: str, which: str) -> str:
            who = "Only trip" if only else which
            if not on_time:   # fixed only because of a special case
                return f"{who} ({special(trip)}): {of_fixed}"
            return f"{who}{',' if only else ''} {when}: {of_fixed}"

        if morning is not None:
            lines[id(morning)] = fixed_line(
                morning, half, CAT_FIXED_MORNING,
                fixed_reason(morning, morning.start <= morning_cutoff, f"by {morning_cut}", "First trip"))
        if evening is not None:
            # with both halves paid they add up to the fixed amount exactly, also for an odd amount
            lines[id(evening)] = fixed_line(
                evening, round(fixed - half, 2) if morning is not None else half, CAT_FIXED_EVENING,
                fixed_reason(evening, evening.start > evening_cutoff, f"after {evening_cut}", "Last trip"))
        # 3c and every first / last trip that is not fixed: capacity-wise
        for trip in billable:
            if id(trip) in lines:
                continue
            if trip.rule == RULE_CAPACITY:
                reason = f"Capacity-wise ({special(trip)})"
            elif only:
                reason = f"Only trip, after {morning_cut} and up to {evening_cut}"
            elif trip is first:
                reason = f"First trip after {morning_cut}"
            elif trip is last:
                reason = f"Last trip up to {evening_cut}"
            else:
                reason = "Middle trip" + (" (only the first and last trip can be fixed)" if trip.rule == RULE_FIXED else "")
            lines[id(trip)] = capacity_line(trip, rate, reason)

        # why a first / last trip missed its half, for the day's note
        missed = []
        if morning is None and evening is None and only:
            missed.append(f"only trip {fmt_time(first.start)} is set to capacity-wise" if first.rule == RULE_CAPACITY
                          else f"only trip {fmt_time(first.start)} is after {morning_cut} and up to {evening_cut}")
        elif only:
            missed.append("only one trip on the day")
        else:
            if morning is None:
                missed.append(f"first trip {fmt_time(first.start)} is set to capacity-wise" if first.rule == RULE_CAPACITY
                              else f"first trip {fmt_time(first.start)} is after {morning_cut}")
            if evening is None:
                missed.append(f"last trip {fmt_time(last.start)} is set to capacity-wise" if last.rule == RULE_CAPACITY
                              else f"last trip {fmt_time(last.start)} is up to {evening_cut}")
        why = "; ".join(missed)
        if morning is not None and evening is not None:
            mode = MODE_FIXED_PAIR
            note = f"{'Saturday fixed' if saturday else 'Fixed'} {fmt_money(fixed)}: half for the first trip, half for the last"
        elif morning is not None or evening is not None:
            mode = MODE_HALF_FIXED
            note = f"One trip fixed: {of_fixed} ({why})"
        else:
            mode = MODE_CAPACITY_DAY
            note = f"Capacity-wise: {why}"
        middle = len(billable) - (1 if only else 2)
        if middle:
            note += f"; {middle} middle trip{'s' if middle != 1 else ''} capacity-wise"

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
