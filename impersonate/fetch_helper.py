"""Reads web pages with curl_cffi, which presents Chrome's TLS and HTTP/2 fingerprint, for the sites whose firewall turns away every other client.

utils/impersonate_utils.py starts this helper inside impersonate/sandbox.sb with an empty environment, so it can read nothing of the project's and
reach nothing but HTTPS hosts. It imports nothing from the project: the sandbox lets it read only this folder, its own environment
(.venv-impersonate), and the interpreter.

One JSON request per stdin line, {"id", "url", "headers", "timeout_seconds"}, and one JSON reply per stdout line, in any order:
{"id", "status", "headers", "body_base64", "peer_address", "peer_port"} or {"id", "error"}. Redirects are never followed; the caller checks every hop.
"""

import asyncio
import base64
import json
import sys

from curl_cffi.requests import AsyncSession

LINE_LIMIT_BYTES = 64 * 1024 * 1024
CONCURRENT_REQUESTS = 8


async def main() -> None:
    reader = await stdin_reader()
    async with AsyncSession(impersonate="chrome", allow_redirects=False, max_clients=CONCURRENT_REQUESTS) as session:
        pending: set[asyncio.Task[None]] = set()
        while line := await reader.readline():
            task = asyncio.create_task(answer(session, json.loads(line)))
            pending.add(task)
            task.add_done_callback(pending.discard)
        await asyncio.gather(*pending)


async def stdin_reader() -> asyncio.StreamReader:
    reader = asyncio.StreamReader(limit=LINE_LIMIT_BYTES)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    return reader


async def answer(session: AsyncSession, request: dict) -> None:
    try:
        reply = await fetched(session, request)
    except Exception as error:  # every failure goes back to the caller as this request's error, never ends the helper
        reply = {"id": request["id"], "error": f"{type(error).__name__}: {error}"}
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()


async def fetched(session: AsyncSession, request: dict) -> dict:
    response = await session.get(request["url"], headers=request["headers"], timeout=request["timeout_seconds"])
    return {
        "id": request["id"],
        "status": response.status_code,
        "headers": list(response.headers.multi_items()),
        "body_base64": base64.b64encode(response.content).decode("ascii"),
        "peer_address": response.primary_ip,
        "peer_port": response.primary_port,
    }


if __name__ == "__main__":
    asyncio.run(main())
