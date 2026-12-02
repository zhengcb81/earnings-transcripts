"""ET-G05 acceptance: run the INSTALLED package's public entry from outside
the source directory. The HTTP transport is a local stand-in (no network).

Imported package: ``earnings_transcripts`` from site-packages (pip install,
non-editable) — NOT the repo ``src.earnings_transcripts`` tree.
"""
import io
import json
import sys

import earnings_transcripts  # noqa: F401  (installed copy)
from earnings_transcripts.cli import tool_cli
from earnings_transcripts.contracts.transcript_provider_settings import (
    ProviderSettings,
)
from earnings_transcripts.providers.transcript_api import fetch_transcript_candidate

print("installed package:", earnings_transcripts.__file__)

Q4_1999_URL = (
    "https://www.fool.com/earnings/call-transcripts/1999/11/15/"
    "acme-q4-1999-earnings-transcript/"
)
SHORT_BODY_TEXT = (
    "Operator: Good afternoon. Acme closed fiscal 1999 with record fourth "
    "quarter revenue, and management previewed the year 2000 rollout plan "
    "to analysts."
)
SHORT_ARTICLE_PAGE = (
    "<html><head><meta charset='utf-8'></head><body>"
    "<h1>ACME Q4 1999 Earnings Call</h1>"
    f"<article><p>{SHORT_BODY_TEXT}</p></article>"
    "</body></html>"
).encode("utf-8")


class FakeResponse:
    def __init__(self, url, payload):
        self.url = url
        self.status_code = 200
        self._payload = payload
        self.headers = {"Content-Type": "text/html; charset=utf-8"}

    def iter_content(self, chunk_size):
        for i in range(0, len(self._payload), chunk_size):
            yield self._payload[i:i + chunk_size]

    def close(self):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.headers = {}

    def get(self, url, **kwargs):
        return self.responses[url]

    def close(self):
        pass


class FakeTransport:
    """Local stand-in transport: loopback of exactly one canned page."""

    def __init__(self, responses):
        self._responses = responses

    def __call__(self, request):
        if request.operation == "fetch-candidate":
            result = fetch_transcript_candidate(
                request.payload,
                session_factory=lambda: FakeSession(self._responses),
                provider_settings=request.provider_settings,
            )
        else:
            raise AssertionError("driver only exercises fetch-candidate")
        return tool_cli.RetrievalCompletion(result, None)


def main() -> int:
    app = tool_cli.TranscriptTool(
        provider_settings=ProviderSettings(motley_fool_enabled=True),
        retrieve=FakeTransport({Q4_1999_URL: FakeResponse(Q4_1999_URL, SHORT_ARTICLE_PAGE)}),
    )
    request = {
        "schema_version": "earnings-transcript-candidate-fetch-request/1",
        "request_id": "et-g05-public-entry-001",
        "ticker": "ACME",
        "exchange": "nyse",
        "fiscal_year": 1999,
        "fiscal_quarter": 4,
        "as_of_date": "2026-09-30",
        "provider": "motley_fool",
        "download_authorized": True,
        "timeout_seconds": 10,
        "max_body_bytes": 1000000,
        "candidate": {
            "provider_document_id": Q4_1999_URL.split("www.fool.com", 1)[1].rstrip("/"),
            "source_url": Q4_1999_URL,
            "published_date": "1999-11-15",
        },
    }
    sys.stdin = io.StringIO(json.dumps(request))
    real_stdout = sys.stdout
    sys.stdout = io.StringIO()
    try:
        rc = tool_cli.run_tool(
            ["--request-stdin", "--operation", "fetch-candidate"], app
        )
        output = sys.stdout.getvalue()
    finally:
        sys.stdout = real_stdout
    last = output.strip().splitlines()[-1]
    result = json.loads(last)
    checks = {
        "exit_code": rc,
        "status": result.get("status"),
        "ticker": result.get("ticker"),
        "fiscal_period": result.get("fiscal_period"),
        "body_matches": result.get("content_utf8") == SHORT_BODY_TEXT,
        "diagnostics": result.get("extraction_diagnostics"),
        "version": result.get("extraction_version"),
    }
    print(json.dumps(checks, ensure_ascii=False, indent=1))
    ok = (
        rc == 0
        and checks["status"] == "fetched"
        and checks["ticker"] == "ACME"
        and checks["fiscal_period"] == "1999-Q4"
        and checks["body_matches"]
        and "short_transcript_warning" in (checks["diagnostics"] or [])
    )
    print("ACCEPTANCE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
