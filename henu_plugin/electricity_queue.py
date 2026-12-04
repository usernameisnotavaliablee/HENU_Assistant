"""FIFO electricity work and private replies on the plugin's event loop."""
import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
import time
from threading import Lock
from uuid import uuid4

from campus_core.electricity_client import ElectricityTimeout

from henu_plugin.background import create_background_task
from henu_plugin.cache import TTLCache
from henu_plugin.electricity_errors import failure


@dataclass(eq=False)
class Job:
    key: tuple
    start: asyncio.Event
    result: asyncio.Future
    recipients: dict = field(default_factory=dict)
    reader: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class DeferredReply:
    ticket: int
    send: Callable[[dict], Awaitable[None]]


class ElectricityQueue:
    def __init__(self, workers=2, capacity=32):
        self.workers = workers
        self.capacity = capacity
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="electricity")
        self.waiting = deque()
        self.running = set()
        self.jobs = {}
        self.tasks = set()
        self.admissions = asyncio.Lock()
        self.cooldown = TTLCache(default_ttl=10)

    def start(self, plugin, coroutine):
        task = create_background_task(plugin, coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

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

    async def submit(self, plugin, key, requests, query, timeout, on_timeout, *, recovered=False):
        try:
            admission = self.start(plugin, self._admit(plugin, key, requests, query, timeout, on_timeout, recovered))
        except Exception as exc:
            return failure(exc, registration=True)
        try:
            job, receipt = await asyncio.shield(admission)
            if receipt is not None:
                return receipt
            return await asyncio.shield(job.result)
        except asyncio.CancelledError:
            if not recovered:
                self.start(plugin, self._recover_cancelled(admission, *requests[0]))
            raise

    async def _admit(self, plugin, key, requests, query, timeout, on_timeout, recovered):
        async with self.admissions:
            return await self._register(plugin, key, requests, query, timeout, on_timeout, recovered)

    async def _defer_recipients(self, job, requests):
        for target, ticket, defer in requests:
            route = target, ticket
            if job.recipients.get(route) is None:
                was_inline = route in job.recipients
                job.recipients[route] = await defer(job.reader, reading=job in self.running)
                if was_inline and not job.result.done():
                    # Both turns get a receipt and the durable ticket sends the reading.
                    job.result.set_result(self._receipt(job))

    async def _register(self, plugin, key, requests, query, timeout, on_timeout, recovered):
        job = self.jobs.get(key)
        if job is not None:
            try:
                await self._defer_recipients(job, requests)
            except Exception as exc:
                return None, failure(exc, registration=True)
            return None, self._receipt(job)
        target, ticket, _ = requests[0]
        if not recovered and self.cooldown.get((key, target)):
            return None, {"success": False, "msg": "这块表刚查过，请 10 秒后再试。"}
        if not recovered and len(self.running) >= self.workers and len(self.waiting) >= self.capacity:
            return None, failure(RuntimeError("queue full"), registration=True)

        loop = asyncio.get_running_loop()
        inline = not recovered and len(self.running) < self.workers and not self.waiting
        job = Job(key, asyncio.Event(), loop.create_future())
        try:
            task = self.start(plugin, self._run(job, query, timeout, on_timeout))
            try:
                if inline:
                    job.recipients[target, ticket] = None
                else:
                    await self._defer_recipients(job, requests)
            except BaseException:
                task.cancel()
                raise
        except Exception as exc:
            return None, failure(exc, registration=True)
        self.jobs[key] = job
        self.waiting.append(job)
        self._advance()
        if not inline:
            return None, self._receipt(job)
        return job, None

    async def _recover_cancelled(self, admission, target, ticket, defer):
        job, _ = await admission
        if job is None:
            return
        async with self.admissions:
            if job.recipients.get((target, ticket)) is not None:
                return
            try:
                deliver = await defer(job.reader, reading=job in self.running)
            except Exception as exc:
                failure(exc, registration=True)
                return
            if not job.result.done():
                job.recipients[target, ticket] = deliver
                return
        await deliver.send(job.result.result())

    async def _run(self, job, query, timeout, on_timeout):
        await job.start.wait()
        future = None
        try:
            async with self.admissions:
                tickets = [reply.ticket for reply in job.recipients.values() if reply is not None]
                inline = any(reply is None for reply in job.recipients.values())
            deadline = time.monotonic() + timeout
            future = asyncio.get_running_loop().run_in_executor(
                self.pool, partial(query, deadline=deadline, reader=job.reader, tickets=tickets, inline=inline))
            result = await asyncio.wait_for(asyncio.shield(future), timeout)
        except TimeoutError as exc:
            result = on_timeout(exc)
        except Exception as exc:
            result = failure(exc)
        async with self.admissions:
            del self.jobs[job.key]
            unclaimed = result.pop("_unclaimed_tickets", {})
            if result.get("success"):
                result.setdefault("_answer_id", job.reader)
            for target, _ in job.recipients:
                if result.get("success"):
                    self.cooldown.set((job.key, target), True)
            if not job.result.done():
                job.result.set_result(result)
            sends = asyncio.gather(*(reply.send(
                {"_retry_recovery": unclaimed.get(reply.ticket, True)}
                if reply.ticket in unclaimed or not result else result
            ) for reply in job.recipients.values() if reply is not None))
        try:
            # A timed-out network thread still occupies its slot until it really exits.
            if future is not None:
                await asyncio.gather(future, return_exceptions=True)
        finally:
            self.running.remove(job)
            self._advance()
        await sends

class MeterReads:
    """Share an official meter read with queries that were already waiting for it."""
    def __init__(self):
        self.lock = Lock()
        self.entries = OrderedDict()
        self.answers = OrderedDict()

    def answer_id(self, scope, question, reads):
        with self.lock:
            if not reads:
                return None
            keys = [(scope, question, read) for read in reads]
            answer = next((self.answers[key] for key in keys if key in self.answers), None) or uuid4().hex
            # Questions for the same room and table types share an answer when
            # they share an actual read, even if another meter was read again.
            for key in keys:
                self.answers.setdefault(key, answer)
                self.answers.move_to_end(key)
            while len(self.answers) > 512:
                self.answers.popitem(last=False)
            return answer

    def read(self, scope, admitted, deadline, meter, operation, *, record=None):
        key = (scope, meter)
        with self.lock:
            entry = self.entries.get(key)
            if entry is not None and (entry[1] is None or entry[1] >= admitted):
                future, _, receipt = entry
                owner = False
            else:
                future = Future()
                receipt = uuid4().hex
                self.entries[key] = (future, None, receipt)
                self.entries.move_to_end(key)
                owner = True
            if record is not None:
                record.append(receipt)
        if not owner:
            try:
                return future.result(timeout=max(0, deadline - time.monotonic()))
            except TimeoutError:
                raise ElectricityTimeout("等待读表超时，请稍后再试。") from None
        try:
            result = operation()
        except Exception as exc:
            with self.lock:
                self.entries.pop(key, None)
                future.set_exception(exc)
            raise
        with self.lock:
            self.entries[key] = (future, time.monotonic(), receipt)
            future.set_result(result)
            if len(self.entries) > 256:
                for previous, (_, finished, _) in self.entries.items():
                    if finished is not None:
                        del self.entries[previous]
                        break
        return result
