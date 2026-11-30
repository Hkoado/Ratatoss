#!/usr/bin/env python3
"""Summarize a measured R2.2 runs.csv/transfers.csv pair as JSON.

Pass a third JSON file mapping caller-defined configuration names to objects
with a run_ids array and an optional matched_controls array. For example:

    {"wan-64": {"run_ids": ["r1", "r2"], "matched_controls": ["plars_static"]}}

Each non-warmup runs.csv ID belongs to exactly one configuration. A matched_controls
entry attests that the named baseline and plars used matching conditions in
each scenario in this configuration, including conditions outside the CSV
such as topology, allowed routes, bottlenecks, and resource budgets. Use
separate configurations when the comparison conditions differ.

Warmups (repeat=0) are listed separately and excluded from the statistics.
An identifiable measurement needs a positive repeat, an integer seed, and
an evidence reference. Duplicate identities within a scenario and baseline
are excluded as a set. The original rows and their CSV references remain
in the report, and status totals include them.

WAN byte statistics are split by measurement scope. Unscoped values remain
in the run records, with a count but without aggregate statistics. Groups
with conflicting locked conditions retain their rows and status totals.
Their aggregate measurement statistics are suppressed.

Comparisons check CSV conditions across both groups, including failed and
timed-out runs. Each side needs at least five identifiable, distinct
performed runs with complete conditions and at least one passing run with
makespan. Blocked and not_run entries do not count as performed.

Use --run-evidence for controller-clock destination receipts and additional
relay and retry measurements. See bench/README.md for the evidence format.
"""

import argparse
import csv
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

if __package__:
    from .validate_bench_csv import RUNS_MEASURE_FIELDS, validate_csv
else:
    from validate_bench_csv import RUNS_MEASURE_FIELDS, validate_csv


MEASUREMENTS = sorted(RUNS_MEASURE_FIELDS)
PERFORMED_STATUSES = {"pass", "fail", "timeout"}
EVIDENCE_MEASUREMENTS = ("relay_payload_bytes", "retry_count")
MIN_PERFORMED_RUNS = 5
CONDITION_FIELDS = (
    "gate", "commit", "os", "croc_version", "croc_sha256", "relay_config",
    "network_profile", "fixture_sha256", "file_bytes", "batch_mib",
    "rx_slots", "tx_slots",
)


def nonempty_string(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def index_configurations(configurations, measured_ids, warmup_ids):
    if not isinstance(configurations, dict):
        raise ValueError("The comparison configuration must be a JSON object")

    by_run = {}
    controls = {}
    for name, configuration in configurations.items():
        if not nonempty_string(name) or not isinstance(configuration, dict):
            raise ValueError("Each comparison configuration needs a nonempty name and an object")
        run_ids = configuration.get("run_ids")
        if not isinstance(run_ids, list) or not all(map(nonempty_string, run_ids)):
            raise ValueError(f"{name}: run_ids must be an array of nonempty run IDs")
        matched = configuration.get("matched_controls", [])
        if not isinstance(matched, list) or not all(map(nonempty_string, matched)):
            raise ValueError(f"{name}: matched_controls must be an array of baseline names")
        if "plars" in matched or len(set(matched)) != len(matched):
            raise ValueError(f"{name}: matched_controls must be distinct controls for PLARS")
        controls[name] = sorted(matched)

        for run_id in run_ids:
            if run_id in by_run:
                raise ValueError(f"Run {run_id!r} is assigned more than once")
            by_run[run_id] = name

    missing = measured_ids - by_run.keys()
    unknown = by_run.keys() - measured_ids - warmup_ids
    if missing or unknown:
        raise ValueError(f"Missing run assignments: {sorted(missing)}. Unknown runs: {sorted(unknown)}.")
    return by_run, controls


def read_runs(path):
    runs = []
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        for row in reader:
            run_id = row["run_id"].strip()
            scenario = row["scenario"].strip()
            baseline = row["baseline"].strip()
            if not scenario or not baseline:
                raise ValueError(f"Run {run_id!r} needs a scenario and baseline")

            repeat = row["repeat"].strip()
            if repeat:
                try:
                    repeat = int(repeat)
                except ValueError as error:
                    raise ValueError(f"Run {run_id!r}: repeat must be a nonnegative integer") from error
                if repeat < 0:
                    raise ValueError(f"Run {run_id!r}: repeat must be a nonnegative integer")
            else:
                repeat = None

            values = {}
            for field in MEASUREMENTS:
                cell = row[field].strip()
                if not cell:
                    values[field] = None
                    continue
                try:
                    value = int(cell)
                except ValueError:
                    try:
                        value = float(cell)
                    except ValueError:
                        value = None
                if value is None or value < 0 or (isinstance(value, float) and not math.isfinite(value)):
                    raise ValueError(f"Run {run_id!r}: {field} must be a finite nonnegative number")
                values[field] = value

            runs.append({
                "run_id": run_id,
                "scenario": scenario,
                "baseline": baseline,
                "repeat": repeat,
                "seed": row["seed"].strip(),
                "status": row["status"],
                "evidence_ref": row["evidence_ref"].strip(),
                "source_csv_line": reader.line_num,
                "notes": row["notes"],
                "measurements": values,
                "wan_measurement_scope": row["wan_measurement_scope"].strip(),
                "conditions": {key: row[key].strip() for key in CONDITION_FIELDS},
            })
    return runs


def read_transfer_targets(path):
    targets_by_run = defaultdict(set)
    with path.open(encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source, strict=True):
            target = row["target_peer"].strip()
            if target:
                targets_by_run[row["run_id"].strip()].add(target)
    return targets_by_run


def apply_run_evidence(runs, evidence, transfer_targets):
    """Attach controller-clock receipts and derive makespan for new evidence."""
    if not isinstance(evidence, dict):
        raise ValueError("Run evidence must be a JSON object keyed by run ID")
    known = {run["run_id"] for run in runs}
    required = {
        run["run_id"] for run in runs
        if run["status"] in PERFORMED_STATUSES and run["repeat"] != 0
    }
    missing, unknown = required - evidence.keys(), evidence.keys() - known
    if missing or unknown:
        raise ValueError(f"Missing run evidence: {sorted(missing)}. Unknown runs: {sorted(unknown)}.")

    for run in runs:
        run_id = run["run_id"]
        if run_id not in evidence:
            continue
        if run["status"] not in PERFORMED_STATUSES:
            raise ValueError(f"Run {run_id!r}: unperformed runs cannot have run evidence")
        record = evidence[run_id]
        if not isinstance(record, dict) or record.keys() - {
            "started_monotonic_ms", "expected_targets", "receipts", *EVIDENCE_MEASUREMENTS,
        }:
            raise ValueError(f"Run {run_id!r}: invalid run evidence fields")

        started = record.get("started_monotonic_ms")
        targets = record.get("expected_targets")
        receipts = record.get("receipts")
        if "started_monotonic_ms" not in record or (
            started is not None and (type(started) is not int or started < 0)
        ):
            raise ValueError(f"Run {run_id!r}: started_monotonic_ms must be a nonnegative integer or null")
        if not isinstance(targets, list) or not targets or not all(map(nonempty_string, targets)) or (
            len(set(targets)) != len(targets)
        ):
            raise ValueError(f"Run {run_id!r}: expected_targets must contain distinct target IDs")
        target_ids = set(targets)
        undeclared = transfer_targets.get(run_id, set()) - target_ids
        if undeclared:
            raise ValueError(f"Run {run_id!r}: expected_targets omits transfers.csv target_peer: {sorted(undeclared)}")
        if not isinstance(receipts, dict) or receipts.keys() - target_ids:
            raise ValueError(f"Run {run_id!r}: receipts must be keyed by expected target ID")

        fixture = run["conditions"]["fixture_sha256"].lower()
        if len(fixture) != 64 or any(char not in "0123456789abcdef" for char in fixture):
            raise ValueError(f"Run {run_id!r}: run evidence needs a valid fixture SHA-256")
        target_receipts = dict.fromkeys(targets)
        for target, receipt in receipts.items():
            if not isinstance(receipt, dict) or receipt.keys() != {"received_monotonic_ms", "sha256"}:
                raise ValueError(f"Run {run_id!r}, target {target!r}: invalid receipt fields")
            received, digest = receipt["received_monotonic_ms"], receipt["sha256"]
            if type(received) is not int or received < 0 or (started is not None and received < started):
                raise ValueError(f"Run {run_id!r}, target {target!r}: receipt time must be at or after the start")
            if not isinstance(digest, str) or digest.lower() != fixture:
                raise ValueError(f"Run {run_id!r}, target {target!r}: receipt SHA-256 does not match the fixture")
            target_receipts[target] = {
                "received_monotonic_ms": received,
                "sha256": fixture,
                "elapsed_ms": None if started is None else received - started,
            }

        makespan = None
        if started is not None and len(receipts) == len(targets):
            makespan = max(receipt["elapsed_ms"] for receipt in target_receipts.values())
        elif run["status"] == "pass":
            raise ValueError(f"Run {run_id!r}: pass requires a start time and a verified receipt for every expected target")
        measurements = run["measurements"]
        if measurements["makespan_ms"] is not None and measurements["makespan_ms"] != makespan:
            raise ValueError(f"Run {run_id!r}: CSV makespan does not match the verified destination receipts")
        measurements["makespan_ms"] = makespan
        for field in EVIDENCE_MEASUREMENTS:
            value = record.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"Run {run_id!r}: {field} must be a nonnegative integer or null")
            measurements[field] = value
        run["started_monotonic_ms"] = started
        run["destination_receipts"] = target_receipts


def measurement_key(run):
    if run["repeat"] is None or not run["evidence_ref"]:
        return None
    try:
        seed = int(run["seed"])
    except ValueError:
        return None
    return run["scenario"], run["baseline"], run["repeat"], seed, run["evidence_ref"]


def classify_measurements(runs):
    by_identity = defaultdict(list)
    for run in runs:
        if run["status"] not in PERFORMED_STATUSES:
            run["measurement_identity"] = "not_performed"
        elif (key := measurement_key(run)) is None:
            run["measurement_identity"] = "missing_identity"
        else:
            by_identity[key].append(run)
    for matches in by_identity.values():
        identity = "identified" if len(matches) == 1 else "duplicate_evidence"
        for run in matches:
            run["measurement_identity"] = identity


def measurement_stats(values):
    return {
        "count": len(values),
        "median": median(values) if values else None,
        "min": min(values, default=None),
        "max": max(values, default=None),
    }


def condition_conflicts(runs):
    conflicts = {}
    for field in CONDITION_FIELDS:
        by_value = defaultdict(list)
        for run in runs:
            value = run["conditions"][field]
            if value:
                by_value[value].append(run["run_id"])
        if len(by_value) > 1:
            conflicts[field] = dict(by_value)
    return conflicts


def summarize_group(runs):
    status_counts = Counter(run["status"] for run in runs)
    conflicts = condition_conflicts(runs)
    passing = [run for run in runs if run["status"] == "pass" and run["measurement_identity"] == "identified"]
    stats = {}
    wan_by_scope = defaultdict(list)
    if not conflicts:
        fields = MEASUREMENTS + [
            field for field in EVIDENCE_MEASUREMENTS if any(field in run["measurements"] for run in runs)
        ]
        for field in fields:
            if field == "wan_wire_bytes":
                continue
            stats[field] = measurement_stats([
                run["measurements"][field] for run in passing
                if run["measurements"][field] is not None
            ])
        for run in passing:
            value = run["measurements"]["wan_wire_bytes"]
            if value is not None:
                wan_by_scope[run["wan_measurement_scope"]].append(value)
    return {
        "passed": status_counts["pass"],
        "total": len(runs),
        "status_counts": dict(status_counts),
        "statistics_status": "conflicting_conditions" if conflicts else "available",
        "passing_measurement_stats": stats,
        "passing_wan_wire_bytes_by_scope": {
            scope: measurement_stats(values) for scope, values in wan_by_scope.items() if scope
        },
        "unscoped_passing_wan_wire_bytes_count": None if conflicts else len(wan_by_scope.get("", [])),
        "condition_conflicts": conflicts,
        "runs": runs,
    }


def compare_makespan(plars, control):
    performed = [
        [run for run in runs if run["measurement_identity"] == "identified"]
        for runs in (plars, control)
    ]
    samples = [
        [run for run in runs if run["status"] == "pass" and run["measurements"]["makespan_ms"] is not None]
        for runs in performed
    ]
    plars_samples, control_samples = samples
    counts = {
        "plars_count": len(plars_samples),
        "control_count": len(control_samples),
        "plars_performed": len(performed[0]),
        "control_performed": len(performed[1]),
    }
    conflicts = condition_conflicts(plars + control)
    incomplete = [
        run["run_id"] for run in plars + control
        if run["status"] in PERFORMED_STATUSES and not all(run["conditions"].values())
    ]
    if conflicts or incomplete:
        return {
            **counts, "status": "unmatched_csv_conditions",
            "condition_conflicts": conflicts, "incomplete_condition_run_ids": incomplete,
        }
    if min(counts["plars_performed"], counts["control_performed"]) < MIN_PERFORMED_RUNS:
        return {**counts, "status": "insufficient_performed_runs"}
    if not plars_samples or not control_samples:
        return {**counts, "status": "insufficient_makespan"}

    plars_median, control_median = (
        median(run["measurements"]["makespan_ms"] for run in sample) for sample in samples
    )
    return {
        **counts,
        "status": "compared",
        "plars_median_ms": plars_median,
        "control_median_ms": control_median,
        "plars_slower": plars_median > control_median,
    }


def summarize_runs(runs_path, transfers_path, configurations, *, run_evidence=None):
    errors = validate_csv(runs_path, transfers_path)
    if errors:
        raise ValueError("\n".join(errors))

    runs = read_runs(runs_path)
    if run_evidence is not None:
        apply_run_evidence(runs, run_evidence, read_transfer_targets(transfers_path))
    warmups = [run for run in runs if run["repeat"] == 0]
    measured = [run for run in runs if run["repeat"] != 0]
    by_run, controls = index_configurations(
        configurations, {run["run_id"] for run in measured}, {run["run_id"] for run in warmups},
    )
    classify_measurements(measured)
    grouped = defaultdict(list)
    for run in measured:
        key = (run["scenario"], by_run[run["run_id"]], run["baseline"])
        grouped[key].append(run)

    groups = []
    comparisons = []
    for (scenario, configuration, baseline), members in sorted(grouped.items()):
        groups.append({
            "scenario": scenario,
            "configuration": configuration,
            "baseline": baseline,
            **summarize_group(members),
        })
        if baseline == "plars":
            for control in controls[configuration]:
                comparisons.append({
                    "scenario": scenario,
                    "configuration": configuration,
                    "control": control,
                    **compare_makespan(members, grouped.get((scenario, configuration, control), [])),
                })

    return {
        "source_runs_csv": str(runs_path),
        "groups": groups,
        "comparisons": comparisons,
        "excluded_warmups": [
            {**run, "configuration": by_run.get(run["run_id"])} for run in warmups
        ],
    }


def main():
    parser = argparse.ArgumentParser(
        description="Summarize R2.2 benchmark CSVs and confirmed PLARS comparisons.",
        epilog="\n".join(__doc__.splitlines()[2:]),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("runs", type=Path, help="Path to runs.csv")
    parser.add_argument("transfers", type=Path, help="Path to transfers.csv")
    parser.add_argument("configurations", type=Path, help="Path to the comparison configuration JSON")
    parser.add_argument("--run-evidence", type=Path, help="JSON with controller-clock receipts and relay/retry metrics")
    args = parser.parse_args()
    try:
        with args.configurations.open(encoding="utf-8-sig") as source:
            configurations = json.load(source)
        run_evidence = None
        if args.run_evidence is not None:
            with args.run_evidence.open(encoding="utf-8-sig") as source:
                run_evidence = json.load(source)
            if run_evidence is None:
                raise ValueError("Run evidence must be a JSON object keyed by run ID")
        summary = summarize_runs(args.runs, args.transfers, configurations, run_evidence=run_evidence)
        output = json.dumps(summary, indent=2, sort_keys=True, allow_nan=False)
    except (csv.Error, OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
