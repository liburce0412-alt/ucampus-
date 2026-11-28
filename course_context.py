"""Bind official lesson navigation and its media to one observed device, week and task."""
from contextlib import contextmanager
from datetime import date, timedelta
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
import wave

from lesson_material import CAPTIONS, DEMUXERS, MAX_SUBTITLE_BYTES, local_file, subtitle_cues
from lesson_sources import capture_receipt, find_material
from lesson_status import page_lines
from task_discovery import (discover, full_view, inspect_card, navigate, page_signature,
                            player_clocks, training_page, visible_questions)


def lesson_week():
    today = date.today()
    return (today - timedelta(days=today.weekday())).isoformat()


def media_interval(material, start, seconds, index):
    if seconds is not None:
        return start, seconds, None
    if type(start) not in (int, float) or not math.isfinite(start) or start < 0:
        raise ValueError("Invalid material start")
    path = local_file(material, DEMUXERS.keys() | CAPTIONS)
    duration = None
    if path.suffix.lower() in CAPTIONS:
        with path.open("rb") as stream:
            cues = subtitle_cues(stream.read(MAX_SUBTITLE_BYTES + 1), 0, math.inf)
        duration = max((c[1] for c in cues), default=0)
    elif path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path)) as wav:
                duration = wav.getnframes() / wav.getframerate()
        except (wave.Error, EOFError):
            pass
    if duration is None:
        index.probe(path)
        duration = index.duration
    if duration is None:
        raise ValueError("Duration is missing; specify the time window")
    if start >= duration:
        raise ValueError("No material in the requested time window")
    return start, max(1, min(900, duration - start)), duration


def atomic_json(path, data):
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as file:
            temp = Path(file.name)
            json.dump(data, file, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def material_brief(source):
    return {k: v for k, v in source.items() if k not in {"text", "material", "subtitle", "_page"}}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


PART = re.compile(r"(?:(?:part|passage|conversation|dialogue|track|clip|section|audio|segment)\s+"
                  r"(?:[a-z]|[ivx]{2,5}|\d{1,3})(?:[.:)\s–—-].{0,120})?|"
                  r"(?:第\s*[\d一二三四五六七八九十百]+\s*(?:段(?:录音|对话|材料)?|部分|篇)|"
                  r"(?:音频|对话|片段|材料|短文)\s*[\d一二三四五六七八九十百]+)(?:[：:\s].{0,100})?)", re.I)
CLIP_IDS = {"audio_title", "audio_name", "track_title", "passage_title", "clip_title", "segment_title",
            "video_title", "material_title", "audio_url", "video_url"}
ID_ROWS = {"taskId": {"task_id", "taskId"}, "ansVersion": {"ans_version", "ansVersion"}}


def _visible_ids(nodes):
    values = {}
    for key, ids in ID_ROWS.items():
        found = {str(row.get("text", "")).strip() for row in nodes.values() if not row.get("password")
                 and row.get("visible") is not False and row.get("package", "cn.unipus.cloud") == "cn.unipus.cloud"
                 and str(row.get("id") or "").rsplit("/", 1)[-1] in ids}
        found.discard("")
        if found:
            values[key] = sorted(found)
    return values


def _section(nodes, title):
    """A lesson heading, a playback clock or a generic stage alone cannot identify a clip."""
    rows = {ref: row for ref, row in nodes.items() if not row.get("password") and not row.get("editable")
            and row.get("visible") is not False and row.get("package", "cn.unipus.cloud") == "cn.unipus.cloud"}
    lines = page_lines(rows.values())
    labels, selected = set(), set()
    for row in rows.values():
        semantic = str(row.get("id", "")).rsplit("/", 1)[-1].lower() in CLIP_IDS
        found = {s for s in page_lines([row]) if s != title and (semantic or PART.fullmatch(s))}
        labels.update(found)
        if row.get("selected") or row.get("checked") or "selected" in (row.get("flags") or []):
            selected.update(found)
    labels = selected if len(selected) == 1 else labels
    if len(labels) != 1:
        labels = set()
    try:
        questions = visible_questions(rows.values())
    except ValueError:
        questions = []
    if not labels and not questions:
        return None
    durations = {value.split("/")[1] for value in player_clocks(rows).values()}
    if len(durations) > 1:
        return None
    stages = [s for s in lines if s in {"Pre-listening", "While-listening", "Post-listening", "While-watching"}]
    return {"stage": _digest(stages) if stages else "",
            "labels": _digest(sorted(labels)) if labels else "", "questions": _digest(questions) if questions else "",
            "duration": next(iter(durations), "")}


def _same_section(left, right):
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if any(left.get(k) != right.get(k) for k in ("attempt", "bridge", "display", "window")):
        return False
    a, b = left.get("section"), right.get("section")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if bool(a.get("labels")) != bool(b.get("labels")):
        return False
    shared = {k for k in ("labels", "questions", "duration", "stage") if a.get(k) and b.get(k)}
    return bool(shared & {"labels", "questions"}) and all(a[k] == b[k] for k in shared)


class CourseContext:
    def __init__(self, worker, week_root, material_root):
        self.worker, self.client = worker, worker.client
        self.root, self.material_root = Path(week_root).resolve(), material_root
        device = f"{worker.manifest['serial']}/{worker.args.uid}".encode()
        self.file = week_root / ("lesson-" + hashlib.sha256(device).hexdigest()[:16] + ".json")
        self.reload()

    def reload(self):
        self.state = {}
        if self.file.is_file():
            if self.file.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("Lesson state exceeds its size limit")
            with self.file.open(encoding="utf-8") as stream:
                previous = json.load(stream)
            if (isinstance(previous, dict) and previous.get("week") == lesson_week()
                    and (isinstance(previous.get("task"), dict) or isinstance(previous.get("pending_entry"), dict))):
                self.state = previous

    @contextmanager
    def operation(self):
        """Serialize commands for this device and week, including a worker reconnect."""
        with self.file.with_suffix(".lock").open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
            else:
                import fcntl
            try:
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                yield False
                return
            # Closing this handle also releases the OS lock if the process exits.
            self.reload()
            yield True

    @property
    def task(self):
        return self.state.get("task") if self.state.get("week") == lesson_week() else None

    def save(self):
        atomic_json(self.file, self.state)

    def remember(self, view):
        if not self.task:
            return
        self.state.setdefault("attempt", uuid4().hex)
        self.state.update(self._page(view))
        self.save()

    def _page(self, view):
        clocks = sorted(value.split("/")[1] for value in player_clocks(self.client.nodes).values())
        selected = [page_lines([row]) for row in self.client.nodes.values()
                    if row.get("selected") or row.get("checked") or "selected" in (row.get("flags") or [])]
        return {"attempt": self.state.get("attempt"), "display": self.client.display_id,
                "bridge": view["snapshot_id"].partition(":")[0], "window": view["window"],
                "signature": _digest([page_signature(self.client.nodes.values()), clocks, selected,
                                      _visible_ids(self.client.nodes)])}

    def _ids_match(self, task):
        return all(len(values) == 1 and (k not in task or values == [str(task[k])])
                   for k, values in _visible_ids(self.client.nodes).items())

    def _named_task_page(self, task, lines):
        if not task or not training_page(lines) or lines.count(task["title"]) != 1 or not self._ids_match(task):
            return False
        other = "U口语" if task["kind"] == "listen" else "U听力"
        return not {"自适应训练", "历史训练", "训练记录", other}.intersection(lines)

    def bound(self, view):
        if not self.task or self.state.get("pending_entry") or not view or view.get("truncated"):
            return False
        lines = page_lines(self.client.nodes.values())
        if not lines or {"自适应训练", "历史训练", "训练记录"}.intersection(lines) or not self._ids_match(self.task):
            return False
        if self._named_task_page(self.task, lines):
            return True
        page = self._page(view)
        return ((training_page(lines) or self.task["title"] in lines)
                and all(page[k] == self.state.get(k) for k in ("bridge", "display", "window", "signature")))

    def capture_binding(self, view):
        if not self.bound(view) or not self.state.get("attempt"):
            return None
        section = _section(self.client.nodes, self.task["title"])
        return {**self._page(view), "section": section} if section else None

    def capture_attempted(self, view):
        current = self.capture_binding(view)
        if current is None:
            return False
        return (any(_same_section(origin, current) for origin in self.state.get("capture_attempts", ()))
                or any(_same_section(row.get("origin"), current) for row in self.state.get("captures", ())
                       if isinstance(row, dict)))

    def matches_source(self, view, source):
        """Recheck the source's origin at the point of use, without a new device request."""
        return self.bound(view) and source.get("_page") == self._page(view)

    def _activate(self, record, view):
        identity, count = dict(record["task"]), record["done_before"]
        for key, values in _visible_ids(self.client.nodes).items():
            if len(values) == 1 and key not in identity and re.fullmatch(r"[0-9]{1,18}", values[0]):
                identity[key] = int(values[0]) if key == "ansVersion" else values[0]
        if (identity != self.task or self.state.get("done_before") != count or record["entry"] != "继续训练"
                or not self.state.get("attempt")):
            self.state = {"week": lesson_week(), "task": identity, "done_before": count, "captures": []}
        self.state.pop("pending_entry", None)
        self.remember(view)

    def _pending_result(self, pending, view):
        lines = page_lines(self.client.nodes.values())
        task = pending["task"]
        card = inspect_card(self.client.nodes.values())
        weekly = card["weekly"]
        result = {**card, "task": task, "snapshot_id": view["snapshot_id"], "route": []}
        proof = None
        if (weekly["kind"] == task["kind"] and "自适应训练" in lines and type(weekly["done"]) is int
                and weekly["done"] > pending["done_before"]):
            proof = "weekly_count_advanced"
        elif self._named_task_page(task, lines):
            labels = ({"U听力", "Pre-listening", "While-listening", "While-watching", "Post-listening", "听力理解"}
                      if task["kind"] == "listen" else {"U口语", "AI对话", "AI 对话", "朗读训练", "自由表达"})
            if labels.intersection(lines) or ("taskId" in task and "taskId" in _visible_ids(self.client.nodes)):
                proof = "task_entry_visible"
        if not proof:
            return {**result, "status": "unknown", "reason": "task_entry_outcome_unconfirmed"}
        checkpoint = pending.get("checkpoint")
        if checkpoint:
            path = Path(checkpoint).resolve()
            if (not path.is_relative_to(self.root) or path.name != "checkpoint.json"
                    or not re.fullmatch(r"stage-\d{3,}", path.parent.name)):
                return {**result, "status": "unknown", "reason": "invalid_entry_checkpoint"}
            result["checkpoint"] = str(path)
            self.worker.event("week_recovered", checkpoint=str(path),
                              task=task["kind"] + ":" + str(task.get("taskId") or task["title"]), proof=proof)
        if proof == "weekly_count_advanced":
            self.state = {"week": lesson_week()}
            self.save()
        else:
            self._activate(pending, view)
            result["task"] = self.task
        return {**result, "status": "recovered", "proof": proof}

    def recover_entry(self):
        """Observe an uncertain card transition without navigating or opening the next task."""
        pending = self.state.get("pending_entry")
        if not pending or self.state.get("week") != lesson_week():
            return {"status": "unknown", "reason": "no_current_pending_entry"}
        return self._pending_result(pending, full_view(self.client))

    def locate(self, kind, enter):
        if self.state.get("week") != lesson_week():
            self.state = {"week": lesson_week()}
        if self.state.get("pending_entry"):
            observed = self.recover_entry()
            if observed["status"] != "recovered":
                return {**observed, "status": "needs_review"}
            if observed["proof"] == "task_entry_visible":
                return {**observed, "status": "in_progress",
                        "materials": material_brief(self.source(self.client.last, fetch=False))}
        if self.state.get("pending_plan") or self.state.get("pending_capture"):
            view = full_view(self.client)
            card = inspect_card(self.client.nodes.values())
            page = self._page(view)
            if (not self.bound(view) or kind not in (None, self.task["kind"])
                    or any(self.state.get(k) != page[k] for k in ("bridge", "display", "window", "signature"))):
                return {**card, "status": "needs_review", "reason": "previous_plan_outcome_unconfirmed",
                        "route": [], "snapshot_id": view["snapshot_id"]}
        def before_open(card):
            task = card["task"]
            identity = {k: task[k] for k in ("kind", "title", "taskId", "ansVersion") if k in task}
            self.state["pending_entry"] = {"task": identity, "done_before": card["weekly"]["done"],
                                           "entry": task["entry"]}
            sequence = getattr(self.worker, "sequence", None)
            run_root = getattr(self.worker, "root", None)
            if run_root is not None and type(sequence) is int and sequence >= 1:
                checkpoint = (Path(run_root) / f"stage-{sequence:03}" / "checkpoint.json").resolve()
                if not checkpoint.is_relative_to(self.root):
                    raise ValueError("Worker stage outside the active week")
                self.state["pending_entry"]["checkpoint"] = str(checkpoint)
            self.save()
        result = discover(self.client, kind=kind, open_task=enter, guard=self.worker.guard_input, before_open=before_open)
        if result["status"] == "opened":
            if not self._ids_match(self.state["pending_entry"]["task"]):
                return {**result, "status": "needs_review", "reason": "opened_task_identity_conflicts"}
            self._activate(self.state["pending_entry"], self.client.last)
            result["materials"] = material_brief(self.source(self.client.last, fetch=False))
        elif result["status"] == "on_training_page" and self.bound(self.client.last):
            page = self._page(self.client.last)
            if ((self.state.get("pending_plan") or self.state.get("pending_capture"))
                    and any(self.state.get(k) != page[k] for k in ("bridge", "display", "window", "signature"))):
                return {**result, "status": "needs_review", "reason": "pending_plan_page_changed"}
            if not self.state.get("attempt"):
                self.remember(self.client.last)
            result.update(task=self.task, status="in_progress",
                          materials=material_brief(self.source(self.client.last, fetch=False)))
        elif result.get("task") and result["status"] == "available":
            result["materials"] = material_brief(find_material(result["task"], root=self.material_root, nodes=self.client.nodes))
        return result

    def source(self, view, *, fetch):
        if not self.bound(view):
            return {"status": "needs_review", "reason": "current_page_does_not_match_the_observed_task"}
        page = self._page(view)
        saved = self.state.get("transcripts", {}).get(_digest(page))
        if saved and saved.get("page") == page and self.capture_binding(view):
            live = find_material(self.task, nodes=self.client.nodes, bound=True)
            if live.get("source") == "visible_transcript":
                return {**live, "_page": page}
            return {"status": "available", "source": "visible_transcript", "text_scope": "visible",
                    "text": saved["text"], "_page": page}
        source = find_material(self.task, root=self.material_root, nodes=self.client.nodes,
                               cache_dir=self.root / "lesson-media", fetch=fetch,
                               uid=self.worker.args.uid, bound=True)
        if source["status"] == "available":
            return {**source, "_page": page}
        binding = self.capture_binding(view)
        matches = []
        for entry in self.state.get("captures", []):
            if not _same_section(entry.get("origin"), binding):
                continue
            try:
                path, stamp = capture_receipt(entry["file"], self.worker.args.uid, self.root)
            except (OSError, ValueError, TypeError, KeyError, EOFError, wave.Error):
                continue
            if entry.get("stamp") == stamp:
                matches.append(path)
        if len(matches) == 1:
            return {"status": "available", "source": "uid_capture", "material": str(matches[0]), "_page": page}
        if matches:
            return {"status": "ambiguous", "reason": "multiple_captures_match_this_section"}
        return source

    def open_transcript(self, view):
        if not self.bound(view):
            return None
        origin = self._page(view)
        section = self.capture_binding(view)
        labels = ("查看原文", "显示原文", "查看听力原文", "显示字幕", "查看字幕",
                  "Show transcript", "View transcript", "Show subtitles", "View subtitles")
        lines = page_lines(self.client.nodes.values())
        visible = [label for label in labels if lines.count(label) == 1]
        if len(visible) != 1:
            return None
        def opened(texts):
            return any(s.casefold() in {"原文", "听力原文", "transcript", "原文内容", "字幕", "subtitles"}
                       for s in texts)
        after = navigate(self.client, view, visible[0], self.worker.guard_input,
                         lambda texts: opened(texts) and self._page(self.client.last) != origin)
        if after is None:
            return {"status":"needs_review","reason":"transcript_open_unconfirmed"}
        result = find_material(self.task, nodes=self.client.nodes, bound=True)
        # A close label inside this opened panel is the only allowed return path.
        current = page_lines(self.client.nodes.values())
        closes = [s for s in ("收起原文", "关闭原文", "隐藏原文", "收起字幕", "关闭字幕", "隐藏字幕",
                              "Hide transcript", "Close transcript", "Hide subtitles", "Close subtitles")
                  if current.count(s) == 1]
        if len(closes) == 1:
            back = navigate(self.client, after, closes[0], self.worker.guard_input,
                            lambda texts: self._page(self.client.last) == origin)
            if back is not None and self._page(back) == origin:
                if result.get("text") and section and _same_section(section, self.capture_binding(back)):
                    saved = self.state.setdefault("transcripts", {})
                    key = _digest(origin)
                    saved.pop(key, None)
                    saved[key] = {"page": origin, "text": result["text"]}
                    while len(saved) > 6:
                        del saved[next(iter(saved))]
                self.remember(back)
                return {**result, "_page": origin} if result["status"] == "available" else result
        return {"status":"needs_review","reason":"transcript_panel_open","text_saved":False}

    def bind_capture(self, path, anchors=(), *, origin=None):
        """Associate a completed recording only with the section observed before playback."""
        if (not self.task or not origin or not self.client.last or not origin.get("section")
                or origin.get("attempt") != self.state.get("attempt")):
            return False
        view = self.client.last
        lines = page_lines(self.client.nodes.values())
        observed = {**self._page(view), "section": _section(self.client.nodes, self.task["title"])}
        same_page = (not {"历史训练", "自适应训练", "训练记录"}.intersection(lines)
                     and (not anchors or any(anchor in lines for anchor in anchors))
                     and self._ids_match(self.task) and _same_section(origin, observed))
        if not same_page and not self._recorded_step(path, origin, anchors):
            return False
        path, stamp = capture_receipt(path, self.worker.args.uid, self.root)
        entries = self.state.setdefault("captures", [])
        prior = next((c for c in entries if c.get("file") == str(path)), None)
        if prior:
            return prior.get("origin") == origin and prior.get("stamp") == stamp
        entries.append({"file": str(path), "origin": origin, "stamp": stamp})
        self.save()
        return True

    def _recorded_step(self, path, origin, anchors):
        # A multi-step plan may have left this section. Its pre-playback receipt proves
        # the source of the file without attributing it to the page currently on screen.
        pending = self.state.get("pending_capture")
        if not isinstance(pending, str):
            return False
        path = Path(path).resolve()
        directory = Path(pending).resolve().parent
        match = re.fullmatch(r"step-(\d{2})", path.parent.parent.name)
        if (not match or path.parent.name != "audio" or path.parent.parent.parent != directory
                or not directory.is_relative_to(self.root)):
            return False
        recorded = self.state.get("capture_steps", {}).get(str(int(match[1])), {})
        return recorded.get("origin") == origin and recorded.get("anchors") == list(anchors)
