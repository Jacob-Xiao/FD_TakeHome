from __future__ import annotations

from datetime import timedelta

from safco_agent.config import CrawlConfig
from safco_agent.models import CategoryRef, ItemStatus
from safco_agent.orchestrator import Orchestrator
from safco_agent.storage import Storage
from safco_agent.util import FakeClock, iso

from tests.conftest import FakeNavigator, StubFetcher, category_refs, make_config


def make_orchestrator(tmp_path, clock=None):
    config = make_config(tmp_path)
    clock = clock or FakeClock()
    orchestrator = Orchestrator(
        config, clock=clock, navigator=FakeNavigator({}), fetcher=StubFetcher({}, clock)
    )
    now = clock.now()
    orchestrator.run_id = "run-review"
    orchestrator.storage.create_run(
        orchestrator.run_id, config.snapshot(), now, now + timedelta(hours=1), 3600, "test"
    )
    for category in category_refs():
        orchestrator.storage.upsert_category(category, now)
        orchestrator.storage.start_run_category(orchestrator.run_id, category, "fixture")
    orchestrator._setup(False)
    orchestrator.deadline_wall = now + timedelta(hours=1)
    orchestrator.deadline_mono = clock.monotonic() + 3600
    return orchestrator


def add_item(storage: Storage, run_id: str, item_id: str, category_id: str = "gloves") -> None:
    storage.add_item(
        run_id,
        {
            "item_id": item_id,
            "category_id": category_id,
            "target_ref": f"u_{item_id}",
            "url": f"https://www.safcodental.com/product/{item_id}",
            "page": 1,
            "position": 1,
        },
        FakeClock().now(),
    )


def test_d2_denominator_excludes_neutral_gone_and_robots(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    clock = FakeClock()
    storage.create_run("run-1", config.snapshot(), clock.now(), clock.now(), 3600, "test")
    category = CategoryRef(category_id="gloves", url="https://www.safcodental.com/catalog/gloves", name="Gloves")
    storage.upsert_category(category, clock.now())
    storage.start_run_category("run-1", category, "test")
    statuses = {
        "i-ok": (ItemStatus.OK, []),
        "i-500": (ItemStatus.FAILED, ["http_500"]),
        "i-400": (ItemStatus.FAILED, ["http_400_neutral"]),
        "i-robots": (ItemStatus.BLOCKED, ["blocked", "robots_denied"]),
        "i-gone": (ItemStatus.GONE, ["gone"]),
    }
    for item_id, (status, reasons) in statuses.items():
        add_item(storage, "run-1", item_id)
        storage.update_item("run-1", item_id, status, reasons, now=clock.now())
    progress = storage.detail_progress("run-1")
    assert progress["terminated"] == 2  # ok + genuine 5xx failure
    assert progress["failures"] == 1
    storage.close()


def test_d3_when_every_pending_item_is_category_blocked(tmp_path):
    orchestrator = make_orchestrator(tmp_path)
    add_item(orchestrator.storage, orchestrator.run_id, "item-a")
    for _ in range(5):
        orchestrator.circuit.record_failure(
            "www.safcodental.com", "gloves", orchestrator.circuit.epoch_for("www.safcodental.com", "gloves")
        )
    assert orchestrator.circuit.category_record("gloves").state == "open"
    assert orchestrator.circuit.host_record("www.safcodental.com").state == "closed"
    assert orchestrator._evaluate() == 3
    orchestrator.storage.close()


def test_mixed_queue_with_one_runnable_category_is_not_d3(tmp_path):
    orchestrator = make_orchestrator(tmp_path)
    add_item(orchestrator.storage, orchestrator.run_id, "item-a", "gloves")
    add_item(orchestrator.storage, orchestrator.run_id, "item-b", "sutures-surgical-products")
    for _ in range(5):
        orchestrator.circuit.record_failure(
            "www.safcodental.com", "gloves", orchestrator.circuit.epoch_for("www.safcodental.com", "gloves")
        )
    assert orchestrator.circuit.category_record("gloves").state == "open"
    assert orchestrator._evaluate() == 0
    orchestrator.storage.close()


def test_future_retry_at_is_not_consumed_by_next_run(tmp_path):
    orchestrator = make_orchestrator(tmp_path)
    now = orchestrator.clock.now()
    orchestrator.storage.replace_pending_backfill(
        [
            {
                "item_id": "future",
                "target_ref": "u_future",
                "url": "https://www.safcodental.com/product/future",
                "category_id": "gloves",
                "attempts": 1,
                "backfill_count": 0,
                "retry_at": iso(now + timedelta(hours=2)),
                "reason": "http_429_retry_after",
                "first_seen_run": "run-old",
            },
            {
                "item_id": "ready",
                "target_ref": "u_ready",
                "url": "https://www.safcodental.com/product/ready",
                "category_id": "gloves",
                "attempts": 1,
                "backfill_count": 0,
                "retry_at": iso(now - timedelta(minutes=1)),
                "reason": "http_429_retry_after",
                "first_seen_run": "run-old",
            },
        ],
        now,
    )
    orchestrator.backfill_queue = {row["item_id"]: row for row in orchestrator.storage.pending_backfill_rows()}
    orchestrator._consume_pending_backfill(category_refs())
    items = {item["item_id"] for item in orchestrator.storage.get_items(orchestrator.run_id)}
    assert "ready" in items
    assert "future" not in items
    assert "future" in {row["item_id"] for row in orchestrator.storage.pending_backfill_rows()}
    orchestrator.storage.close()


def test_second_checkpoint_failure_preserves_first_manifest(tmp_path):
    config = make_config(tmp_path)
    storage = Storage(config.db_file())
    clock = FakeClock()
    storage.create_run("run-1", config.snapshot(), clock.now(), clock.now(), 3600, "test")
    category = CategoryRef(category_id="gloves", url="https://www.safcodental.com/catalog/gloves", name="Gloves")
    storage.upsert_category(category, clock.now())
    storage.start_run_category("run-1", category, "test")
    add_item(storage, "run-1", "item-1")
    entries = [
        {
            "item_id": "item-1",
            "target_ref": "u_item-1",
            "url": "https://www.safcodental.com/product/item-1",
            "status": "pending",
            "reasons": [],
            "attempts": 0,
            "retry_at": None,
            "source": "listing",
            "degradation_level": 0,
        }
    ]
    first = config.output_path() / "manifest_first.json"
    second = config.output_path() / "manifest_second.json"
    storage.checkpoint(
        "run-1", circuit_rows=[], meta={"epoch": 0}, pending_rows=[], manifest_entries=entries,
        manifest_path=first, run_status="partial", degradation={"degradation_level": 0}, now=clock.now(),
    )
    storage.conn.execute(
        """CREATE TRIGGER fail_manifest BEFORE INSERT ON run_manifests
           BEGIN SELECT RAISE(ABORT, 'boom'); END;"""
    )
    try:
        storage.checkpoint(
            "run-1", circuit_rows=[], meta={"epoch": 1}, pending_rows=[], manifest_entries=entries,
            manifest_path=second, run_status="partial", degradation={"degradation_level": 0}, now=clock.now(),
        )
    except Exception:
        pass
    assert first.exists()
    assert not second.exists()
    storage.close()
