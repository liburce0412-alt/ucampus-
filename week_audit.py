"""Audit a selected week of local worker stages and check optional limits at stage boundaries."""
import argparse
from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path

from usage_audit import FIELDS, audit, counters, timestamp


PURPOSES = ("training", "recovery", "debug")
TERMINAL = {"stage_complete", "stage_failed"}
EVENTS = TERMINAL | {"stage_started", "week_recovered"}
EVENT_MARKERS = tuple(f'"{kind}"' for kind in EVENTS)
PROGRESS = {"plan", "pre", "review", "open_task", "transcribe"}
READS = {"observe", "weekly", "week_status", "transcribe", "reconcile", "discover", "history", "recover"}
DISCOVERY_OK = {"met", "week_met", "available", "in_progress"}
SUCCESS_STATUSES = {
    "discover": DISCOVERY_OK,
    "next_task": DISCOVERY_OK | {"opened"},
    "materials": {"available", "linked", "capture_needed"},
    "history": {"attempt_listed", "report_visible"},
    "recover": {"recovered"},
    "reconcile": {"expected_state_visible"},
}
TOKEN_FIELDS = ("usage_updates", *FIELDS, "uncached_input_tokens")


def _moment(value):
    if not isinstance(value, str):
        raise ValueError("Worker timestamps must include a timezone")
    return timestamp(value).astimezone(timezone.utc)


def _seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Expected a finite nonnegative duration")
    return value


def _merged(intervals):
    merged = []
    for start, end in sorted(intervals):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _length(intervals):
    return sum((end - start).total_seconds() for start, end in intervals)


def _exclude(windows, other):
    """Drop simultaneous out-of-scope activity from timestamp-based token attribution."""
    result, i = [], 0
    for start, end in windows:
        while i < len(other) and other[i][1] <= start:
            i += 1
        j, cursor = i, start
        while j < len(other) and other[j][0] < end:
            left, right = other[j]
            if left > cursor:
                result.append((cursor, left))
            cursor = max(cursor, right)
            j += 1
        if cursor < end:
            result.append((cursor, end))
    return result


@dataclass(frozen=True)
class Stage:
    run: tuple
    number: int
    start: datetime
    end: datetime
    seconds: float
    purpose: str
    task: str | None
    kind: str
    outcome: str
    result_status: str | None
    decisions: int

    @property
    def active(self):
        return self.start, self.start + timedelta(seconds=self.seconds)

    @property
    def key(self):
        return self.run, self.number


def _linked(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _manifest(directory):
    file = directory / "manifest.json"
    if _linked(file) or not file.is_file():
        return (directory,), None
    with file.open(encoding="utf-8-sig") as stream:
        text = stream.read(1_048_577)
    # A selected week can also contain course-material manifests and other tools' exports.
    if '"versions"' not in text or '"started_at"' not in text:
        return (directory,), None
    if len(text) > 1_048_576:
        raise ValueError("Worker manifest exceeds 1 MiB")
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("versions"), dict) or not data.get("started_at"):
        return (directory,), None
    # Copies of the same worker must not double its stages or its startup time.
    run = (_moment(data["started_at"]), data.get("serial"), data.get("uid"), data.get("display_id"))
    duration = data.get("initialization_seconds")
    if duration is None:
        return run, None
    finish = _moment(data.get("initialized_at") or data["started_at"])
    return run, (finish - timedelta(seconds=_seconds(duration)), finish)


def _terminal(run, number, row, end):
    duration = _seconds(row.get("seconds"))
    start = _moment(row["started_at"]) if row.get("started_at") else end - timedelta(seconds=duration)
    purpose, task = row.get("purpose", "training"), row.get("task")
    kind, status = row.get("stage_kind"), row.get("result_status")
    decisions = row.get("decision_requests", 0)
    if (end < start or purpose not in PURPOSES or not isinstance(kind, str) or not kind
            or (status is not None and not isinstance(status, str))
            or (task is not None and not isinstance(task, str)) or type(decisions) is not int or decisions < 0):
        raise ValueError("Malformed worker stage metadata")
    if status in ("paused", "stopped", "cancelled"):
        outcome = "paused"
    elif row["kind"] == "stage_failed":
        outcome = "failed"
    elif (status in ("needs_review", "failed", "error", "unavailable")
          or (status is not None and kind in SUCCESS_STATUSES and status not in SUCCESS_STATUSES[kind])):
        outcome = "needs_review"
    else:
        outcome = "complete"
    return Stage(run, number, start, end, duration, purpose, task, kind, outcome, status, decisions)


def _record(table, key, value):
    if key in table and table[key] != value:
        raise ValueError("Conflicting records for the same worker stage")
    table[key] = value


def _walk_error(error):
    raise error


def _checkpoint_keys(root, directory, checkpoint, runs):
    """Resolve local log references against indexed workers without opening checkpoint files."""
    if not isinstance(checkpoint, str) or not checkpoint or checkpoint.startswith(("//", "\\\\")):
        return set()
    path = Path(checkpoint)
    if path.name != "checkpoint.json" or ".." in path.parts:
        return set()
    prefix, sep, suffix = path.parent.name.partition("-")
    if prefix != "stage" or not sep or len(suffix) < 3 or not suffix.isascii() or not suffix.isdecimal():
        return set()
    try:
        number = int(suffix)
    except ValueError:
        return set()
    if suffix != f"{number:03}":
        return set()
    parents = {path.parent.parent} if path.is_absolute() else {base / path.parent.parent for base in (root, directory)}
    matches = set()
    for parent in parents:
        try:
            # Windows can record the short (8.3) spelling of an existing worker directory.
            resolved = parent.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(root) and resolved in runs:
            matches.add((runs[resolved], number))
    return matches


def _recoveries(root, receipts, runs, stages, pending):
    # An old log with no checkpoint can corroborate at most one unambiguously
    # identifiable stage. A repeated observation must never release another input.
    targets = {key: (s.end, s.task, s.purpose) for key, s in stages.items()
               if s.outcome in ("failed", "needs_review") and s.kind not in ("recover", "history", "reconcile")}
    targets.update({key: value[:3] for key, value in pending.items() if not value[3]})
    confirmed = {}
    for when, directory, checkpoint, label in sorted(receipts, key=lambda row: row[0]):
        keys = targets if checkpoint is None else _checkpoint_keys(root, directory, checkpoint, runs)
        candidates = [key for key in keys if key in targets and targets[key][0] <= when
                      and (label is None or targets[key][1] == label or (checkpoint is not None and targets[key][1] is None))]
        if len(candidates) == 1:
            key = candidates[0]
            confirmed.setdefault(key, (when, targets[key][1] or label, targets[key][2]))
    return confirmed


def _load(root):
    stages, starts, receipts, initial, runs = {}, {}, [], {}, {}
    partial_files = 0
    for folder, dirs, names in os.walk(root, onerror=_walk_error):
        directory = Path(folder)
        dirs[:] = [d for d in dirs if d not in {".git", ".venv", "__pycache__"} and not _linked(directory / d)]
        if "runtime-manifest.json" in names:
            dirs.clear()
            continue
        if "events.jsonl" not in names and "manifest.json" not in names:
            continue
        if "capture.wav" in names and "ready.json" in names and "manifest.json" not in names:
            continue
        run, init = _manifest(directory)
        runs[directory] = run
        worker_log = isinstance(run[0], datetime)
        if init is not None:
            _record(initial, run, init)
        log = directory / "events.jsonl"
        if "events.jsonl" not in names or _linked(log):
            continue
        with log.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                if not worker_log and not any(marker in line for marker in EVENT_MARKERS):
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    if not line.endswith("\n"):
                        partial_files += 1
                        break  # A concurrent append can end mid-record.
                    raise ValueError("Malformed complete line in worker events") from None
                if not isinstance(row, dict) or not isinstance(row.get("kind"), str) or row["kind"] not in EVENTS:
                    continue
                worker_log = True
                end = _moment(row.get("time"))
                if row["kind"] == "week_recovered":
                    label = row.get("task")
                    if label is not None and not isinstance(label, str):
                        raise ValueError("Malformed recovery task label")
                    receipts.append((end, directory, row.get("checkpoint"), label))
                    continue
                number = row.get("stage")
                if type(number) is not int or number < 1:
                    raise ValueError("Expected a positive worker stage number")
                key = run, number
                if row["kind"] == "stage_started":
                    start = _moment(row.get("started_at") or row["time"])
                    read_only = row.get("read_only", row.get("stage_kind") in READS)
                    label, purpose = row.get("task"), row.get("purpose", "training")
                    if type(read_only) is not bool or purpose not in PURPOSES or (label is not None and not isinstance(label, str)):
                        raise ValueError("Malformed worker stage start")
                    _record(starts, key, (start, label, purpose, read_only))
                else:
                    _record(stages, key, _terminal(run, number, row, end))
    pending = {key: value for key, value in starts.items() if key not in stages}
    confirmed = _recoveries(root, receipts, runs, stages, pending)
    # A card may be bound only after a lost entry response is later verified.
    # Its exact receipt can attribute that specific original stage to the lesson.
    for key, (_, label, _) in confirmed.items():
        if label and key in stages and stages[key].task is None:
            stages[key] = replace(stages[key], task=label)
        elif label and key in pending and pending[key][1] is None:
            start, _, purpose, read_only = pending[key]
            pending[key] = (start, label, purpose, read_only)
    known = {r for r in runs.values() if isinstance(r[0], datetime)} | {r for r, _ in starts} | {r for r, _ in stages}
    return list(stages.values()), pending, confirmed, initial, partial_files, known


def _token_rows(path):
    # Keep only usage metadata; conversations can be orders of magnitude larger.
    moments, rows = [], []
    previous_codex = None
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if '"token_count"' not in line and '"assistant/message"' not in line:
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            payload = event.get("payload")
            if (event.get("type") == "event_msg" and isinstance(payload, dict) and
                    payload.get("type") == "token_count" and payload.get("info") is not None):
                info = payload["info"]
                if not isinstance(info, dict):
                    raise ValueError("Missing Codex usage metadata")
                total = counters(info.get("total_token_usage"))
                if total == previous_codex:
                    continue  # A duplicate may omit the previous update's per-call counters.
                previous_codex = total
                compact = {"type": "event_msg", "timestamp": event["timestamp"], "payload": {"type": "token_count",
                           "info": {k: info.get(k) for k in ("total_token_usage", "last_token_usage")}}}
                moment = _moment(event["timestamp"])
            elif event.get("type") == "assistant/message":
                data = event.get("data")
                if not isinstance(data, dict):
                    raise ValueError("Missing DSH message metadata")
                if data.get("usage") is None:
                    continue
                ms = event.get("time")
                if type(ms) is not int or ms < 0:
                    raise ValueError("Invalid DSH millisecond timestamp")
                compact = {"type": "assistant/message", "time": ms, "data": {"usage": data["usage"]}}
                moment = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
            else:
                continue
            moments.append(moment)
            rows.append(json.dumps(compact, separators=(",", ":")))
    return moments, rows


def _window_counts(moments, rows, windows):
    # The first call checks cumulative deltas across the *whole* log, also across
    # gaps. Each following ordered slice includes the preceding cumulative value.
    yield audit(rows, *windows[0])
    ordered = all(a <= b for a, b in zip(moments, moments[1:]))
    for start, end in windows[1:]:
        if ordered:
            lo, hi = bisect_left(moments, start), bisect_left(moments, end)
            if lo < hi:
                yield audit(rows[max(0, lo - 1):hi], start, end)
        else:
            yield audit(rows, start, end)


def _token_reports(logs, groups):
    """Read each specified usage log once, counting separate time scopes independently."""
    if isinstance(logs, (str, os.PathLike)):
        logs = (logs,)
    results = {scope: {"status": "not_provided" if not logs else "no_stage_window", "total_tokens": None}
               for scope, windows in groups.items() if not logs or not windows}
    if len(results) == len(groups):
        return results
    totals = {scope: dict.fromkeys(TOKEN_FIELDS, 0) for scope in groups}
    schemas = {scope: set() for scope in groups}
    identities = set()
    def incomplete(reason):
        return {scope: results.get(scope, {"status": reason, "total_tokens": None}) for scope in groups}
    for name in logs:
        try:
            path = Path(name).resolve(strict=True)
            stat = path.stat()
        except OSError:
            return incomplete("log_unavailable")
        identity = (stat.st_dev, stat.st_ino) if stat.st_ino else path
        if identity in identities:
            raise ValueError("Do not count the same usage log twice")
        identities.add(identity)
        try:
            moments, rows = _token_rows(path)
        except OSError:
            return incomplete("log_unavailable")
        except (ValueError, KeyError, TypeError, OverflowError):
            return incomplete("invalid_usage_metadata")
        for scope, windows in groups.items():
            if scope in results:
                continue
            try:
                for counts in _window_counts(moments, rows, windows):
                    schemas[scope].add(counts["schema"])
                    for key in TOKEN_FIELDS:
                        totals[scope][key] += counts[key]
            except (ValueError, KeyError, TypeError, OverflowError):
                results[scope] = {"status": "invalid_usage_metadata", "total_tokens": None}
    for scope, counts in totals.items():
        if scope in results:
            continue
        if counts["usage_updates"]:
            results[scope] = {"status": "measured", "log_count": len(identities), "schemas": sorted(schemas[scope]), **counts}
        else:
            results[scope] = {"status": "no_matching_updates", "usage_updates": 0, "total_tokens": None}
    return results


def _failure_window(stages, confirmed):
    """Count outstanding failures since successful training progress; retain the historical peak."""
    changes = []
    for stage in stages:
        if stage.purpose == "debug":
            continue
        if stage.outcome == "failed" or (stage.outcome == "needs_review" and stage.kind not in ("recover", "history", "reconcile")):
            changes.append((stage.end, 1, stage.key))
        elif (stage.outcome == "complete" and stage.purpose == "training"
              and (stage.kind in PROGRESS or (stage.kind == "next_task" and stage.result_status == "opened"))):
            changes.append((stage.end, 0, stage.key))
    changes.extend((when, 2, key) for key, (when, _, _) in confirmed.items())
    outstanding, peak = set(), 0
    for _, action, key in sorted(changes, key=lambda change: change[:2]):
        if action == 0:
            outstanding.clear()
        elif action == 1:
            outstanding.add(key)
            peak = max(peak, len(outstanding))
        else:
            outstanding.discard(key)
    return len(outstanding), peak


def summarize(week_root, *, task=None, purpose=None, usage_logs=()):
    """Measure explicit worker stages. Token attribution uses their half-open UTC windows."""
    root = Path(week_root).resolve(strict=True)
    if not root.is_dir() or root == Path(root.anchor):
        raise ValueError("Select one worker or week directory")
    if task is not None and (not isinstance(task, str) or not task.strip()):
        raise ValueError("Use an exact nonempty task label")
    if purpose is not None and purpose not in PURPOSES:
        raise ValueError("Unknown stage purpose")
    stages, pending, confirmed, initial, partial, known = _load(root)
    scoped = task is not None or purpose is not None
    def selected(label, category):
        return (task is None or task == label) and (purpose is None or purpose == category)
    chosen = [s for s in stages if selected(s.task, s.purpose)]
    startup = [] if scoped else list(initial.values())
    active = _merged([s.active for s in chosen] + startup)
    wall = _merged([(s.start, s.end) for s in chosen] + startup)
    spans = [(s.start, max(s.end, s.active[1])) for s in chosen] + startup
    first = min((a for a, _ in spans), default=None)
    last = max((b for _, b in spans), default=None)
    calendar = (last - first).total_seconds() if spans else 0
    elapsed = _length(active)
    unfinished = {key: stage for key, stage in pending.items() if selected(stage[1], stage[2])}
    recovered = {key: record for key, record in confirmed.items() if selected(record[1], record[2])}
    kinds = ("complete", "failed", "needs_review", "paused")
    outcomes = {kind: sum(s.outcome == kind for s in chosen) for kind in kinds}
    by_purpose = {p: {"stages": sum(s.purpose == p for s in chosen),
                       "active_seconds": round(_length(_merged(s.active for s in chosen if s.purpose == p)), 3)}
                  for p in PURPOSES}
    by_task = {}
    for label in sorted({s.task for s in chosen if s.task}):
        group = [s for s in chosen if s.task == label]
        by_task[label] = {"stages": len(group), "active_seconds": round(_length(_merged(s.active for s in group)), 3),
                          "failed": sum(s.outcome == "failed" for s in group),
                          "needs_review": sum(s.outcome == "needs_review" for s in group)}

    by_kind = {}
    for kind in sorted({s.kind for s in chosen}):
        group = [s for s in chosen if s.kind == kind]
        statuses = {}
        for s in group:
            if s.result_status is not None:
                statuses[s.result_status] = statuses.get(s.result_status, 0) + 1
        by_kind[kind] = {"stages": len(group), "result_statuses": statuses,
                         "active_seconds": round(_length(_merged(s.active for s in group)), 3)}
    streak, peak = _failure_window(chosen, recovered)

    other = _merged([(s.start, s.end) for s in stages if not selected(s.task, s.purpose)] +
                    (list(initial.values()) if scoped else []))
    token_windows = _exclude(wall, other)
    usage = _token_reports(usage_logs, {"tokens": token_windows, "calendar_window_tokens": [(first, last)] if calendar else []})
    runs = ({s.run for s in chosen} | {run for run, _ in unfinished}) if scoped else known
    return {"task": task, "purpose": purpose, "runs": len(runs),
            "stages": len(chosen), "outcomes": outcomes, "by_purpose": by_purpose, "by_task": by_task, "by_kind": by_kind,
            "unlabeled_stages": sum(not s.task for s in chosen),
            "active_seconds": round(elapsed, 3), "calendar_seconds": round(calendar, 3),
            "gap_seconds": round(max(0, calendar - elapsed), 3),
            "initialization_seconds": round(_length(_merged(startup)), 3) if startup else None,
            "initializations_measured": None if scoped else len(initial),
            "start": first.isoformat() if first else None, "end": last.isoformat() if last else None,
            "decision_requests": sum(s.decisions for s in chosen),
            "consecutive_failures": streak, "peak_consecutive_failures": peak,
            "unclosed_stages": len(unfinished), "verified_recoveries": len(recovered),
            "unreconciled_stages": sum(not stage[3] and key not in confirmed for key, stage in unfinished.items()),
            "incomplete_event_files": partial,
            "token_overlap_excluded_seconds": round(_length(wall) - _length(token_windows), 3), **usage}


def stage_gate(week_root, *, max_active_seconds=None, max_consecutive_failures=None, read_only=False, recovery=False):
    """Check limits before starting a new action. The currently running action is never interrupted."""
    if max_active_seconds is not None and _seconds(max_active_seconds) == 0:
        raise ValueError("The active time budget must be positive")
    if max_consecutive_failures is not None and (type(max_consecutive_failures) is not int or max_consecutive_failures < 1):
        raise ValueError("The failure limit must be a positive integer")
    if type(read_only) is not bool or type(recovery) is not bool:
        raise ValueError("Read-only and recovery flags must be boolean")
    if max_active_seconds is None and max_consecutive_failures is None:
        return {"allowed": True, "reason": None, "active_seconds": None, "consecutive_failures": None}
    try:
        report = summarize(week_root)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return {"allowed": read_only or recovery, "reason": "audit_unavailable",
                "active_seconds": None, "consecutive_failures": None}
    reason = None
    if report["unreconciled_stages"]:
        reason = "unfinished_stage"
    elif max_active_seconds is not None and report["active_seconds"] >= max_active_seconds:
        reason = "active_budget"
    elif max_consecutive_failures is not None and report["consecutive_failures"] >= max_consecutive_failures:
        reason = "failure_limit"
    return {"allowed": reason is None or read_only or recovery, "reason": reason,
            "active_seconds": report["active_seconds"], "consecutive_failures": report["consecutive_failures"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("week_root", type=Path)
    parser.add_argument("--task", help="Exact task label recorded by the worker")
    parser.add_argument("--purpose", choices=PURPOSES)
    parser.add_argument("--usage-log", type=Path, action="append", default=[], help="Repeat for distinct execution logs")
    args = parser.parse_args()
    try:
        report = summarize(args.week_root, task=args.task, purpose=args.purpose, usage_logs=args.usage_log)
    except (OSError, ValueError, OverflowError) as error:
        parser.exit(1, str(error) + "\n")
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
