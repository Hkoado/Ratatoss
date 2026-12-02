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

export function mountSampleTransferFlow() {
  return mountTransferFlow({ sample: { choices: phases.map((phase) => phase.label), state: sampleState } });
}
