"""D1 — main chain, exact-period protocol, immutable originals, reuse, real reader.

The whole dimension runs through real operating-system processes:

1. a real ``scraper`` subprocess (shipped ``scraper_cli.run_scraper``) composes a
   real retrieval worker subprocess whose HTTP destination is a real
   ``127.0.0.1:0`` ``ThreadingHTTPServer`` (the loopback provider);
2. the located original is stored as the untranslated English text with its
   ``et-local-text-receipt/1`` sidecar and the batch ``run_manifest.json``;
3. a second identical run must reuse the stored original: zero new body
   downloads, zero new output bytes, byte-identical originals;
4. a real ``reader`` HTTP subprocess must serve ``GET /`` and the detail
   endpoint ``GET /api/data`` with the stored company and period.

The only request the second run still makes is the documented exact-period
listing (one ``/quote/`` GET); it issues no candidate body request and writes
no new bytes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tests.e2e import support
from tests.e2e.payloads import quote_path, transcript_path, transcript_url
from tests.e2e.world import World

TICKER = "ACME"
YEAR, QUARTER = 2026, 1


def test_d1_main_chain_registers_immutable_original_then_reuses_it(world: World) -> None:
    url = transcript_url(TICKER, YEAR, QUARTER)
    world.serve_transcripts(TICKER, [(YEAR, QUARTER)])

    first = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}")
    assert first.returncode == 0, first.stdout + first.stderr

    stored = world.original(TICKER, YEAR, QUARTER)
    sidecar = world.receipt(TICKER, YEAR, QUARTER)
    assert stored.is_file(), (
        "no original stored; files="
        f"{sorted(str(p.relative_to(world.transcripts)) for p in world.transcripts.rglob('*'))}\n"
        f"stdout={first.stdout}\nstderr={first.stderr}\nrequests={world.provider.requests}"
    )
    assert sidecar.is_file(), "no et-local-text-receipt/1 sidecar stored"
    assert world.manifest.is_file(), "no run_manifest.json registration"

    # ── the stored artifact is the untranslated English call text ───────
    raw = stored.read_bytes()
    text = raw.decode("utf-8")
    header, separator, body = text.partition("\n\n")
    assert separator, "the stored original has no header/body separator"
    assert body, "the stored original has no body after its header"
    assert "Chief Executive Officer" in body
    assert "revenue of $4.27 billion" in body
    assert not any("\u4e00" <= char <= "\u9fff" for char in body), (
        "the stored body must stay in the original language (no translation)"
    )
    assert f"Ticker: {TICKER}" in header
    assert f"Quarter: Q{QUARTER} {YEAR}" in header
    assert f"URL: {url}" in header
    assert "Source: motley_fool" in header

    # ── the receipt binds those exact bytes to the exact period ─────────
    receipt = json.loads(sidecar.read_text(encoding="utf-8"))
    assert receipt["schema"] == "et-local-text-receipt/1"
    assert receipt["kind"] == "download"
    assert receipt["ticker"] == TICKER
    assert (receipt["fiscal_year"], receipt["fiscal_quarter"]) == (YEAR, QUARTER)
    assert receipt["fiscal_period"] == f"{YEAR}-Q{QUARTER}"
    assert receipt["source_url"] == url
    assert receipt["provider"] == "motley_fool"
    body_bytes = body.encode("utf-8")
    assert receipt["body_bytes"] == len(body_bytes)
    assert receipt["body_sha256"] == hashlib.sha256(body_bytes).hexdigest()
    assert receipt["file_bytes"] == len(raw)
    assert receipt["file_sha256"] == hashlib.sha256(raw).hexdigest()

    # ── the batch manifest registers the completed document ────────────
    manifest = world.manifest_document()
    assert manifest["manifest_version"] == "et-batch-manifest/1"
    assert manifest["periods"] == [f"{YEAR}-Q{QUARTER}"]
    entries = manifest["entries"]
    assert len(entries) == 1, manifest
    entry = entries[0]
    assert entry["status"] == "fetched"
    assert entry["ticker"] == TICKER
    assert entry["fiscal_period"] == f"{YEAR}-Q{QUARTER}"
    assert Path(entry["file"]) == stored
    assert entry["canonical_content_sha256"] == receipt["body_sha256"]
    assert entry["content_bytes"] == receipt["body_bytes"]

    # ── exactly the listing plus the one candidate body crossed the wire ─
    assert world.provider.requests == [quote_path(TICKER), transcript_path(TICKER, YEAR, QUARTER)]

    before_bytes = stored.read_bytes()
    before_receipt = sidecar.read_bytes()
    world.provider.reset_requests()

    # ── second run: reuse with zero new downloads and zero new bytes ────
    second = world.retrieval("--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}")
    assert second.returncode == 0, second.stdout + second.stderr
    assert world.provider.count(transcript_path(TICKER, YEAR, QUARTER)) == 0, (
        f"a reused original was downloaded again: {world.provider.requests}"
    )
    assert world.provider.requests == [quote_path(TICKER)], world.provider.requests
    assert stored.read_bytes() == before_bytes
    assert sidecar.read_bytes() == before_receipt
    assert "reused" in second.stdout, second.stdout
    second_manifest = world.manifest_document()
    assert second_manifest["entries"][0]["status"] == "reused"
    assert second_manifest["budget"]["output_bytes_used"] == 0

    # ── a real reader process serves the stored catalog over HTTP ───────
    with support.reader_process(world.env) as reader:
        status, index, content_type = support.http_get(reader.base_url + "/")
        assert status == 200, (status, index[:400])
        assert "text/html" in content_type
        assert index, "reader returned an empty index document"

        status, payload, content_type = support.http_get(reader.base_url + "/api/data")
        assert status == 200, (status, payload[:400])
        assert "application/json" in content_type
        catalog = json.loads(payload.decode("utf-8"))
        assert isinstance(catalog, dict), catalog
        serialized = json.dumps(catalog, ensure_ascii=False)
        assert TICKER in serialized, serialized[:800]
        assert f"Q{QUARTER}" in serialized and str(YEAR) in serialized, serialized[:800]

        # An unknown route is still a clean 404, never a crash.
        status, _body, _content_type = support.http_get(reader.base_url + "/does-not-exist")
        assert status == 404
