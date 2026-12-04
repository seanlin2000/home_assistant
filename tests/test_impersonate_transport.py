"""The transport that reads pages through the sandboxed curl_cffi helper (utils/impersonate_utils.py), driven by a fake helper that speaks the
same protocol: pages, headers and errors come back as httpx would give them, overlapping requests each get their own reply, the address a
connection reached is still checked, a helper that dies or cannot start is reported, and a bot check upgrades curl_cffi once."""

import json
import sys
from pathlib import Path

import httpx
import pytest

from utils.impersonate_utils import HelperFailed, ImpersonatingTransport, ImpersonationUnavailable
from web_search_mcp.url_guard import UnsafeUrl, get_with_checked_redirects

FAKE_HELPER = Path("tests/fixtures/fake_impersonate_helper.py").resolve()
SITE = "https://guide.michelin.com"


def fake_helper_command() -> list[str]:
    return [sys.executable, "-I", str(FAKE_HELPER)]


async def resolve_public(host: str) -> list[str]:
    return ["93.184.216.34"]


async def no_upgrade_run() -> tuple[str, str]:
    raise AssertionError("no upgrade expected")


def client_over(transport: ImpersonatingTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, headers={"Accept-Language": "en-US,en;q=0.9", "Referer": f"{SITE}/", "User-Agent": "python-httpx"})


async def test_only_the_language_and_referer_reach_the_helper_and_every_cookie_comes_back() -> None:
    async with client_over(ImpersonatingTransport(fake_helper_command, no_upgrade_run)) as client:
        response = await client.get(f"{SITE}/echo")

    assert json.loads(response.text) == {"accept-language": "en-US,en;q=0.9", "referer": f"{SITE}/"}
    assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]


async def test_a_body_curl_already_decompressed_is_not_decoded_again() -> None:
    async with client_over(ImpersonatingTransport(fake_helper_command, no_upgrade_run)) as client:
        response = await client.get(f"{SITE}/gzip")

    assert response.text == "already decoded"


async def test_overlapping_requests_each_get_their_own_reply() -> None:
    async with client_over(ImpersonatingTransport(fake_helper_command, no_upgrade_run)) as client:
        slow = client.get(f"{SITE}/slow")
        fast = client.get(f"{SITE}/fast")
        responses = [await slow, await fast]

    assert [response.text for response in responses] == ["/slow", "/fast"]


async def test_a_page_the_helper_could_not_fetch_is_a_transport_error() -> None:
    async with client_over(ImpersonatingTransport(fake_helper_command, no_upgrade_run)) as client:
        with pytest.raises(HelperFailed, match="could not resolve"):
            await client.get(f"{SITE}/error")


async def test_a_connection_that_reached_the_home_network_is_refused() -> None:
    async with client_over(ImpersonatingTransport(fake_helper_command, no_upgrade_run)) as client:
        with pytest.raises(UnsafeUrl, match="192.168.1.1"):
            await get_with_checked_redirects(client, f"{SITE}/private", resolve_public, {})


async def test_a_helper_that_dies_fails_its_request_and_the_next_request_starts_another() -> None:
    async with client_over(ImpersonatingTransport(fake_helper_command, no_upgrade_run)) as client:
        with pytest.raises(HelperFailed, match="exited with 3"):
            await client.get(f"{SITE}/exit")
        assert (await client.get(f"{SITE}/after")).text == "/after"


async def test_a_helper_that_cannot_start_says_so() -> None:
    missing = ImpersonatingTransport(lambda: ["/nonexistent/sandbox-exec"], no_upgrade_run)
    async with client_over(missing) as client:
        with pytest.raises(ImpersonationUnavailable, match="could not be started"):
            await client.get(f"{SITE}/page")


async def test_closing_the_client_stops_the_helper() -> None:
    transport = ImpersonatingTransport(fake_helper_command, no_upgrade_run)
    async with client_over(transport) as client:
        await client.get(f"{SITE}/page")
        helper = transport.helper
    assert helper is not None and helper.returncode is not None and transport.helper is None


async def test_a_newer_curl_cffi_after_a_bot_check_starts_a_new_helper_once() -> None:
    upgrades: list[str] = []

    async def newer_release() -> tuple[str, str]:
        upgrades.append("ran")
        return "0.17.0", "0.17.1"

    transport = ImpersonatingTransport(fake_helper_command, newer_release)
    async with client_over(transport) as client:
        await client.get(f"{SITE}/page")
        first_helper = transport.helper
        assert await transport.upgrade_once()
        assert transport.helper is None and first_helper.returncode is not None
        assert (await client.get(f"{SITE}/page")).text == "/page"
        assert not await transport.upgrade_once()
    assert upgrades == ["ran"]


async def test_no_newer_curl_cffi_or_a_failed_upgrade_is_not_worth_a_second_read() -> None:
    async def same_release() -> tuple[str, str]:
        return "0.17.0", "0.17.0"

    async def failed_upgrade() -> tuple[str, str]:
        raise OSError("impersonate_env.sh --upgrade exited with 1")

    assert not await ImpersonatingTransport(fake_helper_command, same_release).upgrade_once()
    assert not await ImpersonatingTransport(fake_helper_command, failed_upgrade).upgrade_once()
