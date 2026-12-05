"""Ordered off-loop persistence for a single socket lineage."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial


class JournalWorker:
    def __init__(self, runtime=None):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ipr-socket-journal")
        self.lock = asyncio.Lock()
        self.runtime = runtime

    async def run(self, operation, *args):
        recovery = getattr(self.runtime, "redis_read_recovery", None)
        barrier = getattr(recovery, "barrier", None)
        ticket = barrier.ticket() if barrier is not None else None
        # Awaiters apply backpressure instead of feeding an unbounded executor queue.
        async with self.lock:
            if self.runtime is None:
                job = asyncio.get_running_loop().run_in_executor(
                    self.executor, partial(operation, *args))
            else:
                from .redis_read_recovery import tracked_worker
                if barrier is not None and ticket != barrier.ticket():
                    from .redis_read_recovery import EpochPaused
                    raise EpochPaused("REDIS_JOURNAL_EPOCH_SUPERSEDED")
                job = asyncio.create_task(tracked_worker(
                    self.runtime, operation, *args, executor=self.executor, ticket=ticket))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                # Socket teardown must not race this journal operation.
                await asyncio.shield(job)
                raise

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)
