from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from week_audit import stage_gate, summarize


BASE = datetime(2026, 11, 23, tzinfo=timezone.utc)


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def stage(number, start, end, *, action="plan", outcome="stage_complete", status=None, task=None, purpose="training"):
    event = {"time": at(end), "kind": outcome, "stage_kind": action, "stage": number, "purpose": purpose,
             "started_at": at(start), "seconds": end - start, "decision_requests": 1}
    if status is not None:
        event["result_status"] = status
    if task is not None:
        event["task"] = task
    return event


class WeekTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "selected week"
        self.root.mkdir()

    def write(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    def runlog(self, run, rows):
        file = self.root / run / "events.jsonl"
        self.write(file, rows)
        return file

    def test_empty_directory_and_thresholds(self):
        (self.root / "new-run").mkdir()
        result = summarize(self.root)
        self.assertEqual(result["stages"], 0)
        self.assertEqual(result["calendar_seconds"], 0)
        self.assertIsNone(result["initialization_seconds"])
        self.assertIsNone(result["tokens"]["total_tokens"])
        self.assertEqual(result["tokens"]["status"], "not_provided")
        self.assertTrue(stage_gate(self.root, max_active_seconds=1)["allowed"])
        self.assertTrue(stage_gate(self.root / "missing")["allowed"])
        for args in ({"max_active_seconds": float("nan")}, {"max_active_seconds": 0},
                     {"max_consecutive_failures": True}, {"max_consecutive_failures": -1}):
            with self.assertRaises(ValueError):
                stage_gate(self.root, **args)

    def test_resumes_across_runs_without_double_counting_decisions_or_parallel_ranges(self):
        first = self.runlog("a", [stage(1, 10, 20, task="listen:1"),
                                  {"kind": "decision", "time": at(13), "seconds": 3}])
        (first.parent / "manifest.json").write_text(json.dumps(
            {"started_at": at(9), "initialized_at": at(10), "versions": {}, "initialization_seconds": 2}), encoding="utf-8")
        self.runlog("b", [stage(1, 15, 25, task="speak:1", purpose="debug"),
                          stage(2, 65, 67, task="listen:1", action="reconcile", purpose="recovery")])
        report = summarize(self.root)
        self.assertEqual(report["active_seconds"], 19)  # 2 startup + 15 overlapping + 2 recovery
        self.assertEqual((report["calendar_seconds"], report["gap_seconds"]), (59, 40))
        self.assertEqual(report["initialization_seconds"], 2)
        self.assertEqual(report["initializations_measured"], 1)
        self.assertEqual(report["decision_requests"], 3)
        self.assertEqual(report["by_purpose"]["debug"]["active_seconds"], 10)
        self.assertEqual(report["by_task"]["listen:1"]["stages"], 2)
        lesson = summarize(self.root, task="listen:1")
        self.assertEqual((lesson["active_seconds"], lesson["calendar_seconds"]), (12, 57))
        self.assertIsNone(lesson["initialization_seconds"])
        self.assertEqual(lesson["token_overlap_excluded_seconds"], 5)

    def test_failures_recovery_and_budget_are_independent(self):
        self.runlog("a", [stage(1, 1, 3, task="listen:1", outcome="stage_failed"),
                          stage(2, 3, 4, action="weekly"),
                          stage(3, 5, 6, action="review", task="speak:1", status="needs_review")])
        self.runlog("b", [stage(1, 7, 8, outcome="stage_failed", status="paused"),
                          stage(2, 9, 11, action="plan", purpose="debug")])
        gate = stage_gate(self.root, max_consecutive_failures=2)
        self.assertEqual((gate["allowed"], gate["reason"], gate["consecutive_failures"]), (False, "failure_limit", 2))
        for bypass in ({"read_only": True}, {"recovery": True}):
            self.assertTrue(stage_gate(self.root, max_consecutive_failures=2, **bypass)["allowed"])
        self.runlog("b", [{"time": at(12), "kind": "week_recovered", "checkpoint": f"a/stage-{n:03}/checkpoint.json"}
                          for n in (1, 3)])
        report = summarize(self.root)
        self.assertEqual((report["consecutive_failures"], report["peak_consecutive_failures"]), (0, 2))
        self.assertEqual(report["outcomes"]["paused"], 1)
        self.assertEqual(stage_gate(self.root, max_active_seconds=7)["reason"], "active_budget")
        self.assertTrue(stage_gate(self.root, max_consecutive_failures=2)["allowed"])

    def test_missing_stage_terminal_is_never_inferred_from_the_next_start(self):
        self.runlog("a", [{"kind":"stage_started","stage":1,"time":at(5),"task":"went-offline"}])
        self.runlog("b", [stage(1, 100, 101, action="weekly")])
        self.assertEqual(stage_gate(self.root, max_active_seconds=10)["reason"], "unfinished_stage")
        self.runlog("b", [{"kind": "week_recovered", "time": at(102)}])
        result = summarize(self.root)
        self.assertEqual((result["unclosed_stages"], result["unreconciled_stages"], result["active_seconds"]), (1, 0, 1))
        self.assertEqual(result["outcomes"]["complete"], 1)
        self.assertTrue(stage_gate(self.root, max_active_seconds=10)["allowed"])

    def test_recovery_recognizes_alternate_os_spelling_of_its_worker_directory(self):
        log = self.runlog("long worker directory", [stage(1, 1, 2, task="A", outcome="stage_failed")])
        directory = log.parent
        if os.name == "nt":
            import ctypes
            buffer = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetShortPathNameW(str(directory), buffer, len(buffer))
            if not length or Path(buffer.value) == directory:
                self.skipTest("The test volume does not create short directory names")
            alias = Path(buffer.value)
        else:
            alias = self.root.parent / "alias"
            alias.symlink_to(directory, target_is_directory=True)
        checkpoint = alias / "stage-001" / "checkpoint.json"
        self.runlog("resumed", [{"kind":"week_recovered","time":at(3),"task":"A","checkpoint":str(checkpoint)}])
        report = summarize(self.root)
        self.assertEqual((report["verified_recoveries"], report["consecutive_failures"]), (1, 0))

    def test_old_and_duplicate_receipts_only_resolve_their_original_stage(self):
        def receipt(time, checkpoint, task="A"):
            return {"kind": "week_recovered", "time": at(time), "checkpoint": checkpoint, "task": task}
        def started(number):
            return {"kind": "stage_started", "time": at(number + 8), "stage": number, "stage_kind": "plan", "task": "A"}
        existing = self.runlog("old", [stage(1, 1, 2, task="A", outcome="stage_failed"),
                                       stage(2, 2, 3, task="B", status="needs_review"), started(3), started(4)])
        first = str(existing.parent / "stage-001" / "checkpoint.json")
        self.runlog("new", [receipt(5, first), receipt(13, first), receipt(14, "old/stage-004/checkpoint.json", "B"),
                            receipt(15, "../outside/stage-004/checkpoint.json"),
                            receipt(15, "old/stage-4/checkpoint.json"),
                            {"kind":"week_recovered", "time":at(16), "task":"A"}])
        report = summarize(self.root)
        self.assertEqual((report["peak_consecutive_failures"], report["consecutive_failures"]), (2, 1))
        self.assertEqual((report["verified_recoveries"], report["unreconciled_stages"]), (1, 2))
        self.runlog("old", [receipt(17, "stage-003/checkpoint.json")])
        report = summarize(self.root, task="A")
        self.assertEqual((report["verified_recoveries"], report["unreconciled_stages"]), (2, 1))
        self.assertEqual((report["outcomes"]["failed"], report["consecutive_failures"]), (1, 0))
        # Recording the amount of evidence while it was being gathered never erases a different task's failure.
        self.assertEqual(summarize(self.root, task="B")["consecutive_failures"], 1)
        opened = {"kind":"stage_started", "time":at(20), "stage":1, "stage_kind":"next_task", "read_only":False}
        self.runlog("entry", [opened, receipt(21, "stage-001/checkpoint.json", "listen:42")])
        entry = summarize(self.root, task="listen:42")
        self.assertEqual((entry["runs"], entry["unclosed_stages"], entry["unreconciled_stages"], entry["verified_recoveries"]),
                         (1, 1, 0, 1))

    def test_only_confirmed_progress_resets_new_worker_commands(self):
        rows = [(1, "next_task", "outcome_unknown"), (2, "discover", "available"),
                (3, "history", "unknown"), (4, "recover", "needs_review"), (5, "materials", "capture_needed"),
                (6, "materials", "ambiguous"), (7, "history", "attempt_listed"), (8, "discover", "navigation_ambiguous"),
                (9, "next_task", "in_progress")]
        self.runlog("new", [stage(n, n, n+1, action=kind, status=value) for n, kind, value in rows])
        report = summarize(self.root)
        self.assertEqual(report["consecutive_failures"], 3)
        self.assertEqual(report["outcomes"]["needs_review"], 5)
        self.assertEqual(report["by_kind"]["materials"]["result_statuses"], {"ambiguous":1, "capture_needed":1})
        self.runlog("new", [stage(10, 11, 12, action="next_task", status="opened")])
        report = summarize(self.root)
        self.assertEqual((report["consecutive_failures"], report["peak_consecutive_failures"]), (0, 3))

    def test_explicit_read_only_controls_interrupted_navigation_and_preparation(self):
        rows = [(1, "materials", True), (2, "review", False), (3, "history", None),
                (4, "discover", True), (5, "recover", True), (6, "materials", False), (7, "next_task", False)]
        for n, kind, readonly in rows:
            start = {"kind":"stage_started", "time":at(n), "stage":n, "stage_kind":kind}
            if readonly is not None:
                start["read_only"] = readonly
            self.runlog("active", [start])
        report = summarize(self.root)
        self.assertEqual((report["unclosed_stages"], report["unreconciled_stages"]), (7, 3))
        self.assertEqual(report["runs"], 1)

    def test_recovery_cannot_clear_another_tasks_unconfirmed_input(self):
        def started(n, task, kind):
            return {"kind":"stage_started","stage":n,"time":at(n),"task":task,"stage_kind":kind}
        readonly = dict(started(3, "B", "review"), read_only=True)
        self.runlog("run", [started(1, "A", "plan"), started(2, "B", "pre"), readonly,
                            {"kind":"week_recovered","time":at(4)}])
        self.assertEqual(summarize(self.root)["unreconciled_stages"], 2)
        self.runlog("run", [{"kind":"week_recovered","time":at(5),"task":"A"}])
        self.assertEqual(summarize(self.root, task="B")["unreconciled_stages"], 1)
        self.assertEqual(summarize(self.root, task="A")["unreconciled_stages"], 0)
        self.runlog("run", [{"kind":"week_recovered","time":at(6),"task":"B"}])
        self.assertTrue(stage_gate(self.root, max_active_seconds=10)["allowed"])

    def test_freezes_copies_and_incomplete_tail(self):
        data = [stage(1, 3, 4)]
        manifest = {"versions":{},"started_at":at(3),"initialization_seconds":1}
        for name in ("run", "recovered-copy"):
            path = self.runlog(name, data)
            (path.parent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        frozen = self.runlog("runtime", [stage(2, 17, 18)])
        (frozen.parent / "runtime-manifest.json").write_text("{}", encoding="utf-8")
        audio = self.runlog("run/stage-001/audio", [])
        (audio.parent / "capture.wav").touch()
        (audio.parent / "ready.json").write_text("{}")
        audio.write_text("{not a worker event}\n")
        unrelated = self.runlog("materials/sample", [])
        unrelated.write_text("{unrelated media event}\n")
        (unrelated.parent / "manifest.json").write_text("{unfinished material export")
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"kind":"stage')
        report = summarize(self.root)
        self.assertEqual((report["runs"], report["stages"], report["active_seconds"]), (1, 1, 2))
        self.assertEqual(report["incomplete_event_files"], 1)
        self.runlog("run", [stage(1, 7, 8)])
        self.assertEqual(stage_gate(self.root, max_active_seconds=1)["reason"], "audit_unavailable")
        self.assertTrue(stage_gate(self.root, max_active_seconds=1, read_only=True)["allowed"])

    def test_token_attribution_uses_disjoint_half_open_windows_and_only_unambiguous_scope(self):
        self.runlog("a", [stage(1, 10, 20, task="A"), stage(2, 30, 40, task="A")])
        self.runlog("b", [stage(1, 15, 18, task="B"), stage(2, 50, 51, task="C")])
        log = self.root / "usage.jsonl"
        def row(sec):
            return {"type":"assistant/message","time":int((BASE.timestamp()+sec)*1000),
                    "data":{"content":"PRIVATE CONTENT","usage":{"inputTokens":3,"cacheReadTokens":2,
                             "cacheWriteTokens":0,"outputTokens":1,"totalTokens":6}}}
        self.write(log, [row(t) for t in (10, 15, 18, 20, 25, 30, 40)])
        full = summarize(self.root, usage_logs=[log])["tokens"]
        self.assertEqual((full["usage_updates"], full["total_tokens"]), (4, 24))
        scoped = summarize(self.root, task="A", usage_logs=[log])
        self.assertEqual(scoped["token_overlap_excluded_seconds"], 3)
        self.assertEqual(scoped["tokens"]["usage_updates"], 3)
        self.assertEqual(scoped["calendar_window_tokens"]["usage_updates"], 6)
        self.assertEqual(scoped["calendar_window_tokens"]["total_tokens"], 36)
        self.assertEqual(scoped["tokens"]["uncached_input_tokens"], 9)
        self.assertNotIn("PRIVATE", json.dumps(scoped))
        missing = summarize(self.root, task="C", usage_logs=[log])["tokens"]
        self.assertEqual(missing, {"status":"no_matching_updates","usage_updates":0,"total_tokens":None})
        with self.assertRaisesRegex(ValueError, "same usage"):
            summarize(self.root, usage_logs=[log, log])
        extra = row(22)
        extra["data"]["usage"]["cacheWriteTokens"] = 3
        log.write_text("".join(json.dumps(r) + "\n" for r in [row(10), extra, row(30)]), encoding="utf-8")
        outside = summarize(self.root, usage_logs=[log])
        self.assertEqual(outside["tokens"]["total_tokens"], 12)
        self.assertEqual(outside["calendar_window_tokens"]["status"], "invalid_usage_metadata")
        extra["time"] = row(35)["time"]
        self.write(log, [extra])
        self.assertEqual(summarize(self.root, usage_logs=[log])["tokens"]["status"], "invalid_usage_metadata")

    def test_codex_duplicates_straddling_a_gap_and_invalid_cumulative_usage(self):
        self.runlog("a", [stage(1, 1, 10), stage(2, 20, 30)])
        log = self.root / "codex.jsonl"
        def usage(total):
            return {"input_tokens":total,"cached_input_tokens":0,"output_tokens":0,"total_tokens":total}
        def row(sec, total, last):
            return {"type":"event_msg","timestamp":at(sec),"payload":{"type":"token_count","info":{
                "total_token_usage":usage(total),"last_token_usage":usage(last)}}}
        self.write(log, [row(2,10,10), row(15,40,30), row(20,40,30), row(23,45,5)])
        report = summarize(self.root, usage_logs=[log])
        self.assertEqual(report["tokens"]["total_tokens"], 15)
        duplicate = row(17,40,30)
        duplicate["payload"]["info"]["last_token_usage"] = None
        log.write_text("".join(json.dumps(r) + "\n" for r in [row(2,10,10),row(15,40,30),duplicate,row(23,45,5)]),
                       encoding="utf-8")
        self.assertEqual(summarize(self.root, usage_logs=log)["tokens"]["total_tokens"], 15)
        self.write(log, [row(25, 70, 6)])
        self.assertEqual(summarize(self.root, usage_logs=[log])["tokens"]["status"], "invalid_usage_metadata")

    def test_cli_reads_a_legacy_stage_without_device_or_external_dependencies(self):
        event = stage(1, 11, 15)
        del event["started_at"], event["purpose"]
        self.runlog("legacy", [event])
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(Path(__file__).with_name("week_audit.py")),
                               str(self.root), "--purpose", "training"], check=True, capture_output=True, encoding="utf-8")
        report = json.loads(proc.stdout)
        self.assertEqual((report["active_seconds"], report["start"], report["unlabeled_stages"]), (4, at(11), 1))


if __name__ == "__main__":
    unittest.main()
