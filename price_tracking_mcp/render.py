"""The text the model speaks from (design doc v2/18 section 3.3): one line per item for a list, a short block for one item. Prices are whole dollars
from $100 and cents below; a check is named by its day ("this morning's check"); a label is cut to 60 characters, since sellers write Amazon's."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from price_tracking_mcp.tracker_client import FlightFare, PriceAlert, PriceCheck, TrackedItem
from utils.text_utils import HIDDEN_CHARACTERS, spoken_month_day, spoken_price

NEW_YORK = ZoneInfo("America/New_York")
MAX_LABEL_CHARS = 60
LABEL_TRAILING_PUNCTUATION = " ,;:-–—(/|"
NOON = 12
DAYS_SAID_WITHOUT_YEAR = 183  # "January 15" in December means the coming one; further away, the year is said
INACTIVE_NOTE = "no longer checked: its dates have passed"


@dataclass(frozen=True)
class PriceReport:
    alerts_by_item: dict[int, PriceAlert]  # each item's latest alert since the last daily check began
    last_check_at: datetime | None  # when the last daily check began; None before the first has finished
    now: datetime

    @property
    def today(self) -> date:
        return self.now.astimezone(NEW_YORK).date()


def alerts_section_text(report: PriceReport) -> str:
    """The updates tool's Prices section (design doc v2/18 section 3.5): each item's latest alert since the last daily check began, newest first."""
    if report.last_check_at is None:
        return "Prices: the price tracker has not finished a daily check yet."
    check = check_name(report.last_check_at, report)
    latest = sorted(report.alerts_by_item.values(), key=lambda alert: alert.created_at, reverse=True)
    if not latest:
        return f"Prices: no new lows and no targets reached in {check}."
    return "\n".join([f"Prices, from {check}:", *(f"- {spoken_label(alert.label)}: {alert_news(alert)}" for alert in latest)])


def alert_news(alert: PriceAlert) -> str:
    """ "a new low of $642 for the stay, down from $709; at or below your $600 target"."""
    price = cents(alert.price_cents) + (" for the stay" if alert.kind == "hotel" else "")
    parts = []
    if alert.new_low:
        parts.append(f"a new low of {price}" + (f", down from {cents(alert.previous_low_cents)}" if alert.previous_low_cents is not None else ""))
    if alert.below_target and alert.target_cents is not None:
        parts.append(f"at or below your {cents(alert.target_cents)} target" + ("" if alert.new_low else f" at {price}"))
    return "; ".join(parts)


def everything_text(items: list[TrackedItem], report: PriceReport) -> str:
    shown = [item for item in items if item.active] or items
    count = f"{len(shown)} item{'' if len(shown) == 1 else 's'}"
    source = f", from {check_name(report.last_check_at, report)}" if report.last_check_at else ""
    return "\n".join([f"Tracked prices{source} ({count}):", *(item_line(item, report) for item in shown)])


def several_items_text(spoken: str, items: list[TrackedItem], report: PriceReport) -> str:
    return "\n".join([f'{len(items)} tracked items match "{spoken}":', *(item_line(item, report) for item in items)])


def no_match_text(spoken: str, items: list[TrackedItem], report: PriceReport) -> str:
    return f'Nothing tracked matched "{spoken}". ' + everything_text(items, report)


def item_line(item: TrackedItem, report: PriceReport) -> str:
    parts = [spoken_label(item.label), kind_phrase(item, report), now_phrase(item, report), lowest_phrase(item, report), target_phrase(item)]
    parts += [failure_phrase(item, report), INACTIVE_NOTE if not item.active else ""]
    return "- " + " | ".join(part for part in parts if part)


def item_block(item: TrackedItem, report: PriceReport) -> str:
    lines = [f"{spoken_label(item.label)}{search_phrase(item, report)}, tracked since {spoken_day(local_day(item.created_at), report.today)}"]
    if item.keywords:
        lines.append(f"Also called: {', '.join(item.keywords)}")
    lines += [block_now_line(item, report), block_lowest_line(item, report), block_target_line(item)]
    if item.latest_check_failed and item.now:
        lines.append(f"The latest check failed, so this is the price from {spoken_when(item.now.checked_at, report)}")
    if not item.active:
        lines.append(INACTIVE_NOTE.capitalize())
    return "\n".join(line for line in lines if line)


def block_now_line(item: TrackedItem, report: PriceReport) -> str:
    if item.now is None:
        return "Now: no price yet" + (": the latest check failed" if item.latest_check_failed else "")
    alert = report.alerts_by_item.get(item.id)
    news = f"; {new_low_phrase(alert, '')}" if alert and alert.new_low else ""
    return f"Now: {price_phrase(item.now, report)}, from {check_name(item.now.checked_at, report)}{news}"


def block_lowest_line(item: TrackedItem, report: PriceReport) -> str:
    if item.lowest is None:
        return ""
    return f"Lowest since tracking: {cents(item.lowest.price_cents)}, {spoken_when(item.lowest.checked_at, report)}"


def block_target_line(item: TrackedItem) -> str:
    if item.target_cents is None:
        return "Target: none set"
    if item.now is None:
        return f"Target: {cents(item.target_cents)}"
    if item.now.price_cents <= item.target_cents:
        return f"Target: {cents(item.target_cents)}; the price is at or below it"
    return f"Target: {cents(item.target_cents)}; the price is {cents(item.now.price_cents - item.target_cents)} above it"


def kind_phrase(item: TrackedItem, report: PriceReport) -> str:
    if item.stay:
        return f"hotel, {date_range(item.stay.check_in, item.stay.check_out, report.today)}, {nights_phrase(item)}"
    return "Amazon" if item.kind == "amazon" else item.kind


def search_phrase(item: TrackedItem, report: PriceReport) -> str:
    """What the item covers, for a block's first line: a flight's windows, a stay's dates; nothing for an Amazon item."""
    if item.stay:
        return f", {date_range(item.stay.check_in, item.stay.check_out, report.today)} ({nights_phrase(item)})"
    if item.flight:
        leaving = f", leaving {date_range(item.flight.leave_from, item.flight.leave_to, report.today)}"
        has_return = item.flight.return_from and item.flight.return_to
        return leaving + (f", back {date_range(item.flight.return_from, item.flight.return_to, report.today)}" if has_return else "")
    return ""


def nights_phrase(item: TrackedItem) -> str:
    nights = (item.stay.check_out - item.stay.check_in).days
    return f"{nights} night{'' if nights == 1 else 's'}"


def now_phrase(item: TrackedItem, report: PriceReport) -> str:
    if item.now is None:
        return "no price yet"
    alert = report.alerts_by_item.get(item.id)
    news = f", {new_low_phrase(alert, spoken_when(alert.created_at, report))}" if alert and alert.new_low else ""
    return price_phrase(item.now, report) + news


def price_phrase(check: PriceCheck, report: PriceReport) -> str:
    if check.fare:
        return f"cheapest {cents(check.price_cents)}: {fare_phrase(check.fare, report.today)}"
    if check.nightly_cents is not None:
        return f"{cents(check.price_cents)} for the stay, {cents(check.nightly_cents)} a night with taxes and fees"
    return cents(check.price_cents) + (", out of stock" if check.in_stock is False else "")


def fare_phrase(fare: FlightFare, today: date) -> str:
    leaving = f"leaving {spoken_day(fare.leave_date, today)}" + (f" at {clock_time(fare.departs_at)}" if fare.departs_at else "")
    parts = [fare.airline or "", stops_phrase(fare.stops), leaving]
    if fare.return_date:
        parts.append(f"back {spoken_day(fare.return_date, today)}")
    return ", ".join(part for part in parts if part)


def stops_phrase(stops: int | None) -> str:
    if stops is None:
        return ""
    return "nonstop" if stops == 0 else f"{stops} stop{'' if stops == 1 else 's'}"


def new_low_phrase(alert: PriceAlert, when: str) -> str:
    """ "a new low this morning, down from $709"; the item's first price has no earlier low to be down from."""
    return " ".join(["a new low", when]).strip() + (f", down from {cents(alert.previous_low_cents)}" if alert.previous_low_cents is not None else "")


def lowest_phrase(item: TrackedItem, report: PriceReport) -> str:
    if item.lowest is None:
        return ""
    if item.now and item.lowest.price_cents == item.now.price_cents:
        return "lowest since tracking"
    return f"lowest since tracking {cents(item.lowest.price_cents)}, {spoken_when(item.lowest.checked_at, report)}"


def target_phrase(item: TrackedItem) -> str:
    if item.target_cents is None or item.now is None:
        return ""
    if item.now.price_cents <= item.target_cents:
        return f"at or below your {cents(item.target_cents)} target"
    return f"{cents(item.now.price_cents - item.target_cents)} above your {cents(item.target_cents)} target"


def failure_phrase(item: TrackedItem, report: PriceReport) -> str:
    if not item.latest_check_failed or item.now is None:
        return "the latest check failed" if item.latest_check_failed else ""
    failed_check = check_name(report.last_check_at, report) if report.last_check_at else "the latest check"
    return f"{failed_check} failed, so this price is from {spoken_when(item.now.checked_at, report)}"


def check_name(moment: datetime, report: PriceReport) -> str:
    """ "this morning's check", "yesterday's check", "the December 3 check"."""
    when = spoken_when(moment, report)
    return f"{when}'s check" if when in ("this morning", "today", "yesterday") else f"the {when} check"


def spoken_when(moment: datetime, report: PriceReport) -> str:
    local = moment.astimezone(NEW_YORK)
    if local.date() == report.today:
        return "this morning" if local.hour < NOON else "today"
    if local.date() == report.today - timedelta(days=1):
        return "yesterday"
    return spoken_day(local.date(), report.today)


def date_range(start: date, end: date, today: date) -> str:
    """ "January 15 to 17", "January 30 to February 2", or one day when the range is one."""
    if start == end:
        return spoken_day(start, today)
    if (start.year, start.month) == (end.year, end.month):
        year = "" if near(start, today) else f", {start.year}"
        return f"{start:%B} {start.day} to {end.day}{year}"
    return f"{spoken_day(start, today)} to {spoken_day(end, today)}"


def spoken_day(day: date, today: date) -> str:
    return spoken_month_day(day, day if near(day, today) else today)


def near(day: date, today: date) -> bool:
    return abs((day - today).days) <= DAYS_SAID_WITHOUT_YEAR


def local_day(moment: datetime) -> date:
    return moment.astimezone(NEW_YORK).date()


def clock_time(moment: time) -> str:
    return f"{moment:%-I:%M %p}"


def cents(amount: int) -> str:
    """ "$29.99", "$642", and "$42" rather than "$42.00" for a whole-dollar difference or target."""
    return f"${amount // 100:,}" if amount % 100 == 0 else spoken_price(amount / 100)


def spoken_label(label: str) -> str:
    """At most MAX_LABEL_CHARS, cut at a word, hidden characters removed: Amazon titles run to 200 characters and are written by sellers."""
    visible = " ".join(HIDDEN_CHARACTERS.sub("", label).split())
    if len(visible) <= MAX_LABEL_CHARS:
        return visible
    cut = visible[: MAX_LABEL_CHARS + 1].rsplit(" ", 1)[0]
    return cut.rstrip(LABEL_TRAILING_PUNCTUATION)
