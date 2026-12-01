/* Synthetic loopback snapshots for issue #124. No network or persisted file contents. */
(() => {
  "use strict";

  const key = "ratatoss:paired-transfer-preview:v1";
  const nodes = {
    a: { name: "Máy Atlas", code: "AT0001" },
    b: { name: "Máy Birch", code: "BI0002" },
    c: { name: "Máy Cedar", code: "CE0003" },
  };
  const scenarios = {
    advance: "Tiến thêm một bước",
    peer_offline: "Mất kết nối máy",
    controller_offline: "Mất kết nối điều phối",
    waiting_source: "Chờ nguồn có batch",
    rechecking: "Kiểm tra dữ liệu đã lưu",
    relay: "Mất đường trực tiếp · hỏi chuyển tiếp",
    NO_SPACE: "Không đủ dung lượng",
    SAVE_CONFLICT: "Trùng tên tệp ở vị trí lưu",
    TRANSPORT_TIMEOUT: "Hết thời gian truyền",
    FILE_HASH_MISMATCH: "SHA-256 không khớp",
    SOURCE_CHANGED: "Tệp nguồn đã thay đổi",
    SOURCE_NOT_AVAILABLE: "Không đọc được tệp nguồn",
    EXPIRED: "Lời mời hết hạn",
  };
  const reasons = {
    NO_SPACE: "Không đủ dung lượng. Hãy giải phóng chỗ trống rồi thử lại.",
    SAVE_CONFLICT: "Đã có tệp cùng tên. Hãy chọn tên khác rồi thử lưu lại.",
    TRANSPORT_TIMEOUT: "Phiên truyền hết thời gian. Các batch đã xác minh vẫn được giữ.",
    FILE_HASH_MISMATCH: "SHA-256 không khớp. Tệp chưa được xác minh.",
  };
  const terminal = new Set(["VERIFIED", "DECLINED", "REVOKED", "EXPIRED", "WITHDRAWN", "CANCELED"]);
  const activePayload = new Set(["DOWNLOADING", "VERIFYING"]);
  const $ = (id) => document.getElementById(id);
  const pairKey = (left, right) => [left, right].sort().join("-");
  const response = (value, status = 200) => Response.json(value, { status });
  const failure = (code, message) => response({ error: { code, message } }, 409);
  const batchBytes = 1024 * 1024;
  const sampleName = "ratatoss-demo-8MiB.bin";

  function initial() {
    return { pairs: { "a-b": "ACTIVE", "a-c": "ACTIVE", "b-c": "REVOKED" }, pairing: {}, jobs: [], uploadErrors: {} };
  }

  function read() {
    try {
      const data = JSON.parse(localStorage.getItem(key));
      return data?.jobs && data.pairs && data.pairing && data.uploadErrors ? data : initial();
    } catch {
      return initial();
    }
  }

  function write(data) {
    localStorage.setItem(key, JSON.stringify(data));
  }

  function makeSample() {
    const bytes = new Uint8Array(8 * batchBytes);
    const marker = new TextEncoder().encode("Ratatoss #124 - fixture synthetique");
    bytes.set(marker);
    return new File([bytes], sampleName, { type: "application/octet-stream" });
  }

  function pairs(data, actor) {
    return Object.entries(nodes).filter(([id]) => id !== actor).map(([id, peer]) => ({
      device_id: id, display_name: peer.name, identity_code: peer.code,
      state: data.pairs[pairKey(actor, id)] || "REVOKED",
    }));
  }

  function progress(job, target) {
    const verified = target.state === "VERIFIED";
    const totalBatches = Math.max(1, Math.ceil(job.size / batchBytes));
    const verifiedBatches = verified ? totalBatches : target.batches;
    const activity = target.state === "DOWNLOADING" ? ["downloading"]
      : target.state === "VERIFYING" ? ["verifying", "assembling"] : [];
    return {
      job_id: job.id, total_bytes: job.size, verified_bytes: Math.min(job.size, verifiedBatches * batchBytes),
      total_batches: totalBatches, verified_batches: verifiedBatches, activity: target.condition ? [] : activity,
      connection: ["peer_offline", "controller_offline", "waiting_source"].includes(target.condition)
        ? target.condition : "ok",
      rechecking: target.condition === "rechecking",
      receipt: verified ? "sent" : "pending", file_verified: verified,
      location: verified ? "Tệp nhận mô phỏng / " + job.name : null,
      sha256: verified ? job.sha : null,
      eta: null, outcome: verified ? "complete" : terminal.has(target.state) ? "closed" : "open",
      reason: reasons[target.condition] || null,
    };
  }

  function sourceView(job) {
    const entries = Object.entries(job.targets);
    const verified = entries.filter(([, t]) => t.state === "VERIFIED").length;
    const finished = entries.every(([, t]) => terminal.has(t.state));
    return {
      job_id: job.id, file_name: job.name, role: "SOURCE", state: finished ? "CLOSED" : "OPEN",
      progress: {
        job_id: job.id, verified_bytes: verified * job.size, total_bytes: entries.length * job.size,
        activity: [], connection: "ok", rechecking: false, receipt: "sent",
        file_verified: verified === entries.length, location: null, eta: null,
        outcome: !finished ? "open" : verified === entries.length ? "complete"
          : verified ? "partial" : job.canceled ? "canceled" : "no_delivery",
        recipient_results: entries.map(([id, t]) => ({
          device_name: nodes[id].name, file_verified: t.state === "VERIFIED",
          reason: ({ DECLINED: "Từ chối", REVOKED: "Đã thu hồi", EXPIRED: "Hết hạn",
            WITHDRAWN: "Đã rút", CANCELED: "Đã hủy" })[t.state],
        })),
      },
      targets: entries.map(([id, t]) => ({
        device_id: id, device_name: nodes[id].name, identity_code: nodes[id].code,
        state: activePayload.has(t.state) ? "ACCEPTED" : t.state,
        relay: t.relay === "WAITING" ? "WAITING_CONFIRMATION" : null,
        progress: { ...progress(job, t), location: null },
      })),
    };
  }

  function offerView(job, actor) {
    const t = job.targets[actor];
    const state = t.state === "WITHDRAWN" || t.state === "CANCELED" ? "REVOKED"
      : activePayload.has(t.state) || t.state === "VERIFIED" ? "ACCEPTED" : t.state;
    return {
      offer_id: job.id, source_name: nodes[job.source].name, file_name: job.name,
      size_bytes: job.size, expires_at: job.expires, state, ui: "idle",
      allow_forward: t.forward, can_act: !terminal.has(t.state),
      save_location: "Tệp nhận mô phỏng / " + job.name,
      reason: t.state === "REVOKED" ? "Lời mời không còn hiệu lực sau khi hủy ghép." : null,
    };
  }

  function targetView(job, actor) {
    const t = job.targets[actor];
    return {
      job_id: job.id, offer_id: job.id, file_name: job.name, role: "TARGET", state: t.state,
      progress: progress(job, t),
      relay_proposal: t.relay ? {
        relay_profile: "Relay mô phỏng", reason: "DIRECT_PATH_UNAVAILABLE", confirmed: t.relay === "CONFIRMED",
      } : null,
    };
  }

  function start({ render, renderDirect, say, fileInput }) {
    const actor = new URLSearchParams(location.search).get("node") || "a";
    const current = Object.hasOwn(nodes, actor) ? actor : "a";
    const node = nodes[current];

    function snapshot(data = read()) {
      const incoming = data.jobs.filter((job) => job.targets[current]);
      return {
        device: { display_name: node.name, enrolled: true, controller: "online", links: ["Mạng mô phỏng"],
          rx_active: 0, tx_active: 0, rx_slots: 1, tx_slots: 1 },
        pairs: pairs(data, current).map((pair) => ({
          peer_device_id: pair.device_id, peer_name: pair.display_name, identity_code: pair.identity_code,
          state: pair.state,
        })),
        offers: incoming.map((job) => offerView(job, current)),
        jobs: data.jobs.flatMap((job) => job.source === current ? [sourceView(job)]
          : job.targets[current] && !["PENDING", "DECLINED", "REVOKED", "EXPIRED"].includes(job.targets[current].state)
            ? [targetView(job, current)] : []),
      };
    }

    function direct(data) {
      return { session: data.pairing[current] || null, pairs: pairs(data, current) };
    }

    function refresh(data) {
      render(snapshot(data));
      renderDirect(direct(data));
    }

    function apply() {
      const data = read();
      const choice = $("demo-scenario").value;
      if (["SOURCE_CHANGED", "SOURCE_NOT_AVAILABLE"].includes(choice)) {
        data.uploadErrors[current] = choice;
        write(data);
        say("Tình huống sẽ áp dụng khi gửi tệp tiếp theo.");
        return;
      }
      const job = data.jobs.find((job) => {
        const state = job.targets[current]?.state;
        return choice === "EXPIRED" ? state === "PENDING"
          : state && state !== "PENDING" && !terminal.has(state);
      });
      if (!job) {
        say("Chọn máy nhận có lời mời hoặc lượt truyền phù hợp.");
        return;
      }
      const t = job.targets[current];
      if (choice === "EXPIRED") t.state = "EXPIRED";
      else if (choice === "relay") {
        t.relay = "WAITING";
        t.condition = "waiting_source";
      } else if (choice !== "advance") t.condition = choice;
      else if (t.relay === "WAITING") {
        say("Máy nhận cần xác nhận chuyển đường truyền trước.");
        return;
      } else if (t.condition) {
        t.condition = null;
      } else if (t.state === "ACCEPTED") {
        t.state = "DOWNLOADING";
        t.batches = Math.floor(Math.ceil(job.size / batchBytes) / 2);
      } else if (t.state === "DOWNLOADING") {
        t.state = "VERIFYING";
        t.batches = Math.ceil(job.size / batchBytes);
      } else {
        t.state = "VERIFIED";
      }
      write(data);
      refresh(data);
      say("Đã cập nhật tình huống mô phỏng.");
    }

    async function request(path, { method = "GET", body, headers } = {}) {
      const data = read();
      if (method === "GET") {
        if (path === "/api/state") return response(snapshot(data));
        if (path === "/api/device-pairing") return response(direct(data));
        if (path === "/api/identity") return response({ identity_code: node.code });
      }
      if (path === "/api/jobs/upload") {
        const selected = [...new Set(JSON.parse(headers["X-Ratatoss-Targets"]))];
        const allowed = new Set(pairs(data, current).filter((p) => p.state === "ACTIVE").map((p) => p.device_id));
        if (!selected.length || selected.some((id) => !allowed.has(id))) return failure("INVALID_TARGETS");
        const error = data.uploadErrors[current];
        if (error) {
          delete data.uploadErrors[current];
          write(data);
          return failure(error);
        }
        if (body.size > 16 * batchBytes) return failure("SOURCE_TOO_LARGE");
        const sha = new Uint8Array(await crypto.subtle.digest("SHA-256", await body.arrayBuffer()))
          .reduce((hex, byte) => hex + byte.toString(16).padStart(2, "0"), "");
        // Re-read after hashing so actions in another tab are not overwritten.
        const saved = read();
        if (selected.some((id) => saved.pairs[pairKey(current, id)] !== "ACTIVE")) {
          return failure("INVALID_TARGETS");
        }
        const job = {
          id: crypto.randomUUID(), source: current, name: body.name, size: body.size, sha,
          expires: new Date(Date.now() + 86400000).toISOString(),
          targets: Object.fromEntries(selected.map((id) => [id, { state: "PENDING", batches: 0 }])),
        };
        saved.jobs.unshift(job);
        write(saved);
        return response({ job_id: job.id, published: true });
      }

      const payload = body ? JSON.parse(body) : {};
      const [, , area, id, action] = path.split("/");
      if (area === "offers") {
        const target = data.jobs.find((job) => job.id === id)?.targets[current];
        if (!target || terminal.has(target.state)) return failure("INVALID_TARGETS");
        if (action === "decision" && target.state === "PENDING") {
          target.state = payload.decision === "ACCEPT" ? "ACCEPTED" : "DECLINED";
          target.forward = target.state === "ACCEPTED" && payload.allow_forward;
        } else if (action === "relay" && target.relay === "WAITING") {
          target.relay = "CONFIRMED";
          target.condition = null;
        } else if (action === "withdraw" && target.state !== "PENDING") {
          target.state = "WITHDRAWN";
        } else {
          return failure("INVALID_TARGETS");
        }
      } else if (area === "jobs" && action === "cancel") {
        const job = data.jobs.find((item) => item.id === id && item.source === current);
        if (!job) return failure("INVALID_TARGETS");
        job.canceled = true;
        for (const target of Object.values(job.targets)) {
          if (!terminal.has(target.state)) target.state = "CANCELED";
        }
      } else if (area === "device-pairs" && action === "revoke") {
        data.pairs[pairKey(current, id)] = "REVOKED";
        for (const job of data.jobs) {
          for (const [peer, target] of Object.entries(job.targets)) {
            if (target.state === "PENDING" && pairKey(job.source, peer) === pairKey(current, id)) {
              target.state = "REVOKED";
            }
          }
        }
      } else if (area === "device-pairing") {
        if (id === "open" || id === "join") {
          const peer = pairs(data, current).find((pair) => pair.state !== "ACTIVE");
          if (!peer) return failure("INVALID_TARGETS");
          data.pairing[current] = { id: "demo-pair", status: "CONFIRM", local_decision: "PENDING",
            peer };
        } else if (id === "decision" && data.pairing[current]?.peer) {
          const s = data.pairing[current];
          s.status = payload.decision === "CONFIRM" ? "ACTIVE" : "REJECTED";
          if (s.status === "ACTIVE") data.pairs[pairKey(current, s.peer.device_id)] = "ACTIVE";
        } else if (id === "cancel") {
          delete data.pairing[current];
        } else {
          return failure("INVALID_TARGETS");
        }
      } else {
        return failure("DEMO_UNAVAILABLE");
      }
      write(data);
      return response(direct(data));
    }

    $("demo-label").textContent = "DEMO";
    $("ten-ghep").value = node.name;
    $("ghep-truc-tiep-huong-dan").textContent =
      "Thử ghép một máy mẫu chưa được kết nối. Máy kia tự xác nhận trong bản mô phỏng.";
    $("tao-ma-ghep").textContent = "Mở phiên ghép mẫu";
    $("nhap-ma-ghep").hidden = true;
    for (const [id, item] of Object.entries(nodes)) $("demo-node").add(new Option(item.name, id));
    $("demo-node").value = current;
    $("demo-node").addEventListener("change", () => {
      const url = new URL(location.href);
      url.searchParams.set("node", $("demo-node").value);
      location.assign(url);
    });
    for (const [id, name] of Object.entries(scenarios)) $("demo-scenario").add(new Option(name, id));
    $("demo-apply").addEventListener("click", apply);
    $("demo-reset").addEventListener("click", () => {
      write(initial());
      fileInput.form.reset();
      $("dung-luong-tep").textContent = "Chưa chọn tệp.";
      refresh(read());
      say("Đã đặt lại dữ liệu mô phỏng.");
    });
    const sample = $("demo-file");
    sample.hidden = false;
    sample.addEventListener("click", () => {
      const transfer = new DataTransfer();
      transfer.items.add(makeSample());
      fileInput.files = transfer.files;
      fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    });
    window.addEventListener("storage", (event) => { if (event.key === key) refresh(read()); });
    return { request, snapshot };
  }

  window.RatatossPairedTransferDemo = Object.freeze({ start });
})();
