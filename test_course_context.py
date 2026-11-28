import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from course_context import CourseContext


TASK = {"kind": "listen", "title": "The morning train"}


class Screen:
    def __init__(self):
        self.display_id, self.window, self.bridge = 4, 22, "bridge"
        self.nodes, self.revision, self.last, self.clicks = {}, 0, {}, []
        self.actions = {}

    def show(self, *lines):
        self.nodes = {str(i): {"enabled": True, "clickable": True,
                               **(s if isinstance(s, dict) else {"text": s})} for i, s in enumerate(lines)}
        return self.observe_visible()

    def observe_visible(self, **kwargs):
        self.revision += 1
        self.last = {"window": self.window, "snapshot_id": f"{self.bridge}:{self.revision}", "truncated": False}
        return self.last

    def click(self, snapshot, ref):
        assert snapshot == self.last["snapshot_id"]
        label = self.nodes[ref]["text"]
        self.clicks.append(label)
        action = self.actions.get(label)
        if action:
            action()
        return {"dispatched": bool(action)}


class CourseContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.screen = Screen()
        self.worker = SimpleNamespace(client=self.screen, guard_input=Mock(), args=SimpleNamespace(uid=10012),
                                      manifest={"serial":"fixture"})
        self.ctx = self.reload()

    def reload(self):
        return CourseContext(self.worker, self.root, self.root / "materials")

    def card(self, done=0, title=TASK["title"], **ids):
        metadata = [{"id": key, "text": str(value)} for key, value in ids.items()]
        self.screen.show("U听力", "本周进度", f"{done}/3", "自适应训练", "本周总计", f"{done}次",
                         title, *metadata, "开始训练")

    def section(self, name="Part 1", *, clock="0:00/0:45", title=TASK["title"]):
        self.screen.show("While-listening", title, name, clock, "查看原文", "提交")

    def start(self, **ids):
        self.card(**ids)
        self.screen.actions["开始训练"] = self.section
        result = self.ctx.locate("listen", True)
        self.assertEqual(result["status"], "opened")
        return self.ctx

    def audio(self, group="one"):
        target = self.root / group
        target.mkdir(parents=True)
        path = target / "capture.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x01\x00" * 320)
        (target / "ready.json").write_text('{"mode":"capture","uid":10012}')
        (target / "result.json").write_text('{"uid":10012,"bytes":640,"policy_released":true}')
        return path

    def source(self):
        return self.ctx.source(self.screen.last, fetch=False)

    def test_unknown_entry_is_saved_before_click_and_survives_restart_until_correlated(self):
        def crash():
            persisted = json.loads(self.ctx.file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["pending_entry"]["done_before"], 0)
            raise RuntimeError("lost response")
        self.card(taskId="0004", ansVersion=2)
        self.screen.actions["开始训练"] = crash
        with self.assertRaisesRegex(RuntimeError, "lost response"):
            self.ctx.locate("listen", True)
        self.ctx = self.reload()
        self.assertEqual(self.ctx.locate("listen", True)["reason"], "task_entry_outcome_unconfirmed")
        self.screen.show("While-listening", "另一课", "Part 1")
        self.assertEqual(self.ctx.locate("listen", True)["status"], "needs_review")
        self.screen.show("While-listening", TASK["title"], {"id":"taskId","text":"0005"})
        self.assertEqual(self.ctx.locate("listen", True)["status"], "needs_review")
        self.section()
        result = self.ctx.locate("listen", True)
        self.assertEqual(result["status"], "in_progress")
        self.assertEqual(result["task"], {**TASK, "taskId":"0004","ansVersion":2})
        self.assertNotIn("pending_entry", self.ctx.state)
        self.assertEqual(self.screen.clicks, ["开始训练"])

    def test_counter_and_new_week_clear_previous_uncertain_entry(self):
        self.card()
        self.assertEqual(self.ctx.locate("listen", True)["status"], "outcome_unknown")
        self.card(done=1, title="A different lesson")
        self.assertEqual(self.ctx.locate("listen", False)["task"]["title"], "A different lesson")
        self.assertNotIn("pending_entry", self.ctx.state)
        self.ctx.locate("listen", True)
        with patch("course_context.lesson_week", return_value="2099-04-13"):
            self.assertEqual(self.ctx.locate("listen", False)["status"], "available")
            self.assertNotIn("pending_entry", self.ctx.state)
        self.assertEqual(self.screen.clicks, ["开始训练", "开始训练"])

    def test_recover_entry_observes_only_and_credits_the_original_worker_stage(self):
        self.worker.root, self.worker.sequence, self.worker.event = self.root/"worker", 7, Mock()
        self.card(taskId="0004")
        self.assertEqual(self.ctx.locate("listen", True)["status"], "outcome_unknown")
        checkpoint = str(self.worker.root/"stage-007/checkpoint.json")
        self.assertEqual(self.reload().state["pending_entry"]["checkpoint"], checkpoint)
        self.worker.sequence = 8
        self.ctx = self.reload()
        self.assertEqual(self.ctx.recover_entry()["status"], "unknown")
        self.worker.event.assert_not_called()
        self.section()
        def event_before_clear(_event, **kwargs):
            self.assertIn("pending_entry", self.reload().state)
        self.worker.event.side_effect = event_before_clear
        recovered = self.ctx.recover_entry()
        self.assertEqual((recovered["status"], recovered["proof"]), ("recovered","task_entry_visible"))
        self.worker.event.assert_called_once_with("week_recovered", checkpoint=checkpoint,
                                                 task="listen:0004", proof="task_entry_visible")
        self.assertEqual(self.ctx.recover_entry()["status"], "unknown")
        self.card()
        self.ctx.locate("listen", True)
        self.card(done=1, title="The next lesson")
        result = self.ctx.recover_entry()
        self.assertEqual(result["proof"], "weekly_count_advanced")
        self.worker.event.assert_called_with("week_recovered", checkpoint=str(self.worker.root/"stage-008/checkpoint.json"),
                                            task="listen:"+TASK["title"], proof="weekly_count_advanced")
        self.assertEqual(self.screen.clicks, ["开始训练","开始训练"])

    def test_capture_matches_attempt_section_clocks_and_current_receipts(self):
        self.start()
        origin = self.ctx.capture_binding(self.screen.last)
        path = self.audio()
        self.ctx.state["pending_capture"] = "checkpoint"
        self.section(clock="0:45/0:45")
        self.assertTrue(self.ctx.bind_capture(path, ["While-listening"], origin=origin))
        self.assertEqual(self.ctx.state["pending_capture"], "checkpoint")
        self.ctx = self.reload()
        source = self.source()
        self.assertEqual(source["source"], "uid_capture")
        self.assertTrue(self.ctx.matches_source(self.screen.last, source))
        self.section("Part 2")
        self.assertEqual(self.source()["status"], "capture_needed")
        self.assertFalse(self.ctx.matches_source(self.screen.last, source))
        self.assertFalse(self.ctx.bind_capture(path, ["While-listening"], origin=origin))
        self.section(clock="0:00/0:15")
        self.assertEqual(self.source()["status"], "capture_needed")
        self.section()
        stamp = path.stat().st_mtime_ns
        os.utime(path, ns=(stamp, stamp + 2_000_000_000))
        self.assertEqual(self.source()["status"], "capture_needed")
        path.with_name("ready.json").write_text('{"mode":"capture","uid":10013}')
        self.assertTrue(self.ctx.capture_attempted(self.screen.last))
        with self.assertRaisesRegex(ValueError, "UID"):
            self.ctx.bind_capture(path, ["While-listening"], origin=origin)
        self.ctx.state["captures"] = []
        self.ctx.state["capture_attempts"] = [origin]
        self.assertTrue(self.ctx.capture_attempted(self.screen.last))
        self.section("Part 2")
        self.assertFalse(self.ctx.capture_attempted(self.screen.last))

    def test_legacy_generic_or_ambiguous_material_is_not_applied_to_a_new_clip(self):
        self.start()
        first, second = self.audio("a"), self.audio("b")
        self.ctx.state.update(captures=[{"file": str(first), "anchors":["While-listening"]}], transcript="Old text")
        self.assertEqual(self.source()["status"], "capture_needed")
        self.ctx.state["captures"] = []
        origin = self.ctx.capture_binding(self.screen.last)
        for path in (first, second):
            self.assertTrue(self.ctx.bind_capture(path, ["While-listening"], origin=origin))
        self.assertEqual(self.source()["status"], "ambiguous")
        self.screen.show(TASK["title"], "While-listening", "0:00/0:45", "播放", "提交")
        self.assertIsNone(self.ctx.capture_binding(self.screen.last))
        self.assertEqual(self.source()["status"], "capture_needed")
        self.screen.show(TASK["title"], "While-listening", "Part A", "Part B", "0:00/0:45")
        self.assertIsNone(self.ctx.capture_binding(self.screen.last))
        self.ctx.state["attempt"] = "another attempt"
        self.section()
        self.assertEqual(self.source()["status"], "capture_needed")
        self.assertFalse(self.ctx.bind_capture(first, ["While-listening"], origin=origin))

    def test_multistep_checkpoint_indexes_first_clip_after_advancing_without_lending_it_to_the_next(self):
        self.start()
        origin = self.ctx.capture_binding(self.screen.last)
        path = self.audio("run/step-01/audio")
        anchors = ["While-listening"]
        self.ctx.state.update(pending_capture=str(self.root/"run/checkpoint.json"),
                              capture_steps={"1":{"origin":origin, "anchors":anchors}})
        self.section("Part 2")
        self.assertTrue(self.ctx.bind_capture(path, anchors, origin=origin))
        other = self.audio("run/step-02/audio")
        self.assertFalse(self.ctx.bind_capture(other, anchors, origin=origin))
        self.assertEqual(self.source()["status"], "capture_needed")
        self.section("Part 1")
        self.assertEqual(self.source()["material"], str(path))

    def test_transcript_is_saved_only_after_return_to_the_same_part(self):
        self.start()
        self.screen.actions["查看原文"] = lambda: self.screen.show("听力原文", "We took the train.", "收起原文")
        self.screen.actions["收起原文"] = self.section
        opened = self.ctx.open_transcript(self.screen.last)
        self.assertEqual(opened["text"], "We took the train.")
        self.assertTrue(self.ctx.matches_source(self.screen.last, opened))
        self.ctx = self.reload()
        self.assertEqual(self.source()["text"], opened["text"])
        self.section("Part 2")
        self.assertEqual(self.source()["status"], "capture_needed")
        self.assertFalse(self.ctx.matches_source(self.screen.last, opened))
        self.screen.actions["收起原文"] = lambda: self.section("Part 3")
        with patch("task_discovery.time.sleep"):
            result = self.ctx.open_transcript(self.screen.last)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(self.source()["status"], "capture_needed")
        self.section("Part 2")
        self.assertEqual(self.source()["status"], "capture_needed")
        self.screen.bridge = "another session"
        self.section()
        self.assertEqual(self.source()["status"], "capture_needed")

    def test_unresolved_plan_stays_with_original_page_and_week(self):
        self.start()
        self.ctx.state["pending_plan"] = "original-checkpoint"
        self.ctx.save()
        self.section("Part 2")
        self.assertEqual(self.ctx.locate("listen", True)["reason"], "previous_plan_outcome_unconfirmed")
        self.card(title="A new offered lesson")
        self.assertEqual(self.ctx.locate("listen", True)["status"], "needs_review")
        self.assertEqual(self.ctx.state["task"]["title"], TASK["title"])
        self.assertEqual(self.ctx.state["pending_plan"], "original-checkpoint")
        self.card(done=1, title="A new offered lesson")
        self.assertEqual(self.ctx.locate("listen", False)["status"], "needs_review")
        self.assertEqual(self.reload().state["pending_plan"], "original-checkpoint")

    def test_same_labels_with_a_different_selected_clip_do_not_reuse_a_transcript(self):
        self.start()
        def tabs(selected):
            self.screen.show(TASK["title"], "While-listening", {"text":"Part A","selected":selected == "A"},
                             {"text":"Part B","selected":selected == "B"}, "查看原文")
        tabs("A")
        self.screen.actions["查看原文"] = lambda: self.screen.show("原文", "Evidence for clip A.", "关闭原文")
        self.screen.actions["关闭原文"] = lambda: tabs("A")
        source = self.ctx.open_transcript(self.screen.last)
        self.assertEqual(source["text"], "Evidence for clip A.")
        tabs("B")
        self.assertFalse(self.ctx.matches_source(self.screen.last, source))
        self.assertEqual(self.source()["status"], "capture_needed")


if __name__ == "__main__":
    unittest.main()
