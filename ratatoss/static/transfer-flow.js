/* UI-05 transfer-flow view (#129). Renders jobs[].transfer_flow from /api/state, or demo scenarios. */
const format = new Intl.NumberFormat("vi-VN");
const presence = { online: "Đang kết nối", offline: "Mất kết nối", stale: "Dữ liệu đã cũ", unknown: "Chưa rõ kết nối" };
const edgeStatus = {
  active: "Đang truyền", lan: "LAN đã đo", candidate: "Tuyến tùy điều kiện", error: "Gián đoạn",
};
const jobStates = {
  OPEN: "Đang chạy", UNPUBLISHED: "Chờ công bố", COMPLETE: "Hoàn tất", CANCELED: "Đã hủy", FAILED: "Không hoàn tất",
};

const eventLabels = {
  NODE_OFFLINE: "mất kết nối", NODE_ONLINE: "quay lại", INVENTORY_RECONCILED: "đã đối chiếu kho",
  BATCH_INVALIDATED: "cần tải lại", BATCH_VERIFIED: "đã xác minh", FILE_VERIFIED: "đã xác minh toàn tệp",
};

const bytesText = (bytes) => bytes == null ? null : format.format(bytes) + " byte";
const timeText = (stamp) => stamp == null ? null : stamp.replace("T", " ").replace("Z", " UTC");

export function transferFlowView(job, { fresh = false } = {}) {
  const flow = job.transfer_flow;
  if (!flow) return null;
  // A target only learns names of devices it is paired with; the rest arrive as null.
  const nodeNames = new Map(flow.nodes.map((node) => [node.device_id,
    node.display_name ?? "Thiết bị khác …" + node.device_id.slice(-6)]));
  // The source takes slot A so the diagram reads from the sender outwards, then named nodes by name.
  // Nodes past the fourth flow into extra rows.
  const ordered = [...flow.nodes].sort((a, b) => (b.role === "SOURCE") - (a.role === "SOURCE")
    || (a.display_name == null) - (b.display_name == null)
    || (a.display_name ?? a.device_id).localeCompare(b.display_name ?? b.device_id, "vi"));
  const positions = new Map(ordered.map((node, index) => [node.device_id, ["A", "B", "C", "D"][index] ?? "N" + index]));
  const byId = new Map(flow.nodes.map((node) => [node.device_id, node]));
  const targetProgress = new Map((job.targets ?? []).map((target) => [target.device_id, target.progress]));
  // On a receiving Node, file_verified is a boolean only for the viewer itself, so its own row uses job.progress.
  const own = job.role === "TARGET"
    ? flow.nodes.find((node) => node.role === "TARGET" && node.file_verified != null) : null;
  if (own && job.progress) targetProgress.set(own.device_id, job.progress);
  const active = (entry) => entry.state === "RUNNING" && fresh && flow.as_of != null
    && [entry.from, entry.to].every((id) => byId.get(id)?.connection === "online");
  const nodes = ordered.map((node) => {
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
    total: job.progress?.total_bytes ?? null, state: job.state, nodes,
    routes: Array.from(routes.values()).filter(({ link }) => byId.has(link.from) && byId.has(link.to))
      .map(({ link, assignments }) => {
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

// Received bytes when the Node counts them, otherwise hash-verified bytes. Never guessed from assignments.
function share(node, total) {
  if (!total) return "Chưa có số byte nhận";
  if (node.received != null) return format.format(node.received / total * 100) + "% đã nhận";
  if (node.verified != null) return format.format(Math.round(node.verified / total * 100)) + "% đã xác minh";
  return "Chưa có số byte nhận";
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
      control.append(element("span", null, share(node, job.total)),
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
    .map((route) => route.fromName + " → " + route.toName + " (" + route.link + ")").join(", ") || null;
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
    const state = node.completed ? "Đã xác minh"
      : node.received == null ? (node.verified == null ? "Chưa có số byte nhận" : "Chưa xác minh toàn tệp")
        : node.received === job.total ? "Đã nhận đủ · chờ xác minh" : "Chưa nhận đủ";
    row.append(element("h3", null, node.name + " · " + state));
    const body = element("div", "rt-transfer");
    row.append(body);
    if (node.progress) window.RatatossTransferUI.renderProgress(body, node.progress);
    else body.append(element("p", "rt-hint", "Chưa có dữ liệu tiến độ"));
    section.append(row);
  }
  return section;
}

// Builds the "Luồng truyền" view once. In live mode app.js calls update(jobs) after each /api/state poll.
// With `sample` the view shows the synthetic scenarios from preview/transfer-flow-demo.js instead.
export function mountTransferFlow({ sample = null } = {}) {
  const suffix = sample ? " mẫu" : "";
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
  const control = element("label", "rt-field", sample ? "Tình huống mẫu" : "Lượt truyền");
  const picker = element("select", "rt-input");
  control.append(picker);
  header.append(heading, control);
  const output = element("div", "rt-stack");
  const announcement = element("p", "rt-transfer-live");
  announcement.setAttribute("role", "status");
  view.append(header, announcement, output);
  document.querySelector(".content").append(view);

  const overview = panel("Luồng truyền" + suffix);
  const link = element("a", "rt-button", "Xem luồng truyền" + suffix);
  link.href = "#luong-truyen";
  const overviewBody = element("div", "rt-stack");
  overview.append(overviewBody, link);
  document.querySelector(".dashboard-panels").append(overview);
  const fromProgress = element("a", "rt-button", "Xem luồng truyền" + suffix);
  fromProgress.href = "#luong-truyen";
  document.querySelector("#tien-do .view-header").append(fromProgress);

  let selected = null;
  let diagrams = [];
  let drawnKey = null;
  let lastEvent = null;
  const relayout = () => diagrams.forEach((map) => map.dispatchEvent(new Event("flow:layout")));
  window.addEventListener("resize", relayout);
  window.addEventListener("hashchange", () => requestAnimationFrame(relayout));

  function empty(message) {
    if (drawnKey === message) return;
    drawnKey = message;
    diagrams = [];
    output.replaceChildren(element("p", "rt-card rt-hint", message));
    overviewBody.replaceChildren(element("p", "rt-hint", message));
  }

  function draw(job, note) {
    const key = JSON.stringify([job, selected]);
    if (key === drawnKey) return;
    drawnKey = key;
    // Keep keyboard focus on the same node when a new snapshot redraws the view.
    const focused = output.contains(document.activeElement) ? document.activeElement.dataset.node : undefined;
    const recipients = job.nodes.filter((node) => !node.source);
    const counted = recipients.length && recipients.every((node) => node.received != null) ? "received"
      : recipients.length && recipients.every((node) => node.verified != null) ? "verified" : null;
    const percent = job.total && counted
      ? format.format(Math.round(recipients.reduce((sum, node) => sum + node[counted], 0)
        / (job.total * recipients.length) * 100)) + "%" : "Chưa có dữ liệu";
    const completed = recipients.filter((node) => node.completed).length;
    const summary = panel(job.filename);
    summary.append(element("p", "rt-hint", job.id + " · " + (bytesText(job.total) ?? "Chưa có dung lượng") + " · "
      + job.strategy + " · " + (jobStates[job.state] ?? job.state)));
    const metrics = element("dl", "flow-metrics");
    for (const [title, value] of [[counted === "verified" ? "Đã xác minh" : "Đã nhận", percent],
      ["Đích đã xác minh", completed + " / " + recipients.length], ["ETA", "Chưa đo"]]) {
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
    if (!job.routes.length) routeList.append(element("li", null, "Chưa có tuyến nào được ghi nhận."));
    graph.append(routeList);
    const selectedNode = job.nodes.find((node) => node.id === selected)
      ?? job.nodes.find((node) => !node.source) ?? job.nodes[0];
    if (selectedNode) select(selectedNode, full.nodes);
    const layout = element("div", "flow-layout");
    layout.append(graph, inspector);
    const history = panel("Sự kiện gần đây và khôi phục");
    const events = element("ol", "rt-list");
    job.events.forEach((event) => events.append(element("li", null, event)));
    if (!job.events.length) history.append(element("p", "rt-hint", "Chưa có sự kiện."));
    history.append(events);
    output.replaceChildren(summary, layout, recipientRows(job), history);
    full.nodes.get(focused)?.focus({ preventScroll: true });
    const mini = diagram(job);
    mini.map.classList.add("flow-mini");
    const average = element("dl", "rt-card rt-metric");
    average.append(element("dt", null, "Tiến độ trung bình"), element("dd", null, percent));
    overviewBody.replaceChildren(element("p", "rt-hint", job.filename), average, mini.map);
    diagrams = [full.map, mini.map];
    requestAnimationFrame(relayout);
    // Announce only a new latest event so screen readers do not re-read every poll.
    const latest = (note ?? "") + "|" + (job.events[0] ?? "");
    if (latest !== lastEvent) {
      lastEvent = latest;
      announcement.textContent = (note ? "Tình huống mẫu. " + note + ". " : "") + (job.events[0] ?? "");
    }
  }

  if (sample) {
    sample.choices.forEach((label, index) => picker.add(new Option(label, String(index))));
    const show = () => {
      const index = Number(picker.value);
      draw(transferFlowView(sample.state(index), { fresh: true }), sample.choices[index]);
    };
    picker.addEventListener("change", show);
    show();
    return { update() {} };
  }

  let jobs = [];
  let pickerKey = "";
  function update(list) {
    jobs = list.filter((job) => job.transfer_flow);
    const key = JSON.stringify(jobs.map((job) => [job.job_id, job.file_name]));
    if (key !== pickerKey) {
      pickerKey = key;
      const current = picker.value;
      picker.replaceChildren(...jobs.map((job) => new Option(job.file_name || job.job_id, job.job_id)));
      const open = jobs.find((job) => job.state === "OPEN");
      picker.value = jobs.some((job) => job.job_id === current) ? current : (open ?? jobs[0])?.job_id ?? "";
    }
    control.hidden = jobs.length < 2;
    const job = jobs.find((item) => item.job_id === picker.value);
    if (!job) {
      empty("Chưa có lượt truyền nào có dữ liệu luồng. Sơ đồ hiện khi một lượt gửi giữa các thiết bị đã ghép bắt đầu.");
      return;
    }
    // The Node already marks nodes stale and drops assignments when its link to the controller is down.
    draw(transferFlowView(job, { fresh: job.state === "OPEN" }), null);
  }
  picker.addEventListener("change", () => {
    selected = null;
    update(jobs);
  });
  return { update };
}
