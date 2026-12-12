"use strict";

const $ = (id) => document.getElementById(id);
let token = "";
let requestNumber = 0;
const kinds = {
  interface_down: "接口中断",
  interface_up: "接口恢复",
  bgp_down: "BGP 邻居中断",
  bgp_established: "BGP 邻居恢复",
};
const recovery = {
  recovered: "已观测恢复",
  awaiting_interface: "待确认接口恢复",
  awaiting_bgp: "待确认 BGP 恢复",
};
const configState = {
  description_only: "仅描述变化",
  unchanged: "两个采样点配置相同",
  competing_change: "存在需核查的配置变更",
  insufficient_observations: "缺少前后配置观察",
  unavailable_versions: "配置版本不可比较",
};
function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function timeText(value, short = false) {
  if (value == null) return "时间未知";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  if (Number.isNaN(date.getTime())) return "时间未知";
  const iso = date
    .toISOString()
    .replace("T", " ")
    .replace(/\.000Z$|Z$/, "");
  return short ? iso.slice(11) : iso;
}
function panel(title) {
  const el = node("section", undefined, "panel");
  el.append(node("h2", title));
  return el;
}
function badge(text, tone = "") {
  return node("span", text, ("badge " + tone).trim());
}
function chips(...items) {
  const el = node("div", undefined, "chips");
  el.append(...items);
  return el;
}
function notice(text) {
  return node("p", text, "meta");
}
function lock(message = "") {
  requestNumber++;
  token = "";
  $("token").value = "";
  $("lock").hidden = true;
  $("list").replaceChildren();
  $("detail").replaceChildren();
  $("status").textContent = "";
  $("workspace").hidden = true;
  $("access").hidden = false;
  $("authError").textContent = message;
  $("token").focus();
}
async function request(path, method = "GET", body) {
  const headers = token ? { Authorization: "Bearer " + token } : {};
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method, cache: "no-store", headers, body: JSON.stringify(body) });
  if (!response.ok) throw Object.assign(new Error("HTTP " + response.status), { status: response.status });
  return response.json();
}
function showList(rows, selected) {
  $("count").textContent = String(rows.length);
  const entries = rows.map((row) => {
    const a = node("a", undefined, "list-item");
    a.href = "#" + encodeURIComponent(row.id);
    a.setAttribute("aria-current", String(row.id === selected));
    a.append(
      node("strong", row.device_name || row.device),
      node("span", row.vrf + " · " + row.peer, "mono"),
      node("small", timeText(row.stamp) + " UTC"),
    );
    return a;
  });
  $("list").replaceChildren(...entries);
}
function timeline(d, sources) {
  const el = panel("日志时间线");
  const order = {
    interface_first: "接口中断先于 BGP 中断",
    bgp_first: "BGP 中断先于接口中断",
    uncertain: "时间先后未定",
  };
  el.append(notice((order[d.order] || "时间先后未知") + " · 设备时间 UTC"));
  const rows = [...d.observations.map((r) => [r, false]), ...d.corroborating_logs.map((r) => [r, true])].sort(
    ([a], [b]) => a.stamp - b.stamp || a.id.localeCompare(b.id),
  );
  for (const [row, remote] of rows) {
    const details = node("details", undefined, "row"),
      summary = node("summary");
    summary.append(
      node("time", timeText(row.stamp, true)),
      node("strong", kinds[row.kind] || row.kind),
      document.createTextNode(remote ? " · 对端佐证" : ""),
    );
    details.append(
      summary,
      node("p", "对象　" + (row.port || row.vrf + " / " + row.peer)),
      node("p", "设备　" + row.device),
      node("p", "接收时间　" + timeText(row.received) + " UTC"),
      node("p", "日志 ID　" + row.id, "mono"),
    );
    addSource(sources, row.id, details, timeText(row.stamp, true) + " " + kinds[row.kind]);
    el.append(details);
  }
  return el;
}
function endpoint(name, port) {
  const el = node("div", undefined, "endpoint");
  el.append(node("strong", name), node("code", port));
  return el;
}
function topology(d, sources) {
  const el = panel("故障时刻的拓扑"),
    ctx = d.mapping_context,
    m = d.topology;
  el.append(notice(ctx.revision_at ? "历史快照　" + timeText(ctx.revision_at) + " UTC" : "缺少故障前快照"));
  if (d.mapping === "supported" && m) {
    const link = m.link,
      route = m.route;
    const forward = link.from_id === d.device_id;
    const pair = node("div", undefined, "endpoints");
    pair.append(
      endpoint(forward ? link.from : link.to, d.local_port),
      node("span", undefined, "wire"),
      endpoint(forward ? link.to : link.from, m.remote_port),
    );
    el.append(
      pair,
      node("p", "直连路由　" + route.vrf + " · " + route.prefix + " → " + route.interface, "mono"),
      notice("路由观测　" + timeText(route.observed_at) + " UTC"),
    );
    const detail = node("details", undefined, "row");
    detail.append(
      node("summary", "查看路由和链路证据"),
      node("p", "路由 ID　" + route.id),
      node("p", "链路 ID　" + link.id),
    );
    for (const ev of link.evidence)
      detail.append(
        node("p", ev.source + " · " + ev.observed_by + " · " + timeText(ev.observed_at) + " UTC"),
      );
    addSource(sources, route.id, detail, route.vrf + " 直连路由");
    addSource(sources, link.id, detail, "LLDP 端口对");
    el.append(detail);
  } else {
    const why = {
      other_vrf_only: "该邻居的日志属于 " + d.vrf + "，唯一端口映射缺少同 VRF 路由证据。",
      no_snapshot: "故障发生前没有可用的历史拓扑。",
      no_unique_interface: "无法唯一确定关联的本地接口。",
      incomplete: "当时的路由、端口与 LLDP 证据不足以确认映射。",
    };
    el.append(chips(badge("端口映射待查", "warn")), node("p", why[ctx.reason] || why.incomplete));
    for (const r of ctx.other_routes) {
      const detail = node("details", undefined, "row");
      detail.append(
        node("summary", "其他 VRF 的直连路由　" + r.vrf + " · " + r.prefix),
        node("p", r.interface + " · " + timeText(r.observed_at) + " UTC"),
        node("p", "路由 ID　" + r.id),
      );
      addSource(sources, r.id, detail, r.vrf + " 直连路由");
      el.append(detail);
    }
  }
  return el;
}
function config(d, sources) {
  const c = d.config,
    el = panel("配置差异");
  el.append(
    chips(
      badge(configState[d.config_review] || "待核查", d.config_review === "competing_change" ? "warn" : ""),
    ),
  );
  if (!c.before || !c.after) {
    el.append(notice("当前缺少可比版本。取得新观察后可刷新证据。"));
    return el;
  }
  if (c.peer_assessment) el.append(notice(c.peer_assessment));
  const versions = node("div", undefined, "versions");
  for (const [i, v] of [c.before, c.after].entries()) {
    const obs = c.observations[i],
      box = node("details", undefined, "version");
    box.append(
      node("summary", (i ? "事后观察" : "事前观察") + "　" + timeText(obs.observed_at) + " UTC"),
      node("p", "版本　" + v.id),
      node("p", "内容指纹　" + v.fingerprint),
      node("p", "来源　" + obs.source),
    );
    addSource(sources, v.fingerprint, box, i ? "事后配置" : "事前配置");
    versions.append(box);
  }
  el.append(versions);
  for (const change of c.changes) {
    const group = node("div", undefined, "diff"),
      pre = node("pre");
    group.append(
      node(
        "h3",
        change.context +
          " · " +
          ({ added: "新增", removed: "删除", modified: "修改" }[change.operation] || change.operation),
      ),
    );
    for (const line of change.public_diff) {
      const cls = line.startsWith("+")
        ? "added"
        : line.startsWith("-")
          ? "removed"
          : line.startsWith("@@")
            ? "location"
            : "";
      pre.append(node("span", line, cls));
    }
    group.append(pre);
    el.append(group);
  }
  return el;
}
function addSource(sources, id, detail, label) {
  if (!sources.has(id)) sources.set(id, []);
  sources.get(id).push({ detail, label });
}

function showAdvice(result, sources) {
  const body = node("div");
  body.append(notice(result.model_id + " · 任务 " + result.job_id));
  const groups = [
    ["next_checks", "建议核查顺序"], ["hypotheses", result.hypotheses_source === "cross_vrf_evidence_rule" ? "跨 VRF 证据判定" : "原因假设"],
    ["counterevidence", result.peer_assessment_source ? "反证与配置快照判定" : "反证"], ["missing_evidence", "待补证据"],
    ["facts", result.facts_source === "observations" ? "平台观测事实" : "模型引用的事实"],
  ];
  for (const [field, heading] of groups) {
    if (!result[field].length) continue;
    body.append(node("h3", heading));
    const list = node(field === "next_checks" ? "ol" : "ul");
    for (const item of result[field]) {
      const row = node("li", typeof item === "string" ? item : item.text);
      if (item.evidence_ids) {
        const refs = node("div", undefined, "references");
        for (const id of item.evidence_ids) {
          for (const { detail, label } of sources.get(id) || []) {
            const button = node("button", label);
            button.title = id;
            button.addEventListener("click", () => {
              const snapshot = detail.parentElement.closest(".analysis-evidence");
              if (snapshot) snapshot.open = true;
              detail.open = true;
              detail.querySelector("summary").focus();
              detail.scrollIntoView({ block: "center" });
            });
            refs.append(button);
          }
        }
        row.append(refs);
      }
      list.append(row);
    }
    body.append(list);
  }
  return body;
}

const verdictLabels = { helpful: "有用", not_helpful: "无用" };

function feedbackPanel(path, analysis, view, refresh) {
  const box = node("div", undefined, "analysis-feedback");
  box.append(node("h3", "网管反馈"));
  for (const entry of analysis.feedback) {
    box.append(node("p", verdictLabels[entry.verdict] + " · " + entry.reviewer + " · " + timeText(entry.created_at) + " UTC"),
      notice(entry.reason));
  }
  const reviewer = analysis.reviewer;
  if (!reviewer) {
    box.append(notice("使用具名网管令牌可记录反馈。"));
    return box;
  }
  if (analysis.feedback.some((entry) => entry.reviewer === reviewer)) return box;

  const form = node("form");
  const verdict = node("select");
  for (const [value, text] of Object.entries(verdictLabels)) {
    const option = node("option", text);
    option.value = value;
    verdict.append(option);
  }
  const reason = node("textarea");
  reason.required = true;
  reason.maxLength = 1000;
  reason.rows = 2;
  const verdictLabel = node("label", "建议是否有用"),
    reasonLabel = node("label", "反馈理由"),
    save = node("button", "保存反馈", "accent"),
    status = notice("");
  verdictLabel.append(verdict);
  reasonLabel.append(reason);
  status.setAttribute("role", "status");
  form.append(verdictLabel, reasonLabel, save, status);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled || !reason.value.trim()) return;
    save.disabled = true;
    try {
      await request(path + "/feedback", "POST", {
        job_id: analysis.job_id, verdict: verdict.value, reason: reason.value.trim(),
      });
      if (view === requestNumber && box.isConnected) refresh();
    } catch (error) {
      if (view !== requestNumber || !box.isConnected) return;
      if (error.status === 401) return lock("令牌无效，请重新输入。");
      if (error.status === 409) return refresh();
      status.textContent = "反馈保存失败，请重试。";
    } finally {
      save.disabled = false;
    }
  });
  box.append(form);
  return box;
}

function analysisPanel(d) {
  const el = panel("Qwen 排查建议");
  const run = node("button", "生成排查建议", "accent"),
    status = notice(""),
    history = node("div", undefined, "analysis-history"),
    result = node("div");
  const view = requestNumber;
  const path = "/api/incidents/" + encodeURIComponent(d.id);
  let selectedJob = null;
  status.setAttribute("role", "status");

  async function showSaved(job) {
    selectedJob = job;
    for (const button of history.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.dataset.job === job));
    }
    result.replaceChildren(notice("正在读取历史建议…"));
    try {
      const entry = await request(path + "/analyses/" + encodeURIComponent(job));
      if (view !== requestNumber || job !== selectedJob) return;
      const sources = new Map();
      const snapshot = node("details", undefined, "analysis-evidence");
      snapshot.append(node("summary", "查看本版证据"),
        timeline(entry.evidence, sources), topology(entry.evidence, sources), config(entry.evidence, sources));
      result.replaceChildren(
        notice(timeText(entry.created_at) + " UTC · " + (entry.elapsed_ms / 1000).toFixed(2) + " 秒"),
        showAdvice(entry.advice, sources), snapshot, feedbackPanel(path, entry, view, () => showSaved(job)),
      );
    } catch (error) {
      if (view !== requestNumber || job !== selectedJob) return;
      if (error.status === 401) return lock("令牌无效，请重新输入。");
      result.replaceChildren(notice("无法读取这版建议，请刷新证据。"));
    }
  }

  async function refreshHistory() {
    const rows = await request(path + "/analyses");
    if (view !== requestNumber) return;
    const buttons = rows.map((row) => {
      const button = node("button", timeText(row.created_at) + " UTC · " + row.model_id + " · " + row.job_id.slice(0, 8));
      button.dataset.job = row.job_id;
      button.setAttribute("aria-pressed", String(row.job_id === selectedJob));
      button.addEventListener("click", () => showSaved(row.job_id));
      return button;
    });
    history.replaceChildren(node("h3", "分析历史"), ...(buttons.length ? buttons : [notice("暂无已保存的建议。")]));
  }

  run.addEventListener("click", async () => {
    if (run.disabled) return;
    run.disabled = true;
    status.textContent = "正在等待本地模型…";
    try {
      const url = path + "/analyses?evidence_revision=" + encodeURIComponent(d.evidence_revision);
      const advice = await request(url, "POST");
      if (view !== requestNumber) return;
      if (advice.status !== "ready") {
        status.textContent = advice.status === "evidence_too_large" ? "证据超出模型输入预算，可手工复核。" : "本地模型未配置，可手工复核。";
        return;
      }
      status.textContent = "";
      await showSaved(advice.job_id);
      await refreshHistory();
    } catch (error) {
      if (view !== requestNumber) return;
      if (error.status === 401) return lock("令牌无效，请重新输入。");
      if (error.status === 409) {
        status.textContent = "本事件的证据已更新。请刷新证据后再生成建议。";
        run.hidden = true;
      } else {
        status.textContent = error.status === 429 ? "模型正在处理其他任务，请稍后重试。" : "模型未返回有效建议，可重试或继续复核上方证据。";
      }
    } finally {
      run.disabled = false;
    }
  });
  if (d.model_status === "configured") el.append(run, status);
  else el.append(notice("本地模型未配置，可继续复核证据和历史建议。"));
  el.append(history, result);
  refreshHistory().catch((error) => {
    if (view !== requestNumber) return;
    if (error.status === 401) return lock("令牌无效，请重新输入。");
    history.replaceChildren(notice("分析历史暂时无法读取。"));
  });
  return el;
}

function render(d) {
  const summary = panel(d.device_name + " · BGP 邻居中断");
  const supported = d.mapping === "supported";
  summary.append(
    chips(
      badge(d.vrf + " / " + d.neighbor),
      badge(supported ? "端口映射已确认" : "端口映射待查", supported ? "good" : "warn"),
      badge(recovery[d.recovery] || "恢复情况未知"),
    ),
  );
  summary.append(
    node(
      "p",
      supported
        ? "同一 VRF 的直连路由与 LLDP 端口对相符，优先复核该上联。"
        : "接口与 BGP 状态分别列示。现有证据不足以将两者归为同一链路故障。",
    ),
  );
  const grid = node("div", undefined, "grid");
  const sources = new Map();
  grid.append(timeline(d, sources), topology(d, sources));
  $("detail").replaceChildren(summary, grid, config(d, sources), analysisPanel(d));
}
async function load() {
  const n = ++requestNumber;
  let target = "";
  try {
    target = decodeURIComponent(location.hash.slice(1));
    $("status").textContent = "";
    $("detail").replaceChildren(notice("正在读取证据…"));
    const rows = await request("/api/incidents");
    if (n !== requestNumber) return;
    $("access").hidden = true;
    $("workspace").hidden = false;
    $("lock").hidden = !token;
    if (!target && rows.length) {
      target = rows[0].id;
      history.replaceState(null, "", "#" + encodeURIComponent(target));
    }
    showList(rows, target);
    if (!target) {
      $("detail").replaceChildren(notice("当前没有可复核的 BGP 中断事件。"));
      return;
    }
    const data = await request("/api/incidents/" + encodeURIComponent(target));
    if (n === requestNumber) render(data);
  } catch (e) {
    if (n !== requestNumber) return;
    if (e.status === 401) {
      lock(token ? "令牌无效，请重新输入。" : "");
      return;
    }
    $("workspace").hidden = false;
    $("access").hidden = true;
    $("detail").replaceChildren(
      notice(e.status === 404 ? "该事件不存在或不在当前可见范围内。" : "证据读取失败，请刷新重试。"),
    );
  }
}
$("access").addEventListener("submit", (e) => {
  e.preventDefault();
  token = $("token").value;
  $("token").value = "";
  load();
});
$("refresh").addEventListener("click", load);
$("lock").addEventListener("click", () => lock());
window.addEventListener("hashchange", () => {
  if ($("access").hidden) load();
});
load();
