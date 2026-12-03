"""Atomic, non-secret completion receipt; separate from immutable research evidence."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from forward_diagnostics import status_text

PROTOCOL = "research-report-completion-v1"


def publish(path, started, result=None):
    receipt = {"protocol": PROTOCOL, "execution_allowed": False,
               "started_at": started.isoformat(), "status": "RUNNING"}
    if result is not None:
        # A caller must finish all report/diagnostic writes before publishing success.
        if result.get("execution_allowed") is not False:
            raise ValueError("unsafe_report_result")
        receipt.update(status=result["status"], finished_at=datetime.now(UTC).isoformat())
        if result["status"] in {"COMPLETE", "INCOMPLETE"}:
            report_path = Path(result["report"])
            report_bytes = report_path.read_bytes()
            report = json.loads(report_bytes)
            expected = result["status"] == "INCOMPLETE"
            if (report.get("incomplete") is not expected
                    or report.get("day") != result["day"]
                    or report.get("execution_allowed") is not False
                    or report.get("chain") != result["chain"]):
                raise ValueError("report_receipt_mismatch")
            receipt.update(day=result["day"],
                           report_sha256=hashlib.sha256(report_bytes).hexdigest(),
                           detail=status_text(result))
        elif result["status"] != "FAILED":
            raise ValueError("invalid_completion_status")
    if path.is_symlink():
        raise ValueError("completion_symlink_denied")
    fd, name = tempfile.mkstemp(prefix=".completion-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        # This file contains only times, status, SHA and bounded diagnostic counts.
        temporary.chmod(0o644)
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
