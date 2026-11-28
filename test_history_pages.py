import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from history_pages import find_live_history, find_saved_history


def node(text="", **fields):
    return {"text":text, "enabled":True, **fields}


def home(entry=True):
    content = {"0":node(), "0.1":node("U听力"), "0.2":node("自适应训练"), "0.3":node("开始训练", clickable=True)}
    if entry:
        content.update({"0.4":node(clickable=True), "0.4.0":node("历史训练")})
    return content


def history(rows=(), *, heading="听力训练记录", next_page=False, scroll=False, end=False):
    content = {"0":node(), "0.0":node(heading), "0.1":node(scrollable=scroll, **{"class":"android.widget.ListView"})}
    for i, values in enumerate(rows):
        ref = f"0.1.{i}"
        content[ref] = node(clickable=True)
        for j, value in enumerate(values):
            content[f"{ref}.{j}"] = node(value)
    if next_page:
        content["0.2"] = node(clickable=True)
        content["0.2.0"] = node("下一页")
    if end:
        content["0.3"] = node("没有更多了")
    return content


class HistoryClient:
    def __init__(self, pages):
        self.display_id = 7
        self.pages = pages
        self.index = 0
        self.reads = 0
        self.inputs = []
        self.receipts = []
        self.windows = [17] * len(pages)
        self.truncated = False

    def observe_visible(self, *, full, wait_ms):
        assert full
        self.reads += 1
        self.nodes = self.pages[self.index]
        self.snapshot_id = str(self.reads)
        return {"snapshot_id":self.snapshot_id, "window":self.windows[self.index],
                "display_id":self.display_id, "truncated":self.truncated}

    def _input(self, method, snapshot, ref):
        assert snapshot == self.snapshot_id
        self.inputs.append((method, ref))
        self.index = min(self.index + 1, len(self.pages) - 1)
        if self.receipts:
            receipt = self.receipts.pop(0)
            if isinstance(receipt, Exception):
                raise receipt
            return receipt
        return {"dispatched":True}

    def click(self, snapshot, ref):
        return self._input("click", snapshot, ref)

    def scroll_forward(self, snapshot, ref):
        return self._input("scroll", snapshot, ref)


class LiveHistoryTests(unittest.TestCase):
    def check(self, client, **extras):
        settings = {"kind":"listen", "title":"Morning", "task_id":"0007", "answer_version":2, "guard":Mock()}
        settings.update(extras)
        return find_live_history(client, **settings)

    def test_opens_history_then_pages_over_exact_id_and_version_with_guarded_inputs(self):
        client = HistoryClient([home(), history([["Morning","taskId:0007","ansVersion:1"]], heading="历史训练", next_page=True),
                                history([["Morning","任务编号：0007","作答版本：2"]], heading="历史训练", end=True)])
        client.windows = [17, 21, 21]
        guard = Mock()
        result = self.check(client, guard=guard)
        self.assertEqual((result["status"], result["pages_scanned"], result["stop"]), ("attempt_listed", 2, "end_of_history"))
        self.assertTrue(result["title_seen"])
        self.assertFalse(result["cached"])
        self.assertEqual(client.inputs, [("click","0.4"), ("click","0.2")])
        self.assertEqual(guard.call_count, 2)

    def test_scrolls_single_history_list_and_stops_on_repeat(self):
        a, b = history([["First"]], scroll=True), history([["Morning"]], scroll=True)
        client = HistoryClient([a,b,a])
        result = self.check(client)
        self.assertEqual(result["stop"], "page_repeated")
        self.assertEqual(result["pages_scanned"], 2)
        self.assertEqual((result["status"],result["reason"]), ("unknown","title_only"))
        self.assertEqual(client.inputs, [("scroll","0.1"), ("scroll","0.1")])

    def test_unpinned_heading_requires_same_named_list_or_overlapping_attempt(self):
        first = history([["One","taskId:older; ansVersion:1"]], scroll=True)
        later = history([["Morning","taskId:0007; ansVersion:2"], ["没有更多了"]], heading="", scroll=True)
        for named, overlap, expected in [(True,False,"attempt_listed"),(False,True,"attempt_listed"),
                                         (False,False,"unknown")]:
            with self.subTest(named=named, overlap=overlap):
                a, b = dict(first), dict(later)
                if named:
                    a["0.1"] = {**a["0.1"], "id":"history_recycler"}
                    b["0.1"] = {**b["0.1"], "id":"history_recycler"}
                if overlap:
                    b["0.1.9"] = node("taskId:older; ansVersion:1")
                client = HistoryClient([a,b])
                result = self.check(client)
                self.assertEqual(result["status"], expected)
                self.assertEqual(client.inputs, [("scroll","0.1")])

    def test_title_only_does_not_indicate_submission_or_pair_identifiers_across_items(self):
        page = history([["Morning","taskId:0007"], ["Morning","ansVersion:2"]], end=True)
        for args in [{}, {"task_id":None,"answer_version":None}]:
            client = HistoryClient([page])
            result = self.check(client, **args)
            self.assertEqual((result["status"],result["reason"]), ("unknown","title_only"))
            self.assertFalse(client.inputs)

    def test_inline_history_does_not_search_current_task_card(self):
        page = home(entry=False)
        page["0.2.1"] = node("Morning")
        page["0.5"] = node()
        page["0.5.0"] = node("历史训练")
        page["0.5.1"] = node("Earlier")
        page["0.5.2"] = node("暂无更多")
        client = HistoryClient([page])
        result = self.check(client)
        self.assertFalse(result["title_seen"])
        self.assertEqual(result["stop"], "end_of_history")
        self.assertFalse(client.inputs)

    def test_home_scroll_can_reveal_history_entry_below_fold(self):
        initial = home(entry=False)
        initial["0"]["scrollable"] = True
        client = HistoryClient([initial,home(),history([["Morning"]],end=True)])
        result = self.check(client)
        self.assertTrue(result["title_seen"])
        self.assertEqual(client.inputs, [("scroll","0"), ("click","0.4")])

    def test_unknown_action_response_and_unchanged_page_never_replay_input(self):
        a = history([["Morning"]], next_page=True)
        for receipts, stop in [([OSError("lost reply")], "navigation_unconfirmed"),
                               ([{"dispatched":False}], "navigation_unconfirmed"), ([], "page_unchanged")]:
            client = HistoryClient([a,a])
            client.receipts = receipts
            self.assertEqual(self.check(client)["stop"], stop)
            self.assertEqual(len(client.inputs), 1)

    def test_stops_for_unknown_or_wrong_track_and_changed_window_or_display(self):
        client = HistoryClient([history(heading="历史训练", next_page=True)])
        self.assertEqual(self.check(client)["stop"], "history_page_not_identified")
        self.assertFalse(client.inputs)
        client = HistoryClient([history(heading="口语训练历史", next_page=True)])
        self.assertEqual(self.check(client)["stop"], "scope_mismatch")
        self.assertFalse(client.inputs)
        client = HistoryClient([history([["One"]],next_page=True), history([["Morning"]],next_page=True)])
        client.windows = [17,23]
        self.assertEqual(self.check(client)["stop"], "window_changed")
        self.assertEqual(len(client.inputs), 1)
        for view in [{"display_id":0, "truncated":False}, {"display_id":7, "truncated":True}]:
            client = HistoryClient([history(next_page=True)])
            client.observe_visible = Mock(return_value={"window":17,"snapshot_id":"1",**view})
            self.assertEqual(self.check(client)["stop"], "unusable_snapshot")
            self.assertFalse(client.inputs)

    def test_no_submit_decoys_or_ambiguous_pagination(self):
        a = history([["Morning"]], next_page=True, scroll=True)
        a["0.2"]["text"] = "提交"
        client = HistoryClient([a])
        self.assertEqual(self.check(client)["stop"], "page_control_unavailable")
        self.assertFalse(client.inputs)
        a = history([["Morning"]], scroll=True)
        a["0.7"] = node(scrollable=True)
        client = HistoryClient([a])
        self.assertEqual(self.check(client)["stop"], "ambiguous_history_list")
        self.assertFalse(client.inputs)
        client = HistoryClient([history(next_page=True)])
        self.assertEqual(self.check(client, guard=None)["stop"], "display_guard_required")
        self.assertFalse(client.inputs)

    def test_old_bridge_capability_and_page_budget(self):
        page = history([["Morning"]], scroll=True)
        client = HistoryClient([page])
        client.scroll_forward = None
        self.assertEqual(self.check(client)["stop"], "scroll_forward_unavailable")
        self.assertFalse(client.inputs)
        client = HistoryClient([page])
        self.assertEqual(self.check(client, max_pages=1)["stop"], "page_limit")
        self.assertFalse(client.inputs)


class SavedHistoryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.key = {"taskId":"0007","ansVersion":2,"paperTitle":"Morning"}

    def write(self, name, data):
        (self.root/name).write_text(json.dumps(data), encoding="utf-8")
        return name

    def find(self, files, **extra):
        args = {"kind":"listen","task_id":"0007","answer_version":2,"title":"Morning"}
        return find_saved_history(self.root, files, **(args | extra))

    def test_multiple_exports_exact_version_and_consistent_overlap(self):
        old = {**self.key,"ansVersion":1}
        current = {**self.key,"taskStudentId":"s1","scoreIsOut":True}
        first = self.write("one.json", {"value":{"page":1,"flowType":"listen","list":[old,current]}})
        second = self.write("two.json", {"list":[dict(current)],"page":2})
        result = self.find([first,second])
        self.assertEqual((result["status"],result["pages_scanned"]), ("report_visible",2))
        self.assertTrue(result["cached"])
        self.assertEqual(self.find([first,first])["pages_scanned"], 1)
        self.assertEqual(self.find([first,second], task_id="7")["status"], "unknown")

    def test_same_page_duplicates_or_conflicting_overlaps_remain_unknown(self):
        for pages in [
            [[self.key,self.key]],
            [[{**self.key,"taskStudentId":"a"}],[{**self.key,"taskStudentId":"b"}]],
            [[{**self.key,"scoreIsOut":False}],[{**self.key,"scoreIsOut":True}]],
        ]:
            file = self.write("bundle.json", {"flowType":"listen","pages":[{"value":{"list":p}} for p in pages]})
            result = self.find(file)
            self.assertEqual((result["status"],result["reason"]), ("unknown","ambiguous"))

    def test_known_title_conflict_with_requested_id_and_version_is_not_confirmed(self):
        file = self.write("one.json", [dict(self.key, paperTitle="Another")])
        result = self.find(file)
        self.assertEqual((result["status"], result["reason"]), ("unknown", "title_mismatch"))
        self.assertEqual(self.find(file, title=None)["status"], "attempt_listed")

    def test_scope_conflict_cancels_match_and_no_identifiers_are_emitted(self):
        first = self.write("a.json", {"accountId":"private-a","list":[self.key]})
        for extra in [{"account_id":"private-b"}, {"kind":"speak"}]:
            second = self.write("b.json", {"list":[],**extra})
            result = self.find([first,second])
            self.assertEqual((result["status"],result["reason"]), ("unknown","scope_mismatch"))
            self.assertNotIn("private",json.dumps(result))
        mixed = self.write("mixed.json", {"flowType":"listen", "openId":"private-a",
                           "list":[dict(self.key, openId="private-b")]})
        self.assertEqual(self.find(mixed)["reason"], "scope_mismatch")

    def test_limited_pages_title_hint_and_unknown_do_not_prove_absence(self):
        named = {"taskId":"8","ansVersion":2,"paperTitle":"Morning"}
        file = self.write("pages.json", [{"value":{"list":[named]}},{"list":[self.key]}])
        result = self.find(file, max_pages=1)
        self.assertEqual((result["status"],result["reason"],result["stop"]), ("unknown","title_only","page_limit"))
        self.assertEqual(self.find(file)["status"], "attempt_listed")
        self.assertEqual(self.find(file,title="Unrelated",task_id="missing")["reason"], "no_exact_attempt")
        self.assertEqual(self.find(file,task_id=None,answer_version=None)["reason"], "title_only")
        mixed = self.write("mixed-pages.json", {"pages": [{"kind": "listen", "list": [self.key]},
                                                          {"kind": "speak", "list": []}]})
        capped = self.find(mixed, max_pages=1)
        self.assertEqual((capped["status"], capped["stop"]), ("attempt_listed", "page_limit"))
        self.assertEqual(self.find(mixed)["reason"], "scope_mismatch")

    def test_discovers_only_one_same_track_export_set_in_numeric_page_order(self):
        self.assertEqual(self.find(None)["stop"], "no_history_exports")
        folder = self.root/"history"/"listen"
        folder.mkdir(parents=True)
        (self.root/"history"/"speak.json").write_text(json.dumps([self.key]))
        (folder/"page-10.json").write_text(json.dumps([self.key]))
        (folder/"page-2.json").write_text("[]")
        self.assertEqual(self.find(None, max_pages=1)["status"], "unknown")
        self.assertEqual(self.find(None)["status"], "attempt_listed")
        self.write("history-listen.json", [self.key])
        self.assertEqual(self.find(None)["stop"], "ambiguous_history_exports")

    def test_generic_automatically_discovered_file_must_identify_track(self):
        generic = self.write("history.json", [self.key])
        self.assertEqual(self.find(None)["reason"], "history_track_unidentified")
        self.assertEqual(self.find(generic)["status"], "attempt_listed")
        self.write("history.json", {"value": {"flowType": "listen", "pages": [{"list": [self.key]}]}})
        self.assertEqual(self.find(None)["status"], "attempt_listed")
        self.assertEqual(self.find(None, kind="speak")["reason"], "scope_mismatch")
        self.write("history.json", {"pages": [{"list": [dict(self.key, kind="listen")]}, {"list": [self.key]}]})
        self.assertEqual(self.find(None)["reason"], "history_track_unidentified")

    def test_confined_file_and_argument_validation(self):
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other) / "outside.json"
            outside.write_text("[]")
            with self.assertRaises(ValueError):
                self.find(outside)
        for overrides in [{"max_pages":True},{"max_pages":0},{"answer_version":False},{"task_id":" 07"},{"kind":"other"}]:
            with self.assertRaises(ValueError):
                self.find("empty.json", **overrides)
