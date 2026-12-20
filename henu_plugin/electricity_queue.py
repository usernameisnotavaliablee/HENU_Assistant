"""QQ 私聊电费队列。每个任务有一个同步收件人和任意多张待回信票据。"""
import asyncio
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from functools import partial
from threading import Lock
from uuid import uuid4

from campus_core import electricity_client as ec
from henu_plugin.background import create_background_task
from henu_plugin.cache import TTLCache
from henu_plugin.electricity_errors import failure, reply_feedback_id
from henu_plugin.electricity_replies import PendingReplies, answer_receipt, journal_busy, qq_rejection, retry_journal


def format_readings(outcomes):
    if not outcomes:
        raise ec.ElectricityProtocolError("未收到电表读数。")
    first = outcomes[0]
    floor = str(first.get("floor") or "").strip()
    if floor.lstrip("+-").isdigit():
        floor = f"{floor}层"
    location = (first["campus"], first["building"], floor, f"{first['room']}室")
    lines = [" ".join(" ".join(part.splitlines()) for part in location if part)]
    for item in outcomes:
        kind = {"aircon": "空调", "lighting": "照明"}.get(item["meter"])
        if "error" in item:
            lines.extend((f"{kind}：{item['error']}" if kind else item["error"]).splitlines())
            continue
        unit = " ".join((item["unit"] or "").splitlines())
        reading = f"剩余 {item['quantity']} {unit}".rstrip()
        lines.append(f"{kind}：{reading}" if kind else f"{reading}（表型待确认）")
    return {"success": any("error" not in item for item in outcomes), "reply_text": "\n".join(lines)}


def query_reply(path, address, **options):
    try:
        return ec.query_saved(path, address, on_meter_error=lambda exc: failure(exc)["reply_text"], **options)
    except ec.ElectricityLookupError as exc:
        lines = [str(exc)]
        lines.extend(f"{i}. 电费 {item.command_text}" for i, item in enumerate(exc.candidates, 1))
        if exc.candidates:
            lines.append("回复编号，或复制一条电费命令重查。")
        return {"success": False, "msg": str(exc), "reply_text": "\n".join(lines),
                "candidates": [asdict(item) for item in exc.candidates]}
    except (ec.ElectricityError, OSError) as exc:
        return failure(exc)


@dataclass(eq=False)
class Job:
    key: tuple
    address: ec.MeterAddress
    timeout: float
    finished: bool = False
    result: asyncio.Future = field(default_factory=asyncio.Future)
    reader: str = field(default_factory=lambda: uuid4().hex)
    admitted: float = field(default_factory=time.monotonic)
    inline: tuple | None = None
    tickets: dict = field(default_factory=dict)


class ElectricityQueue:
    def __init__(self, workers=2, capacity=32):
        self.workers = workers
        self.capacity = capacity
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="electricity")
        self.jobs = []
        self.tasks = set()
        self.changed = asyncio.Condition()
        self.cooldown = TTLCache(default_ttl=10)
        self.choices = TTLCache(default_ttl=600)
        self.reads = MeterReads()

    def start(self, plugin, coroutine):
        task = create_background_task(plugin, coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    @property
    def running(self):
        return self.jobs[:self.workers]

    async def submit(self, plugin, path, scope, address, timeout, *, target=None, key=None, recovered=()):
        job = Job((path, scope, key or address), address, timeout)
        try:
            self.start(plugin, self._run(plugin, job, target, recovered))
            # 当前对话会写入私聊卡片和候选元数据，不能修改待回信的内容。
            return (await asyncio.shield(job.result)).copy()
        except asyncio.CancelledError:
            if target:
                self.start(plugin, self._recover_cancelled(plugin, job, target))
            raise
        except Exception as exc:
            return failure(exc, registration=True)

    async def _defer(self, job, target):
        path, scope, _ = job.key
        previous = next((n for n, recipient in job.tickets.items() if recipient == target), None)
        ticket = await asyncio.to_thread(PendingReplies(path).add, scope, job.address, target,
                                         job.reader if job in self.running else None, previous)
        job.tickets.pop(previous, None)
        job.tickets[ticket] = target
        return ticket

    async def _recover_cancelled(self, plugin, job, target):
        try:
            async with self.changed:
                if job.inline != target:
                    return
                ticket = await self._defer(job, target)
                job.inline = None
                if not job.finished:
                    return
            path, scope, _ = job.key
            await self._deliver(plugin, path, scope, job.address, target, ticket, job.result.result(), reader=job.reader)
        except Exception as exc:
            failure(exc, registration=True)

    async def _register(self, request, target, recovered):
        job = next((j for j in self.jobs if j.key == request.key and not j.finished), request)
        if job is request and not recovered:
            if self.cooldown.get((job.key, target)):
                job.result.set_result({"success": False, "msg": "这块表刚查过，请 10 秒后再试。"})
                return False
            if len(self.jobs) >= self.workers + self.capacity:
                raise RuntimeError("queue full")
            if len(self.jobs) < self.workers:
                job.inline = target
                return True

        if recovered:
            job.tickets.update((ticket, recipient) for recipient, ticket in recovered)
        else:
            await self._defer(job, target)
        ahead = len(self.jobs) if job is request else self.jobs.index(job)
        if ahead < self.workers:
            ahead = 0
        text = (f"已排队，前面还有 {ahead} 笔查询。查到后我会发给你。" if ahead
                else "这笔电费正在查，查到后会回到本私聊。")
        receipt = {"success": True, "queued": True, "ahead": ahead, "reply_text": text}
        request.result.set_result(receipt)
        if target and target == job.inline:
            job.inline = None
            job.result.set_result(receipt)
        return job is request

    async def _run(self, plugin, job, target, recovered):
        async with self.changed:
            try:
                if not await self._register(job, target, recovered):
                    return
            except Exception as exc:
                job.result.set_result(failure(exc, registration=True))
                return
            self.jobs.append(job)
            await self.changed.wait_for(lambda: job in self.running)
            tickets = list(job.tickets)
            inline = job.inline

        path, scope, _ = job.key
        journal = PendingReplies(path)
        progress = ec.MeterProgress()
        reads, claims = [], {}
        future = result = None
        try:
            if tickets:
                claims = await asyncio.to_thread(journal.claim_reads, tickets, job.reader)
            if inline or any(claims.values()):
                deadline = time.monotonic() + job.timeout
                read = partial(self.reads.read, (path, scope), job.admitted, deadline, record=reads)
                query = partial(query_reply, path, job.address, progress=progress, expected_scope=scope,
                                read_meter=read, deadline=deadline)
                future = asyncio.get_running_loop().run_in_executor(self.pool, query)
                result = await asyncio.wait_for(asyncio.shield(future), job.timeout)
        except TimeoutError as exc:
            result = progress.partial(ec.ElectricityTimeout("电量查询超时。")) or failure(exc)
        except Exception as exc:
            result = failure(exc)

        async with self.changed:
            job.finished = True
            sends = self._dispatch(plugin, job, result, reads, claims)
        try:
            # 超时只结束等待。后台请求真正结束后才能把并发名额交给下一单。
            if future is not None:
                await asyncio.gather(future, return_exceptions=True)
        finally:
            async with self.changed:
                self.jobs.remove(job)
                self.changed.notify_all()
        await sends

    def _dispatch(self, plugin, job, result, reads, claims):
        path, scope, _ = job.key
        answer = None
        if isinstance(result, list):
            try:
                reply = format_readings(result)
                answer = self.reads.answer(job.address.meter, result, reads)
                result = reply
            except (ec.ElectricityError, KeyError, TypeError, AttributeError) as exc:
                result = failure(exc)
        if result and result.get("success"):
            for target in [job.inline, *job.tickets.values()]:
                if target:
                    self.cooldown.set((job.key, target), True)
        if job.inline:
            if answer and job.inline in answer.routes:
                job.inline = None
                job.result.set_result({"success": False, "msg": "这次读表结果已在本私聊处理。"})
            else:
                if answer:
                    answer.routes[job.inline] = "inline"
                job.result.set_result(result)

        sends = []
        for ticket, target in job.tickets.items():
            claim = claims.get(ticket, True)
            if claim is None:
                continue
            if not claim or not result:
                sends.append(self._retry(plugin, job, target, ticket))
                continue
            inline = answer and answer.routes.setdefault(target, "queued") == "inline"
            payload = dict(result, _answer_id=answer.id) if answer else result
            sends.append(self._deliver(plugin, path, scope, job.address, target, ticket, payload,
                                       reader=job.reader, inline=inline))
        return asyncio.gather(*sends)

    async def _retry(self, plugin, job, target, ticket):
        path, scope, _ = job.key
        try:
            await retry_journal(PendingReplies(path).release_read, ticket, job.reader)
        except Exception as exc:
            failure(exc)
            return
        await asyncio.sleep(1)
        await self.submit(plugin, path, scope, job.address, job.timeout, recovered=((target, ticket),))

    async def recover(self, plugin, path, timeout, *, retry=False):
        journal = PendingReplies(path)
        try:
            if retry:
                await asyncio.sleep(1)
            rows = await retry_journal(journal.pending) if retry else await asyncio.to_thread(journal.pending)
        except Exception as exc:
            failure(exc, registration=True)
            if journal_busy(exc):
                self.start(plugin, self.recover(plugin, path, timeout, retry=True))
            return
        unread = {}
        for ticket, scope, address, target, result in rows:
            if result is None:
                unread.setdefault((scope, address), []).append((target, ticket))
            else:
                self.start(plugin, self._deliver(plugin, path, scope, address, target, ticket, result))
        for (scope, address), recipients in unread.items():
            await self.submit(plugin, path, scope, address, timeout, recovered=recipients)

    async def _deliver(self, plugin, path, scope, address, target, ticket, result, *, reader=None, inline=False):
        from henu_plugin.qq_cards import card_chain

        replies = PendingReplies(path)
        receipt = answer_receipt(scope, target, address, result) or f"ticket:{ticket}"
        feedback = reply_feedback_id()

        try:
            delay = 1
            while claimed := await retry_journal(replies.claim_reply, ticket, receipt, result, reader, feedback, inline):
                message = card_chain(result.get("reply_text") or result["msg"])
                try:
                    await asyncio.wait_for(plugin.send_message(target[0], "person", target[1], message), 20)
                except Exception as exc:
                    rejection = qq_rejection(exc)
                    if not rejection:
                        failure(exc, ticket=ticket, delivery_unknown=True, feedback_id=feedback)
                        return
                    failure(exc)
                    await retry_journal(replies.release_unsent, claimed)
                    if rejection == "permanent":
                        return
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)
                else:
                    await retry_journal(replies.finish, claimed)
                    if result.get("candidates"):
                        self.choices.set((target, path, scope), result["candidates"])
                    return
        except Exception as exc:
            failure(exc)


@dataclass
class Answer:
    id: str = field(default_factory=lambda: uuid4().hex)
    routes: dict[tuple, str] = field(default_factory=dict)


@dataclass
class MeterRead:
    share_until: float
    future: Future = field(default_factory=Future)
    answers: dict = field(default_factory=dict)


class MeterReads:
    """只共享查询开始后才完成的读数。"""

    def __init__(self):
        self.lock = Lock()
        self.entries = {}

    def answer(self, meter, outcomes, reads):
        # 同一次读表可以回答不同问题。单表、双表和只查到一半要分开去重。
        room = tuple(outcomes[0].get(k) for k in ("campus", "building", "floor", "room"))
        values = tuple((r["meter"], r.get("quantity"), r.get("unit")) for r in outcomes)
        question = room, meter or "both", values
        with self.lock:
            answer = next((r.answers[question] for r in reads if question in r.answers), None) or Answer()
            for read in reads:
                read.answers.setdefault(question, answer)
            return answer

    def read(self, scope, admitted, deadline, meter, operation, *, record=None):
        key = (scope, meter)
        with self.lock:
            entry = self.entries.get(key)
            owner = entry is None or entry.share_until < admitted
            if owner:
                self.entries.pop(key, None)  # 按插入顺序淘汰旧读数。
                self.entries[key] = entry = MeterRead(deadline)
            if record is not None:
                record.append(entry)
        if not owner:
            try:
                return entry.future.result(timeout=max(0, deadline - time.monotonic()))
            except TimeoutError:
                raise ec.ElectricityTimeout("等待读表超时，请稍后再试。") from None
        try:
            result = operation()
        except Exception as exc:
            with self.lock:
                if self.entries.get(key) is entry:
                    del self.entries[key]
                entry.future.set_exception(exc)
            raise
        with self.lock:
            entry.share_until = min(deadline, time.monotonic())
            entry.future.set_result(result)
            if len(self.entries) > 256:
                oldest = next((k for k, v in self.entries.items() if v.future.done()), None)
                if oldest is not None:
                    del self.entries[oldest]
        return result
