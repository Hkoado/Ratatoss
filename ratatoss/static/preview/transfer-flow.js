const MiB = 1024 * 1024;
const total = 64 * MiB;
const sampleTimes = ["00:10", "00:20", "00:35", "00:45", "01:05"];
const sampleJob = { id: "DEMO-129", filename: "ratatoss-demo-64MiB.bin", strategy: "PLARS" };
const names = { A: "Máy A", B: "Máy B", C: "Máy C", D: "Máy D" };
const format = new Intl.NumberFormat("vi-VN");
const presence = { online: "Đang kết nối", offline: "Mất kết nối", stale: "Dữ liệu đã cũ", unknown: "Chưa rõ kết nối" };
const edgeStatus = {
  active: "Đang truyền", lan: "LAN đã đo", candidate: "Tuyến tùy điều kiện", error: "Gián đoạn",
};
const phases = [
  {
    label: "B vừa nhận vừa chuyển tiếp",
    cPresence: "online", cReceived: 28, cVerified: 24,
    assignments: [["A", "B", 6, "running"], ["A", "C", 5, "running"], ["B", "C", 4, "running"]],
  },
  {
    label: "C mất kết nối",
    cPresence: "offline", cReceived: 28, cVerified: 24, error: "C mất kết nối trong lúc nhận batch 4.",
    assignments: [["A", "B", 6, "running"], ["A", "C", 5, "interrupted"], ["B", "C", 4, "interrupted"]],
  },
  {
    label: "C quay lại và đối chiếu kho",
    cPresence: "online", cReceived: 24, cVerified: 24, reconciling: true,
    assignments: [["A", "B", 6, "running"]],
  },
  {
    label: "C tiếp tục tải",
    cPresence: "online", cReceived: 40, cVerified: 32,
    assignments: [["A", "B", 6, "running"], ["B", "C", 5, "running"]],
  },
  {
    label: "C xác minh xong",
    cPresence: "online", cReceived: 64, cVerified: 64, cComplete: true,
    assignments: [["A", "B", 6, "running"]],
  },
];

const sampleRoutes = [
  ["A", "B"], ["A", "C"], ["B", "C"], ["C", "B"], ["A", "D"],
];

const eventKinds = [
  [["B", "BATCH_VERIFIED", 3]],
  [["C", "NODE_OFFLINE", 3]],
  [["C", "NODE_ONLINE", null], ["C", "BATCH_INVALIDATED", 3]],
  [["C", "INVENTORY_RECONCILED", null], ["C", "BATCH_VERIFIED", 3]],
  [["C", "FILE_VERIFIED", null]],
];

function sampleTime(index) {
  return "2026-12-01T04:" + sampleTimes[index] + "Z";
}

function sampleState(index) {
  const phase = phases[index];
  const asOf = sampleTime(index);
  const node = (id, connection, received, verified, held, complete = false, error = null) => ({
    device_id: id, display_name: names[id], role: id === "A" ? "SOURCE" : "TARGET",
    connection, updated_at: asOf, received_bytes: received * MiB, verified_bytes: verified * MiB,
    file_verified: complete, held_batches: Array.from({ length: held }, (_, i) => i),
    forwarding_batches: id === "A" ? [] : phase.assignments
      .filter(([from, , , state]) => from === id && state === "running").map(([, , batch]) => batch - 1), error,
  });
  const nodes = [
    node("A", "online", 64, 64, 8), node("B", "online", 48, 40, 5),
    node("C", phase.cPresence, phase.cReceived, phase.cVerified, phase.cVerified / 8,
      !!phase.cComplete, phase.error ? "PEER_OFFLINE" : null),
    node("D", "stale", 64, 56, 7),
  ];
  const targets = nodes.slice(1).map((n) => ({
    device_id: n.device_id,
    progress: {
      job_id: sampleJob.id, total_bytes: total, verified_bytes: n.verified_bytes, file_verified: n.file_verified,
      activity: [], connection: n.connection === "offline" ? "peer_offline" : "ok",
      rechecking: n.device_id === "C" && !!phase.reconciling,
      receipt: n.file_verified ? "sent" : "pending", eta: null, location: null,
      outcome: n.file_verified ? "complete" : "open",
    },
  }));
  return {
    job_id: sampleJob.id, file_name: sampleJob.filename, state: "OPEN",
    progress: { total_bytes: total, eta: null }, targets,
    transfer_flow: {
      as_of: asOf, strategy: sampleJob.strategy.toLowerCase(), nodes,
      assignments: phase.assignments.filter(([, , , state]) => state === "running")
        .map(([from, to, batch]) => ({
          assignment_id: [from, to, batch].join("-"), from, to, batch_index: batch - 1, state: "RUNNING",
        })),
      links: sampleRoutes.map(([from, to]) => ({ from, to, kind: null, measured_at: null, goodput_bps: null })),
      events: eventKinds.slice(0, index + 1).flatMap((entries, step) => entries.map(([deviceId, kind, batch], i) => ({
        event_id: String(step) + "-" + i, at: sampleTime(step), kind, device_id: deviceId, batch_index: batch, code: null,
      }))).reverse(),
    },
  };
}

const eventLabels = {
  NODE_OFFLINE: "mất kết nối", NODE_ONLINE: "quay lại", INVENTORY_RECONCILED: "đã đối chiếu kho",
  BATCH_INVALIDATED: "cần tải lại", BATCH_VERIFIED: "đã xác minh", FILE_VERIFIED: "đã xác minh toàn tệp",
};

const bytesText = (bytes) => bytes == null ? null : format.format(bytes) + " byte";
const timeText = (stamp) => stamp == null ? null : stamp.replace("T", " ").replace("Z", " UTC");

export function transferFlowView(job, { fresh = false } = {}) {
  const flow = job.transfer_flow;
  if (!flow) return null;
  const nodeNames = new Map(flow.nodes.map((node) => [node.device_id, node.display_name ?? node.device_id]));
  const positions = new Map(flow.nodes.map((node, index) => [node.device_id, ["A", "B", "C", "D"][index] ?? node.device_id]));
  const byId = new Map(flow.nodes.map((node) => [node.device_id, node]));
  const targetProgress = new Map((job.targets ?? []).map((target) => [target.device_id, target.progress]));
  const active = (entry) => entry.state === "RUNNING" && fresh && flow.as_of != null
    && [entry.from, entry.to].every((id) => byId.get(id)?.connection === "online");
  const nodes = flow.nodes.map((node) => {
    const sessions = (own, other, direction) => flow.assignments.filter((a) => a[own] === node.device_id && active(a))
      .map((a) => "Batch " + (a.batch_index + 1) + " " + direction + " " + nodeNames.get(a[other])).join(", ") || null;
    return {
      id: positions.get(node.device_id), name: nodeNames.get(node.device_id), source: node.role === "SOURCE",
      role: node.role === "SOURCE" ? "Nguồn" : node.forwarding_batches?.length ? "Đích · chuyển tiếp" : "Đích",
      presence: node.connection, received: node.received_bytes, verified: node.verified_bytes, completed: node.file_verified,
      batches: node.held_batches == null ? null : node.held_batches.map((batch) => batch + 1).join(", ") || "Không có batch",
      rx: sessions("to", "from", "từ"), tx: sessions("from", "to", "tới"), updated: timeText(node.updated_at),
      error: node.error === "PEER_OFFLINE" ? "Mất kết nối máy" : node.error, progress: targetProgress.get(node.device_id),
    };
  });
  const routes = new Map(flow.links.map((link) => [JSON.stringify([link.from, link.to]), { link, assignments: [] }]));
  for (const entry of flow.assignments) {
    const key = JSON.stringify([entry.from, entry.to]);
    if (!routes.has(key)) routes.set(key, { link: entry, assignments: [] });
    routes.get(key).assignments.push(entry);
  }
  return {
    id: job.job_id, filename: job.file_name, strategy: flow.strategy?.toUpperCase() ?? "Chưa có dữ liệu",
    total: job.progress.total_bytes, state: job.state, nodes,
    routes: Array.from(routes.values(), ({ link, assignments }) => {
      const offline = [link.from, link.to].some((id) => byId.get(id)?.connection === "offline");
      const live = assignments.some(active);
      return {
        from: positions.get(link.from), to: positions.get(link.to), fromName: nodeNames.get(link.from),
        toName: nodeNames.get(link.to), link: { lan: "LAN", wan: "WAN", relay: "Relay" }[link.kind] ?? "Loại đường chưa đo",
        status: offline ? "error" : live ? "active" : link.kind === "lan" && link.measured_at != null ? "lan" : "candidate",
        batches: assignments.map((entry) => entry.batch_index + 1), animate: live,
        goodput: link.goodput_bps == null ? "Goodput chưa đo" : "Goodput " + format.format(link.goodput_bps) + " bit/s",
      };
    }),
    events: flow.events.map((event) => {
      const name = nodeNames.get(event.device_id) ?? "Lượt truyền";
      const detail = event.batch_index == null ? name : name + " · Batch " + (event.batch_index + 1);
      return timeText(event.at) + " · " + detail + " " + (eventLabels[event.kind] ?? event.kind);
    }),
  };
}

function element(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function panel(title, className = "rt-card rt-stack") {
  const el = element("section", className);
  el.append(element("h2", null, title));
  return el;
}

function facts(entries) {
  const list = element("dl", "rt-facts");
  for (const [label, value] of entries) {
    list.append(element("dt", null, label), element("dd", null, value ?? "Chưa có dữ liệu"));
  }
  return list;
}

function diagram(job, select) {
  const map = element("div", "flow-map");
  const lines = element("div", "flow-lines");
  lines.setAttribute("aria-hidden", "true");
  map.append(lines);
  const nodes = new Map();
  for (const node of job.nodes) {
    const control = element(select ? "button" : "div", "flow-node");
    control.dataset.node = node.id;
    control.dataset.presence = node.presence;
    control.append(element("strong", null, node.name), element("span", null, node.role));
    if (select) {
      control.type = "button";
      control.setAttribute("aria-pressed", "false");
      control.append(element("span", null, node.received == null || !job.total ? "Chưa có số byte nhận"
          : format.format(node.received / job.total * 100) + "% đã nhận"),
        element("small", null, presence[node.presence]), element("small", null,
          node.source ? "Tệp nguồn" : node.completed ? "Đã xác minh"
            : node.completed == null ? "Chưa rõ trạng thái xác minh" : "Chưa xác minh toàn tệp"));
      control.addEventListener("click", () => select(node, nodes));
    }
    nodes.set(node.id, control);
    map.append(control);
  }
  for (const route of job.routes) {
    const line = element("span", "flow-edge");
    line.dataset.status = route.status;
    line.dataset.active = String(route.animate);
    lines.append(line);
    const layout = () => {
      if (!map.clientWidth) return;
      const center = (id) => {
        const n = nodes.get(id);
        return [n.offsetLeft + n.offsetWidth / 2, n.offsetTop + n.offsetHeight / 2];
      };
      const [x, y] = center(route.from);
      const [endX, endY] = center(route.to);
      const angle = Math.atan2(endY - y, endX - x);
      const offset = job.routes.some((other) => other.from === route.to && other.to === route.from) ? 6 : 0;
      line.style.left = (x - Math.sin(angle) * offset) + "px";
      line.style.top = (y + Math.cos(angle) * offset) + "px";
      line.style.width = Math.hypot(endX - x, endY - y) + "px";
      line.style.transform = "rotate(" + angle + "rad)";
    };
    map.addEventListener("flow:layout", layout);
  }
  return { map, nodes };
}

function drawInspector(inspector, node, job) {
  inspector.replaceChildren(element("h2", null, "Chi tiết " + node.name));
  const links = job.routes.filter((route) => route.from === node.id || route.to === node.id)
    .map((route) => route.fromName + " → " + route.toName + " (" + route.link + ")").join(", ");
  inspector.append(facts([
    ["Vai trò", node.role], ["Kết nối", presence[node.presence]], ["Liên kết", links],
    ["Đã nhận", bytesText(node.received)],
    ["Đã xác minh", bytesText(node.verified)], ["Batch đang giữ", node.batches],
    ["Phiên RX", node.rx], ["Phiên TX", node.tx], ["Lỗi", node.error],
    ["Mốc cập nhật", node.updated],
  ]));
}

function recipientRows(job) {
  const section = panel("Xác minh từng đích");
  for (const node of job.nodes.filter((node) => !node.source)) {
    const row = element("article", "flow-recipient");
    const state = node.completed ? "Đã xác minh" : node.received === job.total ? "Đã nhận đủ · chờ xác minh" : node.received == null ? "Chưa có số byte nhận" : "Chưa nhận đủ";
    row.append(element("h3", null, node.name + " · " + state));
    const body = element("div", "rt-transfer");
    row.append(body);
    if (node.progress) window.RatatossTransferUI.renderProgress(body, node.progress);
    else body.append(element("p", "rt-hint", "Chưa có dữ liệu tiến độ"));
    section.append(row);
  }
  return section;
}

export function mountTransferFlow() {
  const navigation = element("a");
  navigation.href = "#luong-truyen";
  // Same icon size and stroke as the other sidebar links (UI Kit "activity").
  const svg = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(svg, "svg");
  icon.setAttribute("class", "rt-icon");
  icon.setAttribute("width", "20");
  icon.setAttribute("height", "20");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("aria-hidden", "true");
  const line = document.createElementNS(svg, "path");
  line.setAttribute("d", "M3 12h4l3-8 4 16 3-8h4");
  icon.append(line);
  navigation.append(icon, "Luồng truyền");
  document.querySelector(".side-nav").append(navigation);
  document.querySelector(".node-shell").classList.add("flow-enabled");

  const view = element("section", "view", undefined);
  view.id = "luong-truyen";
  view.hidden = true;
  view.setAttribute("aria-labelledby", "flow-heading");
  const header = element("div", "view-header");
  const heading = element("h1", null, "Luồng truyền");
  heading.id = "flow-heading";
  heading.tabIndex = -1;
  const control = element("label", "rt-field", "Tình huống mẫu");
  const picker = element("select", "rt-input");
  phases.forEach((phase, index) => picker.add(new Option(phase.label, String(index))));
  control.append(picker);
  header.append(heading, control);
  const output = element("div", "rt-stack");
  const announcement = element("p", "rt-transfer-live");
  announcement.setAttribute("role", "status");
  view.append(header, announcement, output);
  document.querySelector(".content").append(view);

  const overview = panel("Luồng truyền mẫu");
  const link = element("a", "rt-button", "Xem luồng truyền mẫu");
  link.href = "#luong-truyen";
  const overviewBody = element("div", "rt-stack");
  overview.append(overviewBody, link);
  document.querySelector(".dashboard-panels").append(overview);
  const fromProgress = element("a", "rt-button", "Xem luồng truyền mẫu");
  fromProgress.href = "#luong-truyen";
  document.querySelector("#tien-do .view-header").append(fromProgress);

  let selected = "B";
  let diagrams = [];
  const relayout = () => diagrams.forEach((map) => map.dispatchEvent(new Event("flow:layout")));
  window.addEventListener("resize", relayout);
  window.addEventListener("hashchange", () => requestAnimationFrame(relayout));

  function render(index) {
    const job = transferFlowView(sampleState(index), { fresh: true });
    const recipients = job.nodes.filter((node) => !node.source);
    const percent = job.total && recipients.length && recipients.every((node) => node.received != null)
      ? format.format(Math.round(recipients.reduce((sum, node) => sum + node.received, 0)
        / (job.total * recipients.length) * 100)) + "%" : "Chưa có dữ liệu";
    const completed = recipients.filter((node) => node.completed).length;
    const summary = panel(job.filename);
    summary.append(element("p", "rt-hint", job.id + " · " + (bytesText(job.total) ?? "Chưa có dung lượng") + " · " + job.strategy + " · " + (job.state === "OPEN" ? "Đang chạy" : job.state)));
    const metrics = element("dl", "flow-metrics");
    for (const [title, value] of [["Đã nhận", percent], ["Đích đã xác minh", completed + " / " + recipients.length], ["ETA", "Chưa đo"]]) {
      const tile = element("div", "rt-card rt-metric");
      tile.append(element("dt", null, title), element("dd", null, value));
      metrics.append(tile);
    }
    summary.append(metrics);

    const graph = panel("Sơ đồ P2P");
    const inspector = panel("Chi tiết node");
    inspector.setAttribute("aria-live", "polite");
    const select = (node, controls) => {
      selected = node.id;
      for (const [id, button] of controls) button.setAttribute("aria-pressed", String(id === selected));
      drawInspector(inspector, node, job);
    };
    const full = diagram(job, select);
    graph.append(full.map);
    const routeList = element("ul", "flow-routes");
    routeList.setAttribute("aria-label", "Các tuyến của lượt truyền");
    for (const route of job.routes) {
      const linkLabel = route.status === "lan" ? edgeStatus.lan : route.link + " · " + edgeStatus[route.status];
      const text = route.fromName + " → " + route.toName + " · " + linkLabel
        + (route.batches.length ? " · Batch " + route.batches.join(", ") : "")
        + " · " + route.goodput;
      const row = element("li", null, text);
      row.dataset.status = route.status;
      routeList.append(row);
    }
    graph.append(routeList);
    const selectedNode = job.nodes.find((node) => node.id === selected) ?? job.nodes[0];
    if (selectedNode) select(selectedNode, full.nodes);
    const layout = element("div", "flow-layout");
    layout.append(graph, inspector);
    const history = panel("Sự kiện gần đây và khôi phục");
    const events = element("ol", "rt-list");
    job.events.forEach((event) => events.append(element("li", null, event)));
    history.append(events);
    output.replaceChildren(summary, layout, recipientRows(job), history);
    const mini = diagram(job);
    mini.map.classList.add("flow-mini");
    const average = element("dl", "rt-card rt-metric");
    average.append(element("dt", null, "Tiến độ trung bình"), element("dd", null, percent));
    overviewBody.replaceChildren(average, mini.map);
    diagrams = [full.map, mini.map];
    requestAnimationFrame(relayout);
    announcement.textContent = "Tình huống mẫu. " + phases[index].label + ". " + (job.events[0] ?? "");
  }

  picker.addEventListener("change", () => render(Number(picker.value)));
  render(0);
}
