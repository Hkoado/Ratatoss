"""Project a controller job into the loopback UI's transfer-flow contract."""

from collections import defaultdict

from .controller.registry import online, utc


def record_event(registry, job_id, device_id, kind, batch_id=None):
    registry.db.execute(
        "INSERT INTO audit(job_id, target_device_id, result_code, batch_id, occurred_at_ms) VALUES (?, ?, ?, ?, ?)",
        (job_id, device_id, kind, batch_id, registry.now_ms),
    )


def record_connections(registry):
    members = registry.rows(
        "SELECT m.job_id, d.*, (SELECT a.result_code FROM audit a WHERE a.job_id = m.job_id "
        "AND a.target_device_id = m.device_id AND a.result_code IN ('NODE_ONLINE','NODE_OFFLINE') "
        "ORDER BY a.event_id DESC LIMIT 1) AS last_state "
        "FROM job_members m JOIN devices d USING(device_id) JOIN jobs j USING(job_id) "
        "WHERE j.state = 'OPEN'",
    )
    for device in members:
        up = online(device, registry.now_ms)
        previous = device["last_state"]
        if (up and previous != "NODE_ONLINE") or (not up and previous == "NODE_ONLINE"):
            record_event(registry, device["job_id"], device["device_id"], "NODE_ONLINE" if up else "NODE_OFFLINE")


def transfer_flow(registry, status, viewer, member_ids):
    job_id = status["job_id"]
    source_id = status["source_device_id"]
    source_view = viewer == source_id
    visible = member_ids | {source_id, viewer}
    devices = [row for row in registry.rows(
        "SELECT d.*, m.reconciled_epoch, r.verified_at_ms FROM job_members m JOIN devices d USING(device_id) "
        "LEFT JOIN receipts r ON r.job_id = m.job_id AND r.target_device_id = m.device_id WHERE m.job_id = ? "
        "ORDER BY d.device_id", (job_id,),
    ) if source_view or row["device_id"] in visible]
    inventory = defaultdict(list)
    for row in registry.rows(
        "SELECT device_id, batch_id, size_bytes FROM inventory JOIN job_batches USING(job_id,batch_id) "
        "WHERE job_id = ? ORDER BY batch_id", (job_id,),
    ):
        inventory[row["device_id"]].append((row["batch_id"], row["size_bytes"]))
    assignments = []
    forwarding = defaultdict(list)
    connections = {row["device_id"]: row for row in devices}
    for row in registry.rows(
        "SELECT assignment_id, source_device_id, target_device_id, batch_id, state, source_epoch, target_epoch "
        "FROM assignments WHERE job_id = ? AND state IN ('OFFERED','RUNNING') AND expires_at_ms > ? "
        "ORDER BY created_at_ms, assignment_id", (job_id, registry.now_ms),
    ):
        sender, receiver = row["source_device_id"], row["target_device_id"]
        if (sender not in connections or receiver not in connections
                or not source_view and viewer not in (sender, receiver)
                or any(not online(connections[id_], registry.now_ms)
                       or connections[id_]["connection_epoch"] != row[epoch]
                       for id_, epoch in ((sender, "source_epoch"), (receiver, "target_epoch")))):
            continue
        assignments.append({"assignment_id": row["assignment_id"], "from": sender, "to": receiver,
                            "batch_index": row["batch_id"], "state": row["state"]})
        if sender != source_id and row["state"] == "RUNNING":
            forwarding[sender].append(row["batch_id"])

    nodes = []
    for row in devices:
        device = row["device_id"]
        view_progress = source_view or device == viewer
        known = view_progress and (row["reconciled_epoch"] is not None or bool(inventory[device]))
        heartbeat = row["heartbeat_at_ms"]
        connection = "online" if online(row, registry.now_ms) else "offline" if heartbeat is not None else "unknown"
        nodes.append({
            "device_id": device, "display_name": row["display_name"] if view_progress or device == source_id else None,
            "role": "SOURCE" if device == source_id else "TARGET", "connection": connection,
            "updated_at": utc(heartbeat) if heartbeat is not None else None, "received_bytes": None,
            "verified_bytes": sum(size for _, size in inventory[device]) if known else None,
            "file_verified": bool(row["verified_at_ms"] is not None) if view_progress and device != source_id else None,
            "held_batches": [index for index, _ in inventory[device]] if known else None,
            "forwarding_batches": sorted(set(forwarding[device])) if view_progress else None, "error": None,
        })

    links = []
    measured_pairs = set()
    for row in registry.rows(
        "SELECT r.* FROM route_measurements r "
        "JOIN job_members s ON s.job_id = ? AND s.device_id = r.source_device_id "
        "JOIN job_members t ON t.job_id = s.job_id AND t.device_id = r.target_device_id "
        "ORDER BY r.source_device_id, r.target_device_id, r.measured_at_ms DESC, r.kind",
        (job_id,),
    ):
        sender, receiver = row["source_device_id"], row["target_device_id"]
        if (sender not in connections or receiver not in connections
                or not source_view and viewer not in (sender, receiver)
                or (sender, receiver) in measured_pairs):
            continue
        measured_pairs.add((sender, receiver))
        links.append({"from": sender, "to": receiver, "kind": row["kind"],
                      "measured_at": utc(row["measured_at_ms"]), "goodput_bps": row["goodput_bps"]})

    events = []
    kinds = ("NODE_ONLINE", "NODE_OFFLINE", "INVENTORY_RECONCILED", "BATCH_INVALIDATED",
             "ACKED", "LATE_ACKNOWLEDGED")
    for row in registry.rows(
        "SELECT event_id, occurred_at_ms, target_device_id, batch_id, result_code FROM audit WHERE job_id = ? "
        "AND result_code IN (?, ?, ?, ?, ?, ?) ORDER BY occurred_at_ms DESC, event_id DESC", (job_id, *kinds),
    ):
        kind, device = row["result_code"], row["target_device_id"]
        if device not in connections or not (source_view or device == viewer or kind.startswith("NODE_")):
            continue
        events.append((row["occurred_at_ms"], {
            "event_id": f"audit-{row['event_id']}", "at": utc(row["occurred_at_ms"]), "device_id": device,
            "batch_index": row["batch_id"], "code": None,
            "kind": "BATCH_VERIFIED" if kind in ("ACKED", "LATE_ACKNOWLEDGED") else kind,
        }))
        if len(events) == 50:
            break
    for row in devices:
        device, verified = row["device_id"], row["verified_at_ms"]
        if verified is not None and (source_view or device == viewer):
            events.append((verified, {"event_id": f"receipt-{device}", "at": utc(verified),
                                      "device_id": device, "kind": "FILE_VERIFIED",
                                      "batch_index": None, "code": None}))
    events.sort(key=lambda item: item[0], reverse=True)
    return {"as_of": utc(registry.now_ms), "strategy": "fixed", "nodes": nodes, "assignments": assignments,
            "links": links, "events": [event for _, event in events[:50]]}
