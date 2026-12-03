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
STATE_ASKING = "asking"        # 已发出确认询问，等回复（无回复默认抢）
STATE_RUNNING = "running"      # 执行中
STATE_SUCCESS = "success"      # 抢到
STATE_FAILED = "failed"        # 失败（次数用完）
STATE_CANCELED = "canceled"    # 已取消
STATE_EXPIRED = "expired"      # 报名窗口已过，未抢

# 确认回复的三种结果
CONFIRM_YES = "yes"            # 明确要抢
CONFIRM_NO = "no"              # 明确不抢
CONFIRM_TIMEOUT = "timeout"    # 没回复 → 默认抢


class GrabTask:
    """单个抢报任务。"""

    def __init__(self, activity_id, name, start_ms, end_ms=0, lead=2,
                 interval_ms=800, max_retry=8, note="", created_at=None,
                 ask=False, ask_wait=60, confirm=CONFIRM_TIMEOUT, base_name=""):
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
        # 开抢前询问
        self.ask = bool(ask)                  # 是否开启询问
        self.ask_wait = int(ask_wait or 0)    # 等回复秒数
        self.ask_at_ms = 0                    # 实际发出询问的时间（0=还没问）
        self.confirm = confirm                # yes / no / timeout
        # 同名活动继续抢：记录这条任务属于哪个基名（去期次后的名字）
        self.base_name = base_name or ""

    @property
    def fire_at_ms(self) -> int:
        """应开始尝试的时间（开放前 lead 秒）。"""
        return self.start_ms - self.lead * 1000

    @property
    def ask_at(self) -> int:
        """应发出确认询问的时间（开抢前 ask_wait 秒）。"""
        return self.fire_at_ms - self.ask_wait * 1000

    def to_dict(self) -> dict:
        return {
            "activity_id": self.activity_id, "name": self.name,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "lead": self.lead, "interval_ms": self.interval_ms,
            "max_retry": self.max_retry, "note": self.note,
            "created_at": self.created_at, "state": self.state,
            "tries": self.tries, "last_msg": self.last_msg,
            "finished_at": self.finished_at,
            "ask": self.ask, "ask_wait": self.ask_wait,
            "ask_at_ms": self.ask_at_ms, "confirm": self.confirm,
            "base_name": self.base_name,
        }

    @classmethod
    def from_dict(cls, d: dict):
        t = cls(d.get("activity_id"), d.get("name"), d.get("start_ms"), d.get("end_ms") or 0,
                d.get("lead", 2), d.get("interval_ms", 800), d.get("max_retry", 8),
                d.get("note", ""), d.get("created_at"),
                ask=d.get("ask", False), ask_wait=d.get("ask_wait", 60),
                confirm=d.get("confirm") or CONFIRM_TIMEOUT,
                base_name=d.get("base_name") or "")
        t.state = d.get("state") or STATE_PENDING
        t.tries = d.get("tries") or 0
        t.last_msg = d.get("last_msg") or ""
        t.finished_at = d.get("finished_at") or 0
        t.ask_at_ms = d.get("ask_at_ms") or 0
        return t

    def status_text(self) -> str:
        m = {
            STATE_PENDING: "⏳ 等待开放",
            STATE_ASKING: "❓ 待你确认",
            STATE_RUNNING: "🎯 抢报中",
            STATE_SUCCESS: "✅ 已抢到",
            STATE_FAILED: "❌ 抢报失败",
            STATE_CANCELED: "🚫 已取消",
            STATE_EXPIRED: "⌛ 已过期",
        }.get(self.state, self.state)
        return m


class GrabQueue:
    """抢报队列：后台 worker 到点执行。"""

    def __init__(self, data_dir: str, submit_fn, detail_fn, notify_fn=None,
                 confirm_fn=None, on_success_fn=None):
        """submit_fn(activity_id) -> dict  实际提交报名
        detail_fn(activity_id) -> dict   取活动详情（用于校验/补名字）
        notify_fn(text) async            推送结果
        confirm_fn(task) async           发出「是否抢」询问
        on_success_fn(task) async        抢到后的回调（用于同名活动继续抢）
        """
        self.path = os.path.join(data_dir, "grab_tasks.json")
        self.submit_fn = submit_fn
        self.detail_fn = detail_fn
        self.notify_fn = notify_fn
        self.confirm_fn = confirm_fn
        self.on_success_fn = on_success_fn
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
            if t.activity_id == task.activity_id and t.state in (
                    STATE_PENDING, STATE_ASKING, STATE_RUNNING):
                return t
        self.tasks.append(task)
        self._save()
        return task

    def has_pending_for(self, base_name: str) -> bool:
        """是否已有同基名的任务在进行中（避免同名继续抢时重复入队）。"""
        if not base_name:
            return False
        return any(t.base_name == base_name and t.state in (
            STATE_PENDING, STATE_ASKING, STATE_RUNNING) for t in self.tasks)

    def cancel(self, activity_id: str) -> bool:
        ok = False
        for t in self.tasks:
            if t.activity_id == str(activity_id) and t.state in (STATE_PENDING, STATE_ASKING, STATE_RUNNING):
                t.state = STATE_CANCELED
                t.finished_at = int(time.time())
                ok = True
        if ok:
            self._save()
        return ok

    # ---------- 开抢前确认 ----------
    def asking(self) -> list:
        """正在等用户确认的任务。"""
        return [t for t in self.tasks if t.state == STATE_ASKING]

    def answer(self, activity_id: str = "", want: bool = True, all_pending: bool = False) -> int:
        """用户回复确认。返回受影响的任务数。

        activity_id 为空（或 all_pending=True）时，对所有待确认任务一起生效。
        want=True 表示确定要抢；want=False 表示不抢。
        """
        n = 0
        for t in self.asking():
            if all_pending or not activity_id or t.activity_id == str(activity_id):
                t.confirm = CONFIRM_YES if want else CONFIRM_NO
                n += 1
        if n:
            self._save()
        return n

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
        return [t for t in self.tasks if t.state in (STATE_PENDING, STATE_ASKING, STATE_RUNNING)]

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
            # 询问中：等用户回复；超时则按默认（抢）继续
            if t.state == STATE_ASKING:
                if t.confirm == CONFIRM_NO:
                    t.state = STATE_CANCELED
                    t.finished_at = int(time.time())
                    t.last_msg = "用户取消"
                    self._save()
                    await self._notify(f"🚫 已按你的回复取消抢报：《{t.name}》")
                    continue
                # 到期（无回复 / 已回 yes）→ 进入抢报
                if now >= t.ask_at + t.ask_wait * 1000:
                    if t.confirm != CONFIRM_YES:
                        t.confirm = CONFIRM_TIMEOUT
                        logger.info("[dmkj_finder] 询问无回复，按默认抢《%s》", t.name)
                    await self._execute(t)
                continue

            if t.state != STATE_PENDING:
                continue
            # 报名窗口已过且没抢 → 过期
            if t.end_ms and now > t.end_ms:
                t.state = STATE_EXPIRED
                t.finished_at = int(time.time())
                self._save()
                await self._notify(f"⌛ 抢报任务已过期：《{t.name}》（报名已截止）")
                continue
            # 该发询问了（开抢前 ask_wait 秒）
            if t.ask and not t.ask_at_ms and t.ask_wait > 0 and now >= t.ask_at:
                await self._ask(t)
                continue
            if t.fire_at_ms <= now <= (t.start_ms + 10 * 60 * 1000):
                await self._execute(t)

    async def _ask(self, t: GrabTask):
        """发出「是否抢」询问，进入 ASKING 状态等待回复。"""
        t.state = STATE_ASKING
        t.ask_at_ms = int(time.time() * 1000)
        t.confirm = CONFIRM_TIMEOUT
        self._save()
        when = time.strftime("%H:%M:%S", time.localtime(t.start_ms / 1000))
        text = (
            f"❓ 即将开抢：《{t.name}》\n"
            f"报名开放：{when}" + (f"（{t.note}）" if t.note else "") + "\n"
            f"ID：{t.activity_id}\n\n"
            f"要抢吗？{t.ask_wait} 秒内回复：\n"
            f"  · /dmkj yes —— 抢\n"
            f"  · /dmkj no —— 不抢\n"
            f"不回复则默认照抢。"
        )
        if self.confirm_fn:
            try:
                await self.confirm_fn(t, text)
            except Exception as e:
                logger.warning("[dmkj_finder] 发送抢报询问失败: %s", e)
        else:
            await self._notify(text)

    async def _execute(self, t: GrabTask):
        now_ms = int(time.time() * 1000)
        if t.state == STATE_RUNNING:
            return  # 防重入
        t.state = STATE_RUNNING
        self._save()
        logger.info("[dmkj_finder] 🎯 开始抢报《%s》（ID %s）", t.name, t.activity_id)

        # 询问期间可能已经过了报名窗口：直接判过期，别白打请求
        if t.end_ms and now_ms > t.end_ms:
            t.state = STATE_EXPIRED
            t.finished_at = int(time.time())
            self._save()
            await self._notify(f"⌛ 抢报任务已过期：《{t.name}》（询问期间报名已截止）")
            return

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
                await self._after_success(t)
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
            await self._after_success(t)
        else:
            await self._notify(f"❌ 抢报失败：《{t.name}》\n试了 {t.tries} 次\n最后响应：{t.last_msg}")

    async def _after_success(self, t: GrabTask):
        """抢到后的回调：交给插件决定是否继续抢同名活动的后续期次。"""
        if not self.on_success_fn:
            return
        try:
            await self.on_success_fn(t)
        except Exception as e:
            logger.warning("[dmkj_finder] 抢报成功回调异常: %s", e)

    async def _notify(self, text: str):
        if not self.notify_fn:
            return
        try:
            await self.notify_fn(text)
        except Exception as e:
            logger.warning("[dmkj_finder] 抢报结果通知失败: %s", e)
