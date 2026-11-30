from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from resticbackups3 import net


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status = 404 if self.path == "/missing" else 200
        body = f"{status} {self.headers['User-Agent']}".encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_ok_and_error_statuses_are_both_responses(server: str) -> None:
    ok = net.request("GET", server + "/")
    assert ok.status == 200
    assert ok.body == f"200 {net.USER_AGENT}".encode()
    assert net.request("GET", server + "/missing").status == 404


def test_no_answer_raises_unreachable() -> None:
    with socket.socket() as s:  # a port that was free a moment ago: nothing listens on it
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(net.Unreachable):
        net.request("GET", f"http://127.0.0.1:{port}/", timeout=2)


def test_parse_trace() -> None:
    assert net.parse_trace("fl=1\nh=cloudflare.com\nip=203.0.113.7\nts=1\n") == "203.0.113.7"
    assert net.parse_trace("fl=1\nip=\n") is None


def test_public_ip_is_none_when_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*a: object, **k: object) -> net.Response:
        raise net.Unreachable("down")

    monkeypatch.setattr(net, "request", down)
    assert net.public_ip() is None
