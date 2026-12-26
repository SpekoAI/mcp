#!/usr/bin/env python3
"""Copy public docs into this wheel's `_docs/` at build time.

The MCP server exposes Speko's public READMEs, hosted llms.txt exports,
and a handful of migration / quickstart files as MCP resources. At runtime
the server reads them via `importlib.resources` — meaning they must live
inside the package directory when the wheel is built. The source of truth
is either a sibling package doc (`packages/sdk/README.md`, …) or the
hosted docs export (`https://docs.speko.dev/llms-full.txt`), so we copy
or fetch them here as a pre-build step and write a `manifest.json` with
slug metadata.

Invocation:
    python packages/mcp-server/scripts/sync_docs.py [--repo-root PATH]

Idempotent: rewrites `_docs/*.md` + `_docs/manifest.json` every run. Safe
to call from Nx (via the `sync-docs` target), the Dockerfile, and pytest
conftest.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import ssl
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

Status = Literal["stable", "alpha", "scaffold", "internal", "platform"]
Kind = Literal["readme", "llms", "roadmap", "platform", "quickstart", "guide", "site"]


@dataclass(frozen=True)
class SourceDoc:
    slug: str
    source: str  # repo-root-relative path or https URL
    package_name: str  # human label, matches npm/PyPI name where applicable
    npm_or_pypi: str | None  # canonical install name; None for internal packages
    status: Status
    kind: Kind
    # Speko's own prices or plans. Hidden on surfaces that name no price
    # (`payment.NO_PRICING_PROFILES`: OpenAI's plugin guidelines 1.3 and 5.1).
    pricing: bool = False


# Bundle policy: ONLY public, user-facing docs for PUBLIC packages and
# docs.speko.dev llms exports.
#
# Excluded deliberately:
# - `@spekoai/core`, `@spekoai/providers` — `"private": true` internal
#   monorepo packages that external users don't need.
# - Root `CLAUDE.md` — describes `apps/*` and monorepo internals.
# - ROADMAP.md files — forward-looking product direction /
#   infra-engineering notes we don't want leaking publicly.
# - `apps/*/SKILLS.md` and `packages/*/SKILLS.md` — replaced by the
#   hosted llms.txt exports, which are generated from the public docs site
#   and are more useful to agents.
#
# Order here becomes the order in the generated `index` resource.
# Change with intent.
SOURCE_DOCS: list[SourceDoc] = [
    # --- Hosted docs exports ----------------------------------------------
    SourceDoc(
        "llms", "https://docs.speko.dev/llms.txt", "docs.speko.dev", None, "platform", "llms"
    ),
    SourceDoc(
        "llms-full",
        "https://docs.speko.dev/llms-full.txt",
        "docs.speko.dev",
        None,
        "platform",
        "llms",
    ),
    # --- READMEs -----------------------------------------------------------
    SourceDoc(
        "sdk-readme", "packages/sdk/README.md", "@spekoai/sdk", "@spekoai/sdk", "stable", "readme"
    ),
    SourceDoc(
        "client-readme",
        "packages/client/README.md",
        "@spekoai/client",
        "@spekoai/client",
        "alpha",
        "readme",
    ),
    SourceDoc(
        "sdk-python-readme",
        "packages/sdk-python/README.md",
        "spekoai (Python)",
        "spekoai",
        "alpha",
        "readme",
    ),
    SourceDoc(
        "adapter-livekit-readme",
        "packages/adapter-livekit/README.md",
        "@spekoai/adapter-livekit",
        "@spekoai/adapter-livekit",
        "stable",
        "readme",
    ),
    SourceDoc(
        "adapter-vapi-readme",
        "packages/adapter-vapi/README.md",
        "@spekoai/adapter-vapi",
        "@spekoai/adapter-vapi",
        "scaffold",
        "readme",
    ),
    SourceDoc(
        "adapter-retell-readme",
        "packages/adapter-retell/README.md",
        "@spekoai/adapter-retell",
        "@spekoai/adapter-retell",
        "scaffold",
        "readme",
    ),
    SourceDoc(
        "mcp-server-readme",
        "packages/mcp-server/README.md",
        "spekoai-mcp",
        "spekoai-mcp",
        "alpha",
        "readme",
    ),
    # --- Quickstart example ------------------------------------------------
    SourceDoc(
        "quickstart-node-readme",
        "packages/sdk/examples/quickstart-node/README.md",
        "quickstart-node",
        None,
        "platform",
        "quickstart",
    ),
    SourceDoc(
        "quickstart-node-index-ts",
        "packages/sdk/examples/quickstart-node/src/index.ts",
        "quickstart-node",
        None,
        "platform",
        "quickstart",
    ),
    # --- Migration guides --------------------------------------------------
    SourceDoc(
        "migration-livekit",
        "packages/mcp-server/docs/migrations/livekit.md",
        "migration guides",
        None,
        "platform",
        "guide",
    ),
    SourceDoc(
        "migration-pipecat",
        "packages/mcp-server/docs/migrations/pipecat.md",
        "migration guides",
        None,
        "platform",
        "guide",
    ),
    SourceDoc(
        "migration-retell",
        "packages/mcp-server/docs/migrations/retell.md",
        "migration guides",
        None,
        "platform",
        "guide",
    ),
    SourceDoc(
        "migration-vapi",
        "packages/mcp-server/docs/migrations/vapi.md",
        "migration guides",
        None,
        "platform",
        "guide",
    ),
]


# --- speko.com data ----------------------------------------------------------
#
# The public benchmark boards and the pricing page, so `docs.search` answers
# "which STT model has the lowest error rate" or "what does Speko cost" from
# the published numbers. Nothing is listed by hand: the board list is read
# from the benchmarks index and the pricing page from the site index, the
# same llms.txt files the answer engines read. A board added on speko.com is
# bundled on the next build.
SITE_ORIGIN = "https://speko.com"
SITE_INDEX_URL = f"{SITE_ORIGIN}/llms.txt"
BENCHMARKS_INDEX_URL = f"{SITE_ORIGIN}/benchmarks/llms.txt"
SITE_PACKAGE = "speko.com"

# A board line in the benchmarks index: `- [Title](https://speko.com/benchmarks/<id>): ...`.
_BOARD_LINK_RE = re.compile(
    r"^- \[[^\]]+\]\(" + re.escape(SITE_ORIGIN) + r"/benchmarks/([a-z0-9-]+)\)", re.M
)
# The pricing page's Markdown twin in the site index.
_PRICING_LINK_RE = re.compile(r"\(" + re.escape(SITE_ORIGIN) + r"(/pricing/index\.html\.md)\)")


def _boards_section(index: str) -> str:
    """The `## Boards` section of the benchmarks index: the single-board pages,
    not the multilingual hubs or model permalinks listed after it."""
    match = re.search(r"^## Boards\s*$(.*?)(?=^## |\Z)", index, re.M | re.S)
    return match.group(1) if match else ""


def site_sources(fetch: Callable[[str], str | None]) -> list[SourceDoc]:
    """The speko.com docs to bundle, discovered from the site's llms.txt files.

    `fetch` returns None for a 404. A page in the Boards section without a
    Markdown twin (the open-models page) is left out; every other failure
    raises.
    """
    site_index = fetch(SITE_INDEX_URL)
    benchmarks_index = fetch(BENCHMARKS_INDEX_URL)
    if site_index is None or benchmarks_index is None:
        raise RuntimeError(f"sync_docs: {SITE_INDEX_URL} or {BENCHMARKS_INDEX_URL} answered 404")
    candidates = dict.fromkeys(_BOARD_LINK_RE.findall(_boards_section(benchmarks_index)))
    boards = [
        board for board in candidates if fetch(f"{SITE_ORIGIN}/benchmarks/{board}.md") is not None
    ]
    pricing = _PRICING_LINK_RE.search(site_index)
    if not boards or pricing is None:
        # Fail loud, as a missing source file does: a format change on
        # speko.com would otherwise drop the boards from the bundle unseen.
        raise RuntimeError(
            "sync_docs: could not find the benchmark boards in "
            f"{BENCHMARKS_INDEX_URL} or the pricing page in {SITE_INDEX_URL}"
        )
    return [
        SourceDoc(
            "speko-site", SITE_INDEX_URL, SITE_PACKAGE, None, "platform", "site", pricing=True
        ),
        SourceDoc(
            "speko-pricing",
            f"{SITE_ORIGIN}{pricing.group(1)}",
            SITE_PACKAGE,
            None,
            "platform",
            "site",
            pricing=True,
        ),
        SourceDoc("speko-benchmarks", BENCHMARKS_INDEX_URL, SITE_PACKAGE, None, "platform", "site"),
        *(
            SourceDoc(
                f"benchmark-{board}",
                f"{SITE_ORIGIN}/benchmarks/{board}.md",
                SITE_PACKAGE,
                None,
                "platform",
                "site",
            )
            for board in boards
        ),
    ]


# --- Plan pages in the docs export ------------------------------------------
#
# Two docs.speko.ai pages exist to describe Speko's plans: the Router markup by
# plan, and which plans include a commercial license. OpenAI's plugin
# guidelines (5.1) bar a ChatGPT plugin from displaying subscription plans, so
# sync moves these pages out of `llms-full` into their own pricing doc, which
# `docs.visible_manifest` hides on ChatGPT. Pages that only say a feature needs
# a plan stay: 5.1 allows that.
PLAN_PAGE_PATHS = ("/relay/billing", "/audio-rights")
PLAN_DOC = SourceDoc(
    "llms-plans",
    "https://docs.speko.dev/llms-full.txt",
    "docs.speko.dev",
    None,
    "platform",
    "llms",
    pricing=True,
)
# A page in the export opens with `# Title (/path)`.
_EXPORT_PAGE_RE = re.compile(r"(?m)^(?=# .+ \(/[^)\s]+\)$)")
_EXPORT_PATH_RE = re.compile(r"\A# .+ \((/[^)\s]+)\)$", re.M)


def split_plan_pages(export: str) -> tuple[str, str]:
    """Split the docs export into (every other page, the plan pages)."""
    kept: list[str] = []
    plans: list[str] = []
    for page in _EXPORT_PAGE_RE.split(export):
        path = _EXPORT_PATH_RE.match(page)
        (plans if path and path.group(1) in PLAN_PAGE_PATHS else kept).append(page)
    if len(plans) != len(PLAN_PAGE_PATHS):
        # Fail loud: a moved or renamed page would otherwise stay in the
        # export that ChatGPT reads.
        raise RuntimeError(
            f"sync_docs: expected the plan pages {PLAN_PAGE_PATHS} in the docs export, "
            f"found {len(plans)}"
        )
    intro = (
        "# Speko plans in the docs\n\n"
        "The docs.speko.ai pages about Speko's plans: the Router markup by plan "
        "and the plans that include a commercial license.\n\n"
    )
    return "".join(kept), intro + "".join(plans)


# The docs index's first link line describes the whole docs site:
# `  - [Speko developer docs](https://docs.speko.ai/): Build, test and run ...`.
_DOCS_SITE_LINE_RE = re.compile(r"^\s*- \[([^\]]+)\]\(https://docs\.speko\.[a-z]+/?\): (.+)$", re.M)


def docs_export_title(index: str) -> tuple[str, str] | None:
    """Title and summary for `llms-full`, from the docs index. The export is
    every docs page joined, so its own first heading names one page only."""
    match = _DOCS_SITE_LINE_RE.search(index)
    if not match:
        return None
    return f"{match.group(1)}: full text of every page", match.group(2).strip()


_FRONT_MATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def _split_front_matter(body: str) -> tuple[str | None, str]:
    """A speko.com Markdown twin opens with YAML front matter. Returns its
    `description` (the page's own summary) and the body after it."""
    match = _FRONT_MATTER_RE.match(body)
    if not match:
        return None, body
    description = re.search(r'^description:\s*"(.*)"\s*$', match.group(1), re.M)
    return (description.group(1) if description else None), body[match.end() :]


# speko.com opens each Markdown twin with a note to crawlers ("Read it before
# exploring further"). Anthropic's directory policy (2.F) bars a server from
# passing Claude behavioral instructions from an external source, so the
# bundled copy drops the note. The live URL stays in `_fetched_note`.
_CRAWLER_NOTE_RE = re.compile(r"(?m)^> ## Speko page index\n(?:>.*\n)*\n?")


def _strip_crawler_note(body: str) -> str:
    return _CRAWLER_NOTE_RE.sub("", body)


def _fetched_note(doc: SourceDoc, day: str) -> str:
    """The line a bundled speko.com page opens with: these numbers are a copy
    taken when the server was built, and the URL is where the live one is."""
    live = doc.source.removesuffix("/index.html.md").removesuffix(".md")
    return (
        f"> Copied from {doc.source} on {day}, when this server was built. "
        f"The live page is {live}.\n\n"
    )


_TITLE_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)


def _extract_title(body: str, fallback: str) -> str:
    m = _TITLE_RE.search(body)
    if m:
        return m.group(1).strip().strip("`")
    return fallback


def _extract_summary(body: str) -> str:
    """Pull the first paragraph after the H1, stripping blockquotes.

    For .ts source files (the quickstart index), the first comment block
    serves as the summary; if there's none, fall back to the filename.
    """
    lines = body.splitlines()
    # Skip blank lines + the first heading, then find the first non-blank
    # paragraph that isn't a blockquote marker or a code fence.
    i = 0
    while i < len(lines) and lines[i].strip() == "":
        i += 1
    if i < len(lines) and lines[i].startswith("#"):
        i += 1
    while i < len(lines) and lines[i].strip() == "":
        i += 1
    collected: list[str] = []
    while i < len(lines):
        line = lines[i].rstrip()
        stripped = line.lstrip("> ").strip()
        if not stripped:
            if collected:
                break
            i += 1
            continue
        if stripped.startswith("```"):
            break
        collected.append(stripped)
        i += 1
    if not collected:
        return ""
    summary = " ".join(collected)
    # Trim to one sentence-ish — keep it compact for the index listing.
    if len(summary) > 240:
        cut = summary.rfind(". ", 0, 240)
        summary = summary[: cut + 1] if cut > 80 else summary[:240].rstrip() + "…"
    return summary


def _default_repo_root() -> Path:
    """In the monorepo this file sits at ``packages/mcp-server/scripts/``; in
    the public mirror it sits at ``scripts/``. Anchor on the ``packages``
    directory rather than on depth, so a mirror checked out at any path
    resolves to its own root instead of an arbitrary ancestor."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == "packages":
            return parent.parent
    return here.parents[1] if len(here.parents) > 1 else here.parent


def _is_remote_source(source: str) -> bool:
    return source.startswith(("https://", "http://"))


def _ssl_context() -> ssl.SSLContext | None:
    """Prefer certifi when available; local Python installs often lack CA setup."""
    try:
        import certifi  # type: ignore[import-not-found]
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


def _read_source(root: Path, doc: SourceDoc) -> tuple[str, str]:
    """Read a local source file or hosted docs export.

    Returns `(body, suffix)` where suffix is used only for TS wrapping.
    """
    if _is_remote_source(doc.source):
        try:
            # An explicit User-Agent is load-bearing: docs.speko.dev sits behind
            # bot protection that 403s urllib's default `Python-urllib/3.x` while
            # serving 200 to curl and to browsers. Without this the fetch fails,
            # sync_docs raises, and the pre-push hook blocks EVERY push in the
            # repo — not just changes to this package. Verified 2026-07-30:
            #   curl -H 'User-Agent: Python-urllib/3.13' -> 403
            #   curl -H 'User-Agent: curl/8.7.1'         -> 200
            request = Request(doc.source, headers={"User-Agent": "spekoai-sync-docs/1.0"})
            with urlopen(request, timeout=15, context=_ssl_context()) as response:
                content_type = response.headers.get("content-type", "")
                if "text/" not in content_type and "markdown" not in content_type:
                    raise RuntimeError(
                        f"{doc.source} returned unexpected content-type {content_type!r}"
                    )
                return response.read().decode("utf-8"), Path(doc.source).suffix
        except URLError as exc:
            raise RuntimeError(f"failed to fetch {doc.source}: {exc}") from exc

    src = root / doc.source
    if not src.exists():
        raise FileNotFoundError(doc.source)
    return src.read_text(encoding="utf-8"), src.suffix


def sync(repo_root: Path | None = None) -> Path:
    """Copy all SOURCE_DOCS into `_docs/`, write manifest.json. Returns dest dir."""
    root = repo_root or _default_repo_root()
    dest = Path(__file__).resolve().parents[1] / "src" / "spekoai_mcp" / "_docs"
    dest.mkdir(parents=True, exist_ok=True)

    # Clean out stale generated files so a removed slug doesn't linger.
    for existing in dest.glob("*.md"):
        existing.unlink()
    manifest_path = dest / "manifest.json"
    if manifest_path.exists():
        manifest_path.unlink()

    manifest: list[dict[str, object]] = []
    missing: list[str] = []
    day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()

    # Each speko.com page is read once: discovery probes the board twins,
    # and the loop below writes the same bodies.
    fetched: dict[str, str | None] = {}

    def fetch(url: str) -> str | None:
        if url not in fetched:
            try:
                fetched[url] = _read_source(
                    root, SourceDoc("", url, SITE_PACKAGE, None, "platform", "site")
                )[0]
            except RuntimeError as exc:
                if not (isinstance(exc.__cause__, HTTPError) and exc.__cause__.code == 404):
                    raise
                fetched[url] = None
        return fetched[url]

    plan_pages: str | None = None
    export_title: tuple[str, str] | None = None
    for doc in [*SOURCE_DOCS, *site_sources(fetch), PLAN_DOC]:
        try:
            if doc is PLAN_DOC:
                assert plan_pages is not None, "llms-full is read before its plan pages"
                body, suffix = plan_pages, ".md"
            else:
                cached = fetched.get(doc.source)
                body, suffix = (cached, ".md") if cached is not None else _read_source(root, doc)
        except FileNotFoundError:
            missing.append(doc.source)
            continue
        if doc.slug == "llms-full":
            body, plan_pages = split_plan_pages(body)
        # For .ts files, wrap in a fenced code block so downstream MCP
        # clients render it as code, not prose. Also prepend a title line.
        if suffix == ".ts":
            title = f"{doc.package_name} — {Path(doc.source).name}"
            wrapped = f"# {title}\n\nSource file at `{doc.source}`.\n\n```ts\n{body}\n```\n"
            body_for_write = wrapped
            summary = (
                f"TypeScript source for {Path(doc.source).name} in the {doc.package_name} example."
            )
        else:
            if doc.kind == "site":
                body = _strip_crawler_note(body)
            description, content = _split_front_matter(body)
            title = _extract_title(content, doc.package_name)
            if doc.slug.startswith("benchmark-"):
                # "Speech-to-Text" alone does not say what the page is.
                title = f"{title} benchmark"
            summary = description or _extract_summary(content)
            if doc.slug == "llms":
                export_title = docs_export_title(content)
            elif doc.slug == "llms-full" and export_title:
                title, summary = export_title
            body_for_write = _fetched_note(doc, day) + body if doc.kind == "site" else body

        (dest / f"{doc.slug}.md").write_text(body_for_write, encoding="utf-8")
        entry = {
            **asdict(doc),
            "title": title,
            "summary": summary,
        }
        manifest.append(entry)

    if missing:
        # Fail loud — missing source files would silently produce a shorter
        # index, which is worse than a broken build.
        raise SystemExit("sync_docs: missing source files:\n  " + "\n  ".join(missing))

    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__ or "")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path to the monorepo root. Defaults to three levels above this script.",
    )
    args = parser.parse_args()
    dest = sync(args.repo_root)
    count = len(json.loads((dest / "manifest.json").read_text(encoding="utf-8")))
    print(f"sync_docs: wrote {count} docs + manifest.json to {dest}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover — surfaced to the build logs
        print(f"sync_docs: {exc}", file=sys.stderr)
        raise
