/* 妈妈专属记忆（astrbot_plugin_mama_memory）- 管理页面（无构建、原生 JS） */
(() => {
  "use strict";

  const API_PREFIX = "page/";

  // AstrBot 4.29.3 由 process_plugin_page_html() 把 bridge-sdk.js 注入到 </body> 之前，
  // 本脚本先于它执行，加载时 window.AstrBotPluginView 尚不存在。因此不能在加载时取一次，
  // 必须在每次请求时重新获取，并容忍极短的注入延迟。
  function getBridge() {
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  function usableBridge(value) {
    return value && typeof value.apiGet === "function" && typeof value.apiPost === "function"
      ? value
      : null;
  }

  async function waitBridge(timeoutMs = 2000) {
    let found = usableBridge(getBridge());
    const deadline = Date.now() + timeoutMs;
    while (!found && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
      found = usableBridge(getBridge());
    }
    return found;
  }

  const state = {
    page: "overview",
    labels: {},
    docs: [],
    currentDoc: null,
    scripts: [],
    currentScript: null,
    memPage: 0,
    memSize: 20,
    memTotal: 0,
    memSelected: new Set(),
    currentMemory: null,
    knFilter: "unknown",
    logType: "retrieval",
    settings: null,
    defaults: null,
    settingIndex: null,
    importFile: null,
    updateFile: null,
    writeTenants: [],
    writeTenant: "",
  };

  // v1.0.0：单机简化版，未配置正式平台 ID 时自动回退为 local，不再阻塞后台写入。
  function withTenant(payload) {
    const tenant = state.writeTenant || (state.writeTenants && state.writeTenants[0]) || "local";
    return { ...(payload || {}), tenant_key: tenant };
  }

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function esc(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtTime(value) {
    if (!value) return "-";
    const text = String(value).replace("T", " ").replace("+08:00", "");
    return text.slice(0, 16);
  }

  function fmtBytes(size) {
    const n = Number(size || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(2)} MB`;
  }

  function icon(name, cls = "") {
    return `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
  }

  function setBusy(btn, busy) {
    if (!btn) return;
    if (busy) {
      if (!btn.dataset.idleHtml) btn.dataset.idleHtml = btn.innerHTML;
      btn.disabled = true;
      btn.classList.add("is-loading");
      if (!btn.querySelector(".spinner")) {
        btn.insertAdjacentHTML("afterbegin", '<span class="spinner" aria-hidden="true"></span>');
      }
    } else {
      btn.disabled = false;
      btn.classList.remove("is-loading");
      if (btn.dataset.idleHtml) {
        btn.innerHTML = btn.dataset.idleHtml;
        delete btn.dataset.idleHtml;
      } else {
        btn.querySelector(".spinner")?.remove();
      }
    }
  }

  function toast(message, kind = "success") {
    if (kind === true) kind = "error";
    else if (kind === false || !kind) kind = "success";
    const el = $("#toast");
    const icons = { success: "check", error: "error", err: "error", warn: "warn", info: "info" };
    el.innerHTML = `${icon(icons[kind] || "info", "toast-icon")}<span class="toast-msg"></span>`;
    const msgEl = el.querySelector(".toast-msg");
    if (msgEl) msgEl.textContent = message;
    el.classList.toggle("error", kind === "error" || kind === "err");
    el.classList.add("show");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  // ---------------- 页内确认/提示弹窗 ----------------
  // AstrBot 插件页面运行在 sandbox iframe 中，未开启 allow-modals，原生
  // window.confirm / alert / prompt 会被浏览器静默忽略（控制台
  // "Ignored call to 'confirm()'. The document is sandboxed..."）。
  // v0.3.2 起所有交互统一走页面内 DOM 弹窗，绝不修改 iframe sandbox 权限。
  const dialogState = { resolve: null, previousFocus: null };

  function ensureDialog() {
    let root = $("#szw-dialog");
    if (root) return root;
    root = document.createElement("div");
    root.id = "szw-dialog";
    root.className = "modal-mask hidden";
    root.setAttribute("role", "dialog");
    root.setAttribute("aria-modal", "true");
    root.setAttribute("aria-labelledby", "szw-dialog-title");
    root.setAttribute("aria-hidden", "true");
    root.innerHTML = '<div class="modal-panel" role="document">' +
      '<div class="modal-head"><div class="modal-icon" id="szw-dialog-icon">' + icon("info") + '</div>' +
      '<h3 id="szw-dialog-title" class="modal-title"></h3></div>' +
      '<div id="szw-dialog-body" class="modal-body"></div>' +
      '<label class="field modal-input-field hidden" id="szw-dialog-input-field">' +
      '<span id="szw-dialog-input-label">输入</span>' +
      '<input id="szw-dialog-input" class="input" />' +
      '</label>' +
      '<div class="modal-actions">' +
      '<button type="button" class="btn ghost" id="szw-dialog-cancel">取消</button>' +
      '<button type="button" class="btn primary" id="szw-dialog-ok">确定</button>' +
      '</div></div>';
    document.body.appendChild(root);
    root.addEventListener("click", (ev) => {
      if (ev.target === root) closeDialog(null);
    });
    $("#szw-dialog-cancel", root).addEventListener("click", () => closeDialog(null));
    $("#szw-dialog-ok", root).addEventListener("click", () => {
      const field = $("#szw-dialog-input-field", root);
      closeDialog(field.classList.contains("hidden") ? true : $("#szw-dialog-input", root).value);
    });
    document.addEventListener("keydown", (ev) => {
      if (root.classList.contains("hidden")) return;
      if (ev.key === "Escape") {
        ev.preventDefault();
        closeDialog(null);
      } else if (ev.key === "Enter" && ev.target && ev.target.id !== "szw-dialog-input") {
        ev.preventDefault();
        $("#szw-dialog-ok", root).click();
      }
    });
    return root;
  }

  function closeDialog(result) {
    const root = $("#szw-dialog");
    if (!root || root.classList.contains("hidden")) return;
    root.classList.add("hidden");
    root.setAttribute("aria-hidden", "true");
    document.body.classList.remove("modal-open");
    const resolve = dialogState.resolve;
    dialogState.resolve = null;
    const prev = dialogState.previousFocus;
    dialogState.previousFocus = null;
    if (prev && typeof prev.focus === "function") {
      try { prev.focus(); } catch { /* 元素可能已被重新渲染 */ }
    }
    if (resolve) resolve(result);
  }

  function openDialog(options = {}) {
    const {
      title = "请确认",
      message = "",
      confirmText = "确定",
      cancelText = "取消",
      danger = false,
      input = null,
      inputLabel = "输入内容",
    } = options;
    return new Promise((resolve) => {
      const root = ensureDialog();
      if (dialogState.resolve) closeDialog(null);
      dialogState.resolve = resolve;
      dialogState.previousFocus = document.activeElement;
      $("#szw-dialog-title", root).textContent = title;
      // 使用 textContent 渲染，禁止把后端文本当 HTML 注入。
      $("#szw-dialog-body", root).textContent = message;
      const ok = $("#szw-dialog-ok", root);
      const cancel = $("#szw-dialog-cancel", root);
      ok.textContent = confirmText;
      cancel.textContent = cancelText;
      ok.classList.toggle("danger", Boolean(danger));
      ok.classList.toggle("primary", !danger);
      const modalIcon = $("#szw-dialog-icon", root);
      if (modalIcon) {
        modalIcon.classList.toggle("danger", Boolean(danger));
        modalIcon.innerHTML = icon(danger ? "warn" : "info");
      }
      const field = $("#szw-dialog-input-field", root);
      const inputEl = $("#szw-dialog-input", root);
      if (input === null || input === undefined) {
        field.classList.add("hidden");
        inputEl.value = "";
      } else {
        field.classList.remove("hidden");
        $("#szw-dialog-input-label", root).textContent = inputLabel;
        inputEl.value = String(input);
      }
      root.classList.remove("hidden");
      root.setAttribute("aria-hidden", "false");
      document.body.classList.add("modal-open");
      setTimeout(() => {
        if (field.classList.contains("hidden")) ok.focus();
        else { inputEl.focus(); inputEl.select(); }
      }, 0);
    });
  }

  // 返回 true=确认 / false=取消（与原生 confirm 语义一致）。
  function confirmDialog(message, options = {}) {
    return openDialog({ title: "请确认", ...options, message }).then((value) => value === true);
  }

  // 只有一个「知道了」按钮的提示弹窗。
  function alertDialog(message, options = {}) {
    return openDialog({ title: "提示", confirmText: "知道了", ...options, message }).then(() => undefined);
  }

  // 返回 string=确认 / null=取消（与原生 prompt 语义一致）。
  function promptDialog(message, defaultValue = "", options = {}) {
    return openDialog({
      title: "请输入",
      confirmText: "确定",
      ...options,
      message,
      input: defaultValue === null || defaultValue === undefined ? "" : defaultValue,
    }).then((value) => (value === true || value === null ? null : value));
  }

  async function api(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const params = options.params || {};
    const body = options.body || null;
    const bridge = await waitBridge();
    if (!bridge) {
      throw new Error("请在 AstrBot 管理面板中打开本页面（未检测到插件 Bridge）");
    }
    // Bridge 初始化完成前，parent 侧的 api:get / api:post 处理器可能尚未就绪，
    // 任何请求前必须先等待 ready()。ready() 返回已 resolve 的 Promise 时开销可忽略。
    await bridge.ready();
    let raw;
    try {
      raw = method === "GET"
        ? await bridge.apiGet(API_PREFIX + path, params)
        : await bridge.apiPost(API_PREFIX + path, body || {});
    } catch (err) {
      // Bridge 已把后端 {status:"error"} 与 HTTP/网络错误转成异常，这里透传文案。
      throw new Error((err && err.message) || "请求失败");
    }
    // apiGet/apiPost 成功时 resolve 的是已解析的业务数据（信封 {status:"ok",data} 的 data），
    // 不是原生 Response。仅当后端信封缺少 data 字段时才会回传完整信封，此处做兼容处理。
    if (raw && raw.status === "ok" && Object.prototype.hasOwnProperty.call(raw, "data")) {
      return raw.data;
    }
    if (raw && raw.status === "error" && typeof raw.message === "string" && Object.prototype.hasOwnProperty.call(raw, "data")) {
      // 信封错误兜底（正常情况下 Bridge 已经抛错，不会走到这里）。
      throw new Error(raw.message || "请求失败");
    }
    return raw || {};
  }

  const PAGE_META = {
    overview: ["总览", "专属人格、设定与长期生活记忆。"],
    persona: ["人格设定", "核心人格每轮强制注入；导入设定保留原文。"],
    scripts: ["正式剧本", "Memory 正式管理的剧本：稳定 script_id、原始底稿与剧情规则、版本与发布。"],
    memories: ["记忆库", "查看、筛选、修改、删除与撤销记忆。"],
    knowledge: ["知情权限", "客观事实与角色已知分开；检索命中不等于角色知情。"],
    retrieval: ["检索与注入", "测试语义检索，查看每轮最终注入内容。"],
    settings: ["设置与备份", "运行参数、完整备份与恢复。"],
  };

  // v0.3.1：策略来源与升级收紧提示
  const POLICY_SOURCE_LABELS = {
    explicit: "显式授权",
    auto_anchor: "自动（内置锚点）",
    auto_imported: "自动（导入档案）",
    fixed_inject: "固定注入（内置）",
  };

  function renderPolicyBanner(data) {
    const box = $("#policy-banner");
    if (!box) return;
    const changed = (data && data.policy_changed_docs) || [];
    if (!changed.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = `<div class="card" style="border-color:#e6b34d;margin-bottom:12px">
      <b>v0.3.1 升级提醒：以下导入档案的默认策略已收紧</b>
      <p class="muted tiny">升级后，一切用户导入档案的 auto 策略一律解析为「需授权（默认不注入内容）」；显式授权不受影响。请逐份确认后显式授权：</p>
      ${changed.map((d) => `<div class="row between" style="margin-top:6px"><span>${esc(d.title)}（${esc((state.labels.doc_kind || {})[d.kind] || d.kind)}）：解析结果 ${esc(d.old_resolved)} → ${esc(d.new_resolved)}</span><button class="btn small" data-grant-known="${esc(d.id)}">显式授权为已知</button></div>`).join("")}
    </div>`;
    $$("#policy-banner [data-grant-known]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        try {
          await api("settings/doc", { method: "POST", body: { doc_id: btn.dataset.grantKnown, knowledge_policy: "known" } });
          toast("已显式授权为已知（已写入授权日志）");
          await loadSettingIndex();
        } catch (err) {
          toast(err.message || String(err), true);
        }
      })
    );
  }

  async function fixEventPoolKind(docId) {
    const confirmed = await confirmDialog(
      "把该档案类型修正为「开放事件池」？将重建该文档的事件状态机；失败会自动回滚并提示。",
      { title: "修正档案类型", confirmText: "修正类型" }
    );
    if (!confirmed) return false;
    // 后端失败时 Bridge 会抛错（含回滚结果），由调用方 toast 展示。
    await api("settings/doc", { method: "POST", body: { doc_id: docId, kind: "event_pool" } });
    toast("已修正为开放事件池，事件状态机已重建");
    return true;
  }

  function showPage(name) {
    state.page = name;
    $$(".nav-item").forEach((el) => el.classList.toggle("active", el.dataset.page === name));
    $$(".panel").forEach((el) => el.classList.toggle("active", el.id === `panel-${name}`));
    const meta = PAGE_META[name] || ["", ""];
    $("#page-title").textContent = meta[0];
    $("#page-desc").textContent = meta[1];
    loadPage(name).catch((err) => toast(err.message || String(err), true));
  }

  async function loadPage(name) {
    if (name === "overview") return loadOverview();
    if (name === "persona") return Promise.all([loadScripts(), loadPersona()]);
    if (name === "memories") return ensureScriptsLoaded().then(() => loadMemories(true));
    if (name === "knowledge") return loadKnowledge();
    if (name === "retrieval") return loadRetrieval();
    if (name === "settings") return loadSettings();
  }

  // ---------------- 总览 ----------------
  async function loadOverview() {
    const data = await api("overview");
    state.labels = data.labels || state.labels;
    state.writeTenants = data.write_tenants || [];
    state.writeTenant = state.writeTenants[0] || "";
    fillSelects();
    const stats = data.stats || {};
    const em = data.embedding || {};
    const docs = data.documents || {};
    const setstats = (data.setting_index || {}).stats || {};

    $("#overview-cards").innerHTML = [
      statCard("有效记忆", stats.active ?? 0, `总计 ${stats.total ?? 0} 条`),
      statCard("待确认", stats.pending_review ?? 0, "观察 / 推测 / 未确认"),
      statCard("角色未知", stats.unknown ?? 0, "客观事实，不会直接注入"),
      statCard("核心人格", docs.core_chars ?? 0, "字（原文完整保存）"),
      statCard("已建向量", stats.embedded ?? 0, "条记忆"),
      statCard(
        "设定片段",
        setstats.chunks ?? 0,
        `文档 ${setstats.documents ?? 0} / 已索引 ${setstats.indexed_documents ?? 0}`
      ),
      statCard("设定向量", setstats.vectors ?? 0, `维度 ${setstats.vector_dim ?? 1024}`),
      statCard("提取队列", data.queue ?? 0, "等待处理"),
    ].join("");

    const pill = $("#conn-pill");
    pill.className = `pill ${em.ok ? "ok" : "bad"}`;
    pill.textContent = em.ok ? `BGE-M3 正常 · ${em.dim || 1024} 维` : "BGE-M3 不可用";

    $("#data-dir").textContent = data.data_dir || "";
    $("#data-dir").classList.add("mono-wrap");

    $("#embedding-box").innerHTML = kv([
      ["状态", em.ok ? "连接正常" : "不可用"],
      ["地址", em.url || "-"],
      ["模型", em.model || "bge-m3"],
      ["维度", `${em.dim ?? "-"} / 期望 ${em.expected_dim ?? 1024}`],
      ["耗时", em.latency_ms != null ? `${em.latency_ms} ms` : "-"],
      ["说明", em.message || "-"],
    ]);

    const latest = data.latest_retrieval;
    $("#latest-box").innerHTML = latest
      ? kv([
          ["时间", fmtTime(latest.created_at)],
          ["状态", latest.status || "-"],
          ["查询", latest.query || "-"],
          ["选中", `${(latest.selected || []).length} 条`],
          ["耗时", latest.latency_ms != null ? `${latest.latency_ms} ms` : "-"],
        ])
      : `<p class="muted">还没有检索记录。发一条 QQ 消息或使用「检索与注入」测试。</p>`;

    try {
      const sessions = await api("sessions/list");
      const list = sessions.items || [];
      const withProgress = list.find((s) => s.progress_json) || list[0] || null;
      renderProgress(withProgress ? withProgress.progress_json : null);
      const cap = $("#ov-progress-umo");
      if (cap) cap.textContent = withProgress && withProgress.umo ? `会话：${withProgress.umo}` : "";
    } catch (e) {
      renderProgress(null);
    }
  }

  function statCard(label, value, hint) {
    return `<div class="stat"><div class="stat-label">${esc(label)}</div><div class="stat-value">${esc(value)}</div><div class="stat-hint">${esc(hint)}</div></div>`;
  }

  function kv(pairs) {
    return `<div class="kv">${pairs
      .map(([k, v]) => `<div class="k">${esc(k)}</div><div>${esc(v)}</div>`)
      .join("")}</div>`;
  }

  // ---------------- 人格设定 ----------------
  async function loadPersona() {
    const data = await api("persona/list");
    state.docs = data.items || [];
    try {
      state.settingIndex = await api("settings/index");
    } catch (err) {
      state.settingIndex = null;
    }
    renderDocList();
    if (!state.currentDoc && state.docs.length) {
      selectDoc(state.docs.find((d) => d.id === "core_persona")?.id || state.docs[0].id);
    } else if (state.currentDoc) {
      renderDocIndexPanel(state.currentDoc);
    }
  }

  function docIndexInfo(docId) {
    return (state.settingIndex?.documents || []).find((d) => d.id === docId) || null;
  }

  // v0.4.1：四份内置文档属于固定注入层，不建立向量索引，也不参与设定检索。
  // 状态以后端返回的 mode="fixed_inject" 为准；仅在索引状态整体不可用时
  // 退回按内置 id 判断，避免把“接口不可用”误显示成“未索引”。
  const FIXED_INJECT_IDS = ["core_persona", "worldview", "relations", "format_rules"];
  const FIXED_INJECT_LABEL = "固定注入・每轮生效（不参与向量索引）";
  const FIXED_INJECT_NOTE =
    "此文档由固定注入层直接提供，不需要建立向量索引，也不参与设定检索。";

  function isFixedInjectDoc(doc, idx) {
    if (idx && idx.mode) return idx.mode === "fixed_inject";
    return FIXED_INJECT_IDS.includes(doc.id);
  }

  function renderDocList() {
    $("#doc-list").innerHTML = state.docs
      .map((doc) => {
        const idx = docIndexInfo(doc.id);
        const fixed = isFixedInjectDoc(doc, idx);
        const indexText = fixed
          ? FIXED_INJECT_LABEL
          : idx
            ? `索引 ${idx.chunk_count || 0} 片段 / ${idx.vector_count || 0} 向量`
            : "未索引";
        return `<button class="doc-item ${state.currentDoc?.id === doc.id ? "active" : ""}" data-id="${esc(doc.id)}">
          <div class="di-title">${esc(doc.title)}</div>
          <div class="di-meta"><span>${esc(doc.kind_label || doc.kind)}</span><span>${doc.char_count || 0} 字</span><span>${doc.is_active ? "启用" : "停用"}</span></div>
          <div class="di-meta"><span>${esc(indexText)}</span></div>
        </button>`;
      })
      .join("");
    $$("#doc-list .doc-item").forEach((el) =>
      el.addEventListener("click", () => selectDoc(el.dataset.id))
    );
  }

  async function selectDoc(id) {
    const doc = await api("persona/get", { params: { id } });
    if (state.updateFile && state.updateFile.docId !== doc.id) {
      // 切换文档后，已暂存的更新预览不再适用，必须清掉避免误更新。
      clearStagedUpdate();
    }
    state.currentDoc = doc;
    $("#doc-title").value = doc.title || "";
    $("#doc-kind").value = doc.kind || "setting";
    $("#doc-content").value = doc.content || "";
    $("#doc-meta").textContent = `${doc.kind_label || doc.kind} · ${(doc.content || "").length} 字 · ${doc.is_active ? "启用" : "停用"} · 更新 ${fmtTime(doc.updated_at)}`;
    $("#version-box").classList.add("hidden");
    renderDocList();
    renderDocIndexPanel(doc);
    renderDiaryNotesPanel(doc);
  }


  function _extractDiaryStamps(content) {
    const stamps = [];
    const seen = new Set();
    const lines = String(content || "").split(/\r?\n/);
    for (const line of lines) {
      const m = line.match(/^###\s+(.+?)\s*$/);
      if (m && m[1] && !seen.has(m[1])) {
        seen.add(m[1]);
        stamps.push(m[1]);
      }
    }
    return stamps;
  }

  async function renderDiaryNotesPanel(doc) {
    const box = $("#diary-notes-box");
    const list = $("#diary-notes-list");
    const stampSel = $("#diary-note-stamp");
    if (!box || !list || !stampSel) return;
    const isDiary = doc && (doc.kind === "diary" || String(doc.id || "").startsWith("diary_"));
    if (!isDiary) {
      box.classList.add("hidden");
      list.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    const stamps = _extractDiaryStamps(doc.content || "");
    stampSel.innerHTML =
      `<option value="">整篇批注</option>` +
      stamps.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
    try {
      const data = await api("diary/notes", { params: { doc_id: doc.id } });
      renderDiaryNotesItems(doc.id, data.notes || []);
    } catch (e) {
      list.innerHTML = `<div class="muted tiny">加载批注失败：${esc(e.message)}</div>`;
    }
  }

  function renderDiaryNotesItems(docId, notes) {
    const list = $("#diary-notes-list");
    if (!list) return;
    if (!notes.length) {
      list.innerHTML = `<div class="muted tiny" style="padding:6px 0">还没有页边批注，读到戳心的一句可以随手记下来。</div>`;
      return;
    }
    list.innerHTML = notes
      .slice()
      .reverse()
      .map(
        (n) => `<div class="diary-note-item">
          <div class="diary-note-meta">
            <span class="diary-note-tag">${esc(n.entry_stamp || "整篇")}</span>
            <span class="muted tiny">${esc(n.author || "伽伽")} · ${esc(n.created_at || "")}</span>
            <span class="grow"></span>
            <button class="btn ghost small btn-diary-note-del" data-doc="${esc(docId)}" data-id="${esc(n.id)}">删</button>
          </div>
          <div class="diary-note-text">${esc(n.text || "")}</div>
        </div>`
      )
      .join("");
    list.querySelectorAll(".btn-diary-note-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const data = await api("diary/notes/delete", {
            method: "POST",
            body: { doc_id: btn.dataset.doc, note_id: btn.dataset.id },
          });
          renderDiaryNotesItems(btn.dataset.doc, data.notes || []);
          toast("已删除批注");
        } catch (e) {
          toast("删除失败：" + e.message, true);
        }
      });
    });
  }

  function renderDocIndexPanel(doc) {
    const box = $("#doc-index");
    if (!box) return;
    if (!doc) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const idx = docIndexInfo(doc.id);
    if (isFixedInjectDoc(doc, idx)) {
      box.classList.remove("hidden");
      box.innerHTML = `
        <div class="row between">
          <b>固定注入</b>
          <span class="muted tiny">每轮生效 · ${(doc.content || "").length} 字</span>
        </div>
        <p class="muted tiny" style="margin-top:6px">${FIXED_INJECT_NOTE}</p>`;
      return;
    }
    if (!idx) {
      box.classList.remove("hidden");
      box.innerHTML = `<div class="muted tiny">设定索引状态未知（索引服务未初始化或不可用）。</div>`;
      return;
    }
    const labels = state.labels || {};
    const policyLabels = labels.doc_policy || { auto: "自动（按类型）", known: "框架已知", gated: "需授权" };
    const statusLabels = { indexed: "已索引", partial: "部分向量（关键词降级）", failed: "索引失败", pending: "待索引", fixed_inject: "固定注入" };
    const source = idx.policy_source || (idx.knowledge_policy !== "auto" ? "explicit" : "auto_imported");
    const bd = idx.chunk_breakdown || {};
    const autoUnlocked = idx.auto_unlocked || 0;
    const knownCount = bd.known || 0;
    const waitingCount = (bd.gated || 0) + (bd.inherit || 0) + (bd.cues || 0);
    const breakdownText = `框架已知 ${knownCount}（自动解锁 ${autoUnlocked}）/ 需授权 ${waitingCount}`;
    const tightened = (state.settingIndex?.policy_changed_docs || []).some((x) => x.id === doc.id);
    box.classList.remove("hidden");
    box.innerHTML = `
      <div class="row between">
        <b>设定索引</b>
        <span class="muted tiny">${esc(statusLabels[idx.status] || idx.status)} · ${idx.chunk_count || 0} 片段 · ${idx.vector_count || 0} 向量 · 最近 ${fmtTime(idx.indexed_at)}</span>
      </div>
      ${idx.error ? `<div class="muted tiny">${esc(idx.error)}</div>` : ""}
      <div class="row wrap" style="margin-top:8px">
        <label class="field"><span>知情策略</span>
          <select id="doc-policy" class="input select">
            ${["auto", "known", "gated"].map((k) => `<option value="${k}" ${idx.knowledge_policy === k ? "selected" : ""}>${esc(policyLabels[k] || k)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>参与索引</span>
          <select id="doc-index-enabled" class="input select">
            <option value="1" ${idx.index_enabled ? "selected" : ""}>开启</option>
            <option value="0" ${idx.index_enabled ? "" : "selected"}>关闭</option>
          </select>
        </label>
        <label class="field"><span>参与检索</span>
          <select id="doc-retrieval-enabled" class="input select">
            <option value="1" ${idx.retrieval_enabled ? "selected" : ""}>开启</option>
            <option value="0" ${idx.retrieval_enabled ? "" : "selected"}>关闭</option>
          </select>
        </label>
        <button class="btn small" id="btn-doc-index-save">保存索引设置</button>
        <button class="btn ghost small" id="btn-doc-reindex">重建本篇索引</button>
        <button class="btn ghost small" id="btn-doc-grant">整篇设为已知</button>
      </div>
      <div class="row wrap" style="margin-top:6px">
        <span class="pill-tag">策略来源：${esc(POLICY_SOURCE_LABELS[source] || source || "-")}</span>
        ${knownCount === 0 ? `<span class="pill-tag unknown">需授权：暂不注入，等剧情提到后自动解锁</span>` : `<span class="pill-tag">已授权 ${knownCount} 段，其中自动解锁 ${autoUnlocked} 段</span>`}
        <span class="muted tiny">片段状态分布：${esc(breakdownText)}</span>
      </div>
      ${idx.event_pool_misconfigured ? `<div class="row wrap" style="margin-top:6px"><span class="pill-tag unknown">事件状态机未生效：类型应为开放事件池</span><button class="btn small" id="btn-fix-event-pool">一键修正为开放事件池</button></div>` : ""}
      ${tightened ? `<p class="muted tiny" style="color:#e6b34d">v0.3.1 升级后该档案默认策略已收紧（auto → gated），未授权的内容不再注入；请确认后授权，或等剧情提到时自动解锁。</p>` : ""}
      <p class="muted tiny">知情状态只有两种：框架已知 = 立即可注入；需授权 = 暂不注入，剧情结束后由系统逐片段匹配自动解锁（不要求事件真的发生，只要剧情里提到）。修改本项策略不会收回已授权的片段；要立即整体启用请用「整篇设为已知」。编辑档案正文后，新写入的段落重新回到需授权，需要等下一次剧情提及。</p>`;
    $("#btn-doc-index-save")?.addEventListener("click", () => saveDocIndexSettings().catch((e) => toast(e.message, true)));
    $("#btn-doc-reindex")?.addEventListener("click", () => reindexCurrentDoc().catch((e) => toast(e.message, true)));
    $("#btn-doc-grant")?.addEventListener("click", () => grantCurrentDocKnown().catch((e) => toast(e.message, true)));
    $("#btn-fix-event-pool")?.addEventListener("click", async () => {
      try {
        const done = await fixEventPoolKind(doc.id);
        if (done) {
          await refreshSettingIndexPanel();
          await selectDoc(doc.id);
        }
      } catch (e) {
        toast(e.message || String(e), true);
        await refreshSettingIndexPanel().catch(() => {});
      }
    });
  }

  async function refreshSettingIndexPanel() {
    state.settingIndex = await api("settings/index");
    renderDocList();
    if (state.currentDoc) renderDocIndexPanel(state.currentDoc);
  }

  async function saveDocIndexSettings() {
    if (!state.currentDoc) return;
    await api("settings/doc", {
      method: "POST",
      body: {
        doc_id: state.currentDoc.id,
        knowledge_policy: $("#doc-policy").value,
        index_enabled: Number($("#doc-index-enabled").value),
        retrieval_enabled: Number($("#doc-retrieval-enabled").value),
      },
    });
    toast("索引设置已保存");
    await refreshSettingIndexPanel();
  }

  async function reindexCurrentDoc() {
    if (!state.currentDoc) return;
    const data = await api("settings/index_rebuild", {
      method: "POST",
      body: { doc_id: state.currentDoc.id },
    });
    const report = data.report || {};
    toast(`重建完成：片段 ${report.chunks ?? 0} / 向量 ${report.vectors ?? 0}，失败 ${report.failed ?? 0}`);
    await refreshSettingIndexPanel();
  }

  async function grantCurrentDocKnown() {
    if (!state.currentDoc) return;
    const confirmed = await confirmDialog(
      "把这篇档案全部设为「框架已知」？这会让其内容可以立即注入提示词，也会覆盖尚未解锁的片段。",
      { title: "整篇设为已知", confirmText: "确认授权" }
    );
    if (!confirmed) return;
    const data = await api("settings/grant", {
      method: "POST",
      body: { doc_id: state.currentDoc.id, knowledge: "known" },
    });
    toast(`已更新 ${data.result?.changed ?? 0} 个片段`);
    await refreshSettingIndexPanel();
  }

  async function loadUnlocks() {
    const data = await api("unlocks/list", { params: { limit: 20 } });
    state.unlocks = data || {};
    renderUnlockRuns(state.unlocks.runs || []);
    renderUnlockList(state.unlocks.unlocks || []);
  }

  function renderUnlockRuns(runs) {
    const box = $("#unlock-runs");
    if (!box) return;
    if (!runs.length) {
      box.innerHTML = `<div class="muted tiny" style="padding:8px 0">还没有剧情解锁记录。</div>`;
      return;
    }
    const statusLabels = { done: "完成", judging: "判定中", pending: "排队", failed: "失败", interrupted: "中断" };
    box.innerHTML = `<table class="table"><thead><tr><th>剧情</th><th>时间</th><th>状态</th><th>解锁</th><th></th></tr></thead><tbody>${runs
      .map(
        (r) => `<tr>
          <td class="tiny">${esc(r.plot_id || "-")}<div class="muted tiny">${esc(r.source || "")}</div></td>
          <td class="tiny">${fmtTime(r.created_at)}</td>
          <td class="tiny">${esc(statusLabels[r.status] || r.status)}${r.error ? `<div class="muted tiny">${esc(r.error)}</div>` : ""}</td>
          <td class="tiny">${r.unlocked || 0} 组</td>
          <td><button class="btn ghost small" data-revoke-run="${esc(r.run_key)}">回退</button></td>
        </tr>`
      )
      .join("")}</tbody></table>`;
    $$("#unlock-runs [data-revoke-run]").forEach((btn) =>
      btn.addEventListener("click", () => revokeUnlockRun(btn.dataset.revokeRun).catch((e) => toast(e.message, true)))
    );
  }

  function renderUnlockList(items) {
    const box = $("#unlock-list");
    if (!box) return;
    box.innerHTML = items.length
      ? items
          .map(
            (it) => `<div class="log-item">
              <div class="row between"><b class="tiny">${esc(it.heading || it.doc_title || "片段")}</b><span class="muted tiny">${fmtTime(it.created_at)}</span></div>
              <div class="tiny">${esc(it.excerpt || "")}</div>
              <div class="muted tiny">依据：${esc(it.quote || it.reason || "-")}</div>
            </div>`
          )
          .join("")
      : `<div class="muted tiny" style="padding:8px 0">暂无已解锁片段。</div>`;
  }

  async function runPlotUnlock() {
    const plotId = ($("#unlock-plot-id").value || "").trim();
    const text = ($("#unlock-text").value || "").trim();
    if (!plotId) return toast("请填写剧情 ID", true);
    if (text.length < 30) return toast("剧情文本至少 30 字", true);
    const confirmed = await confirmDialog("按这段剧情文本匹配「需授权」片段并解锁命中项？", {
      title: "模拟剧情结束",
      confirmText: "开始匹配",
    });
    if (!confirmed) return;
    const data = await api("unlocks/run", {
      method: "POST",
      body: { plot_id: plotId, text, session: ($("#unlock-session").value || "").trim() },
    });
    if (data.status && !["done", "duplicate"].includes(data.status)) {
      toast(data.error || data.reason || `匹配未完成（${data.status}）`, true);
    } else {
      const chunks = data.chunks ?? 0;
      toast(`匹配完成：解锁 ${data.unlocked || 0} 组 / ${chunks} 个片段（候选 ${data.candidates || 0}）`);
    }
    await loadUnlocks().catch(() => {});
    await refreshSettingIndexPanel().catch(() => {});
  }

  async function revokeUnlockRun(runKey) {
    if (!runKey) return;
    const confirmed = await confirmDialog("回退这次剧情解锁？命中的片段会重新回到「需授权」。", {
      title: "回退解锁",
      confirmText: "回退",
      danger: true,
    });
    if (!confirmed) return;
    const data = await api("unlocks/revoke", { method: "POST", body: { run_key: runKey } });
    toast(`已回退 ${data.chunks ?? 0} 个片段（${data.groups ?? 0} 组）`);
    await loadUnlocks().catch(() => {});
    await refreshSettingIndexPanel().catch(() => {});
  }

  async function saveDoc() {
    if (!state.currentDoc) return toast("请先选择文档", true);
    const data = await api("persona/save", {
      method: "POST",
      body: {
        id: state.currentDoc.id,
        title: $("#doc-title").value.trim(),
        kind: $("#doc-kind").value,
        content: $("#doc-content").value,
      },
    });
    state.currentDoc = data;
    toast("已保存");
    await loadPersona();
    await selectDoc(data.id);
  }

  async function loadVersions() {
    if (!state.currentDoc) return;
    const data = await api("persona/versions", { params: { id: state.currentDoc.id } });
    const box = $("#version-box");
    box.classList.remove("hidden");
    const items = data.items || [];
    box.innerHTML = `<div class="row between"><b>历史版本</b><span class="muted tiny">最多保留 20 个</span></div>` +
      (items.length
        ? items.map((v) => `<div class="version-row"><span>#${v.id} · ${fmtTime(v.created_at)} · ${v.content_length} 字 · ${esc(v.note || "")}</span><button class="btn ghost small" data-ver="${v.id}">恢复</button></div>`).join("")
        : `<p class="muted">暂无历史版本。</p>`);
    $$("#version-box [data-ver]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const confirmed = await confirmDialog("恢复这个版本？当前内容会先存为历史版本。", {
          title: "恢复历史版本",
          confirmText: "恢复",
        });
        if (!confirmed) return;
        await api("persona/restore_version", {
          method: "POST",
          body: { id: state.currentDoc.id, version_id: Number(btn.dataset.ver) },
        });
        toast("已恢复历史版本");
        await loadPersona();
        await selectDoc(state.currentDoc.id);
      })
    );
  }

  // ---------------- 导入设定（粘贴 / TXT 上传） ----------------
  // v0.3.2：新增 TXT 直传。文件内容放入编辑框并保留原文，确认后才创建
  // 独立档案（不覆盖已有原文，保留版本历史）；取消不产生任何数据变更。
  const MAX_TXT_BYTES = 6 * 1024 * 1024;      // 浏览器侧读入上限（防卡死）
  const MAX_IMPORT_CHARS = 2_000_000;         // 与后端 persona.create_import 一致

  function decodeTxtBuffer(buffer) {
    const bytes = new Uint8Array(buffer);
    if (!bytes.length) throw new Error("文件为空（0 字节）");
    let offset = 0;
    let encoding = "UTF-8";
    if (bytes.length >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) {
      offset = 3;
      encoding = "UTF-8 BOM";
    }
    const body = bytes.subarray(offset);
    if (!body.length) throw new Error("文件只有 BOM 标记，没有正文");
    if (body.includes(0)) throw new Error("文件包含二进制内容（NUL），不是纯文本 TXT");
    let text;
    try {
      text = new TextDecoder("utf-8", { fatal: true }).decode(body);
    } catch {
      try {
        text = new TextDecoder("gb18030", { fatal: true }).decode(body);
        encoding = "GB18030";
      } catch {
        throw new Error("无法识别文件编码（仅支持 UTF-8 / UTF-8 BOM / GB18030）");
      }
    }
    if (!text.trim()) throw new Error("文件内容为空或只有空白字符");
    if (text.length > MAX_IMPORT_CHARS) {
      throw new Error(`文件超过 ${MAX_IMPORT_CHARS.toLocaleString()} 字符限制（当前 ${text.length.toLocaleString()} 字符）`);
    }
    return { text, encoding };
  }

  function clearStagedImport() {
    state.importFile = null;
    const box = $("#import-file-preview");
    if (box) {
      box.classList.add("hidden");
      box.innerHTML = "";
    }
    const input = $("#import-file");
    if (input) input.value = "";
  }

  function renderImportPreview() {
    const box = $("#import-file-preview");
    if (!box) return;
    const staged = state.importFile;
    if (!staged) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    const current = state.currentDoc
      ? `当前查看：${esc(state.currentDoc.title)}（导入不会覆盖它）`
      : "当前未选择文档；导入将新建独立档案";
    box.innerHTML = `<div class="row wrap file-head">
      <b>${esc(staged.name)}</b>
      <span class="pill-tag">${esc(staged.encoding)}</span>
      <span class="muted tiny">${staged.text.length.toLocaleString()} 字符 · ${fmtBytes(staged.size)}</span>
    </div>
    <p class="muted tiny">${current}。确认后新建独立档案并保留版本历史，不改写任何已有原文。</p>
    <pre class="pre file-text">${esc(staged.text)}</pre>
    <div class="row">
      <button class="btn primary small" id="btn-import-file-confirm" type="button">确认导入此文件</button>
      <button class="btn ghost small" id="btn-import-file-cancel" type="button">取消</button>
    </div>`;
    $("#btn-import-file-confirm", box).addEventListener("click", () => {
      confirmImportStaged().catch((err) => toast(err.message || String(err), true));
    });
    $("#btn-import-file-cancel", box).addEventListener("click", () => {
      clearStagedImport();
      toast("已取消导入，未产生任何数据变更");
    });
  }

  async function stageImportFile(file) {
    if (!file) return;
    const name = String(file.name || "");
    if (!/\.txt$/i.test(name)) {
      clearStagedImport();
      await alertDialog("只支持 .txt 文件。请将内容另存为 TXT 后再上传。", { title: "文件类型不支持" });
      return;
    }
    if (!file.size) {
      clearStagedImport();
      await alertDialog("文件为空（0 字节），没有可导入的内容。", { title: "空文件" });
      return;
    }
    if (file.size > MAX_TXT_BYTES) {
      clearStagedImport();
      await alertDialog(
        `文件过大（${fmtBytes(file.size)}）。为防止管理页面卡死，单个文件不得超过 ${fmtBytes(MAX_TXT_BYTES)}。`,
        { title: "文件过大" }
      );
      return;
    }
    let decoded;
    try {
      decoded = decodeTxtBuffer(await file.arrayBuffer());
    } catch (err) {
      clearStagedImport();
      await alertDialog(err.message || "文件读取失败", { title: "无法读取 TXT" });
      return;
    }
    state.importFile = { name, size: file.size, encoding: decoded.encoding, text: decoded.text };
    // 显示完整原文，供逐字核对；用户可以继续手动编辑。
    $("#import-content").value = decoded.text;
    if (!$("#import-title").value.trim()) {
      $("#import-title").value = name.replace(/\.txt$/i, "");
    }
    renderImportPreview();
  }

  async function doImport({ title, content, kind }) {
    const doc = await api("persona/import", {
      method: "POST",
      body: { title, content, kind, active: true },
    });
    if (doc && doc.warning) {
      // P1-2：事件池误类型提示。导入已成功、不阻断，但必须显式可见。
      toast(doc.warning, true);
      await alertDialog(doc.warning, { title: "导入提示" });
    } else {
      toast("已导入，原文未改写");
    }
    clearStagedImport();
    $("#import-box").classList.add("hidden");
    $("#import-title").value = "";
    $("#import-content").value = "";
    await loadPersona();
    await selectDoc(doc.id);
  }

  async function confirmImportStaged() {
    const staged = state.importFile;
    if (!staged) return;
    const title = ($("#import-title").value.trim() || staged.name.replace(/\.txt$/i, "")).slice(0, 120);
    if (!title) return toast("请填写标题", true);
    const confirmed = await confirmDialog(
      `确认导入「${title}」？\n字符数：${staged.text.length.toLocaleString()}\n将新建独立档案，不覆盖已有原文，并保留原有版本历史。`,
      { title: "确认导入 TXT", confirmText: "确认导入" }
    );
    if (!confirmed) return;
    await doImport({ title, content: staged.text, kind: $("#import-kind").value });
  }

  async function submitImport() {
    const title = $("#import-title").value.trim();
    const content = $("#import-content").value;
    if (!title) return toast("请填写标题", true);
    if (!content.trim()) return toast("请粘贴或选择设定原文", true);
    if (content.length > MAX_IMPORT_CHARS) return toast(`内容超过 ${MAX_IMPORT_CHARS.toLocaleString()} 字符限制`, true);
    const confirmed = await confirmDialog(
      `确认导入「${title}」？\n字符数：${content.length.toLocaleString()}\n将新建独立档案，不覆盖已有原文，并保留原有版本历史。`,
      { title: "确认导入设定", confirmText: "确认导入" }
    );
    if (!confirmed) return;
    await doImport({ title, content, kind: $("#import-kind").value });
  }

  // ---------------- 更新导入（原文档位置替换 TXT） ----------------
  // v0.3.8：不新建文档，直接把新 TXT 正文写回当前选中文档；文档 ID、标题、
  // 位置、分类、权限全部保留，更新前正文自动进入历史版本。失败时后端原子
  // 回滚，原文档与原索引不受影响。
  function clearStagedUpdate() {
    state.updateFile = null;
    const box = $("#doc-update-preview");
    if (box) {
      box.classList.add("hidden");
      box.innerHTML = "";
    }
    const input = $("#doc-update-file");
    if (input) input.value = "";
  }

  function renderUpdatePreview() {
    const box = $("#doc-update-preview");
    if (!box) return;
    const staged = state.updateFile;
    const doc = state.currentDoc;
    if (!staged || !doc || staged.docId !== doc.id) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const idx = docIndexInfo(doc.id);
    const bd = idx?.chunk_breakdown || {};
    const totalChunks = Number(idx?.chunk_count || 0);
    const explicitChunks = (bd.known || 0) + (bd.gated || 0) + (bd.cues || 0);
    const uniformGrant = totalChunks > 0 && explicitChunks === totalChunks
      && (bd.known === totalChunks || bd.gated === totalChunks);
    const mixedGrants = explicitChunks > 0 && !uniformGrant;
    const grantHint = mixedGrants
      ? "该文档存在逐片段单独授权：更新后按既有规则降级为跟随文档策略，并写入授权日志；整篇统一授权会保留。"
      : "文档 ID、名称、位置、分类与权限状态保持不变；更新前正文自动存入历史版本。";
    box.classList.remove("hidden");
    box.innerHTML = `<div class="row wrap file-head">
      <b>${esc(staged.name)}</b>
      <span class="pill-tag">${esc(staged.encoding)}</span>
      <span class="muted tiny">${staged.text.length.toLocaleString()} 字符 · ${fmtBytes(staged.size)}</span>
    </div>
    <p class="muted tiny">将替换「${esc(doc.title)}」的当前正文（${(doc.content || "").length.toLocaleString()} 字 → ${staged.text.length.toLocaleString()} 字）。${esc(grantHint)}</p>
    <pre class="pre file-text">${esc(staged.text)}</pre>
    <div class="row">
      <button class="btn primary small" id="btn-doc-update-confirm" type="button">确认更新此文档</button>
      <button class="btn ghost small" id="btn-doc-update-cancel" type="button">取消</button>
    </div>`;
    $("#btn-doc-update-confirm", box).addEventListener("click", () => {
      confirmUpdateImport().catch((err) => toast(err.message || String(err), true));
    });
    $("#btn-doc-update-cancel", box).addEventListener("click", () => {
      clearStagedUpdate();
      toast("已取消更新，未产生任何数据变更");
    });
  }

  async function stageUpdateFile(file) {
    if (!file) return;
    const doc = state.currentDoc;
    if (!doc) {
      await alertDialog("请先在左侧选择要更新的文档。", { title: "未选择文档" });
      return;
    }
    const docId = doc.id;
    const name = String(file.name || "");
    if (!/\.txt$/i.test(name)) {
      clearStagedUpdate();
      await alertDialog("只支持 .txt 文件。请将内容另存为 TXT 后再上传。", { title: "文件类型不支持" });
      return;
    }
    if (!file.size) {
      clearStagedUpdate();
      await alertDialog("文件为空（0 字节），没有可更新的内容。", { title: "空文件" });
      return;
    }
    if (file.size > MAX_TXT_BYTES) {
      clearStagedUpdate();
      await alertDialog(
        `文件过大（${fmtBytes(file.size)}）。为防止管理页面卡死，单个文件不得超过 ${fmtBytes(MAX_TXT_BYTES)}。`,
        { title: "文件过大" }
      );
      return;
    }
    let decoded;
    try {
      decoded = decodeTxtBuffer(await file.arrayBuffer());
    } catch (err) {
      clearStagedUpdate();
      await alertDialog(err.message || "文件读取失败", { title: "无法读取 TXT" });
      return;
    }
    state.updateFile = { docId, name, size: file.size, encoding: decoded.encoding, text: decoded.text };
    renderUpdatePreview();
  }

  async function confirmUpdateImport() {
    const staged = state.updateFile;
    const doc = state.currentDoc;
    if (!staged || !doc) return;
    if (staged.docId !== doc.id) {
      clearStagedUpdate();
      return toast("当前选中的文档已变化，请重新选择文件", true);
    }
    const confirmed = await confirmDialog(
      `确认用「${staged.name}」替换「${doc.title}」的正文？\n` +
      `原正文 ${(doc.content || "").length.toLocaleString()} 字 → 新正文 ${staged.text.length.toLocaleString()} 字\n` +
      "文档 ID、名称、位置、分类与权限保持不变；更新前内容自动存入历史版本。\n" +
      "若分块或向量索引失败，原文档与原索引会完整保留。",
      { title: "确认更新导入", confirmText: "确认更新" }
    );
    if (!confirmed) return;

    let data;
    try {
      data = await api("persona/update_import", {
        method: "POST",
        body: { id: doc.id, content: staged.text },
      });
    } catch (err) {
      // 失败必须显式提示；页面上的旧正文保持原样，绝不显示“更新成功”。
      await alertDialog(err.message || String(err), { title: "更新失败" });
      return;
    }

    const update = data.update || {};
    clearStagedUpdate();
    if (update.unchanged) {
      toast("新内容与当前版本一致，未做修改");
    } else {
      const grantText = update.carried_grant ? "；整篇授权已保留" : "";
      toast(`已更新：${update.chunk_count ?? 0} 片段 / ${update.vector_count ?? 0} 向量${grantText}`);
    }
    if (update.file_warning) {
      await alertDialog(update.file_warning, { title: "更新提示" });
    }
    await loadPersona();
    await selectDoc(doc.id);
  }

  // ---------------- 记忆库 ----------------
  function fillSelects() {
    const labels = state.labels || {};
    const category = $("#mem-category");
    if (category && category.options.length <= 1) {
      const items = Object.entries(labels.category || {});
      category.innerHTML = `<option value="">全部分类</option>` +
        items.map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
    }
    const knowledge = $("#mem-knowledge");
    if (knowledge && knowledge.options.length <= 1) {
      const items = Object.entries(labels.knowledge || {});
      knowledge.innerHTML = `<option value="">全部知情状态</option>` +
        items.map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
    }
    const review = $("#mem-review");
    if (review && review.options.length <= 1) {
      const items = Object.entries(labels.review || {});
      review.innerHTML = `<option value="">全部确认状态</option>` +
        items.map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
    }
    fillScriptSelect();
  }

  function fillScriptSelect() {
    const sel = $("#mem-script");
    if (!sel) return;
    const prev = state.pendingMemScriptId !== undefined ? state.pendingMemScriptId : sel.value;
    state.pendingMemScriptId = undefined;
    const opts = [
      `<option value="">全部剧本</option>`,
      `<option value="__none__">历史无剧本</option>`,
      ...(state.scripts || []).map((s) => `<option value="${esc(s.script_id)}">${esc(s.title || s.script_id)}（${esc(s.script_id)}）</option>`),
    ];
    sel.innerHTML = opts.join("");
    if (prev !== undefined && prev !== null) sel.value = prev;
  }

  async function ensureScriptsLoaded() {
    if (state.scripts && state.scripts.length) {
      fillScriptSelect();
      return;
    }
    try {
      const data = await api("scripts/list");
      state.scripts = data.items || [];
    } catch (_) {
      state.scripts = state.scripts || [];
    }
    fillScriptSelect();
  }

  async function loadMemories(reset = false) {
    if (reset) {
      state.memPage = 0;
      // 改了筛选/搜索条件就清空勾选，避免删掉页面上看不到的条目。
      state.memSelected.clear();
    }
    const params = {
      page: state.memPage,
      size: state.memSize,
      status: $("#mem-status").value || "active",
      q: $("#mem-q").value.trim(),
      category: $("#mem-category").value,
      knowledge: $("#mem-knowledge").value,
      review: $("#mem-review").value,
      script_id: $("#mem-script")?.value || "",
      order: $("#mem-order")?.value || "importance DESC",
    };
    const data = await api("memories/list", { params });
    state.memTotal = data.total || 0;
    const items = data.items || [];
    $("#mem-tbody").innerHTML = items.length
      ? items.map((m) => `<tr data-id="${esc(m.id)}">
          <td class="check-cell"><input type="checkbox" class="mem-check" data-id="${esc(m.id)}" aria-label="选择这条记忆" ${state.memSelected.has(m.id) ? "checked" : ""} /></td>
          <td class="content-cell"><span class="tag" title="所属剧本">${esc(m.script_id || "历史")}</span> ${esc(m.content)}${memoryOrderBadges(m)}</td>
          <td><span class="pill-tag">${esc(m.category_label || m.category)}</span></td>
          <td><span class="pill-tag ${m.knowledge_status === "unknown" ? "unknown" : m.knowledge_status === "inferred" ? "inferred" : "known"}">${esc(m.knowledge_label || m.knowledge_status)}</span></td>
          <td>${Number(m.confidence || 0).toFixed(2)}</td>
          <td><span class="importance-stars" title="重要度 ${Math.max(1, Math.min(5, Number(m.importance || 3)))}">${icon("star").repeat(Math.max(1, Math.min(5, Number(m.importance || 3))))}</span></td>
        </tr>`).join("")
      : `<tr><td colspan="6" class="muted">没有符合条件的记忆。</td></tr>`;
    renderMemoryOrderHint(params.order, items);
    $$("#mem-tbody tr[data-id]").forEach((tr) =>
      tr.addEventListener("click", () => openMemory(tr.dataset.id))
    );
    $$("#mem-tbody .mem-check").forEach((box) => {
      box.addEventListener("click", (event) => event.stopPropagation());
      box.addEventListener("change", () => {
        const id = box.dataset.id;
        if (box.checked) state.memSelected.add(id);
        else state.memSelected.delete(id);
        renderMemorySelection();
      });
    });
    const pageCount = Math.max(1, Math.ceil(state.memTotal / state.memSize));
    $("#mem-count").textContent = `共 ${state.memTotal} 条 · 第 ${state.memPage + 1}/${pageCount} 页`;
    $("#mem-prev").disabled = state.memPage <= 0;
    $("#mem-next").disabled = state.memPage + 1 >= pageCount;
    renderMemorySelection();
  }

  // v0.4.8：按内部顺序（新增序号 / 更新序号）排序时的辅助显示。
  // 两个序号分别判断，绝不用现实时间反推：
  // - 没有 create_seq → 新增顺序未知，标「历史记录」
  // - 有 update_seq 且确实晚于新增（或新增未知但更新序号已记录）→ 标「已修改」
  // - create_seq、update_seq 都没有 → 只标「历史记录」，不伪造「已修改」
  function memoryOrderBadges(m) {
    const hasCreate = m.create_seq !== null && m.create_seq !== undefined;
    const hasUpdate = m.update_seq !== null && m.update_seq !== undefined;
    const badges = [];
    if (!hasCreate) badges.push('<span class="pill-tag">历史记录</span>');
    if (hasUpdate && (!hasCreate || Number(m.update_seq) > Number(m.create_seq))) {
      badges.push('<span class="pill-tag">已修改</span>');
    }
    return badges.length ? ` <span class="muted tiny">${badges.join(" ")}</span>` : "";
  }

  // 提示语按三种状态分别说明：新增顺序未知 / 更新顺序已知 / 两者都未知。
  function renderMemoryOrderHint(order, items) {
    const hint = $("#mem-order-hint");
    if (!hint) return;
    const seqOrder = String(order || "").startsWith("create_seq") || String(order || "").startsWith("update_seq");
    const list = items || [];
    const legacyUnknown = list.some(
      (m) => (m.create_seq === null || m.create_seq === undefined)
        && (m.update_seq === null || m.update_seq === undefined)
    );
    const legacyUpdated = list.some(
      (m) => (m.create_seq === null || m.create_seq === undefined)
        && m.update_seq !== null && m.update_seq !== undefined
    );
    if (!seqOrder || (!legacyUnknown && !legacyUpdated)) {
      hint.textContent = "";
      hint.classList.add("hidden");
      return;
    }
    const parts = ["「新增顺序」来自内部新增序号，「更新顺序」来自最近一次内容修改的序号，都不使用现实时间。"];
    if (legacyUpdated) {
      parts.push("带「历史记录」但有更新序号的旧条目：新增顺序未知、更新顺序已知，会按更新序号正常参与排序。");
    }
    if (legacyUnknown) {
      parts.push("带「历史记录」且没有更新序号的旧条目：新增与更新顺序都未知，统一排在末尾。");
    }
    hint.textContent = parts.join("");
    hint.classList.remove("hidden");
  }

  // v0.4.2：批量删除的勾选状态。跨页保留，筛选/搜索时清空。
  function renderMemorySelection() {
    const total = state.memSelected.size;
    const label = $("#mem-selected");
    if (label) label.textContent = total ? `已选 ${total} 条` : "未选择";
    const button = $("#btn-mem-batch-delete");
    if (button) button.disabled = total === 0;
    const all = $("#mem-check-all");
    if (!all) return;
    const boxes = $$("#mem-tbody .mem-check");
    const checked = boxes.filter((box) => box.checked);
    all.checked = boxes.length > 0 && checked.length === boxes.length;
    all.indeterminate = checked.length > 0 && checked.length < boxes.length;
    all.disabled = boxes.length === 0;
  }

  function toggleMemoryPageSelection(checked) {
    $$("#mem-tbody .mem-check").forEach((box) => {
      box.checked = checked;
      if (checked) state.memSelected.add(box.dataset.id);
      else state.memSelected.delete(box.dataset.id);
    });
    renderMemorySelection();
  }

  async function batchDeleteMemories() {
    const ids = Array.from(state.memSelected);
    if (!ids.length) return toast("先勾选要删除的记忆", true);
    const confirmed = await confirmDialog(
      `删除选中的 ${ids.length} 条记忆？删除后可在「已删除」里逐条撤销恢复。`,
      { title: "批量删除记忆", confirmText: `删除 ${ids.length} 条`, danger: true }
    );
    if (!confirmed) return;
    try {
      const data = await api("memories/batch_delete", { method: "POST", body: withTenant({ ids }) });
      const deletedIds = data.deleted_ids || [];
      deletedIds.forEach((id) => state.memSelected.delete(id));
      const failed = data.failed || [];
      if (failed.length) {
        toast(`已删除 ${data.deleted || 0} 条，${failed.length} 条失败，可重试剩余条目`, true);
      } else {
        toast(`已删除 ${data.deleted || 0} 条`);
      }
      await loadMemories();
      if (state.currentMemory && deletedIds.includes(state.currentMemory.id)) {
        $("#mem-detail").classList.add("hidden");
        state.currentMemory = null;
      }
    } catch (err) {
      toast(err.message || String(err), true);
    }
  }

  function memoryForm(memory, isNew = false) {
    const m = memory || {};
    const labels = state.labels || {};
    const catOptions = Object.entries(labels.category || {})
      .map(([k, v]) => `<option value="${esc(k)}" ${m.category === k ? "selected" : ""}>${esc(v)}</option>`).join("");
    const subjOptions = Object.entries(labels.subject || {})
      .map(([k, v]) => `<option value="${esc(k)}" ${m.subject === k ? "selected" : ""}>${esc(v)}</option>`).join("");
    const knOptions = Object.entries(labels.knowledge || {})
      .map(([k, v]) => `<option value="${esc(k)}" ${(m.knowledge_status || "unknown") === k ? "selected" : ""}>${esc(v)}</option>`).join("");
    const reviewOptions = Object.entries(labels.review || {})
      .map(([k, v]) => `<option value="${esc(k)}" ${(m.review_status || "confirmed") === k ? "selected" : ""}>${esc(v)}</option>`).join("");
    return `<div class="detail-grid">
      <div>
        <label class="field"><span>内容（一条只写一件事）</span><textarea id="md-content" class="editor">${esc(m.content || "")}</textarea></label>
        <div class="grid two">
          <label class="field"><span>分类</span><select id="md-category" class="input select">${catOptions}</select></label>
          <label class="field"><span>主体</span><select id="md-subject" class="input select">${subjOptions}</select></label>
          <label class="field"><span>知情状态</span><select id="md-knowledge" class="input select">${knOptions}</select></label>
          <label class="field"><span>确认状态</span><select id="md-review" class="input select">${reviewOptions}</select></label>
          <label class="field"><span>可信度（0-1）</span><input id="md-confidence" class="input" type="number" step="0.05" min="0" max="1" value="${m.confidence ?? 0.8}" /></label>
          <label class="field"><span>重要度（1-5）</span><input id="md-importance" class="input" type="number" step="1" min="1" max="5" value="${m.importance ?? 3}" /></label>
          <label class="field"><span>发生时间（可空）</span><input id="md-event-time" class="input" value="${esc(m.event_time || "")}" placeholder="2026-11-30 或 2026-11" /></label>
          <label class="field"><span>时间精度</span><select id="md-precision" class="input select">${["unknown","exact","date","month","year","period"].map((k) => `<option value="${k}" ${(m.event_time_precision || "unknown") === k ? "selected" : ""}>${esc((labels.time_precision || {})[k] || k)}</option>`).join("")}</select></label>
        </div>
        <label class="field"><span>可观察迹象（角色只看到这些，不等于知道原因）</span><textarea id="md-cues" class="editor short">${esc(m.observable_cues || "")}</textarea></label>
        <div class="grid two">
          <label class="field"><span>标签（逗号分隔）</span><input id="md-tags" class="input" value="${esc(parseTags(m.tags))}" /></label>
          <label class="field check" style="justify-content:flex-start"><input id="md-long" type="checkbox" ${m.is_long_term ? "checked" : ""}/> <span>长期有效</span></label>
        </div>
        <label class="field"><span>来源消息</span><textarea id="md-source" class="editor short" readonly>${esc(m.source_message || "")}</textarea></label>
        <div class="detail-actions">
          <button class="btn primary" id="md-save">${isNew ? "新增记忆" : "保存修改"}</button>
          ${isNew ? "" : `<button class="btn danger" id="md-delete">${m.status === "deleted" ? "已删除" : "删除（可撤销）"}</button>`}
          ${!isNew && m.status === "deleted" ? `<button class="btn" id="md-restore">撤销删除</button>` : ""}
        </div>
      </div>
      <div>
        <h3>来源与状态</h3>
        <div class="kv">
          ${kvPairs([
            ["ID", m.id || "新增"],
            ["知识来源", m.knowledge_source || "-"],
            ["原状态", (labels.status || {})[m.status] || m.status || "-"],
            ["证据次数", m.evidence_count ?? 1],
          ])}
        </div>
        <h3 style="margin-top:16px">历史记录</h3>
        <div id="md-history" class="history-list"></div>
        <h3 style="margin-top:16px">向量切片</h3>
        <div id="md-chunks"></div>
      </div>
    </div>`;
  }

  function kvPairs(pairs) {
    return pairs.map(([k, v]) => `<div class="k">${esc(k)}</div><div>${esc(v)}</div>`).join("");
  }

  function parseTags(value) {
    if (!value) return "";
    try {
      const data = JSON.parse(value);
      return Array.isArray(data) ? data.join(", ") : String(value);
    } catch {
      return String(value);
    }
  }

  async function openMemory(id) {
    const data = await api("memories/get", { params: { id } });
    const memory = data.memory;
    state.currentMemory = memory;
    const box = $("#mem-detail");
    box.classList.remove("hidden");
    box.innerHTML = `<div class="card-head"><h2>${esc(memory.content.slice(0, 40))}</h2><button class="btn ghost small" id="md-close">收起</button></div>` + memoryForm(memory, false);
    $("#md-close").addEventListener("click", () => box.classList.add("hidden"));
    bindMemoryActions(id, false);
    renderMemoryHistory(data);
    renderChunks(memory.chunks || []);
    box.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function newMemory() {
    state.currentMemory = null;
    const box = $("#mem-detail");
    box.classList.remove("hidden");
    box.innerHTML = `<div class="card-head"><h2>新增记忆</h2><button class="btn ghost small" id="md-close">收起</button></div>` + memoryForm({
      category: "preference",
      subject: "gaga",
      knowledge_status: "unknown",
      review_status: "confirmed",
      confidence: 0.8,
      importance: 3,
      is_long_term: 1,
    }, true);
    $("#md-close").addEventListener("click", () => box.classList.add("hidden"));
    bindMemoryActions("", true);
    box.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function collectMemory() {
    return {
      content: $("#md-content").value.trim(),
      category: $("#md-category").value,
      subject: $("#md-subject").value,
      knowledge_status: $("#md-knowledge").value,
      review_status: $("#md-review").value,
      confidence: Number($("#md-confidence").value),
      importance: Number($("#md-importance").value),
      event_time: $("#md-event-time").value.trim(),
      event_time_precision: $("#md-precision").value,
      observable_cues: $("#md-cues").value.trim(),
      tags: $("#md-tags").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
      is_long_term: $("#md-long").checked,
    };
  }

  function bindMemoryActions(id, isNew) {
    $("#md-save").addEventListener("click", async () => {
      try {
        const payload = collectMemory();
        if (!payload.content) return toast("内容不能为空", true);
        if (isNew) {
          payload.knowledge_source = "后台手动新增（默认按客观事实处理）";
          const data = await api("memories/create", { method: "POST", body: withTenant(payload) });
          toast("已新增");
          state.currentMemory = data.memory;
          await loadMemories();
          await openMemory(data.memory.id);
        } else {
          await api("memories/update", { method: "POST", body: withTenant({ id, ...payload }) });
          toast("已保存");
          await loadMemories();
          await openMemory(id);
        }
      } catch (err) {
        toast(err.message || String(err), true);
      }
    });
    if (!isNew) {
      $("#md-delete")?.addEventListener("click", async () => {
        const confirmed = await confirmDialog("删除这条记忆？可通过「撤销删除」恢复。", {
          title: "删除记忆",
          confirmText: "删除",
          danger: true,
        });
        if (!confirmed) return;
        await api("memories/delete", { method: "POST", body: withTenant({ id }) });
        state.memSelected.delete(id);
        toast("已删除");
        await loadMemories();
        $("#mem-detail").classList.add("hidden");
      });
      $("#md-restore")?.addEventListener("click", async () => {
        await api("memories/restore", { method: "POST", body: withTenant({ id }) });
        toast("已恢复");
        await loadMemories();
        await openMemory(id);
      });
    }
  }

  function renderMemoryHistory(data) {
    const box = $("#md-history");
    if (!box) return;
    const history = data.history || [];
    const events = data.knowledge_events || [];
    box.innerHTML =
      (history.length
        ? history.map((h) => `<div class="history-item"><b>${esc(h.action)}</b> · ${esc(h.actor)} · ${fmtTime(h.created_at)}<br><span class="muted">${esc(h.after?.content || h.before?.content || "")}</span></div>`).join("")
        : `<p class="muted tiny">暂无历史。</p>`) +
      (events.length
        ? `<div class="history-item"><b>知情变更</b><br>${events.map((e) => `${esc(e.from_status || "-")} → ${esc(e.to_status)} · ${esc(e.evidence || "")} · ${fmtTime(e.created_at)}`).join("<br>")}</div>`
        : "");
  }

  function renderChunks(chunks) {
    const box = $("#md-chunks");
    if (!box) return;
    box.innerHTML = chunks.length
      ? chunks.map((c) => `<div class="chunk">#${c.index} · ${c.dim || 0} 维<br>${esc(c.text)}</div>`).join("")
      : `<p class="muted tiny">还没有向量切片；Ollama 恢复后可用 /szw_reindex 重建。</p>`;
  }

  // ---------------- 知情权限 ----------------
  async function loadKnowledge() {
    const params = { page: 0, size: 100, status: "active" };
    if (state.knFilter === "observation") params.review = "observation";
    else if (state.knFilter === "inferred") params.knowledge = "inferred";
    else params.knowledge = state.knFilter;
    const data = await api("memories/list", { params });
    const items = data.items || [];
    $("#kn-list").innerHTML = items.length
      ? items.map((m) => `<div class="kn-card" data-id="${esc(m.id)}">
          <h3>${esc(m.content)}</h3>
          <p>${esc(m.category_label || m.category)} · ${esc(m.knowledge_label || m.knowledge_status)} · ${esc(m.review_label || m.review_status)}</p>
          ${m.observable_cues ? `<p class="cues">可观察迹象：${esc(m.observable_cues)}</p>` : `<p class="cues">没有登记可观察迹象</p>`}
          <p>来源：${esc(m.source_message || "无")}</p>
          <div class="kn-actions">
            <button class="btn small" data-act="told">标记为伽伽告知</button>
            <button class="btn small" data-act="witnessed">标记为亲眼所见</button>
            <button class="btn small" data-act="confirmed">标记为已确认</button>
            <button class="btn ghost small" data-act="unknown">保持未知</button>
          </div>
        </div>`).join("")
      : `<p class="muted">没有符合筛选条件的记忆。</p>`;
    $$("#kn-list .kn-card").forEach((card) => {
      $$("button[data-act]", card).forEach((btn) =>
        btn.addEventListener("click", async () => {
          const status = btn.dataset.act;
          const evidence = await promptDialog(
            "授权依据（例如：伽伽在对话中亲口告诉我 / 我在场看到）",
            status === "unknown" ? "保持客观事实，角色不知情" : "",
            { title: "记录授权依据", inputLabel: "授权依据" }
          );
          if (evidence === null) return;
          await api("memories/knowledge", {
            method: "POST",
            body: withTenant({ id: card.dataset.id, knowledge_status: status, evidence }),
          });
          toast("知情状态已更新");
          await loadKnowledge();
        })
      );
    });

    const sessions = await api("sessions/list");
    const list = sessions.items || [];
    if (list.length) {
      const current = $("#scene-umo").value || list[0].umo;
      $("#scene-umo").value = current;
      const found = list.find((s) => s.umo === current) || list[0];
      $("#scene-current").value = found.current_scene || "";
      $("#scene-timeline").value = found.timeline_text || "";
      $("#scene-summary").value = found.plot_summary || "";
      $("#scene-meta").textContent = `最近更新：${fmtTime(found.updated_at)}`;
      renderProgress(found.progress_json);
    } else {
      renderProgress(null);
    }
  }

  function renderProgress(raw) {
    let p = {};
    try {
      p = raw ? (typeof raw === "string" ? JSON.parse(raw) : raw) : {};
    } catch (e) {
      p = {};
    }
    if ($("#ev-last")) $("#ev-last").textContent = p.last || "—";
    if ($("#ev-now")) $("#ev-now").textContent = p.now || "未知事件";
    if ($("#ev-next")) $("#ev-next").textContent = p.next || "未知事件";
  }

  async function saveScene() {
    const umo = $("#scene-umo").value.trim();
    if (!umo) return toast("请填写会话 UMO", true);
    await api("sessions/save", {
      method: "POST",
      body: {
        umo,
        current_scene: $("#scene-current").value.trim(),
        timeline_text: $("#scene-timeline").value.trim(),
        plot_summary: $("#scene-summary").value.trim(),
      },
    });
    toast("剧情状态已保存");
    $("#scene-meta").textContent = `最近更新：${fmtTime(new Date().toISOString())}`;
  }

  // ---------------- 检索与注入 ----------------
  async function loadRetrieval() {
    $("#search-min").value = state.settings?.min_score ?? 0.48;
    await loadSettingIndex();
    await loadLogs();
    await loadUnlocks().catch(() => {});
  }

  async function loadSettingIndex() {
    const box = $("#setting-stats");
    const table = $("#setindex-docs");
    if (!box || !table) return;
    try {
      const data = await api("settings/index");
      const stats = data.stats || {};
      const em = data.embedding || {};
      const latest = data.latest || {};
      box.innerHTML = [
        statCard("设定文档", stats.documents ?? 0, `已索引 ${stats.indexed_documents ?? 0} 份`),
        statCard("设定片段", stats.chunks ?? 0, "按段落切片"),
        statCard("设定向量", stats.vectors ?? 0, `维度 ${stats.vector_dim ?? 1024}`),
        statCard("BGE-M3", em.ok ? "正常" : "不可用", em.ok ? `${em.dim || 1024} 维` : (em.message || "连接失败")),
        statCard("最近设定检索", latest.status || "无记录", latest.reason || "尚未进行"),
      ].join("");
      // v0.4.1：内置文档走固定注入层，不属于“设定索引”范畴，本表只列参与索引的档案。
      const docs = (data.documents || []).filter((d) => d.mode !== "fixed_inject");
      renderPolicyBanner(data);
      const statusLabels = { indexed: "已索引", partial: "部分向量", failed: "失败", pending: "待索引", fixed_inject: "固定注入" };
      const policyLabels = (state.labels.doc_policy) || { auto: "自动", known: "框架已知", gated: "需授权" };
      table.innerHTML = docs.length
        ? docs.map((d) => {
            const policyCell = d.policy_source === "explicit"
              ? `<span class="pill-tag known">${esc(policyLabels[d.knowledge_policy] || d.knowledge_policy)}</span>`
              : `<span class="pill-tag">自动</span> <span class="pill-tag ${d.resolved_policy === "known" ? "known" : "unknown"}">${esc(policyLabels[d.resolved_policy] || d.resolved_policy)}</span>${d.resolved_policy === "gated" ? `<div class="muted tiny">需授权：等剧情提到后自动解锁</div>` : ""}`;
            const kindCell = `${esc((state.labels.doc_kind || {})[d.kind] || d.kind)}${d.event_pool_misconfigured ? ` <button class="btn ghost small warn-text" data-fix-kind="${esc(d.id)}" title="事件状态机未生效：类型应为开放事件池">${icon("warn")}<span>修正类型</span></button>` : ""}`;
            return `<tr>
            <td class="content-cell">${esc(d.title)}${d.event_pool_misconfigured ? `<div class="warn-line">${icon("warn")}<span>事件状态机未生效：类型应为开放事件池</span></div>` : ""}</td>
            <td>${kindCell}</td>
            <td>${policyCell}</td>
            <td>${d.chunk_count || 0}</td>
            <td>${d.vector_count || 0}</td>
            <td><span class="pill-tag ${d.status === "indexed" ? "known" : d.status === "failed" ? "unknown" : "inferred"}">${esc(statusLabels[d.status] || d.status)}</span></td>
            <td class="time-cell">${fmtTime(d.indexed_at)}</td>
          </tr>`;
          }).join("")
        : `<tr><td colspan="7" class="muted">还没有可索引的设定文档。</td></tr>`;
      $$("#setindex-docs [data-fix-kind]").forEach((btn) =>
        btn.addEventListener("click", async () => {
          try {
            const done = await fixEventPoolKind(btn.dataset.fixKind);
            if (done) await loadSettingIndex();
          } catch (err) {
            toast(err.message || String(err), true);
            await loadSettingIndex().catch(() => {});
          }
        })
      );
    } catch (err) {
      box.innerHTML = "";
      table.innerHTML = `<tr><td colspan="7" class="muted">${esc(err.message || "设定索引状态读取失败")}</td></tr>`;
    }
  }

  async function rebuildAllSettingIndex() {
    const data = await api("settings/index_rebuild", { method: "POST", body: {} });
    const report = data.report || {};
    toast(`索引重建：新建 ${report.indexed ?? 0}，跳过 ${report.skipped ?? 0}，失败 ${report.failed ?? 0}，片段 ${report.chunks ?? 0}`);
    await loadSettingIndex();
    await loadPersona().catch(() => {});
  }

  async function runSearch() {
    const query = $("#search-query").value.trim();
    if (!query) return toast("请输入测试文本", true);
    const scope = $("#search-scope")?.value || "both";
    const data = await api("test/search", {
      method: "POST",
      body: {
        query,
        scope,
        top_k: Number($("#search-topk").value) || 6,
        min_score: Number($("#search-min").value),
      },
    });
    const parts = [];
    if (data.memory) {
      const items = data.memory.items || [];
      parts.push(`<div class="row between"><b>动态记忆</b><span class="muted tiny">${esc(data.memory.status)} · ${esc(data.memory.reason)} · ${data.memory.latency_ms} ms</span></div>`);
      parts.push(items.length
        ? items.map((it) => `<div class="result-item">
            <div class="ri-head"><span>${esc((state.labels.category || {})[it.category] || it.category)} · ${esc((state.labels.knowledge || {})[it.knowledge_status] || it.knowledge_status)}</span><span class="score">${Number(it.score).toFixed(4)}</span></div>
            <div class="ri-content">${esc(it.content)}</div>
            <div class="muted tiny">cos ${Number(it.cos).toFixed(4)} · kw ${Number(it.keyword).toFixed(4)}${it.observable_cues ? " · 有可观察迹象" : ""}</div>
          </div>`).join("")
        : `<p class="muted">没有超过阈值的记忆。</p>`);
    }
    if (data.setting) {
      const items = data.setting.items || [];
      const filtered = data.setting.filtered || [];
      parts.push(`<div class="row between"><b>详细设定</b><span class="muted tiny">${esc(data.setting.status)} · ${esc(data.setting.reason)} · ${data.setting.latency_ms} ms</span></div>`);
      parts.push(items.length
        ? items.map((it) => `<div class="result-item">
            <div class="ri-head"><span>${esc(it.doc_title)} · 片段 ${it.chunk_index}${it.heading ? " · " + esc(it.heading) : ""}</span><span class="score">${Number(it.score).toFixed(4)}</span></div>
            <div class="ri-content">${esc(it.text)}</div>
            <div class="muted tiny">知情：${esc((state.labels.chunk_knowledge || {})[it.knowledge] || it.knowledge)}${it.event_status ? " · 事件：" + esc((state.labels.event_status || {})[it.event_status] || it.event_status) : ""}</div>
          </div>`).join("")
        : `<p class="muted">没有超过阈值的设定片段。</p>`);
      if (filtered.length) {
        parts.push(`<p class="muted tiny">因知情权限未注入：${filtered.map((x) => `${esc(x.doc_title)}#${x.chunk_index}`).join("、")}</p>`);
      }
    }
    $("#search-results").innerHTML = parts.join("") || `<p class="muted">没有结果。</p>`;
  }

  async function runPreview() {
    const query = $("#preview-query").value.trim();
    if (!query) return toast("请输入一句用户可能说的话", true);
    const data = await api("retrieval/preview", {
      method: "POST",
      body: {
        query,
        umo: $("#preview-umo").value.trim() || "preview",
        system_prompt: $("#preview-system").value,
      },
    });
    const audit = data.audit || {};
    const setting = data.setting || {};
    $("#preview-audit").innerHTML = [
      `已知 ${audit.known?.length ?? 0}`,
      `待确认 ${audit.uncertain?.length ?? 0}`,
      `隐藏 ${audit.hidden?.length ?? 0}`,
      `设定候选 ${(setting.items || []).length}`,
      `事件候选 ${(setting.events || []).length}`,
      `字符 ${audit.chars ?? 0}`,
      `约 ${audit.tokens_estimate ?? 0} tokens`,
      audit.deduped_persona ? "已跳过重复人格" : "已注入核心人格",
    ].map((x) => `<span class="pill-tag">${esc(x)}</span>`).join("");

    const reasonLabels = {
      injected: "已注入",
      permission_denied: "权限不足（未知秘密，未注入）",
      duplicate_anchor: "与固定锚点重复",
      budget_exceeded: "预算不足",
      event_handled_separately: "事件池单独处理",
      injected_as_candidate: "作为未发生事件候选",
    };
    const rows = (setting.items || []).map((it) => `<div class="result-item">
        <div class="ri-head"><span>${esc(it.doc_title)} · 片段 ${it.chunk_index}${it.heading ? " · " + esc(it.heading) : ""}</span><span class="score">${Number(it.score).toFixed(4)}</span></div>
        <div class="ri-content">${esc(it.text || "")}</div>
        <div class="muted tiny">${esc(reasonLabels[it.reason] || it.reason)}${it.reason === "permission_denied" ? "" : " · " + esc((state.labels.chunk_knowledge || {})[it.knowledge] || it.knowledge)}</div>
      </div>`).join("");
    $("#preview-layers").innerHTML = rows
      ? `<div class="row between"><b>详细设定检索明细</b><span class="muted tiny">${esc(setting.status || "-")} · ${esc(setting.reason || "-")} · ${setting.latency_ms ?? 0} ms</span></div>${rows}`
      : `<p class="muted tiny">本轮没有检索到相关详细设定。</p>`;

    $("#preview-text").textContent = data.text || "";
  }

  async function loadLogs() {
    const data = state.logType === "retrieval"
      ? await api("logs/retrieval", { params: { limit: 30 } })
      : await api("logs/extraction", { params: { limit: 30 } });
    const items = data.items || [];
    $("#log-list").innerHTML = items.length
      ? items.map((log) => state.logType === "retrieval" ? renderRetrievalLog(log) : renderExtractionLog(log)).join("")
      : `<p class="muted">暂无日志。</p>`;
    $$("#log-list .log-item").forEach((el) =>
      el.addEventListener("click", () => {
        const detail = $(".log-detail", el);
        if (detail) detail.classList.toggle("hidden");
      })
    );
  }

  function renderRetrievalLog(log) {
    const selected = log.selected || [];
    return `<div class="log-item">
      <div class="li-head"><span>${fmtTime(log.created_at)} · ${esc(log.status)} · ${log.latency_ms ?? "-"} ms</span><span>${esc(log.reason || "")}</span></div>
      <div class="li-query">${esc(log.query || "")}</div>
      <div class="muted tiny">命中 ${selected.length} 条</div>
      <div class="log-detail hidden">
        ${selected.map((x) => `<div>${Number(x.score).toFixed(3)} · ${esc(x.content)}</div>`).join("") || "无"}
        <pre class="pre" style="margin-top:8px;max-height:220px">${esc(log.injected_text || "")}</pre>
      </div>
    </div>`;
  }

  function renderExtractionLog(log) {
    const saved = log.saved || [];
    return `<div class="log-item">
      <div class="li-head"><span>${fmtTime(log.created_at)} · ${esc(log.status)} · ${log.latency_ms ?? "-"} ms</span><span>${esc(log.error || "")}</span></div>
      <div class="li-query">${esc(log.user_message || "")}</div>
      <div class="muted tiny">保存 ${saved.length} 条</div>
      <div class="log-detail hidden">
        ${saved.map((x) => `<div>${esc(x.action || x.error || "")} · ${esc(x.content || "")}</div>`).join("") || "无"}
        ${log.raw_response ? `<pre class="pre" style="margin-top:8px;max-height:220px">${esc(log.raw_response)}</pre>` : ""}
      </div>
    </div>`;
  }

  // ---------------- 设置与备份 ----------------
  const SETTING_DEFS = [
    ["enabled", "启用插件", "bool", "关闭后不注入，也不提取。"],
    ["owner_ids", "允许的 QQ 号", "text", "多个用英文逗号分隔。"],
    ["scope_mode", "生效范围", "select", "owner 模式仍需通过人格过滤；all 也不再绕过。", ["owner", "persona", "owner_and_persona", "all"]],
    ["persona_filter_enabled", "启用目标人格过滤", "bool", "默认开启。只有当前 AstrBot Persona 等于目标 ID 才注入。"],
    ["persona_id", "目标 Persona ID", "text", "必填。AstrBot Persona 的 ID，不是显示名；缺失或不匹配时安全跳过。"],
    ["allow_unknown_persona", "缺失 Persona 时仍生效", "bool", "默认关闭。开启后无法取得 Persona ID 的事件也会注入，不建议。"],
    ["inject_in_group", "群聊注入", "bool", "默认关闭。"],
    ["learn_in_group", "群聊学习", "bool", "默认关闭。"],
    ["max_memories", "每轮记忆条数", "number", "建议 4-8。"],
    ["min_score", "检索阈值", "number", "默认 0.48。"],
    ["memory_char_budget", "记忆字数上限", "number", "长期记忆注入上限。"],
    ["core_char_budget", "人格字数上限", "number", "只限制注入，不改原文。"],
    ["setting_char_budget", "设定字数上限", "number", "固定锚点（世界观/关系/表达格式）注入上限。"],
    ["history_char_budget", "历史字数上限", "number", "相关历史事件。"],
    ["setting_index_enabled", "启用设定索引", "bool", "为详细档案建立独立向量索引。"],
    ["setting_retrieval_enabled", "启用设定检索", "bool", "按当前话题检索详细设定片段。"],
    ["setting_top_k", "设定检索条数", "number", "每轮最多注入的设定片段数，默认 3。"],
    ["setting_min_score", "设定检索阈值", "number", "低于该相似度不注入，默认 0.42。"],
    ["setting_retrieval_char_budget", "设定检索字数上限", "number", "与固定注入层预算独立，默认 900。"],
    ["setting_event_char_budget", "事件候选字数上限", "number", "未发生事件候选的独立预算，默认 300。"],
    ["setting_chunk_chars", "设定切片长度", "number", "单片段最大字符数，默认 480。"],
    ["dedupe_existing_persona", "跳过重复人格", "bool", "检测到现有 Persona 相同则不重复注入。"],
    ["extraction_enabled", "启用记忆提取", "bool", "后台用 DeepSeek 理解对话。"],
    ["extraction_provider_id", "提取模型 ID", "text", "留空使用当前对话模型。"],
    ["extraction_min_interval", "提取最小间隔（秒）", "number", "防止短时间重复调用。"],
    ["extraction_max_per_hour", "每小时提取上限", "number", "0 表示不限。"],
    ["extraction_timeout", "提取超时（秒）", "number", "只影响后台。"],
    ["embedding_url", "Ollama 地址", "text", "本机默认 127.0.0.1:11434。"],
    ["embedding_model", "Embedding 模型", "text", "必须是 bge-m3。"],
    ["embedding_dim", "向量维度", "number", "bge-m3 固定 1024。"],
    ["embedding_timeout", "Ollama 超时（秒）", "number", "超时后降级关键词。"],
    ["keyword_fallback", "关键词降级", "bool", "Ollama 不可用时仍可检索。"],
    ["temporary_ttl_hours", "临时状态保留（小时）", "number", "到期归档。"],
    ["observation_ttl_days", "观察保留（天）", "number", "到期归档。"],
    ["backup_keep", "保留备份数量", "number", "自动清理旧备份。"],
    ["format_guard", "格式提醒", "bool", "全角括号、台词不加引号。"],
    ["reply_char_limit", "每轮回复字数上限", "number", "整条回复（含括号）合计上限，默认 120；0 = 不限制。"],
    ["free_play_mode", "临场自由空间强度", "select", "本轮无事件时的自由发挥提示：default 保持原样；weak 不跳时间、不加新行程；off 不注入。", ["default", "weak", "off"]],
    ["debug", "调试日志", "bool", "输出更多细节。"],
  ];

  async function loadSettings() {
    fillSelects();
    const data = await api("settings/get");
    state.settings = data.values;
    state.defaults = data.defaults;
    // 字段由后端读取 _conf_schema.json 下发，插件新增配置项无需再手改页面。
    const fields = Array.isArray(data.fields) && data.fields.length
      ? data.fields
      : SETTING_DEFS.map(([key, label, type, hint, options]) => ({ key, label, type, hint, options }));
    $("#settings-form").innerHTML = fields.map(({ key, label, type, hint, options, step }) => {
      const value = state.settings[key];
      if (type === "bool") {
        return `<div class="setting-item check"><input type="checkbox" data-key="${key}" ${value ? "checked" : ""}/><label>${esc(label)}</label><div class="hint">${esc(hint || "")}</div></div>`;
      }
      if (type === "select") {
        return `<div class="setting-item"><label>${esc(label)}</label><select class="input select" data-key="${key}">${(options || []).map((o) => `<option value="${esc(o)}" ${String(value) === String(o) ? "selected" : ""}>${esc(o)}</option>`).join("")}</select><div class="hint">${esc(hint || "")}</div></div>`;
      }
      return `<div class="setting-item"><label>${esc(label)}</label><input class="input" data-key="${key}" type="${type === "number" ? "number" : "text"}" step="${esc(step ?? "any")}" value="${esc(value ?? "")}" /><div class="hint">${esc(hint || "")}</div></div>`;
    }).join("");
    await loadBackups();
  }

  async function saveSettings() {
    const patch = {};
    $$("#settings-form [data-key]").forEach((el) => {
      const key = el.dataset.key;
      if (el.type === "checkbox") patch[key] = el.checked;
      else if (el.type === "number") patch[key] = Number(el.value);
      else patch[key] = el.value;
    });
    const values = await api("settings/save", { method: "POST", body: patch });
    state.settings = values;
    toast("设置已保存");
    await loadOverview().catch(() => {});
  }

  async function loadBackups() {
    const data = await api("backup/list");
    const items = data.items || [];
    $("#backup-list").innerHTML = items.length
      ? items.map((b) => `<div class="backup-item">
          <div><div class="bi-name">${esc(b.name)}</div><div class="bi-meta">${fmtBytes(b.size)} · ${fmtTime(b.modified_at)}${b.manifest?.stats ? ` · 记忆 ${b.manifest.stats.total} 条` : ""}</div></div>
          <button class="btn ghost small" data-backup="${esc(b.name)}">恢复</button>
        </div>`).join("")
      : `<p class="muted">还没有备份。建议先创建一次。</p>`;
    $$("#backup-list [data-backup]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const name = btn.dataset.backup;
        const confirmed = await confirmDialog(
          `恢复 ${name}？当前数据会先自动备份。恢复期间请勿发消息。`,
          { title: "恢复备份", confirmText: "恢复", danger: true }
        );
        if (!confirmed) return;
        btn.disabled = true;
        try {
          const result = await api("backup/restore", { method: "POST", body: { name } });
          toast(`已恢复；恢复前备份：${result.pre_restore_backup}`);
          await loadSettings();
          await loadOverview();
        } catch (err) {
          toast(err.message || String(err), true);
        } finally {
          btn.disabled = false;
        }
      })
    );
  }

  async function createBackup() {
    const label = $("#backup-label").value.trim() || "manual";
    const item = await api("backup/create", { method: "POST", body: { label } });
    toast(`备份完成：${item.name}`);
    $("#backup-label").value = "";
    await loadBackups();
  }

  async function exportMemories() {
    const data = await api("export/memories");
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `suzhiwan_memories_${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(`已导出 ${data.count ?? 0} 条记忆`);
  }

  // ---------------- 剧本管理（v1.0.0：列表卡片 + 手电筒开关 + 点进剧本查看人设文档） ----------------
  const SCRIPT_STATUS_LABELS = { draft: "草稿", published: "已启用", disabled: "已关闭" };
  let newScriptPersonaText = "";
  let newScriptStoryText = "";

  function updateTorchSwitch(el, isOn) {
    if (!el) return;
    el.classList.toggle("on", !!isOn);
    const lbl = el.querySelector(".torch-label");
    if (lbl) lbl.textContent = isOn ? "开启" : "关闭";
  }

  async function loadScripts() {
    const data = await api("scripts/list");
    state.scripts = data.items || [];
    fillScriptSelect();
    renderScriptList();
    if (state.insideScriptId) {
      const found = state.scripts.find((s) => s.script_id === state.insideScriptId);
      if (found) {
        await enterScript(found.script_id);
      } else {
        leaveScript();
      }
    } else {
      leaveScript();
    }
  }

  function renderScriptList() {
    const box = $("#script-list");
    if (!box) return;
    if (!state.scripts.length) {
      box.innerHTML = `<div class="muted tiny" style="padding:12px 0">还没有剧本。点击右上角「新建剧本」创建一个。</div>`;
      return;
    }
    box.innerHTML = state.scripts.map((s) => {
      const isOn = s.status === "published";
      return `<div class="script-row ${isOn ? "is-on" : ""}" data-script-row="${esc(s.script_id)}">
        <div class="script-row-info" data-enter-script="${esc(s.script_id)}">
          <div class="script-row-title">
            <span>${esc(s.title)}</span>
            <span class="tag">${esc(s.script_id)}</span>
            <span class="muted tiny">r${s.revision}</span>
          </div>
          <div class="script-row-meta">
            <span>${esc(SCRIPT_STATUS_LABELS[s.status] || s.status)}</span>
            <span>底稿 ${s.persona_chars || 0} 字 / 剧情 ${s.story_chars || 0} 字</span>
            <span>${s.complete ? "内容完整" : "待补充规则"}</span>
          </div>
        </div>
        <div class="script-row-actions">
          <button type="button" class="torch-switch ${isOn ? "on" : ""}" data-toggle-script="${esc(s.script_id)}" title="点击切换启用/关闭">
            <span class="torch-knob"></span>
            <span class="torch-label">${isOn ? "开启" : "关闭"}</span>
          </button>
          <button type="button" class="btn small" data-enter-script="${esc(s.script_id)}">进入</button>
          <button type="button" class="btn danger small" data-delete-script="${esc(s.script_id)}">删除</button>
        </div>
      </div>`;
    }).join("");

    $$("#script-list [data-enter-script]").forEach((el) =>
      el.addEventListener("click", () => enterScript(el.dataset.enterScript).catch((err) => toast(err.message, true)))
    );
    $$("#script-list [data-toggle-script]").forEach((el) =>
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        toggleScriptSwitch(el.dataset.toggleScript, el).catch((err) => toast(err.message || String(err), true));
      })
    );
    $$("#script-list [data-delete-script]").forEach((el) =>
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        deleteScript(el.dataset.deleteScript).catch((err) => toast(err.message || String(err), true));
      })
    );
  }

  async function enterScript(scriptId) {
    const doc = await api("scripts/get", { params: { script_id: scriptId } });
    state.currentScript = doc;
    state.insideScriptId = doc.script_id;
    $("#scripts-home-view")?.classList.add("hidden");
    $("#script-inside-view")?.classList.remove("hidden");
    $("#script-inside-title").textContent = `${doc.title || doc.script_id}（${doc.script_id}）`;
    $("#script-inside-meta").textContent = `${SCRIPT_STATUS_LABELS[doc.status] || doc.status} · 版本 r${doc.revision} · 底稿 ${doc.persona_chars || 0} 字 / 剧情 ${doc.story_chars || 0} 字`;
    updateTorchSwitch($("#btn-script-inside-switch"), doc.status === "published");
  }

  function leaveScript() {
    state.insideScriptId = null;
    state.currentScript = null;
    $("#script-inside-view")?.classList.add("hidden");
    $("#scripts-home-view")?.classList.remove("hidden");
  }

  async function toggleScriptSwitch(scriptId, btnEl) {
    const summary = state.scripts.find((s) => s.script_id === scriptId);
    if (!summary) return;
    if (btnEl) btnEl.disabled = true;
    try {
      if (summary.status === "published") {
        await api("scripts/disable", { method: "POST", body: { script_id: scriptId } });
        toast(`已关闭剧本 ${scriptId}`);
      } else {
        await api("scripts/publish", {
          method: "POST",
          body: { script_id: scriptId, expected_revision: summary.revision },
        });
        toast(`已启用剧本 ${scriptId}（其余剧本已自动关闭）`);
      }
      await loadScripts();
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  async function saveScript() {
    if (!state.currentScript) return toast("请先进入一个剧本", true);
    const title = $("#script-title").value.trim();
    if (!title) return toast("请填写剧本名称", true);
    const previousRevision = state.currentScript.revision || 0;
    const updated = await api("scripts/update", {
      method: "POST",
      body: {
        script_id: state.currentScript.script_id,
        title,
        persona_source: $("#script-persona").value,
        story_source: $("#script-story").value,
        expected_revision: previousRevision,
      },
    });
    toast(updated.revision > previousRevision ? `已保存，生成新版本 r${updated.revision}` : "内容未变化，未生成新版本");
    await loadScripts();
  }

  async function createNewScript() {
    const scriptId = $("#script-new-id").value.trim();
    const title = $("#script-new-title").value.trim();
    if (!scriptId) return toast("请填写 script_id", true);
    if (!title) return toast("请填写剧本名称", true);
    const created = await api("scripts/create", {
      method: "POST",
      body: {
        script_id: scriptId,
        title,
        persona_source: newScriptPersonaText,
        story_source: newScriptStoryText,
      },
    });
    toast(`已创建剧本 ${created.script_id}`);
    $("#script-create-box")?.classList.add("hidden");
    $("#script-new-id").value = "";
    $("#script-new-title").value = "";
    newScriptPersonaText = "";
    newScriptStoryText = "";
    $("#script-new-persona-info").textContent = "未选择人设底稿";
    $("#script-new-story-info").textContent = "未选择剧情规则";
    await loadScripts();
  }

  async function deleteScript(targetId) {
    const sid = targetId || state.currentScript?.script_id;
    if (!sid) return toast("请先选择要删除的剧本", true);
    const summary = state.scripts.find((s) => s.script_id === sid) || state.currentScript;
    const confirmed = await confirmDialog(
      `确定彻底删除剧本「${summary?.title || sid}」（${sid}）及其所有历史版本吗？删除后无法恢复。`,
      { title: "删除剧本", confirmText: "确认删除", danger: true }
    );
    if (!confirmed) return;
    await api("scripts/delete", {
      method: "POST",
      body: { script_id: sid },
    });
    toast(`已删除剧本 ${sid}`);
    if (state.insideScriptId === sid) leaveScript();
    await loadScripts();
  }

  async function loadScriptVersions() {
    if (!state.currentScript) return toast("请先进入一个剧本", true);
    const data = await api("scripts/versions", { params: { script_id: state.currentScript.script_id } });
    const box = $("#script-version-box");
    box.classList.remove("hidden");
    const items = data.items || [];
    box.innerHTML = `<div class="row between"><b>历史版本</b><span class="muted tiny">每次内容/标题实际变化生成新版本</span></div>` +
      (items.length
        ? items.map((v) => `<div class="version-row"><span>r${v.revision} · ${fmtTime(v.created_at)} · 底稿 ${v.persona_chars || 0} 字 / 剧情 ${v.story_chars || 0} 字 · ${esc(v.note || "")} · 哈希 ${esc((v.content_hash || "").slice(0, 12))}…</span><button class="btn ghost small" data-script-ver="${v.id}">查看</button></div>`).join("")
        : `<p class="muted">暂无历史版本。</p>`);
    $$("#script-version-box [data-script-ver]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        try {
          const ver = await api("scripts/version", {
            params: { script_id: state.currentScript.script_id, version_id: Number(btn.dataset.scriptVer) },
          });
          await alertDialog(
            `版本 r${ver.revision}（${fmtTime(ver.created_at)}）
人设底稿 ${(ver.persona_source || "").length} 字 / 剧情规则 ${(ver.story_source || "").length} 字
哈希：${ver.content_hash}

该版本只读展示，不会替换编辑器当前正文。`,
            { title: "历史版本详情" }
          );
        } catch (err) {
          toast(err.message || String(err), true);
        }
      })
    );
  }

  async function readScriptTxtFile(file, onLoaded) {
    if (!file) return;
    if (!/\.txt$/i.test(String(file.name || ""))) {
      await alertDialog("只支持 .txt 文件。请将内容另存为 TXT 后再上传。", { title: "文件类型不支持" });
      return;
    }
    if (!file.size) {
      await alertDialog("文件为空（0 字节），没有可读取的内容。", { title: "空文件" });
      return;
    }
    if (file.size > MAX_TXT_BYTES) {
      await alertDialog(`文件过大（${fmtBytes(file.size)}）。单个文件不得超过 ${fmtBytes(MAX_TXT_BYTES)}。`, { title: "文件过大" });
      return;
    }
    try {
      const decoded = decodeTxtBuffer(await file.arrayBuffer());
      onLoaded(decoded, file.name);
      toast(`已载入：${file.name}`);
    } catch (err) {
      await alertDialog(err.message || "文件读取失败", { title: "无法读取 TXT" });
    }
  }

  // ---------------- 事件绑定 ----------------
  function bindEvents() {
    $$(".nav-item").forEach((el) => el.addEventListener("click", () => showPage(el.dataset.page)));
    $("#btn-refresh").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    setBusy(btn, true);
    try { await loadPage(state.page); }
    catch (err) { toast(err.message, true); }
    finally { setBusy(btn, false); }
  });

    $("#btn-test-embed").addEventListener("click", async () => {
      try {
        const data = await api("test/embedding", { method: "POST" });
        $("#embedding-box").innerHTML = kv([
          ["状态", data.ok ? "连接正常" : "不可用"],
          ["地址", data.url], ["模型", data.model],
          ["维度", `${data.dim ?? "-"} / 期望 ${data.expected_dim ?? 1024}`],
          ["耗时", `${data.latency_ms} ms`], ["说明", data.message],
        ]);
        toast(data.ok ? "BGE-M3 连接正常" : data.message, !data.ok);
        await loadOverview();
      } catch (err) { toast(err.message, true); }
    });
    $("#btn-latest").addEventListener("click", async () => {
      const data = await api("retrieval/latest");
      const log = data.log;
      if (!log) return toast("还没有检索记录");
      $("#preview-text").textContent = log.injected_text || "";
      showPage("retrieval");
    });

    $("#btn-doc-save").addEventListener("click", () => saveDoc().catch((err) => toast(err.message, true)));
    $("#btn-doc-versions").addEventListener("click", () => loadVersions().catch((err) => toast(err.message, true)));
    $("#btn-doc-reset").addEventListener("click", async () => {
      if (!state.currentDoc) return;
      const confirmed = await confirmDialog("恢复内置默认内容？当前内容会先存入历史版本。", {
        title: "恢复默认内容",
        confirmText: "恢复",
      });
      if (!confirmed) return;
      await api("persona/reset", { method: "POST", body: { id: state.currentDoc.id } });
      toast("已恢复默认");
      await loadPersona();
      await selectDoc(state.currentDoc.id);
    });
    $("#btn-doc-delete").addEventListener("click", async () => {
      if (!state.currentDoc) return;
      const confirmed = await confirmDialog("删除这个文档？核心人格不能删除。", {
        title: "删除文档",
        confirmText: "删除",
        danger: true,
      });
      if (!confirmed) return;
      try {
        await api("persona/delete", { method: "POST", body: { id: state.currentDoc.id } });
        state.currentDoc = null;
        toast("已删除");
        await loadPersona();
      } catch (err) { toast(err.message, true); }
    });
    // 剧本管理（v1.0.0）
    $("#btn-script-new")?.addEventListener("click", () => $("#script-create-box")?.classList.toggle("hidden"));
    $("#btn-script-create-cancel")?.addEventListener("click", () => $("#script-create-box")?.classList.add("hidden"));
    $("#btn-script-create-submit")?.addEventListener("click", () => createNewScript().catch((err) => toast(err.message || String(err), true)));
    $("#btn-script-new-persona-file")?.addEventListener("click", () => $("#script-new-persona-file")?.click());
    $("#btn-script-new-story-file")?.addEventListener("click", () => $("#script-new-story-file")?.click());
    $("#script-new-persona-file")?.addEventListener("change", (ev) => {
      const file = ev.target.files?.[0];
      ev.target.value = "";
      readScriptTxtFile(file, (decoded, name) => {
        newScriptPersonaText = decoded.text;
        $("#script-new-persona-info").textContent = `${name}（${decoded.text.length.toLocaleString()} 字）`;
      });
    });
    $("#script-new-story-file")?.addEventListener("change", (ev) => {
      const file = ev.target.files?.[0];
      ev.target.value = "";
      readScriptTxtFile(file, (decoded, name) => {
        newScriptStoryText = decoded.text;
        $("#script-new-story-info").textContent = `${name}（${decoded.text.length.toLocaleString()} 字）`;
      });
    });
    $("#btn-script-back")?.addEventListener("click", () => leaveScript());
    $("#btn-script-inside-switch")?.addEventListener("click", (ev) => {
      if (!state.currentScript) return;
      toggleScriptSwitch(state.currentScript.script_id, ev.currentTarget).catch((err) => toast(err.message || String(err), true));
    });
    $("#btn-diary-note-add")?.addEventListener("click", async () => {
      if (!state.currentDoc) return toast("请先选择日记文档", true);
      const input = $("#diary-note-input");
      const stampSel = $("#diary-note-stamp");
      const text = (input?.value || "").trim();
      if (!text) return toast("先写点批注内容吧", true);
      try {
        const data = await api("diary/notes/add", {
          method: "POST",
          body: {
            doc_id: state.currentDoc.id,
            entry_stamp: stampSel?.value || "",
            text,
          },
        });
        if (input) input.value = "";
        renderDiaryNotesItems(state.currentDoc.id, data.notes || []);
        toast("批注已保存");
      } catch (e) {
        toast("保存批注失败：" + e.message, true);
      }
    });
    
    $("#btn-script-diary-write")?.addEventListener("click", async (ev) => {
      if (!state.currentScript) return toast("请先进入一个剧本", true);
      const btn = ev.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("diary/write", {
          method: "POST",
          body: { script_id: state.currentScript.script_id },
        });
        toast("已写好一篇日记");
        await loadPersona();
        if (res?.doc?.id) await selectDoc(res.doc.id);
      } catch (err) {
        toast(err.message || String(err), true);
      } finally {
        btn.disabled = false;
      }
    });
    $("#btn-script-memories")?.addEventListener("click", () => {
      if (!state.currentScript) return toast("请先进入一个剧本", true);
      state.pendingMemScriptId = state.currentScript.script_id;
      showPage("memories");
    });
    $("#btn-script-delete")?.addEventListener("click", () => deleteScript().catch((err) => toast(err.message || String(err), true)));
    $("#btn-new-doc").addEventListener("click", () => $("#import-box").classList.toggle("hidden"));
    $("#btn-import-close").addEventListener("click", () => {
      $("#import-box").classList.add("hidden");
      clearStagedImport();
    });
    $("#btn-import-submit").addEventListener("click", () => submitImport().catch((err) => toast(err.message, true)));
    $("#btn-import-file").addEventListener("click", () => $("#import-file").click());
    $("#import-file").addEventListener("change", (ev) => {
      const file = ev.target.files?.[0];
      ev.target.value = "";
      stageImportFile(file).catch((err) => toast(err.message || String(err), true));
    });
    $("#btn-doc-update-import").addEventListener("click", () => {
      if (!state.currentDoc) return toast("请先选择文档", true);
      $("#doc-update-file").click();
    });
    $("#doc-update-file").addEventListener("change", (ev) => {
      const file = ev.target.files?.[0];
      ev.target.value = "";
      stageUpdateFile(file).catch((err) => toast(err.message || String(err), true));
    });

    $("#btn-mem-search").addEventListener("click", () => loadMemories(true).catch((err) => toast(err.message, true)));
    $("#mem-script")?.addEventListener("change", () => loadMemories(true).catch((err) => toast(err.message, true)));
    $("#mem-order")?.addEventListener("change", () => loadMemories(true).catch((err) => toast(err.message, true)));
    $("#mem-q").addEventListener("keydown", (e) => { if (e.key === "Enter") loadMemories(true); });
    $("#btn-mem-new").addEventListener("click", newMemory);
    $("#btn-mem-batch-delete").addEventListener("click", () => batchDeleteMemories().catch((err) => toast(err.message, true)));
    $("#mem-check-all")?.addEventListener("change", (event) => toggleMemoryPageSelection(event.target.checked));
    $("#mem-prev").addEventListener("click", () => { if (state.memPage > 0) { state.memPage -= 1; loadMemories(); } });
    $("#mem-next").addEventListener("click", () => { state.memPage += 1; loadMemories(); });

    $$("#kn-filters .chip").forEach((chip) =>
      chip.addEventListener("click", () => {
        $$("#kn-filters .chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        state.knFilter = chip.dataset.kn;
        loadKnowledge().catch((err) => toast(err.message, true));
      })
    );
    $("#btn-kn-refresh").addEventListener("click", () => loadKnowledge().catch((err) => toast(err.message, true)));
    $("#btn-scene-save").addEventListener("click", () => saveScene().catch((err) => toast(err.message, true)));
    $("#btn-progress-refresh")?.addEventListener("click", () => loadOverview().catch((err) => toast(err.message, true)));

    $("#btn-search").addEventListener("click", () => runSearch().catch((err) => toast(err.message, true)));
    $("#btn-preview").addEventListener("click", () => runPreview().catch((err) => toast(err.message, true)));
    $("#btn-setindex-refresh")?.addEventListener("click", () => loadSettingIndex().catch((err) => toast(err.message, true)));
    $("#btn-unlock-refresh")?.addEventListener("click", () => loadUnlocks().catch((err) => toast(err.message, true)));
    $("#btn-unlock-run")?.addEventListener("click", () => runPlotUnlock().catch((err) => toast(err.message, true)));
    $("#btn-setindex-rebuild")?.addEventListener("click", async () => {
      const confirmed = await confirmDialog("重建全部设定索引？原始文档不会被修改。", {
        title: "重建索引",
        confirmText: "重建",
      });
      if (!confirmed) return;
      rebuildAllSettingIndex().catch((err) => toast(err.message, true));
    });
    $$("[data-log]").forEach((chip) =>
      chip.addEventListener("click", () => {
        $$("[data-log]").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        state.logType = chip.dataset.log;
        loadLogs().catch((err) => toast(err.message, true));
      })
    );

    $("#btn-settings-save").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    setBusy(btn, true);
    try { await saveSettings(); }
    catch (err) { toast(err.message, true); }
    finally { setBusy(btn, false); }
  });
    $("#btn-settings-reset").addEventListener("click", async () => {
      const confirmed = await confirmDialog("重新读取 AstrBot 插件配置？未保存的修改会丢失。", {
        title: "重新读取插件配置",
        confirmText: "恢复",
        danger: true,
      });
      if (!confirmed) return;
      await api("settings/reset", { method: "POST" });
      toast("已重新读取插件配置");
      await loadSettings();
    });
    $("#btn-backup").addEventListener("click", () => createBackup().catch((err) => toast(err.message, true)));
    $("#btn-export").addEventListener("click", () => exportMemories().catch((err) => toast(err.message, true)));
  }

  async function boot() {
    bindEvents();
    try {
      const overview = await api("overview");
      state.labels = overview.labels || {};
      fillSelects();
    } catch (err) {
      toast(err.message || String(err), true);
    }
    showPage("overview");
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
