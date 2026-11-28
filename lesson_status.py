"""Read weekly counters and match a saved training-history row without issuing actions."""
import re


def page_lines(nodes):
    """Keep the accessibility traversal order, including repeated questions and options."""
    lines = []
    for node in nodes:
        if not isinstance(node, dict) or node.get("password") or "password" in (node.get("flags") or []):
            continue
        seen = set()
        for key in ("text", "t", "description"):
            value = node.get(key)
            if isinstance(value, str) and (value := value.strip()) and value not in seen:
                lines.append(value)
                seen.add(value)
    return lines


def question_group(nodes, first, last):
    if not all(isinstance(v, str) and v.strip() for v in (first, last)) or first == last:
        raise ValueError("Choose two distinct visible text anchors")
    lines = page_lines(nodes)
    if lines.count(first) != 1 or lines.count(last) != 1:
        raise ValueError("Question anchors are missing or ambiguous")
    group = lines[lines.index(first):lines.index(last) + 1]
    if not 2 <= len(group) <= 180 or sum(map(len, group)) > 16000:
        raise ValueError("Question range is reversed, empty or too large")
    return group


def _count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value.strip()):
        return int(value)
    if type(value) is float and value.is_integer() and value >= 0:
        return int(value)
    return None


def weekly_ui(nodes):
    lines = page_lines(nodes)
    kinds = [kind for label, kind in (("U听力", "listen"), ("U口语", "speak")) if label in lines]
    kind = kinds[0] if len(kinds) == 1 else None
    fractions, totals = set(), set()
    reached = any(line.startswith("本周进度已达标，仍可继续训练") for line in lines)
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        total_text = following if line == "本周总计" else line.partition("本周总计")[2]
        if (m := re.fullmatch(r"\s*(\d+)\s*次", total_text)):
            totals.add(int(m[1]))
        if line == "本周进度":
            m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", following)
        else:
            m = re.search(r"(?:^|🏃)本周(?:进度)?\s*[:：]?\s*(\d+)\s*/\s*(\d+)$", line)
        if m:
            fractions.add((int(m[1]), int(m[2])))
    result = {"kind": kind, "done": None, "target": None, "status": "unknown"}
    if len(kinds) > 1 or len(fractions) > 1 or len(totals) > 1:
        return result
    if fractions:
        done, target = next(iter(fractions))
        if target > 0 and (not totals or done in totals) and (not reached or done >= target):
            result.update(done=done, target=target, status="met" if done >= target else "in_progress")
    elif totals or reached:
        result.update(done=next(iter(totals), None), status="met" if reached else "unknown")
    return result


def weekly_fields(record):
    """Read one track's explicitly exported platform counters, never a local quota."""
    done, target = _count(record.get("weekDoneTaskCount")), _count(record.get("weekFrequency"))
    if done is None or target is None or target == 0:
        return {"done": None, "target": None, "status": "unknown"}
    return {"done": done, "target": target, "status": "met" if done >= target else "in_progress"}


def history_match(rows, task_id, answer_version):
    """A matching attempt can be present before its report is ready. Absence proves nothing."""
    if not isinstance(task_id, str) or not task_id.strip() or task_id != task_id.strip():
        raise ValueError("An exact task ID is required")
    if type(answer_version) is not int or answer_version < 1:
        raise ValueError("A positive answer version is required")
    if not isinstance(rows, list):
        raise ValueError("Expected one track's exported history list")
    matches = [r for r in rows if isinstance(r, dict) and type(r.get("taskId")) in (int, str)
               and str(r["taskId"]) == task_id and type(r.get("ansVersion")) is int
               and r["ansVersion"] == answer_version]
    if len(matches) != 1:
        return {"status": "unknown", "reason": "ambiguous" if matches else "no_exact_attempt"}
    return {"status": "report_visible" if matches[0].get("scoreIsOut") is True else "attempt_listed"}
