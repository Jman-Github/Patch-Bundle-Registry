"""Per-publisher D1 write pacing and numeric server metrics."""

import hashlib
import json
import math
import os
import random
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from scripts.history_files import atomic_write

_SLOW_BATCHES = 3
_CLEAN_BATCHES = 2


def _valid_floor(value):
    return type(value) in (int, float) and value in (0.25, 0.5, 1, 2, 4)


def _read_cooldown(path):
    saved = json.loads(path.read_bytes())
    # Baseline cooldowns and older runners store just the numeric deadline.
    deadline, floor = saved, 0.25
    if isinstance(saved, dict):
        deadline, floor = saved.get("deadline"), saved.get("overload_interval")
    if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline < 0:
        raise ValueError
    if not _valid_floor(floor):
        raise ValueError
    return deadline, floor


class D1CooldownPending(RuntimeError):
    """A prior step's deadline exceeds the wait budget. No query was sent."""


class ReplayableWrite(str):
    """A fixed publisher mutation safe to repeat with identical bindings."""


class BulkWrite(ReplayableWrite):
    """Only for replayable catalog insert, repair and expiration templates."""


class VerificationRead(str):
    """A full verification scan page or body batch, not a write replay grant."""


def _persist(path, data=None):
    # Runner files are hints for the next step, never the outcome of a D1 call.
    try:
        if data is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write(path, data)
    except OSError:
        action = "clear" if data is None else "save"
        print(f"::warning::Could not {action} D1 {path.suffix[1:]} for the next step", flush=True)


class WritePressure:
    """One serial D1 publisher. No background probes or retry loop here."""

    def __init__(self, database=None):
        self.interval = 0.25
        self.overload_interval = 0.25
        self.last_overloaded_batch = None
        self.burst_until = 0.0
        self.last_finish = None
        self.slow = self.clean = self.congested = 0
        self.open_until = None
        self.pause_pending = False
        self.transient = False
        self.terminal_transient = False
        self.cleanup = False
        self.inherited_deferral = False
        self.circuit_path = None
        runner = os.getenv("RUNNER_TEMP")
        scope = (
            os.getenv("GITHUB_RUN_ID", ""), os.getenv("GITHUB_RUN_ATTEMPT", ""),
            os.getenv("GITHUB_JOB", ""), database,
        )
        if runner and isinstance(database, str) and all(scope):
            # Serial steps on one runner share a monotonic clock. Never copy
            # this deadline into the resumable catalog or a later run.
            key = hashlib.sha256("\0".join(scope).encode()).hexdigest()
            self.circuit_path = Path(runner) / f"catalog-d1-{key}.cooldown"
        self.restore_pending = self.circuit_path is not None
        self.pacing_saved_ns = 0
        self.inherited_pacing = self._restore_pacing()

    @property
    def retry_floor(self):
        return max(self.interval, self.overload_interval)

    @property
    def defer_retention(self):
        return (
            self.inherited_deferral or self.retry_floor > 0.25
            or self.congested > 0 or self.open_until is not None
        )

    def save_pacing(self):
        if self.circuit_path is None:
            return
        path = self.circuit_path.with_suffix(".pacing")
        snapshot = self.pacing_snapshot()
        _persist(path, json.dumps(snapshot).encode() if snapshot else None)

    def pacing_snapshot(self):
        if not self.defer_retention and not self.slow:
            return None
        return {
            "saved_ns": time.monotonic_ns(),
            "interval": self.interval, "overload_interval": self.overload_interval,
            "congested": self.congested, "last_finish": self.last_finish,
            "slow": self.slow, "clean": self.clean, "defer": self.defer_retention,
        }

    def restore_handoff(self, receipt):
        # Serial steps share a monotonic clock. A failed runner replacement
        # leaves a valid but older file; later clean samples can supersede us.
        snapshot = receipt.get("pacing")
        if isinstance(snapshot, dict) and self._restore_pacing(snapshot):
            return
        if not self.inherited_pacing or receipt["interval"] > self.retry_floor:
            self.congested = receipt["congested"]
            self.interval = max(self.interval, min(4, receipt["interval"]))
            self.slow = self.clean = 0

    def _restore_pacing(self, saved=None):
        try:
            if saved is None:
                if self.circuit_path is None:
                    return False
                saved = json.loads(self.circuit_path.with_suffix(".pacing").read_bytes())
            # Validate the whole snapshot before changing any in-memory state.
            if not isinstance(saved, dict) or not isinstance(saved.get("defer"), bool):
                raise ValueError
            saved_ns = saved.get("saved_ns", 0)
            if type(saved_ns) is not int or not 0 <= saved_ns <= time.monotonic_ns():
                raise ValueError
            if saved_ns < self.pacing_saved_ns:
                return True
            for key in ("slow", "clean", "congested"):
                if type(saved[key]) is not int or saved[key] < 0:
                    raise ValueError
            # Both floors only double or halve between the baseline and cap.
            for key in ("interval", "overload_interval"):
                if not _valid_floor(saved[key]):
                    raise ValueError
            finish = saved["last_finish"]
            if finish is not None and (
                type(finish) not in (int, float) or not math.isfinite(finish) or finish < 0
            ):
                raise ValueError
            # Only partial streaks survive observe(). A retry clears both.
            slow, clean = saved["slow"], saved["clean"]
            if slow >= _SLOW_BATCHES or clean >= _CLEAN_BATCHES:
                raise ValueError
            if clean and (slow or saved["interval"] == 0.25 or saved["overload_interval"] == 4):
                raise ValueError
            if saved["congested"] and (slow or clean):
                raise ValueError
            # Without deferral, save_pacing only retains a baseline slow streak.
            if not saved["defer"] and (
                not slow or max(saved["interval"], saved["overload_interval"]) > 0.25
            ):
                raise ValueError
        except FileNotFoundError:
            return False
        except (OSError, ValueError, KeyError, OverflowError, RecursionError):
            print("::warning::Could not restore D1 pacing from the previous step", flush=True)
            return False
        # Clean publication batches can lower the pacing floor, but leave
        # optional retention for another run. The circuit owns its deadline.
        self.pacing_saved_ns = saved_ns
        self.inherited_deferral = saved["defer"]
        self.slow, self.clean = slow, clean
        self.interval = saved["interval"]
        self.overload_interval = saved["overload_interval"]
        self.congested = saved["congested"]
        self.last_finish = min(finish, time.monotonic()) if finish is not None else None
        return True

    def overloaded(self):
        # Count distinct requests, not multiple retries of one batch. Two quick
        # successes otherwise undo pacing during repeated staging and cleanup.
        now = time.monotonic()
        if not self.transient:
            if self.last_overloaded_batch is not None and now - self.last_overloaded_batch < 60:
                self.burst_until = now + 60
            self.last_overloaded_batch = now
        self.transient = True
        self.overload_interval = min(4.0, max(1.0, self.overload_interval * 2))
        self.last_finish = now
        return self.last_finish

    def retry_delay(self, attempt, requested, retryable, *, overloaded=False):
        previous = self.overload_interval
        received = self.overloaded() if overloaded else time.monotonic()
        self.transient = True
        self.terminal_transient = not retryable or requested > 60
        if self.terminal_transient:
            delay = max(60, requested)
        elif overloaded:
            # Allow a full resource window and preserve jitter at saturation.
            floor = max(requested, min(45, 11 * 2**attempt))
            spread = min(60 - floor, floor / 2)
            delay = floor + random.uniform(0, spread)  # noqa: S311
        else:
            backoff = 2**attempt + random.uniform(0, 1)  # noqa: S311
            delay = max(requested, backoff, self.retry_floor)
        # A killed runner skips query()'s finally block. Save before diagnostics.
        self.save_deadline(received + delay)
        if self.slow or self.clean or self.overload_interval != previous:
            self.slow = self.clean = 0
            self.save_pacing()
        return delay

    def save_deadline(self, deadline):
        # Huge numeric Retry-After values parse as infinity, which the next step rejects.
        self.open_until = min(sys.float_info.max, max(self.open_until or 0, deadline))
        if self.circuit_path is not None:
            if self.overload_interval == 0.25:
                _persist(self.circuit_path, str(self.open_until).encode())
                return
            # The runner can die before the separate pacing snapshot is updated.
            _persist(self.circuit_path, json.dumps({
                "deadline": self.open_until, "overload_interval": self.overload_interval,
            }).encode())

    @contextmanager
    def phase_boundary(self):
        """Let the final checkpoint wait once for an exhausted intermediate query."""
        if self.open_until is None or self.pause_pending:
            yield
            return
        self.pause_pending = True
        try:
            yield
        finally:
            # Don't transfer an unused wait to ordinary calls or error reporting.
            self.pause_pending = False

    def check(self, metrics):
        if self.restore_pending and self.circuit_path is not None:
            # Merge after loading any publication handoff, before the first
            # request. Even an elapsed deadline allows only one recovery attempt.
            try:
                deadline, floor = _read_cooldown(self.circuit_path)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, OverflowError, RecursionError):
                print("::warning::Could not restore D1 cooldown from the previous step", flush=True)
            else:
                self.open_until = max(self.open_until or 0, deadline)
                self.pause_pending = True
                # Repair pacing before a successful probe removes the cooldown.
                if self.slow or self.clean or floor > self.overload_interval:
                    self.overload_interval = max(self.overload_interval, floor)
                    self.inherited_deferral = True
                    self.slow = self.clean = 0
                    self.save_pacing()
            self.restore_pending = False
        if self.open_until is not None and time.monotonic() < self.open_until:
            delay = max(0, self.open_until - time.monotonic())
            # Bound the runner's sleep, not the provider's deadline.
            if self.pause_pending and delay <= 60:
                # Wait once after retry churn or a previous step's failure.
                # The next real query probes D1, not a replay of the failed write.
                self.pause_pending = False
                time.sleep(delay)
                if metrics is not None:
                    metrics.add("d1_circuit_wait_seconds", delay)
                if time.monotonic() >= self.open_until:
                    return
            if metrics is not None:
                metrics.add("d1_circuit_rejections")
            if self.pause_pending and delay > 60:
                raise D1CooldownPending("D1 circuit open beyond wait budget; retry later")
            raise RuntimeError("D1 circuit open after sustained congestion; retry later")

    def pace(self, metrics, minimum=0.25):
        self.check(metrics)
        if minimum > 0 and self.last_finish is not None:
            interval = max(minimum, self.retry_floor)
            now = time.monotonic()
            if now < self.burst_until:
                interval = max(interval, 2.0)
            delay = self.last_finish + interval - now
            if delay > 0:
                time.sleep(delay)
                if metrics is not None:
                    metrics.add("d1_write_wait_seconds", delay)

    def observe(self, metrics, elapsed, server_ms):
        # Three consecutive slow batches raise the floor. Require two clean
        # batches per recovery step. Never feed a retry sleep into this signal.
        if elapsed >= 1 or server_ms >= 250:
            self.clean = 0
            self.slow += 1
            if self.slow == _SLOW_BATCHES:
                self.slow = 0
                if self.interval < 4:
                    self.interval *= 2
                    metrics.add("d1_throttle_increases")
        else:
            self.slow = 0
            self.overload_interval = max(0.25, self.overload_interval / 2)
            if self.interval > 0.25:
                self.clean += 1
                if self.clean == _CLEAN_BATCHES:
                    self.clean = 0
                    self.interval /= 2
                    metrics.add("d1_throttle_decreases")

    def _pacing_state(self):
        # Streaks affect the next batch even when neither floor changed.
        # Exclude last_finish so healthy batches don't rewrite the runner file.
        return self.interval, self.overload_interval, self.congested, self.slow, self.clean

    @contextmanager
    def query(self, metrics, bulk, *, verify=False):
        # Verification contributes latency samples but has no baseline pause.
        if not self.cleanup and (bulk or (verify and self.retry_floor > 0.25)):
            self.pace(metrics)
        else:
            self.check(metrics)
        self.transient = False
        self.terminal_transient = False
        self.server_ms = 0
        previous = self._pacing_state()
        started = time.monotonic()
        success = False
        try:
            yield
            success = True
        finally:
            finished = time.monotonic()
            elapsed = finished - started
            metrics.add("d1_latency_ms", elapsed * 1000)
            metrics.add("d1_latency_ms_samples")
            if self.transient or not success:
                self.slow = self.clean = 0
            if self.transient:
                self.congested += 1
            else:
                self.congested = 0
            # Stop on an exhausted transient request or persistent retry churn.
            # After the cooldown the next real query gets exactly one attempt.
            failed = not success and (self.transient or self.open_until is not None)
            if self.congested >= 3 or failed:
                if not self.terminal_transient:
                    self.save_deadline(finished + 60)
                self.pause_pending = success
                metrics.add("d1_circuit_opens")
            elif success:
                if self.open_until is not None and self.circuit_path is not None:
                    _persist(self.circuit_path)
                self.open_until = None
                if not self.transient and (bulk or self.cleanup or verify):
                    self.observe(metrics, elapsed, self.server_ms)
            # Only start a pacing window for a scan if pressure remains elevated.
            if bulk or self.cleanup or (verify and self.retry_floor > 0.25):
                self.last_finish = finished
            if previous != self._pacing_state():
                self.save_pacing()


def record_metadata(metrics, rows):
    longest = 0
    for row in rows:
        meta = row.get("meta")
        if not isinstance(meta, dict):
            continue
        for key in ("rows_read", "rows_written", "changes"):
            count = meta.get(key)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                metrics.add("d1_" + key, count)
        timings = meta.get("timings")
        sql_ms = timings.get("sql_duration_ms") if isinstance(timings, dict) else None
        for key, value in (
            ("d1_duration_ms", meta.get("duration")),
            ("d1_sql_duration_ms", sql_ms),
        ):
            if not isinstance(value, int | float) or isinstance(value, bool):
                continue
            if 0 <= value <= 1e12:
                metrics.add(key, value)
                metrics.add(key + "_samples")
                longest = max(longest, value)
    return longest
