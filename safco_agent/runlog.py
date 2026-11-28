"""Auxiliary structured JSONL logging (FR-22, layer L4).

The authoritative records are the SQLite tables ``request_attempts`` and
``run_events``. This logger writes an optional, non-authoritative JSONL tee to
``runs/<run_id>/logs/crawl.log`` with size-based rotation. It never records
headers, cookies, bodies, or whole pages; URLs go through ``scrub_url``.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import CrawlConfig
from .logschema import normalize_level, validate_outcome, validate_phase
from .util import Clock, scrub_url

MAX_REASON = 200
MAX_PAYLOAD_BYTES = 4096


class _PayloadFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(record.payload, ensure_ascii=False, separators=(",", ":"))  # type: ignore[attr-defined]


def _bound_payload(payload: dict | None) -> dict:
    if not payload:
        return {}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) <= MAX_PAYLOAD_BYTES:
        return payload
    return {"truncated": True, "keys": sorted(str(key) for key in payload)}


class _LfRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating file handler that always writes LF.

    Python's text-mode file handlers use the platform newline by default, so a
    Windows run would emit CRLF while a checkout (``.gitattributes`` eol=lf)
    contains LF. The manifest hashes are byte-level, so the writer must be
    deterministic across platforms.
    """

    def _open(self):
        return self._builtin_open(
            self.baseFilename,
            self.mode,
            encoding=self.encoding,
            errors=self.errors,
            newline="\n",
        )


class RunLogger:
    def __init__(self, config: CrawlConfig, run_id: str, clock: Clock | None = None) -> None:
        self.config = config
        self.run_id = run_id
        self.clock = clock or Clock()
        self.level_name = normalize_level(config.logging.level)
        self.level = {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "warn": logging.WARN,
            "error": logging.ERROR,
        }[self.level_name]
        self.path: Path | None = None
        self.event_count = 0
        self.file_enabled = bool(config.logging.enabled and config.logging.file_enabled)
        self.logger = logging.getLogger(f"safco_agent.run.{run_id}.{id(self)}")
        self.logger.setLevel(self.level)
        self.logger.propagate = False
        self._handlers: list[logging.Handler] = []
        if self.file_enabled:
            try:
                self.path = config.log_file(run_id)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                handler = _LfRotatingFileHandler(
                    self.path,
                    maxBytes=max(1, config.logging.max_bytes),
                    backupCount=max(0, config.logging.backup_count),
                    encoding="utf-8",
                )
                handler.setFormatter(_PayloadFormatter())
                handler.setLevel(self.level)
                self.logger.addHandler(handler)
                self._handlers.append(handler)
            except OSError:
                # Auxiliary logging must never break a crawl.
                self.path = None
                self.file_enabled = False
        if config.logging.console:
            console = logging.StreamHandler(sys.stderr)
            console.setFormatter(_PayloadFormatter())
            console.setLevel(self.level)
            self.logger.addHandler(console)
            self._handlers.append(console)

    def event(
        self,
        event: str,
        *,
        level: str | None = None,
        outcome: str | None = None,
        phase: str | None = None,
        category_id: str | None = None,
        item_id: str | None = None,
        url: str | None = None,
        duration_ms: int | None = None,
        status: str | None = None,
        reason: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if phase is not None:
            validate_phase(phase)
        if outcome is not None:
            validate_outcome(outcome)
        level_name = normalize_level(level or (level_from_outcome(outcome) if outcome else "info"))
        if self._level_value(level_name) < self.level:
            return
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": level_name,
            "event": event,
            "run_id": self.run_id,
        }
        if phase is not None:
            entry["phase"] = phase
        if category_id is not None:
            entry["category_id"] = category_id
        if item_id is not None:
            entry["item_id"] = item_id
        if url is not None:
            entry["url"] = scrub_url(url)
        if duration_ms is not None:
            entry["duration_ms"] = int(duration_ms)
        if status is not None:
            entry["status"] = status
        if reason is not None:
            entry["reason"] = str(reason)[:MAX_REASON]
        bounded = _bound_payload(payload)
        if bounded:
            entry["payload"] = bounded
        try:
            self.logger.log(self._level_value(level_name), event, extra={"payload": entry})
        except Exception:
            # Best-effort auxiliary channel; authoritative tables are unaffected.
            return
        self.event_count += 1

    @staticmethod
    def _level_value(level_name: str) -> int:
        return {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "warn": logging.WARN,
            "error": logging.ERROR,
        }.get(level_name, logging.INFO)

    def close(self) -> None:
        for handler in list(self._handlers):
            try:
                handler.flush()
                handler.close()
            except Exception:
                pass
            self.logger.removeHandler(handler)
        self._handlers.clear()


def level_from_outcome(outcome: str | None) -> str:
    from .logschema import level_for_outcome

    return level_for_outcome(outcome or "info")
