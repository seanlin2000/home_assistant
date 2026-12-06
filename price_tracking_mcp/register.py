"""Expose tracked prices as an MCP tool on the shared tool server (design doc v2/18 section 3.4).

The tool's rules live in its own description, since prompt 3.0 moved each tool's rules into its definition. Without the tracker's key file, which
its install script writes, the tool is not offered.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from price_tracking_mcp.matching import find_items
from price_tracking_mcp.render import PriceReport, alerts_section_text, everything_text, item_block, no_match_text, several_items_text
from price_tracking_mcp.settings import PriceTrackingSettings
from price_tracking_mcp.tracker_client import PriceAlert, TrackerClient, TrackerRefusedKey, TrackerUnavailable, tracker_api_key

PRICE_TRACKING_TOOL_NAME = "price_tracking"
MAX_ITEM_CHARS = 80
NOT_ANSWERING_MESSAGE = "Price tracking error: the price tracker did not answer. Tell the user you could not check tracked prices right now."
KEY_REFUSED_MESSAGE = "Price tracking error: the price tracker refused the key. Tell the user the price tracker needs setting up again."
NOTHING_TRACKED_MESSAGE = "Price tracking error: nothing is being tracked yet. Tell the user to add items in the Price Tracker app on the laptop."
_LOGGER = logging.getLogger(__name__)


def register_price_tracking_tools(server: MCPServer, settings: PriceTrackingSettings, clock: Callable[[], datetime] = partial(datetime.now, UTC), client: TrackerClient | None = None) -> None:
    client = client or tracker_client_for(settings)
    if client is None:
        _LOGGER.warning("%s is not offered: no price tracker key at %s (design doc v2/18 section 6)", PRICE_TRACKING_TOOL_NAME, settings.key_file)
        return

    @server.tool(name=PRICE_TRACKING_TOOL_NAME)
    async def price_tracking(
        item: Annotated[
            str,
            Field(max_length=MAX_ITEM_CHARS, description='one tracked item as the user said it, e.g. "the Echo Dot", "the flight", "Ace Hotel"; empty for everything tracked'),
        ] = "",
    ) -> str:
        """Prices the user tracks with the price tracker: Amazon items, flights, and hotel stays, checked once each morning. For each: the latest price, the lowest since tracking began and when, the user's target, and whether this morning's price was a new low or reached the target. Use this, never a web search, for a price the user tracks or whether something they watch got cheaper. Items are added or changed only in the Price Tracker app on the laptop; say so if asked. Say only the numbers the user asked for."""
        try:
            return await tracked_prices_text(item.strip(), client, clock())
        except TrackerRefusedKey as error:
            _LOGGER.warning("%s failed: %s", PRICE_TRACKING_TOOL_NAME, error)
            return KEY_REFUSED_MESSAGE
        except TrackerUnavailable as error:
            _LOGGER.warning("%s failed: %s", PRICE_TRACKING_TOOL_NAME, error)
            return NOT_ANSWERING_MESSAGE


def tracker_client_for(settings: PriceTrackingSettings) -> TrackerClient | None:
    """The key is read once, here, when the tool server starts; a new key needs a restart (design doc v2/18 section 6)."""
    api_key = tracker_api_key(settings)
    return TrackerClient(settings, api_key) if api_key else None


async def tracked_prices_text(spoken: str, client: TrackerClient, now: datetime) -> str:
    items, last_check_at = await asyncio.gather(client.tracked_items(), client.last_check_started_at())
    if not items:
        return NOTHING_TRACKED_MESSAGE
    alerts = await client.alerts_since(last_check_at) if last_check_at else []
    report = PriceReport(alerts_by_item=latest_alert_of_each_item(alerts), last_check_at=last_check_at, now=now)
    if not spoken:
        return everything_text(items, report)
    match = find_items(spoken, items)
    if not match.matched:
        return no_match_text(spoken, items, report)
    return item_block(match.items[0], report) if len(match.items) == 1 else several_items_text(spoken, match.items, report)


async def morning_alerts_text(client: TrackerClient, now: datetime) -> str:
    """The updates tool's Prices section: the alerts since the last daily check began, so a Check now from the app since then counts too."""
    last_check_at = await client.last_check_started_at()
    alerts = await client.alerts_since(last_check_at) if last_check_at else []
    return alerts_section_text(PriceReport(alerts_by_item=latest_alert_of_each_item(alerts), last_check_at=last_check_at, now=now))


def latest_alert_of_each_item(alerts: list[PriceAlert]) -> dict[int, PriceAlert]:
    latest: dict[int, PriceAlert] = {}
    for alert in sorted(alerts, key=lambda alert: alert.created_at):
        latest[alert.watch_id] = alert
    return latest
