import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bridge_client import Client, OutcomeUnknown
from project_paths import SKILL
from task_discovery import capture_plan, inspect_card, player_clocks, visible_questions
from training_worker import Worker
from workflow_session import Runner, validate


def page(*labels, buttons=()):
    return {f"0.{i}": {"text": text, "enabled": True, "clickable": text in buttons} for i, text in enumerate(labels)}


def home(kind, count=0):
    return page("U听力" if kind == "listen" else "U口语", "自适应训练", "本周进度", f"{count}/1",
                "The train" if kind == "listen" else "Weekend", "开始训练", "听力", "口语",
                buttons={"开始训练", "听力", "口语"})


def questions():
    return page("The train", "While-listening", "第1题", "Where did she go?", "A", "The station", "B", "The park",
                "第2题", "What did she buy?", "A", "Tickets", "提交训练", buttons={"提交训练"})


class OfflineClient(Client):
    def __init__(self):
        super().__init__(8881, 7)
        self.page = home("listen")
        self.routes = {}
        self.inputs = []
        self.lose_reply = None
        self.count = 0

    def observe(self, **kwargs):
        self.nodes = self.page
        self.count += 1
        self.last = {"snapshot_id": f"fixture:{self.count}", "window": 31, "display_id": 7, "truncated": False}
        return self.last

    observe_visible = observe

    def click(self, snapshot_id, ref):
        assert snapshot_id == self.last["snapshot_id"] and self.page[ref]["clickable"]
        label = self.page[ref]["text"]
        self.inputs.append(label)
        self.page = self.routes[label]
        self.last = None
        if self.lose_reply == label:
            raise OutcomeUnknown("fixture lost the reply after dispatch")
        return {"dispatched": True}


class WeeklyWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.client = OfflineClient()
        self.guard = Mock()
        self.session = SimpleNamespace(client=self.client, control=SimpleNamespace(adb=SimpleNamespace(check_visible=self.guard)))
        self.runtime = SimpleNamespace(serial=lambda: "synthetic")
        self.worker = self.start_worker("first")

    def start_worker(self, name):
        args = SimpleNamespace(output=self.root/name, week_root=self.root, skill=SKILL, uid=10042, display_deadline=None)
        worker = Worker(self.session, self.runtime, args, Mock(), Mock())
        worker.guard_input = self.guard
        return worker

    def run_command(self, name, **kwargs):
        return self.worker.execute({"command":name, **kwargs})["result"]

    def enter(self):
        self.client.routes["开始训练"] = questions()
        self.assertEqual(self.run_command("next_task", kind="listen")["status"], "opened")

    @staticmethod
    def submit():
        return {"version":1, "steps":[{"action":"click", "before":[{"text":"第1题"}],
                "target":{"text":"提交训练"}, "expect":{"text":"自适应训练"}}]}

    def test_two_tracks_share_week_context_and_review_finds_english_subtitles_without_asr(self):
        folder = self.root/"materials"/"listen"
        folder.mkdir(parents=True)
        (folder/"The train.en.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:04.000\nShe bought tickets.\n", encoding="utf-8")
        self.assertEqual(self.run_command("discover")["remaining"], 1)
        self.assertEqual(self.client.inputs, [])
        self.enter()
        self.worker.text = Mock(side_effect=AssertionError("Text evidence needs no ASR"))
        answer = self.run_command("review")
        self.assertEqual(answer["status"], "evidence_available")
        self.assertEqual(answer["questions"][-3:], ["What did she buy?", "A", "Tickets"])
        self.assertIn("She bought tickets.", json.dumps(answer["material"]))
        self.worker.text.assert_not_called()
        self.client.routes["提交训练"] = home("listen", 1)
        self.assertEqual(self.run_command("plan", plan=self.submit())["completed"], 1)
        self.client.routes.update({"口语":home("speak"), "开始训练":page("Weekend", "跟读训练")})
        self.assertEqual(self.run_command("next_task")["task"]["kind"], "speak")
        self.assertEqual(self.client.inputs, ["开始训练", "提交训练", "口语", "开始训练"])
        self.client.page = home("speak", 1)
        self.client.routes["听力"] = home("listen", 1)
        self.assertEqual(self.run_command("next_task")["status"], "week_met")
        self.assertEqual(self.client.inputs[-1], "听力")
        report = self.run_command("week_status")
        self.assertGreaterEqual(report["stages"], 6)

    def test_lost_submission_is_reconciled_on_restart_and_never_resubmitted(self):
        self.enter()
        self.client.routes["提交训练"] = home("listen", 1)
        self.client.lose_reply = "提交训练"
        with self.assertRaises(OutcomeUnknown):
            self.run_command("plan", plan=self.submit())
        self.worker = self.start_worker("reconnect")
        self.assertEqual(self.run_command("next_task")["reason"], "previous_plan_unconfirmed")
        self.assertEqual(self.run_command("recover", checkpoint=str(self.root/"other.json"))["status"], "unknown")
        self.assertEqual(self.run_command("recover")["proof"], "weekly_count_advanced")
        self.assertEqual(self.run_command("recover")["status"], "unknown")
        self.assertEqual(self.client.inputs, ["开始训练", "提交训练"])
        log = (self.worker.root/"events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum(json.loads(row)["kind"] == "week_recovered" for row in log), 1)

    def test_limits_pause_new_training_and_allow_local_report(self):
        self.worker.args.max_consecutive_failures = 1
        self.client.page = page("empty")
        self.assertEqual(self.run_command("next_task")["status"], "entry_unavailable")
        self.client.page = home("listen")
        self.assertEqual(self.run_command("next_task")["reason"], "failure_limit")
        self.assertEqual(self.run_command("discover")["status"], "available")
        (self.worker.root/"pause.stop").touch()
        self.assertEqual(self.run_command("week_status")["peak_consecutive_failures"], 1)
        self.assertFalse(self.client.inputs)

    def test_entry_recovery_releases_only_the_original_budget_stage(self):
        self.worker.args.max_consecutive_failures = 1
        self.client.routes["开始训练"] = questions()
        self.client.lose_reply = "开始训练"
        with self.assertRaises(OutcomeUnknown):
            self.run_command("next_task")
        self.worker = self.start_worker("reconnect")
        self.worker.args.max_consecutive_failures = 1
        self.assertEqual(self.run_command("next_task")["reason"], "failure_limit")
        recovered = self.run_command("recover")
        self.assertEqual(recovered["status"], "recovered", recovered)
        self.assertEqual(self.run_command("next_task")["status"], "in_progress")
        self.assertEqual(self.client.inputs, ["开始训练"])
        self.assertEqual(self.run_command("week_status")["consecutive_failures"], 0)

    def test_recover_at_clean_step_boundary_does_not_repeat_the_plan(self):
        self.enter()
        plan = self.submit()
        plan["steps"][0]["before"] = [{"text":"missing anchor"}]
        with self.assertRaisesRegex(RuntimeError, "anchor changed"):
            self.run_command("plan", plan=plan)
        self.assertEqual(self.run_command("recover")["proof"], "between_steps")
        self.assertEqual(self.client.inputs, ["开始训练"])

    def test_overlapping_workers_share_one_entry_and_leave_stats_readable(self):
        waiting = self.start_worker("other")
        with self.worker.course.operation() as acquired:
            self.assertTrue(acquired)
            self.assertEqual(waiting.execute({"command":"next_task"})["result"]["reason"], "worker_busy")
            self.assertEqual(waiting.execute({"command":"week_status"})["result"]["stages"], 0)
        self.enter()
        self.assertEqual(waiting.execute({"command":"next_task"})["result"]["status"], "in_progress")
        self.assertEqual(self.client.inputs, ["开始训练"])

    def test_real_runner_summary_links_capture_receipt_then_reuses_it(self):
        self.enter()
        self.client.page = questions()
        self.client.page.update({"0.50":{"text":"播放","clickable":True,"enabled":True},
                                 "0.51":{"text":"00:00/00:02","enabled":True}})
        self.worker.warm = Mock()
        def capture(runner, step, directory):
            audio = directory/"audio"
            audio.mkdir(parents=True)
            with wave.open(str(audio/"capture.wav"), "wb") as wav:
                wav.setparams((1,2,16000,0,"NONE","not compressed"))
                wav.writeframes(b"\x01\x00" * 32000)
            (audio/"ready.json").write_text(json.dumps({"mode":"capture","uid":10042,"rate":16000,"channels":1}))
            (audio/"result.json").write_text(json.dumps({"bytes":64000,"policy_released":True,"seconds":2}))
            return {"audio_seconds":2, "policy_released":True}
        with patch.object(Runner, "capture", autospec=True, side_effect=capture) as records:
            material = self.run_command("materials", prepare=True)
            self.assertEqual(material.get("source"), "uid_capture", material)
            self.assertEqual(self.run_command("materials")["material"], material["material"])
            Path(material["material"]).unlink()
            self.assertEqual(self.run_command("materials", prepare=True)["reason"], "previous_capture_needs_inspection")
            self.assertEqual(records.call_count, 1)

    def test_split_playback_clock_and_partial_option_use_only_visible_rows(self):
        rows = {"0.1":{"description":"While-listening","enabled":True}, "0.2.0":{"enabled":True,"clickable":True,
                "id":"btn_play","bounds":[10,10,40,40]}, "0.2.1":{"enabled":True}}
        for i, char in enumerate("00:00/01:08"):
            rows[f"0.2.1.{i}"] = {"enabled":True,"text":char}
        self.assertEqual(player_clocks(rows), {"0.2.1":"00:00/01:08"})
        plan = capture_plan(rows)
        self.assertEqual(validate(plan, self.root)["steps"][0]["before"], [{"description":"While-listening"}])
        rows["0.3"] = {"text":"00:00/00:20", "enabled": True}
        self.assertIsNone(capture_plan(rows))
        self.assertEqual(visible_questions(questions().values())[-1], "Tickets")
        self.assertEqual(inspect_card(page("U听力", "自适应训练", "本周进度").values())["remaining"], None)
