import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

import numpy as np
from bridge_client import Client
from lesson_material import MediaIndex, capture_cues, collect, stream_index, subtitle_cues
from lesson_status import weekly_ui
from project_paths import SKILL
from training_worker import Worker
import ucampus_readonly as readonly


SUBTITLE = """WEBVTT

NOTE do not include this
00:00:00.000 --> 00:00:09.000
ignored

00:00:00.250 --> 00:00:02.000
<i>First</i> cue.

second
00:00:02.000 --> 00:00:03.500 align:start
Second &amp; third.
"""


def nodes(*texts):
    return {str(i): {"text": t} for i, t in enumerate(texts)}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.subtitle = self.root / "sample with spaces.vtt"
        self.subtitle.write_text(SUBTITLE, encoding="utf-8")
        self.wav = self.root / "capture.wav"
        with wave.open(str(self.wav), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "NONE"))
            output.writeframes(b"\0\0" * 16000 * 4)
        self.no_call = Mock(side_effect=AssertionError("Redundant audio decode or transcription"))

    def test_exact_cue_intersection_and_native_sidecar(self):
        self.assertEqual(subtitle_cues(SUBTITLE.encode(), 1, 2), [[.25, 2.0, "First cue."]])
        srt = b"1\r\n00:00:02,000 --> 00:00:03,500\r\nSecond.\r\n"
        self.assertEqual(subtitle_cues(srt, 2, 4), [[2, 3.5, "Second."]])
        result = collect(str(self.wav), 2, 2, subtitle=str(self.subtitle),
                         read_wav=self.no_call, transcribe=self.no_call)
        self.assertEqual(result["cues"], [[2.0, 3.5, "Second & third."]])
        missing = collect(str(self.subtitle), 10, 1, read_wav=self.no_call, transcribe=self.no_call)
        self.assertEqual(missing["source"], "unavailable")

    def test_capture_transcript_coverage_identity_and_overlap(self):
        (self.root / "ready.json").write_text('{"mode":"capture","uid":10034}')
        def chunk(start, end):
            return {"start": start, "seconds": end - start, "segments": [{"start": 1.4, "end": 1.9, "text": "Hello."}]}
        transcript = self.root / "transcript.jsonl"
        transcript.write_text("\n".join(json.dumps(chunk(*bounds)) for bounds in [(0, 2), (1, 3)]))
        def get(uid, seconds, read):
            return collect(str(self.wav), 0, seconds, uid=uid, read_wav=read, transcribe=self.no_call)
        self.assertEqual(get(10034, 3, self.no_call)["cues"], [[1.4, 1.9, "Hello."]])
        self.assertEqual(capture_cues(transcript, 0, 3), [[1.4, 1.9, "Hello."]])
        self.assertEqual(capture_cues(transcript, 0, 4), [])
        options = dict(uid=10034, subtitle=str(self.subtitle), read_wav=self.no_call, transcribe=self.no_call)
        unaligned = collect(str(self.wav), 0, 3, **options)
        self.assertEqual(unaligned["source"], "capture_transcript")
        self.assertIn("subtitle_alignment_unknown", unaligned["notices"])
        aligned = collect(str(self.wav), 1, 2, subtitle_offset=1, **options)
        self.assertEqual(aligned["cues"], [[1.25, 3, "First cue."]])
        self.assertEqual(aligned["without_cues"], [[1, 1.25]])
        with self.assertRaisesRegex(ValueError, "identity"):
            get(10035, 3, self.no_call)
        for rows in [transcript.read_text(), "\n".join(map(json.dumps, (chunk(0, 2), chunk(3, 4)))), "{broken"]:
            transcript.write_text(rows)
            empty = Mock(return_value=np.empty(0, dtype=np.float32))
            self.assertEqual(get(10034, 4, empty)["source"], "unavailable")
            empty.assert_called_once()

    def test_transcribe_only_missing_capture_chunks_and_keep_recognized_silence(self):
        (self.root / "ready.json").write_text('{"mode":"capture","uid":10034}')
        # Out-of-order and overlapping chunks are valid. The last line is still being written.
        chunks = [{"start":3,"seconds":1,"segments":[{"start":3,"end":4,"text":"Last."}]},
                  {"start":0,"seconds":1,"segments":[{"start":0,"end":.4,"text":"First."}]},
                  {"start":.6,"seconds":.9,"segments":[]}]
        (self.root / "transcript.jsonl").write_text("\n".join(map(json.dumps, chunks)) + '\n{"start":')
        read = Mock(side_effect=lambda path, start, seconds: np.ones(round(seconds * 16000), dtype=np.float32))
        asr = Mock(return_value="Middle.")
        def get():
            return collect(str(self.wav), 0, 4, uid=10034, read_wav=read, transcribe=asr)
        result = get()
        self.assertEqual(result["source"], "capture_transcript_with_asr")
        self.assertEqual(result["cues"], [[0,.4,"First."],[1.5,3,"Middle."],[3,4,"Last."]])
        self.assertEqual(result["asr_intervals"], [[1.5,3]])
        self.assertEqual(result["unresolved_intervals"], [])
        read.assert_called_once_with(self.wav.resolve(), 1.5, 1.5)
        self.assertEqual(len(asr.call_args.args[0]), 24000)

        # EOF inside a gap retains known cues, and leaves the missing tail unresolved.
        read.side_effect = lambda *args: np.ones(8000, dtype=np.float32)
        partial = get()
        self.assertEqual(partial["source"], "unavailable")
        self.assertEqual(partial["unresolved_intervals"], [[2,3]])
        self.assertIn([3,4,"Last."], partial["cues"])
        asr.return_value = ""
        self.assertEqual(get()["source"], "unavailable")

    def test_worker_media_index_reuses_prefix_and_invalidates_replaced_input(self):
        media = self.root / "two tracks.mkv"
        media.write_bytes(b"first")
        client = SimpleNamespace(nodes=nodes("Questions", "First?", "Last option"), display_id=7,
                                 observe_visible=Mock(return_value={"window":12,"snapshot_id":"a","truncated":False}))
        args = SimpleNamespace(uid=10034, skill=SKILL, output=self.root / "run", display_deadline=None)
        worker = Worker(SimpleNamespace(client=client), SimpleNamespace(serial=lambda: "fixture"), args, self.no_call)
        worker.text = self.no_call
        def get(start, seconds):
            command = {"command":"review","first":"Questions","last":"Last option","material":str(media),
                       "start":start,"seconds":seconds}
            return worker.execute(command)["result"]["material"]
        def run(tool, args):
            if tool == "ffprobe":
                return b'{"streams":[{"index":1,"codec_type":"subtitle","codec_name":"subrip","tags":{"language":"eng"}}]}'
            return SUBTITLE.replace("First", media.read_bytes().decode()).encode()
        with patch("lesson_material._run", side_effect=run) as commands:
            first = get(0,3)
            self.assertFalse(first["subtitle_index_reused"])
            first["cues"][0][2] = "edited caller output"
            self.assertEqual(get(1,1)["cues"], [[.25,2,"first cue."]])
            self.assertTrue(get(1,1)["subtitle_index_reused"])
            self.assertFalse(get(2.5,1)["subtitle_index_reused"])
            self.assertEqual([x.args[0] for x in commands.call_args_list], ["ffprobe","ffmpeg","ffmpeg"])
            media.write_bytes(b"replacement")
            changed = get(0,2)
            self.assertFalse(changed["subtitle_index_reused"])
            self.assertEqual(changed["cues"][0][2], "replacement cue.")
            self.assertEqual([x.args[0] for x in commands.call_args_list[-2:]], ["ffprobe","ffmpeg"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Optional FFmpeg pair unavailable")
    def test_compressed_english_subtitle_and_empty_interval_audio_fallback(self):
        media = self.root / "two tracks.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.wav), "-i", str(self.subtitle),
                        "-map", "0:a", "-map", "1:s", "-c:a", "flac", "-c:s", "srt",
                        "-metadata:s:s:0", "language=eng", str(media)], check=True)
        result = collect(str(media), 1, 1, read_wav=self.no_call, transcribe=self.no_call)
        self.assertEqual(result["source"], "embedded_subtitle")
        self.assertEqual(result["cues"], [[.25, 2, "First cue."]])
        result = collect(str(media), 3.5, 1, read_wav=self.no_call, transcribe=lambda data: "speech")
        self.assertEqual(result["source"], "local_asr")
        self.assertAlmostEqual(result["audio_interval"][1], 4, places=2)
        self.assertIn("no_subtitle_cues_in_interval", result["notices"])

    def test_non_english_and_ambiguous_tracks_are_not_guessed(self):
        track = {"index": 1, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}
        self.assertIsNone(stream_index([track, {**track, "index": 2}], "subtitle"))
        self.assertIsNone(stream_index([{**track, "tags": {"language": "zho"}}], "subtitle"))
        for path in ("https://example.invalid/film.mp4", "//server/share/clip.wav", "file.m3u8"):
            with self.assertRaises(ValueError):
                collect(path, 0, 2, read_wav=self.no_call, transcribe=self.no_call)

    def test_worker_collects_two_visible_questions_and_rechecks_afterwards(self):
        worker = Worker.__new__(Worker)
        worker.args = SimpleNamespace(uid=10034, display_deadline=None, skill=self.root)
        worker.root = self.root
        worker.initial_versions = {}
        worker.sequence = worker.request = 0
        worker.parts = SimpleNamespace(read_part=self.no_call)
        worker.media_index = MediaIndex()
        worker.text = self.no_call
        items = nodes("Outside", "While", "Q1?", "Yes", "No", "Q2?", "Yes", "No", "Submit", "Other")
        items["3"]["password"] = True
        worker.client = SimpleNamespace(display_id=7, nodes=items)
        def view(**kwargs):
            return {"snapshot_id": "a", "window": 12, "truncated": False}
        worker.client.observe_visible = Mock(side_effect=view)
        command = {"command": "review", "first": "While", "last": "Submit", "material": str(self.subtitle),
                   "start": 0, "seconds": 4}
        with patch("training_worker.versions", return_value={}):
            result = worker.execute(command)["result"]
        self.assertEqual(result["status"], "evidence_available")
        self.assertEqual(result["questions"], ["While", "Q1?", "No", "Q2?", "Yes", "No", "Submit"])
        self.assertEqual(worker.client.observe_visible.call_count, 2)
        def changed(**kwargs):
            if worker.client.observe_visible.call_count == 2:
                items["2"]["text"] = "Next page"
            return view()
        worker.client.observe_visible = Mock(side_effect=changed)
        self.assertNotIn("questions", worker.review(command))
        items["10"] = {"description": "Submit"}
        self.assertEqual(worker.review(command)["status"], "needs_review")

    def test_plan_can_defer_asr_or_keep_live_asr_without_repeating_transcript(self):
        plan = {"version": 1, "steps": [{"action": "capture", "before": [{"text":"Listen"}],
                 "target": {"text":"Play"}, "expect": {"text":"Finished"}, "seconds": 30}]}
        worker = Worker.__new__(Worker)
        worker.args = SimpleNamespace(uid=10034, display_deadline=None, skill=self.root)
        worker.root, worker.initial_versions = self.root, {}
        worker.session, worker.runtime, worker.warm = Mock(), Mock(), Mock()
        worker.sequence = worker.request = 0
        with patch("training_worker.versions", return_value={}), patch("training_worker.Runner") as runner:
            runner.return_value.run.side_effect = lambda plan: {"steps": [{"action":"capture","index":1,"audio_seconds":5}]}
            for mode in ("deferred", "grouped", "inline"):
                command = {"command": "plan", "plan": plan}
                if mode != "inline":
                    command["material_mode"] = mode
                result = worker.execute(command)["result"]
                self.assertEqual(runner.call_args.kwargs["capture_transcriber"] is None, mode == "deferred")
                self.assertEqual("transcripts" in result, mode == "inline")
                if mode != "inline":
                    self.assertTrue(result["captures"][0]["file"].endswith("capture.wav"))
            self.assertEqual(worker.warm.call_count, 2)

    def test_reconcile_reads_one_live_snapshot_and_never_replays(self):
        path = self.root / "checkpoint.json"
        state = {"status":"needs_review", "in_flight":1, "pending_click":{"index":1,
                 "before":[{"text":"Original"}],"expect":{"text":"Report"}}}
        path.write_text(json.dumps(state))
        client = Client(8794, 7)
        client.nodes = {"0":{"text":"Report","enabled":True}, "1":{"text":"本周 1/5","enabled":True}}
        client.observe_visible = Mock(return_value={"snapshot_id":"7:1","truncated":False})
        client.click = self.no_call
        result = client.reconcile(str(path))
        self.assertEqual(result["status"], "expected_state_visible")
        self.assertEqual(result["weekly"]["done"], 1)
        client.observe_visible.assert_called_once_with(full=True)
        client.nodes["2"] = client.nodes["0"]
        self.assertEqual(client.reconcile(str(path))["status"], "unknown")
        del state["pending_click"]
        path.write_text(json.dumps(state))
        self.assertEqual(client.reconcile(str(path))["status"], "unknown")

    def test_weekly_live_and_saved_never_invent_target_or_track(self):
        live = SimpleNamespace(display_id=7, nodes=nodes("U口语", "本周进度已达标，仍可继续训练", "本周总计", "4次"),
                               observe_visible=Mock(return_value={"snapshot_id": "7:1", "truncated": False}))
        progress = Client.weekly(live)
        self.assertEqual((progress["done"], progress["target"], progress["status"], progress["cached"]), (4, None, "met", False))
        for lines in [("本周进度", "1/0"), ("本周1/5", "本周2/5"), ("U听力", "U口语", "本周2/3"),
                      ("本周进度已达标，仍可继续训练", "本周进度", "2/5"), ("本周进度", "开始训练")]:
            self.assertEqual(weekly_ui(nodes(*lines).values())["status"], "unknown")
        data = {"value": {"weekDoneTaskCount": 3, "weekFrequency": 5}, "perWeek": 3}
        path = self.root / "saved.json"
        path.write_text(json.dumps(data))
        alias = self.root / "subdir"
        alias.mkdir()
        self.assertEqual(readonly.weekly(alias / "..", path.name)["done"], 3)
        def call(name, **args):
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": {"file": path.name, **args}}}
            reply = readonly.dispatch(message, self.root)["result"]
            self.assertFalse(reply["isError"], reply["content"][0]["text"])
            return json.loads(reply["content"][0]["text"])
        self.assertEqual(call("ucampus_weekly")["status"], "in_progress")
        data["value"] = {"list": [{"taskId": "0007", "ansVersion": 2, "scoreIsOut": True},
                                  {"taskId": "7", "ansVersion": 1, "scoreIsOut": False}]}
        path.write_text(json.dumps(data))
        for key, version, status in [("0007", 2, "report_visible"), ("7", 1, "attempt_listed"), ("7", 2, "unknown")]:
            self.assertEqual(call("ucampus_history", task_id=key, answer_version=version)["status"], status)
        data["value"]["list"] *= 2
        path.write_text(json.dumps(data))
        self.assertEqual(call("ucampus_history", task_id="7", answer_version=1)["reason"], "ambiguous")
