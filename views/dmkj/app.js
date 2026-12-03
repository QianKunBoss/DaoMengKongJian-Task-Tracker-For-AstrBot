// 到梦空间 WebUI 前端逻辑
// 注意：apiGet/apiPost 的 endpoint 是「插件内相对路径」（如 "overview"），
// 不要带插件名前缀；宿主的 bridge 会自动拼到 /{plugin_name}/ 下。

var bridge = window.AstrBotPluginView || window.AstrBotPluginPage || null;

var state = { tab: "list", items: [], my: null, tasks: [], ready: false };

function $(id) { return document.getElementById(id); }

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}

function toast(msg) {
  var t = $("toast");
  if (!t) return;
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._tm);
  t._tm = setTimeout(function () { t.classList.remove("show"); }, 2200);
}

function errText(e) {
  if (!e) return "未知错误";
  return e.message || e.msg || String(e);
}

// 统一的失败展示：把「加载中…」替换成明确错误 + 重试按钮，避免永久挂住
function failBox(box, msg, retry) {
  if (!box) return;
  box.innerHTML = '<div class="empty">' + esc(msg)
    + '<div class="acts" style="justify-content:center;margin-top:14px">'
    + '<button class="btn primary" id="__retry">重试</button></div></div>';
  var b = $("__retry");
  if (b && retry) b.addEventListener("click", function () { b.disabled = true; retry(); });
}

var api = {
  get: function (path, params) {
    if (!bridge) return Promise.reject(new Error("宿主桥接未注入"));
    return bridge.apiGet(path, params || {});
  },
  post: function (path, body) {
    if (!bridge) return Promise.reject(new Error("宿主桥接未注入"));
    return bridge.apiPost(path, body || {});
  }
};

function stateTag(it) {
  var s = it.join_state, txt, cls = "";
  if (it.joined) { txt = "已报名"; cls = "ok"; }
  else if (s === "joinable") { txt = "可报名"; cls = "hot"; }
  else if (s === "upcoming") { txt = "待开放"; cls = "hot"; }
  else if (s === "full") { txt = "已满"; cls = "no"; }
  else if (s === "blocked") { txt = "不可报名"; cls = "no"; }
  else if (s === "closed") { txt = "已截止"; cls = ""; }
  else { txt = "未知"; }
  return '<span class="tag ' + cls + '">' + txt + "</span>";
}

function card(it, mode) {
  var h = [];
  h.push('<div class="card"><div class="top">');
  h.push('<div class="name">' + esc(it.name) + "</div>");
  h.push(stateTag(it));
  h.push("</div>");
  h.push('<div class="meta">');
  h.push("<span>学分 <b>" + esc(it.credit) + "</b></span>");
  if (it.status) h.push("<span>" + esc(it.status) + "</span>");
  if (it.join_date) h.push("<span>报名 " + esc(it.join_date) + "</span>");
  if (it.join_way) h.push("<span>" + esc(it.join_way) + "</span>");
  if (it.catalog) h.push("<span>" + esc(it.catalog) + "</span>");
  h.push('<span class="pill">ID ' + esc(it.id) + "</span>");
  h.push("</div>");
  if (mode === "list") {
    h.push('<div class="acts">');
    if (it.joined) {
      h.push('<button class="btn" disabled>已报名</button>');
    } else if (it.join_state === "joinable") {
      h.push('<button class="btn primary" data-act="join" data-id="' + esc(it.id) + '">立即报名</button>');
      h.push('<button class="btn" data-act="grab" data-id="' + esc(it.id) + '">预设抢报</button>');
    } else if (it.join_state === "upcoming") {
      h.push('<button class="btn primary" data-act="grab" data-id="' + esc(it.id) + '">预设抢报</button>');
      h.push('<button class="btn" disabled>未开放</button>');
    } else {
      var why = it.join_note || "不可报名";
      h.push('<button class="btn" disabled title="' + esc(why) + '">不可报名</button>');
    }
    h.push("</div>");
  }
  h.push("</div>");
  return h.join("");
}

function renderOverview(d) {
  $("ver").textContent = "v" + (d.version || "");
  var a = d.account || {};
  $("who").innerHTML = esc(a.name || "未登录") + " <span>·</span> " + esc(a.school || "-")
    + (a.phone ? " <span>·</span> " + esc(a.phone) : "");
  var c = d.credit || {};
  $("tCredit").textContent = (c.joined != null ? c.joined : "-");
  $("tAvail").textContent = (c.available != null ? c.available : "-");
  $("tTrust").textContent = (c.trust != null ? c.trust : "-");
}

function loadOverview() {
  return api.get("overview").then(renderOverview).catch(function (e) {
    $("who").textContent = "数据加载失败：" + errText(e);
  });
}

function loadList() {
  var box = $("listBox");
  var kw = (($("q") || {}).value || "").trim();
  box.innerHTML = '<div class="loading">' + (kw ? "搜索中…" : "加载中…") + "</div>";
  return api.get("activities", { q: kw, only_joinable: 1 }).then(function (r) {
    state.items = (r && r.items) || [];
    if (!state.items.length) {
      box.innerHTML = '<div class="empty">'
        + (kw ? "没搜到「" + esc(kw) + "」相关的可报名活动。\n换个更短的词试试，或关掉关键词看全部。" : "没有可报名的活动")
        + "</div>";
      return;
    }
    var head = "";
    if (kw) {
      head = '<div class="meta" style="margin:-2px 0 10px;font-size:12px;color:var(--sub)">'
        + "「" + esc(kw) + "」命中 <b>" + (r.total || state.items.length) + "</b> 条（仅显示可报名）</div>";
    }
    box.innerHTML = head + state.items.map(function (it) { return card(it, "list"); }).join("");
  }).catch(function (e) {
    failBox(box, "活动列表加载失败：" + errText(e), loadList);
  });
}

function loadMine() {
  var box = $("mineBox");
  box.innerHTML = '<div class="loading">加载中…</div>';
  return api.get("my").then(function (r) {
    var items = (r && r.items) || [];
    var c = (r && r.credit) || {};
    var head = '<div class="card"><div class="meta">'
      + "<span>已得学分 <b>" + esc(c.joined) + "</b></span>"
      + "<span>已报名 <b>" + esc(c.joined_count) + "</b> 个</span>"
      + "<span>诚信分 <b>" + esc(c.trust) + "</b>（推算）</span>"
      + "</div></div>";
    if (!items.length) { box.innerHTML = head + '<div class="empty">还没有已报名的活动</div>'; return; }
    box.innerHTML = head + items.map(function (it) { return card(it, "mine"); }).join("");
  }).catch(function (e) {
    failBox(box, "我的活动加载失败：" + errText(e), loadMine);
  });
}

function pad(n) { return n < 10 ? "0" + n : "" + n; }

function fmtWhen(ms) {
  if (!ms) return "-";
  var d = new Date(ms);
  return pad(d.getMonth() + 1) + "/" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
}

var ST = {
  pending: "⏳ 待开放", asking: "❓ 待确认", running: "🎯 抢报中", success: "✅ 已抢到",
  failed: "❌ 失败", canceled: "🚫 已取消", expired: "⌛ 已过期"
};

function loadTasks() {
  var box = $("taskBox");
  box.innerHTML = '<div class="loading">加载中…</div>';
  return api.get("tasks").then(function (r) {
    var items = (r && r.items) || [];
    state.tasks = items;
    if (!items.length) { box.innerHTML = '<div class="empty">暂无抢报任务</div>'; return; }
    box.innerHTML = items.map(function (t) {
      var when = fmtWhen(t.start_ms);
      var live = (t.state === "pending" || t.state === "asking" || t.state === "running");
      var btn = "";
      if (t.state === "asking") {
        btn = '<div class="acts">'
          + '<button class="btn primary" data-act="yes" data-id="' + esc(t.activity_id) + '">要抢</button>'
          + '<button class="btn" data-act="no" data-id="' + esc(t.activity_id) + '">不抢</button>'
          + "</div>";
      } else if (live) {
        btn = '<div class="acts"><button class="btn ghost" data-act="cancel" data-id="' + esc(t.activity_id) + '">取消任务</button></div>';
      }
      return '<div class="card"><div class="top">'
        + '<div class="name">' + esc(t.name || t.activity_id) + "</div>"
        + '<span class="tag">' + esc(ST[t.state] || t.state) + "</span></div>"
        + '<div class="meta"><span>开放 ' + esc(when) + "</span>"
        + "<span>尝试 <b>" + esc(t.tries) + "/" + esc(t.max_retry) + "</b></span>"
        + '<span class="pill">ID ' + esc(t.activity_id) + "</span></div>"
        + (t.last_msg ? '<div class="meta" style="margin-top:4px"><span>' + esc(t.last_msg) + "</span></div>" : "")
        + btn
        + "</div>";
    }).join("");
  }).catch(function (e) {
    failBox(box, "抢报任务加载失败：" + errText(e), loadTasks);
  });
}

function doJoin(id) {
  toast("正在报名…");
  api.post("join", { id: id }).then(function (r) {
    toast((r && r.msg) || (r && r.ok ? "报名成功" : "报名失败"));
    if (r && r.ok) { loadList(); loadOverview(); }
  }).catch(function (e) { toast("报名失败：" + errText(e)); });
}

function doGrab(id) {
  toast("正在预设抢报…");
  api.post("grab", { id: id }).then(function (r) {
    toast((r && r.msg) || "已提交");
    if (r && r.ok) { loadTasks(); loadOverview(); }
  }).catch(function (e) { toast("预设失败：" + errText(e)); });
}

function doCancel(id) {
  api.post("grab/cancel", { id: id }).then(function (r) {
    toast((r && r.msg) || "已取消");
    loadTasks(); loadOverview();
  }).catch(function (e) { toast("取消失败：" + errText(e)); });
}

function doAnswer(id, want) {
  api.post("grab/answer", { id: id, want: want }).then(function (r) {
    toast((r && r.msg) || "已提交");
    loadTasks();
  }).catch(function (e) { toast("提交失败：" + errText(e)); });
}

function boot() {
  if (state.ready) return;
  state.ready = true;

  document.addEventListener("click", function (ev) {
    var b = ev.target.closest ? ev.target.closest("[data-act]") : null;
    if (!b) return;
    var act = b.getAttribute("data-act"), id = b.getAttribute("data-id");
    if (!id) return;
    if (act === "join") doJoin(id);
    else if (act === "grab") doGrab(id);
    else if (act === "cancel") doCancel(id);
    else if (act === "yes") doAnswer(id, true);
    else if (act === "no") doAnswer(id, false);
  });

  Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (t) {
    t.addEventListener("click", function () {
      Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (x) { x.classList.remove("on"); });
      t.classList.add("on");
      var name = t.getAttribute("data-tab");
      state.tab = name;
      $("pane-list").style.display = name === "list" ? "" : "none";
      $("pane-mine").style.display = name === "mine" ? "" : "none";
      $("pane-tasks").style.display = name === "tasks" ? "" : "none";
      if (name === "mine") loadMine();
      if (name === "tasks") loadTasks();
    });
  });

  $("btnRefresh").addEventListener("click", function () { loadList(); loadOverview(); });
  $("btnTaskRefresh").addEventListener("click", loadTasks);
  $("btnTaskClear").addEventListener("click", function () {
    api.post("grab/cancel", { id: "clear" }).then(function (r) {
      toast((r && r.msg) || "已清理");
      loadTasks();
    }).catch(function (e) { toast("失败：" + errText(e)); });
  });

  var qTimer = null;
  $("q").addEventListener("input", function () {
    clearTimeout(qTimer);
    qTimer = setTimeout(loadList, 350);
  });

  loadOverview();
  loadList();
  setInterval(function () {
    if (state.tab === "tasks") loadTasks();
  }, 15000);
}

// 宿主在注入 SDK 后会把主题写在 html[data-theme]；同时监听一次 onContext 兜底
function syncTheme(ctx) {
  try {
    if (!ctx) return;
    if (typeof ctx.isDark === "boolean") {
      document.documentElement.setAttribute("data-theme", ctx.isDark ? "dark" : "light");
    }
  } catch (e) { /* 忽略 */ }
}

function showNoBridge() {
  $("who").textContent = "未检测到宿主桥接";
  failBox($("listBox"), "宿主桥接未注入，无法调用插件接口。\n请从 AstrBot 面板 → 插件 → 到梦空间活动雷达 → 页面 中打开本页；若页面已打开，请刷新。", function () {
    loadList();
  });
  $("mineBox").innerHTML = '<div class="empty">未连接到宿主，暂无法加载</div>';
  $("taskBox").innerHTML = '<div class="empty">未连接到宿主，暂无法加载</div>';
}

if (!bridge) {
  showNoBridge();
} else {
  var p = (typeof bridge.ready === "function") ? bridge.ready() : Promise.resolve();
  p.then(function (ctx) {
    syncTheme(ctx);
    if (typeof bridge.onContext === "function") {
      bridge.onContext(function (c) { syncTheme(c); });
    }
    boot();
  }).catch(function (e) {
    // ready() 失败：仍然尝试渲染，但把错误写出来，不让页面停在「加载中」
    $("who").textContent = "桥接初始化失败：" + errText(e);
    boot();
  });
}
