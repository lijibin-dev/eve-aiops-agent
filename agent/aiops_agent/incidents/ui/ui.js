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
async function get(path) {
  const response = await fetch(path, {
    cache: "no-store",
    headers: token ? { Authorization: "Bearer " + token } : {},
  });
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
function timeline(d) {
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
    el.append(details);
  }
  return el;
}
function endpoint(name, port) {
  const el = node("div", undefined, "endpoint");
  el.append(node("strong", name), node("code", port));
  return el;
}
function topology(d) {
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
      el.append(detail);
    }
  }
  return el;
}
function config(d) {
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
  grid.append(timeline(d), topology(d));
  $("detail").replaceChildren(summary, grid, config(d));
}
async function load() {
  const n = ++requestNumber;
  let target = "";
  try {
    target = decodeURIComponent(location.hash.slice(1));
    $("status").textContent = "";
    $("detail").replaceChildren(notice("正在读取证据…"));
    const rows = await get("/api/incidents");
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
    const data = await get("/api/incidents/" + encodeURIComponent(target));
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
