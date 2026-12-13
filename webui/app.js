/* =============================================================================
   网格控制台前端逻辑
   - 无框架：所有 DOM 操作手写，体积小、无构建步骤、断网也能开
   - 所有外部数据（日志、成交、盈亏）一律走 textContent，绝不拼 innerHTML
   - 401 一律回到登录页；写操作自动带 X-CSRF-Token
   ========================================================================== */
(function () {
  "use strict";

  var state = {
    csrf: "",
    timer: null,
    lastProfile: null,
    running: false,
    editing: false,
    busy: false,
    // 格宽是否覆盖得住手续费。false 时启动按钮禁用
    feeOk: true,
    fees: null,
    feeError: "",
    period: 2000,
    // 页面看板数据：实例列表、按实例档位、DB 成交、当前的 /api/state 快照
    instances: [],
    ladders: {},
    multiTrades: [],
    stateData: null,
    lastMode: "",
    // 整页口径：spot / swap。行情、盈亏、运行控制、三栏实例都按它过滤；
    // 两套行情快照与 /api/multi 数据都缓存下来，切换零延迟、不发请求。
    market: "swap",
    tickers: {},
    multi: {}
  };

  var $ = function (id) { return document.getElementById(id); };

  /* ----------------------------- 基础工具 ----------------------------- */

  function api(path, options) {
    options = options || {};
    var init = {
      method: options.method || "GET",
      credentials: "same-origin",
      headers: { "Accept": "application/json" }
    };
    if (init.method !== "GET") {
      init.headers["Content-Type"] = "application/json";
      if (state.csrf) { init.headers["X-CSRF-Token"] = state.csrf; }
      init.body = JSON.stringify(options.body || {});
    }
    return fetch(path, init).then(function (res) {
      return res.json().catch(function () { return { ok: false, error: "响应不是 JSON" }; })
        .then(function (data) {
          if (res.status === 401) { showLogin(); }
          if (!res.ok || data.ok === false) {
            throw new Error(data.error || ("HTTP " + res.status));
          }
          return data.data;
        });
    });
  }

  function toast(message, kind) {
    var el = document.createElement("div");
    el.className = "toast " + (kind || "");
    el.textContent = message;
    document.body.appendChild(el);
    setTimeout(function () { el.remove(); }, 3600);
  }

  function fmtNum(value, digits) {
    var n = Number(value);
    if (!isFinite(n)) { return "—"; }
    return n.toLocaleString("zh-CN", {
      minimumFractionDigits: digits === undefined ? 2 : digits,
      maximumFractionDigits: digits === undefined ? 2 : digits
    });
  }

  function fmtSigned(value, digits) {
    var n = Number(value);
    if (!isFinite(n)) { return "—"; }
    return (n > 0 ? "+" : "") + fmtNum(n, digits === undefined ? 2 : digits);
  }

  // 盈亏配色：国内习惯 —— 赚了红、亏了绿
  function pnlClass(value) {
    var n = Number(value);
    if (!isFinite(n) || n === 0) { return ""; }
    return n > 0 ? "up" : "down";
  }

  function setText(id, text) {
    var el = $(id);
    if (el) { el.textContent = text; }
  }

  function clearRows(node) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
  }

  function emptyRow(tbody, cols, text) {
    var tr = document.createElement("tr");
    var td = document.createElement("td");
    td.colSpan = cols;
    td.className = "empty";
    td.textContent = text;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function cell(text, className) {
    var td = document.createElement("td");
    if (className) { td.className = className; }
    td.textContent = text;
    return td;
  }

  /* ----------------------------- 登录 ----------------------------- */

  function showLogin() {
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
    var pw = $("password");
    if (pw) { pw.focus(); }
  }

  function showApp() {
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
  }

  $("login-form").addEventListener("submit", function (evt) {
    evt.preventDefault();
    var btn = $("login-btn");
    btn.disabled = true;
    setText("login-error", "");
    api("/api/login", { method: "POST", body: { password: $("password").value } })
      .then(function (data) {
        state.csrf = data.csrf;
        $("password").value = "";
        showApp();
        state.feeError = "";
        // 必须等 refresh() 把 profile 回填完再取费率：
        // 表单默认交易所是 binance，提前 loadFees() 会拿币安的失败结果
        // 缓存住，之后选 gate 也一直显示「费率未取到」，格宽闸门形同虚设。
        refresh().then(function () { startTimer(); loadFees(); });
      })
      .catch(function (err) { setText("login-error", err.message); })
      .then(function () { btn.disabled = false; });
  });

  $("logout-btn").addEventListener("click", function () {
    api("/api/logout", { method: "POST", body: {} })
      .catch(function () { /* 会话可能已过期，直接回登录页即可 */ })
      .then(function () { state.csrf = ""; showLogin(); });
  });

  /* ----------------------------- 模式与工作区 ----------------------------- */

  // 侧栏工作区与运行模式是多对一：测试网含 sandbox-dry/sandbox-live，
  // 主网含 main-dry/main-live，回测单独一个。模式下拉按工作区过滤，
  // 避免「人在测试网、下拉里却能选主网实盘」这种手滑。
  var MODE_OPTIONS = [
    { value: "sandbox-dry", label: "测试网 · 模拟盘", workspace: "testnet" },
    { value: "sandbox-live", label: "测试网 · 实盘", workspace: "testnet" },
    { value: "main-dry", label: "主网 · 模拟盘", workspace: "main" },
    { value: "main-live", label: "主网 · 实盘", workspace: "main" },
    { value: "backtest", label: "历史 K 线回测", workspace: "backtest" }
  ];
  var MODE_DEFAULT = { testnet: "sandbox-dry", main: "main-dry", backtest: "backtest" };

  function workspaceKey(mode) {
    if (mode === "backtest") { return "backtest"; }
    if (String(mode).indexOf("main-") === 0) { return "main"; }
    return "testnet";   // sandbox-* 和未知模式一律按最保守的测试网处理
  }

  function filterModeOptions(workspace) {
    var sel = $("f-mode");
    if (!sel) { return; }
    var allowed = MODE_OPTIONS.filter(function (o) { return o.workspace === workspace; });
    var sig = allowed.map(function (o) { return o.value; }).join(",");
    if (sel.dataset.sig === sig) { return; }   // 幂等，别每 2 秒重建一次 dropdown
    var keep = sel.value;
    clearRows(sel);
    allowed.forEach(function (o) {
      var op = document.createElement("option");
      op.value = o.value;
      op.textContent = o.label;
      sel.appendChild(op);
    });
    sel.dataset.sig = sig;
    sel.value = allowed.some(function (o) { return o.value === keep; })
      ? keep : MODE_DEFAULT[workspace];
  }

  function applyWorkspaceUi() {
    var key = workspaceKey($("f-mode").value);
    filterModeOptions(key);
    var items = document.querySelectorAll(".sidebar .nav-item");
    for (var i = 0; i < items.length; i++) {
      items[i].classList.toggle("active", items[i].dataset.workspace === key);
    }
  }

  // 现货：隐藏杠杆（1:1 全额，填了也不会生效）、禁用做空
  function applyMarketUi() {
    var spot = $("f-market").value === "spot";
    var lev = $("f-leverage");
    if (lev) {
      lev.disabled = spot || state.running;
      lev.closest(".field").style.opacity = spot ? "0.45" : "1";
    }
    var opt = $("f-direction").querySelector('option[value="short"]');
    if (opt) {
      opt.disabled = spot;
      opt.hidden = spot;   // 现货口径下连做空这个选项都不展示
      if (spot && $("f-direction").value === "short") { $("f-direction").value = "long"; }
    }
  }

  var TF_MINUTES = { "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440 };

  // 回测时间段提醒：把「周期 × 根数」翻译成人看得懂的覆盖区间与大致起点。
  function applyBtRangeHint() {
    var tf = $("f-bttf").value;
    var n = Number($("f-btlimit").value) || 0;
    var mins = (TF_MINUTES[tf] || 60) * n;
    var days = mins / 1440;
    var span = days >= 1
      ? (days.toFixed(0) + " 天（约 " + (days / 30).toFixed(1) + " 个月）")
      : ((mins / 60).toFixed(0) + " 小时");
    var from = new Date(Date.now() - mins * 60000);
    setText("bt-range-hint",
      "请选择回测时间段：当前为「" + tf + " × " + n + " 根」≈ 覆盖最近 " + span +
      "，起点约 " + from.toLocaleDateString("zh-CN") +
      "。改下面的「K 线周期 / K 线根数」即可调整，确认后再点「运行回测」。");
  }

  // 回测模式：不出「启动」，出「运行回测」，并展开回测面板
  function applyModeUi() {
    var bt = $("f-mode").value === "backtest";
    $("bt-panel").classList.toggle("hidden", !bt);
    $("bt-btn").hidden = !bt;
    $("start-btn").hidden = bt;
    $("stop-btn").hidden = bt && !state.running;
    $("flatten-btn").disabled = bt;
    $("ctl-note").textContent = bt
      ? "回测不会启动交易进程、也不会下单；请先在下方选定 K 线周期与根数（时间段），再点「运行回测」。"
      : "参数改动会自动保存，启动时生效。测试网实盘用的是假钱，可放心验证下单链路。";
    if (bt) { applyBtRangeHint(); }
    applyWorkspaceUi();
  }

  /* ----------------------------- 渲染：状态与行情 ----------------------------- */

  function renderRun(run, modeLabel) {
    var dot = $("run-dot");
    dot.className = "dot" + (run.running ? (run.adopted ? " warn" : " on") : "");
    setText("mode-badge", modeLabel);
    setText("run-badge", run.running
      ? ("运行中 · PID " + run.pid + " · " + fmtDuration(run.uptime))
      : "已停止");
    setText("run-hint", run.running
      ? ("账本 " + run.state_file + (run.adopted ? "（由上次会话启动，已接管）" : ""))
      : "未运行 · 当前显示为上次运行的账本");

    state.running = !!run.running;
    $("start-btn").disabled = run.running || state.busy || !state.feeOk;
    $("stop-btn").disabled = !run.running || state.busy;
    var fields = document.querySelectorAll("#ctl-form input, #ctl-form select");
    for (var i = 0; i < fields.length; i++) { fields[i].disabled = run.running; }
    applyMarketUi();
    applyModeUi();
  }

  function fmtDuration(sec) {
    var s = Math.max(0, Number(sec) || 0);
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    if (h > 0) { return h + "h" + m + "m"; }
    if (m > 0) { return m + "m" + Math.floor(s % 60) + "s"; }
    return s + "s";
  }

  function renderPrice(price, grid) {
    var last = Number(price.last) || 0;
    setText("price", last ? fmtNum(last, 4) : "—");
    setText("price-chg", last ? (fmtSigned(price.vs_base_pct, 3) + "%") : "—");
    $("price-chg").className = pnlClass(price.vs_base_pct);
    setText("base-price", fmtNum(grid.base_price, 4));
    setText("range", grid.count ? (fmtNum(grid.low, 4) + " ~ " + fmtNum(grid.high, 4)) : "—");
    setText("grid-meta", (grid.grid_pct * 100).toFixed(3) + "% / " + grid.count + " 档");
    setText("price-time", price.ts ? new Date(price.ts * 1000).toLocaleTimeString("zh-CN") : "—");
    if (price.stale && price.error) {
      setText("price-time", "行情异常：" + String(price.error).slice(0, 60));
    }
  }

  // 全页口径：两张 tips 卡与行情栏分段按钮共用同一个状态。
  // 切口径会同步改运行控制的市场参数并保存 profile，所以运行中禁止切换，
  // 避免「看到的口径」与「正在跑的进程」分叉。
  function applyMarketScope() {
    var mkt = state.market;
    var spot = mkt === "spot";
    var name = spot ? "现货" : "合约";
    setText("ticker-market-label", name);
    setText("scope-badge", "当前口径：" + name + "网格");
    ["tip-spot", "tip-swap"].forEach(function (id) {
      var el = $(id);
      var on = el.dataset.tickerMarket === mkt;
      el.classList.toggle("active", on);
      el.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var tabs = document.querySelectorAll("#ticker-tabs .ticker-tab");
    for (var i = 0; i < tabs.length; i++) {
      var onTab = tabs[i].dataset.tickerMarket === mkt;
      tabs[i].classList.toggle("active", onTab);
      tabs[i].setAttribute("aria-pressed", onTab ? "true" : "false");
    }
    // 第二栏只留当前口径的账户盈亏，并把栅格切成单列占满宽度
    $("pnl-spot").hidden = !spot;
    $("pnl-swap").hidden = spot;
    $("pnl-strip").classList.add("single");
    // 运行控制只展示该市场的表单：市场字段由上方统一决定（隐藏但保留取值链路），
    // 现货没有杠杆、也没有做空选项（applyMarketUi 里处理）。
    $("f-market").value = mkt;
    $("field-market").hidden = true;
    $("field-leverage").hidden = spot;
    applyMarketUi();
    applyFeeHint();   // 现货/合约 taker 费率不同，格宽门槛要跟着重算
  }

  function setMarketScope(mkt) {
    if (mkt !== "spot" && mkt !== "swap") { return; }
    if (state.running) { toast("运行中不能切换现货/合约口径，请先停止", "error"); return; }
    state.market = mkt;
    applyMarketScope();
    // 全部用缓存重绘：行情栏、盈亏、实例、档位、成交，不等下一轮刷新
    renderTickers(state.tickers);
    renderPnlStrip(state.multi);
    renderInstances(state.multi);
    syncInstanceSelects();
    renderInstanceGrid();
    renderInstanceTrades();
    // 口径切换是显式低频动作，直接落库，不走 600ms 防抖以免和下一轮刷新抢时序
    saveProfile();
  }

  function renderTickers(data) {
    state.tickers = data || {};
    var box = $("ticker-row");
    clearRows(box);
    var mkt = state.market;
    var markets = state.tickers.markets || {};
    var rows = markets[mkt];
    // 兼容尚未更新的后端：旧的 rows 是合约优先的混合视图
    if (!rows && mkt === "swap") { rows = state.tickers.rows || []; }
    rows = rows || [];
    var name = mkt === "spot" ? "现货" : "合约";
    setText("ticker-time", rows.length
      ? (name + "口径 · " + (data.stale ? "行情可能过期 · " : "") +
         (data.ts ? new Date(data.ts * 1000).toLocaleTimeString("zh-CN") : "") + " 更新")
      : (data.error ? "行情异常：" + String(data.error).slice(0, 50) : "加载中…"));
    if (!rows.length) {
      var hint = document.createElement("span");
      hint.className = "muted small";
      hint.textContent = data.error ? "无" : (name + "口径暂无可用行情");
      box.appendChild(hint);
      return;
    }
    rows.forEach(function (r) {
      var item = document.createElement("div");
      item.className = "ticker-item";
      var coin = document.createElement("span");
      coin.className = "ticker-coin";
      // 旧后端混合 rows 里可能混入另一市场价，标清楚避免口径误读
      var tag = r.market && r.market !== mkt
        ? " · " + (r.market === "spot" ? "现货价" : "合约价") : "";
      coin.textContent = r.coin + tag;
      var price = document.createElement("b");
      price.className = "ticker-price num";
      price.textContent = fmtNum(r.last, r.last >= 100 ? 2 : 4);
      var chg = document.createElement("span");
      chg.className = "ticker-chg " + pnlClass(r.pct);
      chg.textContent = fmtSigned(r.pct, 2) + "%";
      item.appendChild(coin);
      item.appendChild(price);
      item.appendChild(chg);
      box.appendChild(item);
    });
  }

  // 第二栏：现货 / 合约账户盈亏。优先用 MySQL 里的实例汇总；
  // 没有落库实例时，回退到当前单实例的本地账本，避免页面一直显示 0。
  function renderPnlStrip(multi) {
    var rows = multi.instances || [];
    ["spot", "swap"].forEach(function (mkt) {
      var list = rows.filter(function (r) { return r.market === mkt; });
      var real = 0, unreal = 0, net = 0, levels = 0, closes = 0, running = 0;
      list.forEach(function (r) {
        real += Number(r.realized_pnl) || 0;
        unreal += Number(r.unrealized_pnl) || 0;
        net += Number(r.net_pnl) || 0;
        levels += Number(r.open_levels) || 0;
        closes += Number(r.close_cnt) || 0;
        if (r.status === "running") { running++; }
      });
      var meta = list.length ? (list.length + " 个实例 · 运行 " + running + " 路") : "无实例";
      if (!list.length && state.stateData && state.stateData.run.running
          && state.stateData.profile.market === mkt) {
        var acc = state.stateData.account;
        real = Number(acc.realized) || 0;
        unreal = Number(acc.unrealized) || 0;
        net = Number(acc.total) || 0;
        levels = Number(acc.open_levels) || 0;
        closes = Number(acc.close_count) || 0;
        meta = "单实例账本（未落库）";
      }
      var pre = mkt === "spot" ? "pnl-spot-" : "pnl-swap-";
      setText(pre + "real", fmtSigned(real));
      setText(pre + "unreal", fmtSigned(unreal));
      setText(pre + "net", fmtSigned(net));
      setText(pre + "counts", levels + " 档 / " + closes + " 笔");
      setText(pre + "meta", meta);
      ["real", "unreal", "net"].forEach(function (k) {
        var el = $(pre + k);
        if (el) {
          var v = k === "real" ? real : (k === "unreal" ? unreal : net);
          el.className = (k === "net" ? "big num " : "num ") + pnlClass(v);
        }
      });
      var badge = $("tip-" + (mkt === "spot" ? "spot" : "swap") + "-state");
      if (badge) { badge.textContent = running ? (running + " 路运行中") : "未运行"; }
    });
  }

  function renderLogs(logs) {
    $("log").textContent = logs.length ? logs.join("\n") : "（暂无日志）";
  }

  /* ----------------------------- 渲染：运行实例 / 档位 / 成交 ----------------------------- */

  function instanceLabel(r) {
    return r.coin + "/USDT · " + (r.market === "spot" ? "现货" : "合约")
      + (r.direction === "short" ? " · 做空" : " · 做多");
  }

  function renderInstances(multi) {
    var rows = (multi.instances || []).filter(function (r) {
      return (r.status === "running" || r.status === "starting")
        && r.market === state.market;   // 只展示当前口径的运行实例
    });
    var cards = rows.map(function (r) {
      return {
        id: String(r.id),
        coin: r.base_asset,
        market: r.market,
        direction: r.direction,
        label: instanceLabel({ coin: r.base_asset, market: r.market, direction: r.direction }),
        status: r.status,
        mode: r.mode_label || "",
        pid: r.pid,
        price: Number(r.price) || 0,
        realized: Number(r.realized_pnl) || 0,
        unrealized: Number(r.unrealized_pnl) || 0,
        levels: Number(r.open_levels) || 0,
        maxLevels: Number(r.max_levels) || 0
      };
    });
    // 没落库但单实例确实在跑：也给一张卡，避免左侧一直写「无」。
    if (!cards.length && state.stateData && state.stateData.run.running
        && state.stateData.profile.market === state.market) {
      var p = state.stateData.profile, a = state.stateData.account;
      cards.push({
        id: "local", coin: coinOf(p.symbol), market: p.market, direction: p.direction,
        label: instanceLabel({ coin: coinOf(p.symbol), market: p.market, direction: p.direction }),
        status: "running", mode: state.stateData.mode_label,
        pid: state.stateData.run.pid, price: Number(state.stateData.price.last) || 0,
        realized: Number(a.realized) || 0, unrealized: Number(a.unrealized) || 0,
        levels: Number(a.open_levels) || 0, maxLevels: Number(a.max_levels) || 0
      });
    }
    state.instances = cards;
    setText("instance-hint", (state.market === "spot" ? "现货" : "合约") + " · "
      + (cards.length ? (cards.length + " 路运行中") : "无实例"));

    var box = $("instance-list");
    clearRows(box);
    if (!cards.length) {
      var p2 = document.createElement("p");
      p2.className = "empty-text";
      p2.textContent = "无";
      box.appendChild(p2);
      return;
    }
    cards.forEach(function (c) {
      var card = document.createElement("div");
      card.className = "instance-card";
      card.setAttribute("role", "button");
      card.tabIndex = 0;

      var head = document.createElement("div");
      head.className = "instance-head";
      var name = document.createElement("strong");
      name.textContent = c.label;
      var tag = document.createElement("span");
      tag.className = "tag " + (c.market === "spot" ? "open" : "near");
      tag.textContent = c.market === "spot" ? "现货" : "合约";
      head.appendChild(name);
      head.appendChild(tag);
      card.appendChild(head);

      var meta = document.createElement("div");
      meta.className = "instance-meta";
      meta.textContent = (c.mode || c.status) + " · PID " + (c.pid || "—")
        + " · 最新价 " + fmtNum(c.price, c.price >= 100 ? 2 : 4);
      card.appendChild(meta);

      var nums = document.createElement("div");
      nums.className = "instance-nums";
      var s1 = document.createElement("span");
      s1.className = pnlClass(c.realized);
      s1.textContent = "已实现 " + fmtSigned(c.realized, 2) + "U";
      var s2 = document.createElement("span");
      s2.className = pnlClass(c.unrealized);
      s2.textContent = "浮盈 " + fmtSigned(c.unrealized, 2) + "U";
      var s3 = document.createElement("span");
      s3.textContent = "持仓 " + c.levels + "/" + c.maxLevels + " 档";
      nums.appendChild(s1); nums.appendChild(s2); nums.appendChild(s3);
      card.appendChild(nums);

      function pick() {
        ["sel-grid-instance", "sel-trade-instance"].forEach(function (id) {
          $(id).value = c.id;
        });
        renderInstanceGrid();
        renderInstanceTrades();
      }
      card.addEventListener("click", pick);
      card.addEventListener("keydown", function (evt) {
        if (evt.key === "Enter" || evt.key === " ") { evt.preventDefault(); pick(); }
      });
      box.appendChild(card);
    });
  }

  function syncInstanceSelects() {
    ["sel-grid-instance", "sel-trade-instance"].forEach(function (id) {
      var sel = $(id);
      var keep = sel.value;
      clearRows(sel);
      if (!state.instances.length) {
        var none = document.createElement("option");
        none.value = "";
        none.textContent = "无";
        sel.appendChild(none);
        sel.value = "";
        return;
      }
      state.instances.forEach(function (c) {
        var op = document.createElement("option");
        op.value = c.id;
        op.textContent = c.label;
        sel.appendChild(op);
      });
      sel.value = state.instances.some(function (c) { return c.id === keep; })
        ? keep : state.instances[0].id;
    });
  }

  function renderInstanceGrid() {
    var body = $("grid-body");
    clearRows(body);
    var id = $("sel-grid-instance").value;
    var ladder = state.ladders[id];
    if (!id || !ladder || !ladder.rows || !ladder.rows.length) {
      emptyRow(body, 3, "无");
      setText("grid-hint", state.instances.length ? "该实例暂无档位数据" : "无运行实例");
      return;
    }
    setText("grid-hint", "共 " + ladder.rows.length + " 档 · 实例价 " +
      fmtNum(ladder.price, ladder.price >= 100 ? 2 : 4));
    renderGridRows(ladder.rows, ladder.price);
  }

  function renderGridRows(rows, price) {
    var body = $("grid-body");
    var nearest = 0, best = Infinity;
    rows.forEach(function (row, idx) {
      var d = Math.abs(row.price - price);
      if (d < best) { best = d; nearest = idx; }
    });
    var frag = document.createDocumentFragment();
    rows.forEach(function (row, idx) {
      var tr = document.createElement("tr");
      var isNear = idx === nearest;
      if (row.held) { tr.className = "held"; }
      else if (isNear) { tr.className = "near"; }
      tr.appendChild(cell(String(row.i)));
      tr.appendChild(cell(fmtNum(row.price, 4), "r"));
      var stTd = document.createElement("td");
      stTd.className = "r";
      if (row.held) {
        var tagHeld = document.createElement("span");
        tagHeld.className = "tag held";
        tagHeld.textContent = isNear ? "持仓·现价" : "持仓";
        stTd.appendChild(tagHeld);
      } else if (isNear) {
        var tagNear = document.createElement("span");
        tagNear.className = "tag near";
        tagNear.textContent = "现价";
        stTd.appendChild(tagNear);
      }
      tr.appendChild(stTd);
      frag.appendChild(tr);
    });
    body.appendChild(frag);
    if (state.lastNearest !== nearest) {
      state.lastNearest = nearest;
      var row = body.children[nearest];
      var box = body.closest(".scroll");
      if (row && box) {
        box.scrollTop = row.offsetTop - box.clientHeight / 2 + row.offsetHeight / 2;
      }
    }
  }

  function renderInstanceTrades() {
    var id = $("sel-trade-instance").value;
    var list = state.multiTrades.filter(function (t) {
      return String(t.instance_id) === id;
    });
    // 单实例本地账本：没有 DB 实例时用它兜底，字段名先归一化
    if (!list.length && id === "local" && state.stateData) {
      list = state.stateData.trades.map(function (t) {
        return { ts: t.ts, action: t.action, direction: t.direction,
                 entry: t.entry, price: t.price, qty: t.qty, pnl: t.pnl };
      });
    }
    setText("trade-hint", list.length ? ("最近 " + list.length + " 笔") : "无");
    renderTrades(list);
  }

  function renderTrades(trades) {
    var body = $("trade-body");
    clearRows(body);
    if (!trades.length) { emptyRow(body, 6, "无"); return; }
    trades.forEach(function (t) {
      var tr = document.createElement("tr");
      tr.appendChild(cell(String(t.ts || "").slice(5, 19)));
      var act = document.createElement("td");
      var tag = document.createElement("span");
      tag.className = "tag " + (t.action === "open" ? "open" : "close");
      tag.textContent = t.action === "open"
        ? (t.direction === "short" ? "开空" : "开多")
        : (t.direction === "short" ? "平空" : "平多");
      act.appendChild(tag);
      tr.appendChild(act);
      tr.appendChild(cell(t.action === "close" && t.entry ? fmtNum(t.entry, 4) : "—", "r"));
      tr.appendChild(cell(fmtNum(t.price, 4), "r"));
      tr.appendChild(cell(fmtNum(t.qty, 3), "r"));
      tr.appendChild(cell(
        t.action === "close" ? fmtSigned(t.pnl, 2) : "—",
        "r " + (t.action === "close" ? pnlClass(t.pnl) : "")
      ));
      body.appendChild(tr);
    });
  }

  // 把 /api/multi 的数据结构摊平给三个面板共用
  function renderBoard(multi, tickers) {
    multi = multi || {};
    state.multi = multi;
    applyMarketScope();
    state.ladders = multi.ladders || {};
    state.multiTrades = (multi.trades || []).map(function (t) {
      return {
        instance_id: t.instance_id, ts: t.trade_ts, action: t.action,
        direction: t.direction, entry: t.entry_price, price: t.price,
        qty: t.qty, pnl: t.pnl
      };
    });
    renderPnlStrip(multi);
    renderInstances(multi);
    syncInstanceSelects();
    renderInstanceGrid();
    renderInstanceTrades();
    renderTickers(tickers || {});
  }

  /* ----------------------------- 表单 ----------------------------- */

  function fillForm(profile) {
    if (state.editing || state.filled) { return; }
    // 口径跟着 profile 走：刷新页面后仍停在上次切换的市场
    state.market = profile.market === "spot" ? "spot" : "swap";
    filterModeOptions(workspaceKey(profile.mode));
    $("f-market").value = profile.market || "swap";
    $("f-coin").value = String(profile.symbol || "SOL/USDT").split(":")[0].split("/")[0];
    $("f-direction").value = profile.direction;
    $("f-exchange").value = profile.exchange || "binance";
    $("f-mode").value = profile.mode;
    state.lastMode = profile.mode;
    $("f-notional").value = profile.notional;
    $("f-maxlevels").value = profile.max_levels;
    $("f-gridpct").value = (profile.grid_pct * 100).toFixed(2);
    $("f-leverage").value = profile.leverage;
    $("f-interval").value = profile.interval;
    $("f-stoploss").value = (profile.stop_loss * 100).toFixed(0);
    $("f-tpladder").value = profile.tp_ladder || "";
    $("f-baseprice").value = profile.base_price;
    $("f-proxy").value = profile.proxy || "";
    $("f-bttf").value = profile.bt_timeframe || "1h";
    $("f-btlimit").value = profile.bt_limit || 1500;
    applyMarketUi();
    applyModeUi();
    applyMarketScope();
    state.filled = true;
  }

  function buildSymbol(coin, market) {
    var raw = String(coin || "").trim().toUpperCase().replace(/\s+/g, "");
    if (!raw) { raw = "SOL"; }
    var base = raw.split(":")[0];
    if (base.indexOf("/") < 0) { base = base + "/USDT"; }
    return market === "spot" ? base : base + ":USDT";
  }

  function readForm() {
    var market = $("f-market").value;
    return {
      market: market,
      symbol: buildSymbol($("f-coin").value, market),
      direction: $("f-direction").value,
      exchange: $("f-exchange").value,
      mode: $("f-mode").value,
      notional: Number($("f-notional").value),
      max_levels: Number($("f-maxlevels").value),
      grid_pct: Number($("f-gridpct").value) / 100,
      leverage: Number($("f-leverage").value),
      interval: Number($("f-interval").value),
      stop_loss: Number($("f-stoploss").value) / 100,
      tp_ladder: $("f-tpladder").value.trim(),
      base_price: Number($("f-baseprice").value),
      proxy: $("f-proxy").value.trim(),
      bt_timeframe: $("f-bttf").value,
      bt_limit: Number($("f-btlimit").value)
    };
  }

  /* ----------------------------- 数据刷新 ----------------------------- */

  function refresh() {
    return api("/api/state").then(function (data) {
      showApp();
      // /api/state 对已登录会话补发 csrf，刷新页面后写操作才不会 403
      if (data.csrf) { state.csrf = data.csrf; }
      state.stateData = data;
      renderRun(data.run, data.mode_label);
      renderPrice(data.price, data.grid);
      renderLogs(data.logs);
      fillForm(data.profile);
      renderTp(data.tp, data.account);
      setText("server-time", "服务器时间 " + data.server_time);
      setText("coin-label", coinOf(data.profile.symbol));
      state.lastProfile = data.profile;
      // 看板两个数据源独立：任一个挂了都不该拖垮主状态页
      return Promise.all([
        api("/api/multi").catch(function () { return {}; }),
        api("/api/tickers").catch(function () { return {}; })
      ]);
    }).then(function (res) {
      renderBoard(res[0] || {}, res[1] || {});
    }).catch(function (err) {
      if (err && err.message) { toast(err.message, "error"); }
    });
  }

  function coinOf(symbol) {
    return String(symbol || "SOL/USDT").split(":")[0].split("/")[0];
  }

  function renderTp(tp, account) {
    if (!tp || !tp.ladder) { setText("tp-status", ""); return; }
    var parts = tp.ladder.split(",").map(function (seg, i) {
      var p = seg.split(":");
      var done = (tp.done || []).indexOf(i) >= 0;
      return (done ? "✓" : "") + "L" + (i + 1) + " " + p[0] + "%/" + p[1] + "%";
    });
    setText("tp-status", parts.join("  ·  ")
      + "　当前浮盈 " + fmtSigned(account.unrealized_ratio, 2) + "%");
  }

  function startTimer() {
    if (state.timer) { clearInterval(state.timer); }
    state.timer = setInterval(function () {
      if (!document.hidden) { refresh(); }
    }, state.period);
  }

  /* ----------------------------- 控制操作 ----------------------------- */

  function saveProfile() {
    var params = readForm();
    return api("/api/profile", { method: "POST", body: { params: params } })
      .then(function (prof) { state.lastProfile = prof; })
      .catch(function (err) { toast("参数保存失败：" + err.message, "error"); });
  }

  var saveTimer = null;
  function scheduleSave() {
    if (state.running) { return; }
    if (saveTimer) { clearTimeout(saveTimer); }
    saveTimer = setTimeout(saveProfile, 600);
  }

  ["f-market", "f-coin", "f-direction", "f-exchange", "f-mode", "f-notional", "f-maxlevels",
    "f-gridpct", "f-leverage", "f-interval", "f-stoploss", "f-tpladder",
    "f-baseprice", "f-proxy", "f-bttf", "f-btlimit"].forEach(function (id) {
    var el = $(id);
    if (!el) { return; }
    el.addEventListener("focus", function () { state.editing = true; });
    el.addEventListener("blur", function () { state.editing = false; });
    el.addEventListener("change", scheduleSave);
  });

  $("f-market").addEventListener("change", applyMarketUi);
  $("f-bttf").addEventListener("change", applyBtRangeHint);
  $("f-btlimit").addEventListener("input", applyBtRangeHint);
  ["sel-grid-instance", "sel-trade-instance"].forEach(function (id) {
    $(id).addEventListener("change", function () {
      if (id === "sel-grid-instance") { renderInstanceGrid(); }
      else { renderInstanceTrades(); }
    });
  });
  $("f-mode").addEventListener("change", function () {
    var v = $("f-mode").value;
    // 只在「刚切进回测」时提醒一次；applyModeUi 每 2 秒会被 refresh 调一次，
    // toast 放那里会一直弹。
    if (v === "backtest" && state.lastMode !== "backtest") {
      toast("已切到 K 线回测：请先选定回测时间段（K 线周期 × 根数），再点「运行回测」", "warn");
    }
    state.lastMode = v;
    applyModeUi();
  });

  // 左侧工作区导航：先把模式下拉过滤到该工作区，再改值并复用已有 change 链路。
  // 主网默认落 main-dry：切工作区不该顺手把真实下单打开。
  (function bindWorkspaceNav() {
    var items = document.querySelectorAll(".sidebar .nav-item");
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        function activate() {
          if (state.running) { toast("运行中不能切换工作区，请先停止", "error"); return; }
          var sel = $("f-mode");
          filterModeOptions(item.dataset.workspace);
          sel.value = item.dataset.mode;
          // 总是派发 change：filterModeOptions 可能已经把值设成该工作区的默认
          // 模式（回测只有一项，值天然相等），提前 return 会漏掉「切进回测」的
          // 提醒，也不会把 mode 存进 profile —— 刷新后侧栏又会跳回上一个工作区。
          sel.dispatchEvent(new Event("change"));
        }
        item.addEventListener("click", activate);
        item.addEventListener("keydown", function (evt) {
          if (evt.key === "Enter" || evt.key === " ") {
            evt.preventDefault();
            activate();
          }
        });
      })(items[i]);
    }
  })();

  // 上方现货/合约切换：tips 卡（role=button）与行情栏分段按钮一起绑，
  // 都走 setMarketScope，保证两处高亮与整页口径永远一致。
  (function bindTickerMarket() {
    var els = document.querySelectorAll("[data-ticker-market]");
    for (var i = 0; i < els.length; i++) {
      (function (el) {
        el.addEventListener("click", function () { setMarketScope(el.dataset.tickerMarket); });
        if (el.tagName !== "BUTTON") {   // 原生 button 的 Enter/Space 已会触发 click
          el.addEventListener("keydown", function (evt) {
            if (evt.key === "Enter" || evt.key === " ") {
              evt.preventDefault();
              setMarketScope(el.dataset.tickerMarket);
            }
          });
        }
      })(els[i]);
    }
  })();

  $("start-btn").addEventListener("click", function () {
    if (!state.feeOk) {
      toast("格宽低于往返手续费，每格成交都是净亏，不能启动", "error");
      return;
    }
    var params = readForm();
    var modeText = $("f-mode").selectedOptions[0].textContent;
    var warn = "以「" + modeText + "」启动？\n\n" +
      "方向：" + (params.direction === "long" ? "只做多" : "只做空") + "\n" +
      "单格 " + params.notional + "U × 最多 " + params.max_levels + " 档 = 最大敞口 " +
      (params.notional * params.max_levels).toFixed(0) + "U\n" +
      (params.mode.indexOf("live") >= 0
        ? "\n注意：这是实盘模式，会产生真实委托。"
        : "\n模拟盘：只拉真实行情，不下单。");
    if (!window.confirm(warn)) { return; }
    state.busy = true;
    $("start-btn").disabled = true;
    api("/api/control", { method: "POST", body: { action: "start", params: params } })
      .then(function (res) { toast("已启动，PID " + res.pid); })
      .catch(function (err) { toast("启动失败：" + err.message, "error"); })
      .then(function () { state.busy = false; refresh(); });
  });

  $("stop-btn").addEventListener("click", function () {
    if (!window.confirm("停止机器人？\n\n会先发 SIGTERM 让它打完汇总、落盘后退出；" +
      "已建立的持仓不会自动平掉，重启后会接着管理。")) { return; }
    state.busy = true;
    $("stop-btn").disabled = true;
    api("/api/control", { method: "POST", body: { action: "stop" } })
      .then(function () { toast("已停止"); })
      .catch(function (err) { toast("停止失败：" + err.message, "error"); })
      .then(function () { state.busy = false; refresh(); });
  });

  /* ----------------------------- 一键平仓 ----------------------------- */

  $("flatten-btn").addEventListener("click", function () {
    var params = readForm();
    var running = state.running;
    var msg = running
      ? "一键平仓：把当前所有持仓按市价平掉，机器人继续运行（不会停机）。\n\n" +
        "标的：" + coinOf(params.symbol) + "（" + (params.mode.indexOf("live") >= 0 ? "实盘" : "模拟盘") + "）\n" +
        "平仓后网格还会继续开新仓——要彻底停手请用「停止」。"
      : "机器人没在运行，但状态文件里可能还有残仓。\n\n" +
        "将直接按状态文件调平仓脚本（" + (params.mode.indexOf("live") >= 0 ? "实盘" : "模拟盘") + "）。\n" +
        "确定继续？";
    if (!window.confirm(msg)) { return; }
    state.busy = true;
    $("flatten-btn").disabled = true;
    api("/api/flatten", {
      method: "POST",
      body: { confirm: "FLATTEN", params: params }
    }).then(function (res) {
      toast(res.msg || "平仓指令已发送", "ok");
      if (res.path === "signal") { setTimeout(refresh, 2600); }
    }).catch(function (err) {
      toast("平仓失败：" + err.message, "error");
    }).then(function () {
      state.busy = false;
      $("flatten-btn").disabled = false;
      refresh();
    });
  });

  /* ----------------------------- 回测 ----------------------------- */

  function runBacktest() {
    var params = readForm();
    if (params.mode !== "backtest") { return; }
    var btn = $("bt-btn");
    state.busy = true;
    btn.disabled = true;
    setText("bt-hint", "正在拉取 K 线并回测…（" + params.bt_limit + " 根 " +
      $("f-bttf").value + "）");
    api("/api/backtest", { method: "POST", body: { params: params } })
      .then(function (data) {
        renderBacktest(data);
        toast("回测完成：" + data.bars + " 根 K 线，用时 " + data.elapsed + "s", "ok");
      })
      .catch(function (err) {
        setText("bt-hint", "回测失败：" + err.message);
        toast("回测失败：" + err.message, "error");
      })
      .then(function () {
        state.busy = false;
        btn.disabled = false;
      });
  }

  function renderBacktest(data) {
    setText("bt-hint", data.symbol + " · " + data.timeframe + " · " + data.bars +
      " 根（" + data.from + " → " + data.to + "）· 数据源 " + (data.source || "?") +
      " · 用时 " + data.elapsed + "s");
    setText("bt-summary", "价格 " + fmtNum(data.first_price, 4) + " → " +
      fmtNum(data.last_price, 4) + "（" +
      fmtSigned((data.last_price / data.first_price - 1) * 100, 2) + "%）　结果目录 " + data.dir);
    var body = $("bt-body");
    clearRows(body);
    if (!data.results.length) { emptyRow(body, 8, "没有结果"); return; }
    data.results.forEach(function (r) {
      var tr = document.createElement("tr");
      tr.appendChild(cell(r.direction === "long" ? "做多" : "做空"));
      tr.appendChild(cell(fmtSigned(r.total_pnl, 2), "r " + pnlClass(r.total_pnl)));
      tr.appendChild(cell(fmtSigned(r.return_pct, 2) + "%", "r " + pnlClass(r.return_pct)));
      tr.appendChild(cell(String(r.trades), "r"));
      tr.appendChild(cell(fmtNum(r.win_rate, 1) + "%", "r"));
      tr.appendChild(cell(fmtNum(r.max_drawdown_pct, 2) + "%", "r"));
      tr.appendChild(cell(String(r.peak_levels), "r"));
      tr.appendChild(cell(r.stopped ? ("已停机：" + r.stop_reason) : "未停机", ""));
      body.appendChild(tr);
    });
  }

  $("bt-btn").addEventListener("click", runBacktest);

  /* ------------------------- 格宽 vs 手续费 ------------------------- */

  var FEE_FLOOR = 2;     // 格宽 < 2×单边费率 = 往返成本 > 格宽 = 每格必赔
  var FEE_COMFORT = 3;   // 低于 3× 费率属于偏薄，滑点一吃就没了
  var feeSeq = 0;

  function loadFees() {
    if (!state.csrf) { return Promise.resolve(); }
    var seq = ++feeSeq;
    var ex = $("f-exchange").value || "binance";
    return api("/api/fees?exchange=" + encodeURIComponent(ex)).then(function (data) {
      if (seq !== feeSeq) { return; }
      state.fees = data;
      state.feeError = data.error || "";
    }).catch(function (err) {
      if (seq !== feeSeq) { return; }
      state.fees = null;
      state.feeError = err.message || "接口不可用";
    }).then(function () {
      if (seq !== feeSeq) { return; }
      applyFeeHint();
    });
  }

  function currentFee() {
    if (!state.fees) { return null; }
    var key = $("f-market").value === "spot" ? "spot" : "swap";
    var f = Number(state.fees[key]);
    return isFinite(f) && f > 0 ? f : null;
  }

  function applyFeeHint() {
    var el = $("fee-hint");
    if (!el) { return; }
    var fee = currentFee();
    var gridPct = Number($("f-gridpct").value) / 100;
    var notional = Number($("f-notional").value);
    if (!isFinite(gridPct) || gridPct <= 0 || !isFinite(notional) || notional <= 0) {
      el.className = "fee-line";
      el.textContent = "格宽或单格金额无效";
      state.feeOk = false;
      return;
    }
    if (fee === null) {
      el.className = "fee-line";
      el.textContent = state.feeError
        ? "费率未取到（" + String(state.feeError).slice(0, 60) + "），可换 gate/okx 或等网络恢复；仍可启动，后端会再判一次"
        : "正在取交易所真实费率…";
      state.feeOk = true;
      applyFeeStateUi();
      return;
    }
    var rt = fee * FEE_FLOOR;
    var per = (gridPct - rt) * notional;
    var ratio = gridPct / fee;
    var bad = gridPct + 1e-12 < rt;
    var thin = !bad && ratio < FEE_COMFORT;
    el.className = "fee-line " + (bad ? "bad" : (thin ? "warn" : "ok"));
    el.textContent = "往返 " + (rt * 100).toFixed(3) + "%"
      + " · 每格净 " + (per >= 0 ? "+" : "") + per.toFixed(4) + "U"
      + " · " + ratio.toFixed(1) + "× 费率"
      + (bad ? " · 每格必赔，不能启动"
             : (thin ? " · 偏薄（建议 ≥ " + (fee * FEE_COMFORT * 100).toFixed(2) + "%）" : ""));
    state.feeOk = !bad;
    applyFeeStateUi();
  }

  function applyFeeStateUi() {
    var bt = $("f-mode").value === "backtest";
    if (!bt) { $("start-btn").disabled = state.running || state.busy || !state.feeOk; }
    $("start-btn").title = state.feeOk ? "" : "格宽低于往返手续费，每格成交都是净亏";
  }

  $("f-gridpct").addEventListener("input", applyFeeHint);
  $("f-notional").addEventListener("input", applyFeeHint);
  $("f-market").addEventListener("change", applyFeeHint);
  $("f-exchange").addEventListener("change", loadFees);

  /* ----------------------------- 启动 ----------------------------- */

  refresh()
    .then(function () { startTimer(); loadFees(); })
    .catch(function () { showLogin(); });
})();
