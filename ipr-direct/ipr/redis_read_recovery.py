"""Track child work across Redis read failures, without retrying unknown writes."""
import asyncio
from datetime import datetime, timezone
import json
from contextvars import ContextVar, copy_context
from functools import partial
import threading
import time

from redis.exceptions import TimeoutError as RedisTimeout


class RedisReadTimeout(RedisTimeout):
    """A command with a proven read-only contract timed out."""


class LeadershipReadTimeout(RedisReadTimeout):
    """A read-only MGET did not receive a response."""


class RedisReadExpired(RuntimeError):
    """A witnessed read succeeded after its ingress element was invalidated."""


class EpochPaused(RuntimeError):
    """Job invalidated before its effects started."""


READ_COMMANDS = frozenset({"get", "mget", "hget", "hlen", "hmget", "scan",
                           "exists", "time", "ttl", "pttl", "ping"})
READ_SCRIPTS = frozenset({"return redis.call('EXISTS',KEYS[1])",
                          "return redis.call('HLEN',KEYS[1])"})
active_read = ContextVar("ipr_active_redis_read", default=None)
job_epoch = ContextVar("ipr_job_epoch", default=None)


def read_only(name, args):
    return name in READ_COMMANDS or (
        name == "eval" and bool(args) and isinstance(args[0], str) and args[0] in READ_SCRIPTS)


def read_failure(error):
    # Some established paths wrap the original exception. A write whose
    # verification then failed must never be mistaken for a read failure.
    while error is not None:
        if isinstance(error, (RedisReadTimeout, RedisReadExpired)):
            return error
        if any(marker in str(error) for marker in ("CHAIN2_COMMIT_", "TERMINAL_UNCONFIRMED")):
            return None
        error = error.__cause__
    return None


class EpochBarrier:
    def __init__(self):
        self.lock = threading.Lock()
        self.generation = 0
        self.paused = False
        self.running = set()

    def pause(self):
        with self.lock:
            if not self.paused:
                self.generation += 1
                self.paused = True

    def open(self):
        with self.lock:
            if self.running:
                raise EpochPaused("REDIS_OLD_WORK_STILL_RUNNING")
            self.paused = False

    def idle(self):
        with self.lock:
            return not self.running

    def ticket(self):
        with self.lock:
            if self.paused:
                raise EpochPaused("REDIS_EPOCH_PAUSED")
            return self.generation

    def check(self):
        marker = job_epoch.get()
        if marker is None or marker[0] is not self:
            return
        with self.lock:
            if self.paused or self.generation != marker[1]:
                raise EpochPaused("REDIS_EPOCH_SUPERSEDED")

    def run(self, ticket, fn, *args):
        marker = object()
        with self.lock:
            if self.paused or ticket != self.generation:
                raise EpochPaused("REDIS_EPOCH_SUPERSEDED")
            self.running.add(marker)
        token = job_epoch.set((self, ticket))
        try:
            return fn(*args)
        finally:
            job_epoch.reset(token)
            with self.lock:
                self.running.remove(marker)


async def tracked_worker(runtime, fn, *args, executor=None, ticket=None):
    recovery = getattr(runtime, "redis_read_recovery", None)
    barrier = getattr(recovery, "barrier", None)
    if barrier is None and executor is None:
        return await asyncio.to_thread(fn, *args)
    operation = partial(fn, *args)
    if barrier is not None:
        operation = partial(barrier.run, barrier.ticket() if ticket is None else ticket, fn, *args)
    ctx = copy_context()
    future = asyncio.get_running_loop().run_in_executor(executor, ctx.run, operation)
    # Cancellation of the awaiter must not erase an already-running job.
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        def consume_result(done):
            if not done.cancelled():
                done.exception()
        future.add_done_callback(consume_result)
        raise


class RedisReadRecovery:
    def __init__(self, runtime, max_seconds=120):
        self.runtime = runtime
        self.max_seconds = max_seconds
        self.active = False
        self.suspended = False
        self._sender_suspended_at = None
        self.ready = asyncio.Event()
        self.ready.set()
        self.barrier = EpochBarrier()
        self.pending = None
        self.ambiguous = False
        self.loop = None

    def _log_sender_suspended(self, was_suspended, reason):
        if was_suspended:
            return
        try:
            self._sender_suspended_at = time.monotonic()
            print(json.dumps({"stage": "REDIS_SENDER_SUSPENDED", "reason": reason,
                              "utc": datetime.now(timezone.utc).isoformat()}), flush=True)
        except Exception:
            pass

    def observed_timeout(self, error):
        if self.loop is not None:
            self.barrier.pause()
            self.loop.call_soon_threadsafe(self.note_timeout, error)

    def observed_ambiguous(self):
        if self.loop is not None:
            self.ambiguous = True
            self.barrier.pause()
            self.loop.call_soon_threadsafe(self.note_ambiguous)

    def note_ambiguous(self):
        self.ambiguous = True
        was_suspended = self.suspended
        self.suspended = True
        self.barrier.pause()
        self.ready.clear()
        self.runtime.revoke("REDIS_WRITE_OUTCOME_UNKNOWN")
        self._log_sender_suspended(was_suspended, "REDIS_WRITE_OUTCOME_UNKNOWN")

    def note_timeout(self, error):
        if self.pending is None and not self.active:
            self.pending = error
            was_suspended = self.suspended
            self.suspended = True
            self.barrier.pause()
            self.ready.clear()
            reason = "REDIS_READ_EXPIRED" if isinstance(error, RedisReadExpired) else "REDIS_READ_TIMEOUT"
            self.runtime.revoke(reason)
            self._log_sender_suspended(was_suspended, reason)

    async def supervise(self, fn):
        while not self.runtime.stop.is_set():
            try:
                return await fn()
            except Exception as exc:
                if not isinstance(exc, EpochPaused) and read_failure(exc) is None:
                    raise
                await self.handle(exc)

    async def handle(self, error):
        if isinstance(error, EpochPaused):
            await self.ready.wait()
        else:
            await self.recover()

    async def recover(self):
        if self.active:
            await self.ready.wait()
            return
        r = self.runtime
        cause = self.pending
        self.active = True
        self.pending = None
        was_suspended = self.suspended
        self.suspended = True
        self.ready.clear()
        self.barrier.pause()
        if isinstance(cause, RedisReadExpired):
            reason = "REDIS_READ_EXPIRED"
        else:
            reason = "REDIS_LEADERSHIP_READ_TIMEOUT" if self.loop is None else "REDIS_READ_TIMEOUT"
        r.revoke(reason)
        # Direct supervised recovery can reach this transition before note_timeout.
        self._log_sender_suspended(was_suspended,
                                   "REDIS_READ_EXPIRED" if isinstance(cause, RedisReadExpired)
                                   else "REDIS_READ_TIMEOUT")
        deadline = r.clock() + self.max_seconds
        try:
            # Close admission before any I/O. Existing socket teardown drains ingress.
            if r.ws is not None:
                await r.ws.close()
            while not r.stop.is_set() and r.clock() < deadline:
                if not self.barrier.idle():
                    await asyncio.sleep(.01)
                    continue
                if self.ambiguous:
                    raise RuntimeError("REDIS_WRITE_OUTCOME_UNKNOWN_DURING_DRAIN")
                r.check_session()
                try:
                    await asyncio.to_thread(r.leader.require_current)
                except RedisReadTimeout:
                    await asyncio.sleep(min(1, max(0, deadline - r.clock())))
                    continue
                if r.clock() < deadline:
                    if r.stop.is_set():
                        break
                    if self.ambiguous:
                        raise RuntimeError("REDIS_WRITE_OUTCOME_UNKNOWN_DURING_DRAIN")
                    self.barrier.open()
                    self.active = False
                    self.ready.set()
                    return
                break
            if not r.stop.is_set():
                raise LeadershipReadTimeout("REDIS_RECOVERY_DEADLINE_EXCEEDED")
        finally:
            # A failed probe leaves admission closed until normal process cleanup.
            if r.stop.is_set():
                self.ready.set()

    def scan_allowed(self):
        return not self.active and (not self.suspended or self.runtime.a.transport_trusted)

    def scan_succeeded(self):
        if self.scan_allowed():
            was_suspended = self.suspended
            self.suspended = False
            if was_suspended:
                started = self._sender_suspended_at
                self._sender_suspended_at = None
                try:
                    print(json.dumps({"stage": "REDIS_SENDER_RESUMED",
                                      "suspended_seconds": round(time.monotonic() - started, 2),
                                      "utc": datetime.now(timezone.utc).isoformat()}), flush=True)
                except Exception:
                    pass
