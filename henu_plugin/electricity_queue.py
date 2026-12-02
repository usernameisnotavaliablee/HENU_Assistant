"""FIFO electricity work and private replies on the plugin's event loop."""
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
import time

from henu_plugin.background import create_background_task
from henu_plugin.cache import TTLCache
from henu_plugin.electricity_errors import failure


@dataclass(eq=False)
class Job:
    key: tuple
    start: asyncio.Event
    result: asyncio.Future
    recipients: dict = field(default_factory=dict)


class ElectricityQueue:
    def __init__(self, workers=2, capacity=32):
        self.workers = workers
        self.capacity = capacity
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="electricity")
        self.waiting = deque()
        self.running = set()
        self.jobs = {}
        self.tasks = set()
        self.cooldown = TTLCache(default_ttl=10)

    def _advance(self):
        while self.waiting and len(self.running) < self.workers:
            job = self.waiting.popleft()
            self.running.add(job)
            job.start.set()

    def _receipt(self, job):
        if job in self.running:
            text = "这笔电费正在查，查到后会回到本私聊。"
            ahead = 0
        else:
            ahead = len(self.running) + self.waiting.index(job)
            text = f"已排队，前面还有 {ahead} 笔查询。查到后我会发给你。"
        return {"success": True, "queued": True, "ahead": ahead, "reply_text": text}

    async def submit(self, plugin, key, target, query, defer, timeout, *, recovered=False):
        job = self.jobs.get(key)
        if job is not None:
            if job.recipients.get(target) is None:
                try:
                    was_inline = target in job.recipients
                    job.recipients[target] = defer()
                    if was_inline and not job.result.done():
                        # Now both turns get a receipt and the one durable ticket sends the reading.
                        job.result.set_result(self._receipt(job))
                except Exception as exc:
                    return failure(exc, registration=True)
            return self._receipt(job)
        if not recovered and self.cooldown.get((key, target)):
            return {"success": False, "msg": "这块表刚查过，请 10 秒后再试。"}
        if not recovered and len(self.running) >= self.workers and len(self.waiting) >= self.capacity:
            return failure(RuntimeError("queue full"), registration=True)

        loop = asyncio.get_running_loop()
        inline = not recovered and len(self.running) < self.workers and not self.waiting
        job = Job(key, asyncio.Event(), loop.create_future())
        try:
            task = create_background_task(plugin, self._run(job, query, timeout))
            try:
                job.recipients[target] = None if inline else defer()
            except Exception:
                task.cancel()
                raise
        except Exception as exc:
            return failure(exc, registration=True)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        self.jobs[key] = job
        self.waiting.append(job)
        self._advance()
        if not inline:
            return self._receipt(job)
        try:
            return await asyncio.shield(job.result)
        except asyncio.CancelledError:
            # The calling turn went away while the reading was in progress.
            if job.recipients.get(target) is not None:
                raise
            deliver = defer()
            if job.result.done():
                task = create_background_task(plugin, deliver(job.result.result()))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            else:
                job.recipients[target] = deliver
            raise

    async def _run(self, job, query, timeout):
        await job.start.wait()
        future = None
        try:
            deadline = time.monotonic() + timeout
            future = asyncio.get_running_loop().run_in_executor(self.pool, partial(query, deadline=deadline))
            result = await asyncio.wait_for(asyncio.shield(future), timeout)
        except Exception as exc:
            result = failure(exc)
        del self.jobs[job.key]
        for target in job.recipients:
            if result.get("success"):
                self.cooldown.set((job.key, target), True)
        if not job.result.done():
            job.result.set_result(result)
        sends = asyncio.gather(*(send(result) for send in job.recipients.values() if send))
        try:
            # A timed-out network thread still occupies its slot until it really exits.
            if future is not None:
                await asyncio.gather(future, return_exceptions=True)
        finally:
            self.running.remove(job)
            self._advance()
        await sends
