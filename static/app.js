const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const app = {
  sessionId: (crypto.randomUUID && crypto.randomUUID()) || String(Date.now()),
  evidence: [],
  lastData: null,
  tastes: new Set(),
};

const TYPE_LABEL = { restaurant: "门店档案", menu: "菜单价格", review: "评价摘录", policy: "门店规则" };

function esc(text) {
  return String(text).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function toast(message) {
  const el = document.createElement("div");
  el.className = "pill warn";
  el.textContent = message;
  el.style.position = "fixed";
  el.style.right = "24px";
  el.style.bottom = "24px";
  el.style.zIndex = 80;
  el.style.background = "#fdf5e3";
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

/* ---------------- 基础信息 ---------------- */
async function init() {
  try {
    const res = await fetch("/api/bootstrap");
    const data = await res.json();
    renderStatus(data);
    renderSamples(data.samples || []);
    await loadDocs();
    await loadEval();
  } catch (err) {
    console.error(err);
    $("#status").innerHTML = '<span class="pill warn">后端未连接</span>';
  }
  $("#tabs").addEventListener("click", (event) => {
    const btn = event.target.closest(".tab");
    if (!btn) return;
    $$(".tab").forEach((item) => item.classList.toggle("active", item === btn));
    $$(".panel-page").forEach((page) => page.classList.toggle("active", page.id === `page-${btn.dataset.tab}`));
    if (btn.dataset.tab === "admin") loadDocs();
    if (btn.dataset.tab === "eval") loadEval();
  });
}

function renderStatus(data) {
  const kb = data.kb;
  const planner = data.planner;
  const modelPill = planner.configured
    ? `<span class="pill ok">模型 <strong>${esc(planner.model)}</strong></span>`
    : `<span class="pill warn">未配置模型 · 本地规则决策</span>`;
  $("#status").innerHTML = `
    <span class="pill">知识库 <strong>${esc(kb.version)}</strong></span>
    <span class="pill"><strong>${kb.documents}</strong> 文档 / <strong>${kb.chunks}</strong> 片段</span>
    ${modelPill}`;
  const note = $("#plannerNote");
  if (note) note.textContent = planner.hint || "";
}

function renderSamples(samples) {
  $("#samples").innerHTML = samples.map((text) => `<li><button type="button">${esc(text)}</button></li>`).join("");
  $$("#samples button").forEach((btn) => btn.addEventListener("click", () => send(btn.textContent)));
}

/* ---------------- 问答 ---------------- */
function pushMessage(role, html, extra = "") {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  wrap.innerHTML = `<div class="bubble">${html}</div>${extra}`;
  $("#chatLog").appendChild(wrap);
  $("#chatLog").scrollTop = $("#chatLog").scrollHeight;
  return wrap;
}

function answerHtml(text) {
  return String(text).split("\n").map((line) => {
    let cls = "";
    if (line.startsWith("结论｜") || line.startsWith("结论:")) cls = "lead";
    if (line.startsWith("限制｜") || line.startsWith("说明｜")) cls = "sub";
    const html = esc(line).replace(/\[(E\d+)\]/g, (m, id) => `<button class="cite" data-cite="${id}">${id}</button>`);
    return `<div class="${cls}">${html}</div>`;
  }).join("");
}

function cardHtml(card) {
  const citation = (card.citations || []).map((id) => `<button class="cite" data-cite="${id}">${id}</button>`).join("");
  const reasons = (card.reasons || []).slice(0, 2).map((r) => `<li>${esc(r)}</li>`).join("");
  const warnings = (card.warnings || []).map((w) => `<div class="warn">${esc(w)}</div>`).join("");
  return `
    <div class="rcard">
      <div class="rcard-head"><strong>${esc(card.name)}</strong><span>${esc(card.category)} · ${esc(card.district)}</span></div>
      <div class="price">¥${Number(card.avg_price).toFixed(0)} <small>/ 人 · 可坐 ${card.capacity} 人 · ${card.distance_km} 公里</small></div>
      <div class="sub" style="font-size:11.5px;color:#8a8072">${esc(card.open_hour)}—${esc(card.close_hour)} · 评分 ${card.rating ?? "—"} ${citation}</div>
      <ul>${reasons}</ul>
      <div class="tags">${(card.tags || []).slice(0, 4).map((t) => `<span>${esc(t)}</span>`).join("")}</div>
      ${warnings}
    </div>`;
}

async function send(text) {
  if (!text || !text.trim()) return;
  $(".welcome")?.remove();
  pushMessage("user", esc(text.trim()));
  const holder = pushMessage("bot", '<span class="sub">正在检索知识库并规划步骤…</span>');
  const payload = { message: text.trim(), session_id: app.sessionId, planner: "auto" };
  try {
    const res = await fetch("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "请求失败");
    app.lastData = data;
    const cards = (data.cards || []).length ? `<div class="cards">${data.cards.map(cardHtml).join("")}</div>` : "";
    const trace = (data.trace || []).map((t) =>
      `<li>${t.tool} · ${esc(t.summary)} <span class="ms">${t.ms} ms</span></li>`).join("");
    const meta = `<div class="msg-meta">
        <span>${data.planner.mode === "llm" ? "模型决策" : "本地规则决策"}</span>
        <span>${data.elapsed_ms} ms</span>
        <span>${esc(data.kb.version)}</span>
        <span>${data.evidence.length} 条证据</span>
      </div>
      <details class="trace-box"><summary>决策轨迹（${data.trace.length} 步）</summary><ol>${trace}</ol></details>`;
    holder.remove();
    pushMessage("bot", answerHtml(data.answer) + cards, meta);
    app.evidence = data.evidence || [];
    renderEvidence(app.evidence);
    renderTrace(data.trace || []);
    $("#stateSummary").textContent = data.state_summary || "—";
    syncForm(data.state || {});
    $("#evidenceCount").textContent = `${app.evidence.length} 条`;
  } catch (err) {
    holder.remove();
    pushMessage("bot", `<div class="sub">出错了：${esc(err.message)}。请确认后端已启动。</div>`);
  }
}

function syncForm(state) {
  // 手工输入的问题与表单走同一套决策链路：解析出的条件回填表单，避免左右两边对不上。
  if (state.people) $("#fPeople").value = state.people;
  if (state.budget) $("#fBudget").value = Math.round(state.budget);
  if (state.max_km) $("#fDistance").value = String(Math.min(6, Math.max(1, Math.round(state.max_km))));
  if (state.meal) $("#fMeal").value = state.meal;
  app.tastes = new Set(state.tastes || []);
  $$("#tasteChips button").forEach((btn) => btn.classList.toggle("on", app.tastes.has(btn.dataset.taste)));
  $("#fPrivate").checked = Boolean(state.want_private);
}

function renderEvidence(list) {
  if (!list.length) {
    $("#evidenceList").innerHTML = '<p class="empty">本次回答没有引用证据。资料不足时系统会明确说明，而不是编造。</p>';
    return;
  }
  $("#evidenceList").innerHTML = list.map((item) => `
    <div class="ev" data-chunk="${item.chunk_id}">
      <div class="ev-head"><span class="tag">${item.evidence_id}</span>
        <span>${esc(item.type_label || TYPE_LABEL[item.doc_type] || item.doc_type)}</span>
        <span>· ${esc(item.version)}</span></div>
      <div class="ev-title">${esc(item.title)}</div>
      <div class="ev-body">${esc(item.text)}</div>
      <div class="ev-head" style="margin-top:5px"><span>${esc(item.location)}</span><span>· ${esc(item.updated_at || "")}</span></div>
    </div>`).join("");
  $$("#evidenceList .ev").forEach((el) => el.addEventListener("click", () => openEvidence(Number(el.dataset.chunk))));
}

function renderTrace(trace) {
  $("#trace").innerHTML = trace.length
    ? trace.map((t) => `<li>${esc(t.tool)} · ${esc(t.summary)} <span class="ms">${t.ms} ms</span></li>`).join("")
    : '<li class="empty">无工具调用</li>';
}

async function openEvidence(chunkId) {
  const local = app.evidence.find((item) => item.chunk_id === chunkId);
  try {
    const res = await fetch(`/api/evidence?id=${chunkId}`);
    const data = await res.json();
    $("#modalTitle").textContent = data.title || local?.title || "证据原文";
    $("#modalMeta").innerHTML = data.ok
      ? `${esc(data.type_label || TYPE_LABEL[data.doc_type] || "")} · 来源：${esc(data.source)} · 定位：${esc(data.location)} · 版本 ${esc(data.version)} · 更新 ${esc(data.updated_at)}`
      : `<span class="badge off">已失效</span> ${esc(data.message || "")}`;
    $("#modalBody").textContent = data.text || "（无内容）";
    $("#modal").hidden = false;
  } catch (err) {
    toast("证据读取失败");
  }
}

/* ---------------- 资料管理 ---------------- */
async function loadDocs() {
  try {
    const res = await fetch("/api/docs");
    const data = await res.json();
    $("#kbMeta").textContent = `当前 ${data.kb.version} · ${data.kb.documents} 个文档 / ${data.kb.chunks} 个片段 · 最近构建 ${data.kb.built_at || "—"}`;
    const restaurants = data.documents.filter((d) => d.doc_type === "restaurant");
    $("#priceRestaurant").innerHTML = restaurants.map((d) =>
      `<option value="${d.restaurant_id}">${esc(d.title)}</option>`).join("");
    $("#docRows").innerHTML = data.documents.map((doc) => `
      <tr>
        <td>${esc(doc.title)}<div class="mono">${esc(doc.doc_id)}</div></td>
        <td>${esc(TYPE_LABEL[doc.doc_type] || doc.doc_type)}</td>
        <td class="mono">${esc(doc.location)}</td>
        <td>v${doc.version}</td>
        <td>${esc(doc.updated_at || "")}</td>
        <td>${doc.valid ? '<span class="badge ok">有效</span>' : '<span class="badge off">已删除</span>'}</td>
        <td>${doc.valid
          ? `<button class="ghost danger" data-del="${doc.doc_id}">删除</button>`
          : `<button class="ghost" data-restore="${doc.doc_id}">恢复</button>`}</td>
      </tr>`).join("");
    $$("#docRows [data-del]").forEach((btn) => btn.addEventListener("click", () => adminAction("/api/admin/delete", { doc_id: btn.dataset.del })));
    $$("#docRows [data-restore]").forEach((btn) => btn.addEventListener("click", () => adminAction("/api/admin/restore", { doc_id: btn.dataset.restore })));
  } catch (err) {
    toast("资料读取失败");
  }
}

async function adminAction(url, body) {
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || "操作失败");
    toast(`已更新，知识库升至 ${data.kb.version}`);
    await loadDocs();
  } catch (err) {
    toast(err.message);
  }
}

/* ---------------- 验收记录 ---------------- */
async function loadEval() {
  try {
    const res = await fetch("/api/evaluation");
    const data = await res.json();
    if (!data || data.status === "未执行") {
      $("#metrics").innerHTML = '<div class="metric"><span>验收结果</span><strong>未执行</strong><small>运行 tests/test_acceptance.py 后写入</small></div>';
      $("#evalRows").innerHTML = "";
      return;
    }
    const m = data.metrics || {};
    const pct = (v) => (v === null || v === undefined ? "N/A" : `${Math.round(v * 100)}%`);
    $("#metrics").innerHTML = `
      <div class="metric"><span>用例通过率</span><strong>${m.passed}/${m.total}</strong><small>${pct(m.pass_rate)} 硬性用例通过</small></div>
      <div class="metric"><span>检索命中率</span><strong>${pct(m.recall_at_6)}</strong><small>相关证据进入前 6 条</small></div>
      <div class="metric"><span>引用有效率</span><strong>${pct(m.citation_valid)}</strong><small>引用可定位且原文支持结论</small></div>
      <div class="metric"><span>硬条件满足率</span><strong>${pct(m.hard_constraint)}</strong><small>预算/人数/距离/时段</small></div>`;
    $("#evalRows").innerHTML = (data.cases || []).map((c) => `
      <tr>
        <td class="mono">${esc(c.id)}</td>
        <td>${esc(c.title)}</td>
        <td>${esc(c.criteria)}</td>
        <td>${c.result === "PASS" ? '<span class="badge ok">通过</span>'
          : c.result === "FAIL" ? '<span class="badge off">未通过</span>'
          : '<span class="badge warn">未执行</span>'}</td>
        <td>${esc(c.actual || "")}</td>
      </tr>`).join("");
    $("#evalMeta").textContent = `执行时间：${data.ran_at || "—"} · 决策链路：${data.planner || "—"} · 知识库：${data.kb_version || "—"}${data.note ? " · " + data.note : ""}`;
  } catch (err) {
    /* 忽略 */
  }
}

/* ---------------- 交互绑定 ---------------- */
$("#composer").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = $("#message").value.trim();
  $("#message").value = "";
  send(text);
});
$("#message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    $("#composer").requestSubmit();
  }
});
$$("#tasteChips button").forEach((btn) => btn.addEventListener("click", () => {
  const taste = btn.dataset.taste;
  if (app.tastes.has(taste)) { app.tastes.delete(taste); btn.classList.remove("on"); }
  else { app.tastes.add(taste); btn.classList.add("on"); }
}));
$("#formSend").addEventListener("click", () => {
  const people = $("#fPeople").value || 2;
  const budget = $("#fBudget").value || 60;
  const km = $("#fDistance").value;
  const mealText = { breakfast: "早餐", lunch: "中午", dinner: "晚上", nightsnack: "夜宵" }[$("#fMeal").value];
  const tastes = [...app.tastes];
  const parts = [`${people} 人聚餐`, `人均 ${budget}`, `${km} 公里内`, mealText];
  if (tastes.length) parts.push(`想吃${tastes.join("、")}`);
  if ($("#fPrivate").checked) parts.push("要包间");
  send(parts.join("，"));
});
$("#resetBtn").addEventListener("click", async () => {
  await fetch("/api/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ session_id: app.sessionId }) });
  app.sessionId = (crypto.randomUUID && crypto.randomUUID()) || String(Date.now());
  app.evidence = [];
  $("#chatLog").innerHTML = welcomeHtml();
  $("#evidenceList").innerHTML = '<p class="empty">提问后，这里会列出本次回答使用的知识片段、来源与版本。</p>';
  $("#evidenceCount").textContent = "0 条";
  $("#stateSummary").textContent = "尚未开始";
  $("#trace").innerHTML = '<li class="empty">等待提问</li>';
});
$("#priceBtn").addEventListener("click", () => {
  const rid = $("#priceRestaurant").value;
  const price = Number($("#priceValue").value);
  if (!rid || !price) return toast("请选择门店并填写价格");
  adminAction("/api/admin/update", { restaurant_id: rid, fields: { avg_price: price } });
});
$("#rebuildBtn").addEventListener("click", () => adminAction("/api/admin/rebuild", {}));
$("#refreshDocs").addEventListener("click", loadDocs);
$("#refreshEval").addEventListener("click", loadEval);
$("#modalClose").addEventListener("click", () => { $("#modal").hidden = true; });
$("#modal").addEventListener("click", (event) => { if (event.target.id === "modal") $("#modal").hidden = true; });
document.addEventListener("keydown", (event) => { if (event.key === "Escape") $("#modal").hidden = true; });
document.addEventListener("click", (event) => {
  const cite = event.target.closest("[data-cite]");
  if (!cite) return;
  const item = app.evidence.find((e) => e.evidence_id === cite.dataset.cite);
  if (item) openEvidence(item.chunk_id);
});

function welcomeHtml() {
  return `<div class="welcome">
    <h3>先给条件，再给理由</h3>
    <p>把“学生党、聚餐、离学校近”说清楚，我会先做硬条件过滤，再按口味与距离排序，
    最后把每条推荐对应的门店档案、菜单和规则片段列在右侧。资料不足时会直接说明，不会编造门店。</p>
  </div>`;
}

$("#chatLog").innerHTML = welcomeHtml();
init();

/* 演示深链：?demo=chat&q=... 自动提问；?demo=admin / eval 直接切换页签，便于截图与课堂演示 */
(function demoDeepLink() {
  const params = new URLSearchParams(location.search);
  const demo = params.get("demo");
  if (!demo) return;
  const question = params.get("q") || "6 人聚餐，人均 60，3 公里内，晚上去";
  setTimeout(async () => {
    if (demo === "admin" || demo === "eval") {
      $(`.tab[data-tab="${demo}"]`)?.click();
      return;
    }
    await send(question);
    if (demo === "evidence" && app.evidence.length) {
      setTimeout(() => openEvidence(app.evidence[0].chunk_id), 400);
    }
  }, 500);
})();