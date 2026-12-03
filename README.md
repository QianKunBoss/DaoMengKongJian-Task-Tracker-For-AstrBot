# astrbot_plugin_dmkj_finder

到梦空间（DMKJ）活动探测器 + AI 筛选推送插件。自动轮询学校到梦空间的新活动，
用「AI 评分 / 规则打分」找出**学分高、付出低**的活动（看电影、讲座、签到、打卡类），
合并成一条消息推送到你的微信 / 群。

![推送长图效果](assets/demo-card.png)

> 适用场景：想躺平拿学分，让机器人帮你盯着「分多且活少」的活动自动提醒。

---

## 特性

- **省 token 设计**：每分钟只拉活动列表（轻量）；**只有出现新增活动**才进入评分，
  稳定态（无新增）几乎 0 token。
- **一次批量评分**：把所有新增活动打包成**一条** prompt 交给模型，只回 JSON，不拉大段正文。
- **优先用 AstrBot 已配置的模型**：无需在插件里再填 API Key；可在配置页下拉选择用哪个模型。
- **规则兜底（免费）**：未启用 AI 或模型调用失败时，自动降级为本地规则打分，不影响推送。
- **持久去重**：已推送 / 已判断过的活动不会再重复打扰。
- **开机上线通知**：插件启动后先推一条「🟢 已上线」——含插件版本、登录的账号（姓名/学校/脱敏手机）、
  活动总量与剩余待处理量；登录失败也会通知并附原因，方便第一时间发现配置问题。
- **长图卡片推送**：推荐较多（默认 ≥6 条）时自动把「总结 + 推荐列表」渲染成一张白底钢蓝卡片长图，
  告别文字墙；推荐少时仍用文本。渲染失败自动回退文本，不会推不出来。
- **开机总结 + 推荐**：插件启动约 5 秒后，自动**先总结当前全部活动**（总数 + 高/中/低性价比分布），
  **再推送推荐的（高性价比）活动**；之后正常轮询只推**真正新增且高性价比**的活动。
  可用 `/dmkj scan`（别名 `/dmkj pushall`）手动触发，也可在配置里关掉（`startup_push=false`）。
- **个人微信 / 群推送**：复制会话标识即可接收，支持个人微信与 QQ。
- **只推「能报名」的活动（v1.1.0）**：自动过滤已报名、已截止、已报满、被院系/年级限制的活动
  （实测到梦空间约 2/3 活动会因限制不可报，过滤后推送噪音大幅下降）。可用 `push.only_joinable` 关闭。
- **抢报功能（v1.1.0）**：`/dmkj grab <活动ID>` 预设抢报，报名开放前 2 秒开始高频重试提交，成功/失败都推送。
- **抢报队列（v1.2.0）**：抢报任务持久化到 `grab_tasks.json`，插件重启不丢；用 `/dmkj tasks` 查看、`/dmkj cancel` 取消。
- **LLM Tool（v1.2.0）**：把到梦空间能力暴露给 AI，可直接用自然语言查询活动、查学分、报名、预设抢报。
- **WebUI 页面（v1.2.0）**：类到梦空间 App 的插件页面，看学分/诚信分、活动列表、我的活动，一键报名 / 预设抢报。

---

## 安装

方式一（推荐）：解压后把整个 `astrbot_plugin_dmkj_finder/` 目录放进 AstrBot 的
`data/plugins/`，在 WebUI「插件管理」启用。

方式二：直接在 WebUI「插件管理 → 上传插件」里上传 `astrbot_plugin_dmkj_finder.zip`。

> 要求 AstrBot >= 4.5.7（用了 `llm_generate` 新接口；`select_provider` 需 >= 4.0.0）。
> 实测环境：AstrBot v4.29.3。

---

## 配置（`_conf_schema.json`）

| 配置项 | 类型 | 说明 |
| --- | --- | --- |
| `account.phone` | string | 到梦空间登录手机号 |
| `account.password` | string | 到梦空间登录密码（UI 中脱敏显示） |
| `poll_interval` | int | 轮询间隔（秒），默认 `60` |
| `timeout` | int | 到梦空间接口请求超时（秒），默认 `12`；网络慢可适当调大 |
| `push_threshold` | int | 评分 >= 此值才推送。该校学分多为 0.01~0.1，建议 `20~40`，默认 `30` |
| `startup_push` | bool | 开机自动扫描：总结全部活动并推送推荐的（高性价比）活动，默认 `true` |
| `startup_notice` | bool | 开机推送上线通知（状态/登录账号/剩余待处理量），默认 `true` |
| `llm.enabled` | bool | 是否启用 AI 评分（false = 纯规则兜底，0 token） |
| `llm.provider` | string（`_special: select_provider`） | 下拉选择用于评分的 AstrBot 模型；**留空 = 用 AstrBot 默认模型** |
| `llm.batch_size` | int | 每次 LLM 调用打包的活动条数，默认 `12`；模型响应慢/超时可调小（如 `6`） |
| `push.session` | string | 推送目标会话标识 `unified_msg_origin`（见下方获取方式，**必须配置，否则不推送**） |
| `push.as_image` | bool | 推荐较多时用长图卡片推送（默认 `true`；依赖 AstrBot 文转图服务，失败自动回退文本） |
| `push.image_min` | int | 推荐条数 ≥ 此值才用长图，否则用文本（默认 `6`） |
| `push.platform_id` / `push.target_id` / `push.is_group` | string/bool | 备选：仅 QQ（aiocqhttp）可用，填 QQ 号 / 群号 |
| `push.send_gap` | int | 同一轮多条推送之间的间隔（秒），默认 `3`；微信 iLink 有突发频控，别调太小 |
| `push.send_backoff` | int | 发送失败后的退避秒数，默认 `15`（最小 5） |
| `push.only_joinable` | bool | 只推可报名（规划中/报名中、未满、未报名、无院系限制）的活动，默认 `true` |
| `grab.lead_seconds` | int | 抢报提前量（秒），默认 `2`（开放前 2 秒开始尝试） |
| `grab.retry_interval_ms` | int | 抢报重试间隔（毫秒），默认 `800` |
| `grab.max_retry` | int | 抢报最多重试次数，默认 `8` |

### 设置推送目标（必需，否则完全不推送）

> ⚠️ **不配置 `push.session`（或 `push.target_id`）插件不会推送任何消息**——开机扫描会正常运行（日志里有警告），但消息无处可发。

机器人需要知道往哪发。最稳妥的方式：

1. 在**你想接收推送的群 / 私聊**里给机器人发：`/dmkj session`
2. 机器人会回一行 `unified_msg_origin` 字符串，复制它
3. 粘贴到插件配置的 `push.session` 里保存并重启插件 / 重载

（QQ 用户也可不填 `session`，改用 `push.target_id` + `push.platform_id` + `push.is_group`。）

验证是否配好：发 `/dmkj status`，看「推送目标」一行是否显示那个会话串；再发 `/dmkj scan` 立即触发一次「总结+推荐」推送，确认能收到。

### 启用 AI 评分

1. 确认 AstrBot 已配置好至少一个模型（`模型提供商 → 对话`）。
2. 插件配置里把 `llm.enabled` 设为 `true`。
3. `llm.provider` 下拉里选一个模型（或留空用默认模型）。

未启用 / 模型不可用时会自动退回规则打分，不会报错中断。

---

## 指令

| 指令 | 作用 |
| --- | --- |
| `/dmkj now` | 立即轮询一次（增量模式，仅处理新增），便于调试 |
| `/dmkj scan`（别名 `/dmkj pushall`） | 立即做一次全量扫描：总结所有活动并推送推荐的（忽略去重） |
| `/dmkj status` | 查看运行状态：模式、上次评分方式、已记录活动数、上次轮询时间、开机总结是否完成、最后错误 |
| `/dmkj image` | 测试长图链路：渲染一张样例长图直接发到**当前会话**（不占用 push.session），并回复渲染方式（t2i / 本地 Pillow） |
| `/dmkj grab <活动ID>` | **预设抢报**：把活动加入抢报队列（持久化，重启不丢）。报名开放前 `grab.lead_seconds`（默认 2s）开始，每 `grab.retry_interval_ms`（默认 800ms）重试，最多 `grab.max_retry`（默认 8）次；结果推送到配置会话 |
| `/dmkj tasks` | 查看抢报任务队列及状态（待开放 / 抢报中 / 已抢到 / 失败 / 过期） |
| `/dmkj cancel <活动ID>` | 取消某个进行中的抢报任务；`/dmkj cancel clear` 清理所有已结束任务 |
| `/dmkj session` | 打印当前会话标识 `unified_msg_origin`，复制到 `push.session` 即可收推送 |

---

## LLM Tool（v1.2.0）

插件注册了 6 个 LLM Tool，AI 可在对话中直接调用（需在 AstrBot 里为对应会话开启工具调用）：

| Tool | 参数 | 作用 |
| --- | --- | --- |
| `dmkj_search_activities` | `keyword`、`only_joinable`、`limit` | 查询活动列表，默认只返回能报名/即将开放的 |
| `dmkj_activity_detail` | `activity_id` | 单个活动详情（简介、报名时间、方式、名额、能否报名） |
| `dmkj_my_credit` | 无 | 学分 / 诚信分 / 可争取学分（**推算值**） |
| `dmkj_my_activities` | `limit` | 我已报名的活动列表 |
| `dmkj_join_activity` | `activity_id` | 立即报名（未开放时提示改用预设抢报） |
| `dmkj_preset_grab` | `activity_id` | 预设抢报任务 |
| `dmkj_grab_tasks` | 无 | 查看抢报队列状态 |

对话示例：

> 「帮我看看到梦空间有没有讲座类的活动」
> 「我这学期到梦空间拿了多少学分」
> 「把 1234568 这个活动设成到点抢报」

### ⚠️ 学分 / 诚信分是推算值

到梦空间 App 的学分、诚信分接口**未公开**（实测 24 个候选端点全部失败，服务端对未知路由返回
`11002` 或「请升级至最新版本使用」），因此本插件不具备读取这两个数字的能力。当前展示的数值按真实活动数据推算：

- **已得学分** = 已报名活动（`injoin` / `signUpId`）的学分之和
- **可争取学分** = 当前可报名 / 即将开放且未报名活动的学分之和
- **诚信分** = 固定 100（诚信分由签到/爽约影响，本地无法观测）

界面与 LLM 输出中均标注为「推算」。如后续抓到真实端点再切换为真实读取。

---

## WebUI 页面（v1.2.0）

插件自带一个类到梦空间 App 的页面，在 AstrBot WebUI 的插件详情里点开「到梦空间」即可。

- 顶部：账号（姓名 / 学校 / 脱敏手机）+ 三个数字块（已得学分 / 可争取学分 / 诚信分）
- **活动列表**：搜索、只显示可报名、状态标签（可报名 / 待开放 / 不可报名 / 已报名）、「立即报名」「预设抢报」按钮
- **我的活动**：学分汇总 + 已报名活动列表
- **抢报任务**：任务状态、尝试次数、取消任务、清理已结束
- 跟随 AstrBot 明暗主题（`html[data-theme]`）

后端路由（`context.register_web_api`，前缀 `/astrbot_plugin_dmkj_finder`）：
`GET /overview`、`GET /activities`、`GET /detail`、`GET /my`、`GET /tasks`、
`POST /join`、`POST /grab`、`POST /grab/cancel`。

---

## 评分逻辑

该校活动学分普遍很小（多为 0.01~0.1 学分），因此「**付出高低**」是主要判断依据，学分仅作微调。规则打分（0~100）：

- 基线 50（中性 ≈ 中等）。
- 低付出词（观影 / 讲座 / 培训 / 签到 / 打卡 / 晨读 / 心理团辅 / 解压 / 阅读 / 答题 / 体验 …）→ 每条 +12（上限 +30）。
- 高付出词（心得 / 征文 / 论文 / 报告 / 截图 / 转发 / 排练 / 训练 / 比赛 / 创作 / 手工 …）→ 每条 −12（上限 −30）。
- 学分微调：`min(20, 学分×150)`（0.1 学分≈+15，0.01 学分≈+1.5）。
- 评级：`>=70` ⭐高性价比·低付出，`>=40` ✅中等，否则 ⚠️低性价比。
- 分值 `>= push_threshold`（默认 60）的活动才会被「推荐」推送。

启用 AI 时，由 AstrBot 模型在语义上做更细的判断，返回 `push / score / label / reason`；模型不可用时自动退回上述规则打分。

> 想让推荐更「精」就调高 `push_threshold`（如 70 只推最省心的）；想多推就调低（如 50）。

---

## 数据流

```
插件启动(~5s)                                   每 poll_interval 秒
  ├─ 开机总结+推荐（startup_push=true 时）       → 登录并拉活动列表（仅列表字段）
  │   → 拉当前全部活动（不去重）                  → SeenStore 过滤出「新增」活动
  │   → analyzer 评分（AI / 规则）                → 仅对新增活动：拉详情前 120 字说明
  │   → 总结：总数 + 高/中/低性价比分布           → analyzer 评分（AI 批量一次 / 规则兜底）
  │   → 推送「推荐」（高性价比）活动明细           → 把 push=true 的活动合并成一条消息
  │   → 全部标记已见                              → 推送到 push.session
  └─（若 startup_push=false 则跳过）             → 标记已见（去重）
```

---

## 控制台日志（登录状态 / 轮询结果）

插件在 AstrBot 控制台 / 日志里会打印带 `[dmkj_finder]` 前缀的状态行，方便你确认登录与轮询情况：

| 日志 | 含义 |
| --- | --- |
| `✅ 登录成功：姓名（学校）uid=...` | 登录到梦空间成功（仅在真正登录/重新登录时打印） |
| `📋 轮询结果：到梦空间列表共 N 条，{新增/全量}待处理 M 条` | 每次轮询拉到多少活动、其中多少待评分 |
| `📤 已处理 X 条，推送推荐 Y 条（评分方式：...）` | 本轮评分并推送了几条 |
| `📨 消息已推送至会话：...` | 消息已送达目标会话 |
| `⚠️ 未配置推送目标 ...` | **没配 `push.session`，不会推送**（头号排查项） |
| `轮询异常: ...` / `开机扫描失败: ...` | 网络/登录/接口异常（会自动清缓存下次重登） |

---

## 常见问题

- **装上后报错 `原因：'type'`**：旧版 `_conf_schema.json` 用了裸默认值。请使用本仓库带
  `type` 字段的 schema（已修复）。
- **开机/定时完全没推送（什么消息都没收到）**：
  1. **先确认 `push.session` 配了没有**——这是头号原因。发 `/dmkj status` 看「推送目标」是否显示会话串；
     若显示「（未配置！…）」就是没配。到目标群/私聊发 `/dmkj session` 复制串，填进 `push.session` 重启插件。
  2. 配好后发 `/dmkj scan` 立即触发一次「总结+推荐」推送，能收到说明链路通了；之后每次开机约 3~5s 会自动推一次。
  3. 若还是没收到：看 AstrBot 日志里有没有 `[dmkj_finder]` 的报错/警告（如登录失败、网络超时、模型调用失败）。
  4. 调度器已显式绑定到 AstrBot 运行事件循环（参考官方 `reminder` 插件的做法），开机任务用 `asyncio.create_task`
     派发，不受 APScheduler misfire 影响；若你改过 `poll_interval` 很大，首条增量推送会相应延后。
- **一直没推送 / 推荐太少**：先确认 `account` 填对、`push.session` 填对（用 `/dmkj session` 复制）；
  再用 `/dmkj now` 看「上次新增」与「最后错误」。规则打分基线为 50、低付出 +12、高付出 −12，
  推荐阈值为 60（已按该校学分重校准，值域 0~100）。若想多推，把 `push_threshold` 调低（如 50）；
  若想只推最省心的，调高（如 70）。
- **开机推太多**：开机总结会把评分 ≥ `push_threshold` 的活动都作为「推荐」推送。把 `push_threshold`
  调高即可收窄（如 70 只推 ⭐高性价比）。
- **想用指定模型评分**：`llm.enabled=true` 后在 `llm.provider` 下拉选择。
- **模型调用失败**：插件会自动退回规则兜底，日志会提示降级原因。
- **长图没发出来、还是收到文字**：长图依赖 AstrBot 的文转图（t2i）能力。渲染或发送失败时插件会打
  `长图渲染失败，回退文本推送` 并自动改发文本——先确认 AstrBot 的 t2i 服务可用（可在 WebUI 里试
  AstrBot 自带的文转图指令）。只是想关掉长图：`push.as_image=false`；想降低长图触发门槛：调小
  `push.image_min`。
- **控制台出现 `[OpenAI] Request failed with retryable error; retrying (N/5): Request timed out`**：
  这是 AstrBot 核心对**你配置的对话模型**发起请求超时后的重试提示（非插件崩溃）。开启 AI 评分后，
  插件已按 `llm.batch_size`（默认 12 条/次）分批小请求来降低单次响应时长；若仍超时：
  1. 把 `llm.batch_size` 调小（如 `6`）；
  2. 换一个响应更快的模型做评分（推理型/本地大模型生成 JSON 会很慢）；
  3. 或直接 `llm.enabled=false` 用规则兜底（0 token，推送不受影响——LLM 最终失败会自动降级规则）。
- **控制台出现 `skipped: maximum number of running instances reached`**：这是 APScheduler 发现上一轮轮询还没跑完、本轮又到点的提示。已通过「轮询互斥守卫 + `max_instances`/`misfire_grace_time`/`coalesce`」修复——同一时刻只会跑一次拉取，叠乘的轮询会立即跳过而不再刷该告警。若仍偶发，多半是单次拉取太慢（活动多/网络慢），可把 `timeout` 调大或 `poll_interval` 调大。
- **微信推送报 `weixin_oc ... ret=-2, errmsg=prepare failed`**：这是微信 iLink 个人号通道的**突发频控惩罚**（约 5~6 条/窗口；惩罚期内继续发送会**延长**惩罚）或会话未激活。已内置防护：同一轮推送的多条消息间隔 `push.send_gap`（默认 3s），发送失败后退避 `push.send_backoff`（默认 15s）再重试，连续失败 2 次自动止损（避免热重试延长惩罚）。**恢复方法：给机器人发一条任意消息**（入站消息会立即激活会话），然后等下一轮轮询或发 `/dmkj now`。
- **推送/频控相关可调参数**：`push.send_gap`（消息间隔）、`push.send_backoff`（失败退避秒数）。若你的通道是 QQ（aiocqhttp）等无频控平台，保持默认即可。
- **只能推送「可报名」的活动**：默认 `push.only_joinable=true`，会过滤掉**已报名 / 报名已截止 / 名额已满 / 院系年级不符（`unableJoinReason`）**的活动。实际使用中这一项过滤掉的比例很高（同一批 14 条活动里有 12 条因"不在活动规定的院系内"被过滤），如想看全部活动把该项设为 `false`。
- **抢报名（`/dmkj grab`、WebUI 预设抢报、LLM Tool `dmkj_preset_grab`）说明与风险**：
  - **只由你手动触发**，轮询绝不会自动提交报名，避免误报或刷票。
  - 会先校验：已报名 / 有 `unableJoinReason`（院系不符）会**直接拒绝**，不会盲发请求。
  - **评审制活动（`joinWayDesc` 含"评审制"）抢了也没用**——录取由负责人审核决定，与报名先后无关；只有**报名制（先到先得）**才值得抢。
  - **平台规则风险**：到梦空间是学校官方平台，自动化高频报名请求可能触发风控、扣诚信分甚至封号。请自行评估，建议保持默认的 800ms 间隔，不要调得过小、不要同时抢多个活动。
  - 若报名需要填写表单选项（`data`），当前提交空数组，部分活动可能因表单校验失败而报错。
  - **v1.2.0 起改为队列模式**：任务落盘到 `grab_tasks.json`，插件重启后继续有效。若任务已过期（报名截止）会标记 `已过期` 并推送提醒，不会静默丢弃。
- **WebUI 页面打不开 / 空白**：
  - 页面需在 AstrBot WebUI 内打开（受限 iframe），**直接双击 HTML 文件不工作**（拿不到 `AstrBotPluginView` 桥接）。
  - 若 AstrBot 版本过旧没有 `register_web_api`，插件启动日志会打印「不支持 register_web_api，WebUI 不可用」，此时功能（指令、推送、LLM Tool）不受影响。
  - 页面数据来自活动列表缓存（3 分钟），刚报名完可能短暂显示旧状态，点「刷新」即可。

---

## 目录结构

```
astrbot_plugin_dmkj_finder/
├── main.py            # 插件主体：定时轮询 / 推送 / 指令 / LLM Tool / WebUI API
├── analyzer.py        # 评分（AI 批量 + 规则兜底）
├── dmkj_client.py     # 到梦空间 v6 客户端（登录 / 列表 / 详情 / 报名）
├── grab_queue.py      # 抢报任务队列（持久化 + 后台 worker）
├── seen_store.py      # 持久化去重
├── card_render.py     # 本地 Pillow 长图渲染
├── views/dmkj/index.html  # WebUI 页面
├── .astrbot-plugin/i18n/zh-CN.json  # 页面标题
├── _conf_schema.json  # 配置项定义
├── metadata.yaml
├── requirements.txt   # requests, pycryptodome, Pillow
└── README.md
```
