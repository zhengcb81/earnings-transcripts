"""Real loopback provider for the offline E2E matrix.

The provider is a ``ThreadingHTTPServer`` bound to ``127.0.0.1:0``. It serves the
exact byte bodies a Motley Fool page would deliver, counts every request, and
can inject transport faults (stall, drop after headers, abort mid-body).

``build_loopback_session`` is imported *inside the retrieval worker process* by
``tests.worker_fixture``. It returns a real :class:`requests.Session` whose
``get`` rewrites the provider host to the loopback address and restores the
original provider URL on the returned response, so every production provenance
check still sees ``https://www.fool.com/...`` while the bytes genuinely cross a
socket. Only the destination address is redirected; no production module is
patched.
"""

from __future__ import annotations

import json
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

# Fault words accepted by :meth:`LoopbackProvider.add_route`.
FAULTS = ("stall", "drop", "abort")


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], provider: "LoopbackProvider"):
        self.provider = provider
        super().__init__(address, handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A hard-killed client resets its socket; that is not a server fault."""
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class _LoopbackHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ETLoopbackProvider/1"

    def log_message(self, format: str, *args: object) -> None:
        """Keep the stub quiet: request accounting is explicit, not a stderr line."""
        return

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler protocol
        self._serve()

    def do_HEAD(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler protocol
        self._serve(head=True)

    def _serve(self, *, head: bool = False) -> None:
        provider = cast(_LoopbackServer, self.server).provider
        route = provider.record(self.path)
        if route is None:
            self._write(404, b"loopback route not found", "text/plain; charset=utf-8")
            return
        body: bytes = route["body"]
        content_type: str = route["content_type"]
        fault: str | None = route["fault"]

        if fault == "stall":
            # Headers committed, body never sent: the client blocks on a socket
            # read until the test releases the server or kills the process tree.
            self._headers(200, len(body), content_type)
            provider.note_event("stall", self.path)
            provider.stall_event.wait(timeout=120.0)
            self.close_connection = True
            return

        if fault == "drop":
            # Promise a body, then close the connection without sending a byte.
            self._headers(200, max(len(body), 4096), content_type)
            self.close_connection = True
            provider.note_event("drop", self.path)
            return

        if fault == "abort":
            # Send a prefix of the promised body, then reset the socket so the
            # client observes a real mid-stream transport error.
            self._headers(200, len(body), content_type)
            prefix = body[: max(1, len(body) // 3)]
            try:
                self.wfile.write(prefix)
                self.wfile.flush()
            except OSError:
                pass
            provider.note_event("abort", self.path)
            self.close_connection = True
            self._reset_connection()
            return

        self._write(route["status"], body, content_type, head=head)
        provider.note_event("served", self.path)

    def _reset_connection(self) -> None:
        try:
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
        except OSError:
            return

    def _headers(self, status: int, length: int, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.flush()
        except OSError:
            self.close_connection = True

    def _write(self, status: int, body: bytes, content_type: str, *, head: bool = False) -> None:
        self._headers(status, len(body), content_type)
        if head:
            return
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            self.close_connection = True


class LoopbackProvider:
    """A real HTTP provider double with request accounting and fault injection."""

    def __init__(self) -> None:
        self._routes: dict[str, dict[str, Any]] = {}
        self._requests: list[str] = []
        self._events: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._closed = False
        self.stall_event = threading.Event()
        self._server = _LoopbackServer(("127.0.0.1", 0), _LoopbackHandler, self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="et-e2e-loopback",
            daemon=True,
        )
        self._thread.start()

    # -- lifecycle -----------------------------------------------------

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def release_stalls(self) -> None:
        self.stall_event.set()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.release_stalls()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10.0)

    def __enter__(self) -> "LoopbackProvider":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- routes --------------------------------------------------------

    def add_route(
        self,
        path: str,
        body: bytes,
        *,
        status: int = 200,
        content_type: str = "text/html; charset=utf-8",
        fault: str | None = None,
    ) -> None:
        if fault is not None and fault not in FAULTS:
            raise ValueError(f"unsupported loopback fault: {fault!r}")
        with self._lock:
            self._routes[path] = {
                "body": body,
                "status": status,
                "content_type": content_type,
                "fault": fault,
            }

    def set_fault(self, path: str, fault: str | None) -> None:
        with self._lock:
            route = self._routes.get(path)
            if route is None:
                raise KeyError(path)
            route["fault"] = fault

    def remove_route(self, path: str) -> None:
        with self._lock:
            self._routes.pop(path, None)

    # -- accounting ----------------------------------------------------

    def record(self, path: str) -> dict[str, Any] | None:
        with self._lock:
            self._requests.append(path)
            route = self._routes.get(urlsplit(path).path)
            return None if route is None else dict(route)

    def note_event(self, kind: str, path: str) -> None:
        with self._lock:
            self._events.append((kind, path))

    @property
    def requests(self) -> list[str]:
        with self._lock:
            return list(self._requests)

    @property
    def events(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self._events)

    def reset_requests(self) -> None:
        with self._lock:
            self._requests.clear()
            self._events.clear()

    def count(self, path: str) -> int:
        with self._lock:
            return sum(1 for item in self._requests if urlsplit(item).path == path)

    def wait_for_event(self, kind: str, path: str, *, timeout: float = 30.0) -> bool:
        """Block until the stub observed ``kind`` for ``path`` (kill coordination)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if (kind, path) in self._events:
                    return True
            time.sleep(0.01)
        return False


def loopback_spec(provider: LoopbackProvider, worker_root: Path, *, calls_file: Path | None = None) -> dict[str, Any]:
    """The JSON-serializable launcher spec handed to the worker composition root."""
    return {
        "loopback_base": provider.base_url,
        "worker_root": str(worker_root),
        "calls_file": None if calls_file is None else str(calls_file),
    }


def build_loopback_session(spec: dict[str, Any], context: dict[str, Any]) -> Any:
    """Worker-side composition: a real ``requests.Session`` aimed at the stub.

    Imported by ``tests.worker_fixture`` inside the retrieval worker process.
    """
    import requests

    base = str(spec["loopback_base"]).rstrip("/")
    workdir = Path(str(context.get("workdir") or Path(spec["worker_root"])))
    marker = spec.get("calls_file") or str(workdir / "loopback-calls.jsonl")

    class _LoopbackSession(requests.Session):
        """Real HTTP session whose destination is the loopback provider."""

        def get(self, url: str, **kwargs: Any) -> Any:
            parts = urlsplit(url)
            target = base + parts.path
            if parts.query:
                target += "?" + parts.query
            _append(marker, {"phase": "get", "url": url, "target": target})
            response = super(_LoopbackSession, self).get(target, **kwargs)
            # Keep the provider identity production validates; only the TCP
            # destination was redirected to the loopback stub.
            response.url = url
            return response

    session = _LoopbackSession()
    _append(marker, {"phase": "session-built", "pid": _pid()})
    return session


def _pid() -> int:
    import os

    return os.getpid()


def _append(path: Path | str, payload: dict[str, Any]) -> None:
    """Best-effort worker-side trace; a failed trace never changes the outcome."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
    except (OSError, ValueError):
        return
