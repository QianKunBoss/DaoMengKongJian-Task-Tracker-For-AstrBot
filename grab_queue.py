"""抢报任务队列：预设抢报任务，后台常驻，到点自动执行。

设计：
- 任务持久化到 tasks.json（重启不丢）
- 单 worker 协程循环，按 next_run 时间排序，到点执行
- 到点前 lead_seconds 开始重试，每 retry_interval_ms 一次，最多 max_retry 次
- 执行结果记日志 + 回调通知（推到微信）
- 幂等：已成功/已过期任务不再执行
"""
import asyncio
import json
import os
import time

from astrbot.api import logger

STATE_PENDING = "pending"      # 等待到点
STATE_RUNNING = "running"      # 执行中
STATE_SUCCESS = "success"      # 抢到
STATE_FAILED = "failed"        # 失败（次数用完）
STATE_CANCELED = "canceled"    # 已取消
STATE_EXPIRED = "expired"      # 报名窗口已过，未抢


class GrabTask:
    """单个抢报任务。"""

    def __init__(self, activity_id, name, start_ms, end_ms=0, lead=2,
                 interval_ms=800, max_retry=8, note="", created_at=None):
        self.activity_id = str(activity_id)
        self.name = name or ""
        self.start_ms = int(start_ms or 0)
        self.end_ms = int(end_ms or 0)
        self.lead = int(lead)
        self.interval_ms = int(interval_ms)
        self.max_retry = int(max_retry)
        self.note = note or ""
        self.created_at = created_at or int(time.time())
        self.state = STATE_PENDING
        self.tries = 0
        self.last_msg = ""
        self.finished_at = 0

    @property
    def fire_at_ms(self) -> int:
        """应开始尝试的时间（开放前 lead 秒）。"""
        return self.start_ms - self.lead * 1000

    def to_dict(self) -> dict:
        return {
            "activity_id": self.activity_id, "name": self.name,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "lead": self.lead, "interval_ms": self.interval_ms,
            "max_retry": self.max_retry, "note": self.note,
            "created_at": self.created_at, "state": self.state,
            "tries": self.tries, "last_msg": self.last_msg,
            "finished_at": self.finished_at,
        }

    @classmethod
    def from_dict(cls, d: dict):
        t = cls(d.get("activity_id"), d.get("name"), d.get("start_ms"), d.get("end_ms") or 0,
                d.get("lead", 2), d.get("interval_ms", 800), d.get("max_retry", 8),
                d.get("note", ""), d.get("created_at"))
        t.state = d.get("state") or STATE_PENDING
        t.tries = d.get("tries") or 0
        t.last_msg = d.get("last_msg") or ""
        t.finished_at = d.get("finished_at") or 0
        return t

    def status_text(self) -> str:
        m = {
            STATE_PENDING: "⏳ 等待开放",
            STATE_RUNNING: "🎯 抢报中",
            STATE_SUCCESS: "✅ 已抢到",
            STATE_FAILED: "❌ 抢报失败",
            STATE_CANCELED: "🚫 已取消",
            STATE_EXPIRED: "⌛ 已过期",
        }.get(self.state, self.state)
        return m


class GrabQueue:
    """抢报队列：后台 worker 到点执行。"""

    def __init__(self, data_dir: str, submit_fn, detail_fn, notify_fn=None):
        """submit_fn(activity_id) -> dict  实际提交报名
        detail_fn(activity_id) -> dict   取活动详情（用于校验/补名字）
        notify_fn(text) async            推送结果
        """
        self.path = os.path.join(data_dir, "grab_tasks.json")
        self.submit_fn = submit_fn
        self.detail_fn = detail_fn
        self.notify_fn = notify_fn
        self.tasks: list[GrabTask] = []
        self._worker = None
        self._stop = False
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        if not os.path.exists(self.path):
            self.tasks = []
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            self.tasks = [GrabTask.from_dict(d) for d in raw if isinstance(d, dict)]
        except Exception as e:
            logger.warning("[dmkj_finder] 抢报任务读取失败，从空开始: %s", e)
            self.tasks = []

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump([t.to_dict() for t in self.tasks], f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as e:
            logger.warning("[dmkj_finder] 抢报任务保存失败: %s", e)

    # ---------- 任务管理 ----------
    def add(self, task: GrabTask) -> GrabTask:
        # 同活动已有待执行任务则不重复加
        for t in self.tasks:
            if t.activity_id == task.activity_id and t.state in (STATE_PENDING, STATE_RUNNING):
                return t
        self.tasks.append(task)
        self._save()
        return task

    def cancel(self, activity_id: str) -> bool:
        ok = False
        for t in self.tasks:
            if t.activity_id == str(activity_id) and t.state in (STATE_PENDING, STATE_RUNNING):
                t.state = STATE_CANCELED
                t.finished_at = int(time.time())
                ok = True
        if ok:
            self._save()
        return ok

    def remove(self, activity_id: str) -> bool:
        n = len(self.tasks)
        self.tasks = [t for t in self.tasks if t.activity_id != str(activity_id)]
        if len(self.tasks) != n:
            self._save()
            return True
        return False

    def clear_finished(self) -> int:
        n = len(self.tasks)
        self.tasks = [t for t in self.tasks if t.state in (STATE_PENDING, STATE_RUNNING)]
        removed = n - len(self.tasks)
        if removed:
            self._save()
        return removed

    def pending(self) -> list:
        return [t for t in self.tasks if t.state in (STATE_PENDING, STATE_RUNNING)]

    def all_dicts(self, limit: int = 100) -> list:
        return [t.to_dict() | {"status_text": t.status_text()} for t in self.tasks[:limit]]

    # ---------- worker ----------
    def start(self, loop):
        if self._worker is not None:
            return
        self._stop = False
        self._worker = loop.create_task(self._run())

    async def stop(self):
        self._stop = True
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None

    async def _run(self):
        logger.info("[dmkj_finder] 抢报 worker 已启动，当前任务 %d 个", len(self.pending()))
        while not self._stop:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[dmkj_finder] 抢报 worker 异常")
            await asyncio.sleep(1)

    async def _tick(self):
        now = int(time.time() * 1000)
        for t in list(self.tasks):
            if t.state != STATE_PENDING:
                continue
            # 报名窗口已过且没抢 → 过期
            if t.end_ms and now > t.end_ms:
                t.state = STATE_EXPIRED
                t.finished_at = int(time.time())
                self._save()
                await self._notify(f"⌛ 抢报任务已过期：《{t.name}》（报名已截止）")
                continue
            if t.fire_at_ms <= now <= (t.start_ms + 10 * 60 * 1000):
                await self._execute(t)

    async def _execute(self, t: GrabTask):
        t.state = STATE_RUNNING
        self._save()
        logger.info("[dmkj_finder] 🎯 开始抢报《%s》（ID %s）", t.name, t.activity_id)

        # 补详情（拿最新状态：是否已报、名额、名字）
        try:
            d = await asyncio.to_thread(self.detail_fn, t.activity_id)
        except Exception as e:
            d = {}
            logger.warning("[dmkj_finder] 抢报前取详情失败: %s", e)

        if d:
            if not t.name:
                t.name = d.get("name") or t.name
            if d.get("injoin") or d.get("signUpId"):
                t.state = STATE_SUCCESS
                t.finished_at = int(time.time())
                t.last_msg = "已报名过"
                self._save()
                await self._notify(f"✅ 《{t.name}》你已经报过名了，无需再抢")
                return
            if d.get("unableJoinReason"):
                t.state = STATE_FAILED
                t.finished_at = int(time.time())
                t.last_msg = str(d.get("unableJoinReason"))
                self._save()
                await self._notify(f"❌ 《{t.name}》无法报名：{t.last_msg}")
                return
            # 用服务端最新开放时间纠正（防本地预设有偏差）
            if d.get("joinstartdate"):
                t.start_ms = int(d["joinstartdate"])
            if d.get("joinenddate"):
                t.end_ms = int(d["joinenddate"])

        # 等到开放前 lead 秒
        wait_ms = t.fire_at_ms - int(time.time() * 1000)
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)

        ok = False
        for i in range(1, t.max_retry + 1):
            t.tries = i
            try:
                resp = await asyncio.to_thread(self.submit_fn, t.activity_id)
            except Exception as e:
                resp = {"code": "err", "msg": str(e)}
            code = str(resp.get("code") or "")
            msg = str(resp.get("msg") or "")
            t.last_msg = f"{code} {msg}".strip()
            if code == "100":
                ok = True
                logger.info("[dmkj_finder] ✅ 抢到：《%s》第 %d 次尝试", t.name, i)
                break
            logger.warning("[dmkj_finder] 抢报第 %d/%d 次未成功《%s》: %s",
                           i, t.max_retry, t.name, t.last_msg)
            if i < t.max_retry:
                await asyncio.sleep(t.interval_ms / 1000)

        t.state = STATE_SUCCESS if ok else STATE_FAILED
        t.finished_at = int(time.time())
        self._save()
        if ok:
            await self._notify(f"✅ 抢报成功：《{t.name}》\n第 {t.tries} 次尝试\n{t.last_msg}")
        else:
            await self._notify(f"❌ 抢报失败：《{t.name}》\n试了 {t.tries} 次\n最后响应：{t.last_msg}")

    async def _notify(self, text: str):
        if not self.notify_fn:
            return
        try:
            await self.notify_fn(text)
        except Exception as e:
            logger.warning("[dmkj_finder] 抢报结果通知失败: %s", e)
