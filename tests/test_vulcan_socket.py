"""Gate text reaches Vulcan over a socket no other account can impersonate.

Independent review M6 (docs/evals/2026-12-02-independent-review.md): the
adapter checked that Vulcan's address was loopback, not who was listening, so
any local account that bound 127.0.0.1:8140 while the gateway was down received
the question and context of every predicted gate. `unix:/path/vulcan.sock`
reaches a socket that must be owned by this uid inside a 0700 directory owned
by this uid on a path no other account can rename; it is checked before every
request, and nothing is sent when the check fails.
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
from pathlib import Path

import pytest

from janus import decision_engine
from janus.core import JanusError
from janus.decision_engine import InferenceFailure, VulcanAdapter


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: ANN002
        pass

    def address_string(self) -> str:
        return "unix"

    def _reply(self, body: bytes | None) -> None:
        self.server.seen.append((self.command, self.path, self.headers.get("Host"), body))
        payload = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        self._reply(None)

    def do_POST(self) -> None:  # noqa: N802
        self._reply(self.rfile.read(int(self.headers["Content-Length"])))


class _Gateway(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, status: int = 200) -> None:
        super().__init__(str(path), _Handler)
        self.seen: list = []
        self.status = status


@pytest.fixture()
def gateway(tmp_path):
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    run.chmod(0o700)
    path = run / "vulcan.sock"
    server = _Gateway(path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, path
    server.shutdown()
    server.server_close()


def _adapter(path: Path) -> VulcanAdapter:
    return VulcanAdapter("simple", seat="codex", base_url=f"unix:{path}", timeout_seconds=5)


def test_requests_reach_vulcan_over_the_socket(gateway):
    server, path = gateway
    adapter = _adapter(path)

    assert adapter._request("/v1/models/simple") == {"ok": True, "path": "/v1/models/simple"}
    assert adapter._request("/v1/chat/completions", {"model": "simple"})["ok"] is True

    assert [(m, p, h) for m, p, h, _ in server.seen] == [
        ("GET", "/v1/models/simple", "localhost"),
        ("POST", "/v1/chat/completions", "localhost"),
    ]
    assert json.loads(server.seen[1][3]) == {"model": "simple"}


def _make_unsafe(kind: str, path: Path) -> Path:
    run = path.parent
    if kind in ("group", "world"):
        run.chmod(0o770 if kind == "group" else 0o755)
        return path
    if kind == "symlinked-directory":
        link = run.parent / "run-link"
        link.symlink_to(run, target_is_directory=True)
        return link / path.name
    if kind == "regular-file":
        fake = run / "not-a-socket"
        fake.write_text("")
        return fake
    raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["group", "world", "symlinked-directory", "regular-file"])
def test_nothing_is_sent_to_a_socket_another_account_could_replace(gateway, kind):
    server, path = gateway
    target = _make_unsafe(kind, path)

    with pytest.raises(InferenceFailure) as failure:
        _adapter(target)._request("/v1/models/simple")

    assert failure.value.code == "gateway.unsafe_socket"
    assert server.seen == []


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0,
                    reason="changing a socket's owner needs root")
def test_a_socket_owned_by_another_account_is_refused(gateway):
    server, path = gateway
    os.chown(path, 4242, -1)

    with pytest.raises(InferenceFailure) as failure:
        _adapter(path)._request("/v1/models/simple")

    assert failure.value.code == "gateway.unsafe_socket"
    assert "owner uid 4242" in decision_engine.gateway_socket_finding(str(path))
    assert server.seen == []


def test_a_missing_socket_is_a_gateway_that_is_down(gateway):
    _, path = gateway
    with pytest.raises(InferenceFailure) as failure:
        _adapter(path.parent / "absent.sock")._request("/v1/models/simple")
    assert failure.value.code == "gateway.unreachable"


def test_an_http_error_over_the_socket_is_an_inference_failure(gateway):
    server, path = gateway
    server.status = 404
    with pytest.raises(InferenceFailure) as failure:
        _adapter(path)._request("/v1/models/simple")
    assert failure.value.code == "http.404"


@pytest.mark.parametrize("url", ["unix:", "unix:relative/vulcan.sock", "unix:/x\x00y"])
def test_a_socket_url_must_name_an_absolute_path(url):
    with pytest.raises(JanusError, match="absolute path"):
        VulcanAdapter("simple", seat="codex", base_url=url)
