"""Check one attempt across user-visible history pages or a bounded set of saved exports."""
import json
from pathlib import Path
import re

from lesson_status import history_match, page_lines


MAX_PAGES = 50
HISTORY = {"历史训练", "训练历史", "训练记录", "历史训练记录"}
TRACK = {
    "listen": {"U听力", "U听力历史训练", "听力历史训练", "历史听力训练", "听力训练历史", "听力训练记录"},
    "speak": {"U口语", "U口语历史训练", "口语历史训练", "历史口语训练", "口语训练历史", "口语训练记录"},
}
HEADINGS = HISTORY | ((TRACK["listen"] | TRACK["speak"]) - {"U听力", "U口语"})
NEXT = {"下一页", "下页", "加载更多", "加载更多记录"}
END = {"没有更多了", "暂无更多", "已加载全部", "暂无训练记录", "暂无历史训练", "暂无历史记录", "没有更多记录"}
HOME = {"自适应训练", "训练计划"}
ARROWS = {">", "›", "»", "→"}
KEY = re.compile(r"(?:^|[\s,，;；|])(?:taskId|任务\s*(?:ID|编号))\s*[:：=]\s*([\w.-]+)", re.I)
VERSION = re.compile(r"(?:^|[\s,，;；|])(?:ansVersion|作答版本|答题版本)\s*[:：=]\s*([0-9]{1,20})(?=$|[\s,，;；|])", re.I)


class _Stop(Exception):
    """A navigation boundary. No input should be replayed."""


def _scope(record, kind, accounts):
    declared = record.get("kind")
    if record.get("flowType", kind) != kind or (isinstance(declared, str) and declared in TRACK and declared != kind):
        raise _Stop("scope_mismatch")
    for key, namespace in (("accountId","id"), ("account_id","id"), ("accountKey","key"),
                           ("userId","user"), ("openId","openid"), ("studentId","student")):
        if key in record:
            value = record[key]
            if type(value) not in (str,int) or not str(value) or accounts.setdefault(namespace, str(value)) != str(value):
                raise _Stop("scope_mismatch")


class _Evidence:
    def __init__(self, kind, task_id, answer_version, title, max_pages):
        if not isinstance(kind, str) or kind not in TRACK or type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES:
            raise ValueError(f"Choose listen or speak and 1..{MAX_PAGES} history pages")
        if title is not None and (not isinstance(title, str) or not title.strip()):
            raise ValueError("Expected a nonempty history title")
        if task_id is not None or answer_version is not None:
            history_match([], task_id, answer_version)
        elif title is None:
            raise ValueError("Supply an exact title or a task ID and answer version")
        self.kind, self.task_id, self.version = kind, task_id, answer_version
        self.title = title.strip() if title is not None else None
        self.pages = 0
        self.accounts = {}
        self.title_seen = self.conflict = False
        self.match = None

    def add(self, rows, titles=()):
        self.pages += 1
        rows = [r for r in rows if isinstance(r, dict)]
        for row in rows:
            _scope(row, self.kind, self.accounts)
        if self.title:
            self.title_seen |= self.title in titles or any(r.get("paperTitle") == self.title for r in rows)
        if self.task_id is None:
            return
        verdict = history_match(rows, self.task_id, self.version)
        if verdict.get("reason") == "ambiguous":
            self.conflict = True
        elif verdict["status"] != "unknown":
            row = next(r for r in rows if type(r.get("taskId")) in (int,str) and str(r["taskId"]) == self.task_id
                       and type(r.get("ansVersion")) is int and r["ansVersion"] == self.version)
            identity = {}
            if type(row.get("taskStudentId")) in (int,str) and str(row["taskStudentId"]):
                identity["taskStudentId"] = str(row["taskStudentId"])
            if isinstance(row.get("paperTitle"), str) and row["paperTitle"]:
                identity["paperTitle"] = row["paperTitle"]
            if type(row.get("scoreIsOut")) is bool:
                identity["scoreIsOut"] = row["scoreIsOut"]
            if self.match is None:
                self.match = {}
            if any(self.match[k] != identity[k] for k in self.match.keys() & identity.keys()):
                self.conflict = True
            self.match.update(identity)

    def result(self, cached, stop):
        result = {"cached": cached, "kind": self.kind, "pages_scanned": self.pages, "stop": stop, "status": "unknown"}
        if self.title is not None:
            result["title_seen"] = self.title_seen
        if stop in ("scope_mismatch", "history_track_unidentified"):
            result["reason"] = stop
        elif self.conflict:
            result["reason"] = "ambiguous"
        elif self.match is not None and self.title and self.match.get("paperTitle", self.title).strip() != self.title:
            result["reason"] = "title_mismatch"
        elif self.match is not None:
            result["status"] = "report_visible" if self.match.get("scoreIsOut") is True else "attempt_listed"
        else:
            result["reason"] = "title_only" if self.title_seen else "no_exact_attempt"
        return result


def _declares_track(row, kind):
    return isinstance(row, dict) and (row.get("flowType") == kind or row.get("kind") == kind)


def _export_pages(data, kind, accounts, depth=0, require_track=False):
    if depth > 4:
        raise ValueError("History export wrappers are nested too deeply")
    if isinstance(data, list):
        if data and all(isinstance(p, dict) and "taskId" not in p and {"list","value","data","pages"} & p.keys()
                        for p in data):
            for page in data:
                yield from _export_pages(page, kind, accounts, depth + 1, require_track)
            return
        rows = data
    elif isinstance(data, dict):
        _scope(data, kind, accounts)
        require_track = require_track and not _declares_track(data, kind)
        if isinstance(data.get("pages"), list):
            for page in data["pages"]:
                yield from _export_pages(page, kind, accounts, depth + 1, require_track)
            return
        rows = data.get("list")
        if not isinstance(rows, list):
            for key in ("value", "data"):
                if key in data:
                    yield from _export_pages(data[key], kind, accounts, depth + 1, require_track)
                    return
            raise ValueError("History export does not contain pages or a record list")
    else:
        raise ValueError("Expected history rows, a history page or a pages bundle")
    if require_track:
        for row in rows:
            if isinstance(row, dict):
                _scope(row, kind, accounts)
            if not _declares_track(row, kind):
                raise _Stop("history_track_unidentified")
    yield rows


def _discover_exports(root, kind, max_pages):
    # Each location denotes a distinct export set; never combine different runs by recency.
    folders = [root/"history"/kind, root/kind/"history"]
    bundles = [root/f"history-{kind}.json", root/f"{kind}-history.json", root/"history"/f"{kind}.json",
               *(folder/"history.json" for folder in folders)]
    groups = []
    for path in bundles + folders:
        if not path.resolve().is_relative_to(root):
            raise ValueError("History export location leaves the configured directory")
    groups.extend([[p] for p in bundles if p.is_file()])
    for folder in folders:
        if not folder.is_dir():
            continue
        numbered = {}
        for path in folder.iterdir():
            marker = re.fullmatch(r"(?:page|history)[-_]?([0-9]{1,9})\.json", path.name, re.I)
            if marker:
                ordinal = int(marker[1])
                if ordinal in numbered:
                    raise _Stop("ambiguous_history_exports")
                numbered[ordinal] = path
        if numbered:
            groups.append([numbered[n] for n in sorted(numbered)[:max_pages + 1]])
    if not groups:
        fallback = root/"history.json"
        if not fallback.is_file():
            raise _Stop("no_history_exports")
        return [fallback]
    if len(groups) != 1:
        raise _Stop("ambiguous_history_exports")
    return groups[0]


def find_saved_history(root, files=None, *, kind, task_id=None, answer_version=None, title=None, max_pages=12):
    """Read named exports from the same account and track. Never infer absence from a limited scan."""
    evidence = _Evidence(kind, task_id, answer_version, title, max_pages)
    root = Path(root).resolve(strict=True)
    automatic = files is None
    seen = set()
    try:
        if files is None:
            files = _discover_exports(root, kind, max_pages)
        elif isinstance(files, (str, Path)):
            files = [files]
        if not isinstance(files, (list, tuple)) or not files:
            raise ValueError("Supply one same-track history bundle or a list of page files")
        for name in files:
            if not isinstance(name, (str, Path)) or str(name).startswith(("//", "\\\\")) or "://" in str(name):
                raise ValueError("Expected a local history export")
            path = (root / name).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() != ".json":
                raise ValueError("Expected a JSON history export inside the configured directory")
            if path in seen:
                continue
            if len(seen) >= MAX_PAGES:
                raise _Stop("file_limit")
            seen.add(path)
            with path.open("rb") as stream:
                raw = stream.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("History export exceeds 4 MiB")
            # A generic history.json chosen automatically has no track information in its path.
            # An explicitly chosen file or a track-named export already supplies that context.
            require_track = automatic and name == root / "history.json"
            for rows in _export_pages(json.loads(raw.decode("utf-8-sig")), kind, evidence.accounts,
                                      require_track=require_track):
                evidence.add(rows)
                if evidence.pages >= max_pages:
                    raise _Stop("page_limit")
    except _Stop as exc:
        return evidence.result(True, str(exc))
    return evidence.result(True, "end_of_exports")


def _labels(row):
    return set(page_lines((row,)))


def _under(ref, prefix):
    return not prefix or ref == prefix or ref.startswith(prefix + ".")


def _click_ref(nodes, labels, allowed=None, prefix=""):
    """Use a labeled control or its narrowly labeled clickable parent."""
    allowed = labels if allowed is None else allowed
    targets = set()
    found = False
    for ref, row in nodes.items():
        if not _under(ref, prefix) or not (_labels(row) & labels):
            continue
        found = True
        if not row.get("enabled") or row.get("password"):
            continue
        while ref and _under(ref, prefix):
            control = nodes.get(ref, {})
            if control.get("clickable"):
                children = [r for k, r in nodes.items() if _under(k, ref)]
                captions = set(page_lines(children))
                if control.get("enabled") and not any(r.get("password") for r in children) and captions <= allowed | ARROWS:
                    targets.add(ref)
                break
            ref = ref.rpartition(".")[0]
    if len(targets) > 1:
        raise _Stop("ambiguous_navigation")
    return next(iter(targets), None), found


def _scroll_ref(nodes, section=""):
    nested, ancestors = [], []
    for ref, row in nodes.items():
        if not (row.get("scrollable") and row.get("enabled")) or row.get("password") or "Horizontal" in row.get("class", ""):
            continue
        if _under(ref, section):
            nested.append(ref)
        elif section and _under(section, ref):
            ancestors.append(ref)
    matches = nested or ancestors
    if len(matches) != 1:
        raise _Stop("ambiguous_history_list" if matches else "no_history_pagination")
    return matches[0]


def _attempt_keys(nodes, region):
    return {(str(r["taskId"]), r["ansVersion"]) for r in _visible_rows(nodes, region)
            if type(r["taskId"]) in (int, str) and type(r["ansVersion"]) is int}


def _scroll_context(nodes, window, ref, section):
    region = section if section and not _under(ref, section) else ref
    row = nodes[ref]
    name = str(row.get("id", "")).rsplit("/", 1)[-1].casefold()
    return window, ref, region, name, row.get("class"), _attempt_keys(nodes, region)


def _continued_section(nodes, window, context):
    previous_window, ref, region, name, cls, keys = context
    row = nodes.get(ref, {})
    if window != previous_window or not (row.get("scrollable") and row.get("enabled")):
        return None
    if row.get("class") != cls or str(row.get("id", "")).rsplit("/",1)[-1].casefold() != name:
        return None
    # A disappearing non-sticky heading is safe only with the same history-specific list
    # or an actual overlapping attempt in the same list and window.
    named_list = ("history" in name and ("list" in name or "recycler" in name))
    if named_list or (keys and keys & _attempt_keys(nodes, region)):
        return region
    return None


def _screen(client, kind, entered, wait=0, context=None):
    view = client.observe_visible(full=True, wait_ms=wait)
    if (view.get("display_id", 0) != client.display_id or view.get("truncated") is not False
            or not view.get("snapshot_id") or view.get("window") is None):
        raise _Stop("unusable_snapshot")
    nodes = client.nodes
    lines = page_lines(nodes.values())
    labels = set(lines)
    tracks = {side for side, marks in TRACK.items() if marks & labels}
    for row in nodes.values():
        if row.get("selected") or row.get("checked"):
            for label, side in (("听力","listen"), ("口语","speak")):
                if label in _labels(row):
                    tracks.add(side)
    if tracks and tracks != {kind}:
        raise _Stop("scope_mismatch")
    home = bool(tracks and (HOME & labels or any(t.startswith("本周进度") for t in lines)))
    headings = [ref for ref, row in nodes.items() if _labels(row) & HEADINGS]
    if not headings and context:
        region = _continued_section(nodes, view["window"], context)
        if region is None:
            raise _Stop("history_page_not_identified")
        return view["snapshot_id"], view["window"], False, region, tuple(lines)
    if not home and (not headings or not (tracks or entered)):
        raise _Stop("history_page_not_identified")
    section = ""
    if home and headings:
        if len(headings) != 1:
            raise _Stop("ambiguous_history_section")
        section = headings[0].rpartition(".")[0]
        if (not section or HOME & set(page_lines(r for k,r in nodes.items() if _under(k,section)))):
            section = headings[0]
    return view["snapshot_id"], view["window"], home, section, tuple(lines)


def _visible_rows(nodes, section):
    """Pair identifiers only within one visible record, never across adjacent list items."""
    grouped = {}
    for ref, row in nodes.items():
        values = page_lines((row,))
        if not _under(ref, section) or not values:
            continue
        owner, group = ref, ref
        while group and group != "0" and _under(group, section):
            parent = group.rpartition(".")[0]
            row_id = str(nodes.get(group, {}).get("id", "")).rsplit("/", 1)[-1].lower()
            parent_class = str(nodes.get(parent, {}).get("class", ""))
            if (parent_class.endswith(("ListView", "RecyclerView"))
                    or row_id in {"history_item", "item_history", "history_record", "history_row", "training_record_item"}):
                owner = group
                break
            group = parent
        grouped.setdefault(owner, []).extend(values)
    records = []
    for values in grouped.values():
        explicit = []
        for value in values:
            if value.startswith("{") and len(value) <= 4096:
                try:
                    row = json.loads(value)
                except ValueError:
                    continue
                if isinstance(row, dict) and "taskId" in row and "ansVersion" in row and row not in explicit:
                    explicit.append(row)
        if explicit:
            records.extend(explicit)
            continue
        text = "\n".join(values)
        ids, versions = set(KEY.findall(text)), set(VERSION.findall(text))
        if len(ids) == len(versions) == 1:
            records.append({"taskId": ids.pop(), "ansVersion": int(versions.pop())})
    return records


def find_live_history(client, *, kind, title=None, task_id=None, answer_version=None, max_pages=12, guard=None):
    """Navigate only the requested side's visible history. Unknown input outcomes stop the scan."""
    evidence = _Evidence(kind, task_id, answer_version, title, max_pages)
    pages, home_views = set(), set()
    entered = False
    previous = None
    expected_window = None
    context = None
    attempted_open = False
    try:
        while True:
            for wait in (0, 150, 350, 750):
                try:
                    snapshot, window, home, section, lines = _screen(client, kind, entered, wait, context)
                except _Stop as exc:
                    if previous is None or str(exc) != "history_page_not_identified" or wait == 750:
                        raise
                    continue
                if expected_window is not None and expected_window != window:
                    raise _Stop("window_changed")
                stamp = (home, lines)
                if stamp != previous:
                    break
            else:
                raise _Stop("page_unchanged")
            nodes = client.nodes
            action, ref = "click", None
            opening = False
            if home:
                if section and not attempted_open:
                    ref, _ = _click_ref(nodes, HEADINGS, prefix=section)
                    if ref is None:
                        more = {"查看全部", "查看更多", "更多历史训练"}
                        ref, _ = _click_ref(nodes, more, allowed=HEADINGS | more, prefix=section)
                    if ref is not None:
                        attempted_open = True
                        opening = True
                if section and ref is None:
                    if attempted_open:
                        raise _Stop("history_entry_unconfirmed")
                    if stamp in pages:
                        raise _Stop("page_repeated")
                    pages.add(stamp)
                    # Some app versions show records as an inline section on the track homepage.
                    subset = {k:r for k,r in nodes.items() if _under(k,section)}
                    evidence.add(_visible_rows(nodes, section), page_lines(subset.values()))
                elif not section and attempted_open:
                    raise _Stop("history_entry_unconfirmed")
                elif not section:
                    if stamp in home_views or len(home_views) >= 4:
                        raise _Stop("home_navigation_limit")
                    home_views.add(stamp)
            else:
                if stamp in pages:
                    raise _Stop("page_repeated")
                pages.add(stamp)
                scope = (r for k,r in nodes.items() if _under(k,section))
                evidence.add(_visible_rows(nodes, section), page_lines(scope))
            if ref is None:
                if evidence.pages >= max_pages:
                    raise _Stop("page_limit")
                subset = {k:r for k,r in nodes.items() if _under(k,section)} if section else nodes
                if (not home or section) and END.intersection(page_lines(subset.values())):
                    raise _Stop("end_of_history")
                if not home or section:
                    ref, found = _click_ref(nodes, NEXT, prefix=section)
                    if found and ref is None:
                        raise _Stop("page_control_unavailable")
                if ref is None:
                    action, ref = "scroll_forward", _scroll_ref(nodes, section)
            if client.display_id and guard is None:
                raise _Stop("display_guard_required")
            if guard is not None:
                try:
                    guard()
                except (OSError, RuntimeError, ValueError) as exc:
                    raise _Stop("display_guard_failed") from exc
            context = _scroll_context(nodes,window,ref,section) if action == "scroll_forward" and (not home or section) else None
            dispatch = getattr(client, action, None)
            if not callable(dispatch):
                raise _Stop("scroll_forward_unavailable")
            try:
                receipt = dispatch(snapshot, ref)
            except (OSError, RuntimeError, ValueError) as exc:
                unavailable = str(exc) in ("unknown_method", "scroll_forward_unavailable", "scroll_unavailable")
                raise _Stop("scroll_forward_unavailable" if action == "scroll_forward" and unavailable else "navigation_unconfirmed") from exc
            if not isinstance(receipt, dict) or receipt.get("dispatched") is not True:
                raise _Stop("navigation_unconfirmed")
            entered = True
            previous = stamp
            expected_window = None if opening else window
    except _Stop as exc:
        return evidence.result(False, str(exc))
    except (OSError, RuntimeError):
        return evidence.result(False, "observation_unavailable")
