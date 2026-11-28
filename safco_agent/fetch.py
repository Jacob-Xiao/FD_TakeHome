"""HTTP fetch policy: robots gate, host rate limit, retry, circuit integration.

Every network path (discovery, listing API, PDP) goes through ``FetchClient``
so that FR-14/FR-15/FR-20 cannot be bypassed. Browser navigations use the same
``RobotsGate`` through the Playwright route handler in ``navigator``.
"""

from __future__ import annotations

import random
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from .circuit import CircuitRegistry
from .config import CrawlConfig
from .models import AttemptRecord, FetchResult, ItemStatus, PageType
from .retry import backoff_delay, classify, is_neutral, parse_retry_after
from .storage import Storage
from .util import Clock, RobotsCheck, RobotsRules, is_pagination_url, iso, scrub_url


class HostRateLimiter:
    def __init__(self, per_second: float, clock: Clock) -> None:
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self.clock = clock
        self.next_allowed: dict[str, float] = {}

    def acquire(self, host: str) -> float:
        now = self.clock.monotonic()
        ready = self.next_allowed.get(host, now)
        wait = max(0.0, ready - now)
        if wait > 0:
            self.clock.sleep(wait)
        self.next_allowed[host] = self.clock.monotonic() + self.interval
        return wait


@dataclass
class RobotsCacheEntry:
    rules: RobotsRules | None
    status: int | None
    reason: str
    fetched_at: str


class RobotsGate:
    """RFC 9309 gate. 2xx parse, 404/410 allow all, anything else fails closed."""

    def __init__(self, clock: Clock, user_agent: str, enabled: bool = True, timeout: float = 20.0) -> None:
        self.clock = clock
        self.user_agent = user_agent
        self.enabled = enabled
        self.timeout = timeout
        self.cache: dict[str, RobotsCacheEntry] = {}
        self.checks: list[dict] = []
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def _origin(self, url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return parts.scheme, parts.netloc

    def _load(self, scheme: str, host: str) -> RobotsCacheEntry:
        if host in self.cache:
            return self.cache[host]
        url = f"{scheme}://{host}/robots.txt"
        entry: RobotsCacheEntry
        try:
            response = self._client.get(url)
            if 200 <= response.status_code < 300:
                entry = RobotsCacheEntry(
                    RobotsRules.parse(response.text, self.user_agent),
                    response.status_code,
                    "parsed",
                    iso(self.clock.now()) or "",
                )
            elif response.status_code in (404, 410):
                entry = RobotsCacheEntry(
                    RobotsRules([]), response.status_code, "absent_allow_all", iso(self.clock.now()) or ""
                )
            else:
                entry = RobotsCacheEntry(
                    None, response.status_code, "unavailable_fail_closed", iso(self.clock.now()) or ""
                )
        except Exception as exc:  # unknown rules: stop the affected path
            entry = RobotsCacheEntry(
                None, None, f"fetch_error_fail_closed:{type(exc).__name__}", iso(self.clock.now()) or ""
            )
        self.cache[host] = entry
        return entry

    def check(self, url: str) -> RobotsCheck:
        if not self.enabled:
            return RobotsCheck(True, "robots_disabled")
        scheme, host = self._origin(url)
        if not host:
            return RobotsCheck(False, "invalid_url")
        entry = self._load(scheme or "https", host)
        if entry.rules is None:
            result = RobotsCheck(False, entry.reason)
        else:
            result = entry.rules.check(url)
        self.checks.append(
            {"url": scrub_url(url), "host": host, "allowed": result.allowed, "reason": result.reason}
        )
        return result

    def report(self) -> dict:
        allowed = sum(1 for check in self.checks if check["allowed"])
        denied = sum(1 for check in self.checks if not check["allowed"])
        return {
            "checks": len(self.checks),
            "allowed": allowed,
            "denied": denied,
            "hosts": {
                host: {
                    "status": entry.status,
                    "reason": entry.reason,
                    "rules_loaded": entry.rules is not None,
                }
                for host, entry in self.cache.items()
            },
            "denied_examples": [c for c in self.checks if not c["allowed"]][:10],
        }


@dataclass
class _HttpOutcome:
    status_code: int | None
    text: str | None
    final_url: str | None
    headers: dict[str, str] = field(default_factory=dict)
    error: str | None = None


class FetchClient:
    def __init__(
        self,
        config: CrawlConfig,
        clock: Clock,
        storage: Storage,
        run_id: str,
        robots: RobotsGate,
        circuit: CircuitRegistry,
        deadline_wall: datetime,
        transport: httpx.BaseTransport | None = None,
        rng: random.Random | None = None,
        run_logger: Any | None = None,
    ) -> None:
        self.config = config
        self.clock = clock
        self.storage = storage
        self.run_id = run_id
        self.robots = robots
        self.circuit = circuit
        self.deadline_wall = deadline_wall
        self.run_logger = run_logger
        self.limiter = HostRateLimiter(config.http.rate_limit_per_host_per_second, clock)
        self.rng = rng or random.Random(config.run.seed)
        self.client = httpx.Client(
            timeout=config.run.request_timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": config.run.user_agent},
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    @staticmethod
    def host_of(url: str) -> str:
        return (urlsplit(url).hostname or "").lower()

    def _log_attempt(
        self,
        phase: str,
        url: str,
        attempt: int,
        outcome: str,
        status_code: int | None,
        reason: str | None,
        delay_ms: int,
        item_id: str | None,
        category_id: str | None,
        duration_ms: int = 0,
    ) -> None:
        self.storage.record_attempt(
            self.run_id,
            phase,
            scrub_url(url),
            attempt,
            outcome,
            status_code=status_code,
            reason=reason,
            delay_ms=delay_ms,
            item_id=item_id,
            category_id=category_id,
            now=self.clock.now(),
            duration_ms=duration_ms,
        )

    def _do_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: Any = None,
    ) -> _HttpOutcome:
        try:
            response = self.client.request(method, url, headers=headers, json=json_body, data=data)
            return _HttpOutcome(
                status_code=response.status_code,
                text=response.text,
                final_url=str(response.url),
                headers={k.lower(): v for k, v in response.headers.items()},
            )
        except Exception as exc:
            return _HttpOutcome(None, None, None, error=f"{type(exc).__name__}:{exc}")

    @staticmethod
    def _network_decision(error: str) -> tuple[str, str]:
        lowered = error.lower()
        if "certificate" in lowered or "cert_verify" in lowered or "cert verify" in lowered:
            return "failed", "tls_certificate_failed"
        if "timeout" in lowered or "connect" in lowered or "dns" in lowered or "name or service" in lowered or "reset" in lowered or "eof" in lowered or "handshake" in lowered:
            return "retry", "transient_network"
        return "failed", "network_error"

    def fetch(
        self,
        phase: str,
        url: str,
        category_id: str,
        item_id: str | None = None,
        allow_retry: bool = True,
        probe_scope: str | None = None,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> FetchResult:
        host = self.host_of(url)
        started = self.clock.monotonic()

        def elapsed_ms() -> int:
            return int((self.clock.monotonic() - started) * 1000)

        def log(*args, **kwargs):
            kwargs["duration_ms"] = elapsed_ms()
            self._log_attempt(*args, **kwargs)

        circuit_mark = len(self.circuit.events)

        def result(**kwargs) -> FetchResult:
            self._persist_circuit_events(circuit_mark)
            kwargs.setdefault("duration_ms", elapsed_ms())
            item = FetchResult(**kwargs)
            if self.run_logger is not None:
                self.run_logger.event(
                    "request_terminal",
                    outcome=item.outcome,
                    phase=phase,
                    category_id=category_id,
                    item_id=item_id,
                    url=url,
                    duration_ms=item.duration_ms,
                    status=item.reason,
                    reason=item.reason,
                    payload={"status_code": item.status_code, "logical_attempts": len(item.attempts)},
                )
            return item

        if is_pagination_url(url):
            # P0: the site's Next is a navigation to ?page=N (robots-denied);
            # ?p/?product_list_limit are not compliant full-list entries.
            log(phase, url, 0, "robots_denied", None, "pagination_disallowed", 0, item_id, category_id)
            self.storage.add_event(
                self.run_id, "phase", status="pagination_disallowed",
                reason="pagination_disallowed", category_id=category_id,
                url_scrubbed=scrub_url(url), now=self.clock.now(),
            )
            return result(ok=False, outcome="robots_denied", url=url, reason="pagination_disallowed")

        checks = self.robots.check(url)
        if not checks.allowed:
            log(phase, url, 0, "robots_denied", None, checks.reason, 0, item_id, category_id)
            self.storage.add_event(
                self.run_id, "request", status="robots_denied", reason=checks.reason,
                category_id=category_id, url_scrubbed=scrub_url(url), now=self.clock.now(),
            )
            return result(ok=False, outcome="robots_denied", url=url, reason=checks.reason)

        gate = self.circuit.preflight(host, category_id, self.clock.now())
        if not gate.allow:
            if gate.reason == "host_open":
                # Host pause: wait for cooldown, then run the single probe.
                if not self._wait_for_probe(host, category_id):
                    return result(ok=False, outcome="circuit_open", url=url, reason=gate.reason)
            elif gate.reason in (
                "host_half_open_probe_pending",
                "category_half_open_probe_pending",
            ):
                pass  # the single probe path below is allowed to proceed
            else:
                log(phase, url, 0, "circuit_open", None, gate.reason, 0, item_id, category_id)
                return result(ok=False, outcome="circuit_open", url=url, reason=gate.reason)

        scope = probe_scope
        epoch = self.circuit.epoch_for(host, category_id)
        if scope is None:
            host_rec = self.circuit.host_record(host)
            cat_rec = self.circuit.category_record(category_id)
            if host_rec.state == "half-open":
                scope = "host"
            elif cat_rec.state == "half-open":
                scope = "category"
        if scope:
            probe_epoch, reason = self.circuit.acquire_probe(
                scope, host if scope == "host" else category_id, host, category_id, self.clock.now()
            )
            if probe_epoch is None:
                log(phase, url, 0, "circuit_open", None, reason, 0, item_id, category_id)
                return result(ok=False, outcome="circuit_open", url=url, reason=reason)
            epoch = probe_epoch
            allow_retry = False

        attempts: list[AttemptRecord] = []
        max_attempts = 1 if scope else max(1, self.config.http.max_attempts)
        decision = "failed"
        last_status: int | None = None
        last_text: str | None = None
        last_final: str | None = None
        last_error: str | None = None
        for attempt in range(1, max_attempts + 1):
            self.limiter.acquire(host)
            outcome = self._do_request(method, url, headers=headers, json_body=json_body)
            if outcome.error:
                kind, reason = self._network_decision(outcome.error)
                log(phase, url, attempt, kind, None, reason, 0, item_id, category_id)
                last_error = outcome.error
                if kind == "retry" and attempt < max_attempts:
                    delay = backoff_delay(attempt, self.config.http, self.rng)
                    log(phase, url, attempt, "backoff", None, reason, int(delay * 1000), item_id, category_id)
                    if self.run_logger is not None:
                        self.run_logger.event(
                            "request_attempt", level="debug", outcome="backoff", phase=phase,
                            category_id=category_id, item_id=item_id, url=url,
                            duration_ms=elapsed_ms(), status=reason,
                            payload={"attempt": attempt, "delay_ms": int(delay * 1000)},
                        )
                    self.clock.sleep(delay)
                    continue
                decision = "failed"
                break

            last_status = outcome.status_code
            last_text = outcome.text
            last_final = outcome.final_url
            verdict = classify(
                outcome.status_code or 0,
                outcome.headers,
                outcome.text,
                outcome.final_url,
                self.clock.now(),
                self.config.http,
            )
            decision = verdict.kind
            if verdict.kind == "success":
                log(phase, url, attempt, "success", outcome.status_code, verdict.reason, 0, item_id, category_id)
                break
            if verdict.kind == "retry":
                log(phase, url, attempt, "retry", outcome.status_code, verdict.reason, 0, item_id, category_id)
                if attempt < max_attempts:
                    delay = backoff_delay(attempt, self.config.http, self.rng)
                    log(phase, url, attempt, "backoff", outcome.status_code, verdict.reason, int(delay * 1000), item_id, category_id)
                    if self.run_logger is not None:
                        self.run_logger.event(
                            "request_attempt", level="debug", outcome="backoff", phase=phase,
                            category_id=category_id, item_id=item_id, url=url,
                            duration_ms=elapsed_ms(), status=verdict.reason,
                            payload={"attempt": attempt, "delay_ms": int(delay * 1000)},
                        )
                    self.clock.sleep(delay)
                    continue
                decision = "failed"
                break
            if verdict.kind == "defer":
                retry_at = parse_retry_after(
                    outcome.headers.get("retry-after"), self.clock.now(), self.config.http.retry_after_cap_seconds
                )
                retry_at = min(retry_at, self.deadline_wall) if retry_at else self.deadline_wall
                log(phase, url, attempt, "deferred", outcome.status_code, verdict.reason, 0, item_id, category_id)
                return result(
                    ok=False,
                    outcome="deferred",
                    url=url,
                    final_url=last_final,
                    status_code=outcome.status_code,
                    retry_at=retry_at,
                    reason=verdict.reason,
                    attempts=attempts,
                )
            # gone / blocked / failed terminate immediately
            log(phase, url, attempt, verdict.kind, outcome.status_code, verdict.reason, 0, item_id, category_id)
            break

        now = self.clock.now()
        if decision == "success":
            self.circuit.record_success(host, category_id, epoch, now)
            if scope:
                closed = self.circuit.record_probe(scope, host if scope == "host" else category_id, host, category_id, epoch, True, now)
                self.storage.add_event(
                    self.run_id, "circuit", status="probe_success", scope=scope,
                    reason="probe_success", payload={"closed_categories": closed}, now=now,
                )
            return result(
                ok=True,
                outcome="success",
                url=url,
                final_url=last_final,
                status_code=last_status,
                text=last_text,
                page_type=PageType.UNKNOWN,
                attempts=attempts,
            )

        if decision == "gone":
            self.circuit.record_neutral(host, category_id, epoch)
            if scope:
                self.circuit.record_probe(scope, host if scope == "host" else category_id, host, category_id, epoch, True, now,
                                          detail={"status": last_status, "note": "4xx_probe_counts_as_recovered"})
            return result(ok=False, outcome="gone", url=url, status_code=last_status, reason=f"http_{last_status}")

        if decision == "blocked":
            self.circuit.record_block(host, category_id, now, reason=f"http_{last_status}")
            self.storage.add_event(
                self.run_id, "circuit", status="blocked", reason=f"http_{last_status}",
                scope="host+category", category_id=category_id, url_scrubbed=scrub_url(url), now=now,
            )
            if scope:
                self.circuit.record_probe(scope, host if scope == "host" else category_id, host, category_id, epoch, False, now)
            return result(ok=False, outcome="blocked", url=url, status_code=last_status, reason=f"http_{last_status}")

        # failed
        if scope:
            # Probe outcomes never touch normal consecutive-failure counters.
            probe_success = last_status is not None and last_status not in (403, 429) and not (500 <= last_status < 600)
            self.circuit.record_probe(
                scope, host if scope == "host" else category_id, host, category_id, epoch,
                probe_success, now, detail={"status": last_status},
            )
        else:
            neutral = last_status in (400, 401)
            if neutral:
                self.circuit.record_neutral(host, category_id, epoch)
            else:
                self.circuit.record_failure(host, category_id, epoch, now, reason=last_error or f"http_{last_status}")
        return result(
            ok=False,
            outcome="failed",
            url=url,
            status_code=last_status,
            reason=last_error or f"http_{last_status}",
        )

    def _persist_circuit_events(self, mark: int) -> None:
        for event in self.circuit.events[mark:]:
            self.storage.add_event(
                self.run_id,
                "circuit",
                status=event.kind,
                reason=event.reason,
                scope=event.scope,
                category_id=event.key if event.scope == "category" else None,
                payload={"key": event.key, **event.detail},
                now=event.at,
            )

    def _wait_for_probe(self, host: str, category_id: str) -> bool:
        record = self.circuit.host_record(host)
        if record.state == "open" and record.open_until:
            wait = (record.open_until - self.clock.now()).total_seconds()
            remaining_budget = (self.deadline_wall - self.clock.now()).total_seconds()
            if wait > remaining_budget:
                return False
            if wait > 0:
                self.clock.sleep(wait)
            self.circuit.tick(self.clock.now())
        return self.circuit.host_record(host).state == "half-open"

    def request_json(
        self,
        phase: str,
        url: str,
        category_id: str,
        method: str = "POST",
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        item_id: str | None = None,
    ) -> FetchResult:
        return self.fetch(
            phase,
            url,
            category_id,
            item_id=item_id,
            allow_retry=True,
            method=method,
            headers=headers,
            json_body=json_body,
        )
