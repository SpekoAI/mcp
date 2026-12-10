"""Log lines are JSON with Cloud Logging's `severity`, so severity filters work."""

from __future__ import annotations

import io
import json
import logging

import pytest

from spekoai_mcp import cloud_logging
from spekoai_mcp.cloud_logging import CloudLoggingFormatter, configure_cloud_logging


def _record(level: int, message: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("spekoai_mcp.tool_error_log", level, __file__, 1, message, args, None)


def test_a_warning_is_one_json_line_with_severity_and_the_unchanged_message() -> None:
    line = CloudLoggingFormatter().format(
        _record(logging.WARNING, "tool_error tool=%s trace_id=%s", "audio.transcribe", "rreq_x")
    )
    assert "\n" not in line
    entry = json.loads(line)
    assert entry["severity"] == "WARNING"
    assert entry["message"] == "tool_error tool=audio.transcribe trace_id=rreq_x"
    assert entry["logger"] == "spekoai_mcp.tool_error_log"
    assert entry["time"].endswith("+00:00")


def test_a_traceback_stays_inside_the_one_entry() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "fastmcp.server.server",
            logging.ERROR,
            __file__,
            1,
            "Error calling tool",
            (),
            sys.exc_info(),
        )
    entry = json.loads(CloudLoggingFormatter().format(record))
    assert entry["severity"] == "ERROR"
    assert entry["message"].startswith("Error calling tool\nTraceback")
    assert "ValueError: boom" in entry["message"]


def test_fastmcp_records_reach_the_json_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(cloud_logging.sys, "stderr", stream)
    root = logging.getLogger()
    fastmcp_logger = logging.getLogger("fastmcp")
    saved = (root.handlers[:], root.level, fastmcp_logger.handlers[:], fastmcp_logger.propagate)
    try:
        configure_cloud_logging(logging.INFO)
        logging.getLogger("fastmcp.server.server").warning("Error calling tool 'x'")
        entry = json.loads(stream.getvalue().strip().splitlines()[-1])
        assert entry == {**entry, "severity": "WARNING", "message": "Error calling tool 'x'"}
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        fastmcp_logger.handlers[:] = saved[2]
        fastmcp_logger.propagate = saved[3]
