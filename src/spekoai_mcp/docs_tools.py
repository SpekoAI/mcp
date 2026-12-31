"""Docs self-serve tools for the hosted MCP server.

Re-registered after PR #316 collapsed the split public/private servers
into one authenticated `/mcp` endpoint: the single-endpoint decision
stands, but agents still need an in-band way to look up correct request
shapes when a write-tool body is rejected. `search_docs` plus the
`spekoai://docs/*` resources (see `resources.py`) restore that without
reintroducing an unauthenticated surface.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from spekoai_mcp import search
from spekoai_mcp.changelog import read_changelog
from spekoai_mcp.docs import CHANGELOG_SLUG, format_index, get_entry, read_doc

# One page of a doc. A tool-only client (OpenAI's Responses MCP integration
# calls tools and reads no resources) pages through a long doc with
# `next_offset`; the docs export is over 2 MB.
DOC_PAGE_CHARS = 20_000
DOC_PAGE_MAX_CHARS = 40_000
INDEX_SLUG = "index"

DOCS_TOOL_NAME_BY_FUNCTION = {
    "search_docs": "docs.search",
    "get_doc": "docs.get",
}

DOCS_TOOL_NAMES = list(DOCS_TOOL_NAME_BY_FUNCTION.values())

SEARCH_DOCS_OUTPUT_SCHEMA = {
    "type": "object",
    "description": "Bundled Speko documentation search results.",
    "properties": {
        "result": {
            "type": "array",
            "description": "Matching bundled docs, ordered by descending relevance.",
            "items": {
                "type": "object",
                "properties": {
                    "slug": {
                        "type": "string",
                        "description": (
                            "Doc id. Read the full document as the spekoai://docs/{slug} resource."
                        ),
                    },
                    "title": {"type": "string", "description": "Document title."},
                    "package_name": {
                        "type": "string",
                        "description": (
                            "Package or docs bundle the doc belongs to, e.g. "
                            "@spekoai/sdk, spekoai (Python) or docs.speko.dev."
                        ),
                    },
                    "kind": {
                        "type": "string",
                        "description": (
                            "Document type: guide (migration guides), llms (hosted "
                            "docs export), quickstart, readme (package README), or "
                            "site (a speko.com page, such as a benchmark board)."
                        ),
                    },
                    "score": {
                        "type": "number",
                        "description": (
                            "Keyword-match relevance; higher is better. Compare "
                            "scores only within one response."
                        ),
                    },
                    "snippet": {
                        "type": "string",
                        "description": (
                            "Text around the first exact match of the query, or the start "
                            "of the doc when only individual words matched. Use it to "
                            "judge the hit before reading it. Ends with the docs.get "
                            "offset where the hit's paragraph starts."
                        ),
                    },
                },
                "required": ["slug", "title", "package_name", "kind", "score", "snippet"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["result"],
    "additionalProperties": False,
}


GET_DOC_OUTPUT_SCHEMA = {
    "type": "object",
    "description": "One page of a bundled Speko doc.",
    "properties": {
        "slug": {"type": "string", "description": "The doc read."},
        "title": {"type": "string", "description": "Document title."},
        "text": {"type": "string", "description": "The doc's Markdown from `offset`."},
        "offset": {"type": "integer", "description": "Character this page starts at."},
        "next_offset": {
            "type": ["integer", "null"],
            "description": "Pass as `offset` to read the next page; null at the end of the doc.",
        },
        "total_chars": {"type": "integer", "description": "Length of the whole doc."},
    },
    "required": ["slug", "title", "text", "offset", "next_offset", "total_chars"],
    "additionalProperties": False,
}


def register_docs_tools(mcp: FastMCP) -> None:
    for tool, title, schema in [
        (search_docs, "Search Speko Docs", SEARCH_DOCS_OUTPUT_SCHEMA),
        (get_doc, "Read a Speko Doc", GET_DOC_OUTPUT_SCHEMA),
    ]:
        mcp.tool(
            tool,
            name=DOCS_TOOL_NAME_BY_FUNCTION[tool.__name__],
            title=title,
            output_schema=schema,
            annotations=ToolAnnotations(
                title=title,
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        )


async def search_docs(
    query: Annotated[
        str,
        Field(
            max_length=search.MAX_QUERY_CHARS,
            description=(
                "Free-text query. Matched case-insensitively against the "
                "titles and bodies of every bundled Speko doc (hosted "
                "llms.txt exports, SDK/adapter READMEs, migration guides, "
                "quickstart, and the speko.com benchmark boards)."
            ),
        ),
    ],
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=20,
            description=(
                "How many docs this call returns, best match first. Fewer come "
                "back when fewer docs match."
            ),
        ),
    ] = 5,
) -> dict[str, list[dict[str, object]]]:
    """Search bundled Speko docs. Returns slug, title, score, snippet.

    Use this to look up SDK usage, API request/body shapes, migration
    steps, and measured model benchmarks without leaving the MCP session.
    For example, after a Speko API validation error, search the failing
    field name to find the correct shape. Read a hit in full with
    docs.get(slug, offset) using the offset at the end of the hit's snippet, or the whole doc as the
    `spekoai://docs/{slug}` resource; docs.get("index") lists every doc.
    """
    # Off the event loop: a search reads every bundled doc, and the same
    # server answers other requests meanwhile.
    hits = await asyncio.to_thread(search.search, query, limit)
    return {"result": [_hit_output(hit) for hit in hits]}


def _hit_output(hit: search.DocHit) -> dict[str, object]:
    """Keep the hit fields of the published schema.

    ChatGPT keeps the output schema from the app submission, and Claude keeps
    it for a conversation. That schema allows no extra fields, so a new
    `offset` field fails every search there. The offset goes in the snippet.
    """
    out = hit.model_dump(exclude={"offset"})
    out["snippet"] = f"{hit.snippet} [docs.get offset: {hit.offset}]"
    return out


async def get_doc(
    slug: Annotated[
        str,
        Field(description='Doc slug from a docs.search hit, or "index" for the list of docs.'),
    ],
    offset: Annotated[
        int,
        Field(
            ge=0, description="Where the page starts, in characters: a previous page's next_offset."
        ),
    ] = 0,
    max_chars: Annotated[
        int,
        Field(ge=1_000, le=DOC_PAGE_MAX_CHARS, description="Most characters this call returns."),
    ] = DOC_PAGE_CHARS,
) -> dict[str, object]:
    """Read one bundled Speko doc, one page at a time. Returns its Markdown.

    The same text as the `spekoai://docs/{slug}` resource, for a client that
    calls tools only. A long doc comes in pages: pass `next_offset` back as
    `offset` to read on.
    """
    if slug == INDEX_SLUG:
        title, body = "Speko documentation index", format_index()
    else:
        try:
            title = get_entry(slug)["title"]
            body = await read_changelog() if slug == CHANGELOG_SLUG else read_doc(slug)
        except KeyError:
            raise ToolError(
                f'Unknown doc slug {slug!r}. docs.get("index") lists the valid slugs.'
            ) from None
    end = min(offset + max_chars, len(body))
    return {
        "slug": slug,
        "title": title,
        "text": body[offset:end],
        "offset": offset,
        "next_offset": end if end < len(body) else None,
        "total_chars": len(body),
    }
