/* Synthetic A/B/C/D scenarios for the UI-05 transfer-flow demo (#129). Not shipped in the wheel. */
import { mountTransferFlow } from "../transfer-flow.js";

const MiB = 1024 * 1024;
const total = 64 * MiB;
const sampleTimes = ["00:10", "00:20", "00:35", "00:45", "01:05"];
const sampleJob = { id: "DEMO-129", filename: "ratatoss-demo-64MiB.bin", strategy: "PLARS" };
const names = { A: "Máy A", B: "Máy B", C: "Máy C", D: "Máy D" };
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

// Larger synthetic fans to check that the diagram scales with the number of Nodes: the source feeds three
// targets directly and every other target receives through a forwarding target.
const scaleCounts = [8, 16];

function scaleState(count) {
  const asOf = sampleTime(0);
  const ids = Array.from({ length: count + 1 }, (_, i) => i === 0 ? "S" : "T" + String(i).padStart(2, "0"));
  const upstream = (i) => i <= 3 ? "S" : ids[((i - 1) % 3) + 1];
  const nodes = ids.map((id, i) => {
    const verified = i === 0 ? 64 : Math.max(0, 64 - i * 4 - (i > 3 ? 8 : 0));
    return {
      device_id: id, display_name: i === 0 ? "Máy nguồn" : "Máy " + String(i).padStart(2, "0"),
      role: i === 0 ? "SOURCE" : "TARGET", connection: i === 6 ? "offline" : i === 9 ? "stale" : "online",
      updated_at: asOf, received_bytes: null, verified_bytes: verified * MiB, file_verified: i !== 0 && verified === 64,
      held_batches: Array.from({ length: Math.floor(verified / 8) }, (_, b) => b),
      forwarding_batches: i >= 1 && i <= 3 && count > 3 ? [Math.floor(verified / 8)] : [], error: i === 6 ? "PEER_OFFLINE" : null,
    };
  });
  const links = ids.slice(1).map((id, k) => ({ from: upstream(k + 1), to: id, kind: k < 3 ? "wan" : "lan",
    measured_at: k < 3 ? null : asOf, goodput_bps: null }));
  return {
    job_id: "DEMO-129-" + count, file_name: "ratatoss-demo-" + count + "-dich.bin", state: "OPEN",
    progress: { total_bytes: total, eta: null }, targets: [],
    transfer_flow: {
      as_of: asOf, strategy: "plars", nodes, links,
      assignments: links.filter((_, k) => k % 2 === 0 && k !== 5).map((link, k) => ({
        assignment_id: "scale-" + k, from: link.from, to: link.to, batch_index: k, state: "RUNNING",
      })),
      events: [{ event_id: "scale", at: asOf, kind: "BATCH_VERIFIED", device_id: "T01", batch_index: 0, code: null }],
    },
  };
}

export function mountSampleTransferFlow() {
  const choices = [...phases.map((phase) => phase.label), ...scaleCounts.map((n) => "Mở rộng · " + n + " đích")];
  const state = (index) => index < phases.length ? sampleState(index) : scaleState(scaleCounts[index - phases.length]);
  return mountTransferFlow({ sample: { choices, state } });
}
