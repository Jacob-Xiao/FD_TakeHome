from __future__ import annotations

import io
import json
from contextlib import redirect_stdout

import httpx

from safco_agent.circuit import CircuitRegistry
from safco_agent.cli import main
from safco_agent.fetch import FetchClient, RobotsGate
from safco_agent.logschema import EVENT_KINDS, OUTCOMES, PHASES, level_for_outcome
from safco_agent.orchestrator import Orchestrator
from safco_agent.runlog import RunLogger
from safco_agent.storage import Storage
from safco_agent.util import FakeClock

from tests.conftest import FakeNavigator, StubFetcher, card, make_config, read_fixture


def seed_run(storage: Storage, config, run_id: str = "run-log") -> None:
    clock = FakeClock()
    storage.create_run(run_id, config.snapshot(), clock.now(), clock.now(), 3600, "test")


def test_log_schema_enums_and_level_mapping():
    assert {
        "success",
        "retry",
        "backoff",
        "deferred",
        "robots_denied",
        "circuit_open",
        "blocked",
        "gone",
        "failed",
        "skipped",
    } <= OUTCOMES
    assert {"discovery", "listing", "detail", "enrichment", "export"} <= PHASES
    assert {"phase", "circuit", "degradation", "backfill", "llm"} <= EVENT_KINDS
    assert level_for_outcome("success") == "info"
    assert level_for_outcome("retry") == "warn"
    assert level_for_outcome("backoff") == "warn"
    assert level_for_outcome("deferred") == "warn"
    assert level_for_outcome("circuit_open") == "warn"
    assert level_for_outcome("failed") == "error"
    assert level_for_outcome("blocked") == "error"
    assert level_for_outcome("gone") == "error"
    assert level_for_outcome("robots_denied") == "error"


def test_run_logger_writes_redacted_jsonl(tmp_path):
    config = make_config(tmp_path)
    logger = RunLogger(config, "run-log", clock=FakeClock())
    logger.event(
        "attempt",
        phase="detail",
        category_id="gloves",
        item_id="i-1",
        url="https://www.safcodental.com/product/x?SID=secret&token=abc&q=ok",
        duration_ms=42,
        status="failed",
        reason="x" * 300,
        payload={"note": "ok"},
    )
    logger.close()
    path = logger.path
    assert path == tmp_path / "runs" / "run-log" / "logs" / "crawl.log"
    assert path.exists()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    entry = lines[0]
    assert entry["run_id"] == "run-log"
    assert entry["phase"] == "detail"
    assert entry["duration_ms"] == 42
    assert "SID=***" in entry["url"]
    assert "token=***" in entry["url"]
    assert "secret" not in entry["url"] and "abc" not in entry["url"]
    assert "headers" not in entry
    assert "body" not in entry
    assert "cookie" not in entry
    assert len(entry["reason"]) <= 200
    assert entry["payload"]["note"] == "ok"


def test_storage_duration_event_kinds_and_logging_stats(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed_run(storage, config)
    storage.record_attempt(
        "run-log", "detail", "https://www.safcodental.com/product/x", 1, "success",
        status_code=200, duration_ms=15,
    )
    storage.record_attempt(
        "run-log", "detail", "https://www.safcodental.com/product/x", 1, "retry",
        status_code=503, duration_ms=25,
    )
    storage.add_event("run-log", "request", status="robots_denied")
    storage.add_event("run-log", "enrichment", status="failed")
    rows = storage.conn.execute(
        "SELECT attempt, outcome, duration_ms FROM request_attempts ORDER BY id"
    ).fetchall()
    assert rows[0]["duration_ms"] == 15
    assert rows[1]["duration_ms"] == 25
    kinds = [row["kind"] for row in storage.conn.execute("SELECT kind FROM run_events").fetchall()]
    assert set(kinds) <= EVENT_KINDS
    assert "request" not in kinds and "enrichment" not in kinds
    stats = storage.logging_stats("run-log")
    assert stats["request_attempts"] == 2
    assert stats["by_phase"]["detail"] == 2
    assert stats["by_outcome"]["success"] == 1
    assert stats["by_outcome"]["retry"] == 1
    assert stats["duration_ms"]["max"] == 25
    assert stats["run_events"] == 2
    assert stats["by_kind"]["phase"] == 2
    assert stats["truncated"] is False
    storage.close()


def test_attempt_limit_truncates_and_flags(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file(), max_attempt_rows_per_run=5)
    seed_run(storage, config)
    for index in range(10):
        storage.record_attempt(
            "run-log", "detail", "https://www.safcodental.com/product/x", 1, "success",
            status_code=200, duration_ms=index,
        )
    assert storage.conn.execute("SELECT COUNT(*) n FROM request_attempts").fetchone()["n"] == 5
    assert storage.attempts_truncated("run-log") is True
    assert storage.logging_stats("run-log")["truncated"] is True
    storage.close()


def test_logs_cli_filters_jsonl(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed_run(storage, config)
    storage.record_attempt("run-log", "detail", "https://www.safcodental.com/product/a", 1, "success", status_code=200, duration_ms=11)
    storage.record_attempt("run-log", "detail", "https://www.safcodental.com/product/b", 1, "retry", status_code=503, duration_ms=22)
    storage.record_attempt("run-log", "discovery", "https://www.safcodental.com/sitemap.xml", 1, "failed", status_code=500, duration_ms=33)
    storage.close()
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        rc = main([
            "logs", "--run-id", "run-log", "--db", str(config.db_file()),
            "--phase", "detail", "--outcome", "retry",
        ])
    assert rc == 0
    lines = [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["phase"] == "detail"
    assert lines[0]["outcome"] == "retry"
    assert lines[0]["duration_ms"] == 22
    assert lines[0]["url_scrubbed"].endswith("/product/b")


def test_report_cli_returns_summary_without_mutation(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    seed_run(storage, config)
    storage.record_attempt("run-log", "detail", "https://www.safcodental.com/product/a", 1, "success", status_code=200, duration_ms=11)
    storage.add_event("run-log", "phase", status="discovery")
    storage.close()
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        rc = main(["report", "--run-id", "run-log", "--db", str(config.db_file())])
    assert rc == 0
    summary = json.loads(buffer.getvalue())
    assert summary["run_id"] == "run-log"
    assert summary["status"] == "running"
    assert summary["http"]["attempts"] == 1
    assert summary["logging"]["request_attempts"] == 1
    storage = Storage(config.db_file())
    assert storage.conn.execute("SELECT COUNT(*) n FROM request_attempts").fetchone()["n"] == 1
    storage.close()


def test_fetch_records_cumulative_duration_apart_from_backoff(tmp_path):
    config = make_config(tmp_path)
    config.http = config.http.model_copy(update={"max_attempts": 2})
    clock = FakeClock()
    storage = Storage(config.db_file())
    storage.create_run(
        "run-fetch", config.snapshot(), clock.now(), clock.now(), 3600, "test"
    )
    circuit = CircuitRegistry(config.circuit, clock)
    robots = RobotsGate(clock, config.run.user_agent, enabled=False)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, text="ok")

    fetcher = FetchClient(
        config, clock, storage, "run-fetch", robots, circuit,
        clock.now(), transport=httpx.MockTransport(handler),
    )
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "success"
    rows = storage.conn.execute(
        "SELECT attempt, outcome, duration_ms, delay_ms FROM request_attempts ORDER BY id"
    ).fetchall()
    assert len(rows) == 3  # retry, explicit backoff, success
    assert rows[0]["outcome"] == "retry"
    assert rows[0]["duration_ms"] is not None
    assert rows[1]["outcome"] == "backoff"
    assert rows[1]["delay_ms"] > 0
    assert rows[2]["outcome"] == "success"
    assert rows[2]["duration_ms"] >= rows[1]["duration_ms"] >= rows[0]["duration_ms"]
    # delay_ms belongs only to the explicit backoff row; duration_ms is cumulative
    assert rows[0]["delay_ms"] == 0 and rows[2]["delay_ms"] == 0
    fetcher.close()
    storage.close()


def test_end_to_end_creates_auxiliary_log_and_report_section(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    url = "https://www.safcodental.com/product/demo-nitrile-gloves"
    cards = {"gloves": [card(url, "Demo Nitrile Gloves")]}
    response = {
        url: __import__("safco_agent.models", fromlist=["FetchResult"]).FetchResult(
            ok=True, outcome="success", url=url, status_code=200,
            text=read_fixture("pdp_grouped.html"), final_url=url,
        )
    }
    orchestrator = Orchestrator(
        config, clock=clock, navigator=FakeNavigator(cards), fetcher=StubFetcher(response, clock)
    )
    result = orchestrator.crawl()
    log_path = config.log_file(result["run_id"])
    assert log_path.exists()
    entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # Stable bytes across platforms: the JSONL log must use LF, never CRLF.
    assert b"\r\n" not in log_path.read_bytes()
    assert any(entry.get("event") == "run_start" for entry in entries)
    assert any(entry.get("event") == "detail_terminal" for entry in entries)
    assert all(entry.get("run_id") == result["run_id"] for entry in entries)
    logging_report = result["report"]["logging"]
    # v1.12 path hygiene (FR-30 / AC-20): report paths are project-relative.
    assert logging_report["file"] == log_path.relative_to(tmp_path).as_posix()
    assert not __import__("pathlib").Path(logging_report["file"]).is_absolute()
    assert logging_report["file_enabled"] is True
    assert logging_report["retention_days"] == 30
    assert logging_report["max_attempt_rows_per_run"] == 200000
    assert logging_report["auxiliary_text_log"] == "non_authoritative"
    assert logging_report["authority"] == "sqlite:request_attempts+run_events"
    assert "request_attempts" in logging_report
    orchestrator.storage.close()


def test_run_logger_rotates_and_can_be_disabled(tmp_path):
    config = make_config(tmp_path)
    config.logging = config.logging.model_copy(update={"max_bytes": 300, "backup_count": 2})
    logger = RunLogger(config, "run-rotate", clock=FakeClock())
    for index in range(12):
        logger.event("fixture", payload={"index": index, "pad": "x" * 120})
    logger.close()
    log_dir = tmp_path / "runs" / "run-rotate" / "logs"
    files = sorted(path.name for path in log_dir.glob("crawl.log*"))
    assert "crawl.log" in files
    assert any(name.endswith(".1") for name in files)

    disabled = make_config(tmp_path / "disabled")
    disabled.logging = disabled.logging.model_copy(update={"file_enabled": False})
    silent = RunLogger(disabled, "run-silent", clock=FakeClock())
    silent.event("run_start", phase="discovery", status="running")
    silent.close()
    assert silent.path is None
    assert not (tmp_path / "disabled" / "runs" / "run-silent").exists()


def test_circuit_events_are_persisted_in_run_events(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    storage = Storage(config.db_file())
    storage.create_run("run-circuit", config.snapshot(), clock.now(), clock.now(), 3600, "test")
    circuit = CircuitRegistry(config.circuit, clock)
    robots = RobotsGate(clock, config.run.user_agent, enabled=False)
    fetcher = FetchClient(
        config, clock, storage, "run-circuit", robots, circuit, clock.now(),
        transport=httpx.MockTransport(lambda request: httpx.Response(403, text="Just a moment...")),
    )
    result = fetcher.fetch("detail", "https://www.safcodental.com/product/x", "gloves")
    assert result.outcome == "blocked"
    rows = storage.conn.execute(
        "SELECT kind, status, scope, reason FROM run_events WHERE run_id='run-circuit' ORDER BY id"
    ).fetchall()
    assert rows, "circuit transitions must be persisted for AC-12"
    assert all(row["kind"] == "circuit" for row in rows)
    assert any(row["status"] == "open" for row in rows)
    assert {row["scope"] for row in rows} >= {"host", "category"}
    fetcher.close()
    storage.close()


def test_degradation_event_is_persisted_in_run_events(tmp_path):
    config = make_config(tmp_path)
    clock = FakeClock()
    orchestrator = Orchestrator(
        config, clock=clock, navigator=FakeNavigator({}), fetcher=StubFetcher({}, clock)
    )
    orchestrator.run_id = "run-degrade"
    orchestrator.storage.create_run(
        orchestrator.run_id, config.snapshot(), clock.now(), clock.now(), 3600, "test"
    )
    orchestrator._setup(False)
    orchestrator.deadline_mono = clock.monotonic() + 10  # < 20% of the 3600s budget
    assert orchestrator._evaluate() == 3
    row = orchestrator.storage.conn.execute(
        "SELECT kind, status, reason FROM run_events WHERE run_id='run-degrade' AND kind='degradation'"
    ).fetchone()
    assert row is not None
    assert row["status"] == "D3"
    assert row["reason"]
    orchestrator.storage.close()
