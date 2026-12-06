#!/usr/bin/env python3
"""
美股电话会议纪要 - 本地Web阅读器
Usage: python3 reader.py [--port 8765]
Then open http://localhost:8765 in browser
"""

import json
import sys
import webbrowser
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from importlib.resources import files
from .. import reader_assets
from urllib.parse import urlparse

from ..storage.config import load_config
from ..storage.reader_data import read_local_catalog
from ..observability.runtime_logging import (
    DiagnosticArgumentParser, EntryDiagnostics, append_failure, state_root,
    warn_optional_failure,
)
from ..observability.transcript_feedback import observed_entry, report_entry_failure


def _report_http_log_failure(kind: str, error: BaseException) -> None:
    """A failed access-log write is warned once, never silently dropped."""
    warn_optional_failure(kind, type(error).__name__)


class ReaderHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        route = urlparse(self.path).path
        if route not in {"/", "/index.html", "/api/data"}:
            self.send_error(404)
            return
        self._route = route
        self._stage = "read-transcripts"
        self._response_started = False
        try:
            if route == "/api/data":
                self.serve_data()
            else:
                self.serve_index()
        except Exception as error:
            self._report_request_failure(self._stage, error)
            if not self._response_started:
                try:
                    self.send_error(500, "Reader request failed")
                except OSError as send_error:
                    self._report_request_failure("send-error-response", send_error)

    def _report_request_failure(self, stage, error, *, expected=False):
        runtime = getattr(getattr(self, "server", None), "runtime", None)
        report_entry_failure("reader", stage, error, expected=expected,
                             route=getattr(self, "_route", None), runtime=runtime)
        if runtime is not None:
            runtime.flush_warnings()

    def serve_index(self):
        data = self.build_data()
        self._stage = "read-template"
        template = files(reader_assets).joinpath("index.html")
        html_template = template.read_text(encoding="utf-8")
        html = html_template.replace('/*__DATA__*/{}/*__END__*/', json.dumps(data, ensure_ascii=False))
        self._stage = "send-response"
        self._response_started = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(html.encode('utf-8'))

    def serve_data(self):
        data = self.build_data()
        self._stage = "send-response"
        self._response_started = True
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode('utf-8'))

    def build_data(self):
        return read_local_catalog(
            load_config(),
            report_optional_failure=lambda error: self._report_request_failure(
                "optional-bilingual", error, expected=True,
            ),
        )
    def log_message(self, format, *args):
        """Keep each access line in the owner's rotating access channel.

        The base handler would write it straight to stderr, and discarding it
        (the previous behaviour) erased the only trace of a request that
        failed.  Access lines are their own channel: they must never be read
        as a runtime failure of this entry.
        """
        self._log_http_request(format % args)

    def _log_http_request(self, line):
        root = state_root()
        if root is None:
            _report_http_log_failure("et_log_root_unavailable",
                                     OSError("no resolved ET state root"))
            return
        facts = {"event": "http_request", "route": getattr(self, "_route", None), "line": line}
        runtime = getattr(getattr(self, "server", None), "runtime", None)
        if runtime is not None:
            facts["run_id"], facts["attempt_id"] = runtime.identity
        if not append_failure(root / "logs" / "reader_access.log", facts,
                              report=_report_http_log_failure):
            # The writer callback already carried the warning; the refusal is
            # never re-raised into the HTTP handler.
            return


class ReaderServer(HTTPServer):
    runtime: EntryDiagnostics

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if error is not None:
            report_entry_failure("reader", "http-connection", error, runtime=self.runtime)
            self.runtime.flush_warnings()


@observed_entry("reader")
def main(argv=None, *, runtime: EntryDiagnostics):
    parser = DiagnosticArgumentParser(description="美股电话会议纪要阅读器")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    runtime.begin("server-bind")
    with ReaderServer(("127.0.0.1", args.port), ReaderHandler) as server:
        server.runtime = runtime
        url = f"http://localhost:{server.server_port}"
        print(f"阅读器已启动: {url}", flush=True)
        print("按 Ctrl+C 退出", flush=True)
        if not args.no_browser:
            launch = threading.Timer(1.0, webbrowser.open, args=(url,))
            launch.daemon = True
            launch.start()

        runtime.stage = "serve-http"
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
