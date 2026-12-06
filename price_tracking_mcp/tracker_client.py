"""Reads the price tracker's API (design doc v2/18 section 3.1): every tracked item, the alerts since a moment, and the last daily check. Only these
three reads are ever sent, although the key also allows changes."""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import httpx

from price_tracking_mcp.settings import PriceTrackingSettings

UNAUTHORIZED = 401


class TrackerUnavailable(RuntimeError):
    """The tracker did not answer, or answered with an error."""


class TrackerRefusedKey(TrackerUnavailable):
    """The tracker answered 401: the key file holds an old key, or the tracker was installed again."""


@dataclass(frozen=True)
class FlightSearch:
    origin: str
    destination: str
    round_trip: bool
    leave_from: date
    leave_to: date
    return_from: date | None
    return_to: date | None


@dataclass(frozen=True)
class HotelStay:
    check_in: date
    check_out: date


@dataclass(frozen=True)
class FlightFare:
    airline: str | None
    stops: int | None
    leave_date: date
    departs_at: time | None
    return_date: date | None


@dataclass(frozen=True)
class PriceCheck:
    checked_at: datetime
    price_cents: int
    in_stock: bool | None  # Amazon only
    fare: FlightFare | None  # flights only
    nightly_cents: int | None  # hotels only


@dataclass(frozen=True)
class TrackedItem:
    id: int
    kind: str  # "amazon", "flight", or "hotel"
    label: str  # read from Amazon's or Google's page unless the user renamed it, so written by others
    keywords: tuple[str, ...]  # other names the user gave it in the Price Tracker app
    flight: FlightSearch | None
    stay: HotelStay | None
    target_cents: int | None
    active: bool  # false once the item's dates have passed
    created_at: datetime
    now: PriceCheck | None  # the latest check that found a price
    lowest: PriceCheck | None
    latest_check_failed: bool


@dataclass(frozen=True)
class PriceAlert:
    watch_id: int
    kind: str
    label: str
    target_cents: int | None
    created_at: datetime
    price_cents: int
    previous_low_cents: int | None
    new_low: bool
    below_target: bool


class TrackerClient:
    def __init__(self, settings: PriceTrackingSettings, api_key: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.api_key = api_key
        self.transport = transport

    async def tracked_items(self) -> list[TrackedItem]:
        reply = await self.get_json("/watches", {})
        return [tracked_item(watch) for watch in reply["watches"]]

    async def alerts_since(self, moment: datetime) -> list[PriceAlert]:
        reply = await self.get_json("/alerts", {"since": moment.isoformat()})
        # The tracker filters by since already; checking here too keeps an older alert out of "this morning" whatever the reply holds.
        return [price_alert(alert) for alert in reply["alerts"] if datetime.fromisoformat(alert["created_at"]) >= moment]

    async def last_check_started_at(self) -> datetime | None:
        """When the latest daily check began; None before the first one has finished."""
        last_run = (await self.get_json("/health", {}))["last_run"]
        return datetime.fromisoformat(last_run["started_at"]) if last_run else None

    async def get_json(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        try:
            return await self.send_get(path, params)
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise TrackerUnavailable(f"{path}: {error}") from error

    async def send_get(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        async with httpx.AsyncClient(base_url=self.settings.api_url, timeout=self.settings.timeout_seconds, transport=self.transport) as client:
            response = await client.get(path, params=params, headers=headers)
        if response.status_code == UNAUTHORIZED:
            raise TrackerRefusedKey(f"{path} answered 401")
        response.raise_for_status()
        return response.json()


def tracker_api_key(settings: PriceTrackingSettings) -> str | None:
    """The key the tracker's install script wrote; None when the tracker is not installed on this Mac."""
    try:
        return settings.key_file.read_text().strip() or None
    except OSError:
        return None


def tracked_item(watch: dict[str, Any]) -> TrackedItem:
    kind, spec = watch["kind"], watch["spec"]
    return TrackedItem(
        id=watch["id"],
        kind=kind,
        label=watch["label"],
        keywords=tuple(watch.get("keywords", [])),  # a tracker from before keywords sends none
        flight=flight_search(spec) if kind == "flight" else None,
        stay=HotelStay(date.fromisoformat(spec["check_in"]), date.fromisoformat(spec["check_out"])) if kind == "hotel" else None,
        target_cents=watch["target_cents"],
        active=watch["active"],
        created_at=datetime.fromisoformat(watch["created_at"]),
        now=price_check(watch["now"]),
        lowest=price_check(watch["lowest"]),
        latest_check_failed=watch["last_failure"] is not None,
    )


def flight_search(spec: dict[str, Any]) -> FlightSearch:
    return FlightSearch(
        origin=spec["origin"],
        destination=spec["destination"],
        round_trip=spec["trip"] == "round_trip",
        leave_from=date.fromisoformat(spec["leave_from"]),
        leave_to=date.fromisoformat(spec["leave_to"]),
        return_from=optional_date(spec.get("return_from")),
        return_to=optional_date(spec.get("return_to")),
    )


def price_check(check: dict[str, Any] | None) -> PriceCheck | None:
    if check is None or check["price_cents"] is None:
        return None
    detail = check["detail"]
    return PriceCheck(
        checked_at=datetime.fromisoformat(check["checked_at"]),
        price_cents=check["price_cents"],
        in_stock=detail.get("in_stock"),
        fare=flight_fare(detail) if "leave_date" in detail else None,
        nightly_cents=detail.get("nightly_cents"),
    )


def flight_fare(detail: dict[str, Any]) -> FlightFare:
    departs_at = detail.get("departs_at")
    return FlightFare(
        airline=detail.get("airline"),
        stops=detail.get("stops"),
        leave_date=date.fromisoformat(detail["leave_date"]),
        departs_at=time.fromisoformat(departs_at) if departs_at else None,
        return_date=optional_date(detail.get("return_date")),
    )


def price_alert(alert: dict[str, Any]) -> PriceAlert:
    return PriceAlert(
        watch_id=alert["watch_id"],
        kind=alert["kind"],
        label=alert["label"],
        target_cents=alert["target_cents"],
        created_at=datetime.fromisoformat(alert["created_at"]),
        price_cents=alert["price_cents"],
        previous_low_cents=alert["previous_low_cents"],
        new_low=alert["new_low"],
        below_target=alert["below_target"],
    )


def optional_date(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None
