import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request
import wave

from lesson_sources import _CdnRedirect, find_material


TASK = {"kind": "listen", "title": "The morning train"}
CAPTION = b"WEBVTT\n\n00:00:00.000 --> 00:00:02.400\nThe train is early.\n\n"
URL = "https://birdflock.unipus.cn/fixture/en.vtt?signature=private-example"


def nodes(*lines):
    return {str(i): {"text": text} for i, text in enumerate(lines)}


class MemoryResponse(io.BytesIO):
    status = 200

    def __init__(self, data=CAPTION, *, length=None, url=URL):
        super().__init__(data)
        self.headers = {"Content-Type": "text/vtt", "Content-Length": str(len(data) if length is None else length)}
        self.url = url

    def geturl(self):
        return self.url


class LessonSourcesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cache = self.root / "cache"

    def export(self, value, folder=None, name="materials.json"):
        folder = folder or self.root
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def test_visible_original_requires_a_bound_view_and_excludes_questions_controls(self):
        screen = nodes("听力原文\nThe morning service arrived early.", "Passengers boarded.",
                       "Who boarded?", "A. A driver", "B. Passengers", "提交")
        self.assertEqual(find_material(TASK, nodes=screen)["status"], "capture_needed")
        answer = find_material(TASK, nodes=screen, bound=True)
        self.assertEqual(answer["source"], "visible_transcript")
        self.assertEqual(answer["text"], "The morning service arrived early.\nPassengers boarded.")
        screen = nodes(TASK["title"], "录音原文:This train is late.", "收起原文", "My account")
        self.assertEqual(find_material(TASK, nodes=screen)["text"], "This train is late.")
        self.assertEqual(find_material(TASK, nodes=nodes(TASK["title"], "查看原文", "Q1"))["status"], "capture_needed")
        source = {"id":"cn.unipus.cloud:id/tv_transcript_content","text":"An ordinary passage."}
        self.assertEqual(find_material(TASK,nodes=[source],bound=True)["text"], "An ordinary passage.")
        self.assertEqual(find_material(TASK,nodes=[{**source,"package":"other.app"}],bound=True)["status"], "capture_needed")
        self.assertEqual(find_material(TASK,nodes=[{**source,"editable":True}],bound=True)["status"], "capture_needed")

    def test_exported_content_schema_and_task_id_isolation(self):
        def lesson(task_id, text, kind="listen"):
            return {**TASK, "kind":kind, "taskId":task_id, "data":{"q_qinst_struct":json.dumps({
                "contents":[{"text":text}], "options":[{"text":"option only"}],
                "children":[{"contents":[{"text":"question only?"}]}], "answers":["unrelated"]})}}
        catalog = {"value":{"lessons":[lesson("0007","<p>We <b>boarded</b>.<script>ignore</script></p>"),
                                      lesson("7","Another version."),lesson("0007","Wrong track.","speak")]}}
        self.export(catalog)
        self.assertEqual(find_material(TASK, root=self.root)["status"], "ambiguous")
        self.assertEqual(find_material({**TASK,"taskId":"0007"}, root=self.root)["text"], "We boarded.")
        self.assertEqual(find_material({**TASK,"taskId":7}, root=self.root)["text"], "Another version.")
        self.assertEqual(find_material({**TASK,"taskId":"missing"}, root=self.root)["status"], "ambiguous")
        self.assertEqual(find_material({**TASK,"title":"train"}, root=self.root)["status"], "capture_needed")

    def test_track_directory_pairs_exact_english_files_and_avoids_substring_titles(self):
        listen, speak = self.root / "listen", self.root / "speak"
        listen.mkdir(); speak.mkdir()
        title = TASK["title"]
        sub, media = listen / (title+".en.vtt"), listen / (title+".mp4")
        sub.write_bytes(CAPTION); media.write_bytes(b"media")
        (speak / (title+".srt")).write_bytes(CAPTION)
        (listen / (title+".zh.srt")).write_bytes(CAPTION)
        (listen / (title+" review.vtt")).write_bytes(CAPTION)
        answer = find_material(TASK, root=self.root)
        self.assertEqual((answer["material"], answer["subtitle"]), (str(media), str(sub)))
        self.assertEqual(find_material({**TASK,"kind":"speak"}, root=self.root)["material"], str(speak / (title+".srt")))
        (listen / (title+".en.srt")).write_bytes(CAPTION)
        media.unlink()
        self.assertEqual(find_material(TASK, root=self.root)["status"], "ambiguous")

    def test_scoped_lesson_directory_allows_normal_export_and_rejects_outside_references(self):
        root = self.root / "materials"
        scoped = root / "listen" / TASK["title"]
        outside = self.root / "outside.vtt"
        outside.write_bytes(CAPTION)
        self.export({"contents":[{"subtitles":[{"path":"../../../outside.vtt"}]}]}, scoped)
        self.assertEqual(find_material(TASK,root=root)["status"], "capture_needed")
        (scoped / "lesson-audio.wav").write_bytes(b"media")
        (scoped / "preview.wav").write_bytes(b"preview")
        (scoped / "english.vtt").write_bytes(CAPTION)
        (scoped / "script.zh.vtt").write_bytes(CAPTION)
        self.export({"contents":[{"path":"lesson-audio.wav","subtitles":[{"path":"english.vtt","lang":"en"},
                                                                         {"path":"script.zh.vtt"}]}]}, scoped)
        result = find_material(TASK,root=root)
        self.assertEqual(result["subtitle"], str(scoped/"english.vtt"))
        self.assertEqual(result["material"], str(scoped/"lesson-audio.wav"))
        self.export({"contents":[{"path":"lesson-audio.wav"}]}, scoped)
        (scoped/"english.vtt").unlink()
        self.assertEqual(find_material(TASK,root=root)["material"], str(scoped/"lesson-audio.wav"))

    def test_bound_capture_fallback_has_task_and_uid_guards(self):
        self.export({"lessons":[{**TASK,"taskId":"1","transcript":"A reported this."},
                                {**TASK,"taskId":"2","transcript":"B reported that."}]})
        wav = self.root/"capture.wav"
        with wave.open(str(wav), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output.writeframes(b"\x01\x00" * 320)
        (self.root/"ready.json").write_text('{"mode":"capture","uid":10034}')
        capture = {**TASK,"material":str(wav)}
        self.assertEqual(find_material(TASK,capture=capture,uid=10034)["status"],"capture_needed")
        (self.root/"result.json").write_text('{"uid":10034,"bytes":640,"policy_released":true}')
        self.assertEqual(find_material(TASK,root=self.root,capture=capture,uid=10034)["source"],"uid_capture")
        for other in [{**capture,"kind":"speak"}, {**capture,"title":"Other"}, {**capture,"taskId":"01"}]:
            self.assertEqual(find_material(TASK,capture=other,uid=10034)["status"], "capture_needed")
        self.assertEqual(find_material(TASK,capture=capture,uid=10035)["status"], "capture_needed")
        self.assertEqual(find_material({**TASK,"ansVersion":2},capture={**capture,"ansVersion":1},uid=10034)["status"],
                         "capture_needed")
        wav.write_bytes(b"truncated")
        self.assertEqual(find_material(TASK,capture=capture,uid=10034)["status"], "capture_needed")

    def test_explicit_export_and_exact_selected_part_isolate_different_audio_in_one_lesson(self):
        folder = self.root/"exported"
        folder.mkdir()
        (folder/"first.wav").write_bytes(b"media one")
        (folder/"second.wav").write_bytes(b"media two")
        (folder/"en.srt").write_bytes(CAPTION)
        sections = [{"title":"Part A", "path":"first.wav", "subtitles":[{"path":"en.srt"}]},
                    {"title":"Part B", "path":"second.wav"}]
        self.export({**TASK,"contents":sections}, folder, "Official export 14.json")
        export = folder/"Official export 14.json"
        self.assertEqual(find_material(TASK, root=export)["status"], "ambiguous")
        self.assertEqual(find_material(TASK, root=export, nodes=nodes("Part B"))["status"], "ambiguous")
        self.assertEqual(find_material(TASK,root=export,nodes=nodes(TASK["title"],"Part A","Part B"))["status"],
                         "ambiguous")
        visible = nodes(TASK["title"], "Part A", "Part B")
        visible["2"]["selected"] = True
        choice = find_material(TASK, root=export, nodes=visible)
        self.assertEqual(choice["material"], str(folder/"second.wav"))
        self.assertNotIn("subtitle", choice)
        a = find_material(TASK, root=export, nodes=nodes("Part A"), bound=True)
        self.assertEqual((a["material"], a["subtitle"]), (str(folder/"first.wav"), str(folder/"en.srt")))
        self.export({**TASK,"contents":sections[:1]}, folder, export.name)
        self.assertEqual(find_material(TASK,root=export,nodes=nodes("Part B"),bound=True)["status"], "ambiguous")
        self.export({**TASK,"contents":[{"path":"first.wav","subtitles":[{"path":"en.srt"}]},
                                       {"path":"second.wav"}]}, folder, export.name)
        self.assertEqual(find_material(TASK,root=export)["status"], "ambiguous")
        outside = self.root / "another.wav"
        outside.write_bytes(b"not this export")
        self.export({**TASK,"contents":[{"path":"../another.wav"}]}, folder, export.name)
        self.assertEqual(find_material(TASK,root=export)["status"], "capture_needed")
        self.export({**TASK,"transcript":"Another exported file."}, folder, "materials.json")
        self.assertEqual(find_material(TASK,root=export)["status"], "capture_needed")

    def test_lesson_export_revisions_keep_their_declared_identity(self):
        self.export({"lessons":[{**TASK,"taskId":"07","ansVersion":1,"transcript":"The previous revision."},
                                {**TASK,"taskId":"07","ansVersion":2,"transcript":"The current revision."}]})
        export = self.root/"materials.json"
        self.assertEqual(find_material({**TASK,"taskId":"07"},root=export)["status"], "ambiguous")
        self.assertEqual(find_material({**TASK,"taskId":"07","ansVersion":3},root=export)["status"], "ambiguous")
        result = find_material({**TASK,"taskId":"07","ansVersion":2},root=export)
        self.assertEqual(result["text"], "The current revision.")

    def test_preview_download_and_cache_the_same_bound_url_without_exposing_it(self):
        visible = nodes(TASK["title"], "字幕链接", URL)
        opener = Mock()
        opener.open.return_value = MemoryResponse()
        with patch("lesson_sources.build_opener", return_value=opener):
            preview = find_material(TASK,nodes=visible,cache_dir=self.cache)
            self.assertEqual(preview["status"],"linked")
            opener.open.assert_not_called()
            first = find_material(TASK,nodes=visible,cache_dir=self.cache,fetch=True)
            self.assertEqual(Path(first["material"]).read_bytes(),CAPTION)
            second = find_material(TASK,nodes=visible,cache_dir=self.cache)
            self.assertEqual(second, first)
            self.assertNotIn("signature",json.dumps([preview,first]))
            opener.open.assert_called_once()
        self.assertEqual(find_material({**TASK,"title":"Other"},nodes=visible)["status"], "capture_needed")

    def test_only_course_cdn_asset_references_are_read_and_failed_downloads_clean_up(self):
        for ref in ["http://birdflock.unipus.cn/demo.vtt","https://other.example/demo.vtt",
                    "https://user@birdflock.unipus.cn/demo.vtt","https://birdflock.unipus.cn:444/demo.vtt",
                    "https://birdflock.unipus.cn/demo.m3u8","file:///share/sample.vtt"]:
            self.export({**TASK,"contents":[{"subtitles":[{"path":ref}]}]})
            with patch("lesson_sources.build_opener") as opener:
                self.assertEqual(find_material(TASK,root=self.root,fetch=True,cache_dir=self.cache)["status"],"capture_needed")
                opener.assert_not_called()
        self.export({**TASK,"contents":[{"subtitles":[{"path":URL}]}]})
        for response in [MemoryResponse(b"not a subtitle"), MemoryResponse(length=500),
                         MemoryResponse(url="https://other.example/track.srt"), MemoryResponse(length=2**24)]:
            opener = Mock()
            opener.open.return_value = response
            with patch("lesson_sources.build_opener",return_value=opener):
                self.assertEqual(find_material(TASK,root=self.root,fetch=True,cache_dir=self.cache)["status"],"capture_needed")
                self.assertEqual(list(self.cache.iterdir()),[])
        with self.assertRaises(ValueError):
            _CdnRedirect().redirect_request(Request(URL),None,302,"Found",{},"https://other.example/x.vtt")


if __name__ == "__main__":
    unittest.main()
