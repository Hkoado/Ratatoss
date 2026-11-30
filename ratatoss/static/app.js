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

  async function post(path, body, uploadHeaders) {
    if (!csrf) await session();
    const options = {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Ratatoss-CSRF": csrf },
    };
    if (uploadHeaders) {
      Object.assign(options.headers, uploadHeaders);
      options.body = body;
    } else if (body !== undefined) {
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
      container.querySelector(":scope > .hint")?.remove();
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
    if (!roots.size && !container.querySelector(":scope > .hint")) container.append(element("p", "hint", empty));
  }

  function renderOffers(offers) {
    const container = $("danh-sach-nhan");
    const ids = new Set();
    for (const offer of offers) {
      ids.add(offer.offer_id);
      const view = { ...offer, ...(pending.get(offer.offer_id) || {}) };
      const root = keyed(container, offerRoots, offer.offer_id);
      container.append(root);
      ui().renderOffer(root, view);
    }
    prune(container, offerRoots, ids, "Chưa có lượt gửi đến.");
  }

  function renderJobs(jobs) {
    const container = $("danh-sach-tien-do");
    const ordered = [];
    for (const job of jobs) {
      const root = keyed(container, progressRoots, job.job_id);
      ordered.push(root);
      if (!root.firstElementChild) {
        root.append(element("div", "job-header"), element("div", "job-relay"),
          element("div", "job-progress"), element("div", "job-targets"));
      }
      const [header, relay, body, targets] = root.children;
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
      renderRelay(relay, job);
      ui().renderProgress(body, job.progress);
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

  const relayReasons = {
    NO_DIRECT_ROUTE: "Không có tuyến trực tiếp được cấu hình tới máy này.",
    DIRECT_PATH_UNAVAILABLE: "Hai máy không thiết lập được kết nối trực tiếp.",
    TRANSPORT_TIMEOUT: "Các lần thử trực tiếp hết thời gian.",
    LEASE_EXPIRED: "Các lần thử trực tiếp hết hạn trước khi hoàn tất.",
  };

  // Rebuild only when the proposal changes so an open dialog keeps its step and focus.
  function renderRelay(box, job) {
    const proposal = job.role === "TARGET" ? job.relay_proposal : null;
    const key = proposal ? `${proposal.relay_profile}|${proposal.reason}|${proposal.confirmed}` : "";
    if (box.dataset.key === key) return;
    box.dataset.key = key;
    box.replaceChildren();
    if (!proposal) return;
    if (proposal.confirmed) {
      box.append(element("p", "hint", `Đã xác nhận chuyển qua đường ${proposal.relay_profile}.`));
      return;
    }
    box.append(element("p", "notice", "Chưa thiết lập được đường trực tiếp"),
      element("p", "hint", relayReasons[proposal.reason] || `Lý do: ${proposal.reason}`));
    const open = element("button", null, "Chuyển đường truyền");
    open.type = "button";
    const dialog = element("dialog", "relay-dialog");
    dialog.append(element("p", null, `Đường được đề nghị: ${proposal.relay_profile}. Dữ liệu còn thiếu `
      + "sẽ đi qua máy chủ chuyển tiếp. Các phần đã xác minh được giữ nguyên."));
    const confirm = element("button", null, "Xác nhận chuyển");
    confirm.type = "button";
    const wait = element("button", "secondary", "Tiếp tục chờ");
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
    dialog.append(confirm, " ", wait);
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
      name.textContent = target.device_name || target.device_id;
      const status = targetStates[target.state];
      if (status) name.append(" · ", status);
      if (target.relay === "WAITING_CONFIRMATION") name.append(" · Chờ máy nhận xác nhận chuyển đường truyền");
      ui().renderProgress(item.querySelector(".job-target-progress"), target.progress);
    }
    for (const item of [...box.children]) {
      if (!seen.has(item.dataset.device)) item.remove();
    }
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
      const result = await operation();
      say(typeof done === "function" ? done(result) : done);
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
    const sendForm = $("tao-luot-gui");
    const input = sendForm.elements.file;
    const size = $("dung-luong-tep");
    const sizeFormat = new Intl.NumberFormat("vi-VN");
    input.addEventListener("change", () => {
      const file = input.files[0];
      size.textContent = file ? `${sizeFormat.format(file.size)} byte` : "";
    });
    sendForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const targets = new FormData(sendForm).getAll("target");
      const file = input.files[0];
      if (!file) return;
      if (!targets.length) {
        say("Chọn ít nhất một thiết bị nhận.");
        return;
      }
      const send = sendForm.querySelector('button[type="submit"]');
      if (send.disabled) return;
      send.disabled = true;
      input.disabled = true;
      say("Đang nhập và kiểm tra tệp…");
      try {
        await act(async () => {
          const result = await post("/api/jobs/upload", file, {
            "Content-Type": "application/octet-stream",
            "X-Ratatoss-File-Name": encodeURIComponent(file.name),
            "X-Ratatoss-Targets": JSON.stringify(targets),
          });
          input.value = "";
          size.textContent = "";
          return result;
        }, (result) => result.published ? "Đã tạo lượt gửi." : "Đã lưu tệp · chờ điều phối.");
      } finally {
        input.disabled = false;
        send.disabled = false;
      }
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
