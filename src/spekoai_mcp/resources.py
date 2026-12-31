"""MCP resources that expose the bundled Speko docs.

Two resources are registered:

- `spekoai://docs/index` — non-parameterized; lists every bundled slug
  with a one-line summary so a client can discover the surface cheaply.
- `spekoai://docs/{slug}` — parameterized; returns the markdown body
  for one slug. Unknown slugs raise a `ToolError` with the available
  slugs so the client can self-correct.
"""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError

from spekoai_mcp.changelog import read_changelog
from spekoai_mcp.docs import CHANGELOG_SLUG, all_slugs, format_index, read_doc


def register_resources(mcp: FastMCP) -> None:
    @mcp.resource(
        "spekoai://docs/index",
        name="docs_index",
        title="Speko documentation index",
        description=(
            "Index of every bundled Speko doc: hosted llms.txt exports, "
            "SDKs, adapters, platform overview, quickstart, and migration "
            "guides. Read this first to find the right resource for any "
            "Speko question."
        ),
        mime_type="text/markdown",
    )
    def docs_index() -> str:
        return format_index()

    @mcp.resource(
        "spekoai://docs/{slug}",
        name="docs",
        description=(
            "Speko documentation by slug. Call spekoai://docs/index for the list of valid slugs."
        ),
        mime_type="text/markdown",
    )
    async def doc(slug: str) -> str:
        if slug == CHANGELOG_SLUG:
            return await read_changelog()
        try:
            return read_doc(slug)
        except KeyError:
            slugs = ", ".join(all_slugs())
            raise ResourceError(f"unknown doc slug: {slug!r}. Valid slugs: {slugs}") from None
