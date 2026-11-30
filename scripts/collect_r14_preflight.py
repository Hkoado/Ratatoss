#!/usr/bin/env python3
"""Build or verify bench/artifacts/r14-preflight/readiness.json for issue #104.

The #11 demo preflight has two checks. `same-installer-abcd` needs one installer
SHA-256 on A/B/C/D, a loopback UI on every machine, an enrollment, and at least
one peer that confirms the pair at both ends. `measured-lan-bc` needs a real
B<->C LAN transfer in both directions between two different machines, with the
Croc version, the locked configuration and a direct or relay path.

Pass a UTF-8 JSON session file with the observation record. Each `evidence`
entry is a relative path to raw data or a redacted log stored next to the
session file; text evidence must decode as UTF-8 or UTF-16 and every secret
field must be masked, while screenshots and other media skip the scan. The
command hashes those files and writes the readiness report read by the Issue
readiness workflow. `--output` must sit in the session folder so the recorded
paths stay valid for the workflow and for `--check`. A check becomes `pass` only
when every requirement of that check is present; otherwise it stays `blocked`
with the missing items and without evidence. Cases carried over from #9 are
copied to `handoff-cases` with their own status and reason, so the handoff is
tracked separately from the two preflight checks.

Usage:
  python -m scripts.collect_r14_preflight --session session.json \
    --output bench/artifacts/r14-preflight/readiness.json
  python -m scripts.collect_r14_preflight --check \
    bench/artifacts/r14-preflight/readiness.json
"""

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

NODES = ("A", "B", "C", "D")
CHECKS = ("same-installer-abcd", "measured-lan-bc")
DIRECTIONS = ("b-to-c", "c-to-b")
HANDOFF_CASES = ("paired-target", "consent-before-rx", "tab-reopen", "session-limit")
STATUSES = ("pass", "fail", "timeout", "blocked", "not_run")
ROUTES = ("direct", "relay")
SHA256 = re.compile(r"[a-f0-9]{64}")
MEDIA = re.compile(r"\.(?:png|jpe?g|gif|webp|mp4|webm|pdf)$", re.IGNORECASE)
REDACTED_VALUES = ("<redacted>", "[redacted]", "***", "…", "...")
# (field name, pattern). Group 1 is the value that must be masked. Field names
# may be quoted as in JSON; reports name the field, never the value.
_KEY = r"""["']?\s*[:=]\s*"""
SECRET_FIELDS = (
    ("CROC_SECRET", re.compile(r"(?i)croc_secret" + _KEY + r"(\S+)")),
    ("CROC_PASS", re.compile(r"(?i)croc_pass" + _KEY + r"(\S+)")),
    ("--pass", re.compile(r"(?<![\w-])--pass(?:\s+|=)(\S+)")),
    ("--pair-key", re.compile(r"(?<![\w-])--pair-key(?:\s+|=)(\S+)")),
    ("Croc code", re.compile(r"(?i)send this code[^:\n]*:\s*(\S+)")),
    ("Croc code", re.compile(r"(?i)code is:\s*(\S+)")),
    ("Croc code", re.compile(r"(?i)please run:\s*(?:croc\s+)?(\S+)")),
    ("Croc code", re.compile(r"(?i)(?:^|\s)croc(?:\.exe)?\s+(?:--yes\s+)?(\d{4}-[\w-]+)")),
    ("bearer token", re.compile(r"(?i)authorization:\s*bearer\s+(\S+)")),
    ("password", re.compile(r"(?i)password" + _KEY + r"(\S+)")),
    ("token", re.compile(r"(?i)token" + _KEY + r"(\S+)")),
)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def redacted_value(value):
    """Accept a value whose secret part is masked."""
    cleaned = value.strip().strip("\"'`,;()[]")
    folded = cleaned.casefold()
    if not folded:
        return False
    return any(folded == marker or folded.startswith(marker) for marker in REDACTED_VALUES)


def leak_in_text(text):
    """Return the field name of the first unredacted secret, never the value."""
    for line in text.splitlines():
        for name, pattern in SECRET_FIELDS:
            for match in pattern.finditer(line):
                if not redacted_value(match.group(1)):
                    return f"{name} is not redacted"
    return None


def evidence_text(path):
    """Return (text, blocker). Text must be scannable; media files skip the scan.

    UTF-16 is checked before UTF-8: UTF-16 text without a BOM is often valid UTF-8
    with a NUL between characters, which would hide every secret from the scan.
    """
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), None
        except UnicodeDecodeError:
            return None, "text evidence cannot be decoded and scanned"
    if b"\x00" not in data:
        try:
            return data.decode("utf-8-sig"), None
        except UnicodeDecodeError:
            pass
    if MEDIA.search(path.name):
        return None, None
    if len(data) % 2 == 0 and b"\x00" in data:
        # No BOM: the NUL bytes sit at odd offsets for little endian ASCII text.
        encoding = "utf-16-le" if data[1::2].count(0) >= data[0::2].count(0) else "utf-16-be"
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            text = None
        if text is not None and "\x00" not in text:
            return text, None
    return None, "text evidence cannot be decoded and scanned"


def leaked_secret(path):
    """Return an evidence blocker for an unredacted secret or an unscannable log."""
    text, blocker = evidence_text(path)
    if blocker:
        return blocker
    return leak_in_text(text) if text is not None else None


def inside(base, relative):
    """Resolve a relative evidence path and keep it inside the record folder."""
    if relative.is_absolute() or ".." in relative.parts:
        return None
    path = (base / relative).resolve()
    return path if path.is_relative_to(base.resolve()) else None


def evidence_files(entries, base, label, problems):
    """Resolve, redaction-check and hash the evidence files of one record."""
    evidence = {}
    if not isinstance(entries, list) or not entries:
        problems.append(f"{label} needs at least one evidence file")
        return evidence
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            problems.append(f"{label} has an evidence entry that is not a path")
            continue
        relative = Path(entry)
        path = inside(base, relative)
        if path is None:
            problems.append(f"{label} evidence must stay in the session folder: {entry}")
            continue
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f"{label} evidence is missing or empty: {entry}")
            continue
        blocker = leaked_secret(path)
        if blocker:
            problems.append(f"{label} evidence is not publishable ({blocker}): {entry}")
            continue
        evidence[relative.as_posix()] = digest(path)
    return evidence


def text_blocker(container, field, label, problems):
    value = container.get(field)
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{label} needs a nonempty {field}")
        return None
    return value.strip()


def check_installer(record, base):
    """Check `same-installer-abcd` and return (problems, evidence)."""
    problems = []
    evidence = {}
    installer = record.get("installer")
    if not isinstance(installer, dict):
        problems.append("installer record is missing the candidate version and SHA-256")
        installer = {}
    text_blocker(installer, "version", "installer", problems)
    expected = installer.get("sha256")
    if not isinstance(expected, str) or not SHA256.fullmatch(expected):
        problems.append("installer needs a lowercase SHA-256 of the candidate installer")
        expected = None
    evidence.update(evidence_files(installer.get("evidence"), base, "installer", problems))

    nodes = record.get("nodes")
    if not isinstance(nodes, dict):
        problems.append("nodes must be an object keyed by A, B, C and D")
        nodes = {}
    missing = [node for node in NODES if not isinstance(nodes.get(node), dict)]
    if missing:
        problems.append(f"nodes missing from the session: {', '.join(missing)}")
    pairs = {}
    for node in NODES:
        entry = nodes.get(node)
        if not isinstance(entry, dict):
            continue
        label = f"node {node}"
        text_blocker(entry, "os", label, problems)
        if entry.get("installer_sha256") != expected:
            problems.append(f"{label} did not install the candidate installer SHA-256")
        if entry.get("loopback_ui") is not True:
            problems.append(f"{label} did not open the local loopback UI")
        if entry.get("enrolled") is not True:
            problems.append(f"{label} did not enroll with the controller")
        peers = entry.get("paired_with")
        confirmed = []
        if not isinstance(peers, list) or not peers:
            problems.append(f"{label} has no paired peer")
        else:
            for peer in peers:
                if peer not in NODES or peer == node:
                    problems.append(f"{label} lists an invalid paired peer: {peer!r}")
                elif peer not in confirmed:
                    confirmed.append(peer)
        pairs[node] = confirmed
        evidence.update(evidence_files(entry.get("evidence"), base, label, problems))
    for node, peers in pairs.items():
        if peers and not any(node in pairs.get(peer, []) for peer in peers):
            problems.append(f"node {node} has no peer that confirms the pair at both ends")
    return problems, evidence


def check_lan(record, base):
    """Check `measured-lan-bc` and return (problems, evidence)."""
    problems = []
    evidence = {}
    lan = record.get("lan_bc")
    if not isinstance(lan, dict):
        problems.append("lan_bc record is missing the B<->C measurement")
        return problems, evidence
    text_blocker(lan, "croc_version", "lan_bc", problems)
    croc_sha256 = lan.get("croc_sha256")
    if not isinstance(croc_sha256, str) or not SHA256.fullmatch(croc_sha256):
        problems.append("lan_bc needs the lowercase SHA-256 of the Croc executable")
    config = lan.get("config")
    if not isinstance(config, dict) or not config:
        problems.append("lan_bc needs the locked Croc configuration")
        config = {}
    text_blocker(config, "relay", "lan_bc config", problems)
    route = config.get("route")
    if route not in ROUTES:
        problems.append(f"lan_bc config route must be {' or '.join(ROUTES)}; "
                        "an unknown path is not a measured LAN transfer")
        route = None
    flags = config.get("flags")
    if not isinstance(flags, list) or any(not isinstance(flag, str) for flag in flags):
        problems.append("lan_bc config needs a flags array of Croc flags")

    machines = lan.get("machine_ids")
    if not isinstance(machines, dict):
        problems.append("lan_bc needs machine_ids to prove B and C are different machines")
        machines = {}
    machine_b = text_blocker(machines, "B", "lan_bc machine_ids", problems)
    machine_c = text_blocker(machines, "C", "lan_bc machine_ids", problems)
    if machine_b and machine_c and machine_b.casefold() == machine_c.casefold():
        problems.append("lan_bc needs B and C on two different machines; "
                        "the session records the same machine")

    directions = lan.get("directions")
    if not isinstance(directions, dict):
        problems.append("lan_bc needs both B->C and C->B measurements")
        directions = {}
    for direction in DIRECTIONS:
        measurement = directions.get(direction)
        if not isinstance(measurement, dict):
            problems.append(f"lan_bc is missing the {direction} measurement")
            continue
        label = f"lan_bc {direction}"
        source, target = direction.split("-to-")
        if (str(measurement.get("from")).upper(), str(measurement.get("to")).upper()) != (
                source.upper(), target.upper()):
            problems.append(f"{label} must travel from {source.upper()} to {target.upper()}")
        observed = measurement.get("route")
        if observed not in ROUTES:
            problems.append(f"{label} needs the observed route ({' or '.join(ROUTES)}) "
                            "from its own path evidence")
        elif route is not None and observed != route:
            problems.append(f"{label} took the {observed} route but the locked config is {route}")
        byte_count = measurement.get("bytes")
        if type(byte_count) is not int or byte_count <= 0:
            problems.append(f"{label} needs a positive payload byte count")
        payload = measurement.get("payload_sha256")
        if not isinstance(payload, str) or not SHA256.fullmatch(payload):
            problems.append(f"{label} needs the verified payload SHA-256")
        elapsed = measurement.get("elapsed_ms")
        if (type(elapsed) not in (int, float) or not math.isfinite(elapsed)
                or elapsed <= 0):
            problems.append(f"{label} needs a finite positive elapsed_ms")
        evidence.update(evidence_files(measurement.get("evidence"), base, label, problems))
    return problems, evidence


def handoff_cases(record, base):
    """Copy the #9 cases that this session re-runs, keeping their real status."""
    supplied = record.get("cases")
    if supplied is None:
        supplied = {}
    if not isinstance(supplied, dict):
        raise ValueError("cases must be an object keyed by the #9 case names")
    unknown = sorted(set(supplied) - set(HANDOFF_CASES))
    if unknown:
        raise ValueError(f"unknown handoff cases: {', '.join(unknown)}")

    results = {}
    for name in HANDOFF_CASES:
        entry = supplied.get(name)
        if entry is None:
            results[name] = {
                "status": "not_run",
                "reason": "Chưa có kết quả cho ca này trong phiếu phiên.",
            }
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"case {name} must be an object")
        status = entry.get("status")
        if status not in STATUSES:
            raise ValueError(f"case {name} needs one of {', '.join(STATUSES)}")
        if status != "pass":
            reason = entry.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"case {name} needs a reason for status {status}")
            results[name] = {"status": status, "reason": reason.strip()}
            continue
        problems = []
        evidence = evidence_files(entry.get("evidence"), base, f"case {name}", problems)
        if problems:
            results[name] = {"status": "blocked", "reason": "; ".join(problems)}
        else:
            results[name] = {"status": "pass", "evidence": evidence}
    return results


def result(name, problems, evidence):
    if problems:
        return {"status": "blocked", "reason": "; ".join(problems)}
    if not evidence:
        return {"status": "blocked", "reason": f"{name} has no evidence files"}
    return {"status": "pass", "evidence": evidence}


def build_report(record, base):
    """Return the readiness report for one session record."""
    installer_problems, installer_evidence = check_installer(record, base)
    lan_problems, lan_evidence = check_lan(record, base)
    return {
        "checks": {
            "same-installer-abcd": result(
                "same-installer-abcd", installer_problems, installer_evidence),
            "measured-lan-bc": result("measured-lan-bc", lan_problems, lan_evidence),
        },
        "handoff-cases": handoff_cases(record, base),
    }


def evidence_problems(base, label, evidence):
    """Check every evidence entry of a written report against the files on disk."""
    if not isinstance(evidence, dict):
        return []
    problems = []
    for filename, expected in evidence.items():
        if not isinstance(expected, str) or not SHA256.fullmatch(expected):
            problems.append(f"{label}: {filename} needs a lowercase SHA-256")
            continue
        relative = Path(filename)
        path = inside(base, relative)
        if path is None:
            problems.append(f"{label}: {filename} must stay in the report folder")
            continue
        if not path.is_file() or digest(path) != expected:
            problems.append(f"{label}: {filename} does not match its recorded SHA-256")
        elif blocker := leaked_secret(path):
            problems.append(f"{label}: {filename} is not publishable ({blocker})")
    return problems


def report_problems(report_path):
    """Mirror the Issue readiness rules against a written report."""
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        return ["readiness report must be a JSON object"]
    checks = report.get("checks")
    if not isinstance(checks, dict):
        return ["readiness report needs a checks object"]
    problems = []
    for name in CHECKS:
        check = checks.get(name)
        if not isinstance(check, dict):
            problems.append(f"{name}: missing result")
            continue
        status = check.get("status")
        if status == "pass":
            evidence = check.get("evidence")
            if not isinstance(evidence, dict) or not evidence:
                problems.append(f"{name}: pass needs evidence files")
            problems.extend(evidence_problems(report_path.parent, name, evidence))
        elif status not in STATUSES:
            problems.append(f"{name}: unknown status {status!r}")
        elif not str(check.get("reason") or "").strip():
            problems.append(f"{name}: {status} needs a reason")
    cases = report.get("handoff-cases")
    if not isinstance(cases, dict):
        problems.append("handoff-cases must be an object")
        return problems
    for name in HANDOFF_CASES:
        case = cases.get(name)
        if not isinstance(case, dict):
            problems.append(f"handoff-cases {name}: missing result")
            continue
        status = case.get("status")
        if status == "pass":
            evidence = case.get("evidence")
            if not isinstance(evidence, dict) or not evidence:
                problems.append(f"handoff-cases {name}: pass needs evidence files")
            problems.extend(evidence_problems(report_path.parent, name, evidence))
        elif status not in STATUSES:
            problems.append(f"handoff-cases {name}: unknown status {status!r}")
        elif not str(case.get("reason") or "").strip():
            problems.append(f"handoff-cases {name}: {status} needs a reason")
    return problems


def write_report(report, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                      encoding="utf-8", newline="\n")


def summarise(report):
    lines = []
    for name, check in report["checks"].items():
        lines.append(f"{name}: {check['status']}")
        if "reason" in check:
            lines.extend(f"  - {item}" for item in check["reason"].split("; "))
    for name, case in report["handoff-cases"].items():
        lines.append(f"{name}: {case['status']}")
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--session", type=Path,
                        help="session JSON with the A/B/C/D and B<->C observations")
    action.add_argument("--check", type=Path, metavar="READINESS",
                        help="verify an existing readiness report and its evidence")
    parser.add_argument("--output", type=Path,
                        help="where to write the readiness report")
    args = parser.parse_args(argv)

    if args.session:
        if args.output is None:
            parser.error("--output is required with --session")
        session = args.session.resolve()
        output = args.output.resolve()
        if output.parent != session.parent:
            parser.error("--output must be written next to --session so evidence paths stay valid")
        record = json.loads(session.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("session file must hold a JSON object")
        report = build_report(record, session.parent)
        write_report(report, output)
        print(f"wrote {output}")
        print("\n".join(summarise(report)))
        return 0

    report = args.check.resolve()
    problems = report_problems(report)
    if problems:
        print("\n".join(problems))
        return 1
    print(f"{report} matches its evidence")
    return 0


if __name__ == "__main__":
    sys.exit(main())
