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
  // The source takes letter A so the diagram reads from the sender outwards, then named nodes by name.
  const ordered = [...flow.nodes].sort((a, b) => (b.role === "SOURCE") - (a.role === "SOURCE")
    || (a.display_name == null) - (b.display_name == null)
    || (a.display_name ?? a.device_id).localeCompare(b.display_name ?? b.device_id, "vi"));
  const positions = new Map(ordered.map((node, index) => [node.device_id, nodeLetter(index)]));
  const byId = new Map(flow.nodes.map((node) => [node.device_id, node]));
  // Tier = hops from the source along recorded links and assignments, so A → B → C reads top to bottom.
  // Targets the source has no recorded route to yet sit on the first target tier.
  const next = new Map();
  for (const edge of [...flow.links, ...flow.assignments]) {
    if (!next.has(edge.from)) next.set(edge.from, new Set());
    next.get(edge.from).add(edge.to);
  }
  const tiers = new Map(ordered.filter((node) => node.role === "SOURCE").map((node) => [node.device_id, 0]));
  const queue = [...tiers.keys()];
  while (queue.length) {
    const from = queue.shift();
    for (const to of next.get(from) ?? []) {
      if (!tiers.has(to) && byId.has(to)) {
        tiers.set(to, tiers.get(from) + 1);
        queue.push(to);
      }
    }
  }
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
      tier: tiers.get(node.device_id) ?? (node.role === "SOURCE" ? 0 : 1),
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
        const measuredLan = link.kind === "lan" && link.measured_at != null;
        const kind = { lan: "LAN", wan: "WAN", relay: "Relay" }[link.kind] ?? null;
        return {
          from: positions.get(link.from), to: positions.get(link.to), fromName: nodeNames.get(link.from),
          toName: nodeNames.get(link.to), kind,
          link: measuredLan ? edgeStatus.lan : kind ?? "Loại đường chưa đo",
          status: offline ? "error" : live ? "active" : measuredLan ? "lan" : "candidate",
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

function nodeLetter(index) {
  return index < 26 ? String.fromCharCode(65 + index) : "N" + (index + 1);
}

// Received bytes when the Node counts them, otherwise hash-verified bytes. Never guessed from assignments.
// Returns the bar fraction (null when unknown) and the label shown under it.
function share(node, total) {
  if (node.source) return { fraction: 1, text: "Tệp nguồn · 100%" };
  const own = node.progress?.verified_bytes;
  const counted = node.received != null ? ["received", node.received]
    : node.verified != null ? ["verified", node.verified] : own != null ? ["verified", own] : null;
  if (!total || !counted) return { fraction: null, text: "Chưa có số byte nhận" };
  const fraction = Math.min(1, Math.max(0, counted[1] / total));
  return {
    fraction, bytes: counted[1],
    text: format.format(Math.floor(fraction * 100)) + "% " + (counted[0] === "received" ? "đã nhận" : "đã xác minh"),
  };
}

function verification(node) {
  if (node.source) return "Tệp nguồn";
  return node.completed ? "Đã xác minh" : node.completed == null ? "Chưa rõ trạng thái xác minh" : "Chưa xác minh toàn tệp";
}

const SVG = "http://www.w3.org/2000/svg";

function icon(path) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("class", "rt-icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const line = document.createElementNS(SVG, "path");
  line.setAttribute("d", path);
  svg.append(line);
  return svg;
}

// UI Kit icons: "hard-drive" for the source, "monitor" for every other Node.
const sourceIcon = "M3 12h18M5 5h14l2 7v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-6zM7 16h.01M11 16h.01";
const deviceIcon = "M3 4h18v12H3zM8 20h8M12 16v4";

function bar(fraction, label) {
  const track = element("div", "flow-bar");
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-label", label);
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", "100");
  const fill = element("span");
  if (fraction == null) {
    track.dataset.unknown = "true";
    track.setAttribute("aria-valuetext", "Chưa có dữ liệu");
  } else {
    fill.style.width = (fraction * 100).toFixed(1) + "%";
    track.setAttribute("aria-valuenow", String(Math.floor(fraction * 100)));
  }
  track.append(fill);
  return track;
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

// Node cards shrink with the number of Nodes between these widths (UI Kit: 148px desktop, never below 117px;
// wider canvases keep 140px so the percentage line stays on one row). With more Nodes than fit on one
// row at the minimum width, a tier wraps to the next row and the canvas grows taller.
const NODE_MAX = 168;
const NODE_MIN = 140;
const NODE_MIN_MINI = 117;

function diagram(job, select, { mini = false } = {}) {
  const map = element("div", "flow-map");
  if (mini) map.classList.add("flow-mini");
  const lines = document.createElementNS(SVG, "svg");
  lines.setAttribute("class", "flow-lines");
  lines.setAttribute("aria-hidden", "true");
  const marker = document.createElementNS(SVG, "marker");
  const markerId = "flow-arrow-" + Math.random().toString(36).slice(2, 8);
  marker.id = markerId;
  marker.setAttribute("viewBox", "0 0 10 10");
  marker.setAttribute("refX", "9");
  marker.setAttribute("refY", "5");
  marker.setAttribute("markerWidth", "7");
  marker.setAttribute("markerHeight", "7");
  marker.setAttribute("orient", "auto-start-reverse");
  marker.setAttribute("markerUnits", "userSpaceOnUse");
  const tip = document.createElementNS(SVG, "path");
  tip.setAttribute("d", "M0 0L10 5L0 10z");
  tip.setAttribute("fill", "context-stroke");
  marker.append(tip);
  const defs = document.createElementNS(SVG, "defs");
  defs.append(marker);
  lines.append(defs);
  const labels = element("div", "flow-labels");
  labels.setAttribute("aria-hidden", "true");
  map.append(lines, labels);

  const nodes = new Map();
  for (const node of job.nodes) {
    const control = element(select ? "button" : "div", "flow-node");
    control.dataset.node = node.id;
    control.dataset.presence = node.presence;
    if (node.source) control.dataset.source = "true";
    if (node.completed) control.dataset.verified = "true";
    const head = element("div", "flow-node-head");
    const badge = element("span", "flow-node-icon");
    badge.append(icon(node.source ? sourceIcon : deviceIcon));
    const title = element("div", "flow-node-title");
    title.append(element("strong", null, node.name), element("span", null, node.role));
    title.title = node.name + " · " + node.role;
    head.append(badge, title);
    const amount = share(node, job.total);
    const foot = element("div", "flow-node-foot");
    foot.append(element("span", null, amount.text), element("span", "flow-node-id", node.id));
    control.append(head, bar(amount.fraction, "Tiến độ " + node.name), foot);
    if (!mini) {
      const status = element("small", "flow-node-status", presence[node.presence] + " · " + verification(node));
      control.append(status);
    }
    if (select) {
      control.type = "button";
      control.setAttribute("aria-pressed", "false");
      control.addEventListener("click", () => select(node, nodes));
    }
    nodes.set(node.id, control);
    map.append(control);
  }

  // Draws only route labels for small graphs; the route list below the canvas always names every route.
  const showLabels = !mini && job.routes.length <= 8;
  const edges = job.routes.map((route) => {
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("class", "flow-edge");
    path.dataset.status = route.status;
    path.dataset.active = String(route.animate);
    path.setAttribute("marker-end", "url(#" + markerId + ")");
    lines.append(path);
    const kind = route.kind ? route.kind + " · " : "";
    const label = showLabels ? element("span", "flow-edge-label", kind + route.from + " → " + route.to) : null;
    if (label) {
      label.dataset.status = route.status;
      labels.append(label);
    }
    return { route, path, label };
  });

  map.addEventListener("flow:layout", () => {
    const width = map.clientWidth;
    if (!width) return;
    const narrow = mini || width < 520;
    const pad = narrow ? 12 : 20;
    const gapX = narrow ? 16 : 28;
    const gapY = mini ? 36 : showLabels ? 84 : 64;
    const usable = width - 2 * pad;
    const least = narrow ? NODE_MIN_MINI : NODE_MIN;
    const columns = Math.max(1, Math.floor((usable + gapX) / (least + gapX)));
    const tierSizes = new Map();
    job.nodes.forEach((node) => tierSizes.set(node.tier, (tierSizes.get(node.tier) ?? 0) + 1));
    const widest = Math.min(columns, Math.max(...tierSizes.values()));
    const nodeWidth = Math.max(Math.min(NODE_MAX, (usable - (widest - 1) * gapX) / widest), Math.min(least, usable));
    for (const control of nodes.values()) control.style.width = nodeWidth + "px";
    const boxes = new Map();
    let top = pad;
    // Each tier is ordered by where its senders sit (barycenter) so children stay under their parent and
    // routes cross less, then split into balanced rows of at most `columns` cards, each row centered.
    const senders = new Map();
    for (const route of job.routes) {
      if (!senders.has(route.to)) senders.set(route.to, []);
      senders.get(route.to).push(route.from);
    }
    const anchor = (node) => {
      const placed = (senders.get(node.id) ?? []).map((id) => boxes.get(id)?.x).filter((x) => x != null);
      return placed.length ? placed.reduce((sum, x) => sum + x, 0) / placed.length : Infinity;
    };
    for (const tier of [...tierSizes.keys()].sort((a, b) => a - b)) {
      const members = job.nodes.filter((node) => node.tier === tier)
        .map((node, index) => ({ node, index, key: anchor(node) }))
        .sort((a, b) => a.key - b.key || a.index - b.index).map((entry) => entry.node);
      const count = Math.ceil(members.length / columns);
      const rows = Array.from({ length: count }, (_, r) => members.slice(
        Math.round(r * members.length / count), Math.round((r + 1) * members.length / count)));
      for (const row of rows) {
        const height = Math.max(...row.map((node) => nodes.get(node.id).offsetHeight));
        const span = row.length * nodeWidth + (row.length - 1) * gapX;
        let left = pad + Math.max(0, (usable - span) / 2);
        for (const node of row) {
          const control = nodes.get(node.id);
          control.style.left = left + "px";
          control.style.top = top + (height - control.offsetHeight) / 2 + "px";
          boxes.set(node.id, { x: left + nodeWidth / 2, y: top + height / 2, w: nodeWidth / 2, h: control.offsetHeight / 2 });
          left += nodeWidth + gapX;
        }
        top += height + gapY;
      }
    }
    const height = top - gapY + pad;
    map.style.height = height + "px";
    lines.setAttribute("viewBox", "0 0 " + width + " " + height);
    lines.setAttribute("width", String(width));
    lines.setAttribute("height", String(height));

    // Leave the card at its border so the arrow head stays visible.
    const exit = (box, dx, dy) => {
      const scale = Math.min(dx ? box.w / Math.abs(dx) : Infinity, dy ? box.h / Math.abs(dy) : Infinity);
      const length = Math.hypot(dx, dy) || 1;
      return [box.x + dx * scale + dx / length * 3, box.y + dy * scale + dy / length * 3];
    };
    for (const { route, path, label } of edges) {
      const a = boxes.get(route.from);
      const b = boxes.get(route.to);
      if (!a || !b) continue;
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const length = Math.hypot(dx, dy) || 1;
      // Bend routes between cards on the same row, and split the two directions of a pair apart.
      const paired = job.routes.some((other) => other.from === route.to && other.to === route.from);
      const sameRow = Math.abs(dy) < 1;
      const bend = (sameRow ? Math.min(60, 18 + length / 6) : 0) + (paired ? 16 : 0);
      const cx = (a.x + b.x) / 2 - dy / length * bend;
      const cy = (a.y + b.y) / 2 + dx / length * bend;
      const [x1, y1] = exit(a, cx - a.x, cy - a.y);
      const [x2, y2] = exit(b, cx - b.x, cy - b.y);
      path.setAttribute("d", `M${x1.toFixed(1)} ${y1.toFixed(1)}Q${cx.toFixed(1)} ${cy.toFixed(1)} ${x2.toFixed(1)} ${y2.toFixed(1)}`);
      if (label) {
        label.style.left = (0.25 * x1 + 0.5 * cx + 0.25 * x2) + "px";
        label.style.top = (0.25 * y1 + 0.5 * cy + 0.25 * y2) + "px";
      }
    }
    // Nudge labels apart (and off the cards) so two routes never print on top of each other.
    const placed = [...nodes.values()].map((control) => control.getBoundingClientRect());
    for (const { label } of edges) {
      if (!label) continue;
      for (let attempt = 0; attempt < 12; attempt++) {
        const box = label.getBoundingClientRect();
        const hit = placed.find((other) => box.left < other.right && other.left < box.right
          && box.top < other.bottom + 2 && other.top < box.bottom + 2);
        if (!hit) break;
        const step = attempt % 2 ? -(attempt + 1) : attempt + 1;
        label.style.left = parseFloat(label.style.left) + step * (box.width / 2 + 4) + "px";
      }
      placed.push(label.getBoundingClientRect());
    }
  });
  // Re-run the layout when the canvas width changes (window resize, sidebar, a hidden view shown again).
  let observedWidth = 0;
  new ResizeObserver(() => {
    if (map.clientWidth === observedWidth) return;
    observedWidth = map.clientWidth;
    map.dispatchEvent(new Event("flow:layout"));
  }).observe(map);
  return { map, nodes };
}

function legend() {
  const list = element("ul", "flow-legend");
  for (const [status, text] of [["active", edgeStatus.active], ["lan", edgeStatus.lan],
    ["candidate", edgeStatus.candidate], ["error", edgeStatus.error]]) {
    const item = element("li", null, text);
    item.dataset.status = status;
    list.append(item);
  }
  return list;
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
    const amount = share(node, job.total);
    const state = node.completed ? "Đã xác minh"
      : node.received == null ? (amount.fraction == null ? "Chưa có số byte nhận" : "Chưa xác minh toàn tệp")
        : node.received === job.total ? "Đã nhận đủ · chờ xác minh" : "Chưa nhận đủ";
    if (node.completed) row.dataset.verified = "true";
    const badge = element("span", "flow-node-icon");
    badge.append(icon(deviceIcon));
    const title = element("div", "flow-recipient-title");
    title.append(element("h3", null, node.name), element("span", null, state + " · " + presence[node.presence]));
    const percent = element("strong", "flow-recipient-percent",
      amount.fraction == null ? "—" : format.format(Math.floor(amount.fraction * 100)) + "%");
    const bytes = amount.bytes == null ? amount.text
      : amount.text + " · " + format.format(amount.bytes) + " / " + format.format(job.total) + " byte";
    row.append(badge, title, percent, bar(amount.fraction, "Tiến độ " + node.name), element("small", null, bytes));
    section.append(row);
  }
  return section;
}

// Builds the "Luồng truyền" view once. In live mode app.js calls update(jobs) after each /api/state poll.
// With `sample` the view shows the synthetic scenarios from preview/transfer-flow-demo.js instead.
export function mountTransferFlow({ sample = null } = {}) {
  const suffix = sample ? " mẫu" : "";
  // One sidebar entry owns both views: the static "Tiến độ" link becomes "Luồng truyền" and the
  // two views switch through a tab bar. Without this module the plain "Tiến độ" link stays.
  const navigation = document.querySelector('.side-nav a[href="#tien-do"]');
  navigation.href = "#luong-truyen";
  navigation.dataset.views = "luong-truyen tien-do";
  // Same icon size and stroke as the other sidebar links (UI Kit "activity").
  const activity = icon("M3 12h4l3-8 4 16 3-8h4");
  activity.setAttribute("width", "20");
  activity.setAttribute("height", "20");
  navigation.replaceChildren(activity, "Luồng truyền");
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
  overview.classList.add("dashboard-wide");
  const link = element("a", "rt-button", "Xem luồng truyền" + suffix);
  link.href = "#luong-truyen";
  const overviewBody = element("div", "rt-stack");
  overview.append(overviewBody, link);
  document.querySelector(".dashboard-panels").append(overview);

  // Same tab bar at the top of both views; hash links keep routing and notification targets intact.
  const tabLinks = [];
  for (const [id, label] of [["luong-truyen", "Luồng truyền"], ["tien-do", "Tiến độ"]]) {
    const bar = element("div", "rt-tabs flow-tabs");
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Luồng truyền và tiến độ");
    for (const [target, text] of [["luong-truyen", "Luồng truyền"], ["tien-do", "Tiến độ"]]) {
      const tab = element("a", "rt-tab", text);
      tab.href = "#" + target;
      tab.dataset.target = target;
      bar.append(tab);
      tabLinks.push(tab);
    }
    document.getElementById(id).querySelector(".view-header").after(bar);
  }
  const markTabs = () => {
    const current = location.hash === "#tien-do" ? "tien-do" : "luong-truyen";
    for (const tab of tabLinks) {
      if (tab.dataset.target === current) tab.setAttribute("aria-current", "page");
      else tab.removeAttribute("aria-current");
    }
  };
  markTabs();
  window.addEventListener("hashchange", markTabs);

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
    graph.append(full.map, legend());
    const routeList = element("ul", "flow-routes");
    routeList.setAttribute("aria-label", "Các tuyến của lượt truyền");
    for (const route of job.routes) {
      const linkLabel = route.status === "lan" ? route.link : route.link + " · " + edgeStatus[route.status];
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
    // Past six Nodes the canvas takes the full width so more cards fit per row; the inspector moves below.
    if (job.nodes.length > 6) layout.classList.add("flow-layout-wide");
    layout.append(graph, inspector);
    const history = panel("Sự kiện gần đây và khôi phục");
    const events = element("ol", "rt-list");
    job.events.forEach((event) => events.append(element("li", null, event)));
    if (!job.events.length) history.append(element("p", "rt-hint", "Chưa có sự kiện."));
    history.append(events);
    output.replaceChildren(summary, layout, recipientRows(job), history);
    full.nodes.get(focused)?.focus({ preventScroll: true });
    const mini = diagram(job, null, { mini: true });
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
