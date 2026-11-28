"""Read cached U-campus UI and verified research notes via CLI or stdio MCP."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

from history_pages import MAX_PAGES, find_saved_history
from lesson_status import history_match, weekly_fields, weekly_ui
from task_discovery import TRACKS, inspect_card

BASE = Path(__file__).resolve().parent
MAX_BYTES = 4 * 1024 * 1024
PACKAGE = "cn.unipus.cloud"
PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def cached_file(root, name, suffixes):
    if str(name).startswith(("//", "\\\\")) or "://" in str(name):
        raise ValueError("Expected a local file in the configured UI directory")
    root = Path(root).resolve(strict=True)
    path = (root / name).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() not in suffixes:
        raise ValueError("Expected a supported file inside the configured UI directory")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Snapshot exceeds the 4 MiB limit")
    return path, raw.decode("utf-8-sig")


def read_ui(root, name):
    path, text = cached_file(root, name, {".xml"})
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("Oversized XML or DTD/entity declarations are not supported")
    tree = ET.fromstring(text)
    if tree.tag != "hierarchy":
        raise ValueError("Expected an Android UI hierarchy")
    nodes = list(tree.iter("node"))
    if not any(n.get("package") == PACKAGE for n in nodes):
        raise ValueError("This snapshot is not U-campus")
    elements = {}
    for index, node in enumerate(nodes):
        a = node.attrib
        if a.get("package") != PACKAGE:
            continue
        flags = [k for k in ("clickable", "long-clickable", "scrollable", "checkable", "checked", "selected", "focused") if a.get(k) == "true"]
        if a.get("enabled") == "false":
            flags.append("disabled")
        secret = a.get("password") == "true"
        if not any(a.get(k) for k in ("text", "content-desc", "hint")) and not flags and not secret:
            continue
        row = {}
        for source, target in (("text", "text"), ("content-desc", "description"), ("hint", "hint")):
            if a.get(source):
                row[target] = "[redacted]" if secret else a[source]
        if secret:
            flags.append("password")
        bounds = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", a.get("bounds", ""))
        if bounds:
            row["bounds"] = [int(v) for v in bounds.groups()]
        if flags:
            row["flags"] = flags
        if a.get("resource-id"):
            row["id"] = a["resource-id"].removeprefix(PACKAGE + ":id/")
        elements[str(index)] = row
    return {
        "source": path.name,
        "modified_utc": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        "cached": True,
        "rotation": tree.get("rotation"),
        "viewport": nodes[0].get("bounds") if nodes else None,
        "elements": elements,
    }


def brief(root, xml="latest-ui.xml", previous=None):
    current = read_ui(root, xml)
    if previous is None:
        return current
    before = read_ui(root, previous)
    if (before["rotation"], before["viewport"]) != (current["rotation"], current["viewport"]):
        current["reset"] = "viewport_changed"
        return current
    old, new = before["elements"], current.pop("elements")
    updated = {ref: row for ref, row in new.items() if old.get(ref) != row}
    removed = [ref for ref in old if ref not in new]
    return {**current, "base": before["source"], "base_modified_utc": before["modified_utc"],
            "unchanged": not updated and not removed, "updated": updated, "removed": removed}


def lookup(query=""):
    if len(query) > 200:
        raise ValueError("Query is limited to 200 characters")
    data = json.loads((BASE / "findings.json").read_text(encoding="utf-8-sig"))
    hits = [item for item in data["findings"] if query.casefold() in encode(item).casefold()]
    return {"apk": data["apk"], "findings": hits, "runtime_verified": False}


def saved_result(path, result):
    return {"source": path.name, "cached": True,
            "modified_utc": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(), **result}


def saved_page(root, file):
    """Read a full saved page in traversal order, or the counters from a status export."""
    if Path(file).suffix.lower() == ".xml":
        view = read_ui(root, file)
        return {k: view[k] for k in ("source", "cached", "modified_utc")}, view["elements"].values(), None
    path, text = cached_file(root, file, {".json"})
    data = json.loads(text)
    source = saved_result(path, {})
    if isinstance(data, list):
        return source, data, None
    if not isinstance(data, dict):
        raise ValueError("Expected an app snapshot or a single track's platform status")
    if data.get("truncated") or data.get("package", PACKAGE) != PACKAGE or any(k in data for k in ("base", "updated", "removed")):
        raise ValueError("Use a complete U-campus snapshot")
    nodes = data.get("nodes", data.get("elements"))
    if isinstance(nodes, dict):
        return source, nodes.values(), None
    if isinstance(nodes, list):
        return source, nodes, None
    fields = [r for r in (data, *(data.get(k) for k in ("value", "data", "payload", "result")))
              if isinstance(r, dict) and ("weekDoneTaskCount" in r or "weekFrequency" in r)]
    return source, None, fields[0] if len(fields) == 1 else {}


def weekly(root, file):
    source, nodes, fields = saved_page(root, file)
    return source | (weekly_ui(nodes) if nodes is not None else {**weekly_fields(fields), "kind": None})


def discover(root, file, kind=None):
    """Read the saved page's current card and remaining count, scoped to the requested track."""
    if kind is not None and kind not in TRACKS:
        raise ValueError("Choose listen or speak")
    source, nodes, _ = saved_page(root, file)
    if nodes is None:
        raise ValueError("Task discovery requires a saved U-campus app page with visible card text")
    card = inspect_card(nodes)
    actual = card["weekly"]["kind"]
    if kind is not None and actual is not None and actual != kind:
        card.update(status="track_mismatch", task=None, remaining=None)
    return source | card


def history(root, file, task_id, answer_version):
    path, text = cached_file(root, file, {".json"})
    data = json.loads(text)
    page = data.get("value", data) if isinstance(data, dict) else data
    rows = page.get("list") if isinstance(page, dict) else page
    return saved_result(path, history_match(rows, task_id, answer_version))


TOOLS = [
    {"name": "ucampus_cached_ui", "description": "Read saved U-campus XML as text/button state, or return changes versus an explicit older XML. Cached evidence only; never captures or controls a phone. References are valid only in these snapshots.",
     "inputSchema": {"type": "object", "properties": {"xml": {"type": "string", "default": "latest-ui.xml"}, "previous": {"type": "string"}}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "ucampus_findings", "description": "Search locally verified APK/Mika research, evidence locations and unverified limitations. Does not call course APIs or expose login data.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "default": ""}}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "ucampus_weekly", "description": "Read weekly counts from one saved app XML, full UI JSON or platform status export.",
     "inputSchema": {"type": "object", "properties": {"file": {"type": "string"}}, "required": ["file"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "ucampus_history", "description": "Look for the exact task and answer version in the current account and track's saved history. A miss is inconclusive.",
     "inputSchema": {"type": "object", "properties": {"file": {"type": "string"}, "task_id": {"type": "string"},
                     "answer_version": {"type": "integer", "minimum": 1}}, "required": ["file", "task_id", "answer_version"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "ucampus_discover", "description": "Read this week's training title, visible entry label and remaining count from a saved U-campus home page (XML or full UI JSON).",
     "inputSchema": {"type": "object", "properties": {"file": {"type": "string"},
                     "kind": {"type": "string", "enum": list(TRACKS)}}, "required": ["file"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "ucampus_history_pages", "description": "Check an exact task_id and answer_version across ordered saved history exports for one account and track. Supply files or discover the track's named history exports under the configured directory. A title alone is a lead.",
     "inputSchema": {"type": "object", "properties": {"kind": {"type": "string", "enum": list(TRACKS)},
                     "files": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                     "task_id": {"type": "string"}, "answer_version": {"type": "integer", "minimum": 1},
                     "title": {"type": "string"}, "max_pages": {"type": "integer", "minimum": 1, "maximum": MAX_PAGES, "default": 12}},
                     "required": ["kind"], "anyOf": [{"required": ["task_id", "answer_version"]}, {"required": ["title"]}],
                     "dependentRequired": {"task_id": ["answer_version"], "answer_version": ["task_id"]}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
]


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def valid_argument(spec, value):
    if type(value) is not {"string": str, "integer": int, "array": list}[spec["type"]]:
        return False
    if "enum" in spec and value not in spec["enum"]:
        return False
    if spec["type"] == "array":
        return len(value) >= spec.get("minItems", 0) and all(valid_argument(spec["items"], item) for item in value)
    return True


def dispatch(request, root):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return rpc_error(None, -32600, "Invalid request")
    if "id" not in request:
        return None
    request_id, method = request["id"], request["method"]
    if type(request_id) not in (str, int):
        return rpc_error(None, -32600, "Invalid request id")
    params = request.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(request_id, -32602, "Parameters must be an object")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if isinstance(version, str) and version in PROTOCOLS else "2025-11-25",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "ucampus-readonly", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        if params.get("cursor"):
            return rpc_error(request_id, -32602, "No continuation cursor exists")
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        tool = next((t for t in TOOLS if t["name"] == name), None)
        if not tool or not isinstance(args, dict):
            return rpc_error(request_id, -32602, "Unknown tool or invalid arguments")
        schema = tool["inputSchema"]
        if set(schema.get("required", [])) - args.keys() or any(
            k not in schema["properties"] or not valid_argument(schema["properties"][k], v)
            for k, v in args.items()
        ):
            return rpc_error(request_id, -32602, "Unknown tool or invalid arguments")
        try:
            if name == "ucampus_findings":
                value = lookup(**args)
            else:
                handler = {"ucampus_cached_ui": brief, "ucampus_weekly": weekly, "ucampus_history": history,
                           "ucampus_discover": discover, "ucampus_history_pages": find_saved_history}[name]
                value = handler(root, **args)
            result = {"content": [{"type": "text", "text": encode(value)}], "isError": False}
        except (ValueError, OSError, ET.ParseError) as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    else:
        return rpc_error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(root):
    # shortcut: bounded synchronous local reads only; use the MCP SDK if adding remote or long-running tools.
    while raw := sys.stdin.buffer.readline(MAX_BYTES + 1):
        if len(raw) > MAX_BYTES:
            print(encode(rpc_error(None, -32700, "Message too large")), flush=True)
            return
        try:
            result = dispatch(json.loads(raw), root)
        except (ValueError, UnicodeError):
            result = rpc_error(None, -32700, "Invalid JSON")
        if result is not None:
            print(encode(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ui-dir", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="stdio MCP; no network listener")
    ui = commands.add_parser("ui", help="summarize existing XML only")
    ui.add_argument("xml", nargs="?", default="latest-ui.xml")
    ui.add_argument("--previous")
    find = commands.add_parser("find", help="search static findings")
    find.add_argument("query", nargs="?", default="")
    week = commands.add_parser("weekly", help="read a saved weekly page or status export")
    week.add_argument("file")
    card = commands.add_parser("discover", help="find the current training card on a saved weekly page")
    card.add_argument("file")
    card.add_argument("--kind", choices=TRACKS)
    attempt = commands.add_parser("history", help="check a saved history page for an exact attempt")
    attempt.add_argument("file")
    attempt.add_argument("--task-id", required=True)
    attempt.add_argument("--answer-version", required=True, type=int)
    pages = commands.add_parser("history-pages", help="check named or auto-discovered history exports for one track")
    pages.add_argument("files", nargs="*", help="ordered JSON pages or a pages bundle within --ui-dir")
    pages.add_argument("--kind", required=True, choices=TRACKS)
    pages.add_argument("--task-id")
    pages.add_argument("--answer-version", type=int)
    pages.add_argument("--title")
    pages.add_argument("--max-pages", type=int, default=12)
    args = parser.parse_args()
    root = args.ui_dir.resolve(strict=True)
    if not root.is_dir():
        parser.error("--ui-dir must be a directory")
    if args.command == "serve":
        serve(root)
    else:
        try:
            if args.command == "ui":
                result = brief(root, args.xml, args.previous)
            elif args.command == "weekly":
                result = weekly(root, args.file)
            elif args.command == "discover":
                result = discover(root, args.file, args.kind)
            elif args.command == "history":
                result = history(root, args.file, args.task_id, args.answer_version)
            elif args.command == "history-pages":
                result = find_saved_history(root, args.files or None, kind=args.kind, task_id=args.task_id,
                                            answer_version=args.answer_version, title=args.title, max_pages=args.max_pages)
            else:
                result = lookup(args.query)
            print(encode(result))
        except (ValueError, OSError, ET.ParseError) as exc:
            parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
