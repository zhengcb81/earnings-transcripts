"""A tmp_path-isolated workspace plus a real loopback provider for every dimension.

``World`` is the single place that knows how to

* build an isolated data root, ``companies.txt`` and production-shaped config,
* register provider payloads on a real ``127.0.0.1:0`` HTTP server,
* launch the shipped retrieval command as a real subprocess whose worker's HTTP
  destination is that server,
* launch any other shipped root entry point as a real subprocess,
* read the artifacts it produced.

No method patches a production module inside the pytest process.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Sequence

from tests.e2e import support
from tests.e2e.loopback import LoopbackProvider, loopback_spec
from tests.e2e.payloads import listing_body, quote_path, transcript_body, url_path

DEFAULT_TIMEOUT = 240.0


def original_path(root: Path, ticker: str, year: int, quarter: int) -> Path:
    return root / ticker / f"{ticker}_Q{quarter}_{year}_earnings_call.txt"


def receipt_path(root: Path, ticker: str, year: int, quarter: int) -> Path:
    return root / ticker / f"{ticker}_Q{quarter}_{year}_earnings_call.receipt.json"


class World:
    """Isolated workspace, real loopback provider, real child processes."""

    def __init__(self, root: Path, *, tickers: Sequence[str] = ("ACME",), base_env_extra: dict[str, str] | None = None) -> None:
        self.root = root
        self.tickers = tuple(tickers)
        self.space = support.write_workspace(root, tickers=self.tickers)
        self.provider = LoopbackProvider()
        self.worker_root = root / "worker"
        self.worker_root.mkdir()
        self.calls = root / "worker-calls.jsonl"
        self.state = root / "state"
        spec = loopback_spec(self.provider, self.worker_root, calls_file=self.calls)
        self.spec_path = root / "loopback-spec.json"
        self.spec_path.write_text(json.dumps(spec), encoding="utf-8")
        extra = dict(base_env_extra or {})
        extra.setdefault("ET_CONFIG_PATH", str(self.space["config"]))
        self.env = support.base_env(self.state, **extra)
        self.transcripts = self.space["transcripts"]
        self.config_path = self.space["config"]

    # -- artifacts -----------------------------------------------------

    def original(self, ticker: str = "ACME", year: int = 2026, quarter: int = 1) -> Path:
        return original_path(self.transcripts, ticker, year, quarter)

    def receipt(self, ticker: str = "ACME", year: int = 2026, quarter: int = 1) -> Path:
        return receipt_path(self.transcripts, ticker, year, quarter)

    @property
    def manifest(self) -> Path:
        return self.transcripts / "run_manifest.json"

    def manifest_document(self) -> dict[str, Any]:
        return json.loads(self.manifest.read_text(encoding="utf-8"))

    # -- provider payloads ---------------------------------------------

    def serve_transcripts(self, ticker: str, periods: Sequence[tuple[int, int]], **kwargs: Any) -> list[str]:
        """Register a listing page and one body route per exact fiscal period."""
        from tests.e2e.payloads import transcript_url

        urls = [transcript_url(ticker, year, quarter) for year, quarter in periods]
        self.provider.add_route(quote_path(ticker), listing_body(urls), **kwargs)
        for (year, quarter), url in zip(periods, urls):
            self.provider.add_route(url_path(url), transcript_body(ticker, year, quarter))
        return urls

    def route_for(self, url: str) -> str:
        return url_path(url)

    # -- child processes ------------------------------------------------

    def retrieval(self, *argv: str, timeout: float = DEFAULT_TIMEOUT, env: dict[str, str] | None = None):
        """The shipped batch command, composed onto the loopback provider."""
        return support.run(
            [sys.executable, "-B", "-m", "tests.e2e.entries", "scraper", str(self.spec_path), "--", *argv],
            env=self.env if env is None else env,
            timeout=timeout,
        )

    def tool(self, *argv: str, stdin_text: str | None = None, timeout: float = DEFAULT_TIMEOUT, env: dict[str, str] | None = None):
        """The shipped exact-period machine command, composed onto the loopback provider."""
        return support.run(
            [sys.executable, "-B", "-m", "tests.e2e.entries", "tool", str(self.spec_path), "--", *argv],
            env=self.env if env is None else env,
            stdin_text=stdin_text,
            timeout=timeout,
        )

    def plain(self, script: str, *argv: str, env: dict[str, str] | None = None, timeout: float = DEFAULT_TIMEOUT, stdin_text: str | None = None):
        """Any shipped root entry point, with no composition seam at all."""
        return support.run(
            [sys.executable, "-B", str(support.REPO_ROOT / script), *argv],
            env=self.env if env is None else env,
            timeout=timeout,
            stdin_text=stdin_text,
        )

    def spawn_retrieval(self, *argv: str, env: dict[str, str] | None = None):
        """Start the shipped batch command without waiting (kill scenarios)."""
        return support.spawn(
            [sys.executable, "-B", "-m", "tests.e2e.entries", "scraper", str(self.spec_path), "--", *argv],
            env=self.env if env is None else env,
        )

    def close(self) -> None:
        self.provider.close()
