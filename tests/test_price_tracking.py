"""price_tracking (design doc v2/18): finding the item the user means by keyword and then by name, the spoken prices and days, what the tool says when
the tracker is down or refuses the key, and that it is offered only once the tracker's key file exists.

tests/fixtures/price_tracker_2026-12-06/ holds the tracker's own saved replies (price_tracker contract/, at #11), from its contract test: three items
added on December 2, checked on the mornings of December 3 and 4, the flight's December 4 check failed, and the API read at 9:00 AM on December 4.
"""

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from assistant_core.agent_loop import filler_for
from assistant_core.models import AgentPolicy, ToolCall
from assistant_core.tools import McpToolBox
from price_tracking_mcp.matching import find_items, words_of
from price_tracking_mcp.register import (
    KEY_REFUSED_MESSAGE,
    NOT_ANSWERING_MESSAGE,
    NOTHING_TRACKED_MESSAGE,
    PRICE_TRACKING_TOOL_NAME,
    register_price_tracking_tools,
)
from price_tracking_mcp.render import cents, date_range, spoken_label
from price_tracking_mcp.settings import PriceTrackingSettings, price_tracking_settings_from_environment
from price_tracking_mcp.tracker_client import TrackerClient, tracked_item

SAVED = Path("tests/fixtures/price_tracker_2026-12-06")
MORNING_OF_DECEMBER_4 = datetime(2026, 12, 4, 14, 30, tzinfo=UTC)  # 9:30 AM in New York
EVERYTHING = """Tracked prices, from this morning's check (3 items):
- Amazon Echo Dot (5th gen), Vibrant sounding speaker | Amazon | $29.99, a new low this morning, down from $39.99 | lowest since tracking | at or below your $29.99 target
- JFK → SFO, round trip, nonstop | flight | cheapest $279: Alaska, nonstop, leaving January 15 at 8:05 AM, back January 21 | lowest since tracking | at or below your $280 target | this morning's check failed, so this price is from yesterday
- Ace Hotel Brooklyn | hotel, January 15 to 17, 2 nights | $642 for the stay, $301 a night with taxes and fees, a new low this morning, down from $709 | lowest since tracking | $42 above your $600 target"""
FLIGHT_BLOCK = """JFK → SFO, round trip, nonstop, leaving January 14 to 15, back January 21 to 22, tracked since December 2
Also called: SF trip, Christmas flight
Now: cheapest $279: Alaska, nonstop, leaving January 15 at 8:05 AM, back January 21, from yesterday's check
Lowest since tracking: $279, yesterday
Target: $280; the price is at or below it
The latest check failed, so this is the price from yesterday"""


def saved(name: str) -> dict[str, Any]:
    return json.loads((SAVED / name).read_text())


class FakeTracker:
    """Answers the three reads from the saved replies, filtering alerts by since as the tracker does, and records every request; a test can change a
    reply or make every request fail."""

    def __init__(self) -> None:
        self.replies = {"/watches": saved("watches.json"), "/alerts": saved("alerts.json"), "/health": saved("health.json")}
        self.status = 200
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "refused"})
        reply = self.replies[request.url.path]
        if request.url.path == "/alerts":
            since = datetime.fromisoformat(request.url.params["since"])
            reply = {"alerts": [alert for alert in reply["alerts"] if datetime.fromisoformat(alert["created_at"]) >= since]}
        return httpx.Response(200, json=reply)

    def client(self) -> TrackerClient:
        return TrackerClient(PriceTrackingSettings(), "test-key", transport=httpx.MockTransport(self.handle))

    def watch(self, watch_id: int) -> dict[str, Any]:
        return next(watch for watch in self.replies["/watches"]["watches"] if watch["id"] == watch_id)


async def ask(item: str, tracker: FakeTracker | None = None) -> str:
    server = MCPServer("prices-test")
    register_price_tracking_tools(server, PriceTrackingSettings(), clock=lambda: MORNING_OF_DECEMBER_4, client=(tracker or FakeTracker()).client())
    async with McpToolBox(server) as toolbox:
        return await toolbox.call(ToolCall(id="1", name=PRICE_TRACKING_TOOL_NAME, arguments={"item": item} if item else {}))


async def test_everything_tracked_is_one_line_per_item_with_this_mornings_news() -> None:
    assert await ask("") == EVERYTHING


async def test_one_item_is_a_block_with_its_new_low_lowest_and_target() -> None:
    assert await ask("how's the hotel price doing") == "\n".join(
        [
            "Ace Hotel Brooklyn, January 15 to 17 (2 nights), tracked since December 2",
            "Now: $642 for the stay, $301 a night with taxes and fees, from this morning's check; a new low, down from $709",
            "Lowest since tracking: $642, this morning",
            "Target: $600; the price is $42 above it",
        ]
    )


async def test_a_keyword_whose_words_are_all_said_picks_its_item_and_a_failed_check_is_said() -> None:
    assert await ask("is the Christmas flight any cheaper") == FLIGHT_BLOCK


async def test_a_keyword_shared_by_two_items_reports_both_and_no_other() -> None:
    tracker = FakeTracker()
    tracker.watch(2)["keywords"].append("winter trip")
    tracker.watch(3)["keywords"].append("Winter trip")

    answer = await ask("the winter trip", tracker)

    assert answer.startswith('2 tracked items match "the winter trip":\n- JFK → SFO')
    assert "Ace Hotel Brooklyn | hotel" in answer and "Echo Dot" not in answer


async def test_without_a_keyword_the_name_with_most_words_in_common_wins() -> None:
    answer = await ask("the Echo Dot")
    assert answer.startswith("Amazon Echo Dot (5th gen), Vibrant sounding speaker, tracked since December 2\nNow: $29.99, from this morning's check")


async def test_nothing_matched_still_lists_everything_tracked() -> None:
    assert await ask("the TV") == 'Nothing tracked matched "the TV". ' + EVERYTHING


async def test_an_item_whose_dates_passed_is_left_out_of_the_list_but_found_by_name() -> None:
    tracker = FakeTracker()
    tracker.watch(3)["active"] = False

    everything = await ask("", tracker)
    hotel = await ask("Ace Hotel", tracker)

    assert "(2 items)" in everything and "Ace Hotel" not in everything
    assert hotel.endswith("No longer checked: its dates have passed")


async def test_before_the_first_daily_check_there_is_no_check_named_and_no_alerts_read() -> None:
    tracker = FakeTracker()
    tracker.replies["/health"]["last_run"] = None

    answer = await ask("", tracker)

    assert answer.startswith("Tracked prices (3 items):") and "new low" not in answer
    assert [request.url.path for request in tracker.requests] == ["/watches", "/health"]


async def test_only_the_three_reads_are_sent_each_with_the_key_and_alerts_since_the_last_check() -> None:
    tracker = FakeTracker()
    await ask("", tracker)

    assert {(request.method, request.url.path) for request in tracker.requests} == {("GET", "/watches"), ("GET", "/health"), ("GET", "/alerts")}
    assert all(request.headers["Authorization"] == "Bearer test-key" for request in tracker.requests)
    alerts_request = next(request for request in tracker.requests if request.url.path == "/alerts")
    assert alerts_request.url.params["since"] == "2026-12-04T07:00:00-05:00"


@pytest.mark.parametrize(("status", "message"), [(401, KEY_REFUSED_MESSAGE), (500, NOT_ANSWERING_MESSAGE)])
async def test_a_refused_key_and_a_failing_tracker_have_their_own_sentences(status: int, message: str) -> None:
    tracker = FakeTracker()
    tracker.status = status
    assert await ask("", tracker) == message


async def test_a_tracker_that_does_not_answer_is_said_so() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    server = MCPServer("prices-test")
    register_price_tracking_tools(server, PriceTrackingSettings(), client=TrackerClient(PriceTrackingSettings(), "k", transport=httpx.MockTransport(unreachable)))
    async with McpToolBox(server) as toolbox:
        assert await toolbox.call(ToolCall(id="1", name=PRICE_TRACKING_TOOL_NAME, arguments={})) == NOT_ANSWERING_MESSAGE


async def test_nothing_tracked_tells_the_user_where_to_add_items() -> None:
    tracker = FakeTracker()
    tracker.replies["/watches"] = {"watches": []}
    assert await ask("", tracker) == NOTHING_TRACKED_MESSAGE


async def test_the_tool_is_offered_only_when_the_trackers_key_file_exists(tmp_path: Path) -> None:
    key_file = tmp_path / "api.key"
    without_key, with_key = MCPServer("no-key"), MCPServer("key")

    register_price_tracking_tools(without_key, PriceTrackingSettings(key_file=key_file))
    key_file.write_text("a-key\n")
    register_price_tracking_tools(with_key, PriceTrackingSettings(key_file=key_file))

    assert PRICE_TRACKING_TOOL_NAME not in {tool.name for tool in await without_key.list_tools()}
    assert PRICE_TRACKING_TOOL_NAME in {tool.name for tool in await with_key.list_tools()}


def test_a_keyword_matches_only_when_every_one_of_its_words_is_said() -> None:
    items = [tracked_item(watch) for watch in saved("watches.json")["watches"]]

    assert [item.id for item in find_items("my SF trip", items).items] == [2]
    assert [item.id for item in find_items("the hotel in christmas", items).items] == [3]  # "Christmas" alone is half a keyword; "hotel" decides


def test_filler_words_and_punctuation_are_not_words() -> None:
    assert words_of("The price of my Echo-Dot, tracked!") == {"of", "echo", "dot"}


def test_a_tracker_from_before_keywords_still_reads() -> None:
    watch = saved("watches.json")["watches"][1]
    del watch["keywords"]
    assert tracked_item(watch).keywords == ()


def test_a_long_seller_title_is_cut_at_a_word_with_hidden_characters_removed() -> None:
    title = "Apple AirPods Pro (2nd Generation)​ Wireless Ear Buds with USB-C Charging, Up to 2X More Noise Cancelling"
    assert spoken_label(title) == "Apple AirPods Pro (2nd Generation) Wireless Ear Buds with"


def test_prices_are_cents_below_100_dollars_and_whole_dollars_from_there() -> None:
    assert [cents(2999), cents(4200), cents(64249), cents(123456)] == ["$29.99", "$42", "$642", "$1,235"]


def test_date_ranges_share_a_month_and_say_the_year_only_when_far_off() -> None:
    today = date(2026, 12, 4)
    assert date_range(date(2027, 1, 15), date(2027, 1, 17), today) == "January 15 to 17"
    assert date_range(date(2027, 1, 30), date(2027, 2, 2), today) == "January 30 to February 2"
    assert date_range(date(2027, 8, 1), date(2027, 8, 3), today) == "August 1 to 3, 2027"


def test_settings_come_from_price_tracking_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRICE_TRACKING_API_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("PRICE_TRACKING_TIMEOUT_SECONDS", "")
    settings = price_tracking_settings_from_environment()
    assert (settings.api_url, settings.timeout_seconds) == ("http://127.0.0.1:9999", 5.0)


def test_the_filler_line_names_the_tracker_rather_than_the_web() -> None:
    policy = AgentPolicy()
    assert filler_for(PRICE_TRACKING_TOOL_NAME, policy) in policy.prices_filler_phrases
