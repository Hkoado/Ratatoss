/* Node UI: reads /api/state and sends guarded actions over the loopback API. */
(() => {
  "use strict";

  const ui = () => window.RatatossTransferUI;
  const pending = new Map();
  const offerRoots = new Map();
  const progressRoots = new Map();
  let csrf = null;
  let peersKey = "";
  let lastState = null;

  const $ = (id) => document.getElementById(id);

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function say(text) {
    $("trang-thai").textContent = text;
  }

  async function session() {
    const response = await fetch("/api/session", { credentials: "same-origin" });
    csrf = (await response.json()).csrf_token;
  }

  async function post(path, body) {
    if (!csrf) await session();
    const options = {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Ratatoss-CSRF": csrf },
    };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    let response = await fetch(path, options);
    if (response.status === 403) {
      await session();
      options.headers["X-Ratatoss-CSRF"] = csrf;
      response = await fetch(path, options);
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
    const info = $("thiet-bi-thong-tin");
    info.replaceChildren();
    const list = element("dl", "facts");
    const add = (label, value) => {
      list.append(element("dt", null, label), element("dd", null, value));
    };
    add("Tên", device.display_name || "Chưa đặt");
    add("Điều phối", device.controller === "online" ? "Đã kết nối" : "Mất kết nối điều phối");
    add("Slot nhận", `${device.rx_active}/${device.rx_slots} đang dùng`);
    add("Slot gửi", `${device.tx_active}/${device.tx_slots} đang dùng`);
    add("Tuyến truyền", device.links.length ? device.links.join(", ") : "Chưa cấu hình");
    info.append(list);
    $("ghi-danh").hidden = device.enrolled;
    $("ghep").hidden = !device.enrolled;
  }

  function pairState(pair) {
    return {
      OPEN: "Đang chờ máy kia nhập mã",
      CLAIMED: "Chờ hai máy xác nhận",
      ACTIVE: "Đã ghép",
      EXPIRED: "Đã hết hạn",
      DECLINED: "Đã từ chối",
      REVOKED: "Đã hủy",
    }[pair.state] || pair.state;
  }

  function renderPairs(pairs) {
    const list = $("danh-sach-ghep");
    list.replaceChildren();
    for (const pair of pairs.filter((item) => ["OPEN", "CLAIMED", "ACTIVE"].includes(item.state))) {
      const item = element("li");
      item.append(element("strong", null, pair.peer_name || "Thiết bị chưa rõ"), " · ", pairState(pair));
      if (pair.pair_code) {
        item.append(element("p", null, "Mã ghép gửi cho máy kia:"), element("code", null, pair.pair_code));
      }
      if (pair.state === "CLAIMED") {
        item.append(element("p", null, `Mã đối chiếu: ${pair.comparison_code}`));
        if (!pair.confirmed_by_me) {
          for (const [label, decision] of [["Xác nhận", "CONFIRM"], ["Từ chối", "REJECT"]]) {
            const control = element("button", null, label);
            control.type = "button";
            control.addEventListener("click", () => act(
              () => post(`/api/pairs/${pair.pair_id}/decision`, { decision }), "Đã gửi quyết định ghép.",
            ));
            item.append(" ", control);
          }
        } else {
          item.append(element("p", "hint", "Đã xác nhận trên máy này. Chờ máy kia."));
        }
      }
      list.append(item);
    }
  }

  function renderTargets(pairs) {
    const peers = pairs.filter((pair) => pair.state === "ACTIVE" && pair.peer_device_id);
    const key = peers.map((pair) => `${pair.peer_device_id}:${pair.peer_name}`).join("|");
    if (key === peersKey) return;
    peersKey = key;
    const box = $("dich-gui");
    const checked = new Set([...box.querySelectorAll("input:checked")].map((input) => input.value));
    box.replaceChildren(element("legend", null, "Gửi tới thiết bị đã ghép"));
    if (!peers.length) box.append(element("p", "hint", "Chưa có thiết bị đã ghép."));
    for (const pair of peers) {
      const label = element("label", "choice");
      const input = element("input");
      input.type = "checkbox";
      input.name = "target";
      input.value = pair.peer_device_id;
      input.checked = checked.has(pair.peer_device_id);
      label.append(input, " ", pair.peer_name || pair.peer_device_id);
      box.append(label);
    }
  }

  function keyed(container, roots, id) {
    let root = roots.get(id);
    if (!root) {
      root = element("div", "rt-transfer-item");
      root.dataset.id = id;
      roots.set(id, root);
    }
    container.querySelector(".hint")?.remove();
    container.append(root);
    return root;
  }

  function prune(container, roots, ids, empty) {
    for (const [id, root] of roots) {
      if (!ids.has(id)) {
        root.remove();
        roots.delete(id);
      }
    }
    if (!roots.size && !container.querySelector(".hint")) container.append(element("p", "hint", empty));
  }

  function renderOffers(offers) {
    const container = $("danh-sach-nhan");
    const ids = new Set();
    for (const offer of offers) {
      ids.add(offer.offer_id);
      const view = { ...offer, ...(pending.get(offer.offer_id) || {}) };
      ui().renderOffer(keyed(container, offerRoots, offer.offer_id), view);
    }
    prune(container, offerRoots, ids, "Chưa có lượt gửi đến.");
  }

  function renderJobs(jobs) {
    const container = $("danh-sach-tien-do");
    const ids = new Set();
    for (const job of jobs) {
      ids.add(job.job_id);
      const root = keyed(container, progressRoots, job.job_id);
      const header = root.querySelector(".job-header") || element("div", "job-header");
      header.replaceChildren(element("strong", null, job.file_name), " · ",
        job.role === "SOURCE" ? "Gửi đi" : "Nhận về");
      if (job.state === "UNPUBLISHED") header.append(element("p", "hint", "Chưa công bố tới điều phối. Node sẽ thử lại."));
      if (job.error) header.append(element("p", "hint", `Lỗi gần nhất: ${job.error}`));
      if (job.role === "SOURCE" && ["OPEN", "UNPUBLISHED"].includes(job.state)) {
        const cancel = element("button", null, "Hủy lượt gửi");
        cancel.type = "button";
        cancel.addEventListener("click", () => act(() => post(`/api/jobs/${job.job_id}/cancel`), "Đã hủy lượt gửi."));
        header.append(" ", cancel);
      }
      const body = root.querySelector(".job-progress") || element("div", "job-progress");
      root.replaceChildren(header, body);
      ui().renderProgress(body, job.progress);
    }
    prune(container, progressRoots, ids, "Chưa có lượt truyền.");
  }

  function render(state) {
    lastState = state;
    renderDevice(state.device);
    renderPairs(state.pairs);
    renderTargets(state.pairs);
    renderOffers(state.offers);
    renderJobs(state.jobs);
  }

  async function refresh() {
    try {
      const response = await fetch("/api/state", { credentials: "same-origin" });
      const state = await response.json();
      if (!response.ok) {
        say(state?.error?.message || "Node chưa sẵn sàng.");
      } else {
        render(state);
        if ($("trang-thai").dataset.sticky !== "1") {
          say(state.device.controller === "online" ? "Node đang chạy." : "Mất kết nối điều phối. Node sẽ thử lại.");
        }
      }
    } catch {
      say("Không đọc được trạng thái Node.");
    }
    setTimeout(refresh, 1000);
  }

  async function act(operation, done) {
    const status = $("trang-thai");
    status.dataset.sticky = "1";
    try {
      await operation();
      say(done);
    } catch (error) {
      say(`Chưa thực hiện được: ${error.message}`);
    }
    setTimeout(() => { status.dataset.sticky = "0"; }, 4000);
  }

  function bind() {
    $("ghi-danh").addEventListener("submit", (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      act(() => post("/api/enroll", {
        enrollment_code: form.get("enrollment_code"), display_name: form.get("display_name"),
      }), "Đã ghi danh thiết bị.");
    });
    $("mo-ghep").addEventListener("click", () => act(() => post("/api/pairs"), "Đã mở phiên ghép."));
    $("nhan-ma-ghep").addEventListener("submit", (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      act(() => post("/api/pairs/claim", { pair_code: form.get("pair_code") }), "Đã nhập mã ghép.");
      event.target.reset();
    });
    $("tao-luot-gui").addEventListener("submit", (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      const targets = form.getAll("target");
      if (!targets.length) {
        say("Chọn ít nhất một thiết bị nhận.");
        return;
      }
      act(() => post("/api/jobs", { path: form.get("path"), target_device_ids: targets }),
        "Đã tạo lượt gửi.");
    });
    const offers = $("danh-sach-nhan");
    offers.addEventListener("ratatoss:offer-decision", (event) => {
      const { offer_id: offerId, decision, allow_forward: allowForward } = event.detail;
      pending.set(offerId, { ui: "sending", allow_forward: allowForward });
      if (lastState) renderOffers(lastState.offers);
      post(`/api/offers/${offerId}/decision`, { decision, allow_forward: allowForward })
        .then(() => {
          pending.delete(offerId);
          say(decision === "ACCEPT" ? "Đã chấp nhận lượt gửi." : "Đã từ chối lượt gửi.");
        })
        .catch((error) => {
          pending.set(offerId, { ui: "error", allow_forward: allowForward, reason: error.message });
          if (lastState) renderOffers(lastState.offers);
        });
    });
    offers.addEventListener("ratatoss:offer-withdraw", (event) => {
      const offerId = event.detail.offer_id;
      act(() => post(`/api/offers/${offerId}/withdraw`), "Đã rút khỏi lượt gửi.");
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bind();
    session().catch(() => {});
    refresh();
  });
})();
