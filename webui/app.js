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
    // 格宽是否覆盖得住手续费。false 时启动按钮禁用——
    // 让「每格必赔」的配置根本点不下去，而不是等子进程拒绝了再解释。
    feeOk: true,
    fees: null,
    feeError: "",
    period: 2000
  };

  var $ = function (id) { return document.getElementById(id); };

  /* ----------------------------- 基础工具 ----------------------------- */

  // 统一的接口调用：所有请求都带 same-origin 凭据，POST 自动带 CSRF 头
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

  function clearRows(tbody) {
    while (tbody.firstChild) { tbody.removeChild(tbody.firstChild); }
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
        refresh();
        startTimer();
        loadFees();
      })
      .catch(function (err) { setText("login-error", err.message); })
      .then(function () { btn.disabled = false; });
  });

  $("logout-btn").addEventListener("click", function () {
    api("/api/logout", { method: "POST", body: {} })
      .catch(function () { /* 会话可能已过期，直接回登录页即可 */ })
      .then(function () { state.csrf = ""; showLogin(); });
  });

  /* ----------------------------- 渲染 ----------------------------- */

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

    // 运行中禁用启动、启用停止；反之亦然
    state.running = !!run.running;
    $("start-btn").disabled = run.running || state.busy || !state.feeOk;
    $("stop-btn").disabled = !run.running || state.busy;
    // 运行中不允许改参数：改了也不会生效，反而让人误以为已应用
    var fields = document.querySelectorAll("#ctl-form input, #ctl-form select");
    for (var i = 0; i < fields.length; i++) { fields[i].disabled = run.running; }
    // 上面这轮会把「现货禁杠杆」「回测模式隐藏按钮」的状态一起覆盖掉，
    // 所以再套一层界面规则，保证它们始终以「市场/模式」为准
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
    setText("price-chg", last ? ("较基准 " + fmtSigned(price.vs_base_pct, 3) + "%") : "—");
    $("price-chg").className = "chg " + pnlClass(price.vs_base_pct);
    setText("base-price", fmtNum(grid.base_price, 4));
    setText("range", grid.count ? (fmtNum(grid.low, 4) + " ~ " + fmtNum(grid.high, 4)) : "—");
    setText("grid-meta", (grid.grid_pct * 100).toFixed(3) + "% / " + grid.count + " 档");
    setText("price-time", price.ts ? new Date(price.ts * 1000).toLocaleTimeString("zh-CN") : "—");
    setText("grid-hint", grid.preview ? "按当前价预览（未运行）" : "实盘档位（启动时价格）");

    if (price.stale && price.error) {
      setText("price-time", "行情异常：" + price.error.slice(0, 60));
    }
  }

  function renderCards(account) {
    setText("k-total", fmtSigned(account.total));
    $("k-total").className = "big num " + pnlClass(account.total);
    setText("k-total-pct", fmtSigned(account.pnl_on_capital) + "% / 最大占用");

    setText("k-realized", fmtSigned(account.realized));
    $("k-realized").className = "num " + pnlClass(account.realized);

    setText("k-unreal", fmtSigned(account.unrealized));
    $("k-unreal").className = "num " + pnlClass(account.unrealized);
    setText("k-cost", "成本 " + fmtNum(account.cost) + " U");

    setText("k-fees", fmtNum(account.fees, 4));
    setText("k-trades", "成交 " + account.trades + " 笔");

    setText("k-levels", account.open_levels + " / " + account.max_levels);
    setText("k-exposure", "敞口 " + fmtNum(account.exposure) + " / " + fmtNum(account.max_exposure) + " U");

    setText("k-ratio", account.open_count
      ? (account.close_ratio * 100).toFixed(0) + "%" : "—");
    setText("k-counts", "开 " + account.open_count + " / 平 " + account.close_count
      + (account.stopped ? " · 已停机" : ""));
  }

  function renderPositions(positions) {
    var body = $("pos-body");
    clearRows(body);
    $("pos-count").textContent = positions.length + " 档";
    if (!positions.length) { emptyRow(body, 4, "暂无持仓"); return; }
    positions.forEach(function (p) {
      var tr = document.createElement("tr");
      tr.appendChild(cell(String(p.level)));
      tr.appendChild(cell(fmtNum(p.entry, 4), "r"));
      tr.appendChild(cell(fmtNum(p.qty, 3), "r"));
      tr.appendChild(cell(fmtSigned(p.unrealized, 2), "r " + pnlClass(p.unrealized)));
      body.appendChild(tr);
    });
  }

  function renderGrid(grid, price) {
    var body = $("grid-body");
    clearRows(body);
    if (!grid.rows.length) { emptyRow(body, 3, "等待行情…"); return; }

    // 「当前价所在档」= 价格最接近的那一档；只在可视范围附近打标，
    // 否则 101 行里高亮一行也没人看得见（配合下面自动滚动）
    var nearest = 0;
    var best = Infinity;
    grid.rows.forEach(function (row, idx) {
      var d = Math.abs(row.price - price);
      if (d < best) { best = d; nearest = idx; }
    });

    var frag = document.createDocumentFragment();
    grid.rows.forEach(function (row, idx) {
      var tr = document.createElement("tr");
      var isNear = idx === nearest;
      // 持仓优先上色（红色更该被看到），但「现价」这个信息不能因此消失，
      // 否则价格正好落在有仓的档上时，用户看不出当前价在哪一格。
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
      } else if (idx === grid.rows.length - 1) {
        var tagTop = document.createElement("span");
        tagTop.className = "tag";
        tagTop.textContent = "上限";
        stTd.appendChild(tagTop);
      }
      tr.appendChild(stTd);
      frag.appendChild(tr);
    });
    body.appendChild(frag);

    // 只在「现价档变化」时滚一次，且只滚表格容器：
    //   scrollIntoView 会连带把整个页面滚下去，用户手指刚滑到别处就被弹回来。
    if (state.lastNearest !== nearest) {
      state.lastNearest = nearest;
      var row = body.children[nearest];
      var box = body.closest(".scroll");   // tbody 的父节点是 table，再往上才是滚动容器
      if (row && box) {
        box.scrollTop = row.offsetTop - box.clientHeight / 2 + row.offsetHeight / 2;
      }
    }
  }

  function renderTrades(trades) {
    var body = $("trade-body");
    clearRows(body);
    if (!trades.length) { emptyRow(body, 6, "暂无成交"); return; }
    trades.forEach(function (t) {
      var tr = document.createElement("tr");
      tr.appendChild(cell((t.ts || "").slice(5)));

      var act = document.createElement("td");
      var tag = document.createElement("span");
      tag.className = "tag " + (t.action === "open" ? "open" : "close");
      tag.textContent = t.action === "open"
        ? (t.direction === "short" ? "开空" : "开多")
        : (t.direction === "short" ? "平空" : "平多");
      act.appendChild(tag);
      tr.appendChild(act);

      // 平仓行要同时看到「买在哪、卖在哪」，只给一个成交价没法判断这格赚亏；
      // 开仓行的开仓价就是成交价，留空更清楚。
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

  function renderLogs(logs) {
    // 日志可能包含任意字符；用 textContent 一次性写入，天然免疫注入
    $("log").textContent = logs.length ? logs.join("\n") : "（暂无日志）";
  }

  function fillForm(profile) {
    // 只在「首次加载」或「未在编辑」时回填，否则每 2 秒刷新会把正在输入的
    // 数字冲掉（用户正在改单格金额，刚敲一半就被覆盖）
    if (state.editing || state.filled) { return; }
    $("f-market").value = profile.market || "swap";
    $("f-coin").value = String(profile.symbol || "SOL/USDT").split(":")[0].split("/")[0];
    $("f-direction").value = profile.direction;
    $("f-exchange").value = profile.exchange || "binance";
    $("f-mode").value = profile.mode;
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
    restoreMultiChoices(profile);
    applyMarketUi();
    applyModeUi();
    applyFeeHint();
    state.filled = true;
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
      if (spot && $("f-direction").value === "short") { $("f-direction").value = "long"; }
    }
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
      ? "回测模式不会启动交易进程，也不会下单；点「运行回测」拉 K 线并跑一遍。"
      : "参数改动会自动保存，启动时生效。测试网实盘用的是假钱，可放心验证下单链路。";
  }

  // 把「币种 + 市场」拼成 ccxt 符号：合约带结算币冒号，现货不带。
  // 用户可能直接输入 "BTC/USDT" 甚至 "BTC/USDT:USDT"，这里统一洗一遍，
  // 否则后端收到五花八门的写法，账本文件名和命令行参数都会跟着乱。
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
      renderRun(data.run, data.mode_label);
      renderPrice(data.price, data.grid);
      renderCards(data.account);
      renderPositions(data.positions);
      renderGrid(data.grid, data.price.last);
      renderTrades(data.trades);
      renderLogs(data.logs);
      fillForm(data.profile);
      renderTp(data.tp, data.account);
      setText("server-time", "服务器时间 " + data.server_time);
      setText("coin-label", coinOf(data.profile.symbol) + " 最新价");
      state.lastProfile = data.profile;
      refreshMulti();
    }).catch(function (err) {
      if (err && err.message) { toast(err.message, "error"); }
    });
  }

  function coinOf(symbol) {
    return String(symbol || "SOL/USDT").split(":")[0].split("/")[0];
  }

  // 分段止盈状态：把「配置」和「已触发的级别」并排显示。
  // 用户最需要知道的是「下一级还有多远」，所以把当前整体浮盈率也带上。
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
      // 标签页在后台时不轮询：省掉无意义的请求，也避免切回来时看到一堆旧数据闪烁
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
    // 运行中不改参数：子进程已经按启动时的参数在跑，此时保存只会让人误以为已生效
    if (state.running) { return; }
    if (saveTimer) { clearTimeout(saveTimer); }
    // 防抖：数字框每敲一个字符就发一次请求既浪费又容易竞态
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

  // 市场/模式切换要立刻改界面（不能等 2 秒轮询后的回填）
  $("f-market").addEventListener("change", applyMarketUi);
  $("f-mode").addEventListener("change", applyModeUi);

  $("start-btn").addEventListener("click", function () {
    // 按钮此时大概率已经是 disabled 的，这里再挡一次：
    // 键盘回车、脚本触发都能绕过 disabled 的视觉状态，兜底交给这里。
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
      if (res.path === "signal") {
        // 信号是异步的：等机器人下一个 tick 处理完再刷新才看得到变化
        setTimeout(refresh, 2600);
      }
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


  /* ----------------------------- 多币种并发 ----------------------------- */

  function checkedValues(containerId) {
    var box = $(containerId);
    if (!box) { return []; }
    return Array.prototype.slice.call(box.querySelectorAll("input[type=checkbox]"))
      .filter(function (el) { return el.checked; })
      .map(function (el) { return el.value; });
  }

  function restoreMultiChoices(profile) {
    // 勾选状态本身存在 profile 里（multi_symbols / multi_markets），
    // 这样换设备打开控制台，看到的还是上次的勾选，不用重新点一遍。
    var coins = String(profile.multi_symbols || "SOL,BTC,ETH,HYPE,BNB").split(",");
    var markets = String(profile.multi_markets || "swap,spot").split(",");
    Array.prototype.forEach.call($("m-coins").querySelectorAll("input"), function (el) {
      el.checked = coins.indexOf(el.value) >= 0;
    });
    Array.prototype.forEach.call($("m-markets").querySelectorAll("input"), function (el) {
      el.checked = markets.indexOf(el.value) >= 0;
    });
    applyMultiUi();
  }

  // 现货不能做空：方向选 short 时把「现货」芯片禁用并取消勾选。
  // 不这样做的话，用户会看到自己勾了现货、实际只起来合约那几路。
  function applyMultiUi() {
    var short = $("f-direction").value === "short";
    var spot = $("m-markets").querySelector('input[value="spot"]');
    if (spot) {
      spot.disabled = short;
      if (short) { spot.checked = false; }
      spot.closest(".chip").title = short ? "现货没有借币通道，不能做空" : "";
    }
  }

  function multiParams() {
    var coins = checkedValues("m-coins");
    var markets = checkedValues("m-markets");
    var params = readForm();
    if (params.direction === "short") {
      markets = markets.filter(function (m) { return m === "swap"; });
    }
    params.multi_symbols = coins.join(",");
    params.multi_markets = markets.join(",");
    // 单实例那套校验要求 market 与 symbol 自洽；多币种面板用第一个市场占位，
    // 真正跑哪些组合由 multi_symbols × multi_markets 决定。
    params.market = markets[0] || "swap";
    params.symbol = buildSymbol(coins[0] || "SOL", params.market);
    return params;
  }

  function refreshMulti() {
    return api("/api/multi").then(function (data) {
      renderMulti(data);
    }).catch(function () {
      // 数据库挂了不该每 2 秒弹一次 toast；只更新指示灯
      var badge = $("multi-db");
      if (badge) {
        badge.className = "badge warn";
        badge.textContent = "MySQL 查询失败";
      }
    });
  }

  var MULTI_STATUS = {
    running: "运行中", starting: "启动中", stopped: "已停止",
    error: "异常", restarting: "重启中",
    // 心跳超过 3 分钟没更新：数据库里那条 "running" 是硬杀留下的残影，
    // 实际进程已经不在交易了。单独一个状态，免的页面谎报「运行中」。
    stale: "心跳超时"
  };

  function renderMulti(data) {
    var mgr = data.manager || {};
    var db = data.db || {};
    var rows = data.instances || [];
    var agg = data.aggregate || {};

    setText("multi-hint", mgr.running
      ? ("运行中 · 管理器 PID " + mgr.pid)
      : "未运行");

    var badge = $("multi-db");
    if (badge) {
      if (db.enabled && !db.error) {
        badge.className = "badge ok";
        badge.textContent = "MySQL " + (db.dsn || "已连接");
      } else if (db.enabled) {
        badge.className = "badge warn";
        badge.textContent = "MySQL 连接失败";
      } else {
        badge.className = "badge warn";
        badge.textContent = "MySQL 未配置";
      }
      badge.title = db.error || "";
    }

    var running = Number(agg.running || 0);
    var total = Number(agg.instances || rows.length || 0);
    setText("multi-summary", total
      ? ("实例 " + total + "（运行 " + running + "）"
        + " · 已实现 " + fmtSigned(agg.realized, 2) + "U"
        + " · 浮盈 " + fmtSigned(agg.unrealized, 2) + "U"
        + " · 合计 " + fmtSigned(agg.net_pnl, 2) + "U"
        + " · 平仓 " + Number(agg.closes || 0) + " 笔")
      : "—");

    var body = $("multi-body");
    clearRows(body);
    if (!rows.length) {
      emptyRow(body, 11, db.enabled
        ? "数据库里还没有实例记录（启动后约 3 秒出现第一行）"
        : "未配置 MySQL：设置 SOLGRID_MYSQL_DSN 后重启控制台，才能看到多实例明细");
      return;
    }

    rows.slice().sort(function (a, b) {
      if (a.base_asset === b.base_asset) { return a.market < b.market ? -1 : 1; }
      return a.base_asset < b.base_asset ? -1 : 1;
    }).forEach(function (r) {
      var tr = document.createElement("tr");
      tr.appendChild(cell(r.base_asset + "/USDT"));

      var mkt = document.createElement("td");
      var tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = r.market === "swap" ? "合约 " + (r.leverage || 1) + "x" : "现货";
      mkt.appendChild(tag);
      tr.appendChild(mkt);

      tr.appendChild(cell(r.direction === "short" ? "做空" : "做多"));
      tr.appendChild(cell(MULTI_STATUS[r.status] || r.status || "—"));
      tr.appendChild(cell(fmtNum(r.price, r.price >= 100 ? 2 : 4), "r"));
      tr.appendChild(cell(Number(r.open_levels || 0) + "/" + Number(r.max_levels || 0), "r"));
      tr.appendChild(cell(fmtSigned(r.realized_pnl, 2), "r " + pnlClass(r.realized_pnl)));
      tr.appendChild(cell(fmtSigned(r.unrealized_pnl, 2), "r " + pnlClass(r.unrealized_pnl)));
      tr.appendChild(cell(fmtSigned(r.net_pnl, 2), "r " + pnlClass(r.net_pnl)));
      tr.appendChild(cell(String(Number(r.close_cnt || 0)), "r"));
      tr.appendChild(cell(String(r.last_heartbeat || "—").slice(11, 19)));
      body.appendChild(tr);
    });
  }

  $("multi-start").addEventListener("click", function () {
    if (!state.feeOk) {
      toast("格宽低于往返手续费，每格成交都是净亏，不能启动", "error");
      return;
    }
    var params = multiParams();
    var coins = params.multi_symbols ? params.multi_symbols.split(",") : [];
    var markets = params.multi_markets ? params.multi_markets.split(",") : [];
    if (!coins.length || !markets.length) {
      toast("至少勾选一个币种和一个市场", "error");
      return;
    }
    var modeText = $("f-mode").selectedOptions[0].textContent;
    var warn = "以「" + modeText + "」启动 " + coins.length + " 币种 × "
      + markets.length + " 市场 = " + (coins.length * markets.length) + " 路实例？\n\n"
      + "币种：" + coins.join(" / ") + "\n"
      + "市场：" + markets.map(function (m) { return m === "swap" ? "合约" : "现货"; }).join(" / ") + "\n"
      + "每路 " + params.notional + "U × 最多 " + params.max_levels + " 档 = 单路最大敞口 "
      + (params.notional * params.max_levels).toFixed(0) + "U\n\n"
      + "每一路都是独立子进程，停止时统一优雅退出。";
    if (!window.confirm(warn)) { return; }

    $("multi-start").disabled = true;
    api("/api/multi/control", { method: "POST", body: { action: "start", params: params } })
      .then(function (res) {
        toast("已拉起 " + res.expected + " 路实例（PID " + res.pid + "）");
      })
      .catch(function (err) { toast("启动失败：" + err.message, "error"); })
      .then(function () { applyFeeHint(); refreshMulti(); });
  });

  $("multi-stop").addEventListener("click", function () {
    if (!window.confirm("停止全部并发实例？\n\n会逐路发 SIGTERM，等各自打完汇总、落盘后退出；" +
      "已有持仓不会自动平掉，下次启动会接着管理。")) { return; }
    $("multi-stop").disabled = true;
    api("/api/multi/control", { method: "POST", body: { action: "stop" } })
      .then(function () { toast("已停止全部实例"); })
      .catch(function (err) { toast("停止失败：" + err.message, "error"); })
      .then(function () { $("multi-stop").disabled = false; refreshMulti(); });
  });

  $("f-direction").addEventListener("change", applyMultiUi);

  // 格宽/单格金额/市场/交易所任何一项变化，都要重算「每格净收益」：
  // 这四项里每一项都会改变结论（现货费率是合约的 4 倍）。
  $("f-gridpct").addEventListener("input", applyFeeHint);
  $("f-notional").addEventListener("input", applyFeeHint);
  $("f-market").addEventListener("change", applyFeeHint);
  $("f-exchange").addEventListener("change", loadFees);

  /* ------------------------- 格宽 vs 手续费 ------------------------- */
  // 这两个常量必须与 common.py 的 FEE_FLOOR_RATIO / FEE_COMFORT_RATIO 一致。
  // 前端只是「提前告诉你会不会被拒绝」，真正的拦截在后端，两边口径一致
  // 才不会出现「页面是绿的、点下去被拒」。

  var FEE_FLOOR = 2;     // 格宽 < 2×单边费率 = 往返成本 > 格宽 = 每格必赔
  var FEE_COMFORT = 3;   // 低于 3× 费率属于偏薄，滑点一吃就没了

  // 请求序号：切换交易所时旧请求可能晚到（币安连不上要等 8 秒超时），
  // 后到的旧结果会把新交易所的费率覆盖掉——表现成「选了 gate 却显示
  // binance 的超时错误」。只认最后一次发起的请求。
  var feeSeq = 0;

  function loadFees() {
    // 登录前不查：此时还没有会话，请求必然 401，只会把
    // 「未登录或会话已过期」写进格宽提示里，看起来像费率功能的故障。
    if (!state.csrf) { return Promise.resolve(); }
    var seq = ++feeSeq;
    var ex = $("f-exchange").value || "binance";
    return api("/api/fees?exchange=" + encodeURIComponent(ex)).then(function (data) {
      if (seq !== feeSeq) { return; }
      state.fees = data;
      state.feeError = data.error || "";
    }).catch(function (err) {
      // 取不到费率不该挡住页面：允许启动，真正的判定交给子进程
      // （它一定拿得到，或明确降级到兜底值）。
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
      // 「取不到」和「正在取」必须分开说：前者要用户换交易所或手填，
      // 后者只需等一秒。混成一句话会让人一直等一个永远不会来的结果。
      el.textContent = state.feeError
        ? "费率未取到（" + String(state.feeError).slice(0, 60) + "），可换 gate/okx 或等网络恢复；仍可启动，后端会再判一次"
        : "正在取交易所真实费率…";
      // 没拿到费率时放行：后端还会判一次，不该因为一次网络抖动卡死页面
      state.feeOk = true;
      applyFeeStateUi();
      return;
    }

    var rt = fee * 2;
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

  // 单独抽出来：render() 每 2 秒会重设一次按钮 disabled，
  // 如果这里直接写 disabled，两边会互相覆盖，按钮会在「可点/不可点」之间闪。
  function applyFeeStateUi() {
    var bt = $("f-mode").value === "backtest";
    if (!bt) {
      $("start-btn").disabled = state.running || state.busy || !state.feeOk;
    }
    var ms = $("multi-start");
    if (ms) { ms.disabled = !state.feeOk; }
    $("start-btn").title = state.feeOk ? "" : "格宽低于往返手续费，每格成交都是净亏";
  }

  /* ----------------------------- 启动 ----------------------------- */


  // 先探一次 /api/state：已登录直接进主界面，没登录就显示登录页。
  // 这样刷新页面不用重新输密码（会话还在）。
  refresh()
    .then(function () { startTimer(); loadFees(); })
    .catch(function () { showLogin(); });
})();
