/* Node UI: reads /api/state and sends guarded actions over the loopback API. */
(() => {
  "use strict";

  const ui = () => window.RatatossTransferUI;
  const demoRequested = location.pathname.endsWith("/index.html")
    && new URLSearchParams(location.search).get("demo") === "paired-transfer";
  let demo = null;
  const request = (...args) => (demo ? demo.request(...args) : fetch(...args));
  const pending = new Map();
  const offerRoots = new Map();
  const progressRoots = new Map();
  let csrf = null;
  let peersKey = "";
  let lastState = null;
  let lastDirectState = null;
  let nodeReachable = null;
  let identity = null;
  let flow = null;
  let unreadNotifications = 0;

  const $ = (id) => document.getElementById(id);

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function say(text) {
    const status = $("trang-thai");
    if (status.textContent !== text) status.textContent = text;
  }

  const notificationKinds = {
    send: { label: "Gửi tệp", destination: "#tien-do" },
    receive: { label: "Nhận tệp", destination: "#nhan" },
    connection: { label: "Kết nối", destination: "#thiet-bi" },
  };
  const notificationLimit = 30;
  const notificationPreviewLimit = 10;
  const notificationTime = new Intl.DateTimeFormat("vi-VN", { hour: "2-digit", minute: "2-digit" });

  function setUnreadNotifications(count) {
    unreadNotifications = count;
    const badge = $("so-thong-bao");
    badge.hidden = count === 0;
    badge.textContent = String(count);
    $("mo-thong-bao").setAttribute("aria-label", count ? `Thông báo (${count} chưa đọc)` : "Thông báo");
  }

  function updateNotificationList(showAll = $("xem-tat-ca-thong-bao").getAttribute("aria-expanded") === "true") {
    const button = $("xem-tat-ca-thong-bao");
    const items = $("danh-sach-thong-bao").children;
    button.disabled = items.length <= notificationPreviewLimit;
    button.setAttribute("aria-expanded", String(showAll));
    button.textContent = showAll ? "Thu gọn" : "Xem tất cả thông báo";
    for (const [index, item] of Array.from(items).entries()) {
      item.hidden = !showAll && index >= notificationPreviewLimit;
    }
  }

  function notify(kind, title, detail, destination = notificationKinds[kind].destination) {
    const list = $("danh-sach-thong-bao");
    const item = element("li");
    const link = element("a");
    link.href = destination;
    const now = new Date();
    const time = element("time", null, notificationTime.format(now));
    time.dateTime = now.toISOString();
    link.append(element("span", "notification-kind", notificationKinds[kind].label),
      time, element("strong", null, title));
    if (detail) link.append(element("span", "rt-hint", detail));
    item.append(link);
    list.prepend(item);
    if (list.children.length > notificationLimit) list.lastElementChild.remove();
    list.hidden = false;
    $("chua-co-thong-bao").hidden = true;
    updateNotificationList();
    if ($("bang-thong-bao").hidden) setUnreadNotifications(Math.min(unreadNotifications + 1, notificationLimit));
  }

  function bindNotifications() {
    const button = $("mo-thong-bao");
    const panel = $("bang-thong-bao");
    const viewAll = $("xem-tat-ca-thong-bao");
    viewAll.addEventListener("click", () => updateNotificationList(viewAll.getAttribute("aria-expanded") === "false"));
    const setOpen = (open) => {
      panel.hidden = !open;
      button.setAttribute("aria-expanded", String(open));
      if (open) {
        setUnreadNotifications(0);
        updateNotificationList(false);
        $("danh-sach-thong-bao").scrollTop = 0;
      }
    };
    const dismissOutside = (event) => {
      if (!panel.hidden && !button.contains(event.target) && !panel.contains(event.target)) setOpen(false);
    };
    button.addEventListener("click", () => setOpen(panel.hidden));
    document.addEventListener("click", dismissOutside);
    document.addEventListener("focusin", dismissOutside);
    document.addEventListener("keydown", (event) => {
      if (panel.hidden || event.key !== "Escape") return;
      event.preventDefault();
      setOpen(false);
      button.focus();
    });
    panel.addEventListener("click", (event) => {
      const link = event.target.closest("a");
      if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      setOpen(false);
      if (location.hash === link.hash) showView(true);
    });
  }

  function trackNodeConnection(reachable) {
    if (reachable !== nodeReachable) {
      if (!reachable) notify("connection", "Mất kết nối với Node");
      else if (nodeReachable === false) notify("connection", "Đã kết nối lại với Node");
      nodeReachable = reachable;
    }
  }

  const pairNotifications = {
    CLAIMED: "Cần xác nhận ghép thiết bị",
    ACTIVE: "Đã ghép thiết bị",
    REVOKED: "Đã hủy ghép thiết bị",
    DECLINED: "Yêu cầu ghép bị từ chối",
    EXPIRED: "Phiên ghép đã hết hạn",
  };

  function trackPairNotifications(pairs, previous) {
    const prior = new Map(previous?.map((pair) => [pair.pair_id ?? pair.device_id, pair.state]));
    for (const pair of pairs) {
      const oldState = prior.get(pair.pair_id ?? pair.device_id);
      if (oldState === pair.state) continue;
      const needsConfirmation = pair.state === "CLAIMED" && !pair.confirmed_by_me;
      const title = pairNotifications[pair.state];
      const changed = oldState !== undefined || (previous && pair.state === "ACTIVE");
      if (title && (pair.state === "CLAIMED" ? needsConfirmation : changed)) {
        notify("connection", title, pair.peer_name || pair.display_name);
      }
    }
  }

  const transferOutcomes = {
    partial: "Chỉ một số thiết bị nhận được tệp",
    no_delivery: "Lượt gửi kết thúc mà chưa giao được tệp",
    canceled: "Đã hủy lượt gửi",
    closed: "Lượt nhận đã kết thúc",
  };

  function trackJobNotifications(job, prior, controller) {
    const { file_name: fileName, progress } = job;
    const sending = job.role === "SOURCE";
    const kind = sending ? "send" : "receive";
    const outcome = transferOutcomes[progress.outcome];
    if (progress.file_verified && !prior?.progress.file_verified) {
      notify(kind, sending ? "Đã gửi tệp thành công" : "Đã nhận và xác minh tệp", fileName, "#tien-do");
    } else if (!progress.file_verified && outcome && progress.outcome !== prior?.progress.outcome) {
      notify(kind, outcome, fileName, "#tien-do");
    } else if (job.error && job.error !== prior?.error) {
      notify(kind, "Truyền tệp gặp lỗi", `${fileName} · ${friendlyError(errorCode(job.error))}`, "#tien-do");
    } else if (progress.reason && progress.reason !== prior?.progress.reason) {
      notify(kind, "Truyền tệp gặp lỗi", `${fileName} · ${progress.reason}`, "#tien-do");
    } else if (sending && progress.outcome === "open"
      && (!prior || (prior.state === "UNPUBLISHED" && job.state !== prior.state))) {
      notify("send", job.state === "UNPUBLISHED" ? "Đã lưu tệp, đang chờ điều phối" : "Đã tạo lượt gửi", fileName);
    }

    const connectionIssue = {
      peer_offline: "Mất kết nối với thiết bị truyền tệp",
      ...(controller === "local" ? {
        controller_offline: sending ? "Mất kết nối điều phối lượt gửi" : "Mất kết nối với máy gửi",
      } : {}),
    };
    const connection = progress.connection;
    const oldConnection = prior?.progress.connection;
    if (progress.outcome !== "open" || oldConnection === connection) return;
    if (connectionIssue[connection]) notify("connection", connectionIssue[connection], fileName, "#tien-do");
    else if (connection === "ok" && connectionIssue[oldConnection]) {
      notify("connection", "Đã khôi phục kết nối truyền tệp", fileName, "#tien-do");
    }
  }

  function trackNotifications(state, previous) {
    const controller = state.device.controller;
    const oldController = previous?.device.controller;
    if (oldController === "online" && controller === "offline") {
      notify("connection", "Mất kết nối điều phối");
    } else if (oldController === "offline" && controller === "online") {
      notify("connection", "Đã kết nối với điều phối");
    }
    if (state.mode !== "paired") trackPairNotifications(state.pairs, previous?.pairs);

    const priorOffers = new Map(previous?.offers.map((offer) => [offer.offer_id, offer.state]));
    for (const offer of state.offers) {
      const oldState = priorOffers.get(offer.offer_id);
      if (offer.state === oldState) continue;
      const title = offer.state === "PENDING" ? "Có lời mời nhận tệp"
        : oldState === "PENDING" && {
          EXPIRED: "Lời mời nhận tệp đã hết hạn",
          REVOKED: "Lời mời nhận tệp đã bị thu hồi",
        }[offer.state];
      if (title) notify("receive", title, [offer.file_name, offer.source_name].filter(Boolean).join(" · "));
    }
    if (!previous) return;
    const priorJobs = new Map(previous.jobs.map((job) => [job.job_id, job]));
    for (const job of state.jobs) trackJobNotifications(job, priorJobs.get(job.job_id), controller);
  }

  // A sidebar entry may own several views (data-views), shown one at a time as tabs.
  const viewIds = (link) => (link.dataset.views || link.hash.slice(1)).split(" ");

  function showView(moveFocus = false) {
    if (moveFocus && location.hash === "#web-chinh") return;
    const links = [...document.querySelectorAll(".side-nav a")];
    const wanted = location.hash.slice(1);
    const current = links.find((link) => viewIds(link).includes(wanted)) || links[0];
    const shown = viewIds(current).includes(wanted) ? wanted : viewIds(current)[0];
    for (const link of links) {
      if (link === current) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
      for (const id of viewIds(link)) $(id).hidden = id !== shown;
    }
    if (moveFocus) {
      $(shown).querySelector("h1").focus({ preventScroll: true });
      window.scrollTo(0, 0);
    }
  }

  async function loadIdentity() {
    try {
      const response = await request("/api/identity", { credentials: "same-origin" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      identity = await response.json();
      const code = $("ma-nhan-dien");
      code.textContent = `Mã ${identity.identity_code}`;
      code.hidden = false;
      if (lastState) renderDevice(lastState.device);
    } catch {
      setTimeout(loadIdentity, 2000);
    }
  }

  async function session() {
    const response = await request("/api/session", { credentials: "same-origin" });
    csrf = (await response.json()).csrf_token;
  }

  async function post(path, body, uploadHeaders) {
    if (!demo && !csrf) await session();
    const options = {
      method: "POST",
      credentials: "same-origin",
      headers: demo ? {} : { "X-Ratatoss-CSRF": csrf },
    };
    if (uploadHeaders) {
      Object.assign(options.headers, uploadHeaders);
      options.body = body;
    } else if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    let response = await request(path, options);
    if (response.status === 403) {
      await session();
      options.headers["X-Ratatoss-CSRF"] = csrf;
      response = await request(path, options);
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data?.error?.message || data?.error?.code || `HTTP ${response.status}`);
      error.code = data?.error?.code;
      throw error;
    }
    return data;
  }

  function renderDevice(device) {
    $("ten-node").textContent = device.display_name || "Node cục bộ";
    const info = $("thiet-bi-thong-tin");
    info.replaceChildren();
    const list = element("dl", "rt-facts");
    const add = (label, value) => {
      list.append(element("dt", null, label), element("dd", null, value));
    };
    add("Tên", device.display_name || "Chưa đặt");
    add("Mã nhận diện", identity ? identity.identity_code : "Đang tải");
    add("Điều phối", device.controller === "local" ? "Cục bộ"
      : device.controller === "online" ? "Đã kết nối" : "Mất kết nối điều phối");
    add("Slot nhận", `${device.rx_active}/${device.rx_slots} đang dùng`);
    add("Slot gửi", `${device.tx_active}/${device.tx_slots} đang dùng`);
    add("Tuyến truyền", device.links.length ? device.links.join(", ") : "Chưa cấu hình");
    info.append(list);
    $("ghi-danh").hidden = device.controller === "local" || device.enrolled;
    $("ghep").hidden = Boolean(demo) || device.controller === "local" || !device.enrolled;
  }

  // Icon paths from Lucide (https://lucide.dev, ISC license), drawn with the shared .rt-icon stroke.
  const iconPaths = {
    "loader-circle": '<path d="M21 12a9 9 0 1 1-6.219-8.56"/>',
    hourglass: '<path d="M5 22h14"/><path d="M5 2h14"/>'
      + '<path d="M17 22v-4.172a2 2 0 0 0-.586-1.414L12 12l-4.414 4.414A2 2 0 0 0 7 17.828V22"/>'
      + '<path d="M7 2v4.172a2 2 0 0 0 .586 1.414L12 12l4.414-4.414A2 2 0 0 0 17 6.172V2"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/>'
      + '<path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    "circle-check": '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
    "circle-alert": '<circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    monitor: '<rect width="20" height="14" x="2" y="3" rx="2"/><path d="M8 21h8"/><path d="M12 17v4"/>',
    "layout-list": '<path d="M3 5h.01M3 12h.01M3 19h.01M8 5h13M8 12h13M8 19h13"/>',
    copy: '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/>'
      + '<path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
  };

  function icon(name, size = 18, className = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", `rt-icon ${className}`.trim());
    svg.setAttribute("width", size);
    svg.setAttribute("height", size);
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.innerHTML = iconPaths[name];
    return svg;
  }

  // A live status line for the pairing flow: the icon spins while the machines talk, waits
  // for the other side, shows the link once connected, and an alert only when something fails.
  const progressIcons = {
    busy: "loader-circle", wait: "hourglass", action: "link", done: "circle-check", error: "circle-alert",
  };

  function pairProgress(kind, text, detail) {
    const box = element("div", "pair-progress");
    box.dataset.kind = kind;
    const body = element("div", "pair-progress-body");
    body.append(element("strong", null, text));
    if (detail) body.append(element("span", "pair-progress-detail", detail));
    box.append(icon(progressIcons[kind], 20, "pair-progress-icon"), body);
    return box;
  }

  const pairStepNames = ["Mã ghép", "Kết nối", "Đối chiếu", "Đã ghép"];

  function pairSteps(current, failed) {
    const steps = element("ol", "pair-steps");
    steps.setAttribute("aria-label", "Các bước ghép");
    const last = pairStepNames.length - 1;
    pairStepNames.forEach((name, index) => {
      let state = "todo";
      if (index < current || (current === last && !failed)) state = "done";
      else if (index === current) state = failed ? "failed" : "current";
      const step = element("li");
      step.dataset.state = state;
      if (state === "current") step.setAttribute("aria-current", "step");
      const marker = element("span", "pair-step-marker");
      if (state === "done") marker.append(icon("check", 14));
      else if (state === "failed") marker.append(icon("circle-alert", 14));
      else marker.textContent = String(index + 1);
      step.append(marker, element("span", null, name));
      steps.append(step);
    });
    return steps;
  }

  async function copyText(text) {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch {
        // Fall back to a hidden textarea when the Clipboard API is blocked.
      }
    }
    const area = element("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    if (!copied) throw new Error("Trình duyệt chặn sao chép.");
  }

  // A pairing code with a copy button next to it, so the code can be pasted to the other machine.
  function pairCode(code) {
    const row = element("div", "pair-code-row");
    const button = element("button", "rt-button pair-copy");
    button.type = "button";
    const label = element("span", null, "Sao chép");
    button.append(icon("copy", 16), label);
    button.setAttribute("aria-label", "Sao chép mã ghép");
    let reset;
    button.addEventListener("click", () => act(async () => {
      await copyText(code);
      button.replaceChildren(icon("check", 16), label);
      label.textContent = "Đã sao chép";
      clearTimeout(reset);
      reset = setTimeout(() => {
        button.replaceChildren(icon("copy", 16), label);
        label.textContent = "Sao chép";
      }, 2000);
    }, "Đã sao chép mã ghép."));
    row.append(element("code", "rt-code", code), button);
    return row;
  }

  function remaining(expiresAtMs) {
    const seconds = Math.max(0, Math.ceil((expiresAtMs - Date.now()) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }

  // Returns [step, progress line] for a controller pair.
  function controllerPairProgress(pair) {
    if (pair.state === "OPEN") {
      return [0, pairProgress("wait", "Đang chờ máy kia nhập mã", "Gửi mã bên dưới cho máy kia.")];
    }
    if (pair.state === "CLAIMED" && pair.confirmed_by_me) {
      return [2, pairProgress("busy", "Đã xác nhận trên máy này", "Đang chờ máy kia xác nhận…")];
    }
    if (pair.state === "CLAIMED") {
      return [2, pairProgress("action", "Máy kia đã nhận mã", "So mã đối chiếu trên hai máy rồi xác nhận.")];
    }
    return [3, pairProgress("done", "Đã ghép")];
  }

  function renderPairs(pairs) {
    const list = $("danh-sach-ghep");
    const shown = pairs.filter((item) => ["OPEN", "CLAIMED", "ACTIVE"].includes(item.state));
    // Rebuild only on change so the spinner keeps turning and buttons keep focus between polls.
    const key = JSON.stringify(shown.map((pair) => [pair.pair_id, pair.state, pair.peer_name,
      pair.pair_code, pair.comparison_code, pair.confirmed_by_me]));
    if (list.dataset.key === key) return;
    list.dataset.key = key;
    list.replaceChildren();
    for (const pair of shown) {
      const item = element("li");
      const [step, progress] = controllerPairProgress(pair);
      item.append(element("strong", null, pair.peer_name || "Thiết bị chưa rõ"));
      if (pair.state !== "ACTIVE") item.append(pairSteps(step));
      item.append(progress);
      if (pair.pair_code) {
        item.append(element("p", null, "Mã ghép gửi cho máy kia:"), pairCode(pair.pair_code));
      }
      if (pair.state === "CLAIMED") {
        item.append(element("p", null, `Mã đối chiếu: ${pair.comparison_code}`));
        if (!pair.confirmed_by_me) {
          for (const [label, decision] of [["Xác nhận", "CONFIRM"], ["Từ chối", "REJECT"]]) {
            const control = element("button", "rt-button", label);
            control.type = "button";
            control.addEventListener("click", () => act(
              () => withBusy(control, () => post(`/api/pairs/${pair.pair_id}/decision`, { decision })),
              "Đã gửi quyết định ghép.",
            ));
            item.append(" ", control);
          }
        }
      }
      list.append(item);
    }
  }

  // Shows a spinner on the button while its request runs and blocks double clicks.
  async function withBusy(button, operation) {
    if (!button) return operation();
    const spinner = icon("loader-circle", 16, "rt-button-spinner");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.prepend(spinner);
    try {
      return await operation();
    } finally {
      spinner.remove();
      button.disabled = false;
      button.removeAttribute("aria-busy");
    }
  }

  function renderTargets(peers) {
    const key = JSON.stringify(peers.map(({ peer_device_id, peer_name, identity_code }) =>
      [peer_device_id, peer_name, identity_code]));
    if (key === peersKey) return;
    peersKey = key;
    const box = $("dich-gui");
    const checked = new Set([...box.querySelectorAll("input:checked")].map((input) => input.value));
    const list = element("div", "device-list");
    for (const pair of peers) {
      const label = element("label", "rt-choice device-row");
      const input = element("input", "rt-checkbox");
      input.type = "checkbox";
      input.name = "target";
      input.value = pair.peer_device_id;
      input.checked = checked.has(pair.peer_device_id);
      const name = element("span", "target-label");
      name.append(element("strong", null, pair.peer_name || "Thiết bị đã ghép"));
      const code = pair.identity_code || pair.peer_device_id.slice(-6);
      name.append(element("small", "rt-hint", `Mã ${code}`));
      label.append(icon("monitor", 20, "device-icon"), name, input);
      list.append(label);
    }
    if (!peers.length) list.append(element("p", "rt-hint", "Chưa có thiết bị đã ghép."));
    box.replaceChildren(element("legend", null, `Thiết bị đã ghép · ${peers.length}`), list);
  }

  // Receive screen: pick which paired device's offers to show. Offers keep their DOM nodes; only
  // `hidden` changes, so an open dialog and its focus survive a filter change or a poll.
  let offerFilter = "all";
  let receiveView = { peers: [], offers: [] };
  const filterRows = new Map();

  const offerGroup = (offer, peers) =>
    peers.find((peer) => peer.peer_name && peer.peer_name === offer.source_name)?.peer_device_id || "other";

  function applyOfferFilter() {
    const { peers, offers } = receiveView;
    const rows = [["all", "Tất cả", offers.filter((offer) => offer.state === "PENDING").length, null]];
    for (const peer of peers) {
      rows.push([peer.peer_device_id, peer.peer_name || "Thiết bị đã ghép",
        offers.filter((offer) => offer.state === "PENDING" && offerGroup(offer, peers) === peer.peer_device_id).length,
        peer.identity_code || peer.peer_device_id.slice(-6)]);
    }
    const others = offers.filter((offer) => offerGroup(offer, peers) === "other");
    if (others.length) rows.push(["other", "Máy khác", others.filter((offer) => offer.state === "PENDING").length, null]);
    if (!rows.some(([id]) => id === offerFilter)) offerFilter = "all";
    const list = $("nhan-may-ds");
    const ids = new Set(rows.map(([id]) => id));
    for (const [id, button] of filterRows) {
      if (!ids.has(id)) {
        button.remove();
        filterRows.delete(id);
      }
    }
    for (const [id, label, count, code] of rows) {
      let button = filterRows.get(id);
      if (!button) {
        button = element("button", "device-row device-filter");
        button.type = "button";
        const name = element("span", "target-label");
        name.append(element("strong"), element("small", "rt-hint"));
        button.append(icon(id === "all" ? "layout-list" : "monitor", 20, "device-icon"), name,
          element("span", "device-count"));
        button.addEventListener("click", () => {
          offerFilter = id;
          applyOfferFilter();
        });
        filterRows.set(id, button);
      }
      button.querySelector("strong").textContent = label;
      const small = button.querySelector("small");
      small.textContent = code ? `Mã ${code}` : "";
      small.hidden = !code;
      button.querySelector(".device-count").textContent = `${count} đang chờ`;
      button.setAttribute("aria-pressed", String(id === offerFilter));
    }
    const order = rows.map(([id]) => id).join("|");
    if (list.dataset.order !== order) {
      list.dataset.order = order;
      for (const [id] of rows) list.append(filterRows.get(id));
    }
    let visible = 0;
    for (const offer of offers) {
      const root = offerRoots.get(offer.offer_id);
      if (!root) continue;
      root.hidden = offerFilter !== "all" && offerGroup(offer, peers) !== offerFilter;
      if (!root.hidden) visible += 1;
    }
    $("nhan-loc-trong").hidden = visible > 0 || !offers.length;
  }

  function keyed(container, roots, id, key) {
    let root = roots.get(id);
    if (!root) {
      root = element("div", "rt-transfer-item");
      root.dataset.id = id;
      if (key) root.dataset[key] = id;
      roots.set(id, root);
      container.querySelector(":scope > .rt-hint")?.remove();
    }
    return root;
  }

  function prune(container, roots, ids, empty) {
    for (const [id, root] of roots) {
      if (!ids.has(id)) {
        root.remove();
        roots.delete(id);
      }
    }
    if (!roots.size && !container.querySelector(":scope > .rt-hint")) {
      container.append(element("p", "rt-card rt-hint", empty));
    }
  }

  function renderOffers(offers, peers = []) {
    const container = $("danh-sach-nhan");
    const ids = new Set();
    let next = container.firstElementChild;
    for (const offer of offers) {
      ids.add(offer.offer_id);
      const view = { ...offer, ...(pending.get(offer.offer_id) || {}) };
      const root = keyed(container, offerRoots, offer.offer_id);
      if (next?.parentElement !== container) next = null;
      if (root !== next && !root.querySelector("dialog[open]")) container.insertBefore(root, next);
      next = root.nextElementSibling;
      ui().renderOffer(root, view);
    }
    prune(container, offerRoots, ids, "Chưa có lượt gửi đến.");
    receiveView = { peers, offers };
    applyOfferFilter();
  }

  function renderJobs(jobs) {
    const container = $("danh-sach-tien-do");
    const ordered = [];
    for (const job of jobs) {
      const root = keyed(container, progressRoots, job.job_id, "jobId");
      ordered.push(root);
      if (!root.firstElementChild) {
        root.classList.add("rt-card");
        root.append(element("div", "job-header"), element("div", "job-relay"),
          element("div", "job-progress"), element("div", "job-delivery"), element("div", "job-targets"));
      }
      const [header, relay, body, delivery, targets] = root.children;
      header.replaceChildren(element("strong", null, job.file_name), " · ",
        job.role === "SOURCE" ? "Gửi đi" : "Nhận về");
      if (job.state === "UNPUBLISHED") header.append(element("p", "rt-hint", "Chưa công bố tới điều phối. Node sẽ thử lại."));
      if (job.error) header.append(element("p", "rt-hint", friendlyError(errorCode(job.error))));
      header.append(element("p", "rt-hint job-scheduler", schedulerLabel(job)));
      if (job.role === "SOURCE" && ["OPEN", "UNPUBLISHED"].includes(job.state)) {
        const cancel = element("button", "rt-button", "Hủy lượt gửi");
        cancel.type = "button";
        cancel.addEventListener("click", () => act(() => post(`/api/jobs/${job.job_id}/cancel`), "Đã hủy lượt gửi."));
        header.append(" ", cancel);
      }
      renderRelay(relay, job);
      ui().renderProgress(body, job.progress);
      renderDeliveryRetry(delivery, job);
      renderTargetProgress(targets, job);
    }
    prune(container, progressRoots, new Set(jobs.map((job) => job.job_id)), "Chưa có lượt truyền.");
    let next = container.firstElementChild;
    for (const root of ordered) {
      // Reorder siblings around an open dialog so its modal state and focus survive.
      if (root !== next && !root.querySelector("dialog[open]")) container.insertBefore(root, next);
      next = root.nextElementSibling;
    }
  }

  const schedulers = { PLARS: "PLARS", fixed: "cố định" };
  // Why a fixed schedule runs although a PLARS profile exists. Codes only; an unknown code adds nothing.
  const schedulerNotes = {
    PLARS_CONFIG_INVALID: "cấu hình PLARS không hợp lệ",
    PLARS_CONFIG_UNREADABLE: "không đọc được cấu hình PLARS",
  };

  function schedulerLabel(job) {
    const name = schedulers[job.scheduler] ?? "không xác định";
    const note = job.scheduler === "fixed" && Object.hasOwn(schedulerNotes, job.scheduler_note)
      ? ` (${schedulerNotes[job.scheduler_note]})` : "";
    return `Lập lịch: ${name}${note}`;
  }

  function errorCode(error) {
    return typeof error === "string" ? error : error?.code ?? null;
  }

  function renderDeliveryRetry(box, job) {
    if (box.dataset.saving) return;
    const mode = !job.can_retry_delivery ? ""
      : job.role === "TARGET" && errorCode(job.error) === "NO_SPACE" ? "space" : "name";
    if (box.dataset.mode === mode && (box.firstElementChild || !mode)) return;
    box.dataset.mode = mode;
    box.replaceChildren();
    if (!mode) return;
    if (mode === "space") {
      renderSpaceRetry(box, job);
      return;
    }

    const form = element("form", "rt-stack");
    const label = element("label", "rt-field", "Tên tệp mới");
    const fileName = element("input", "rt-input");
    fileName.type = "text";
    fileName.required = true;
    fileName.maxLength = 255;
    label.append(fileName);
    const actions = element("div", "rt-actions");
    const save = element("button", "rt-button rt-button-primary", "Lưu lại");
    save.type = "submit";
    actions.append(save);
    const error = element("p", "rt-hint");
    error.setAttribute("role", "alert");
    error.hidden = true;
    form.append(label, element("p", "rt-hint", "Tệp sẽ được lưu trong thư mục nhận ban đầu."), actions, error);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      box.dataset.saving = "1";
      save.disabled = true;
      error.hidden = true;
      await act(() => post(`/api/jobs/${job.job_id}/retry-delivery`, { file_name: fileName.value }),
        "Đã lưu tệp với tên mới.", (message) => {
          error.textContent = message;
          error.hidden = false;
          save.disabled = false;
          fileName.focus();
        });
      delete box.dataset.saving;
    });
    box.append(form);
  }

  // NO_SPACE keeps the original name and folder: retry with an empty file_name once space is freed.
  function renderSpaceRetry(box, job) {
    const save = element("button", "rt-button rt-button-primary", "Thử lưu lại");
    save.type = "button";
    const error = element("p", "rt-hint");
    error.setAttribute("role", "alert");
    error.hidden = true;
    save.addEventListener("click", async () => {
      if (save.disabled) return;
      box.dataset.saving = "1";
      save.disabled = true;
      error.hidden = true;
      await act(() => post(`/api/jobs/${job.job_id}/retry-delivery`, { file_name: "" }),
        "Đã gửi yêu cầu lưu lại tệp.", (message) => {
          error.textContent = message;
          error.hidden = false;
        });
      save.disabled = false;
      delete box.dataset.saving;
    });
    const actions = element("div", "rt-actions");
    actions.append(save);
    box.append(element("p", "rt-hint", "Giải phóng chỗ trống ở vị trí lưu rồi thử lưu lại. "
      + "Tệp giữ nguyên tên và thư mục nhận ban đầu."), actions, error);
  }

  const relayReasons = {
    NO_DIRECT_ROUTE: "Không có tuyến trực tiếp được cấu hình tới máy này.",
    DIRECT_PATH_UNAVAILABLE: "Hai máy không thiết lập được kết nối trực tiếp.",
    TRANSPORT_TIMEOUT: "Các lần thử trực tiếp hết thời gian.",
    LEASE_EXPIRED: "Các lần thử trực tiếp hết hạn trước khi hoàn tất.",
    NO_PROGRESS: "Đã lâu chưa xác minh được phần mới của tệp.",
  };

  // One notification per invitation wave, also across reloads (issue #179).
  const relayNoticeKey = "ratatoss.relay-invitations-notified";
  const relayNoticeLimit = 100;
  const notifiedRelayInvitations = new Set();
  function relayNoticeSeen() {
    try {
      const seen = JSON.parse(localStorage.getItem(relayNoticeKey) || "[]");
      return Array.isArray(seen) ? seen : [];
    } catch {
      return [];
    }
  }
  function notifyRelayInvitation(job) {
    if (job.relay_invitation_id === null || job.relay_invitation_id === undefined) return;
    const id = `${job.job_id}:${job.relay_invitation_id}`;
    const seen = relayNoticeSeen();
    if (seen.includes(id) || notifiedRelayInvitations.has(id)) return;
    try {
      localStorage.setItem(relayNoticeKey, JSON.stringify([...seen, id].slice(-relayNoticeLimit)));
    } catch {
      // Without storage the in-memory list below still avoids repeats until reload.
    }
    notifiedRelayInvitations.add(id);
    notify("receive", "Cần xác nhận chuyển đường truyền", job.file_name);
  }

  // Rebuild only when the proposal changes so an open dialog keeps its step and focus.
  function renderRelay(box, job) {
    const proposal = job.role === "TARGET" ? job.relay_proposal : null;
    const key = proposal
      ? `${proposal.relay_profile}|${proposal.reason}|${proposal.confirmed}|${job.relay_invitation_id ?? ""}` : "";
    if (box.dataset.key === key) return;
    box.dataset.key = key;
    box.replaceChildren();
    if (!proposal) return;
    if (proposal.confirmed) {
      box.append(element("p", "rt-hint", `Đã xác nhận chuyển qua đường ${proposal.relay_profile}.`));
      return;
    }
    notifyRelayInvitation(job);
    const title = proposal.reason === "NO_PROGRESS"
      ? "Đang chờ thêm dữ liệu" : "Chưa thiết lập được đường trực tiếp";
    box.append(element("p", null, title),
      element("p", "rt-hint", relayReasons[proposal.reason] || `Lý do: ${proposal.reason}`));
    const open = element("button", "rt-button", "Chuyển đường truyền");
    open.type = "button";
    const dialog = element("dialog", "rt-dialog rt-stack");
    dialog.append(element("p", null, `Đường được đề nghị: ${proposal.relay_profile}. Dữ liệu còn thiếu `
      + "sẽ đi qua máy chủ chuyển tiếp. Các phần đã xác minh được giữ nguyên."));
    const confirm = element("button", "rt-button rt-button-primary", "Xác nhận chuyển");
    confirm.type = "button";
    const wait = element("button", "rt-button", "Tiếp tục chờ");
    wait.type = "button";
    wait.addEventListener("click", () => {
      dialog.close();
      open.focus();
    });
    confirm.addEventListener("click", () => {
      dialog.close();
      act(() => post(`/api/offers/${job.offer_id}/relay`, { relay_profile: proposal.relay_profile }),
        "Đã xác nhận chuyển đường truyền.");
    });
    const actions = element("div", "rt-actions");
    actions.append(confirm, wait);
    dialog.append(actions);
    open.addEventListener("click", () => {
      dialog.showModal();
      confirm.focus();
    });
    box.append(open, dialog);
  }

  const targetStates = {
    PENDING: "Chờ đồng ý",
    ACCEPTED: "Đã đồng ý",
    VERIFIED: "Đã xác minh",
    FAILED: "Không hoàn tất",
    DECLINED: "Từ chối",
    EXPIRED: "Hết hạn",
    REVOKED: "Đã thu hồi",
    WITHDRAWN: "Đã rút",
    CANCELED: "Đã hủy",
  };

  function renderTargetProgress(box, job) {
    const targets = job.role === "SOURCE" ? job.targets || [] : [];
    const seen = new Set();
    for (const target of targets) {
      seen.add(target.device_id);
      let item = box.querySelector(`[data-device="${CSS.escape(target.device_id)}"]`);
      if (!item) {
        item = element("div", "job-target");
        item.dataset.device = target.device_id;
        item.append(element("p", "job-target-name"), element("div", "job-target-progress"));
        box.append(item);
      }
      const name = item.querySelector(".job-target-name");
      name.textContent = target.device_name || "Thiết bị nhận";
      if (target.identity_code) name.append(" · ", target.identity_code);
      const status = targetStates[target.state];
      if (status) name.append(" · ", status);
      if (target.relay === "WAITING_CONFIRMATION") name.append(" · Chờ máy nhận xác nhận chuyển đường truyền");
      ui().renderProgress(item.querySelector(".job-target-progress"), target.progress);
    }
    for (const item of [...box.children]) {
      if (!seen.has(item.dataset.device)) item.remove();
    }
  }

  let dropTouched = false;
  let overviewJob = null;
  let overviewArgs = null;

  function renderOverview(peers, offers, jobs) {
    $("luot-truyen-dang-mo").textContent = jobs.filter((job) => job.progress.outcome === "open").length;
    $("so-thiet-bi-da-ghep").textContent = peers.length;
    $("loi-moi-dang-cho").textContent = offers.filter((offer) => offer.state === "PENDING").length;
    $("luot-truyen-da-xac-minh").textContent = jobs.filter((job) => job.progress.file_verified).length;

    $("tong-quan-so-cap-ghep").textContent = peers.length;
    const drop = $("tong-quan-cap-ghep");
    // A short list starts open and a long one folded; once the user toggles it, polls leave it alone.
    if (!dropTouched && drop.open !== peers.length <= 3) drop.open = peers.length <= 3;
    const overviewPeers = $("tong-quan-thiet-bi");
    const overviewKey = JSON.stringify(peers.map((peer) => [peer.peer_device_id, peer.peer_name]));
    if (overviewPeers.dataset.key !== overviewKey) {
      overviewPeers.dataset.key = overviewKey;
      if (peers.length) {
        const list = element("ul", "rt-list");
        for (const peer of peers) list.append(element("li", null, peer.peer_name || peer.peer_device_id));
        overviewPeers.replaceChildren(list);
      } else {
        overviewPeers.replaceChildren(element("p", "rt-hint", "Chưa có thiết bị đã ghép."));
      }
    }

    const picker = $("tong-quan-luot");
    const pickerKey = JSON.stringify(jobs.map((job) => [job.job_id, job.file_name, job.role]));
    $("tong-quan-chon-luot").hidden = jobs.length < 2;
    if (picker.dataset.key !== pickerKey) {
      picker.dataset.key = pickerKey;
      picker.replaceChildren(...jobs.map((job) => {
        const option = element("option", null, `${job.file_name} · ${job.role === "SOURCE" ? "Gửi đi" : "Nhận về"}`);
        option.value = job.job_id;
        return option;
      }));
    }
    if (!jobs.some((job) => job.job_id === overviewJob)) overviewJob = jobs[0]?.job_id ?? null;
    if (overviewJob !== null) picker.value = overviewJob;
    const overviewProgress = $("tong-quan-tien-do");
    const recent = jobs.find((job) => job.job_id === overviewJob);
    const filename = $("tong-quan-ten-tep");
    filename.hidden = !recent;
    filename.textContent = recent?.file_name || "";
    if (recent) {
      ui().renderProgress(overviewProgress, recent.progress);
    } else {
      overviewProgress.replaceChildren(element("p", "rt-hint", "Chưa có lượt truyền."));
    }
    overviewArgs = [peers, offers, jobs];
  }

  function render(state) {
    trackNotifications(state, lastState);
    lastState = state;
    const pairs = state.mode === "paired" ? state.pairs.map((pair) => ({
      ...pair, peer_device_id: pair.device_id, peer_name: pair.display_name,
    })) : state.pairs;
    const peers = pairs.filter((pair) => pair.state === "ACTIVE" && pair.peer_device_id);
    renderOverview(peers, state.offers, state.jobs);
    renderDevice(state.device);
    renderPairs(pairs);
    renderTargets(peers);
    renderOffers(state.offers, peers);
    renderJobs(state.jobs);
    flow?.update(state.jobs);
  }

  async function refresh() {
    let response;
    try {
      response = await request("/api/state", { credentials: "same-origin" });
      const state = await response.json();
      trackNodeConnection(response.ok || state?.error?.code === "NODE_NOT_CONFIGURED");
      if (!response.ok) {
        say(state?.error?.message || "Node chưa sẵn sàng.");
      } else {
        render(state);
        if ($("trang-thai").dataset.sticky !== "1") {
          const derpBlocked = state.device.error === "DERP_UNREACHABLE";
          say(demo ? "Dữ liệu mô phỏng" : derpBlocked ? friendlyError(state.device.error)
            : ["online", "local"].includes(state.device.controller)
              ? "Node đang chạy." : "Mất kết nối điều phối. Node sẽ thử lại.");
        }
      }
    } catch {
      if (!response?.ok) trackNodeConnection(false);
      say("Không đọc được trạng thái Node.");
    }
    setTimeout(refresh, 1000);
  }

  const directStatus = {
    WAITING_PEER: "Đang chờ máy kia nhập mã",
    EXCHANGING: "Đang trao thông tin ghép",
    CONFIRM: "So sáu chữ số trên hai máy rồi xác nhận",
    ACTIVE: "Đã ghép",
    REJECTED: "Đã từ chối",
    EXPIRED: "Đã hết hạn",
    FAILED: "Không ghép được",
    CANCELED: "Đã hủy",
  };
  const directTerminal = ["ACTIVE", "REJECTED", "EXPIRED", "FAILED", "CANCELED"];

  function trackDirectNotifications(state) {
    trackPairNotifications(state.pairs, lastDirectState?.pairs);
    const session = state.session;
    const previous = lastDirectState?.session;
    if (session?.id === previous?.id && session?.status === previous?.status) return;
    if (session?.status === "CONFIRM" && session.local_decision === "PENDING") {
      notify("connection", "Cần xác nhận ghép thiết bị", session.peer?.display_name);
    } else if (lastDirectState && session && directTerminal.includes(session.status)
      && session.status !== "ACTIVE") {
      notify("connection", directStatus[session.status], session.peer?.display_name || session.error?.message);
    }
  }

  // The device name is required before opening or joining a session: flag the field in red,
  // say why next to it and move focus there instead of only failing in the status line.
  function setNameError(show) {
    const input = $("ten-ghep");
    $("ten-ghep-loi").hidden = !show;
    if (show) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
  }

  function pairingName() {
    const input = $("ten-ghep");
    const name = input.value.trim();
    if (!name) {
      setNameError(true);
      input.focus();
      throw new Error("Nhập tên thiết bị này trước.");
    }
    setNameError(false);
    return name;
  }

  const directStep = { WAITING_PEER: 0, EXCHANGING: 1, CONFIRM: 2, ACTIVE: 3 };

  // Returns [kind, title, detail] for the live progress line of a direct session.
  function directProgress(session) {
    const peer = session.peer?.display_name;
    switch (session.status) {
      case "WAITING_PEER":
        return ["wait", "Đang chờ máy kia nhập mã", "Gửi mã bên dưới cho máy kia."];
      case "EXCHANGING":
        return session.role === "opener"
          ? ["busy", "Máy kia đã nhận mã", "Đang kết nối và trao thông tin ghép…"]
          : ["busy", "Đã gửi mã cho máy kia", "Đang kết nối và trao thông tin ghép…"];
      case "CONFIRM":
        if (session.local_decision === "CONFIRM") {
          return ["busy", "Đã xác nhận trên máy này", `Đang chờ ${peer || "máy kia"} xác nhận…`];
        }
        return ["action", demo ? "Xác nhận ghép thiết bị mẫu" : "Đã kết nối với máy kia",
          session.peer_decision === "CONFIRM"
            ? "Máy kia đã xác nhận. So sáu chữ số rồi xác nhận trên máy này."
            : "So sáu chữ số trên hai máy rồi xác nhận."];
      case "ACTIVE":
        return ["done", peer ? `Đã ghép với ${peer}` : "Đã ghép", null];
      default:
        return ["error", directStatus[session.status] || session.status, session.error?.message || null];
    }
  }

  function renderDirectSession(session) {
    const box = $("phien-ghep");
    if (!session) {
      box.replaceChildren();
      delete box.dataset.key;
      return;
    }
    // Keep the same nodes between polls: only the countdown ticks, so the spinner does not
    // restart, focus stays on the buttons and the live region does not repeat itself.
    const key = JSON.stringify([session.id, session.status, session.role, session.code, session.digits,
      session.local_decision, session.peer_decision, session.peer?.device_id, session.error?.code]);
    if (box.dataset.key === key) {
      const timer = box.querySelector(".pair-timer");
      if (timer) timer.textContent = `Mã hết hạn sau ${remaining(session.expires_at_ms)}`;
      return;
    }
    // A failed session marks the step it stopped at, remembered from the previous render.
    const reached = directStep[session.status];
    const step = reached ?? (box.dataset.session === session.id ? Number(box.dataset.step || 0) : 0);
    box.dataset.key = key;
    box.dataset.session = session.id;
    box.dataset.step = String(step);
    box.replaceChildren();
    const [kind, title, detail] = directProgress(session);
    box.append(pairSteps(step, reached === undefined), pairProgress(kind, title, detail));
    if (session.code) {
      const countdown = element("span", "pair-timer", `Mã hết hạn sau ${remaining(session.expires_at_ms)}`);
      countdown.setAttribute("role", "timer");
      box.append(element("p", null, "Gửi mã này cho máy kia:"), pairCode(session.code), countdown);
    }
    if (session.peer) {
      const facts = element("dl", "rt-facts");
      facts.append(
        element("dt", null, "Máy kia"), element("dd", null, session.peer.display_name),
        element("dt", null, "Mã nhận diện"), element("dd", null, session.peer.identity_code),
      );
      if (session.digits) facts.append(element("dt", null, "Sáu chữ số đối chiếu"), element("dd", "rt-code", session.digits));
      box.append(facts);
    }
    const actions = element("div", "rt-actions");
    if (session.status === "CONFIRM") {
      if (session.local_decision === "PENDING") {
        for (const [label, decision] of [["Xác nhận", "CONFIRM"], ["Từ chối", "REJECT"]]) {
          const control = element("button", decision === "CONFIRM" ? "rt-button rt-button-primary" : "rt-button", label);
          control.type = "button";
          control.addEventListener("click", () => act(
            () => withBusy(control, () => post("/api/device-pairing/decision", { session: session.id, decision }))
              .then(renderDirect),
            decision === "CONFIRM" ? "Đã xác nhận. Chờ máy kia." : "Đã từ chối ghép.",
          ));
          actions.append(control);
        }
      }
    }
    if (!directTerminal.includes(session.status)) {
      const cancel = element("button", "rt-button", "Hủy phiên ghép");
      cancel.type = "button";
      cancel.addEventListener("click", () => act(
        () => withBusy(cancel, () => post("/api/device-pairing/cancel", { session: session.id })).then(renderDirect),
        "Đã hủy phiên ghép."));
      actions.append(cancel);
    }
    if (actions.children.length) box.append(actions);
  }

  function renderDirect(state) {
    trackDirectNotifications(state);
    lastDirectState = state;
    $("ghep-truc-tiep").hidden = false;
    $("the-cap-ghep").hidden = false;
    renderDirectSession(state.session);
    const list = $("cap-ghep-truc-tiep");
    const key = JSON.stringify(state.pairs.map(({ device_id, display_name, identity_code, state }) =>
      [device_id, display_name, identity_code, state]));
    if (list.dataset.key === key) return;
    list.dataset.key = key;
    list.replaceChildren();
    const active = state.pairs.filter((item) => item.state === "ACTIVE");
    $("so-cap-ghep").textContent = active.length;
    $("tab-so-cap-ghep").textContent = active.length;
    for (const pair of active) {
      const item = element("li", "paired-row");
      const name = element("div", "paired-name");
      name.append(element("strong", null, pair.display_name), element("span", "rt-hint", pair.identity_code));
      item.append(name);
      const revoke = element("button", "rt-button", "Hủy ghép");
      revoke.type = "button";
      revoke.addEventListener("click", () => {
        const dialog = $("xac-nhan-huy-ghep");
        $("huy-ghep-ten").textContent = pair.display_name;
        dialog.querySelector("form").onsubmit = (event) => {
          event.preventDefault();
          dialog.close();
          if (event.submitter?.value === "revoke") {
            act(() => post(`/api/device-pairs/${pair.device_id}/revoke`).then((result) => {
              const moveFocus = document.activeElement === revoke;
              renderDirect(result);
              if (demo) render(demo.snapshot());
              if (moveFocus) $("thiet-bi-tieu-de").focus({ preventScroll: true });
            }), "Đã hủy ghép thiết bị.");
          }
        };
        dialog.showModal();
      });
      item.append(revoke);
      list.append(item);
    }
    if (!list.children.length) list.append(element("li", "rt-hint", "Chưa ghép trực tiếp với thiết bị nào."));
  }

  async function refreshDirect() {
    const previous = lastDirectState;
    try {
      const response = await request("/api/device-pairing", { credentials: "same-origin" });
      if (response.ok) {
        const state = await response.json();
        if (previous === lastDirectState) renderDirect(state);
      } else if (previous === lastDirectState) {
        $("ghep-truc-tiep").hidden = true;
        $("the-cap-ghep").hidden = true;
      }
    } catch {
      // The next poll retries; the main status line reports a stopped Node.
    }
    setTimeout(refreshDirect, 1000);
  }

  const errorMessages = {
    CONTROLLER_UNAVAILABLE: "Mất kết nối điều phối. Hãy thử lại khi kết nối được khôi phục.",
    CROC_RENDEZVOUS_UNREACHABLE: "Không tới được máy chủ trung gian của Croc. Node sẽ thử lại.",
    DERP_UNREACHABLE: "Không tới được máy chủ trung gian DERP. Node sẽ thử lại.",
    TRANSPORT_UNAVAILABLE: "Máy này chưa có bộ truyền tệp Croc.",
    SOURCE_TOO_LARGE: "Tệp vượt quá giới hạn dung lượng của Node.",
    SOURCE_NOT_AVAILABLE: "Không đọc được tệp nguồn. Hãy chọn lại tệp.",
    SOURCE_CHANGED: "Tệp nguồn đã thay đổi. Hãy chọn lại tệp.",
    NO_SPACE: "Không đủ dung lượng. Hãy giải phóng chỗ trống và thử lại.",
    SAVE_CONFLICT: "Đã có tệp cùng tên ở vị trí lưu. Hãy chọn tên khác.",
    PATH_CONFLICT: "Đã có tệp cùng tên ở vị trí lưu. Hãy chọn tên khác.",
    INVALID_FILE_NAME: "Nhập một tên tệp hợp lệ, không kèm đường dẫn.",
    TRANSPORT_TIMEOUT: "Phiên truyền hết thời gian. Các batch đã xác minh vẫn được giữ.",
    INVALID_TARGETS: "Thiết bị nhận đã thay đổi. Hãy chọn lại đích đã ghép.",
    FILE_HASH_MISMATCH: "SHA-256 không khớp. Tệp chưa được xác minh.",
  };

  function friendlyError(code, fallback = "Thao tác chưa hoàn tất. Hãy thử lại.") {
    if (Object.hasOwn(errorMessages, code)) return errorMessages[code];
    return typeof code === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(code)
      ? `${fallback} (mã ${code})` : fallback;
  }

  async function act(operation, done, onError) {
    const status = $("trang-thai");
    status.dataset.sticky = "1";
    try {
      const result = await operation();
      say(typeof done === "function" ? done(result) : done);
    } catch (error) {
      const message = friendlyError(error.code, `Chưa thực hiện được: ${error.message}`);
      say(message);
      onError?.(message);
    }
    setTimeout(() => { status.dataset.sticky = "0"; }, 4000);
  }

  const cacheNumber = new Intl.NumberFormat("vi-VN");
  const cacheBytes = (value) => (Number.isFinite(value) && value >= 0
    ? `${cacheNumber.format(value)} byte` : "Không xác định");

  async function loadCache() {
    const info = $("bo-nho-dem-thong-tin");
    const clean = $("don-bo-nho-dem");
    try {
      const response = await request("/api/cache", { credentials: "same-origin", cache: "no-store" });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const error = new Error(data?.error?.message || `HTTP ${response.status}`);
        error.code = data?.error?.code;
        throw error;
      }
      const list = element("dl", "rt-facts");
      const add = (label, value) => list.append(element("dt", null, label), element("dd", null, value));
      const days = data.retention_days;
      add("Tổng dung lượng", cacheBytes(data.total_bytes));
      add("Có thể thu hồi", cacheBytes(data.reclaimable_bytes));
      add("Thời gian giữ", Number.isInteger(days) && days >= 0 ? `${cacheNumber.format(days)} ngày`
        : days === null ? "Không tự động dọn" : "Không xác định");
      info.replaceChildren(list);
      if (data.config_error === "INVALID_RETENTION_DAYS") {
        info.append(element("p", "rt-hint", "Giá trị RATATOSS_CACHE_RETENTION_DAYS không hợp lệ nên Node "
          + "tắt dọn tự động. Dọn thủ công vẫn bỏ qua lượt truyền đang chạy hoặc vừa đóng."));
      }
      clean.disabled = false;
    } catch (error) {
      info.replaceChildren(element("p", "rt-hint",
        error.code ? friendlyError(error.code, error.message) : "Chưa đọc được bộ nhớ đệm của Node."));
      clean.disabled = true;
    }
  }

  function bindCache() {
    const panel = $("bo-nho-dem");
    if (demo) {
      // The demo has no real Node cache; never show invented numbers.
      panel.hidden = true;
      return;
    }
    const clean = $("don-bo-nho-dem");
    const dialog = $("xac-nhan-don-bo-nho-dem");
    const result = $("bo-nho-dem-ket-qua");
    clean.addEventListener("click", () => {
      if (clean.disabled) return;
      dialog.showModal();
      $("huy-don-bo-nho-dem").focus();
    });
    $("huy-don-bo-nho-dem").addEventListener("click", () => {
      dialog.close();
      clean.focus();
    });
    $("xac-nhan-don").addEventListener("click", async () => {
      dialog.close();
      clean.disabled = true;
      result.textContent = "Đang dọn bộ nhớ đệm…";
      await act(async () => {
        const data = await post("/api/cache/cleanup");
        result.textContent = `Đã giải phóng ${cacheBytes(data.freed_bytes)}.`;
        return data;
      }, "Đã dọn bộ nhớ đệm.", (message) => { result.textContent = message; });
      await loadCache();
      clean.focus();
    });
    window.addEventListener("hashchange", () => {
      if (location.hash === "#thiet-bi") loadCache();
    });
    loadCache();
  }

  function bindTheme() {
    const button = $("doi-giao-dien");
    const theme = window.RatatossTheme;
    if (!theme) {
      button.hidden = true;
      return;
    }
    const sync = () => button.setAttribute("aria-checked", String(theme.current() === "dark"));
    button.addEventListener("click", () => {
      theme.set(theme.current() === "dark" ? "light" : "dark");
      sync();
    });
    sync();
  }

  // Device screen tabs. A tab shows only while its panel has a visible child: the renderers
  // toggle `hidden` on the cards and the observer follows.
  function bindTabs() {
    const list = $("thiet-bi-tabs");
    const tabs = [...list.querySelectorAll('[role="tab"]')];
    const panelOf = (tab) => $(tab.getAttribute("aria-controls"));
    let selected = tabs[0];
    const set = (element_, name, value) => {
      if (element_[name] !== value) element_[name] = value;
    };
    function sync() {
      for (const tab of tabs) set(tab, "hidden", ![...panelOf(tab).children].some((child) => !child.hidden));
      if (selected.hidden) selected = tabs.find((tab) => !tab.hidden) || tabs[0];
      for (const tab of tabs) {
        const on = tab === selected;
        if (tab.getAttribute("aria-selected") !== String(on)) tab.setAttribute("aria-selected", String(on));
        set(tab, "tabIndex", on ? 0 : -1);
        set(panelOf(tab), "hidden", !on);
      }
    }
    const observer = new MutationObserver(sync);
    for (const tab of tabs) {
      observer.observe(panelOf(tab), { attributes: true, attributeFilter: ["hidden"], subtree: true });
      tab.addEventListener("click", () => {
        selected = tab;
        sync();
      });
    }
    list.addEventListener("keydown", (event) => {
      const open = tabs.filter((tab) => !tab.hidden);
      const at = open.indexOf(document.activeElement);
      if (at < 0) return;
      const next = { ArrowRight: open[(at + 1) % open.length], ArrowLeft: open[(at - 1 + open.length) % open.length],
        Home: open[0], End: open[open.length - 1] }[event.key];
      if (!next) return;
      event.preventDefault();
      selected = next;
      sync();
      next.focus();
    });
    sync();
  }

  function bind() {
    bindTheme();
    bindTabs();
    $("tong-quan-cap-ghep").querySelector("summary").addEventListener("click", () => {
      dropTouched = true;
    });
    $("tong-quan-luot").addEventListener("change", (event) => {
      overviewJob = event.target.value;
      if (overviewArgs) renderOverview(...overviewArgs);
    });
    $("ghi-danh").addEventListener("submit", (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      act(() => post("/api/enroll", {
        enrollment_code: form.get("enrollment_code"), display_name: form.get("display_name"),
      }), "Đã ghi danh thiết bị.");
    });
    $("mo-ghep").addEventListener("click", (event) => {
      const button = event.currentTarget;
      act(() => withBusy(button, () => post("/api/pairs")), "Đã mở phiên ghép.");
    });
    $("nhan-ma-ghep").addEventListener("submit", (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      act(() => withBusy(event.submitter, () => post("/api/pairs/claim", { pair_code: form.get("pair_code") })),
        "Đã nhập mã ghép.");
      event.target.reset();
    });
    $("ten-ghep").addEventListener("input", (event) => {
      if (event.target.value.trim()) setNameError(false);
    });
    $("tao-ma-ghep").addEventListener("click", (event) => {
      const button = event.currentTarget;
      act(() => withBusy(button, () => post("/api/device-pairing/open", { display_name: pairingName() }))
        .then(renderDirect), "Đã tạo mã ghép.");
    });
    $("nhap-ma-ghep").addEventListener("submit", (event) => {
      event.preventDefault();
      const form = event.target;
      act(() => withBusy(event.submitter, () => post("/api/device-pairing/join", {
        code: new FormData(form).get("code"), display_name: pairingName(),
      })).then((state) => { form.reset(); renderDirect(state); }), "Đang ghép với máy kia.");
    });
    const sendForm = $("tao-luot-gui");
    const input = sendForm.elements.file;
    const size = $("dung-luong-tep");
    const sizeFormat = new Intl.NumberFormat("vi-VN");
    const picker = $("chon-tep");
    picker.addEventListener("click", () => input.click());
    input.addEventListener("change", () => {
      const file = input.files[0];
      size.textContent = file ? `${file.name} · ${sizeFormat.format(file.size)} byte` : "Chưa chọn tệp.";
    });
    sendForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const targets = new FormData(sendForm).getAll("target");
      const file = input.files[0];
      if (!file) {
        say("Chọn tệp để gửi.");
        picker.focus();
        return;
      }
      if (!targets.length) {
        say("Chọn ít nhất một thiết bị nhận.");
        return;
      }
      const send = sendForm.querySelector('button[type="submit"]');
      if (send.disabled) return;
      send.disabled = true;
      input.disabled = true;
      picker.disabled = true;
      $("demo-file").disabled = true;
      say("Đang nhập và kiểm tra tệp…");
      try {
        await act(async () => {
          const result = await post("/api/jobs/upload", file, {
            "Content-Type": "application/octet-stream",
            "X-Ratatoss-File-Name": encodeURIComponent(file.name),
            "X-Ratatoss-Targets": JSON.stringify(targets),
          });
          sendForm.reset();
          size.textContent = "Chưa chọn tệp.";
          if (demo) render(demo.snapshot());
          location.hash = "#tien-do";
          return result;
        }, (result) => result.published ? "Đã tạo lượt gửi." : "Đã lưu tệp · chờ điều phối.",
        (message) => notify("send", "Chưa tạo được lượt gửi", `${file.name} · ${message}`, "#gui"));
      } finally {
        input.disabled = false;
        picker.disabled = false;
        $("demo-file").disabled = false;
        send.disabled = false;
      }
    });
    const offers = $("danh-sach-nhan");
    offers.addEventListener("ratatoss:offer-decision", (event) => {
      const { offer_id: offerId, decision, ...choices } = event.detail;
      const fileName = lastState?.offers.find((offer) => offer.offer_id === offerId)?.file_name;
      pending.set(offerId, { ui: "sending", ...choices });
      if (lastState) renderOffers(lastState.offers);
      post(`/api/offers/${offerId}/decision`, { decision, ...choices })
        .then(() => {
          pending.delete(offerId);
          if (demo) render(demo.snapshot());
          const message = decision === "ACCEPT" ? "Đã chấp nhận lượt gửi" : "Đã từ chối lượt gửi";
          say(`${message}.`);
          notify("receive", message, fileName);
        })
        .catch((error) => {
          const reason = friendlyError(error.code, "Chưa gửi được quyết định. Hãy thử lại.");
          pending.set(offerId, { ui: "error", ...choices, reason });
          if (lastState) renderOffers(lastState.offers);
          notify("receive", "Chưa cập nhật được lời mời nhận tệp", reason);
        });
    });
    offers.addEventListener("ratatoss:offer-withdraw", (event) => {
      const offerId = event.detail.offer_id;
      act(() => post(`/api/offers/${offerId}/withdraw`), "Đã rút khỏi lượt gửi.");
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    bindNotifications();
    if (demoRequested) {
      $("nhan-demo").hidden = false;
      try {
        await new Promise((resolve, reject) => {
          const script = element("script");
          script.src = "/preview/paired-transfer-demo.js";
          script.addEventListener("load", resolve, { once: true });
          script.addEventListener("error", reject, { once: true });
          document.head.append(script);
        });
        demo = window.RatatossPairedTransferDemo.start({
          render, renderDirect, say, fileInput: $("tao-luot-gui").elements.file,
        });
        if (new URLSearchParams(location.search).get("flow") === "1") {
          const { mountSampleTransferFlow } = await import("/preview/transfer-flow-demo.js");
          mountSampleTransferFlow();
        }
      } catch {
        say("Không mở được bản mô phỏng. Hãy dùng máy chủ tĩnh của bản mã nguồn.");
        return;
      }
    } else {
      try {
        flow = (await import("/transfer-flow.js")).mountTransferFlow();
      } catch {
        // The other views keep working without the transfer-flow diagram.
      }
    }
    showView();
    window.addEventListener("hashchange", () => showView(true));
    bind();
    bindCache();
    if (!demo) session().catch(() => {});
    loadIdentity();
    refresh();
    refreshDirect();
  });
})();
