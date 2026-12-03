"""AstrBot 插件：到梦空间活动探测 + AI 筛选推送。

工作流（省 token）：
1. 定时器每 poll_interval 秒拉一次活动列表（仅列表字段，极轻量）。
2. 用 SeenStore 过滤出「新增」活动，已见过的直接忽略（增量推送）。
3. 【开机总结+推荐】插件启动时先总结当前「全部」活动（总数 + 高/中/低性价比分布），
   再推送「推荐」的（高性价比、即评分达阈值）活动，让你一开机就掌握全貌 + 重点。
4. 仅对目标活动：拉详情取前 120 字说明 -> 交给 analyzer 评分。
5. analyzer 优先一次批量 LLM 调用（使用 AstrBot 已保存的模型）；未启用/失败则规则兜底（0 token）。
6. 被判定 push=true 的活动合并成一条消息推送到配置的会话。
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.api.message_components import Plain

# MessageChain 跨版本导入兼容
try:
    from astrbot.api.event import MessageChain
except ImportError:  # pragma: no cover
    from astrbot.core.message.message_event_result import MessageChain

# 主动推送时，新版本 send_message 收 MessageChain；旧版本收 MessageEventResult().message(...)。
# 两者都导入，发送时先试 MessageChain，失败再回退，兼容不同 AstrBot 版本。
try:
    from astrbot.api.event import MessageEventResult
except ImportError:  # pragma: no cover
    try:
        from astrbot.core.message.message_event_result import MessageEventResult
    except ImportError:
        MessageEventResult = None

# Image 组件（长图推送用）。个别版本路径不同或缺失时置 None，自动回退文本推送。
try:
    from astrbot.api.message_components import Image
except ImportError:  # pragma: no cover
    try:
        from astrbot.core.message.components import Image
    except ImportError:
        Image = None

# 导入兼容：AstrBot 可能以包或模块方式加载插件
try:
    from .dmkj_client import DmkjClient
    from .analyzer import judge, judge_rule, build_user_prompt, parse_llm_result
    from .seen_store import SeenStore
    from .grab_queue import GrabQueue, GrabTask
except ImportError:  # pragma: no cover
    from dmkj_client import DmkjClient
    from analyzer import judge, judge_rule, build_user_prompt, parse_llm_result
    from seen_store import SeenStore
    from grab_queue import GrabQueue, GrabTask

try:
    from astrbot.api import StarTools
except ImportError:  # pragma: no cover
    from astrbot.core.star.star_tools import StarTools

# 本地 Pillow 长图渲染（t2i 服务不可用时的兜底）；Pillow 缺失时置 None，仅剩文本回退
try:
    from .card_render import render_card
except ImportError:  # pragma: no cover
    try:
        from card_render import render_card
    except ImportError:
        render_card = None

PLUGIN_ID = "astrbot_plugin_dmkj_finder"
PLUGIN_VERSION = "1.3.2"

# ---------------- 同名活动判定 ----------------
# 到梦空间里同一活动常分多期（「xx讲座第2期」「xx讲座（第二期）」「xx讲座 - 3」），
# 归一化后名字相同即视为「同名活动」，用于「抢到一期后继续抢后续期次」。
_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
# 期次后缀：第N期 / N期 / 第N场 / N场次 / (第N期) / 【N】/ 二〇二四年 / 2024-2
_SEQ_PATTERNS = [
    re.compile(r"[（(\[【]\s*第?\s*[0-9一二三四五六七八九十百]+\s*[期场次讲季]\s*[)）\]】]"),
    re.compile(r"第\s*[0-9一二三四五六七八九十百]+\s*[期场次讲季]"),
    re.compile(r"(?<![0-9])\s*[0-9一二三四五六七八九十]+\s*[期场次](?![0-9])"),
    re.compile(r"[（(]\s*[0-9]{1,3}\s*[)）]\s*$"),
    re.compile(r"\s*[-—_－]\s*[0-9]{1,3}\s*$"),
]


def activity_base_name(name: str) -> str:
    """去掉期次/场次/年份等后缀，得到用于「同名」比较的基名。

    例：「心理健康讲座第2期」→「心理健康讲座」；
        「读书打卡（第二期）」→「读书打卡」；
        「志愿服务 - 3」→「志愿服务」。
    """
    s = str(name or "")
    for pat in _SEQ_PATTERNS:
        s = pat.sub("", s)
    # 去掉空白、标点，让「讲座·第2期」与「讲座（2）」也能归一
    s = re.sub(r"[\s\u3000·、,，.。:：;；!！?？\"'“”‘’《》<>~～\-—_－]+", "", s)
    return s.lower()


# 长图卡片模板（Jinja2）：白底 + 钢蓝主色 + 圆角卡片，full_page 截图即为长图
CARD_TMPL = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
body { font-family: "Microsoft YaHei","PingFang SC",sans-serif; background:#f5f7fa; margin:0; padding:24px; width:620px; }
.header { background:#2f5a8f; color:#fff; border-radius:14px; padding:20px 22px; }
.header h1 { margin:0 0 4px; font-size:22px; }
.header .sub { font-size:12px; opacity:.85; }
.stats { display:flex; gap:10px; margin-top:14px; }
.stat { flex:1; background:#fff; border-radius:12px; padding:10px 0; text-align:center; }
.stat .num { font-size:20px; font-weight:700; color:#2f5a8f; }
.stat .lbl { font-size:12px; color:#8a94a3; margin-top:2px; }
.tip { margin-top:12px; font-size:12px; opacity:.9; }
.card { background:#fff; border-radius:12px; padding:13px 15px; margin-top:12px; border-left:4px solid #4681c4; }
.card .top { display:flex; justify-content:space-between; align-items:center; gap:8px; }
.card .name { font-size:15px; font-weight:600; color:#2b2f36; line-height:1.4; }
.badge { font-size:12px; color:#fff; background:#4681c4; border-radius:9px; padding:2px 9px; white-space:nowrap; }
.badge.star { background:#d9822b; }
.meta { font-size:12px; color:#5b6472; margin-top:6px; }
.reason { font-size:12px; color:#4a5260; background:#f2f6fb; border-radius:8px; padding:6px 10px; margin-top:8px; line-height:1.5; }
.footer { text-align:center; color:#9aa4b2; font-size:11px; margin-top:14px; }
</style></head><body>
  <div class="header">
    <h1>{{ title }}</h1>
    <div class="sub">{{ date }} · 到梦空间活动探测</div>
    <div class="stats">
      <div class="stat"><div class="num">{{ total }}</div><div class="lbl">活动总数</div></div>
      <div class="stat"><div class="num">{{ stars }}</div><div class="lbl">⭐ 高性价比</div></div>
      <div class="stat"><div class="num">{{ ok }}</div><div class="lbl">✅ 中等</div></div>
      <div class="stat"><div class="num">{{ warn }}</div><div class="lbl">⚠️ 低性价比</div></div>
    </div>
    <div class="tip">🔎 已筛选 {{ items | length }} 条推荐（按评分排序 ↓）</div>
  </div>
  {% for it in items %}
  <div class="card">
    <div class="top">
      <div class="name">{{ it.name | e }}</div>
      <div class="badge {{ 'star' if it.score >= 70 else '' }}">{{ it.score }}分 · {{ it.label_short }}</div>
    </div>
    <div class="meta">💯 {{ it.credit }}　⏰ {{ it.time }}</div>
    <div class="reason">🤖 {{ it.reason | e }}</div>
  </div>
  {% endfor %}
  <div class="footer">astrbot_plugin_dmkj_finder · 分多且活少，自动帮你盯</div>
</body></html>"""


@register(PLUGIN_ID, "QKboss", "到梦空间活动探测与 AI 筛选推送（分多且活少）", PLUGIN_VERSION)
class DmkjFinderPlugin(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.config = config or {}
        self.scheduler = None
        self.seen: SeenStore | None = None
        # 登录态缓存（避免每分钟重复登录）
        self._client = None
        self._ctx = None
        # 推送目标会话（unified_msg_origin），用于解析 AstrBot 默认模型 provider
        self._push_umo: str | None = None
        # 统计
        self._last_poll_ts = 0.0
        self._last_new_count = 0
        self._last_error: str | None = None
        self._last_llm = "未使用"
        self._startup_done = False
        # 轮询互斥：保证同一时刻只有一次拉取在跑，避免定时任务叠乘
        self._poll_busy = False
        # 连续推送失败次数（成功即清零；微信 iLink 通道 ret=-2 频控惩罚期内连发会延长惩罚）
        self._send_fail_streak = 0
        # 登录账号信息（开机上线通知/状态用）
        self._login_info: dict | None = None
        # 抢报任务队列（预设任务，后台常驻），initialize() 中构造
        self.grab_queue: GrabQueue | None = None
        # 活动列表缓存（WebUI/LLM Tool 用，避免每次都拉一次列表）
        self._acts_cache: list = []
        self._acts_cache_ts = 0.0
        # WebUI 路由必须在 __init__ 里注册（早于 async initialize）
        self._web = (None, None, None)
        self._web_registered()

    async def initialize(self):
        # 数据目录：优先用框架接口（data/plugin_data/<plugin_name>），
        # 失败时按同一规范手工推算，避免个别版本 StarTools 接口差异导致插件加载即崩溃
        try:
            data_dir = StarTools.get_data_dir(PLUGIN_ID)
        except Exception as e:
            logger.warning("[dmkj_finder] get_data_dir 失败，回退到 data/plugin_data/%s: %s", PLUGIN_ID, e)
            _plugin_dir = os.path.dirname(os.path.abspath(__file__))      # .../data/plugins/<plugin>
            _data_root = os.path.dirname(os.path.dirname(_plugin_dir))    # .../data
            data_dir = os.path.join(_data_root, "plugin_data", PLUGIN_ID)
        os.makedirs(str(data_dir), exist_ok=True)
        self._data_dir = str(data_dir)
        self.seen = SeenStore(os.path.join(str(data_dir), "seen.json"))
        self._push_umo = self._normalize_umo((self.config.get("push", {}) or {}).get("session"))
        interval = int(self.config.get("poll_interval", 60))

        # 关键：把调度器显式绑定到 AstrBot 当前运行的事件循环。
        # 否则 APScheduler 可能挂到别的 loop 上，导致定时任务和开机任务永远不触发。
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.get_event_loop()

        self.scheduler = AsyncIOScheduler(event_loop=loop, timezone="Asia/Shanghai")
        # 常规增量轮询：首次延后到 poll_interval 秒后，避免与开机推送抢跑。
        # max_instances>1 配合下方 _tick 的互斥守卫，避免“上一轮未结束本轮被跳过”的告警；
        # misfire_grace_time/coalesce 让偶发延迟仍能合并执行而不是被丢弃。
        self.scheduler.add_job(
            self._tick,
            "interval",
            seconds=interval,
            id="dmkj_poll",
            next_run_time=datetime.now() + timedelta(seconds=max(interval, 15)),
            max_instances=5,
            misfire_grace_time=120,
            coalesce=True,
        )
        self.scheduler.start()

        # 抢报队列：预设任务后台常驻，重启不丢
        try:
            self.grab_queue = GrabQueue(
                self._data_dir,
                submit_fn=self._grab_submit,
                detail_fn=self._grab_detail,
                notify_fn=self._notify_grab,
                confirm_fn=self._grab_confirm_send,
                on_success_fn=self._grab_on_success,
            )
            self.grab_queue.start(loop)
        except Exception as e:
            logger.error("[dmkj_finder] 抢报队列启动失败（抢报功能不可用）: %s", e)

        # 开机总结+推荐：直接在运行中的 loop 上派发一次性任务（比 date 触发更稳，不受 misfire 影响）
        if self.config.get("startup_push", True):
            self._schedule_startup(loop)

        if not self._push_umo and not (self.config.get("push", {}) or {}).get("target_id"):
            logger.warning(
                "[dmkj_finder] ⚠️ 未配置推送目标（push.session），推送将无法送达！"
                "请在插件配置里点开「推送目标会话」下拉，从已记录的会话中选择一个。"
            )
        logger.info("[dmkj_finder] 已启动，轮询间隔 %ds，已记录活动 %d 条", interval, len(self.seen))

    def _schedule_startup(self, loop):
        """在运行中的事件循环上派发一次开机扫描；拿不到运行 loop 时回退到调度器的 date 触发。"""
        try:
            loop.call_soon(asyncio.ensure_future, self._delayed_startup())
        except RuntimeError:
            self.scheduler.add_job(
                self._startup_push,
                "date",
                run_date=datetime.now() + timedelta(seconds=5),
                id="dmkj_startup",
                misfire_grace_time=300,
            )

    async def _delayed_startup(self):
        await asyncio.sleep(3)  # 稍等 AstrBot 完全就绪
        await self._startup_push()

    async def terminate(self):
        if self.grab_queue:
            try:
                await self.grab_queue.stop()
                logger.info("[dmkj_finder] 抢报队列已停止")
            except Exception as e:
                logger.warning("[dmkj_finder] 抢报队列停止异常: %s", e)
        if self.scheduler:
            self.scheduler.shutdown(wait=False)
            logger.info("[dmkj_finder] 调度器已关闭")

    # ---------------- 推送目标解析 ----------------
    @staticmethod
    def _normalize_umo(raw) -> str | None:
        """规范化配置里选中的会话标识（WebUI 的 umo 选择器会给字符串，也兼容 list 取第一个）。"""
        if isinstance(raw, (list, tuple)):
            raw = raw[0] if raw else ""
        s = str(raw or "").strip()
        if not s:
            return None
        # 全角冒号 / 多余空格容错
        s = s.replace("：", ":").replace(" ", "")
        return s or None

    def _resolve_push_session(self) -> str | None:
        """把配置里的会话解析成可发送的 UMO。

        会话选择器保存的就应该是完整 UMO（平台ID:消息类型:会话ID）。但用户可能：
          - 只填了 平台ID:消息类型（缺 session_id）；
          - 用了通配 * 之类不适用于 send_message 的值。
        这类情况下退回用平台里已知的会话兜底，避免推送静默失败。
        """
        umo = self._normalize_umo((self.config.get("push", {}) or {}).get("session")) or self._push_umo
        if not umo:
            return None
        parts = umo.split(":")
        valid = len(parts) >= 3 and parts[0] and parts[1] and parts[2]
        if valid:
            return umo
        logger.warning("[dmkj_finder] push.session 格式不完整（%s），尝试自动补全会话", umo)
        return self._guess_umo(parts[0] if parts else "")

    def _guess_umo(self, hint_platform: str = "") -> str | None:
        """从 AstrBot 已缓存的会话里猜一个可发送的 UMO（尽量匹配配置里的平台）。"""
        for cache_attr in ("platform_message_history", "cached_umo_list", "platform_manager"):
            obj = getattr(self.context, cache_attr, None)
            if not obj:
                continue
            candidates = []
            if isinstance(obj, dict):
                candidates = list(obj.keys())
            elif isinstance(obj, (list, tuple, set)):
                candidates = [str(x) for x in obj]
            for c in candidates:
                s = str(c).replace("：", ":").strip()
                p = s.split(":")
                if len(p) < 3 or not all(p[:3]):
                    continue
                # 排除内存里的临时构建对象名
                if s in ("platform_message_history",):
                    continue
                if hint_platform and p[0] != hint_platform:
                    continue
                logger.info("[dmkj_finder] 自动补全推送会话：%s", s)
                return s
        logger.warning(
            "[dmkj_finder] 无法自动补全会话，push.session=%r 不可用于发送。"
            "请用 /dmkj session 取当前会话标识，填到 push.session。",
            hint_platform or "",
        )
        return None

    # ---------------- 拉取核心 ----------------
    def _poll_sync(self, filter_new: bool = True):
        """同步拉取 + 取详情摘要。在 to_thread 中执行，避免阻塞事件循环。

        filter_new=True  -> 只返回去重后的新增活动（增量轮询用）
        filter_new=False -> 返回当前全部活动（开机全量快照用）
        """
        acc = self.config.get("account", {}) or {}
        if not acc.get("phone") or not acc.get("password"):
            return [], "未配置 account.phone / account.password"
        try:
            client = self._client
            ctx = self._ctx
            if client is None or ctx is None:
                client = DmkjClient(
                    version=self.config.get("version", "4.9.8"),
                    timeout=int(self.config.get("timeout", 12)),
                )
                ctx = client.login(acc["phone"], acc["password"])
                self._client = client
                self._ctx = ctx
                self._login_info = {
                    "name": ctx.get("name") or "?",
                    "school": ctx.get("school") or "?",
                    "uid": ctx.get("uid"),
                    "phone": self._mask_phone(acc.get("phone") or ""),
                }
                logger.info(
                    "[dmkj_finder] ✅ 登录成功：%s（%s）uid=%s",
                    ctx.get("name") or "?", ctx.get("school") or "?", ctx.get("uid"),
                )

            acts = client.list_activities(ctx, self._fetch_search())
            pool = self.seen.filter_new(acts) if filter_new else acts
            mode = "新增" if filter_new else "全量"
            logger.info(
                "[dmkj_finder] 📋 轮询结果：到梦空间列表共 %d 条，%s待处理 %d 条",
                len(acts), mode, len(pool),
            )

            def _fetch_detail(a):
                try:
                    return self._enrich_one(client, ctx, a)
                except Exception:
                    return a

            # 并发拉详情（最多 5 并发，兼顾速度与对服务端友好）。无活动时直接返回。
            if not pool:
                return [], None
            with ThreadPoolExecutor(max_workers=min(5, len(pool))) as ex:
                enriched = list(ex.map(_fetch_detail, pool))
            return enriched, None
        except Exception as e:
            # 多半是 token 过期，清空缓存下次重登
            self._client = None
            self._ctx = None
            return [], f"轮询异常: {e}"

    # ---------------- 评分 + 推送（增量与开机共用） ----------------
    async def _process_activities(self, acts: list, title: str = "【到梦空间·新活动】",
                                  summarize: bool = False, push_all: bool = False):
        llm = self.config.get("llm", {}) or {}
        if llm.get("enabled"):
            if llm.get("base_url") and llm.get("api_key"):
                results = await asyncio.to_thread(judge, acts, self.config)
                self._last_llm = "直连"
            else:
                results = await self._llm_via_astrabot(acts, self.config)
                self._last_llm = "AstrBot 模型"
        else:
            results = judge_rule(acts, self.config)
            self._last_llm = "规则兜底"
        if results is None:
            results = judge_rule(acts, self.config)

        # 推送集合：push_all=True 推全部（手动全量），否则只推评分达阈值的高性价比活动（推荐）。
        to_push = results if push_all else [r for r in results if r.get("push")]

        # 只推「能报名」的活动：规划中/报名中、未报满、未报名、无院系限制拦截
        filter_join = (self.config.get("push", {}) or {}).get("only_joinable", True)
        if filter_join and to_push:
            by_id = {a["activityId"]: a for a in acts}
            kept, dropped = [], 0
            for r in to_push:
                a = by_id.get(r["id"]) or {}
                state, _note = self._join_state(a)
                if state in ("joinable", "upcoming"):
                    kept.append(r)
                else:
                    dropped += 1
            if dropped:
                logger.info("[dmkj_finder] 🚫 已过滤 %d 条不可报名活动（已报名/已截止/已满/受限）", dropped)
            to_push = kept

        # 组装消息：标题 +（可选）总结所有活动 + 推荐活动明细
        parts = [title]
        if summarize:
            parts.append(self._build_summary(acts, results))
        if to_push:
            parts.append(self._render_blocks(acts, to_push))
        text = "\n".join(parts)

        if len(parts) > 1:  # 至少要有「总结」或「推荐明细」才发送
            push_cfg = self.config.get("push", {}) or {}
            try:
                image_min = int(push_cfg.get("image_min", 6) or 6)
            except (TypeError, ValueError):
                image_min = 6
            sent = False
            # 推荐较多时用长图卡片（更清爽）；少量推荐用文本更直接；渲染失败自动回退文本
            if push_cfg.get("as_image", True) and Image is not None and len(to_push) >= image_min:
                sent = await self._send_image_card(acts, results, to_push, title)
            if not sent:
                await self._send(text)

        # 无论推送成功与否，都标记为已见，避免反复判断
        for a in acts:
            self.seen.add(a["activityId"])

        self._last_poll_ts = time.time()
        self._last_new_count = len(acts)
        self._last_error = None
        logger.info(
            "[dmkj_finder] 📤 已处理 %d 条，推送推荐 %d 条（评分方式：%s）",
            len(acts), len(to_push), self._last_llm,
        )
        return len(to_push)

    async def _tick(self):
        """常规增量轮询：只处理去重后的新增活动。"""
        if self._poll_busy:
            logger.debug("[dmkj_finder] 上一轮轮询仍在进行，本次跳过")
            return
        self._poll_busy = True
        try:
            new, err = await asyncio.to_thread(self._poll_sync, True)
            if err:
                self._last_error = err
                logger.warning("[dmkj_finder] %s", err)
                return
            if not new:
                self._last_poll_ts = time.time()
                self._last_error = None
                return
            await self._process_activities(new)
        except Exception as e:
            self._last_error = str(e)
            logger.exception("[dmkj_finder] tick 出错")
        finally:
            self._poll_busy = False

    async def _startup_push(self):
        """开机：先推上线通知（状态/账号/剩余处理量），再总结全部活动并推送推荐的（高性价比）活动。"""
        if self._poll_busy:
            logger.info("[dmkj_finder] 已有轮询在进行，本次开机/全量扫描跳过")
            return
        self._poll_busy = True
        try:
            all_acts, err = await asyncio.to_thread(self._poll_sync, False)
            # 上线通知：无论成功失败都发一条，让用户确认推送链路通、知道登的哪个号
            remaining = len(self.seen.filter_new(all_acts)) if all_acts else 0
            await self._send_startup_notice(total=len(all_acts), remaining=remaining, err=err)
            await self._pace()  # 微信 iLink 突发频控：上线通知和长图之间留间隔
            if err:
                self._last_error = err
                logger.warning("[dmkj_finder] 开机扫描失败: %s", err)
                return
            if not all_acts:
                logger.info("[dmkj_finder] 开机检测：当前无活动")
                self._startup_done = True
                return
            n = await self._process_activities(
                all_acts, title="【到梦空间·开机总结】", summarize=True, push_all=False
            )
            self._startup_done = True
            logger.info("[dmkj_finder] 开机完成：共 %d 活动，推送推荐 %d 条", len(all_acts), n)
        except Exception as e:
            self._last_error = str(e)
            logger.exception("[dmkj_finder] 开机扫描出错")
        finally:
            self._poll_busy = False

    # ---------------- LLM（AstrBot 已保存的模型） ----------------
    async def _llm_via_astrabot(self, activities, cfg):
        """分批调用 AstrBot 模型评分：每批活动数少 → 单次响应快，降低超时概率。
        某一批失败只让该批降级规则，不影响其他批。"""
        llm_cfg = cfg.get("llm") or {}
        provider = llm_cfg.get("provider")
        try:
            batch_size = max(1, int(llm_cfg.get("batch_size") or 12))
        except (TypeError, ValueError):
            batch_size = 12

        results = []
        total_batches = (len(activities) + batch_size - 1) // batch_size
        for i in range(0, len(activities), batch_size):
            chunk = activities[i:i + batch_size]
            batch_no = i // batch_size + 1
            try:
                prompt = build_user_prompt(chunk)
                text = await self._llm_complete(prompt, provider)
                results.extend(parse_llm_result(text, chunk, cfg))
                logger.info("[dmkj_finder] 🤖 LLM 批次 %d/%d 完成（%d 条）", batch_no, total_batches, len(chunk))
            except Exception as e:
                logger.warning(
                    "[dmkj_finder] LLM 批次 %d/%d 调用失败（%d 条），该批降级规则: %s",
                    batch_no, total_batches, len(chunk), e,
                )
                results.extend(judge_rule(chunk, cfg))
        return results

    async def _llm_complete(self, prompt: str, provider_override: str | None = None) -> str:
        provider_id = await self._resolve_provider_id(provider_override)
        llm_resp = await self.context.llm_generate(chat_provider_id=provider_id, prompt=prompt)
        if llm_resp is None:
            raise RuntimeError("llm_generate 返回 None")
        text = getattr(llm_resp, "completion_text", None)
        if text is None and isinstance(llm_resp, dict):
            text = llm_resp.get("completion_text")
        if not text:
            raise RuntimeError("LLM 返回内容为空")
        return text

    async def _resolve_provider_id(self, override=None):
        """解析用于定时任务的聊天模型 provider：
        1) 配置指定的 provider id；
        2) 推送目标会话(push.session)对应的 provider；
        3) 不传 umo 让 AstrBot 取默认；
        4) 全局配置里的 default_provider；
        5) 已注册的第一个模型。
        """
        if override:
            return override
        for attempt in (self._resolve_push_session(), None):
            try:
                pid = await self.context.get_current_chat_provider_id(umo=attempt)
                if pid:
                    return pid
            except Exception:
                pass
        try:
            cfg = self.context.get_config()
            pid = (
                cfg.get("default_provider")
                or (cfg.get("provider") or {}).get("default")
                or (cfg.get("provider") or {}).get("default_provider")
            )
            if pid:
                return pid
        except Exception:
            pass
        try:
            llms = getattr(self.context, "llms", None)
            if llms:
                return llms[0].llm_name
        except Exception:
            pass
        return None

    # ---------------- 推送 ----------------
    # ---------------- 报名窗口判定 ----------------
    def _join_state(self, a: dict):
        """判定活动报名状态。返回 (state, note)：
        state ∈ {"joinable", "upcoming", "full", "joined", "closed", "blocked"}
        """
        if a.get("injoin") or (a.get("signupid") or 0):
            return "joined", "已报名"
        if a.get("unable_reason"):
            return "blocked", a.get("unable_reason")

        now = int(time.time() * 1000)
        start = int(a.get("joinstartdate") or 0)
        end = int(a.get("joinenddate") or 0)

        # 名额是否已满（joinmaxnum 为 "不限" 或数字；join_num 为已报名人数）
        maxnum_raw = str(a.get("joinmaxnum") or "").strip()
        join_num = int(a.get("join_num") or 0)
        if maxnum_raw.isdigit() and join_num >= int(maxnum_raw) and int(maxnum_raw) > 0:
            return "full", f"名额已满 {join_num}/{maxnum_raw}"

        if end and now > end:
            return "closed", "报名已结束"
        if start and now < start:
            return "upcoming", "待开放"
        return "joinable", "报名中"

    def _short_joindate(self, a: dict) -> str:
        """把 joindate 字符串缩短显示。"""
        s = (a.get("joindate") or "").strip()
        return s if s else "见活动详情"

    def _fmt(self, a: dict, r: dict) -> str:
        name = a.get("name", "")
        credit = a.get("credit")
        t = a.get("activitytime") or a.get("statusText") or ""
        state, note = self._join_state(a)
        way = "先到先得" if "报名制" in str(a.get("joinwaydesc") or "") else (
            "评审制" if "评审制" in str(a.get("joinwaydesc") or "") else "见详情")
        return (
            f"📌 {name}\n"
            f"💯 学分：{credit}　⏰ {t}\n"
            f"🏷 报名：{note}（{way}）　🕐 {self._short_joindate(a)}\n"
            f"🤖 {r['reason']}\n"
            f"🔗 ID：{a.get('activityId')}"
        )

    def _render_blocks(self, activities: list, results: list) -> str:
        by_id = {a["activityId"]: a for a in activities}
        blocks = []
        for r in results:
            a = by_id.get(r["id"])
            if a:
                blocks.append(self._fmt(a, r))
        return "\n──────────\n".join(blocks)

    def _build_summary(self, acts: list, results: list) -> str:
        """对所有活动的统计总结（不消耗额外 token，基于评分结果聚合）。"""
        total = len(acts)
        stars = sum(1 for r in results if (r.get("score") or 0) >= 70)
        ok = sum(1 for r in results if 40 <= (r.get("score") or 0) < 70)
        warn = sum(1 for r in results if (r.get("score") or 0) < 40)
        rec = sum(1 for r in results if r.get("push"))
        return (
            "📊 当前共 {total} 个活动\n"
            "  · ⭐高性价比（分多活少）：{stars} 个\n"
            "  · ✅中等：{ok} 个\n"
            "  · ⚠️低性价比：{warn} 个\n"
            "🔎 已为你筛选出 {rec} 个推荐活动 ↓"
        ).format(total=total, stars=stars, ok=ok, warn=warn, rec=rec)

    @staticmethod
    def _mask_phone(phone: str) -> str:
        p = str(phone or "")
        if len(p) >= 7:
            return p[:3] + "****" + p[-4:]
        return "***" if p else "未填"

    async def _send_startup_notice(self, total: int, remaining: int, err: str | None = None):
        """开机上线通知：插件状态 + 登录账号 + 剩余处理量。无论开机扫描成败都发一条。"""
        if not self.config.get("startup_notice", True):
            return
        info = self._login_info or {}
        interval = self.config.get("poll_interval", 60)
        lines = ["🟢 到梦空间助手已上线" + ("（异常）" if err else "")]
        lines.append(f"· 版本 {PLUGIN_VERSION} ｜ 轮询间隔 {interval}s")
        if err:
            msg = str(err)
            lines.append("· 登录/拉取失败：" + (msg[:80] + "…" if len(msg) > 80 else msg))
            lines.append("· 请检查 account 配置或网络，之后每轮轮询会自动重试")
        else:
            lines.append(f"· 登录账号：{info.get('name', '?')}（{info.get('school', '?')}）")
            lines.append(f"· 绑定手机：{info.get('phone', '未填')}　uid：{info.get('uid', '-')}")
            lines.append(f"· 活动总量：{total} 条 ｜ 剩余待处理：{remaining} 条")
            lines.append("开机总结与推荐马上送达 ↓")
        await self._send("\n".join(lines))

    @staticmethod
    def _short_label(score: int) -> str:
        if score >= 70:
            return "高性价比"
        if score >= 40:
            return "中等"
        return "低性价比"

    def _collect_card_data(self, acts: list, results: list, to_push: list, title: str) -> dict:
        """组装长图模板数据：统计 + 推荐明细（按评分降序）。"""
        by_id = {a["activityId"]: a for a in acts}
        items = []
        for r in sorted(to_push, key=lambda x: -(x.get("score") or 0)):
            a = by_id.get(r["id"])
            if not a:
                continue
            items.append({
                "name": a.get("name") or "未命名活动",
                "credit": a.get("credit") or "-",
                "time": a.get("activitytime") or a.get("statusText") or "",
                "score": r.get("score") or 0,
                "reason": r.get("reason") or "",
                "label_short": self._short_label(r.get("score") or 0),
            })
        stars = sum(1 for r in results if (r.get("score") or 0) >= 70)
        ok = sum(1 for r in results if 40 <= (r.get("score") or 0) < 70)
        warn = sum(1 for r in results if (r.get("score") or 0) < 40)
        return {
            "title": title,
            "date": time.strftime("%Y-%m-%d %H:%M"),
            "total": len(acts),
            "stars": stars, "ok": ok, "warn": warn,
            "items": items,
        }

    def _send_gap(self) -> int:
        """同一轮推送多条消息之间的间隔秒数（微信 iLink 有突发频控，间隔太短会触发惩罚）。"""
        try:
            return max(0, int((self.config.get("push", {}) or {}).get("send_gap", 3) or 3))
        except (TypeError, ValueError):
            return 3

    def _send_backoff(self) -> int:
        """推送失败后的退避秒数。"""
        try:
            return max(5, int((self.config.get("push", {}) or {}).get("send_backoff", 15) or 15))
        except (TypeError, ValueError):
            return 15

    async def _pace(self):
        """多条消息之间的节流间隔。"""
        gap = self._send_gap()
        if gap > 0:
            await asyncio.sleep(gap)

    async def _send_image_card(self, acts: list, results: list, to_push: list, title: str,
                               session_override: str | None = None) -> bool:
        """把总结+推荐渲染成长图推送。两级渲染：AstrBot t2i(HTML) → 本地 Pillow → 失败返回 False（回退文本）。

        session_override：测试指令用，直接发到指定会话而不读 push.session。
        渲染方式记录在 self._last_image_renderer（"AstrBot t2i" / "本地 Pillow" / None）。
        """
        self._last_image_renderer = None
        if Image is None or not ((hasattr(self, "html_render")) or render_card is not None):
            return False
        data = self._collect_card_data(acts, results, to_push, title)

        image_comp = None
        # 1) AstrBot 文转图（HTML 卡，效果最佳）
        if hasattr(self, "html_render"):
            try:
                url = await self.html_render(CARD_TMPL, data)
                image_comp = Image.fromURL(url)
                self._last_image_renderer = "AstrBot t2i"
                logger.info("[dmkj_finder] 🖼 长图已由 AstrBot t2i 渲染")
            except Exception as e:
                logger.warning("[dmkj_finder] t2i 渲染失败（%s），改用本地 Pillow 渲染", e)

        # 2) 本地 Pillow（不依赖远程服务与浏览器）
        if image_comp is None and render_card is not None:
            try:
                path = render_card(data, os.path.join(self._data_dir, "dmkj_card.png"))
                image_comp = Image.fromFileSystem(path)
                self._last_image_renderer = "本地 Pillow"
                logger.info("[dmkj_finder] 🖼 长图已由本地 Pillow 渲染：%s", path)
            except Exception as e:
                logger.warning("[dmkj_finder] 本地 Pillow 渲染失败: %s", e)

        if image_comp is None:
            return False

        try:
            push = self.config.get("push", {}) or {}
            session = session_override or self._resolve_push_session()
            if session:
                await self.context.send_message(session, MessageChain([image_comp]))
                self._send_fail_streak = 0
                logger.info("[dmkj_finder] 🖼 长图已推送至会话：%s", session)
                return True
            elif push.get("target_id"):
                t = "GroupMessage" if push.get("is_group") else "PrivateMessage"
                platform = push.get("platform_id") or "aiocqhttp"
                await StarTools.send_message_by_id(t, push["target_id"], MessageChain([image_comp]), platform=platform)
                self._send_fail_streak = 0
                logger.info("[dmkj_finder] 🖼 长图已推送至：%s %s(%s)", platform, t, push["target_id"])
                return True
            else:
                logger.warning(
                    "[dmkj_finder] ⚠️ 未配置推送目标（push.session 或 push.target_id），不会推送。"
                    "请在插件配置的「推送目标会话」下拉里选一个会话。"
                )
                return False
        except Exception as e:
            self._send_fail_streak += 1
            logger.warning("[dmkj_finder] 长图发送失败，回退文本推送: %s", e)
            # 微信 iLink 通道对突发推送有频控惩罚（ret=-2 prepare failed），惩罚期内继续发会延长惩罚；
            # 这里退避一段时间再放行文本回退，避免热重试。
            await asyncio.sleep(self._send_backoff())
            return False

    async def _send(self, text: str):
        push = self.config.get("push", {}) or {}
        session = self._resolve_push_session()
        chain = MessageChain([Plain(text)])
        # 止损：微信 iLink 通道频控惩罚期内连发会延长惩罚，连续失败 2 次后本次放弃
        if self._send_fail_streak >= 2:
            logger.error(
                "[dmkj_finder] ❌ 推送已连续失败 %d 次（微信 iLink 通道频控惩罚期，ret=-2 prepare failed）。"
                "本次推送放弃，不再重试以免延长惩罚。恢复方法：给机器人发一条任意消息即可立即激活会话。",
                self._send_fail_streak,
            )
            return
        try:
            if session:
                await self.context.send_message(session, chain)
                self._send_fail_streak = 0
                logger.info("[dmkj_finder] 📨 消息已推送至会话：%s", session)
                return
            elif push.get("target_id"):
                t = "GroupMessage" if push.get("is_group") else "PrivateMessage"
                platform = push.get("platform_id") or "aiocqhttp"
                await StarTools.send_message_by_id(t, push["target_id"], chain, platform=platform)
                self._send_fail_streak = 0
                logger.info("[dmkj_finder] 📨 消息已推送至：%s %s(%s)", platform, t, push["target_id"])
                return
            else:
                logger.warning(
                    "[dmkj_finder] ⚠️ 未配置推送目标（push.session 或 push.target_id），不会推送。"
                    "请在插件配置的「推送目标会话」下拉里选一个会话。"
                )
                return
        except Exception as e:
            self._send_fail_streak += 1
            logger.warning("[dmkj_finder] send_message(MessageChain) 失败: %s；退避 %ds 后尝试 MessageEventResult 回退",
                           e, self._send_backoff())
            await asyncio.sleep(self._send_backoff())
            if MessageEventResult is not None:
                try:
                    await self.context.send_message(session, MessageEventResult().message(text))
                    self._send_fail_streak = 0
                    logger.info("[dmkj_finder] 📨 消息已推送至会话（回退方式）：%s", session)
                    return
                except Exception as e2:
                    self._send_fail_streak += 1
                    logger.error(
                        "[dmkj_finder] ❌ 回退发送也失败: %s（连续失败 %d 次，本次止损不再重试）。"
                        "微信 iLink 通道频控惩罚期内继续发送会延长惩罚；给机器人发一条任意消息即可立即恢复会话。",
                        e2, self._send_fail_streak,
                    )
            else:
                logger.exception("[dmkj_finder] 推送失败（无 MessageEventResult 可用）: %s", e)

    # ---------------- 抢报（手动指定活动） ----------------
    async def _grab_activity(self, activity_id, lead: int = 2, interval_ms: int = 800, max_try: int = 8):
        """到点抢报名。lead 秒前开始，每 interval_ms 重试一次，最多 max_try 次。

        返回 (ok: bool, message: str)。纯手动触发（/dmkj grab），轮询不会自动调用。
        """
        if self._client is None or self._ctx is None:
            # 先登录（复用 _poll_sync 的登录逻辑）
            await asyncio.to_thread(self._poll_sync, False)
            if self._client is None or self._ctx is None:
                return False, "登录失败，无法抢报"

        def _detail():
            return self._client.get_detail(self._ctx, activity_id) or {}

        d = await asyncio.to_thread(_detail)
        if not d:
            return False, f"活动 {activity_id} 详情获取失败（ID 是否正确？）"

        name = d.get("name") or str(activity_id)
        way_desc = str(d.get("joinWayDesc") or "")
        way = "报名制（先到先得）" if "报名制" in way_desc else (
            "评审制（按审核录取）" if "评审制" in way_desc else "未知")
        if d.get("injoin") or d.get("signUpId"):
            return True, f"《{name}》你已经报过名了，无需抢"
        if d.get("unableJoinReason"):
            return False, f"《{name}》无法报名：{d.get('unableJoinReason')}"

        start_ms = int(d.get("joinstartdate") or 0)
        now_ms = int(time.time() * 1000)
        wait_ms = start_ms - now_ms - lead * 1000
        if start_ms and wait_ms > 0:
            logger.info("[dmkj_finder] ⏳ 抢报排队：《%s》将于 %s 开放，等待 %.1f 秒",
                        name, d.get("joindate"), wait_ms / 1000)
            await asyncio.sleep(wait_ms / 1000)

        logger.info("[dmkj_finder] 🎯 开始抢报《%s》（%s，最多试 %d 次）", name, way, max_try)
        last_msg = ""
        for i in range(1, max_try + 1):
            try:
                resp = await asyncio.to_thread(self._client.submit_signup, self._ctx, activity_id)
            except Exception as e:
                resp = {"code": "err", "msg": str(e)}
            code = str(resp.get("code") or "")
            msg = str(resp.get("msg") or "")
            if code == "100":
                logger.info("[dmkj_finder] ✅ 抢报成功：《%s》（第 %d 次）", name, i)
                return True, f"✅ 抢报成功：《{name}》（第 {i} 次尝试）\n{msg}"
            last_msg = f"{code} {msg}".strip()
            logger.warning("[dmkj_finder] 第 %d 次抢报未成功：《%s》-> %s", i, name, last_msg)
            if i < max_try:
                await asyncio.sleep(interval_ms / 1000)
        return False, f"❌ 抢报失败：《{name}》（试了 {max_try} 次）\n最后响应：{last_msg}"

    # ---------------- 指令 ----------------
    @filter.command_group("dmkj")
    def dmkj(self):
        pass

    @dmkj.command("now")
    async def dmkj_now(self, event: AstrMessageEvent):
        """立即轮询一次到梦空间（增量模式）"""
        await self._tick()
        if self._last_error:
            yield event.plain_result(f"轮询失败：{self._last_error}")
        else:
            yield event.plain_result(f"轮询完成，本次处理 {self._last_new_count} 个活动（评分方式：{self._last_llm}）。")

    @dmkj.command("scan")
    @dmkj.command("pushall")
    async def dmkj_scan(self, event: AstrMessageEvent):
        """立即做一次全量扫描：总结所有活动并推送推荐的（忽略去重）"""
        await self._startup_push()
        if self._last_error:
            yield event.plain_result(f"全量扫描失败：{self._last_error}")
        else:
            yield event.plain_result(f"全量扫描完成（评分方式：{self._last_llm}）。")

    @dmkj.command("status")
    async def dmkj_status(self, event: AstrMessageEvent):
        """查看插件运行状态"""
        last = self._last_poll_ts
        last_s = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else "从未"
        llm = self.config.get("llm", {}) or {}
        mode = "AI 模型(AstrBot)" if llm.get("enabled") else "规则兜底"
        seen_n = len(self.seen) if self.seen else 0
        push_cfg = self.config.get("push", {}) or {}
        target = self._resolve_push_session() or push_cfg.get("target_id") or "（未配置！请在插件配置里选择推送会话）"
        acc = self._login_info or {}
        yield event.plain_result(
            "到梦空间探测插件状态\n"
            f"· 版本：{PLUGIN_VERSION}\n"
            f"· 模式：{mode}\n"
            f"· 登录账号：{acc.get('name', '未登录')}（{acc.get('school', '-')}）\n"
            f"· 上次评分方式：{self._last_llm}\n"
            f"· 已记录活动：{seen_n}\n"
            f"· 上次轮询：{last_s}\n"
            f"· 上次处理：{self._last_new_count}\n"
            f"· 推送目标：{target}\n"
            f"· 抢报队列：进行中 {len(self.grab_queue.pending()) if self.grab_queue else 0} 个"
            f"　开抢前询问：{'开（' + str(self._ask_wait()) + 's，无回复默认抢）' if self._ask_enabled() else '关'}"
            f"　同名继续抢：{'开' if self._continue_same_enabled() else '关'}\n"
            f"· 开机总结推送：{'已完成' if self._startup_done else '未执行'}\n"
            f"· 最后错误：{self._last_error or '无'}"
        )

    @dmkj.command("image")
    async def dmkj_image(self, event: AstrMessageEvent):
        """测试长图渲染与发送链路（t2i → 本地 Pillow 双保险），直接发到当前会话"""
        now = time.strftime("%m-%d %H:%M")
        acts = [
            {"activityId": "T1", "name": "【测试】劳动教育讲座（线上观看）", "credit": "0.02学分", "activitytime": now},
            {"activityId": "T2", "name": "【测试】校园读书打卡活动", "credit": "0.05学分", "activitytime": now},
            {"activityId": "T3", "name": "【测试】迎新晚会节目排练", "credit": "0.1学分", "activitytime": now},
        ]
        results = [
            {"id": "T1", "score": 82, "label": "⭐ 高性价比", "reason": "线上观看，签到即可，几乎零付出", "push": True},
            {"id": "T2", "score": 68, "label": "✅ 中等", "reason": "每日打卡略占时间，但学分尚可", "push": True},
            {"id": "T3", "score": 35, "label": "⚠️ 低性价比", "reason": "需多次排练+彩排，时间成本高", "push": True},
        ]
        if Image is None:
            yield event.plain_result("❌ Image 组件不可用（当前 AstrBot 版本缺少消息图片组件），无法发长图")
            return
        yield event.plain_result("⏳ 正在渲染测试长图…")
        ok = await self._send_image_card(acts, results, results, "【到梦空间·长图测试】",
                                         session_override=event.unified_msg_origin)
        renderer = getattr(self, "_last_image_renderer", None)
        if ok:
            yield event.plain_result(f"✅ 长图测试成功（渲染方式：{renderer}）")
        else:
            yield event.plain_result(
                f"❌ 长图测试失败（渲染方式：{renderer or '无可用渲染器'}）。"
                "详情看控制台日志：t2i 与本地 Pillow 都失败时会回退文本。"
            )

    @dmkj.command("grab")
    async def dmkj_grab(self, event: AstrMessageEvent, activity_id: str = ""):
        """预设抢报任务（后台常驻，开放前 2 秒自动抢）：/dmkj grab 活动ID"""
        aid = (activity_id or "").strip()
        if not aid:
            yield event.plain_result(
                "用法：/dmkj grab <活动ID>\n"
                "活动ID 见推送消息里的「🔗 ID：xxxxxxx」或 WebUI 活动列表\n"
                "插件会把它存进抢报队列（重启不丢），在报名开放前 2 秒开始自动重试提交，"
                "成功/失败都会推送到本会话。\n"
                "查看队列：/dmkj tasks　　取消：/dmkj cancel <活动ID>"
            )
            return
        if self.grab_queue is None:
            yield event.plain_result("❌ 抢报队列未启动，请检查插件日志")
            return

        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            yield event.plain_result(f"❌ 活动 {aid} 详情获取失败（ID 是否正确？）")
            return
        name = d.get("name") or aid
        if d.get("injoin") or d.get("signUpId"):
            yield event.plain_result(f"《{name}》你已经报过名了，无需抢")
            return
        if d.get("unableJoinReason"):
            yield event.plain_result(f"❌《{name}》无法报名：{d.get('unableJoinReason')}")
            return
        start_ms = int(d.get("joinstartdate") or 0)
        if not start_ms:
            yield event.plain_result(f"❌《{name}》未解析到报名开放时间，无法预设")
            return

        task = self.grab_queue.add(self._make_grab_task(
            aid, name, start_ms, int(d.get("joinenddate") or 0),
            str(d.get("joinWayDesc") or ""),
        ))
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_ms / 1000))
        if task.state != "pending":
            yield event.plain_result(f"《{name}》已有进行中的抢报任务（{task.status_text()}）")
            return
        yield event.plain_result(
            f"🎯 已预设抢报：《{name}》（ID {aid}）\n"
            f"报名开放：{when}（{d.get('joinWayDesc') or '方式未知'}）\n"
            f"将在开放前 {task.lead} 秒开始，每 {task.interval_ms}ms 重试，最多 {task.max_retry} 次\n"
            f"结果会推送到配置的推送会话；查队列 /dmkj tasks"
        )

    @dmkj.command("session")
    async def dmkj_session(self, event: AstrMessageEvent):
        """打印当前会话标识，用于在配置「推送目标会话」选择器里手动粘贴"""
        yield event.plain_result(
            "当前会话标识：\n"
            f"{event.unified_msg_origin}\n\n"
            "推荐做法：打开本插件配置 → 「推送目标会话」→ 直接下拉选择这个会话；\n"
            "若下拉里没有，可把上面这一行粘贴进去。"
        )

    @dmkj.command("tasks")
    async def dmkj_tasks(self, event: AstrMessageEvent):
        """查看预设抢报任务队列"""
        q = self.grab_queue
        if q is None:
            yield event.plain_result("❌ 抢报队列未启动")
            return
        if not q.tasks:
            yield event.plain_result("暂无抢报任务。用 /dmkj grab <活动ID> 预设一个。")
            return
        lines = [f"🎯 抢报任务（{len(q.tasks)} 条，进行中 {len(q.pending())} 条）"]
        for t in q.tasks[:20]:
            when = time.strftime("%m-%d %H:%M", time.localtime(t.start_ms / 1000)) if t.start_ms else "-"
            lines.append(f"· {t.status_text()}《{t.name or t.activity_id}》")
            lines.append(f"  ID {t.activity_id}　开放 {when}　尝试 {t.tries}/{t.max_retry}")
            if t.last_msg:
                lines.append(f"  最后响应：{t.last_msg[:60]}")
        lines.append("\n/dmkj cancel <ID> 取消　　/dmkj tasks clear 清理已结束")
        yield event.plain_result("\n".join(lines))

    @dmkj.command("yes")
    async def dmkj_yes(self, event: AstrMessageEvent, activity_id: str = ""):
        """确认要抢：/dmkj yes（对所有待确认任务）或 /dmkj yes <活动ID>"""
        q = self.grab_queue
        if q is None:
            yield event.plain_result("❌ 抢报队列未启动")
            return
        n = q.answer((activity_id or "").strip(), want=True)
        if n:
            yield event.plain_result(f"✅ 收到，将按计划抢报（{n} 个任务）")
        else:
            yield event.plain_result("当前没有待确认的抢报任务")

    @dmkj.command("no")
    async def dmkj_no(self, event: AstrMessageEvent, activity_id: str = ""):
        """确认不抢：/dmkj no（取消所有待确认任务）或 /dmkj no <活动ID>"""
        q = self.grab_queue
        if q is None:
            yield event.plain_result("❌ 抢报队列未启动")
            return
        n = q.answer((activity_id or "").strip(), want=False)
        if n:
            yield event.plain_result(f"🚫 已取消 {n} 个待确认的抢报任务")
        else:
            yield event.plain_result("当前没有待确认的抢报任务")

    @dmkj.command("cancel")
    async def dmkj_cancel(self, event: AstrMessageEvent, activity_id: str = ""):
        """取消/清理抢报任务：/dmkj cancel clear 清理已结束，/dmkj cancel <ID> 取消单个"""
        q = self.grab_queue
        if q is None:
            yield event.plain_result("❌ 抢报队列未启动")
            return
        aid = (activity_id or "").strip()
        if not aid:
            yield event.plain_result("用法：/dmkj cancel <活动ID>　或　/dmkj cancel clear")
            return
        if aid.lower() == "clear":
            n = q.clear_finished()
            yield event.plain_result(f"🧹 已清理 {n} 条已结束任务，剩余 {len(q.tasks)} 条")
            return
        ok = q.cancel(aid)
        yield event.plain_result(f"{'🚫 已取消任务 ' + aid if ok else '没找到进行中的任务：' + aid}")

    # ---------------- 抢报队列回调 ----------------
    def _grab_cfg(self) -> dict:
        return self.config.get("grab", {}) or {}

    def _ask_enabled(self) -> bool:
        """开抢前是否询问（无回复默认抢）。"""
        return bool(self._grab_cfg().get("ask_before_grab", False))

    def _ask_wait(self) -> int:
        try:
            return max(0, int(self._grab_cfg().get("ask_wait_seconds", 60) or 60))
        except (TypeError, ValueError):
            return 60

    def _continue_same_enabled(self) -> bool:
        """抢到一期后是否继续抢同名活动的后续期次。"""
        return bool(self._grab_cfg().get("continue_same_name", False))

    def _make_grab_task(self, activity_id, name, start_ms, end_ms=0, note="") -> GrabTask:
        """按配置构造抢报任务（统一注入询问参数与同名基名）。"""
        g = self._grab_cfg()
        return GrabTask(
            activity_id, name, start_ms, end_ms,
            lead=int(g.get("lead_seconds", 2) or 2),
            interval_ms=int(g.get("retry_interval_ms", 800) or 800),
            max_retry=int(g.get("max_retry", 8) or 8),
            note=note,
            ask=self._ask_enabled(),
            ask_wait=self._ask_wait(),
            base_name=activity_base_name(name),
        )

    async def _grab_confirm_send(self, task, text: str):
        """队列回调：把「是否抢」询问推到推送会话。"""
        logger.info("[dmkj_finder] ❓ 等待确认：《%s》%ds 内回 /dmkj yes 或 /dmkj no",
                    task.name, task.ask_wait)
        await self._send(text)

    async def _grab_on_success(self, task):
        """队列回调：抢到后若开启「同名继续抢」，把该基名下待开放的后续活动加入队列。"""
        if not self._continue_same_enabled():
            return
        base = task.base_name or activity_base_name(task.name)
        if not base:
            return
        try:
            acts = await asyncio.to_thread(self._get_activities, True, 60)
        except Exception as e:
            logger.warning("[dmkj_finder] 同名继续抢：拉取活动列表失败: %s", e)
            return

        added, skipped = [], 0
        for a in acts:
            aid = str(a.get("activityId") or "")
            if not aid or aid == task.activity_id:
                continue
            if activity_base_name(a.get("name")) != base:
                continue
            # 只要还没报名、还有报名时间的（已报名/无开放时间的跳过）
            if a.get("injoin") or a.get("signupid"):
                skipped += 1
                continue
            start_ms = int(a.get("joinstartdate") or 0)
            if a.get("unable_reason") or not start_ms:
                skipped += 1
                continue
            if self.grab_queue.has_pending_for(base) and any(
                    t.activity_id == aid and t.state in ("pending", "asking", "running")
                    for t in self.grab_queue.tasks):
                skipped += 1
                continue
            nt = self.grab_queue.add(self._make_grab_task(
                aid, a.get("name") or aid, start_ms,
                int(a.get("joinenddate") or 0), str(a.get("joinwaydesc") or ""),
            ))
            if nt.activity_id == aid:
                added.append(a.get("name") or aid)

        if added:
            lines = [f"🔁 已抢到《{task.name}》，同名活动还有 {len(added)} 个后续期次，已加入抢报队列："]
            lines += [f"  · {n}" for n in added]
            if skipped:
                lines.append(f"（另有 {skipped} 个同名活动因已报名/受限/无报名时间被跳过）")
            await self._send("\n".join(lines))
            logger.info("[dmkj_finder] 🔁 同名继续抢：新增 %d 个任务", len(added))
        else:
            logger.info("[dmkj_finder] 🔁 同名继续抢：没有可加入的后续期次（跳过 %d 个）", skipped)

    def _grab_ensure_login(self) -> bool:
        """确保已登录；未登录则以全量模式拉一次（顺带刷新列表缓存）。"""
        if self._client is not None and self._ctx is not None:
            return True
        try:
            acts, err = self._poll_sync(False)
            if not err:
                self._acts_cache = acts
                self._acts_cache_ts = time.time()
        except Exception as e:
            logger.warning("[dmkj_finder] 抢报登录失败: %s", e)
        return self._client is not None and self._ctx is not None

    def _grab_submit(self, activity_id) -> dict:
        """队列回调：提交报名（在线程中执行）。"""
        if not self._grab_ensure_login():
            return {"code": "login", "msg": "登录失败"}
        return self._client.submit_signup(self._ctx, activity_id) or {}

    def _grab_detail(self, activity_id) -> dict:
        """队列回调：取详情（在线程中执行）。"""
        if not self._grab_ensure_login():
            return {}
        return self._client.get_detail(self._ctx, activity_id) or {}

    async def _notify_grab(self, text: str):
        """队列回调：抢报结果通知。"""
        await self._send(text)

    # ---------------- 数据层（WebUI / LLM Tool 共用） ----------------
    def _fetch_search(self) -> dict:
        """组装接口侧筛选参数（配置段 fetch；兼容旧版 search 段）。

        关键教训：join_flag=1 会让接口只返回极少量活动（实测 13 条 vs 全量 240 条），
        因此这里默认**不传任何接口侧筛选**，一律拉全量，再由本地 _join_state 精确判定。
        """
        f = self.config.get("fetch", {}) or {}
        old = self.config.get("search", {}) or {}  # 兼容旧配置
        def pick(key, default=""):
            v = f.get(key)
            if v is None or v == "":
                v = old.get(key, default)
            return v
        try:
            raw_mp = f.get("max_pages", 10)
            max_pages = 10 if raw_mp is None or raw_mp == "" else int(raw_mp)
        except (TypeError, ValueError):
            max_pages = 10
        return {
            "max_pages": max(1, min(max_pages, 30)),
            "join_flag": pick("join_flag", ""),
            "status": pick("status", ""),
            "catalog_id": pick("catalog_id", ""),
            "catalog_id2": pick("catalog_id2", ""),
            "level": pick("level", ""),
            "college_flag": pick("college_flag", ""),
        }

    def _get_activities(self, refresh: bool = False, limit: int = 60) -> list:
        """取活动列表（带缓存，默认 3 分钟）。列表项已含报名状态字段。

        返回元素形如：{activityId,name,credit,activitytime,statusText,joindate,
                       joinstartdate,joinenddate,joinwaydesc,joinmaxnum,join_num,
                       injoin,signupid,activity_status,unable_reason,imageUrl,...}
        """
        if not refresh and self._acts_cache and time.time() - self._acts_cache_ts < 180:
            return self._acts_cache
        acts, err = self._poll_sync(False)
        if err:
            logger.warning("[dmkj_finder] 活动列表拉取失败: %s", err)
            return self._acts_cache or []
        self._acts_cache = acts
        self._acts_cache_ts = time.time()
        return acts

    def _search_activities_remote(self, keyword: str, max_pages: int = 5) -> list:
        """下推到接口做关键词搜索（与 App 搜索一致），返回带详情字段的活动列表。

        这是修复「App 能搜到、插件搜不到」的关键：之前只在已缓存的几十条里做子串匹配，
        命中率极低。现在关键词由服务端模糊匹配，再补齐详情字段。
        """
        kw = (keyword or "").strip()
        if not kw:
            return self._get_activities(False, 60)
        acc = self.config.get("account", {}) or {}
        if not acc.get("phone") or not acc.get("password"):
            return []
        try:
            client = self._client
            ctx = self._ctx
            if client is None or ctx is None:
                client = DmkjClient(
                    version=self.config.get("version", "4.9.8"),
                    timeout=int(self.config.get("timeout", 12)),
                )
                ctx = client.login(acc["phone"], acc["password"])
                self._client = client
                self._ctx = ctx
            raw = client.search_activities(ctx, kw, max_pages=max_pages)

            def _fetch_detail(a):
                try:
                    return self._enrich_one(client, ctx, a)
                except Exception:
                    return a
            if not raw:
                return []
            with ThreadPoolExecutor(max_workers=min(5, len(raw))) as ex:
                return list(ex.map(_fetch_detail, raw))
        except Exception as e:
            logger.warning("[dmkj_finder] 关键词搜索失败（%s）: %s", kw, e)
            return []

    @staticmethod
    def _enrich_one(client, ctx, a: dict) -> dict:
        """给列表项补上详情里的报名字段（推送过滤 / 抢报用）。"""
        d = client.get_detail(ctx, a.get("activityId")) or {}
        b = dict(a)
        b["excerpt"] = (((d.get("content") or "") + " " + (d.get("joinTip") or ""))[:120]).strip()
        b["joindate"] = d.get("joindate") or ""
        b["joinstartdate"] = d.get("joinstartdate") or 0
        b["joinenddate"] = d.get("joinenddate") or 0
        b["joinwaydesc"] = d.get("joinWayDesc") or ""
        b["joinmaxnum"] = d.get("joinmaxnum") or ""
        b["join_num"] = d.get("joinNum") or 0
        b["injoin"] = bool(d.get("injoin"))
        b["signupid"] = d.get("signUpId") or 0
        b["activity_status"] = str(d.get("status") or "")
        b["unable_reason"] = d.get("unableJoinReason") or ""
        return b

    def _credit_stats(self, acts: list) -> dict:
        """推算学分/诚信分。到梦空间 App 的学分与诚信分接口未公开，此处按真实活动数据推算。

        规则：
        - 学分：已报名（injoin/signUpId）活动的 maxScore 之和；另给「在办活动可获学分」上限。
        - 诚信分：基准 100，已报名活动数与完成情况无法获取，仅按「报名后未出现无法报名提示」估算，
          不轻易扣分；已报名活动计 +0 提醒（诚信分在到梦空间是签到/爽约影响，本地无法观测）。
        """
        joined, joined_credit = [], 0.0
        for a in acts:
            if not (a.get("injoin") or a.get("signupid")):
                continue
            c = self._parse_credit(a.get("credit"))
            joined_credit += c
            joined.append({**a, "credit_num": c})
        available = 0.0
        for a in acts:
            if a.get("injoin") or a.get("signupid"):
                continue
            if self._join_state(a)[0] in ("joinable", "upcoming"):
                available += self._parse_credit(a.get("credit"))
        return {
            "joined_count": len(joined),
            "joined_credit": round(joined_credit, 2),
            "available_credit": round(available, 2),
            "trust_score": 100,
            "joined": joined,
            "is_estimate": True,
            "note": "学分/诚信分为按活动数据推算值（App 未提供公开接口）",
        }

    @staticmethod
    def _parse_credit(raw) -> float:
        """从 "0.05学分" / 5 / "0.05" 里取数字。"""
        if raw is None:
            return 0.0
        if isinstance(raw, (int, float)):
            return float(raw)
        s = str(raw)
        num, dot = "", False
        for ch in s:
            if ch.isdigit():
                num += ch
            elif ch == "." and not dot:
                num += ch
                dot = True
            elif num:
                break
        try:
            return float(num) if num not in ("", ".") else 0.0
        except ValueError:
            return 0.0

    def _activity_brief(self, a: dict) -> dict:
        """活动列表项 → 前端/Tool 用的精简结构。"""
        state, note = self._join_state(a)
        return {
            "id": str(a.get("activityId") or ""),
            "name": a.get("name") or "未命名活动",
            "credit": a.get("credit") or "-",
            "credit_num": self._parse_credit(a.get("credit")),
            "time": a.get("activitytime") or "",
            "status": a.get("statusText") or "",
            "catalog": a.get("catalog") or a.get("catalog2name") or "",
            "image": a.get("imageUrl") or "",
            "join_state": state,
            "join_note": note,
            "join_date": self._short_joindate(a),
            "join_way": a.get("joinwaydesc") or "",
            "start_ms": int(a.get("joinstartdate") or 0),
            "end_ms": int(a.get("joinenddate") or 0),
            "joined": bool(a.get("injoin") or a.get("signupid")),
            "boutique": bool(a.get("boutique")),
        }

    def _grab_presets(self) -> list:
        """可直接预设抢报的活动：开放中或即将开放、未报名、无限制。"""
        return [
            self._activity_brief(a) for a in self._get_activities()
            if self._join_state(a)[0] in ("joinable", "upcoming") and a.get("joinstartdate")
        ]

    # ---------------- LLM Tools ----------------
    @filter.llm_tool(name="dmkj_search_activities")
    async def tool_dmkj_search_activities(self, event: AstrMessageEvent,
                                          keyword: str = "", only_joinable: bool = True,
                                          limit: int = 10):
        """查询到梦空间（第二课堂）活动列表。可按关键词过滤，默认只返回当前能报名/即将开放的活动。

        Args:
            keyword(string): 关键词，匹配活动名称；留空表示全部活动
            only_joinable(boolean): 是否只返回能报名（或即将开放）的活动，默认 true
            limit(number): 最多返回多少条，默认 10
        """
        kw = (keyword or "").strip()
        try:
            lim = max(1, min(int(limit or 10), 30))
        except (TypeError, ValueError):
            lim = 10
        # 有关键词时走服务端搜索（与 App 搜索一致），否则用缓存全量
        if kw:
            acts = await asyncio.to_thread(self._search_activities_remote, kw, 5)
        else:
            acts = await asyncio.to_thread(self._get_activities, False, 60)
        if not acts:
            if kw:
                return f"没有搜到活动（关键词：{kw}）。换个别名/更短的词再试，或留空关键词查看全部可报名活动。"
            return "获取活动列表失败：请检查插件 account 配置（到梦空间账号密码）或网络。"
        kwl = kw.lower()
        rows, total = [], 0
        for a in acts:
            b = self._activity_brief(a)
            if kwl and kwl not in b["name"].lower():
                continue
            if only_joinable and b["join_state"] not in ("joinable", "upcoming"):
                continue
            total += 1
            if len(rows) < lim:
                rows.append(b)
        if not rows:
            return f"没有匹配的活动（关键词：{keyword or '无'}，仅可报名：{only_joinable}）。"
        out = [f"共匹配 {total} 条活动，返回前 {len(rows)} 条："]
        for b in rows:
            out.append(
                f"- ID {b['id']}｜{b['name']}\n"
                f"  学分 {b['credit']}｜{b['status']}｜报名状态：{b['join_note']}"
                + (f"｜报名时间 {b['join_date']}" if b["join_date"] else "")
            )
        out.append("如需抢报，请用 dmkj_preset_grab 传入活动 ID。")
        return "\n".join(out)

    @filter.llm_tool(name="dmkj_activity_detail")
    async def tool_dmkj_activity_detail(self, event: AstrMessageEvent, activity_id: str):
        """查询到梦空间某个活动的详细信息（简介、报名时间、报名方式、名额、能否报名）。

        Args:
            activity_id(string): 活动 ID，例如 1234567
        """
        aid = (activity_id or "").strip()
        if not aid:
            return "请提供活动 ID。"
        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            return f"活动 {aid} 详情获取失败（ID 是否正确？）"
        lines = [
            f"《{d.get('name') or aid}》（ID {aid}）",
            f"学分：{d.get('maxScore') or d.get('credit') or '-'}　分类：{d.get('catalog2name') or d.get('catalog') or '-'}",
            f"状态：{d.get('statusText') or d.get('status') or '-'}",
            f"报名时间：{d.get('joindate') or '-'}　方式：{d.get('joinWayDesc') or '-'}",
            f"名额：{d.get('joinNum') or 0}/{d.get('joinmaxnum') or '-'}",
        ]
        if d.get("injoin") or d.get("signUpId"):
            lines.append("你已报名该活动。")
        elif d.get("unableJoinReason"):
            lines.append(f"无法报名原因：{d.get('unableJoinReason')}")
        tip = (d.get("joinTip") or "").strip()
        if tip:
            lines.append(f"报名提示：{tip[:120]}")
        content = (d.get("content") or "").strip()
        if content:
            lines.append(f"简介：{content[:200]}")
        return "\n".join(lines)

    @filter.llm_tool(name="dmkj_my_credit")
    async def tool_dmkj_my_credit(self, event: AstrMessageEvent):
        """查询我到梦空间的学分、诚信分与已报名活动（学分/诚信分为按活动数据推算值）。

        Args: 无
        """
        acts = await asyncio.to_thread(self._get_activities, True, 60)
        if not acts:
            return "获取活动数据失败，无法推算学分。"
        st = self._credit_stats(acts)
        acc = self._login_info or {}
        lines = [
            f"账号：{acc.get('name', '?')}（{acc.get('school', '?')}）",
            f"已报名学分：{st['joined_credit']}　已报名活动：{st['joined_count']} 个",
            f"可争取学分：{st['available_credit']}（当前可报名/即将开放活动合计）",
            f"诚信分：{st['trust_score']}（推算）",
        ]
        if st["joined"]:
            lines.append("已报名活动：")
            for a in st["joined"][:10]:
                lines.append(f"- {a.get('name')}｜{a.get('credit')}｜{a.get('activitytime') or ''}")
        lines.append("说明：到梦空间 App 未提供学分/诚信分公开接口，以上为按活动列表推算值。")
        return "\n".join(lines)

    @filter.llm_tool(name="dmkj_my_activities")
    async def tool_dmkj_my_activities(self, event: AstrMessageEvent, limit: int = 20):
        """查询我已在到梦空间报名的活动列表。

        Args:
            limit(number): 最多返回多少条，默认 20
        """
        acts = await asyncio.to_thread(self._get_activities, True, 60)
        joined = [self._activity_brief(a) for a in acts if a.get("injoin") or a.get("signupid")]
        if not joined:
            return "你当前没有已报名的活动（或列表里未包含）。"
        try:
            lim = max(1, min(int(limit or 20), 50))
        except (TypeError, ValueError):
            lim = 20
        out = [f"已报名活动 {len(joined)} 个，返回前 {min(lim, len(joined))} 个："]
        for b in joined[:lim]:
            out.append(f"- ID {b['id']}｜{b['name']}｜学分 {b['credit']}｜{b['status']}")
        return "\n".join(out)

    @filter.llm_tool(name="dmkj_join_activity")
    async def tool_dmkj_join_activity(self, event: AstrMessageEvent, activity_id: str):
        """立即为当前账号报名一个到梦空间活动（若尚未开放会告知开放时间，建议改用 dmkj_preset_grab）。

        Args:
            activity_id(string): 活动 ID
        """
        aid = (activity_id or "").strip()
        if not aid:
            return "请提供活动 ID。"
        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            return f"活动 {aid} 详情获取失败。"
        if d.get("injoin") or d.get("signUpId"):
            return f"《{d.get('name')}》你已报名，无需重复。"
        if d.get("unableJoinReason"):
            return f"《{d.get('name')}》无法报名：{d.get('unableJoinReason')}"
        start_ms = int(d.get("joinstartdate") or 0)
        if start_ms and start_ms > int(time.time() * 1000):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(start_ms / 1000))
            return f"《{d.get('name')}》报名尚未开放（{d.get('joindate') or when}）。建议用 dmkj_preset_grab 预设抢报。"
        resp = await asyncio.to_thread(self._grab_submit, aid)
        code = str(resp.get("code") or "")
        if code == "100":
            return f"✅ 已报名《{d.get('name')}》（ID {aid}）"
        return f"❌ 报名失败：《{d.get('name')}》响应 {code} {resp.get('msg') or ''}"

    @filter.llm_tool(name="dmkj_preset_grab")
    async def tool_dmkj_preset_grab(self, event: AstrMessageEvent, activity_id: str):
        """预设抢报任务：后台常驻监听，报名开放前 2 秒自动高频重试提交，成功或失败都会推送通知。

        Args:
            activity_id(string): 活动 ID
        """
        aid = (activity_id or "").strip()
        if not aid:
            return "请提供活动 ID。"
        if self.grab_queue is None:
            return "抢报队列未启动，无法预设。"
        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            return f"活动 {aid} 详情获取失败（ID 是否正确？）。"
        if d.get("injoin") or d.get("signUpId"):
            return f"《{d.get('name')}》你已报名，无需抢。"
        if d.get("unableJoinReason"):
            return f"《{d.get('name')}》无法报名：{d.get('unableJoinReason')}"
        start_ms = int(d.get("joinstartdate") or 0)
        if not start_ms:
            return f"《{d.get('name')}》没有解析到报名开放时间，无法预设。"
        task = self.grab_queue.add(self._make_grab_task(
            aid, d.get("name") or aid, start_ms, int(d.get("joinenddate") or 0),
            str(d.get("joinWayDesc") or ""),
        ))
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_ms / 1000))
        if task.state != "pending":
            return f"《{task.name}》已有进行中的抢报任务（{task.status_text()}）。"
        return (f"🎯 已预设抢报：《{task.name}》（ID {aid}）\n"
                f"报名开放：{when}（{d.get('joinWayDesc') or '方式未知'}）\n"
                f"将在开放前 {task.lead} 秒开始，每 {task.interval_ms}ms 重试一次，最多 {task.max_retry} 次。")

    @filter.llm_tool(name="dmkj_grab_tasks")
    async def tool_dmkj_grab_tasks(self, event: AstrMessageEvent):
        """查看当前预设的抢报任务队列及状态。

        Args: 无
        """
        if self.grab_queue is None:
            return "抢报队列未启动。"
        if not self.grab_queue.tasks:
            return "当前没有抢报任务。可用 dmkj_preset_grab 预设。"
        out = [f"抢报任务 {len(self.grab_queue.tasks)} 条（进行中 {len(self.grab_queue.pending())} 条）："]
        for t in self.grab_queue.tasks[:20]:
            when = time.strftime("%m-%d %H:%M", time.localtime(t.start_ms / 1000)) if t.start_ms else "-"
            out.append(f"- {t.status_text()}《{t.name or t.activity_id}》ID {t.activity_id}｜开放 {when}｜尝试 {t.tries}/{t.max_retry}")
        return "\n".join(out)

    # ---------------- WebUI 后端 API ----------------
    def _web_registered(self):
        """注册 WebUI 路由（在 __init__ 中调用，早于 async initialize）。"""
        try:
            from astrbot.api.web import error_response, json_response, request
        except Exception as e:  # pragma: no cover
            logger.warning("[dmkj_finder] WebUI 不可用（astrbot.api.web 导入失败）: %s", e)
            return
        self._web = (error_response, json_response, request)
        reg = getattr(self.context, "register_web_api", None)
        if reg is None:
            logger.warning("[dmkj_finder] 当前 AstrBot 版本不支持 register_web_api，WebUI 不可用")
            return
        base = f"/{PLUGIN_ID}"
        routes = [
            ("/overview", self.api_overview, ["GET"], "到梦空间总览（账号/学分/统计）"),
            ("/activities", self.api_activities, ["GET"], "活动列表"),
            ("/detail", self.api_detail, ["GET"], "活动详情"),
            ("/my", self.api_my, ["GET"], "我的活动"),
            ("/join", self.api_join, ["POST"], "报名活动"),
            ("/grab", self.api_grab, ["POST"], "预设抢报"),
            ("/grab/cancel", self.api_grab_cancel, ["POST"], "取消抢报"),
            ("/grab/answer", self.api_grab_answer, ["POST"], "确认是否抢报"),
            ("/tasks", self.api_tasks, ["GET"], "抢报任务列表"),
        ]
        ok = 0
        for path, fn, methods, desc in routes:
            try:
                reg(f"{base}{path}", fn, methods, desc)
                ok += 1
            except Exception as e:
                logger.warning("[dmkj_finder] 注册 WebUI 路由 %s 失败: %s", path, e)
        logger.info("[dmkj_finder] WebUI 路由注册完成 %d/%d", ok, len(routes))

    async def api_overview(self):
        _, json_response, request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        acts = await asyncio.to_thread(self._get_activities, False, 60)
        st = self._credit_stats(acts)
        acc = self._login_info or {}
        cfg_push = self.config.get("push", {}) or {}
        return json_response({
            "ok": True,
            "account": {"name": acc.get("name", ""), "school": acc.get("school", ""),
                        "uid": acc.get("uid"), "phone": acc.get("phone", "")},
            "version": PLUGIN_VERSION,
            "total": len(acts),
            "credit": {"joined": st["joined_credit"], "available": st["available_credit"],
                       "joined_count": st["joined_count"], "trust": st["trust_score"],
                       "is_estimate": True},
            "joinable_count": len([a for a in acts if self._join_state(a)[0] in ("joinable", "upcoming")]),
            "push_session": bool(self._resolve_push_session() or cfg_push.get("target_id")),
            "grab_pending": len(self.grab_queue.pending()) if self.grab_queue else 0,
        })

    async def api_activities(self):
        _, json_response, request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        kw = (request.query.get("q", "") or "").strip()
        only = request.query.get("only_joinable", "1") in ("1", "true", "True", "")
        refresh = request.query.get("refresh", "0") in ("1", "true", "True")
        if kw:
            # 有关键词：交给服务端模糊搜索，才能在全部活动里命中（与 App 搜索一致）
            acts = await asyncio.to_thread(self._search_activities_remote, kw, 5)
        else:
            acts = await asyncio.to_thread(self._get_activities, refresh, 60)
        kwl = kw.lower()
        rows = []
        for a in acts:
            b = self._activity_brief(a)
            if kwl and kwl not in b["name"].lower():
                continue
            if only and b["join_state"] not in ("joinable", "upcoming"):
                continue
            rows.append(b)
        return json_response({"ok": True, "total": len(acts),
                              "keyword": kw, "items": rows})

    async def api_detail(self):
        _, json_response, _request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        aid = (_request.query.get("id", "") or "").strip()
        if not aid:
            return json_response({"ok": False, "msg": "缺少活动 ID"})
        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            return json_response({"ok": False, "msg": "详情获取失败"})
        return json_response({"ok": True, "detail": {
            "id": aid, "name": d.get("name") or "",
            "credit": d.get("maxScore") or "", "status": d.get("statusText") or "",
            "joindate": d.get("joindate") or "", "joinway": d.get("joinWayDesc") or "",
            "joinmaxnum": d.get("joinmaxnum") or "", "joinnum": d.get("joinNum") or 0,
            "injoin": bool(d.get("injoin") or d.get("signUpId")),
            "unable": d.get("unableJoinReason") or "",
            "content": (d.get("content") or "")[:600],
            "tip": (d.get("joinTip") or "")[:300],
            "start_ms": int(d.get("joinstartdate") or 0),
            "end_ms": int(d.get("joinenddate") or 0),
        }})

    async def api_my(self):
        _, json_response, _request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        acts = await asyncio.to_thread(self._get_activities, True, 60)
        st = self._credit_stats(acts)
        return json_response({
            "ok": True,
            "credit": {"joined": st["joined_credit"], "available": st["available_credit"],
                       "joined_count": st["joined_count"], "trust": st["trust_score"],
                       "is_estimate": True},
            "items": [self._activity_brief(a) for a in st["joined"]],
        })

    async def api_join(self):
        _, json_response, request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        body = await request.json(default={}) or {}
        aid = str(body.get("id") or "").strip()
        if not aid:
            return json_response({"ok": False, "msg": "缺少活动 ID"})
        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            return json_response({"ok": False, "msg": "详情获取失败"})
        if d.get("injoin") or d.get("signUpId"):
            return json_response({"ok": True, "msg": "已报名过"})
        if d.get("unableJoinReason"):
            return json_response({"ok": False, "msg": f"无法报名：{d.get('unableJoinReason')}"})
        start_ms = int(d.get("joinstartdate") or 0)
        if start_ms and start_ms > int(time.time() * 1000):
            return json_response({"ok": False, "msg": f"报名未开放（{d.get('joindate')}），可改用「预设抢报」"})
        resp = await asyncio.to_thread(self._grab_submit, aid)
        code = str(resp.get("code") or "")
        ok = code == "100"
        if ok:
            self._acts_cache_ts = 0  # 状态变了，下次强制刷新
        return json_response({"ok": ok, "msg": ("报名成功" if ok else f"报名失败：{code} {resp.get('msg') or ''}")})

    async def api_grab(self):
        _, json_response, request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        if self.grab_queue is None:
            return json_response({"ok": False, "msg": "抢报队列未启动"})
        body = await request.json(default={}) or {}
        aid = str(body.get("id") or "").strip()
        if not aid:
            return json_response({"ok": False, "msg": "缺少活动 ID"})
        d = await asyncio.to_thread(self._grab_detail, aid)
        if not d:
            return json_response({"ok": False, "msg": "详情获取失败"})
        if d.get("injoin") or d.get("signUpId"):
            return json_response({"ok": False, "msg": "已报名过，无需抢"})
        if d.get("unableJoinReason"):
            return json_response({"ok": False, "msg": f"无法报名：{d.get('unableJoinReason')}"})
        start_ms = int(d.get("joinstartdate") or 0)
        if not start_ms:
            return json_response({"ok": False, "msg": "未解析到报名开放时间"})
        t = self.grab_queue.add(self._make_grab_task(
            aid, d.get("name") or aid, start_ms, int(d.get("joinenddate") or 0),
            str(d.get("joinWayDesc") or ""),
        ))
        return json_response({"ok": True, "msg": f"已预设抢报：{t.name}", "task": t.to_dict()})

    async def api_grab_cancel(self):
        _, json_response, request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        if self.grab_queue is None:
            return json_response({"ok": False, "msg": "抢报队列未启动"})
        body = await request.json(default={}) or {}
        aid = str(body.get("id") or "").strip()
        if aid.lower() == "clear":
            n = self.grab_queue.clear_finished()
            return json_response({"ok": True, "msg": f"已清理 {n} 条"})
        ok = self.grab_queue.cancel(aid)
        return json_response({"ok": ok, "msg": "已取消" if ok else "未找到进行中的任务"})

    async def api_grab_answer(self):
        _, json_response, request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        if self.grab_queue is None:
            return json_response({"ok": False, "msg": "抢报队列未启动"})
        body = await request.json(default={}) or {}
        aid = str(body.get("id") or "").strip()
        want = bool(body.get("want", True))
        n = self.grab_queue.answer(aid, want=want)
        if not n:
            return json_response({"ok": False, "msg": "没有待确认的任务"})
        return json_response({"ok": True, "msg": ("已确认要抢" if want else "已确认不抢") + f"（{n} 个）"})

    async def api_tasks(self):
        _, json_response, _request = getattr(self, "_web", (None, None, None))
        if json_response is None:
            return None
        if self.grab_queue is None:
            return json_response({"ok": True, "items": []})
        return json_response({"ok": True, "items": self.grab_queue.all_dicts(50)})

