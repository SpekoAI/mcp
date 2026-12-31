"""Runtime loader for the bundled Speko docs.

The `_docs/` directory is populated at build time by
`scripts/sync_docs.py` — at runtime we only read from the wheel via
`importlib.resources`. Never fall back to reading sibling-package
directories directly; that path works in editable dev installs but
fails silently in the deployed wheel.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib.resources import files
from typing import Literal, TypedDict

Status = Literal["stable", "alpha", "scaffold", "internal", "platform"]
Kind = Literal["readme", "llms", "roadmap", "platform", "quickstart", "guide", "site"]


class DocEntry(TypedDict):
    """One row of the manifest. Mirrors `scripts/sync_docs.SourceDoc`
    plus the derived `title` and `summary`."""

    slug: str
    source: str
    package_name: str
    npm_or_pypi: str | None
    status: Status
    kind: Kind
    title: str
    summary: str
    # Speko's own prices or plans (speko.com/pricing, the site index).
    pricing: bool


class DocsNotBuiltError(RuntimeError):
    """Raised when `_docs/manifest.json` is missing at runtime.

    In a wheel install this can't happen (the file is bundled). In an
    editable dev install it means `scripts/sync_docs.py` hasn't been run
    yet; the conftest regenerates on demand, but production code paths
    shouldn't depend on that.
    """


_DOCS_PACKAGE = "spekoai_mcp._docs"


@lru_cache(maxsize=1)
def load_manifest() -> list[DocEntry]:
    try:
        manifest_res = files(_DOCS_PACKAGE) / "manifest.json"
        raw = manifest_res.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError) as exc:
        raise DocsNotBuiltError(
            "spekoai_mcp/_docs/manifest.json is missing. Run "
            "`python scripts/sync_docs.py` before building or running tests."
        ) from exc
    return json.loads(raw)


CHANGELOG_SLUG = "changelog"

# Not bundled: `changelog.read_changelog` fetches the text when it is read.
# This entry puts it in the index, and `_CHANGELOG_BODY` is what search matches.
_CHANGELOG_ENTRY: DocEntry = {
    "slug": CHANGELOG_SLUG,
    "source": "https://speko.com/changelog",
    "package_name": "speko.com",
    "npm_or_pypi": None,
    "status": "stable",
    "kind": "site",
    "title": "Speko changelog: what is new",
    "summary": "Recent releases, newest first: new models, API features and fixes. Read live.",
    "pricing": False,
}
_CHANGELOG_BODY = (
    "# Speko changelog: what is new\n\n"
    "What's new in Speko: release notes and latest updates, newest first. "
    'Read them with docs.get("changelog").\n'
)


def visible_manifest() -> list[DocEntry]:
    """The docs this deployment serves. A surface that names no price
    (`payment.hides_pricing`: OpenAI's plugin guidelines 1.3 and 5.1) gets no
    pricing doc: not in the index, not in search, not by slug."""
    from spekoai_mcp.payment import hides_pricing

    manifest = [*load_manifest(), _CHANGELOG_ENTRY]
    if hides_pricing():
        return [entry for entry in manifest if not entry.get("pricing", False)]
    return manifest


def all_slugs() -> list[str]:
    return [entry["slug"] for entry in visible_manifest()]


def get_entry(slug: str) -> DocEntry:
    for entry in visible_manifest():
        if entry["slug"] == slug:
            return entry
    raise KeyError(f"unknown doc slug: {slug!r}")


# Sentences that state Speko's own plan prices, compare Speko's plans, or give
# a Speko price promotion. A surface that names no price (OpenAI's plugin
# guidelines 1.3 and 5.1: no pricing, no promotions, no subscription plans)
# reads every doc without them: "plus your plan's markup: 10% on pay as you
# go and Starter, 7% on Pro", "Starter includes 1 number, Pro 3 and Scale 5",
# or "Airy's launch rate on Speko through 2026-12-25". The rules match Speko's
# plan wording, not a vendor's: "the vendor's Starter tier" or "on Pro, the
# cheapest paid plan" describe a vendor's own plans and stay. Whole docs about
# plans are flagged `pricing` and hidden instead.
_PRICE_RE = re.compile(r"\$\d|\d%|\d ?¢")
_SPEKO_PLAN_RE = re.compile(
    r"\b[Pp]ay as you go\b"
    r"|\bStarter includes\b"
    r"|\bplan'?s? (?:Router )?markup\b"
    r"|\bmarkup\b[^.;|]*\b(?:Starter|Pro|Scale)\b"
    r"|\bon (?:Starter|Pro|Scale)\b(?![^.;|]*\b(?:tier|cheapest paid plan)\b)"
)
_PLAN_TIER_RE = re.compile(r"\b(Starter|Pro|Scale|[Pp]ay as you go)\b")
_VENDOR_PLAN_RE = re.compile(r"(?i)\btier\b|\bvendor\b")
_SPEKO_PROMO_RE = re.compile(r"(?i)\blaunch (?:rate|price)s? on Speko\b|\bon Speko through\b")
_SENTENCE_BREAK_RE = re.compile(r"(?<=[.;])\s+")
# A benchmark board's caveat line: `- **Provider Model** — Column: note; ...`.
_CAVEAT_RE = re.compile(r"^- \*\*(.+?)\*\* — (.*)$")
_TABLE_RULE_RE = re.compile(r"^\|(?:\s*:?-+:?\s*\|)+\s*$")


def _restricted(text: str) -> bool:
    """A Speko plan price, a comparison of Speko plans, or a Speko promotion."""
    if _SPEKO_PROMO_RE.search(text):
        return True
    if _SPEKO_PLAN_RE.search(text) and _PRICE_RE.search(text):
        return True
    tiers = {match.lower() for match in _PLAN_TIER_RE.findall(text)}
    return len(tiers) >= 2 and not _VENDOR_PLAN_RE.search(text)


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def without_plan_prices(body: str) -> str:
    """`body` without the table rows and sentences that give a Speko plan
    price, compare Speko plans, or give a Speko price promotion.

    A board caveat sentence that is dropped also clears the cell it explains
    ("Cost / 1M chars" of that model) to "—", so no price is left without
    its caveat. Every other line stays as it is."""
    source = body.splitlines(keepends=True)

    # Pass 1: the (model, column) cells whose caveat is dropped. A caveat runs
    # from its `- **Model** —` line to the next bullet, heading or blank line.
    cleared: set[tuple[str, str]] = set()
    model: str | None = None
    for line in source:
        text = line.rstrip("\n")
        caveat = _CAVEAT_RE.match(text)
        if caveat:
            model, text = caveat.group(1), caveat.group(2)
        elif not text.strip() or text.startswith(("- ", "#", "|")):
            model = None
        if model is None:
            continue
        for part in _SENTENCE_BREAK_RE.split(text):
            if _restricted(part) and ": " in part:
                cleared.add((model, part.split(": ", 1)[0].strip()))

    lines: list[str] = []
    header: list[str] = []
    for i, line in enumerate(source):
        if line.lstrip().startswith("|"):
            nxt = source[i + 1] if i + 1 < len(source) else ""
            if _TABLE_RULE_RE.match(nxt.strip()):
                header = _cells(line)
            elif cleared and header and not _TABLE_RULE_RE.match(line.strip()):
                cells = _cells(line)
                for model, column in cleared:
                    if model in cells and column in header and len(cells) == len(header):
                        cells[header.index(column)] = "—"
                line = "| " + " | ".join(cells) + " |\n" if cells != _cells(line) else line
            if _restricted(line):
                continue
            lines.append(line)
            continue
        header = []
        # A summary line that quotes a cleared cell ("- **Cost / 1M chars**:
        # Airy TTS ($1.00)") goes with it.
        if any(model in line and f"**{column}**" in line for model, column in cleared):
            continue
        if not _restricted(line):
            lines.append(line)
            continue
        kept = [
            part for part in _SENTENCE_BREAK_RE.split(line.rstrip("\n")) if not _restricted(part)
        ]
        if kept:
            lines.append(" ".join(kept) + ("\n" if line.endswith("\n") else ""))
    return "".join(lines)


@lru_cache(maxsize=128)
def _body(slug: str, hide_prices: bool) -> str:
    """A bundled doc's text. Cached: the bundle does not change while the
    process runs, and docs.search reads every doc on each query."""
    if slug == CHANGELOG_SLUG:
        return _CHANGELOG_BODY
    body = (files(_DOCS_PACKAGE) / f"{slug}.md").read_text(encoding="utf-8")
    return without_plan_prices(body) if hide_prices else body


def read_doc(slug: str) -> str:
    """Return the markdown body for `slug`. Raises `KeyError` if unknown.

    On a surface that names no price, the body comes without Speko's plan
    prices and price promotions (`without_plan_prices`)."""
    from spekoai_mcp.payment import hides_pricing

    entry = get_entry(slug)  # raises KeyError if slug is bogus
    return _body(entry["slug"], hides_pricing())


def format_index() -> str:
    """Render the manifest as a markdown index for `spekoai://docs/index`."""
    manifest = visible_manifest()
    by_kind: dict[Kind, list[DocEntry]] = {
        "readme": [],
        "llms": [],
        "roadmap": [],
        "platform": [],
        "quickstart": [],
        "guide": [],
        "site": [],
    }
    for entry in manifest:
        by_kind[entry["kind"]].append(entry)

    sections = [
        ("## Hosted LLM docs", "llms"),
        ("## speko.com pages", "site"),
        ("## READMEs (prose walkthroughs)", "readme"),
        ("## Platform", "platform"),
        ("## Quickstart example", "quickstart"),
        ("## Migration guides", "guide"),
        ("## Roadmaps (deferred work)", "roadmap"),
    ]
    lines: list[str] = [
        "# Speko documentation index",
        "",
        (
            "Every URI below resolves via "
            "`resources/read` on this MCP server. Prefer "
            "`spekoai://docs/llms-full` first for current SDK, API, and "
            "guide details generated from docs.speko.dev. "
            "`spekoai://docs/llms` is the compact index; READMEs are "
            "package-level prose walkthroughs. The speko.com pages are copies "
            "taken when this server was built, except the changelog, which is "
            "read live; each names its live URL and each benchmark row its "
            "measurement date."
        ),
        "",
    ]
    for heading, kind_key in sections:
        entries = by_kind.get(kind_key, [])  # type: ignore[arg-type]
        if not entries:
            continue
        lines.append(heading)
        lines.append("")
        for entry in entries:
            uri = f"spekoai://docs/{entry['slug']}"
            pkg = entry["package_name"]
            status = entry["status"]
            summary = entry["summary"] or ""
            if summary:
                lines.append(f"- `{uri}` — **{pkg}** ({status}) — {summary}")
            else:
                lines.append(f"- `{uri}` — **{pkg}** ({status})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
