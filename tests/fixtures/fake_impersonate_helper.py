"""Speaks impersonate/fetch_helper.py's protocol without curl_cffi, so the transport is tested on any machine. Answers by the URL's path:
/echo returns the headers it was sent; /slow answers after the next request does; /gzip says its body was compressed; /error and /private answer as
a failed fetch and a connection to the home network would; /exit ends the helper without answering."""

import base64
import json
import sys
import threading
import time
from urllib.parse import urlparse


def reply(request: dict, status: int, body: bytes, headers: list[list[str]], peer_address: str = "93.184.216.34") -> dict:
    return {"id": request["id"], "status": status, "headers": headers, "body_base64": base64.b64encode(body).decode(), "peer_address": peer_address, "peer_port": 443}


def answer(request: dict) -> dict:
    path = urlparse(request["url"]).path
    if path == "/echo":
        return reply(request, 200, json.dumps(request["headers"]).encode(), [["Set-Cookie", "a=1"], ["Set-Cookie", "b=2"]])
    if path == "/gzip":
        return reply(request, 200, b"already decoded", [["Content-Encoding", "gzip"], ["Content-Length", "999"]])
    if path == "/error":
        return {"id": request["id"], "error": "DNSError: could not resolve"}
    if path == "/private":
        return reply(request, 200, b"router", [], peer_address="192.168.1.1")
    return reply(request, 200, path.encode(), [])


def write(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def answer_later(request: dict) -> None:
    time.sleep(0.3)
    write(answer(request))


for line in sys.stdin:
    request = json.loads(line)
    if urlparse(request["url"]).path == "/exit":
        sys.exit(3)
    if urlparse(request["url"]).path == "/slow":
        threading.Thread(target=answer_later, args=(request,)).start()
    else:
        write(answer(request))
