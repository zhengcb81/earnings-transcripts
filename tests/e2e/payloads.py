"""Provider-shaped byte payloads served by the loopback provider.

The bodies imitate the public free source closely enough that the shipped
extraction, exact-period listing, original rendering and receipt binding all run
unmodified. Nothing here is imported by production code.
"""

from __future__ import annotations

from typing import Iterable

HOST = "https://www.fool.com"


def url_path(url: str) -> str:
    """The provider path (no host) of an absolute provider URL, verbatim.

    ``pathlib`` normalises a trailing slash away, and the shipped routing is
    exact, so this returns the raw path text.
    """
    remainder = url.split("www.fool.com", 1)[1]
    return remainder if remainder.startswith("/") else "/" + remainder


def quote_path(ticker: str, exchange: str = "nyse") -> str:
    """The exact listing path the shipped provider addresses."""
    return f"/quote/{exchange}/{ticker.lower()}/"


def transcript_path(
    ticker: str, year: int, quarter: int, *, month: int = 1, day: int = 15
) -> str:
    """A dated call-transcript path whose slug carries the exact fiscal period."""
    slug = f"{ticker.lower()}-q{quarter}-{year}-earnings-transcript"
    return f"/earnings/call-transcripts/{year}/{month:02d}/{day:02d}/{slug}/"


def transcript_url(
    ticker: str, year: int, quarter: int, *, month: int = 1, day: int = 15
) -> str:
    return HOST + transcript_path(ticker, year, quarter, month=month, day=day)


def listing_body(urls: Iterable[str]) -> bytes:
    """A listing page carrying exactly the given transcript links."""
    items = tuple(urls)
    anchors = "".join(f'<a href="{url}">earnings call transcript</a>' for url in items)
    return (
        "<html><head><title>Quote</title></head><body>"
        f"<div class='quote'><h1>{len(items)}</h1></div>{anchors}"
        "</body></html>"
    ).encode("utf-8")


def _paragraphs(ticker: str, label: str) -> str:
    return (
        f"<p>Operator: Welcome to the {ticker} {label} earnings conference call. "
        "All participants are in a listen-only mode for the prepared remarks.</p>"
        f"<p>Chief Executive Officer: Thank you. {ticker} delivered revenue of $4.27 billion, "
        "up 18% year over year, with operating income of $912 million and diluted earnings "
        "per share of $1.44. Gross margin expanded 210 basis points on a constant currency "
        "basis while free cash flow reached $1.31 billion for the quarter.</p>"
        "<p>Chief Financial Officer: Guidance for the next quarter assumes revenue between "
        "$4.40 billion and $4.55 billion. We expect gross margin of approximately 58% and "
        "operating margin in the low twenties, with capital expenditures of roughly 6% of "
        "revenue as we expand capacity in the overseas region.</p>"
        f"<p>Question-and-Answer Session: Our first question concerns {ticker} customer "
        "demand, backlog conversion and the timing of the commercial rollout across the "
        "enterprise segment. Management described customer qualification, capacity expansion "
        "and the overseas launch schedule in detail, and reiterated the full-year guidance.</p>"
    )


def transcript_body(ticker: str, year: int, quarter: int) -> bytes:
    """A complete call transcript page the shipped extractor accepts as normal."""
    label = f"Q{quarter} {year}"
    return (
        "<html><head><title>"
        f"{ticker} ({ticker}) {label} Earnings Call Transcript</title></head><body>"
        f"<h1>{ticker} ({ticker}) {label} Earnings Call Transcript</h1>"
        "<div class='article-body'>"
        f"{_paragraphs(ticker, label)}"
        "</div></body></html>"
    ).encode("utf-8")
