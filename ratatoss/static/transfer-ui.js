/* Classic script so the same renderers can run from a local file or loopback. */
(() => {
  "use strict";

  const number = new Intl.NumberFormat("vi-VN");
  const offerStates = {
    PENDING: "Chờ quyết định",
    ACCEPTED: "Đã chấp nhận",
    DECLINED: "Đã từ chối",
    EXPIRED: "Đã hết hạn",
    REVOKED: "Đã thu hồi",
  };
  const connections = {
    peer_offline: "Mất kết nối máy",
    controller_offline: "Mất kết nối điều phối",
    waiting_source: "Chờ nguồn có batch",
  };
  const activities = {
    downloading: "Đang tải",
    verifying: "Đang kiểm",
    forwarding: "Đang chuyển tiếp",
    assembling: "Đang ghép",
  };

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function field(list, label, value) {
    const row = element("div", "rt-transfer-field");
    const detail = element("dd", "rt-transfer-value");
    detail.append(value);
    row.append(element("dt", "rt-transfer-label", label), detail);
    list.append(row);
  }

  function button(label, focusKey, handler, primary = false) {
    const control = element("button", primary ? "rt-button rt-button-primary" : "rt-button", label);
    control.type = "button";
    control.dataset.transferFocus = focusKey;
    control.addEventListener("click", handler);
    return control;
  }

  function emit(root, eventName, detail) {
    root.dispatchEvent(new CustomEvent(eventName, { bubbles: true, detail }));
  }

  function card(title, status, tone) {
    const content = element("div", "rt-card rt-transfer-card");
    const header = element("div", "rt-transfer-card-header");
    const heading = element("h2", "rt-transfer-heading", title);
    heading.tabIndex = -1;
    heading.dataset.transferFocus = "heading";
    header.append(heading);
    if (status) {
      header.append(element("p", `rt-transfer-status rt-transfer-${tone}`, status));
    }
    content.append(header);
    return content;
  }

  function replaceView(root, content, announcement, retainedControls = null) {
    const active = document.activeElement;
    const hadFocus = root.contains(active);
    const focusKey = active?.dataset.transferFocus;
    const previous = root.firstElementChild;
    const sameItem = previous?.dataset.offerId === content.dataset.offerId;
    let live = root.querySelector(":scope > .rt-transfer-live");
    if (retainedControls) {
      // Keep the controls mounted so a native modal and its focus stay intact.
      for (const child of [...previous.children]) {
        if (child !== retainedControls) child.remove();
      }
      retainedControls.before(...content.children);
    } else if (live) {
      previous.querySelector("dialog[open]")?.close();
      previous.replaceWith(content);
    } else {
      live = element("div", "rt-transfer-live");
      live.setAttribute("aria-live", "polite");
      live.setAttribute("aria-atomic", "true");
      root.replaceChildren(content, live);
    }
    if (live.textContent !== announcement) live.textContent = announcement;
    if (hadFocus && !root.contains(active)) {
      const controls = [...root.firstElementChild.querySelectorAll("[data-transfer-focus]")];
      const target = sameItem ? controls.find((control) => control.dataset.transferFocus === focusKey
        && !control.closest("dialog:not([open])")) : null;
      (target ?? controls[0]).focus({ preventScroll: true });
    }
  }

  function offerDeadline(iso) {
    // new Date(null) is the epoch, so a missing deadline must not reach the Date parser.
    if (typeof iso !== "string" || !iso) return "Chưa rõ thời hạn";
    const timestamp = new Date(iso);
    if (Number.isNaN(timestamp.valueOf())) return "Chưa rõ thời hạn";
    const time = element("time", "", timestamp.toLocaleString("vi-VN", {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit",
      minute: "2-digit", timeZoneName: "short",
    }));
    time.dateTime = iso;
    return time;
  }

  function consentControls(root, offerId, advanceRelay) {
    const group = element("div", "rt-transfer-consent");
    const label = element("label", "rt-transfer-forward");
    const forward = element("input", "rt-checkbox");
    forward.defaultChecked = true;
    forward.type = "checkbox";
    forward.dataset.transferFocus = "forward";
    label.append(forward, "Cho phép chuyển tiếp trong lượt gửi này");

    const relayLabel = element("label", "rt-transfer-forward");
    const relay = element("input", "rt-checkbox");
    relay.type = "checkbox";
    relay.checked = advanceRelay === true;
    relay.dataset.transferFocus = "advance-relay";
    const note = element("p", "rt-transfer-note", "Dữ liệu relay đi qua máy chủ của bên thứ ba.");
    note.id = `advance-relay-note-${offerId}`;
    relay.setAttribute("aria-describedby", note.id);
    relayLabel.append(relay, "Nếu 30 giây chưa nhận thêm được dữ liệu thì tự chuyển sang relay");

    const actions = element("div", "rt-actions");
    const decide = (decision) => emit(root, "ratatoss:offer-decision", {
      offer_id: offerId, decision, allow_forward: decision === "ACCEPT" && forward.checked,
      ...(decision === "ACCEPT" ? { advance_relay: relay.checked } : {}),
    });
    actions.append(
      button("Chấp nhận", "accept", () => decide("ACCEPT"), true),
      button("Từ chối", "decline", () => decide("DECLINE")),
    );
    group.append(label, relayLabel, note, actions);
    return group;
  }

  function withdrawControls(root, offerId) {
    const actions = element("div", "rt-actions");
    const dialog = element("dialog", "rt-dialog");
    dialog.setAttribute("aria-label", "Rút khỏi lượt gửi");
    const trigger = button("Rút khỏi lượt gửi", "withdraw", () => {
      trigger.focus({ preventScroll: true });
      dialog.showModal();
    });
    const cancel = button("Quay lại", "cancel-withdraw", () => dialog.close());
    cancel.autofocus = true;
    const confirm = button("Xác nhận rút", "confirm-withdraw", () => {
      dialog.close();
      emit(root, "ratatoss:offer-withdraw", { offer_id: offerId });
    });
    const choices = element("div", "rt-actions");
    choices.append(cancel, confirm);
    dialog.append(element("p", "rt-transfer-note", "Rút khỏi lượt gửi sẽ dừng tải và chuyển tiếp."),
      choices);
    actions.append(trigger, dialog);
    return actions;
  }

  function renderOffer(root, view) {
    const actionable = view.state === "PENDING" || view.state === "ACCEPTED";
    const sending = actionable && view.ui === "sending";
    const error = actionable && view.ui === "error";
    const status = sending ? "Đang gửi xác nhận"
      : error ? "Gửi xác nhận chưa thành công" : offerStates[view.state];
    const tone = error || view.state === "REVOKED" ? "danger"
      : view.state === "EXPIRED" ? "warning" : "neutral";
    const content = card("Nhận", status, tone);
    content.dataset.offerId = view.offer_id;
    const details = element("dl", "rt-transfer-details");
    field(details, "Tệp", view.file_name);
    field(details, "Người gửi", view.source_name);
    field(details, "Dung lượng", `${number.format(view.size_bytes)} byte`);
    field(details, "Thời hạn", offerDeadline(view.expires_at));
    const space = view.space && typeof view.space === "object" ? view.space : null;
    field(details, "Vị trí lưu", view.save_location ?? space?.location ?? "Chưa chọn vị trí lưu");
    // Block acceptance only when the Node reports the space as known to be insufficient.
    const noSpace = space?.sufficient === false;
    if (space) {
      const volumes = Array.isArray(space.volumes) ? space.volumes : [];
      const list = element("ul", "rt-transfer-space");
      for (const volume of volumes) {
        list.append(element("li", null, `Cần ${number.format(volume.required_bytes)} byte · `
          + `còn trống ${number.format(volume.free_bytes)} byte`));
      }
      field(details, "Dung lượng trống", volumes.length ? list : "Chưa xác định dung lượng trống");
    } else {
      field(details, "Dung lượng trống", "Chưa xác định dung lượng trống");
    }
    content.append(details);

    if (noSpace) {
      content.append(element("p", "rt-transfer-note rt-transfer-danger",
        "Không đủ dung lượng trống ở vị trí lưu. Giải phóng chỗ trống rồi quay lại để chấp nhận."));
    }
    if (view.reason) content.append(element("p", "rt-transfer-note", view.reason));
    let retainedControls = null;
    if (actionable && !sending && view.can_act !== false) {
      const previous = root.firstElementChild;
      const existing = previous?.lastElementChild;
      if (previous?.dataset.offerId === view.offer_id
          && existing?.dataset.offerAction === view.state) {
        retainedControls = existing;
      }
      const controls = retainedControls ?? (view.state === "PENDING"
        ? consentControls(root, view.offer_id, view.advance_relay) : withdrawControls(root, view.offer_id));
      if (view.state === "PENDING") {
        const accept = controls.querySelector('[data-transfer-focus="accept"]');
        accept.disabled = noSpace;
        if (noSpace) accept.title = "Không đủ dung lượng trống";
        else accept.removeAttribute("title");
      }
      if (!retainedControls) {
        controls.dataset.offerAction = view.state;
        content.append(controls);
      }
    }
    replaceView(root, content, [status, view.reason].filter(Boolean).join(". "), retainedControls);
  }

  function etaText(eta, fileVerified = false) {
    if (eta === "estimating") return "Đang ước tính";
    if (!Number.isFinite(eta) || eta < 0 || (eta === 0 && !fileVerified)) return null;
    const seconds = Math.ceil(eta / 1000);
    if (seconds < 60) return `Còn khoảng ${number.format(seconds)} giây`;
    return `Còn khoảng ${number.format(Math.ceil(seconds / 60))} phút`;
  }

  const speedUnits = ["B", "KB", "MB", "GB", "TB"];
  const decimal = new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 1 });

  function speedText(bytesPerSecond) {
    if (!Number.isFinite(bytesPerSecond) || bytesPerSecond < 0) return null;
    let value = bytesPerSecond;
    let unit = 0;
    while (value >= 1024 && unit < speedUnits.length - 1) {
      value /= 1024;
      unit += 1;
    }
    return `${decimal.format(value)} ${speedUnits[unit]}/giây`;
  }

  function progressMeter(view) {
    const meter = element("div", "rt-transfer-meter");
    const label = element("p", "rt-transfer-label", "Byte đã xác minh");
    const count = `${number.format(view.verified_bytes)} / ${number.format(view.total_bytes)} byte`;
    const progress = element("progress", "rt-transfer-progress", count);
    progress.max = view.total_bytes || 1;
    progress.value = view.total_bytes === 0 ? Number(view.file_verified) : view.verified_bytes;
    progress.setAttribute("aria-label", label.textContent);
    progress.setAttribute("aria-valuetext", count);
    meter.append(label, element("p", "rt-transfer-count", count), progress);
    return meter;
  }

  function partialRecipients(recipients) {
    const summary = element("div", "rt-transfer-recipient-summary");
    const verified = recipients.filter((recipient) => recipient.file_verified).length;
    const count = `${number.format(verified)} / ${number.format(recipients.length)} đích xác minh`;
    summary.append(element("p", "rt-transfer-note", count));
    const list = element("ul", "rt-transfer-recipient-list");
    for (const recipient of recipients) {
      if (recipient.file_verified) continue;
      const message = recipient.reason ?? "Chưa xác minh";
      list.append(element("li", "rt-transfer-recipient", `${recipient.device_name} · ${message}`));
    }
    summary.append(list);
    return summary;
  }

  function renderProgress(root, view) {
    const outcome = view.outcome === "partial" ? "Hoàn tất một phần"
      : view.outcome === "canceled" ? "Đã hủy lượt gửi"
      : view.outcome === "no_delivery" ? "Không có đích nào hoàn tất"
      : view.outcome === "complete" && view.file_verified ? "Hoàn tất"
      : view.outcome === "open" && view.connection === "peer_offline" ? "Đang chờ" : null;
    const content = card("Tiến độ", outcome, view.outcome === "complete" ? "success" : "warning");
    content.append(progressMeter(view));
    if (Number.isInteger(view.verified_batches) && Number.isInteger(view.total_batches)
        && view.total_batches > 0 && view.verified_batches >= 0
        && view.verified_batches <= view.total_batches) {
      content.append(element("p", "rt-transfer-note",
        `Batch đã xác minh: ${number.format(view.verified_batches)} / ${number.format(view.total_batches)}`));
    }

    const messages = element("ul", "rt-transfer-messages");
    const announcement = [outcome];
    const report = (text, tone = "neutral") => {
      if (!text) return;
      messages.append(element("li", `rt-transfer-message rt-transfer-${tone}`, text));
      announcement.push(text);
    };
    report(connections[view.connection], view.connection === "waiting_source" ? "warning" : "danger");
    if (view.rechecking) report("Đang kiểm tra dữ liệu đã lưu");
    if (view.reason) report(view.reason, "warning");
    for (const activity of view.activity) report(activities[activity]);
    if (view.file_verified) {
      report("Đã xác minh", "success");
      if (view.receipt === "pending") report("Đã lưu trên máy · chờ báo người gửi");
    }
    if (messages.childElementCount) content.append(messages);
    // speed_bps / eta_seconds come from measured samples; null means no basis yet.
    const measured = Object.hasOwn(view, "speed_bps") || Object.hasOwn(view, "eta_seconds");
    const moving = measured && view.outcome === "open" && !view.file_verified;
    if (moving) {
      const speed = speedText(view.speed_bps);
      content.append(element("p", "rt-transfer-note", `Tốc độ: ${speed ?? "chưa xác định"}`));
    }
    const seconds = view.eta_seconds;
    const measuredEta = moving && Number.isFinite(seconds) ? etaText(seconds * 1000) : null;
    const eta = measuredEta ?? etaText(view.eta, view.file_verified);
    if (moving && !eta) {
      content.append(element("p", "rt-transfer-note", "Thời gian còn lại: chưa xác định"));
    }
    if (eta) content.append(element("p", "rt-transfer-note", eta));
    if (view.eta === "estimating") announcement.push(eta);
    const digest = typeof view.sha256 === "string" && /^[a-f0-9]{64}$/i.test(view.sha256)
      ? view.sha256 : null;
    if (view.file_verified && (view.location || digest)) {
      const details = element("dl", "rt-transfer-details");
      if (view.location) field(details, "Vị trí tệp", view.location);
      if (digest) field(details, "SHA-256", digest);
      content.append(details);
    }
    if (view.outcome === "partial" && view.recipient_results?.length) {
      content.append(partialRecipients(view.recipient_results));
    }
    replaceView(root, content, announcement.filter(Boolean).join(". "));
  }

  window.RatatossTransferUI = Object.freeze({ renderOffer, renderProgress });
})();
