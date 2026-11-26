/* 冷热站点重放台前端：纯原生 JS，无外部依赖。
   无 JS 时表单 + 服务端渲染同样可以完整逐步执行。 */
(function () {
  "use strict";

  var MAX_SITES = 12;

  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function tokensFromText(text) {
    return (text || "").split(/[,，;；\s、]+/).map(function (s) { return s.trim(); })
      .filter(Boolean);
  }

  /* ---------------- 健康检查 ---------------- */
  var health = document.getElementById("health-badge");
  if (health) {
    fetch(health.dataset.checkUrl || "/health")
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        if (x.ok && x.j.database === "ok") {
          health.textContent = "数据库已连接";
          health.className = "badge badge-ok";
        } else {
          health.textContent = "数据库异常";
          health.className = "badge badge-down";
        }
      })
      .catch(function () {
        health.textContent = "健康检查失败";
        health.className = "badge badge-down";
      });
  }

  /* ---------------- 首页：站点输入 ---------------- */
  var sitesText = document.getElementById("sites-text");
  var siteCount = document.getElementById("site-count");
  if (sitesText && siteCount) {
    var formError = document.getElementById("form-error");
    function refreshCount() {
      var n = tokensFromText(sitesText.value).length;
      siteCount.textContent = n + " / " + MAX_SITES;
      siteCount.classList.toggle("over", n > MAX_SITES);
    }
    sitesText.addEventListener("input", refreshCount);
    refreshCount();

    var presetBtn = document.getElementById("preset-fill");
    if (presetBtn) {
      presetBtn.addEventListener("click", function () {
        sitesText.value = presetBtn.dataset.preset;
        refreshCount();
        sitesText.focus();
      });
    }
    document.getElementById("clear-sites").addEventListener("click", function () {
      sitesText.value = "";
      refreshCount();
      sitesText.focus();
    });
    document.querySelectorAll(".chip-add").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var list = tokensFromText(sitesText.value);
        if (list.length >= MAX_SITES) {
          if (formError) { formError.hidden = false; formError.textContent = "最多只能填写 " + MAX_SITES + " 个站点号"; }
          return;
        }
        list.push(btn.dataset.site);
        sitesText.value = list.join(",");
        refreshCount();
      });
    });

    var createForm = document.getElementById("create-form");
    if (createForm) {
      createForm.addEventListener("submit", function (e) {
        var n = tokensFromText(sitesText.value).length;
        if (n === 0 || n > MAX_SITES) {
          e.preventDefault();
          if (formError) {
            formError.hidden = false;
            formError.textContent = n === 0 ? "请至少填写 1 个站点号" : ("最多只能填写 " + MAX_SITES + " 个站点号，当前 " + n + " 个");
          }
        }
      });
    }
  }

  /* ---------------- 轮次页 ---------------- */
  var board = document.getElementById("board-top");
  if (board) {
    var roundId = board.dataset.roundId;
    var dataEl = document.getElementById("round-data");
    var state = JSON.parse(dataEl.textContent || "{}");
    var stepsEl = document.getElementById("steps");
    var nextBtn = document.getElementById("next-step");
    var autoBtn = document.getElementById("auto-play");
    var progressBar = document.getElementById("progress-bar");
    var executedCount = document.getElementById("executed-count");
    var stepForm = document.getElementById("step-form");
    var autoTimer = null;

    function planKindLabel(k) {
      if (k === "generic") return "通用计划 Generic";
      if (k === "custom") return "自定义计划 Custom";
      return "未知计划类型";
    }

    function groupPanel(g, title, role) {
      if (g.status === "error") {
        return '<section class="plan-panel plan-' + role + '"><h4>' + esc(title) + "</h4>" +
          '<div class="error-reason" role="alert"><b>数据库执行失败' +
          (g.sqlstate ? "（" + esc(g.sqlstate) + "）" : "") +
          "：</b>" + esc(g.error) + "</div></section>";
      }
      return '<section class="plan-panel plan-' + role + '"><h4>' + esc(title) + "</h4>" +
        '<div class="badge-row">' +
        '<span class="inline-label">计划类型</span>' +
        '<span class="badge badge-kind-' + esc(g.plan_kind) + '" data-testid="plan-kind">' + planKindLabel(g.plan_kind) + "</span>" +
        "</div>" +
        '<div class="badge-row">' +
        '<span class="inline-label">扫描方式</span>' +
        '<span class="badge badge-scan" data-testid="scan-type">' + esc(g.scan_type_zh) + " · " + esc(g.scan_type) + "</span>" +
        '<span class="badge badge-node" data-testid="top-node">顶层节点 ' + esc(g.top_node) + "</span>" +
        "</div>" +
        (g.index_name ? '<div class="index-name">使用索引 <code>' + esc(g.index_name) + "</code></div>" : "") +
        '<dl class="metrics">' +
        '<div class="metric"><dt>返回行数</dt><dd class="metric-rows" data-testid="rows">' + esc(g.actual_rows) + "</dd></div>" +
        '<div class="metric metric-highlight"><dt>共享块访问量（命中 + 读取）</dt>' +
        '<dd class="metric-blocks" data-testid="blocks">' + esc(g.shared_blocks) + "</dd></div>" +
        '<div class="metric"><dt>命中 / 读取</dt><dd>' + esc(g.shared_hit) + " / " + esc(g.shared_read) + "</dd></div>" +
        '<div class="metric"><dt>实际执行耗时</dt><dd>' + esc(g.execution_ms) + " ms</dd></div>" +
        "</dl></section>";
    }

    function stepCardHtml(s) {
      var cls = "step-card step-row";
      if (s.status === "error") cls += " step-error";
      if (s.default_more_blocks) cls += " step-more";
      var html = '<article class="' + cls + '" id="step-' + s.step_no +
        '" data-step-no="' + s.step_no + '" data-testid="step-row">' +
        '<header class="step-head"><div class="step-title">' +
        '<span class="step-no">第 ' + s.step_no + " 步</span>" +
        '<span class="site-badge">站点 <b>' + esc(s.site_raw) + "</b></span>" +
        (s.input_valid ? "" : '<span class="tag tag-error">非整数输入</span>') +
        (s.status === "error"
          ? '<span class="tag tag-error">执行失败</span>'
          : '<span class="tag tag-ok">两组均执行成功</span>') +
        "</div>";
      if (s.default_more_blocks) {
        html += '<span class="badge badge-more" data-testid="more-badge">▲ 默认组访问更多共享块（多 ' +
          esc(s.block_difference) + "）</span>";
      }
      html += "</header>";
      if (s.error) {
        html += '<div class="error-reason step-error-reason" role="alert" data-testid="step-error"><b>失败原因：</b>' +
          esc(s.error) + "</div>";
      }
      html += '<div class="compare-grid">' +
        groupPanel(s.default, "默认策略 · replay_default（auto）", "default") +
        groupPanel(s.custom, "强制自定义 · replay_custom（force_custom_plan）", "custom") +
        "</div></article>";
      return html;
    }

    function updateProgress(round) {
      var done = round.executed_count, total = round.total;
      if (executedCount) executedCount.textContent = done;
      if (progressBar) progressBar.style.width = (total ? (done / total * 100) : 0) + "%";
      if (done >= total) {
        if (nextBtn) { nextBtn.disabled = true; nextBtn.textContent = "全部步骤已执行完"; }
        if (autoBtn) autoBtn.disabled = true;
        // 结束后整页刷新，以服务端渲染最终比较结论（含失败不出结论的形态）
        window.setTimeout(function () { window.location.reload(); }, 350);
      } else if (nextBtn) {
        nextBtn.disabled = false;
        nextBtn.dataset.nextStep = round.next_step;
        var nextSite = round.sites[round.next_step - 1];
        nextBtn.textContent = "下一步：执行第 " + round.next_step + " 步（站点 " + nextSite.raw + "）";
      }
    }

    function executeOnce() {
      var stepNo = nextBtn && nextBtn.dataset.nextStep ? parseInt(nextBtn.dataset.nextStep, 10) : null;
      if (nextBtn) nextBtn.disabled = true;
      return fetch("/api/rounds/" + encodeURIComponent(roundId) + "/steps", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(stepNo ? { step_no: stepNo } : {})
      }).then(function (r) {
        if (r.status === 409) { window.location.reload(); throw new Error("conflict"); }
        return r.json();
      }).then(function (j) {
        if (!j.ok) throw new Error(j.error || "step failed");
        // 幂等重放时该步已在页面中，不重复插入
        if (!j.replayed && !document.getElementById("step-" + j.step.step_no)) {
          stepsEl.insertAdjacentHTML("beforeend", stepCardHtml(j.step));
          var node = document.getElementById("step-" + j.step.step_no);
          if (node && node.scrollIntoView) node.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
        updateProgress(j.round);
        return j.round;
      }).catch(function (err) {
        if (nextBtn) nextBtn.disabled = false;
        if (err.message !== "conflict") alert("执行下一步失败：" + err.message);
        throw err;
      });
    }

    if (stepForm && nextBtn) {
      stepForm.addEventListener("submit", function (e) {
        e.preventDefault();
        executeOnce().catch(function () {});
      });
    }

    if (autoBtn) {
      autoBtn.addEventListener("click", function () {
        if (autoTimer) {
          clearTimeout(autoTimer); autoTimer = null;
          autoBtn.textContent = "自动逐步播放";
          if (nextBtn) nextBtn.disabled = false;
          return;
        }
        autoBtn.textContent = "暂停播放";
        function tick() {
          executeOnce().then(function (round) {
            if (round.executed_count < round.total) {
              autoTimer = setTimeout(tick, 700);
            }
          }).catch(function () {
            autoTimer = null;
            autoBtn.textContent = "自动逐步播放";
          });
        }
        tick();
      });
    }

    /* 快照漂移：定时读取最新已提交包裹数 */
    var liveTotal = document.getElementById("live-total");
    var driftText = document.getElementById("drift-text");
    var snapTotal = state.snapshot_total;
    function refreshDrift() {
      fetch("/api/rounds/" + encodeURIComponent(roundId) + "/drift")
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j.ok) return;
          if (liveTotal) liveTotal.textContent = j.live_total;
          if (driftText) {
            var d = j.live_total - snapTotal;
            driftText.innerHTML = d > 0
              ? '<span class="drift-pos">已新增 ' + d + ' 件（快照仍为 ' + snapTotal + '）</span>'
              : "（暂无新增）";
          }
        }).catch(function () {});
    }
    refreshDrift();
    setInterval(refreshDrift, 5000);
  }
})();
