"""Pure DOM-ownership extraction for Motley Fool transcript pages.

One BeautifulSoup/DOM observation per call, original order, original language.
Every text run is owned by its nearest block-level container (any standard
block structure: headings at every level, paragraphs, list items, container
div/section/article, table cells, quotes, definition and preformatted blocks),
so an ancestor and its child never double-emit the same run and section
boundaries, speaker turns, or table content carried by non-``p`` containers
survive extraction. Filtering is node-scoped (non-content elements, hidden
content, evidenced ad/nav/sponsor containers); business text is never dropped
for merely mentioning advertising words. Input cut off inside an unfinished
tag fails closed with ``ExtractionError`` instead of parsing to a seemingly
complete transcript.

The frozen legacy semantics (``motley-fool-main-text/1``) are kept as a
reference projection over the same parsed DOM: when the new output is
byte-identical to it the result reports the legacy version, otherwise the
honest new version ``motley-fool-main-text/2``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

from bs4 import BeautifulSoup
from bs4.element import (
    CData,
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    ProcessingInstruction,
    Tag,
)

from ..storage import legacy_projection_comparison

EXTRACTION_VERSION_LEGACY = "motley-fool-main-text/1"
EXTRACTION_VERSION = "motley-fool-main-text/2"
MIN_CONTENT_CHARS = 200
# ET-G05: a short but non-empty body is a valid transcript update; below this
# threshold the result carries ``short_transcript_warning`` instead of failing.
DIAG_SHORT_BODY = "short_transcript_warning"
# ET-G05 fallback chain when ``<main>`` is absent:
# ``<main>`` → ``<article>`` → largest readable body region.
DIAG_FALLBACK_ARTICLE = "extraction_fallback_article"
DIAG_FALLBACK_LARGEST_BLOCK = "extraction_fallback_largest_block"
# Frozen ``motley-fool-main-text/1`` per-paragraph rule: the legacy
# projection drops a block whose collapsed text is shorter than 5 chars.
LEGACY_MIN_PARAGRAPH_CHARS = 5

# Legacy v1 reference only: coarse whole-text drops. Never used to filter v2.
SKIP_TEXT = (
    "motley fool stock advisor",
    "click here to learn more",
    "advertisement",
    "get access now",
    "join the motley fool",
    "need a quote from a motley fool analyst",
    "image source:",
)

_BLOCK_TAGS = frozenset({"p", "h2", "h3", "li"})

# Frozen ``motley-fool-main-text/1`` block contract: the legacy projection and
# the compatibility decision are defined over exactly these tags and must
# never grow — ``legacy_projection_matches`` is called with this set below.
#
# v2 ownership: every standard block-level container owns its direct text
# runs, so Q&A/section markers on heading levels beyond h2/h3, speaker turns
# in container divs/sections, and table/list/quote content keep their text and
# boundaries instead of being silently discarded. Extraction-internal only;
# the frozen legacy contract above stays the compatibility baseline.
_V2_OWNERS = _BLOCK_TAGS | frozenset({
    "h1", "h4", "h5", "h6",
    "div", "section", "article", "blockquote", "figure", "details",
    "address", "hgroup", "center", "pre",
    "ul", "ol", "dl", "dt", "dd",
    "table", "caption", "td", "th",
})

# A page cut off inside an unfinished tag would parse with the incomplete tail
# silently discarded and return a seemingly complete transcript; fail closed
# instead. Only markup-looking tails (``<letter``, ``</``, ``<!``, ``<?``)
# count, so a lone ``<`` in trailing text stays a text character.
_MARKUP_PREFIX_RE = re.compile(r"<[a-zA-Z/?!]")

# Recognize sign-in copy only inside an observed credential form component.
# A business paragraph that mentions subscriptions or login is ordinary text.
_CREDENTIAL_PROMPT_RE = re.compile(
    r"^(?:this (?:article|content|material) is unavailable[.!]\s*)?"
    r"(?:(?:please|you must)\s+)?"
    r"(?:(?:log|sign)[ -]?in(?=$|[.!?]|\s+(?:to|before|with|for|and|below)\b)"
    r"|visit (?:your )?account\b|access your account\b)",
    re.IGNORECASE,
)

_NON_CONTENT_TAGS = frozenset({
    "head", "script", "style", "noscript", "template", "svg", "iframe", "object",
    "embed", "form", "button", "input", "select", "textarea",
    "nav", "aside", "footer", "figcaption",
})

# Ambiguous business words in metadata are not enough to delete content.
# Recognize a declared UI/ad node or an adjacent ad/UI structural marker,
# never an arbitrary token from e.g. subscription-revenue/data-adoption-rate.
_EXPLICIT_UI_MARKERS = frozenset({
    "ad", "ads", "advert", "advertisement", "advertorial", "adslot",
    "adsbygoogle", "paywall", "interstitial", "outbrain", "taboola",
    "breadcrumb", "navbar", "navigation", "sidebar", "popup", "modal",
    "pagination", "comments", "disqus",
})
_PROMOTION_MARKERS = frozenset({
    "ad", "ads", "advert", "advertisement", "advertising", "advertorial",
    "sponsor", "sponsored", "sponsorship", "newsletter", "subscribe",
    "subscription", "cookie", "cookies", "consent", "comments",
})
_UI_STRUCTURES = frozenset({
    "container", "wrapper", "slot", "unit", "banner", "block", "widget",
    "popup", "overlay", "signup", "prompt", "consent", "notice", "form",
    "paywall", "panel", "menu", "navigation", "nav",
})
_AD_ATTRIBUTES = frozenset({
    "data-ad", "data-ad-slot", "data-ad-unit", "data-ad-container",
    "data-ad-client", "data-ad-format", "data-advertisement",
})
_FALSE_MARKERS = frozenset({"false", "0", "off", "none"})

_ROLE_TOKENS = frozenset({
    "navigation", "banner", "contentinfo", "complementary", "menu",
    "menubar", "tablist", "search",
})

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;|\s)(?:display\s*:\s*none|visibility\s*:\s*hidden)(?:\s|;|$)",
    re.IGNORECASE,
)
_SKIPPED_STRING_TYPES = (Comment, CData, Doctype, Declaration, ProcessingInstruction)

DIAG_KEPT_SHORT = "kept_short_text"
DIAG_KEPT_SKIP = "kept_skip_text"
DIAG_NESTED_SUPPRESSED = "suppressed_nested_duplicate"
DIAG_DROPPED_CONTAINER = "dropped_node_scope"


class ExtractionError(Exception):
    """Typed extraction failure; the API port maps it to its error contract."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ExtractionResult:
    title: str
    body: str
    extraction_version: str
    diagnostics: tuple[str, ...]


def _metadata_marks_ui(tag: Tag) -> bool:
    for attr in ("class", "id", "data-testid", "data-type"):
        raw_values = tag.get(attr)
        values: tuple[object, ...] = tuple(raw_values) if isinstance(raw_values, list) else (raw_values,)
        for value in values:
            if not isinstance(value, str):
                continue
            normalized = value.strip().lower()
            if normalized in _EXPLICIT_UI_MARKERS:
                return True
            tokens = [token for token in _TOKEN_SPLIT_RE.split(normalized) if token]
            if any(left in _PROMOTION_MARKERS and right in _UI_STRUCTURES
                   for left, right in zip(tokens, tokens[1:])):
                return True
    for attr in _AD_ATTRIBUTES:
        if tag.has_attr(attr) and str(tag.get(attr, "")).strip().lower() not in _FALSE_MARKERS:
            return True
    return False


def _is_hidden(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    aria_hidden = tag.get("aria-hidden")
    if isinstance(aria_hidden, str) and aria_hidden.strip().lower() == "true":
        return True
    style = tag.get("style")
    return isinstance(style, str) and _HIDDEN_STYLE_RE.search(style) is not None


def _is_droppable(tag: Tag) -> bool:
    if tag.name in _NON_CONTENT_TAGS or _is_hidden(tag):
        return True
    role = tag.get("role")
    if isinstance(role, str) and set(role.lower().split()) & _ROLE_TOKENS:
        return True
    return _metadata_marks_ui(tag)


class _DocumentVisibility:
    def __init__(self) -> None:
        self._drops: dict[int, bool] = {}
        self._exposed: dict[int, bool] = {}

    def drops(self, tag: Tag) -> bool:
        if not tag.attrs and tag.name not in _NON_CONTENT_TAGS:
            return False
        token = id(tag)
        if token not in self._drops:
            self._drops[token] = _is_droppable(tag)
        return self._drops[token]

    def exposed(self, tag: Tag) -> bool:
        missing = []
        current: Tag | None = tag
        exposed = True
        while isinstance(current, Tag):
            token = id(current)
            if token in self._exposed:
                exposed = self._exposed[token]
                break
            missing.append(token)
            if self.drops(current):
                exposed = False
                break
            current = current.parent
        self._exposed.update(dict.fromkeys(missing, exposed))
        return exposed


def _readable_roots(
    soup: BeautifulSoup, visibility: _DocumentVisibility, title_ancestors: set[int],
) -> list[tuple[Tag, str | None]]:
    roots: list[tuple[Tag, str | None]] = []
    for name, diagnostic in (("main", None), ("article", DIAG_FALLBACK_ARTICLE)):
        candidates = [tag for tag in soup.find_all(name) if visibility.exposed(tag)]
        if name == "article":
            candidates.sort(key=lambda tag: id(tag) not in title_ancestors)
        roots.extend((tag, diagnostic) for tag in candidates)
    if not roots:
        # The whole body is the maximum exposed fallback. One projection
        # keeps sibling runs and avoids ranking overlapping raw subtrees.
        roots.append((soup.body or soup, DIAG_FALLBACK_LARGEST_BLOCK))
    return roots


def _credential_copy(soup: BeautifulSoup, visibility: _DocumentVisibility) -> set[int]:
    excluded: set[int] = set()
    forms: dict[int, Tag] = {}
    for field in soup.find_all("input"):
        kind = field.get("type")
        if not isinstance(kind, str) or kind.casefold() != "password" or _is_hidden(field):
            continue
        for parent in field.parents:
            if _is_hidden(parent):
                break
            if parent.name == "form":
                forms[id(parent)] = parent
                break
    for form in forms.values():
        panel = form.parent
        if not isinstance(panel, Tag) or not visibility.exposed(panel):
            continue
        linked = set()
        for name in ("aria-labelledby", "aria-describedby"):
            value = form.get(name)
            if isinstance(value, str):
                linked.update(value.split())
        for child in panel.children:
            if not isinstance(child, Tag) or child is form:
                continue
            if isinstance(child.get("id"), str) and child.get("id") in linked:
                excluded.add(id(child))
            elif child.name in {"p", "h1", "h2", "h3", "label"}:
                text = " ".join(child.stripped_strings)
                if _CREDENTIAL_PROMPT_RE.match(text):
                    excluded.add(id(child))
    return excluded


def _collect_runs(
    node: Tag,
    owner: Tag | None,
    dropped: bool,
    runs: list[tuple[int, Tag, str]],
    state: dict[str, bool],
    visibility: _DocumentVisibility,
    excluded: set[int] | None = None,
) -> None:
    # Iterator frames use O(depth) storage and never recurse on the Python
    # call stack. Dropped subtrees are pruned rather than repeatedly visited.
    stack = [(iter(node.children), owner, dropped)]
    while stack:
        children, current_owner, current_dropped = stack[-1]
        try:
            child = next(children)
        except StopIteration:
            stack.pop()
            continue
        if isinstance(child, _SKIPPED_STRING_TYPES):
            continue
        if isinstance(child, NavigableString):
            if current_dropped or current_owner is None:
                continue
            piece = str(child)
            if piece:
                runs.append((id(current_owner), current_owner, piece))
        elif isinstance(child, Tag):
            if current_dropped or (excluded and id(child) in excluded) or visibility.drops(child):
                if child.name in _V2_OWNERS or child.find(list(_BLOCK_TAGS)) is not None:
                    state[DIAG_DROPPED_CONTAINER] = True
                continue
            if child.name == "br":
                if current_owner is not None:
                    runs.append((id(current_owner), current_owner, "\n"))
                continue
            child_owner = current_owner
            if child.name in _V2_OWNERS:
                child_owner = child
                if current_owner is not None and current_owner.name in _V2_OWNERS:
                    state[DIAG_NESTED_SUPPRESSED] = True
            stack.append((iter(child.children), child_owner, False))


def _paragraphs(runs: list[tuple[int, Tag, str]]) -> list[str]:
    paragraphs: list[str] = []
    run_ids: list[int] = []
    run_pieces: list[str] = []
    for run_id, _tag, piece in runs:
        if run_ids and run_id != run_ids[-1]:
            paragraphs.append("".join(run_pieces))
            run_pieces = []
        run_ids.append(run_id)
        run_pieces.append(piece)
    if run_pieces:
        paragraphs.append("".join(run_pieces))
    return [" ".join(text.split()) for text in paragraphs if text.split()]


def _legacy_v1_reference(soup: BeautifulSoup) -> tuple[str, str] | None:
    """Frozen v1 projection over the same DOM; ``None`` when v1 would fail."""
    title_node = soup.find("h1")
    title = title_node.get_text(" ", strip=True) if title_node else ""
    main = soup.find("main")
    if main is None:
        return None
    paragraphs: list[str] = []
    for node in main.find_all(["p", "h2", "h3", "li"]):
        text = " ".join(node.get_text(" ", strip=True).split())
        lowered = text.casefold()
        if len(text) < 5 or any(skip in lowered for skip in SKIP_TEXT):
            continue
        paragraphs.append(text)
    body = "\n\n".join(paragraphs).strip()
    if not title or len(body) < MIN_CONTENT_CHARS:
        return None
    return title, body


def _ends_in_unfinished_markup(page: bytes) -> bool:
    # Use the standard tokenizer's pending input before close() repairs EOF.
    # It understands quotes/comments/raw-text, unlike splitting at the last >.
    # This builds no DOM and retains no second text projection; the actual
    # BeautifulSoup DOM is still built once below. Latin-1 preserves every
    # byte for the ASCII markup grammar without guessing document encoding.
    tokenizer = HTMLParser(convert_charrefs=False)
    try:
        tokenizer.feed(page.decode("latin-1"))
    except AssertionError:
        # Unknown declaration syntax is not evidence of truncation. Leave
        # malformed-but-complete markup to the existing tolerant DOM parser.
        return False
    return _MARKUP_PREFIX_RE.match(tokenizer.rawdata.lstrip()) is not None


def extract(page: bytes) -> ExtractionResult:
    if _ends_in_unfinished_markup(page):
        raise ExtractionError("truncated_markup")
    soup = BeautifulSoup(page, "html.parser")
    visibility = _DocumentVisibility()
    chrome = _credential_copy(soup, visibility)
    headings: list[tuple[Tag, str]] = []
    region_titles: dict[int, str] = {}
    for heading in soup.find_all("h1"):
        if id(heading) in chrome or not visibility.exposed(heading):
            continue
        runs: list[tuple[int, Tag, str]] = []
        _collect_runs(heading, heading, False, runs, {}, visibility, chrome)
        value = " ".join(_paragraphs(runs))
        if value:
            headings.append((heading, value))
            for parent in heading.parents:
                if parent.name in {"main", "article"}:
                    region_titles.setdefault(id(parent), value)
    if not headings:
        raise ExtractionError("missing_title")

    # A scoped article may supply its own title, while a document title
    # outside the main region still applies to that region's body headings.
    first_heading, document_title = headings[0]
    title_by_owner = {id(heading): value for heading, value in headings}
    layout_header = first_heading.find_parent("header")
    for region, fallback_diagnostic in _readable_roots(soup, visibility, set(region_titles)):
        runs = []
        state: dict[str, bool] = {}
        _collect_runs(region, region, not visibility.exposed(region), runs, state, visibility, chrome)
        leading_owner = next((token for token, _, text in runs if text.strip()), None)
        title = document_title
        # A title at the beginning of a semantic article or main can
        # displace a site header. A standalone document heading still
        # owns the title over a distinct speaker heading inside main.
        if (fallback_diagnostic == DIAG_FALLBACK_ARTICLE
                or region.name == "main" and layout_header is not None):
            if leading_owner is not None:
                title = title_by_owner.get(leading_owner, title)
        title_ids = {token for token, value in title_by_owner.items() if value == title}
        paragraphs = _paragraphs([run for run in runs if run[0] not in title_ids])
        body = "\n\n".join(paragraphs).strip()
        if body:
            break
    else:
        raise ExtractionError("empty_body")

    diagnostics: list[str] = []
    if fallback_diagnostic is not None:
        state[fallback_diagnostic] = True
    if len(body) < MIN_CONTENT_CHARS:
        state[DIAG_SHORT_BODY] = True
    for text in paragraphs:
        if len(text) < 5:
            state[DIAG_KEPT_SHORT] = True
        lowered = text.casefold()
        if any(skip in lowered for skip in SKIP_TEXT):
            state[DIAG_KEPT_SKIP] = True
    diagnostics.extend(sorted(key for key, present in state.items() if present))

    legacy_equal = legacy_projection_comparison.legacy_projection_matches(
        soup,
        title,
        body,
        block_tags=_BLOCK_TAGS,
        skip_text=SKIP_TEXT,
        min_paragraph_chars=LEGACY_MIN_PARAGRAPH_CHARS,
        min_content_chars=MIN_CONTENT_CHARS,
    )
    version = (
        EXTRACTION_VERSION_LEGACY if legacy_equal else EXTRACTION_VERSION
    )
    return ExtractionResult(
        title=title,
        body=body,
        extraction_version=version,
        diagnostics=tuple(diagnostics),
    )
