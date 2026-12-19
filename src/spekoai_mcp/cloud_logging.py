"""One JSON object per log line on stderr, in the shape Cloud Logging reads.

Cloud Run parses a JSON line into `jsonPayload` and takes its `severity` field
as the entry's severity. The plain-text lines this server wrote before had no
severity, so `severity>=WARNING` found nothing, not even the tool_error lines.
`message` keeps each record's text unchanged, so a search for that text still
matches.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

# Python level name -> Cloud Logging LogSeverity.
_SEVERITY = {
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "WARNING": "WARNING",
    "ERROR": "ERROR",
    "CRITICAL": "CRITICAL",
}


class CloudLoggingFormatter(logging.Formatter):
    """Format a record as one JSON line: severity, message, logger and time."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            message = f"{message}\n{record.exc_text}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"
        entry = {
            "severity": _SEVERITY.get(record.levelname, "DEFAULT"),
            "message": message,
            "logger": record.name,
            "time": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
        }
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure_cloud_logging(level: int = logging.INFO) -> None:
    """Send every log record, FastMCP's included, to stderr as JSON lines.

    FastMCP attaches its own Rich handler to the `fastmcp` logger at import and
    stops it propagating; that handler wraps lines in a console layout. It is
    removed so FastMCP's records reach the root handler like every other one.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(CloudLoggingFormatter())
    root = logging.getLogger()
    for existing in root.handlers[:]:
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    fastmcp_logger = logging.getLogger("fastmcp")
    for existing in fastmcp_logger.handlers[:]:
        fastmcp_logger.removeHandler(existing)
    fastmcp_logger.propagate = True
