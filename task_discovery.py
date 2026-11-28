"""Find the available weekly card and follow enabled app navigation on the selected display."""
import hashlib
import re
import time

from lesson_status import page_lines, weekly_ui


TRACKS = {"listen": ("U听力", "听力"), "speak": ("U口语", "口语")}
ENTRIES = {"开始训练", "继续训练"}
STAGES = {"Pre-listening", "While-listening", "Post-listening", "Pre-watching", "While-watching", "Post-watching",
          "听力理解", "视频理解", "进入Pre-listening", "进入While-listening", "进入Post-listening", "进入Pre-watching",
          "跟读训练", "朗读训练", "句子跟读", "跟读句子", "自由表达", "AI对话", "AI 对话", "训练内容", "任务详情"}
QUESTION = re.compile(r"^(?:第\s*\d+\s*题|Question\s+\d+[.:]?|\d+[.、)]\s+\S.*)$", re.I)


def inspect_card(nodes):
    nodes = list(nodes)
    weekly = weekly_ui(nodes)
    done, target = weekly["done"], weekly["target"]
    remaining = (0 if weekly["status"] == "met" else max(0, target - done)
                 if done is not None and target is not None else None)
    result = {"weekly": weekly, "remaining": remaining, "task": None, "status": "unrecognized"}
    lines = page_lines(nodes)
    if not weekly["kind"] or lines.count("自适应训练") != 1 or remaining is None:
        return result
    section = lines[lines.index("自适应训练") + 1:]
    buttons = [i for i, line in enumerate(section) if line in ENTRIES]
    if len(buttons) != 1:
        return {**result, "status": "met" if remaining == 0 else "card_incomplete"}
    end = buttons[0]
    counts = [i for i, line in enumerate(section[:end]) if re.fullmatch(
        r"(?:本周(?:进度)?\s*[:：]?\s*)?\d+\s*/\s*\d+|(?:本周总计\s*)?\d+\s*次", line)]
    if len(counts) != 1 or counts[0] + 1 >= end:
        return {**result, "status": "met" if remaining == 0 else "card_incomplete"}
    title = section[counts[0] + 1]
    if (len(title) > 300 or re.fullmatch(r"\d+(?:%|次)?|S\d+(?:-\d+)?", title)
            or title in {"历史训练", "本周总计", "训练计划", "当前等级"}):
        return result
    task = {"kind": weekly["kind"], "title": title, "entry": section[end]}
    # Use identity only when the current card actually exposes it.
    for key, ids in (("taskId", {"task_id", "taskId"}), ("ansVersion", {"ans_version", "ansVersion"})):
        values = {str(n.get("text", "")).strip() for n in nodes if isinstance(n, dict) and not n.get("password")
                  and str(n.get("id") or "").split("/")[-1] in ids and str(n.get("text", "")).strip() in section[:end]}
        if len(values) == 1:
            value = values.pop()
            if re.fullmatch(r"[0-9]{1,18}", value):
                task[key] = int(value) if key == "ansVersion" else value
    return {**result, "status": "met" if remaining == 0 else "available", "task": task}


def training_page(lines):
    return bool(STAGES.intersection(lines) or any(QUESTION.fullmatch(s) for s in lines)
                or any(re.fullmatch(r"(?:跟读|朗读|录音|对话|训练环节)\s*[\d/]+", s) for s in lines))


def page_signature(nodes):
    lines = [s for s in page_lines(nodes) if not re.fullmatch(r"[\d/:.%\s]+", s)]
    return hashlib.sha256("\0".join(lines).encode()).hexdigest()


def visible_questions(nodes):
    """Return just the visible ordered questions, including a partly visible final item."""
    lines = page_lines(nodes)
    heads = [i for i, line in enumerate(lines) if QUESTION.fullmatch(line)]
    if not heads:
        raise ValueError("No visible question numbers; this layout needs explicit first and last anchors")
    start = heads[0]
    if start and lines[start - 1].lower().startswith(("listen ", "watch ", "read ", "choose ")):
        start -= 1
    end = None
    controls = {"提交", "提交答案", "提交训练", "下一题", "完成训练", "返回","播放","暂停"}
    for i in range(heads[0] + 1, len(lines)):
        if lines[i] in controls:
            break
        if re.fullmatch("[A-H]", lines[i]) and i + 1 < len(lines):
            answer = lines[i + 1]
            if (not QUESTION.fullmatch(answer) and not re.fullmatch("[A-H]", answer)
                    and answer not in controls and not re.fullmatch(r"[/:]|\d{1,2}:\d{2}\s*/\s*\d{1,2}:\d{2}", answer)):
                end = i + 2
        elif re.fullmatch(r"[A-H][.、)]\s*\S.+", lines[i]):
            end = i + 1
    if end is None or end - start > 180 or sum(map(len, lines[start:end])) > 16000:
        raise ValueError("No bounded visible option group; use explicit text anchors")
    return lines[start:end]


def exact_control(nodes, label):
    refs = set()
    for ref, node in nodes.items():
        if label not in (node.get("text"), node.get("description")) or node.get("password"):
            continue
        parent = ref
        while parent:
            row = nodes.get(parent, {})
            if row.get("password") or row.get("enabled") is False:
                break
            if row.get("clickable") and row.get("enabled"):
                refs.add(parent)
                break
            parent = parent.rpartition(".")[0]
    return next(iter(refs)) if len(refs) == 1 else None


def full_view(client):
    view = client.observe_visible(full=True)
    if view["truncated"]:
        raise ValueError("Task discovery needs a complete visible snapshot")
    return view


def player_clocks(nodes):
    """Read an accessibility clock from one labeled control or its ordered sibling digits."""
    clock = re.compile(r"\d{1,2}:[0-5]\d\s*/\s*\d{1,2}:[0-5]\d")
    clocks, siblings = {}, {}
    for ref, row in nodes.items():
        if row.get("password") or row.get("enabled") is False:
            continue
        value = str(row.get("text") or row.get("description") or "")
        if clock.fullmatch(value.strip()):
            clocks[ref] = re.sub(r"\s+", "", value)
        parent, _, index = ref.rpartition(".")
        if parent and index.isdigit() and value:
            siblings.setdefault(parent, []).append((int(index), value))
    for parent, pieces in siblings.items():
        if len(pieces) <= 1:
            continue
        value = "".join(v for _, v in sorted(pieces)).replace("\xa0", " ").strip()
        if clock.fullmatch(value) and parent not in clocks:
            clocks[parent] = re.sub(r"\s+", "", value)
    return {ref: value for ref, value in clocks.items()
            if not any(ref.startswith(parent + ".") and value == other for parent, other in clocks.items())}


def capture_plan(nodes, calibrated_bounds=None):
    lines = page_lines(nodes.values())
    stages = [s for s in ("While-listening", "While-watching", "听力理解", "视频理解") if lines.count(s) == 1]
    clocks = player_clocks(nodes)
    if len(stages) != 1 or len(clocks) != 1:
        return None
    clock_ref, value = next(iter(clocks.items()))
    initial, total = value.split("/")
    minutes, seconds = map(int, total.split(":"))
    duration = minutes * 60 + seconds
    if initial not in {"0:00", "00:00"} or not 1 <= duration <= 900:
        return None
    targets = {}
    for label in ("播放", "播放音频", "播放视频", "播放听力", "Play", "Play audio", "Play video"):
        target = exact_control(nodes, label)
        if target is not None:
            for field in ("text", "description"):
                if sum(n.get(field) == label for n in nodes.values()) == 1:
                    targets[target] = {field: label}
                    break
    if not targets:
        # Use a semantic playback id or a previously inspected, explicit button in this player's subtree.
        parent = clock_ref.rpartition(".")[0]
        if not parent:
            return None
        peers = [n for ref, n in nodes.items() if ref.rpartition(".")[0] == parent and ref != clock_ref
                 and n.get("clickable") and n.get("enabled") and not n.get("password")]
        plays = [n for n in peers if n.get("id") in {"play_button", "btn_play", "play_audio", "player_play"}
                 or (calibrated_bounds and n.get("bounds") == list(calibrated_bounds))]
        if len(plays) != 1:
            return None
        bounds = plays[0].get("bounds")
        if (not isinstance(bounds, list) or len(bounds) != 4 or not all(type(n) is int for n in bounds)
                or not (0 <= bounds[0] < bounds[2] <= 1440 and 0 <= bounds[1] < bounds[3] <= 3200)
                or sum(n.get("bounds") == bounds for n in nodes.values()) != 1):
            return None
        targets["button"] = {"bounds": bounds}
    if len(targets) != 1:
        return None
    stage = stages[0]
    fields = [key for key in ("text", "description")
              if sum(row.get(key) == stage for row in nodes.values()) == 1]
    if not fields:
        return None
    limit = min(900, duration + 12)
    return {"version": 1, "steps": [{"action":"capture","before":[{fields[0]:stage}],
            "target":next(iter(targets.values())),"clock":value,"timeout":limit,"seconds":limit}]}


def navigate(client, view, label, guard, accept):
    ref = exact_control(client.nodes, label)
    if ref is None:
        return None
    if guard:
        guard()
    if not client.click(view["snapshot_id"], ref).get("dispatched"):
        return None
    deadline = time.monotonic() + 5
    for _ in range(24):
        after = client.observe_visible(full=True, wait_ms=250)
        if not after["truncated"] and accept(page_lines(client.nodes.values())):
            return after
        if time.monotonic() >= deadline:
            break
        time.sleep(.05)
    return None


def discover(client, *, kind=None, open_task=False, guard=None, before_open=None):
    if kind is not None and kind not in TRACKS:
        raise ValueError("Use listen or speak")
    view = full_view(client)
    route, seen = [], {}
    for _ in range(5):
        lines = page_lines(client.nodes.values())
        card = inspect_card(client.nodes.values())
        track = card["weekly"]["kind"]
        base = {**card, "observed_tracks": seen, "snapshot_id": view["snapshot_id"], "route": route}
        if track and card["status"] in {"met", "available"}:
            seen[track] = {**card["weekly"], "remaining": card["remaining"]}
            if (kind is None or kind == track) and card["status"] == "available":
                if not open_task:
                    return base
                task = card["task"]
                if exact_control(client.nodes, task["entry"]) is None:
                    return {**base, "status":"entry_unavailable"}
                def guard_entry():
                    if guard:
                        guard()
                    if before_open:
                        before_open(card)
                def entered(texts):
                    return ("自适应训练" not in texts and
                            (task["title"] in texts or training_page(texts)))
                after = navigate(client, view, task["entry"], guard_entry, entered)
                return {**base, "status": "opened" if after else "outcome_unknown",
                        "snapshot_id": after["snapshot_id"] if after else None, "route": [*route, task["entry"]]}
            if kind == track or (kind is None and len(seen) == 2):
                return {**base, "status": "week_met" if len(seen) == 2 else "met"}
            desired = kind or ("speak" if track == "listen" else "listen")
            label = TRACKS[desired][1]
            accept = lambda texts: TRACKS[desired][0] in texts and "自适应训练" in texts
        elif training_page(lines):
            return {**base, "status": "on_training_page"}
        elif track and ("自适应训练" in lines or "本周进度" in lines):
            return {**base, "status": "card_incomplete"}
        else:
            tiles = [TRACKS[k][0] for k in ((kind,) if kind else TRACKS)]
            labels = [s for s in (*tiles, "U听说", "听说训练") if exact_control(client.nodes, s) is not None]
            if not labels:
                return {**base, "status": "entry_unavailable"}
            label = labels[0]
            accept = lambda texts: "自适应训练" in texts or any(t in texts and t not in lines for t in tiles)
        if label in route:
            return {**base, "status": "navigation_ambiguous"}
        route.append(label)
        view = navigate(client, view, label, guard, accept)
        if view is None:
            return {**base, "status": "navigation_unconfirmed", "snapshot_id": None}
    return {"status": "navigation_limit", "observed_tracks": seen, "route": route, "task": None}
