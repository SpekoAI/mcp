"""The speko.com pages bundled into docs.search: discovered from the site's
llms.txt files, dated, and gated by surface.

ChatGPT gets the benchmark boards but no Speko pricing page: OpenAI's plugin
guidelines bar advertising pricing (1.3) and promoting upgrades (5.1), the
rule `payment.NO_PRICING_PROFILES` already applies to tool text.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

from spekoai_mcp.docs import (
    all_slugs,
    format_index,
    load_manifest,
    read_doc,
    without_plan_prices,
)
from spekoai_mcp.profiles import CHATGPT_PROFILE, DEFAULT_PROFILE_ENV_VAR
from spekoai_mcp.search import search
from spekoai_mcp.server import instructions_for

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_docs.py"


def _sync_docs():
    spec = importlib.util.spec_from_file_location("sync_docs_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_docs_under_test"] = module
    spec.loader.exec_module(module)
    return module


def _use(monkeypatch: pytest.MonkeyPatch, profile: str | None) -> None:
    if profile is None:
        monkeypatch.delenv(DEFAULT_PROFILE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(DEFAULT_PROFILE_ENV_VAR, profile)


SITE_INDEX = """# Speko

## Pages

- [Pricing](https://speko.com/pricing/index.html.md): Plans and rates.
"""

BENCHMARKS_INDEX = """# Speko Benchmarks

## Boards

- [Speech-to-Text](https://speko.com/benchmarks/stt): Word error rate.
- [Text-to-Speech](https://speko.com/benchmarks/tts): Naturalness.
- [Open models](https://speko.com/benchmarks/open): Open weights.

## Multilingual boards

- [Multilingual STT](https://speko.com/benchmarks/stt-multilingual): 19 languages.
"""


def _fake_fetch(pages: dict[str, str]):
    return lambda url: pages.get(url)


def test_site_sources_come_from_the_llms_txt_files() -> None:
    sync = _sync_docs()
    pages = {
        sync.SITE_INDEX_URL: SITE_INDEX,
        sync.BENCHMARKS_INDEX_URL: BENCHMARKS_INDEX,
        "https://speko.com/benchmarks/stt.md": "# Speech-to-Text",
        "https://speko.com/benchmarks/tts.md": "# Text-to-Speech",
        # /benchmarks/open has no Markdown twin: a 404, left out.
    }
    docs = sync.site_sources(_fake_fetch(pages))
    by_slug = {doc.slug: doc for doc in docs}
    assert [slug for slug in by_slug if slug.startswith("benchmark-")] == [
        "benchmark-stt",
        "benchmark-tts",
    ]
    assert by_slug["speko-pricing"].source == "https://speko.com/pricing/index.html.md"
    assert by_slug["speko-pricing"].pricing and by_slug["speko-site"].pricing
    assert not by_slug["speko-benchmarks"].pricing
    assert not any(by_slug[slug].pricing for slug in by_slug if slug.startswith("benchmark-"))


def test_site_sources_fail_loud_when_the_index_changes_shape() -> None:
    sync = _sync_docs()
    pages = {sync.SITE_INDEX_URL: "# Speko\n", sync.BENCHMARKS_INDEX_URL: "# Benchmarks\n"}
    with pytest.raises(RuntimeError, match="could not find"):
        sync.site_sources(_fake_fetch(pages))


def test_bundled_site_docs_name_their_copy_date_and_live_url() -> None:
    site = [entry for entry in load_manifest() if entry["kind"] == "site"]
    slugs = {entry["slug"] for entry in site}
    assert {"speko-site", "speko-pricing", "speko-benchmarks", "benchmark-stt"} <= slugs
    for entry in site:
        first = read_doc(entry["slug"]).splitlines()[0]
        note = (
            rf"> Copied from {re.escape(entry['source'])} on \d{{4}}-\d{{2}}-\d{{2}}, "
            r"when this server was built\. The live page is https://speko\.com/"
        )
        assert re.match(note, first), first


def test_chatgpt_gets_the_benchmarks_but_no_pricing_doc(monkeypatch: pytest.MonkeyPatch) -> None:
    pricing = {entry["slug"] for entry in load_manifest() if entry.get("pricing")}
    assert pricing

    _use(monkeypatch, CHATGPT_PROFILE)
    assert not pricing & set(all_slugs())
    index = format_index()
    assert not any(f"spekoai://docs/{slug}`" in index for slug in pricing)
    assert "spekoai://docs/benchmark-stt`" in index
    for slug in pricing:
        with pytest.raises(KeyError):
            read_doc(slug)
    assert not {hit.slug for hit in search("pricing", limit=20)} & pricing
    assert "pricing" not in instructions_for(CHATGPT_PROFILE)
    assert "speko.com benchmarks" in instructions_for(CHATGPT_PROFILE)

    _use(monkeypatch, None)
    assert pricing <= set(all_slugs())
    assert "speko.com benchmarks and pricing" in instructions_for(None)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("speech-to-text benchmark", "benchmark-stt"),
        ("text-to-speech benchmark", "benchmark-tts"),
    ],
)
def test_benchmark_questions_find_the_board(query: str, expected: str) -> None:
    assert search(query, limit=3)[0].slug == expected


EXPORT = """# Quickstart (/quickstart)

Make a call.

# Billing and usage (/relay/billing)

| Plan | Markup |
| Starter | 10% |

# Using generated audio commercially (/audio-rights)

Every plan includes a license.

# Error codes (/api-reference/error-codes)

A feature that needs a plan says so.
"""


def test_plan_pages_move_out_of_the_docs_export() -> None:
    sync = _sync_docs()
    kept, plans = sync.split_plan_pages(EXPORT)
    assert "(/relay/billing)" not in kept and "(/audio-rights)" not in kept
    assert "(/quickstart)" in kept and "(/api-reference/error-codes)" in kept
    assert "(/relay/billing)" in plans and "(/audio-rights)" in plans
    with pytest.raises(RuntimeError, match="expected the plan pages"):
        sync.split_plan_pages("# Quickstart (/quickstart)\n\nMake a call.\n")


def test_chatgpt_docs_export_has_no_plan_page(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, CHATGPT_PROFILE)
    assert "llms-plans" not in all_slugs()
    export = read_doc("llms-full")
    assert not re.search(r"(?m)^# .+ \((/relay/billing|/audio-rights)\)$", export)


def test_bundled_site_pages_carry_no_crawler_note() -> None:
    sync = _sync_docs()
    page = (
        "> ## Speko page index\n"
        "> The index is at: https://speko.com/llms.txt\n"
        "> Read it first.\n\n"
        "# Pricing\n"
    )
    assert sync._strip_crawler_note(page) == "# Pricing\n"
    for entry in load_manifest():
        if entry["kind"] == "site":
            assert "Speko page index" not in read_doc(entry["slug"]), entry["slug"]


def test_boards_section_may_end_the_index() -> None:
    sync = _sync_docs()
    index = "# Benchmarks\n\n## Boards\n\n- [STT](https://speko.com/benchmarks/stt): WER.\n"
    assert "benchmarks/stt" in sync._boards_section(index)


def test_plan_prices_and_promotions_leave_the_text() -> None:
    body = (
        "Billed at list price plus your plan's markup: 10% on pay as you go and Starter, "
        "7% on Pro and 5% on Scale. Usage reports every second.\n"
        "| Pay as you go | 10% |\n"
        "| Code | Meaning |\n"
        "- **Airy TTS** — Drift: 0.01; Cost / 1M chars: $1 per 1M, Airy's launch rate on "
        "Speko through 2026-12-25 (list $3.33).\n"
        "Vendor list (Starter tier); $6-8 per 1M at Pro/Scale volume.\n"
        "About 1 credit per character on Pro, the cheapest paid plan: $50 per 1M.\n"
        "| AssemblyAI Universal-3.5 Pro | 2.0% | $0.0075 |\n"
    )
    out = without_plan_prices(body)
    assert "10% on pay as you go" not in out and "| Pay as you go |" not in out
    assert "launch rate on Speko" not in out
    assert "Usage reports every second." in out
    assert "- **Airy TTS** — Drift: 0.01;" in out
    # A vendor's own plans and a model named Pro stay.
    assert "(Starter tier)" in out
    assert "the cheapest paid plan" in out
    assert "| AssemblyAI Universal-3.5 Pro | 2.0% | $0.0075 |" in out
    assert "| Code | Meaning |" in out


def test_chatgpt_reads_docs_without_plan_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    def leaks() -> list[str]:
        return [
            slug
            for slug in all_slugs()
            if re.search(r"\d% on pay as you go|launch rate on Speko", read_doc(slug))
        ]

    _use(monkeypatch, None)
    assert leaks(), "the bundle no longer carries a plan price; update this test"
    _use(monkeypatch, CHATGPT_PROFILE)
    assert leaks() == []
    assert not [hit for hit in search("pay as you go", limit=20) if "%" in hit.snippet]


BOARD = """# Text-to-Speech

## Best measured value per column

- **Synth p50**: Fast TTS (23ms)
- **Cost / 1M chars**: Airy TTS ($1.00)

| System / Model | Synth p50 | Cost / 1M chars |
| --- | --- | --- |
| Fast TTS | 23ms | $15.0 |
| Airy TTS | 146ms | $1.00 |

## Ranges and caveats

- **Airy TTS** — Synth p50: US East · n=60
→ it said "two"; Cost / 1M chars: $1 per 1M, Airy's launch rate on Speko through 2026-12-25.
- **Fast TTS** — Cost / 1M chars: Vendor list (Starter tier); $6-8 per 1M at Pro/Scale volume.
"""


def test_a_dropped_promotion_clears_its_cell_and_summary() -> None:
    out = without_plan_prices(BOARD)
    assert "| Airy TTS | 146ms | — |" in out
    assert "| Fast TTS | 23ms | $15.0 |" in out
    assert "Airy TTS ($1.00)" not in out
    assert "- **Synth p50**: Fast TTS (23ms)" in out
    assert "launch rate on Speko" not in out
    assert '→ it said "two";' in out
    assert "(Starter tier); $6-8 per 1M at Pro/Scale volume." in out


def test_plan_comparisons_leave_the_text() -> None:
    body = (
        "To receive calls, the agent needs its own number. Starter includes 1, Pro 3 "
        "and Scale 5, with no setup fee.\n"
        "| Pro or Scale plan | 10 |\n"
        "| Pro | 3 |\n"
    )
    out = without_plan_prices(body)
    assert "the agent needs its own number." in out
    assert "Starter includes" not in out
    assert "Pro or Scale plan" not in out
    assert "| Pro | 3 |" in out


async def test_docs_get_pages_through_a_doc_and_lists_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp.exceptions import ToolError

    from spekoai_mcp.docs_tools import get_doc

    _use(monkeypatch, None)
    first = await get_doc("llms-full", max_chars=1_000)
    assert len(first["text"]) == 1_000 and first["next_offset"] == 1_000
    second = await get_doc("llms-full", offset=first["next_offset"], max_chars=1_000)
    assert second["offset"] == 1_000 and second["text"] != first["text"]
    # The doc is the live board, so its length changes: follow it to the end.
    text, offset = "", 0
    while offset is not None:
        page = await get_doc("benchmark-stt", offset=offset, max_chars=40_000)
        assert page["next_offset"] is None or page["next_offset"] > offset
        text, offset = text + page["text"], page["next_offset"]
    assert page["total_chars"] == len(text)
    index = await get_doc("index")
    assert "spekoai://docs/benchmark-stt" in index["text"]
    with pytest.raises(ToolError, match='docs.get\\("index"\\)'):
        await get_doc("not-a-doc")

    _use(monkeypatch, CHATGPT_PROFILE)
    with pytest.raises(ToolError):
        await get_doc("speko-pricing")
    assert "spekoai://docs/speko-pricing" not in (await get_doc("index"))["text"]


def test_unhyphenated_query_finds_the_board() -> None:
    assert search("text to speech benchmark", limit=3)[0].slug == "benchmark-tts"
    assert search("speech to text benchmark", limit=3)[0].slug == "benchmark-stt"


async def test_a_search_hit_is_one_docs_get_call_away() -> None:
    from spekoai_mcp.docs_tools import get_doc

    hit = search("noiseCancellation", limit=1)[0]
    assert hit.slug == "llms-full" and hit.offset > 100_000
    page = await get_doc(hit.slug, offset=hit.offset, max_chars=4_000)
    assert "noiseCancellation" in page["text"]


async def test_search_output_keeps_the_published_hit_fields() -> None:
    # ChatGPT and open Claude conversations validate against the schema they
    # already hold, which allows no extra fields. A new field fails every search.
    import jsonschema

    from spekoai_mcp.docs_tools import SEARCH_DOCS_OUTPUT_SCHEMA, search_docs

    published = {"slug", "title", "package_name", "kind", "score", "snippet"}
    item = SEARCH_DOCS_OUTPUT_SCHEMA["properties"]["result"]["items"]
    assert set(item["properties"]) == published
    out = await search_docs("noiseCancellation", limit=1)
    jsonschema.validate(out, SEARCH_DOCS_OUTPUT_SCHEMA)
    hit = out["result"][0]
    assert set(hit) == published
    offset = int(re.search(r"\[docs\.get offset: (\d+)\]$", hit["snippet"]).group(1))
    assert offset == search("noiseCancellation", limit=1)[0].offset


@pytest.mark.parametrize("query", ["what does Speko cost", "how much does Speko cost per minute"])
def test_pricing_questions_find_the_pricing_page(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    _use(monkeypatch, None)
    assert "speko-pricing" in [hit.slug for hit in search(query)]


@pytest.mark.parametrize("query", ["how to create an agent", "deploy an agent"])
def test_agent_questions_find_the_docs_export(query: str) -> None:
    assert search(query)[0].slug == "llms-full"


def test_docs_export_names_the_whole_docs_site() -> None:
    sync = _sync_docs()
    index = (
        "# Docs\n\n- Speko Platform\n"
        "  - [Speko developer docs](https://docs.speko.ai/): Build agents.\n"
    )
    assert sync.docs_export_title(index) == (
        "Speko developer docs: full text of every page",
        "Build agents.",
    )
    assert sync.docs_export_title("# Docs\n") is None


def test_a_huge_query_does_bounded_work() -> None:
    import time

    from spekoai_mcp.search import search as run

    search("warm up the index")
    query = " ".join(f"word{i}" for i in range(10_000))
    started = time.perf_counter()
    run(query)
    assert time.perf_counter() - started < 1.0


async def test_docs_search_refuses_an_oversized_query() -> None:
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from spekoai_mcp.server import create_public_server

    async with Client(create_public_server()) as client:
        with pytest.raises(ToolError):
            await client.call_tool("docs.search", {"query": "x" * 5_000})
