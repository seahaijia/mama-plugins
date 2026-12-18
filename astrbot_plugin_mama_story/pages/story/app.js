(() => {
  "use strict";

  const API_PREFIX = "page/";
  const state = {
    tab: "stories",
    umo: "",
    overview: null,
    stories: [],
    activeStoryId: null,
    growthStatus: "",
    approvalRequired: true,
    proposals: [],
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function icon(name, cls = "") {
    return `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
  }

  function emptyState(iconName, title, desc = "") {
    return `<div class="empty-state">${icon(iconName)}<div class="empty-title">${esc(title)}</div>${desc ? `<div class="empty-desc">${esc(desc)}</div>` : ""}</div>`;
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

  function showModal({ title = "确认", desc = "", inputValue = null, danger = false, okText = "确定" }) {
    return new Promise((resolve) => {
      const overlay = $("#modal-overlay");
      const input = $("#modal-input");
      const okBtn = $("#modal-ok");
      $("#modal-title").textContent = title;
      $("#modal-desc").textContent = desc;
      const modalIcon = $("#modal-icon");
      if (modalIcon) {
        modalIcon.classList.toggle("danger", Boolean(danger));
        modalIcon.innerHTML = icon(danger ? "warn" : "info");
      }
      okBtn.textContent = okText;
      okBtn.className = danger ? "btn danger small" : "btn primary small";
      const hasInput = inputValue !== null;
      input.classList.toggle("hidden", !hasInput);
      input.value = hasInput ? String(inputValue) : "";
      overlay.classList.remove("hidden");
      if (hasInput) setTimeout(() => input.focus(), 20);

      const close = (val) => {
        overlay.classList.add("hidden");
        $("#modal-cancel").onclick = null;
        okBtn.onclick = null;
        input.onkeydown = null;
        resolve(val);
      };
      $("#modal-cancel").onclick = () => close(hasInput ? null : false);
      okBtn.onclick = () => close(hasInput ? input.value : true);
      input.onkeydown = (e) => {
        if (e.key === "Enter") close(input.value);
        if (e.key === "Escape") close(null);
      };
    });
  }

  function toast(msg, kind = "success") {
    if (kind === true) kind = "error";
    else if (kind === false || !kind) kind = "success";
    const icons = { success: "check", error: "error", err: "error", warn: "warn", info: "info" };
    const el = $("#toast");
    el.innerHTML = `${icon(icons[kind] || "info", "toast-icon")}<span class="toast-msg"></span>`;
    el.querySelector(".toast-msg").textContent = msg;
    el.className = `toast show ${kind}`;
    clearTimeout(el._timer);
    el._timer = setTimeout(() => { el.className = "toast"; }, 2800);
  }

  async function waitBridge(timeoutMs = 1500) {
    const pick = () => {
      const b = window.AstrBotPluginView || window.AstrBotPluginPage;
      return b && typeof b.apiGet === "function" && typeof b.apiPost === "function" ? b : null;
    };
    let found = pick();
    const deadline = Date.now() + timeoutMs;
    while (!found && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 50));
      found = pick();
    }
    return found;
  }

  async function api(route, { method = "GET", params = null, body = null } = {}) {
    const bridge = await waitBridge();
    const path = `${API_PREFIX}${route}`;
    let res;
    if (bridge) {
      res = method === "GET"
        ? await bridge.apiGet(path, params ? { params } : undefined)
        : await bridge.apiPost(path, body || {});
      res = res?.data ?? res;
    } else {
      const qs = params ? "?" + new URLSearchParams(params).toString() : "";
      const r = await fetch(`/astrbot_plugin_mama_story/${path}${qs}`, {
        method,
        headers: method === "POST" ? { "Content-Type": "application/json" } : {},
        body: method === "POST" ? JSON.stringify(body || {}) : undefined,
      });
      res = await r.json();
    }
    if (res?.status === "error") throw new Error(res.message || "请求失败");
    return res?.data ?? res;
  }

  async function loadOverview() {
    const data = await api("overview", { params: state.umo ? { umo: state.umo } : null });
    state.overview = data;
    const sel = $("#session-select");
    const sessions = data.sessions || [];
    sel.innerHTML = sessions.length
      ? sessions.map((s) => `<option value="${esc(s.umo)}">${esc(s.umo)}</option>`).join("")
      : `<option value="">暂无会话记录</option>`;
    if (!state.umo && data.current_umo) state.umo = data.current_umo;
    if (state.umo) sel.value = state.umo;

    $("#conn-status").textContent = `Story v${data.version || "1.3.0"} · ${data.memory_ok ? "Memory 已连接" : "Memory 未连接"}`;
    const pill = $("#active-script-pill");
    if (data.active_script_id) {
      pill.textContent = `绿灯剧本：${data.active_script_id}`;
      pill.className = "pill ok";
    } else {
      pill.textContent = "未启用绿灯剧本";
      pill.className = "pill";
    }
  }

  async function loadStories() {
    if (!state.umo) {
      $("#story-list").innerHTML = emptyState("sessions", "暂无私聊会话记录", "请先在 QQ 私聊发送一条消息。");
      return;
    }
    const data = await api("stories/list", { params: { umo: state.umo } });
    state.stories = data.stories || [];
    state.activeStoryId = data.active_story_id || null;
    $("#stories-count").textContent = `共 ${state.stories.length} 个故事`;
    const box = $("#story-list");
    if (!state.stories.length) {
      box.innerHTML = emptyState("story", "当前还没有故事", "请在上方输入标题新建一个。");
      return;
    }
    box.innerHTML = state.stories.map((s) => {
      const isActive = s.story_id === state.activeStoryId;
      const isArchived = s.status === "ARCHIVED";
      return `<div class="item-row ${isActive ? "active-story" : ""}">
        <div>
          <div class="item-title">
            <span>${esc(s.title)}</span>
            <span class="tag">${esc(s.story_id)}</span>
            ${isActive ? `<span class="tag green">当前活动</span>` : ""}
            ${isArchived ? `<span class="tag">已归档</span>` : ""}
          </div>
          <div class="item-meta">
            <span>${s.turn_count || 0} 回合</span>
            <span>剧本：${esc(s.script_id || "未绑定")}</span>
          </div>
        </div>
        <div class="row wrap">
          ${!isActive && !isArchived ? `<button class="btn primary small" data-act="switch" data-id="${esc(s.story_id)}">${icon("switch")}<span>切换</span></button>` : ""}
          ${!isArchived ? `<button class="btn small" data-act="bind" data-id="${esc(s.story_id)}">${icon("link")}<span>绑绿灯剧本</span></button>` : ""}
          ${!isArchived ? `<button class="btn small" data-act="rename" data-id="${esc(s.story_id)}" data-title="${esc(s.title)}">${icon("edit")}<span>重命名</span></button>` : ""}
          ${!isArchived ? `<button class="btn danger small" data-act="archive" data-id="${esc(s.story_id)}">${icon("archive")}<span>归档</span></button>` : ""}
          ${isArchived ? `<button class="btn small" data-act="restore" data-id="${esc(s.story_id)}">${icon("restore")}<span>恢复</span></button>` : ""}
          <button class="btn danger small" data-act="delete" data-id="${esc(s.story_id)}" data-title="${esc(s.title)}">${icon("trash")}<span>删除</span></button>
        </div>
      </div>`;
    }).join("");

    $$("#story-list [data-act]").forEach((btn) =>
      btn.addEventListener("click", () => handleStoryAction(btn.dataset.act, btn.dataset.id, btn.dataset.title).catch((e) => toast(e.message, true)))
    );
  }

  async function handleStoryAction(act, storyId, oldTitle) {
    if (act === "switch") {
      await api("stories/switch", { method: "POST", body: { umo: state.umo, story_id: storyId } });
      toast(`已切换到 ${storyId}`);
    } else if (act === "bind") {
      const res = await api("stories/bind_script", { method: "POST", body: { umo: state.umo, story_id: storyId } });
      toast(`已绑定剧本 ${res.script_id}`);
    } else if (act === "rename") {
      const title = await showModal({ title: "重命名故事", desc: `故事 ${storyId}`, inputValue: oldTitle || "", okText: "保存" });
      if (!title || !title.trim()) return;
      await api("stories/rename", { method: "POST", body: { umo: state.umo, story_id: storyId, title: title.trim() } });
      toast("已重命名");
    } else if (act === "archive") {
      if (!(await showModal({ title: "归档故事", desc: `确认归档故事 ${storyId}？数据不会删除，可随时恢复。`, danger: true, okText: "确认归档" }))) return;
      await api("stories/archive", { method: "POST", body: { umo: state.umo, story_id: storyId } });
      toast("已归档");
    } else if (act === "delete") {
      if (!(await showModal({ title: "删除故事", desc: `确认彻底删除故事「${oldTitle || storyId}」（${storyId}）及其快照吗？删除后无法恢复。`, danger: true, okText: "确认删除" }))) return;
      await api("stories/delete", { method: "POST", body: { umo: state.umo, story_id: storyId } });
      toast(`已删除 ${storyId}`);
    } else if (act === "restore") {
      await api("stories/restore", { method: "POST", body: { umo: state.umo, story_id: storyId } });
      toast("已恢复为可用状态");
    }
    await loadStories();
  }

  async function loadGrowth() {
    if (!state.umo) return;
    const data = await api("growth/status", { params: { umo: state.umo, status: state.growthStatus } });
    state.approvalRequired = !!data.approval_required;
    state.proposals = data.proposals || [];
    const sw = $("#btn-approval-switch");
    sw.classList.toggle("on", !state.approvalRequired);
    sw.querySelector(".torch-label").textContent = state.approvalRequired ? "需审批" : "自主生效";
    $("#growth-mode-desc").textContent = state.approvalRequired
      ? "当前为「审批模式」：新提案需你在本页点同意后才修改核心人格。"
      : "当前为「自主生效模式」（绿灯）：反思后直接更新核心人格并通知你，可随时在本页撤回。";

    const refl = data.last_reflection || {};
    const reflStatusLabels = {
      proposal: "已生成成长提案",
      unchanged: "反思完成，无需修改人设",
      failed: "反思未产出提案",
      skipped: "反思已跳过",
    };
    $("#growth-reflection-time").textContent = refl.last_reflection_at || "尚未触发";
    $("#growth-reflection-progress").textContent = refl.available
      ? `当前故事 ${refl.story_id} · 自动反思进度 ${refl.turn_counter || 0} / ${refl.next_reflection_at || 10} 轮`
      : (refl.reason || "当前没有可用的正式故事");
    if (refl.status || refl.message) {
      const label = reflStatusLabels[refl.status] || refl.status || "已触发";
      const extra = refl.message ? `\n说明：${refl.message}` : "";
      const code = refl.code ? `\n代码：${refl.code}` : "";
      $("#growth-reflection-text").textContent = `${label}${extra}${code}`;
    } else {
      $("#growth-reflection-text").textContent = "尚未触发成长反思。自动反思默认每 10～15 轮尝试一次，也可以点「立即反思」。";
    }

    const box = $("#proposal-list");
    if (!state.proposals.length) {
      box.innerHTML = emptyState("growth", `暂无${state.growthStatus ? "该状态的" : ""}人设成长提案`, "成长反思会在 10～15 轮内自动尝试一次，也可以点「立即反思」。");
      return;
    }
    const statusLabels = { proposed: "待审批", applied: "已生效", rejected: "已拒绝", revoked: "已撤回" };
    const statusTone = { proposed: "warn", applied: "green", rejected: "bad", revoked: "info" };
    box.innerHTML = state.proposals.map((p) => {
      const st = p.status || "proposed";
      const pid = p.proposal_id || p.id;
      return `<div class="proposal-card">
        <div class="card-head">
          <div class="item-title">
            <span>G${String(p.seq || 0).padStart(2, "0")} · ${esc(p.doc_title || p.doc_id || "核心人格")}</span>
            <span class="tag ${statusTone[st] || ""}">${esc(statusLabels[st] || st)}</span>
          </div>
          <div class="row">
            ${st === "proposed" ? `<button class="btn primary small" data-dec="approve" data-pid="${esc(pid)}">${icon("check")}<span>同意</span></button>` : ""}
            ${st === "proposed" ? `<button class="btn danger small" data-dec="reject" data-pid="${esc(pid)}">${icon("x")}<span>拒绝</span></button>` : ""}
            ${st === "applied" ? `<button class="btn danger small" data-rev="${esc(pid)}">${icon("restore")}<span>撤回</span></button>` : ""}
          </div>
        </div>
        <div class="muted tiny">${esc(p.reason || p.summary || "")}</div>
        <div class="diff-grid">
          <div><div class="diff-label">改前</div><div class="diff-box">${esc(p.old_content || p.before_text || "（无）")}</div></div>
          <div><div class="diff-label">改后</div><div class="diff-box">${esc(p.new_content || p.after_text || "（无）")}</div></div>
        </div>
      </div>`;
    }).join("");

    $$("#proposal-list [data-dec]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        try {
          await api("growth/decide", { method: "POST", body: { umo: state.umo, proposal_id: btn.dataset.pid, decision: btn.dataset.dec } });
          toast(btn.dataset.dec === "approve" ? "已同意并生效" : "已拒绝提案");
          await loadGrowth();
        } catch (e) { toast(e.message, true); }
      })
    );
    $$("#proposal-list [data-rev]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        try {
          await api("growth/revoke", { method: "POST", body: { umo: state.umo, proposal_id: btn.dataset.rev } });
          toast("已撤回修改，正文已恢复");
          await loadGrowth();
        } catch (e) { toast(e.message, true); }
      })
    );
  }

  async function loadSummary() {
    if (!state.umo) return;
    try {
      const data = await api("stories/detail", { params: { umo: state.umo } });
      $("#summary-meta").textContent = `${data.title}（${data.story_id}）· ${data.turn_count || 0} 回合 · 剧本 ${data.script_id || "未绑定"}`;
      const sum = data.summary || {};
      $("#summary-text").textContent = sum.text || sum.content || "当前故事还没有触发滚动摘要（每 18 轮自动生成一次）。";
      const brief = data.scene_brief || {};
      $("#scene-pack-text").textContent = brief.prompt_preview
        || "当前还没有可汇总的剧情信息；聊几轮后这里会显示摘要、场景、人物与即兴灵感。";
      const improv = brief.improv || {};
      const improvOn = state.overview ? state.overview.improv_outline_enabled !== false : true;
      const improvStatus = $("#improv-status");
      if (improv.outline) {
        improvStatus.textContent = `即兴大纲：已生成（第 ${improv.turn_count || "?"} 轮）`;
        improvStatus.className = "pill ok";
      } else if (!improvOn) {
        improvStatus.textContent = "即兴大纲：已在配置中关闭";
        improvStatus.className = "pill muted";
      } else {
        improvStatus.textContent = "即兴大纲：完成首轮回复后生成";
        improvStatus.className = "pill muted";
      }
      const wg = data.writing_guide || {};
      const wgStatus = $("#writing-guide-status");
      const wgHits = $("#writing-guide-hits");
      if (!wg.enabled) {
        wgStatus.textContent = "写作素材：已在配置中关闭";
        wgStatus.className = "pill muted";
        wgHits.textContent = "写作素材已在插件设置中关闭（writing_materials_enabled=false）。";
      } else {
        wgStatus.textContent = `写作素材：已启用 · 内置 ${wg.total || 13} 条`;
        wgStatus.className = "pill ok";
        const last = wg.last_hits || {};
        const items = last.items || [];
        if (items.length) {
          const at = last.at ? `（${last.at}）` : "";
          wgHits.textContent = `本轮命中 ${items.length} 条：${items.map((x) => x.name).join("、")}${at}\n\n`
            + items.map((x) => `- ${x.name}：${x.content}`).join("\n");
        } else if (last.turn_id) {
          wgHits.textContent = "本轮没有命中写作素材；对话涉及动作、表情、眼神、服装、紧张、对白等关键词时会按需注入。";
        } else {
          wgHits.textContent = "尚未注入本轮写作素材；聊一轮后这里会显示实际命中的条目名和正文。";
        }
      }
    } catch (e) {
      $("#summary-meta").textContent = e.message;
      $("#summary-text").textContent = "请先在「故事管理」新建或切换一个活动故事。";
      $("#scene-pack-text").textContent = "请先在「故事管理」新建或切换一个活动故事。";
      $("#improv-status").textContent = "即兴大纲：—";
    }
  }

  async function refreshAll() {
    await loadOverview();
    if (state.tab === "stories") await loadStories();
    else if (state.tab === "growth") await loadGrowth();
    else if (state.tab === "summary") await loadSummary();
  }

  $$(".tab").forEach((t) =>
    t.addEventListener("click", () => {
      state.tab = t.dataset.tab;
      $$(".tab").forEach((x) => x.classList.toggle("active", x === t));
      $$(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${state.tab}`));
      refreshAll().catch((e) => toast(e.message, true));
    })
  );

  $("#session-select").addEventListener("change", (e) => {
    state.umo = e.target.value;
    refreshAll().catch((err) => toast(err.message, true));
  });
  $("#btn-refresh").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    setBusy(btn, true);
    try { await refreshAll(); }
    catch (err) { toast(err.message, true); }
    finally { setBusy(btn, false); }
  });

  $("#btn-create-story").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const titleEl = $("#new-story-title");
    try {
      const title = titleEl.value.trim();
      const scriptId = $("#new-story-script").value.trim();
      titleEl.classList.toggle("invalid", !title);
      if (!title) { titleEl.focus(); return toast("请填写故事标题", "warn"); }
      setBusy(btn, true);
      const res = await api("stories/create", { method: "POST", body: { umo: state.umo, title, script_id: scriptId, switch: true } });
      titleEl.value = "";
      $("#new-story-script").value = "";
      toast(`已创建并切换到 ${res.story?.story_id || title}`);
      await loadStories();
    } catch (e) { toast(e.message, "error"); }
    finally { setBusy(btn, false); }
  });

  $("#new-story-title").addEventListener("input", (e) => e.target.classList.remove("invalid"));

  $("#btn-approval-switch").addEventListener("click", async () => {
    try {
      const nextRequired = !state.approvalRequired;
      await api("growth/approval", { method: "POST", body: { umo: state.umo, enabled: nextRequired } });
      toast(nextRequired ? "已切回：需审批模式" : "已开启：自主生效（绿灯）");
      await loadGrowth();
    } catch (e) { toast(e.message, "error"); }
  });

  $("#btn-manual-reflect").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    setBusy(btn, true);
    try {
      const res = await api("growth/reflect", { method: "POST", body: { umo: state.umo } });
      toast(res.message || "已触发反思");
      await loadGrowth();
    } catch (e) { toast(e.message, "error"); }
    finally { setBusy(btn, false); }
  });

  $$("#growth-filters .chip").forEach((c) =>
    c.addEventListener("click", () => {
      state.growthStatus = c.dataset.status;
      $$("#growth-filters .chip").forEach((x) => x.classList.toggle("active", x === c));
      loadGrowth().catch((e) => toast(e.message, true));
    })
  );

  refreshAll().catch((e) => toast(e.message, true));
})();
