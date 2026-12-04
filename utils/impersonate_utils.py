"""An httpx transport that reads pages through curl_cffi, for the sites whose firewall turns away every client without Chrome's TLS and HTTP/2
fingerprint. Since 2026-12-03 guide.michelin.com answers httpx with a bot check whatever user agent it sends (it served a current one in October).

curl_cffi is a native library that copies Chrome's fingerprint, and it is upgraded on its own when a bot check says the copy has gone stale. So it
never runs in our processes: a helper (impersonate/fetch_helper.py) runs it from its own environment, .venv-impersonate, inside a macOS sandbox
(impersonate/sandbox.sb) with an empty environment, where it cannot read the project, the home folder or the Keychain, write anything, start a
program, or connect to this Mac. It only fetches; httpx keeps every check above it, so each redirect hop and the address each connection reached
are still checked by web_search_mcp/url_guard.py.

curl_cffi sends Chrome's own headers in Chrome's order, user agent included, and keeps the cookies the firewall sets for as long as the helper
runs. Only the headers below are passed on from the request; any other would contradict the fingerprint.
"""

import asyncio
import base64
import itertools
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

_LOGGER = logging.getLogger(__name__)

PROJECT_DIR = Path(__file__).resolve().parents[1]
ENVIRONMENT = PROJECT_DIR / ".venv-impersonate"
HELPER_DIR = PROJECT_DIR / "impersonate"
HELPER = HELPER_DIR / "fetch_helper.py"
SANDBOX_PROFILE = HELPER_DIR / "sandbox.sb"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
ENVIRONMENT_SCRIPT = PROJECT_DIR / "scripts" / "impersonate_env.sh"
FORWARDED_HEADERS = ("accept-language", "referer")
DECODED_BODY_HEADERS = ("content-encoding", "content-length", "transfer-encoding")  # curl hands back the body already decompressed
DEFAULT_TIMEOUT_SECONDS = 20.0
LINE_LIMIT_BYTES = 64 * 1024 * 1024  # a reply carries a whole page, base64 encoded: a Michelin listing is about 1.6 MB
HELPER_EXIT_SECONDS = 5.0
UPGRADE_TIMEOUT_SECONDS = 300.0

HelperCommand = Callable[[], list[str]]
Upgrader = Callable[[], Awaitable[tuple[str, str]]]


class ImpersonationUnavailable(RuntimeError):
    """The helper cannot be started at all, as on a Mac whose .venv-impersonate was never built."""


class HelperFailed(httpx.TransportError):
    """The helper could not fetch one page, or exited while fetching it."""


def sandboxed_helper_command() -> list[str]:
    python = ENVIRONMENT / "bin" / "python"
    if not python.exists():
        raise ImpersonationUnavailable(f"{ENVIRONMENT} is missing; scripts/impersonate_env.sh builds it")
    interpreter = python.resolve()
    parameters = {"PYTHON": interpreter, "PYTHON_HOME": interpreter.parents[1], "ENVIRONMENT": ENVIRONMENT, "HELPER_DIR": HELPER_DIR}
    definitions = [part for name, path in parameters.items() for part in ("-D", f"{name}={path}")]
    return [SANDBOX_EXEC, "-f", str(SANDBOX_PROFILE), *definitions, str(python), "-I", str(HELPER)]


def installed_curl_cffi_version() -> str:
    """Read from the package's metadata folder, so the version is known without loading the library outside its sandbox."""
    folders = sorted(ENVIRONMENT.glob("lib/python*/site-packages/curl_cffi-*.dist-info"))
    return folders[-1].name.removeprefix("curl_cffi-").removesuffix(".dist-info") if folders else "none"


async def upgrade_curl_cffi() -> tuple[str, str]:
    """The installed version before and after scripts/impersonate_env.sh --upgrade, which takes only releases a week old."""
    before = installed_curl_cffi_version()
    process = await asyncio.create_subprocess_exec(str(ENVIRONMENT_SCRIPT), "--upgrade")
    try:
        exit_code = await asyncio.wait_for(process.wait(), UPGRADE_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        raise
    if exit_code:
        raise OSError(f"{ENVIRONMENT_SCRIPT.name} --upgrade exited with {exit_code}")
    return before, installed_curl_cffi_version()


class ReachedPeer:
    """Answers url_guard.refuse_unless_public_peer the way httpx's own network stream does: with the address the connection reached."""

    def __init__(self, address: str, port: int) -> None:
        self.address, self.port = address, port

    def get_extra_info(self, info: str) -> tuple[str, int] | None:
        return (self.address, self.port) if info == "server_addr" else None


class ImpersonatingTransport(httpx.AsyncBaseTransport):
    """One helper per transport, started at the first request and stopped when the client closes; requests may overlap."""

    def __init__(self, helper_command: HelperCommand = sandboxed_helper_command, upgrader: Upgrader = upgrade_curl_cffi) -> None:
        self.helper_command, self.upgrader = helper_command, upgrader
        self.helper: asyncio.subprocess.Process | None = None
        self.reply_reader: asyncio.Task[None] | None = None
        self.waiting: dict[int, asyncio.Future[dict]] = {}
        self.request_ids = itertools.count()
        self.upgrade_tried = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        helper = await self.running_helper()
        request_id = next(self.request_ids)
        reply = self.waiting[request_id] = asyncio.get_running_loop().create_future()
        try:
            helper.stdin.write(json.dumps(helper_request(request_id, request)).encode() + b"\n")
            await helper.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as error:
            self.waiting.pop(request_id, None)
            raise HelperFailed(f"the impersonating helper stopped reading ({error})", request=request) from error
        return response_from(await reply, request)

    async def running_helper(self) -> asyncio.subprocess.Process:
        if self.helper is None or self.helper.returncode is not None:
            self.helper = await self.started_helper()
            self.reply_reader = asyncio.create_task(self.read_replies(self.helper))
        return self.helper

    async def started_helper(self) -> asyncio.subprocess.Process:
        command = self.helper_command()
        try:
            return await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, env={}, limit=LINE_LIMIT_BYTES)
        except OSError as error:
            raise ImpersonationUnavailable(f"the impersonating helper could not be started: {error}") from error

    async def read_replies(self, helper: asyncio.subprocess.Process) -> None:
        while line := await helper.stdout.readline():
            reply = json.loads(line)
            waiting = self.waiting.pop(reply["id"], None)
            if waiting is not None and not waiting.done():
                waiting.set_result(reply)
        self.fail_waiting(f"the impersonating helper exited with {await helper.wait()}")

    def fail_waiting(self, reason: str) -> None:
        for waiting in self.waiting.values():
            if not waiting.done():
                waiting.set_exception(HelperFailed(reason))
        self.waiting.clear()

    async def upgrade_once(self) -> bool:
        """After a bot check: upgrade curl_cffi and start a new helper, once per transport. True when a newer curl_cffi was installed."""
        if self.upgrade_tried:
            return False
        self.upgrade_tried = True
        try:
            before, after = await self.upgrader()
        except (OSError, TimeoutError) as error:
            _LOGGER.warning("curl_cffi could not be upgraded after a bot check: %s", error)
            return False
        if before == after:
            _LOGGER.info("a bot check, and no curl_cffi newer than %s has been out a week", before)
            return False
        _LOGGER.info("curl_cffi upgraded from %s to %s after a bot check", before, after)
        await self.stop_helper()
        return True

    async def aclose(self) -> None:
        await self.stop_helper()

    async def stop_helper(self) -> None:
        """Closing its input ends the helper once its last reply is written; one that does not end in time is killed."""
        if self.helper is None:
            return
        helper, self.helper = self.helper, None
        if helper.returncode is None:
            helper.stdin.close()
            try:
                await asyncio.wait_for(helper.wait(), HELPER_EXIT_SECONDS)
            except TimeoutError:
                helper.kill()
        if self.reply_reader is not None:
            await self.reply_reader


def helper_request(request_id: int, request: httpx.Request) -> dict:
    headers = {name: value for name, value in request.headers.items() if name.lower() in FORWARDED_HEADERS}
    timeout_seconds = request.extensions.get("timeout", {}).get("read") or DEFAULT_TIMEOUT_SECONDS
    return {"id": request_id, "url": str(request.url), "headers": headers, "timeout_seconds": timeout_seconds}


def response_from(reply: dict, request: httpx.Request) -> httpx.Response:
    if "error" in reply:
        raise HelperFailed(reply["error"], request=request)
    if not reply["peer_address"]:
        raise HelperFailed("the helper did not say which address it reached", request=request)
    headers = [(name, value) for name, value in reply["headers"] if name.lower() not in DECODED_BODY_HEADERS]
    peer = ReachedPeer(reply["peer_address"], reply["peer_port"])
    return httpx.Response(reply["status"], headers=headers, content=base64.b64decode(reply["body_base64"]), request=request, extensions={"network_stream": peer})
