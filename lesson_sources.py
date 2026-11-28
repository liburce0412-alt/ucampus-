"""Find materials belonging to one visible U-campus lesson or a local lesson export."""
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
from html.parser import HTMLParser
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata
import wave
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from lesson_material import CAPTIONS, DEMUXERS, MAX_SUBTITLE_BYTES, subtitle_cues
from lesson_status import page_lines


TRACKS = {"listen": {"listen", "listening", "听力", "u听力", "听"},
          "speak": {"speak", "speaking", "oral", "口语", "u口语", "说"}}
ENGLISH = {"en", "eng", "english", "英语", "英文"}
LANG_TAGS = ENGLISH | {"zh", "zho", "chinese", "中文", "cn", "ja", "jp", "ko", "fr", "es"}
FORMATS = DEMUXERS.keys() | CAPTIONS
MEDIA_HOST = "birdflock.unipus.cn"
MAX_EXPORT = 2 * 1024 * 1024
MAX_MEDIA = 64 * 1024 * 1024
MAX_TEXT = 20000
EXPORT_NAMES = {"materials", "lessons", "catalog", "lesson", "contents", "paper", "lesson-materials"}
TRANSCRIPTS = {"原文", "原文内容", "听力原文", "录音原文", "视频原文", "对话原文", "听力材料", "字幕",
               "transcript", "audio transcript", "video transcript", "audio script", "subtitles"}
END_OF_TEXT = {"关闭", "收起原文", "隐藏原文", "返回", "下一题", "下一步", "提交", "选项", "题目", "问题",
               "查看答案", "答案解析", "开始答题", "播放", "重播", "练习", "听力", "口语", "档案", "首页",
               "开始训练", "继续训练", "听力训练", "口语训练", "历史训练", "while-listening", "pre-listening",
               "关闭原文", "收起字幕", "关闭字幕", "隐藏字幕", "questions", "options", "submit", "next", "close",
               "back", "hide transcript", "close transcript", "hide subtitles", "close subtitles"}
LINK_LABELS = {"本课音频", "本课视频", "音频地址", "视频地址", "字幕地址", "字幕链接", "材料链接",
               "audio url", "video url", "subtitle url", "lesson media", "lesson subtitle"}
BODY_IDS = {"transcriptbody", "transcriptcontent", "transcripttext", "originaltext", "audiotranscript"}
LINK_IDS = {"audiourl", "audiolink", "videourl", "videolink", "subtitleurl", "subtitlelink", "lessonmediaurl"}
QUESTION = re.compile(r"^(?:第\s*\d+\s*题|(?:question|q)\s*\d+\b|(?:[A-H]|\d+)[.、)]\s*|"
                      r"listen (?:again |and |to .* and )?(?:choose|select|answer|complete|fill)\b)", re.I)


def _name(value):
    return " ".join(unicodedata.normalize("NFC", value).split()) if isinstance(value, str) else ""


def _track(value):
    value = _name(value).casefold()
    return next((k for k, aliases in TRACKS.items() if value in aliases), None)


def _id(record):
    value = record.get("taskId", record.get("task_id"))
    return str(value).strip() if type(value) in (str, int) else ""


def _first(record, names):
    return next((record[key] for key in names if key in record and record[key] is not None), None)


def _identity(task):
    if not isinstance(task, dict):
        raise ValueError("Expected a lesson with a track and title")
    kind, title = _track(task.get("kind")), _name(task.get("title"))
    if not kind or not title or len(title) > 500:
        raise ValueError("An exact listening or speaking lesson title is required")
    return kind, title, _id(task)


class _Text(HTMLParser):
    blocks = {"p", "div", "br", "li", "tr", "h1", "h2", "h3"}
    hidden = {"script", "style", "head", "noscript", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.depth = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.depth += 1
        if not self.depth and tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.depth = max(0, self.depth - 1)
        if not self.depth and tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.depth:
            self.parts.append(data)


def _body(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    parser = _Text()
    try:
        parser.feed(value)
        parser.close()
    except (AssertionError, ValueError):
        return ""
    text = re.sub(r"https://birdflock\.unipus\.cn/[^\s<>]+", "", "".join(parser.parts), flags=re.I)
    lines = (_name(line) for line in text.splitlines())
    return "\n".join(line for line in lines if line and not line.startswith(("https://", "http://")))


def _visible(lines, title):
    bodies = []
    for i, line in enumerate(lines):
        # A button to open the transcript does not itself contain lesson evidence.
        first, sep, inline = line.replace("：", ":", 1).partition(":")
        if _name(first).casefold() not in TRANSCRIPTS:
            continue
        if (first.casefold() in {"字幕", "subtitles"} and not inline.strip()
                and not any(s.casefold() in {"关闭字幕", "收起字幕", "隐藏字幕", "hide subtitles", "close subtitles"}
                            for s in lines)):
            continue
        texts = [inline.strip()] if sep and inline.strip() else []
        for pos, later in enumerate(lines[i + 1:], i + 1):
            text = _name(later)
            label = text.rstrip(":：").strip().casefold()
            option_next = pos + 1 < len(lines) and re.match(r"^[A-H](?:[.、)]|$)", lines[pos + 1], re.I)
            if (label in TRANSCRIPTS | END_OF_TEXT | LINK_LABELS or (len(label) == 1 and label in "abcdefgh") or QUESTION.match(text)
                    or (option_next and (text.endswith(("?", "？", ":","：")) or "___" in text)) or text == title
                    or re.fullmatch(r"\d{1,2}:\d{2}(?:\s*/\s*\d{1,2}:\d{2})?", text)):
                break
            texts.append(text)
        body = _body("\n".join(texts))
        if body and len(body) <= MAX_TEXT and body not in bodies:
            bodies.append(body)
    return bodies[0] if len(bodies) == 1 else ""


def _local(path):
    value = os.fspath(path)
    if not isinstance(value, str) or not value or value.startswith(("\\\\", "//")) or "://" in value:
        raise ValueError("Expected a local filesystem path")
    resolved = Path(value).resolve()
    if str(resolved).startswith(("\\\\", "//")):
        raise ValueError("Expected a local filesystem path")
    return resolved


def _within(path, root):
    try:
        path = _local(path)
        return path if path.is_relative_to(root) and path.is_file() else None
    except (OSError, ValueError, RuntimeError):
        return None


def _url(value):
    if not isinstance(value, str) or len(value) > 8192 or "\\" in value or any(ord(c) <= 32 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname != MEDIA_HOST or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment):
            return None
        path = unquote(parsed.path)
        if "\\" in path or ".." in path.split("/"):
            return None
        suffix = Path(path).suffix.lower()
        return suffix if suffix in FORMATS else None
    except ValueError:
        return None


@dataclass(frozen=True)
class _Asset:
    value: str
    suffix: str
    remote: bool
    english: bool = False


@dataclass
class _Material:
    attempt: str
    texts: list = field(default_factory=list)
    assets: set = field(default_factory=set)
    pairs: set = field(default_factory=set)
    declared: bool = True
    section: str = ""
    version: str = ""


def _asset(value, base, root, language=""):
    if not isinstance(value, str):
        return None
    language = _name(language).casefold().replace("_", "-").split("-")[0]
    if language in {"", "und"}:
        filename = value.partition("?")[0].rsplit("/", 1)[-1]
        _, language = _stem(Path(unquote(filename)))
    if language and language not in ENGLISH:
        return None
    english = language in ENGLISH
    if suffix := _url(value):
        return _Asset(value, suffix, True, english)
    if not base or value.startswith(("\\\\", "//")) or "://" in value or not value.strip():
        return None
    path = _within(base / value, root)
    if path and (suffix := path.suffix.lower()) in FORMATS:
        return _Asset(str(path), suffix, False, english)
    return None


def _resources(content, material, base, root):
    if not isinstance(content, dict):
        return
    if text := _body(content.get("text")):
        material.texts.append(text)
    media, subs = set(), set()
    for key in ("path", "src", "url", "audio", "video", "audioPath", "videoPath", "audioUrl", "videoUrl", "material"):
        value = content.get(key)
        if isinstance(value, dict):
            value = _first(value, ("path", "url", "src"))
        data = _asset(value, base, root)
        if data:
            (subs if data.suffix in CAPTIONS else media).add(data)
    subtitles = content.get("subtitles", content.get("subtitle", []))
    for item in subtitles if isinstance(subtitles, list) else [subtitles]:
        if isinstance(item, dict):
            value, lang = _first(item, ("path", "url", "src")), _first(item, ("language", "lang", "locale"))
        else:
            value, lang = item, ""
        data = _asset(value, base, root, lang)
        if data and data.suffix in CAPTIONS:
            subs.add(data)
    material.assets.update(subs | media)
    if len(media) == 1:
        material.pairs.update((sub.value, next(iter(media)).value) for sub in subs)


def _records(data, identity, base, root, inherited, depth=0, version=""):
    if depth > 6:
        return
    if isinstance(data, list):
        for row in data:
            yield from _records(row, identity, base, root, inherited, depth + 1, version)
        return
    if not isinstance(data, dict):
        return
    kind = _track(_first(data, ("kind", "track", "flowType", "skill"))) or inherited[0]
    title = _name(_first(data, ("paperTitle", "taskTitle", "title", "taskName", "paperName"))) or inherited[1]
    attempt = _id(data) or inherited[2]
    if type(data.get("ansVersion")) in (int, str):
        version = str(data["ansVersion"]).strip()
    if kind == identity[0] and title == identity[1]:
        material = _Material(attempt, version=version)
        transcript = data.get("transcript")
        _resources({**{k: data[k] for k in ("material", "subtitle", "subtitles", "audio", "video") if k in data},
                    "text": transcript.get("text") if isinstance(transcript, dict) else transcript}, material, base, root)
        for key in ("contents", "parts"):
            contents = data.get(key)
            if not isinstance(contents, list):
                continue
            for content in contents:
                if not isinstance(content, dict):
                    continue
                label = _name(_first(content, ("partTitle", "sectionTitle", "trackTitle", "clipTitle", "title")))
                if label and label != title:
                    clip = _Material(attempt, section=label, version=version)
                    _resources(content, clip, base, root)
                    if isinstance(content.get("contents"), list):
                        for paragraph in content["contents"]:
                            _resources(paragraph, clip, base, root)
                    clip.texts = [t for t in clip.texts if t not in {label, title} and not QUESTION.match(t)]
                    if clip.texts or clip.assets:
                        yield clip
                elif key == "contents":
                    _resources(content, material, base, root)
        material.texts = [t for t in material.texts if t != title and not QUESTION.match(t)
                          and not ("options" in data and t.endswith(("?", "？")))]
        if material.texts or material.assets:
            yield material
        struct = data.get("q_qinst_struct")
        if isinstance(struct, str) and len(struct) <= MAX_EXPORT:
            try:
                struct = json.loads(struct)
            except ValueError:
                struct = None
        if isinstance(struct, dict):
            yield from _records(struct, identity, base, root, (kind, title, attempt), depth + 1, version)
    # Only explicit lesson envelopes are descended. Child questions and answer records are outside this source.
    for key in ("value", "data", "lesson", "lessons", "tasks", "materials", "list", "paper", "parts"):
        if isinstance(data.get(key), (dict, list)):
            yield from _records(data[key], identity, base, root, (kind, title, attempt), depth + 1, version)


@lru_cache(maxsize=32)
def _export(path, stamp):
    with path.open("rb") as stream:
        raw = stream.read(MAX_EXPORT + 1)
    if len(raw) > MAX_EXPORT:
        raise ValueError("Lesson export exceeds 2 MiB")
    return json.loads(raw.decode("utf-8-sig"))


def _stamp(path):
    st = path.stat()
    return st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino, st.st_ctime_ns


def _stem(path):
    parts = path.stem.rsplit(".", 1)
    lang = parts[-1].casefold().replace("_","-").split("-")[0] if len(parts) == 2 else ""
    if lang in LANG_TAGS:
        return _name(parts[0]), lang
    return _name(path.stem), ""


def _catalog(root, identity):
    kind, title, attempt = identity
    results = []
    root_side = _track(root.name)
    root_lesson = _name(root.name) == title and _track(root.parent.name) == kind
    def scan(directory, side, scoped):
        if not directory.resolve().is_relative_to(root):
            return
        bare = _Material("", declared=False)
        for path in directory.iterdir():
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                continue
            name = _name(path.name)
            if path.is_dir():
                if directory == root and not side and not scoped and _track(name) == kind:
                    scan(path, kind, False)
                elif not scoped and name == title:
                    scan(path, side, True)
                continue
            suffix = path.suffix.lower()
            stem, language = _stem(path)
            if suffix == ".json" and (stem.casefold() in EXPORT_NAMES or stem == title or (attempt and stem == attempt)):
                source = _within(path, root)
                if source and source.stat().st_size <= MAX_EXPORT:
                    try:
                        data = _export(source, _stamp(source))
                        results.extend(_records(data, identity, source.parent, root,
                                                (side, title if scoped or stem == title else None, "")))
                    except (ValueError, RecursionError, OSError):
                        continue
            elif side == kind and (scoped or stem == title):
                if suffix in FORMATS:
                    data = _asset(path.name, directory, root, language)
                    if data:
                        bare.assets.add(data)
                elif (suffix == ".txt" and (not language or language in ENGLISH)
                      and (stem == title or stem.casefold() in {"transcript", "原文", "听力原文"}) and _within(path, root)):
                    with path.open("rb") as stream:
                        raw = stream.read(4 * MAX_TEXT + 1)
                    if len(raw) <= 4 * MAX_TEXT:
                        try:
                            text = _body(raw.decode("utf-8-sig"))
                        except UnicodeError:
                            continue
                        if text:
                            results.append(_Material("", [text], declared=False))
        if bare.assets:
            results.append(bare)
    if root_side is None or root_side == kind:
        scan(root, kind if root_lesson else root_side, root_lesson)
    return results


class _CdnRedirect(HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        if not _url(target) or _url(target) != _url(req.full_url):
            raise ValueError("The lesson asset redirect left its supported media origin")
        return super().redirect_request(req, fp, code, msg, headers, target)


def _file_for(asset, identity, cache_dir, fetch):
    if not asset.remote:
        return asset.value
    if cache_dir is None:
        return None
    cache = _local(cache_dir)
    key = hashlib.sha256(json.dumps([*identity, asset.value], ensure_ascii=False).encode()).hexdigest()
    path = cache / (key + asset.suffix)
    limit = MAX_SUBTITLE_BYTES if asset.suffix in CAPTIONS else MAX_MEDIA
    if not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= limit:
        if asset.suffix not in CAPTIONS:
            return str(path)
        try:
            if subtitle_cues(path.read_bytes(), 0, float("inf")):
                return str(path)
        except (OSError, ValueError):
            pass
    if not fetch:
        return None
    cache.mkdir(parents=True, exist_ok=True)
    request = Request(asset.value, headers={"Accept-Encoding": "identity"})
    temporary = None
    deadline = time.monotonic() + 45
    try:
        with build_opener(_CdnRedirect()).open(request, timeout=8) as response:
            if _url(response.geturl()) != asset.suffix or response.status != 200:
                raise ValueError("The lesson asset was not returned")
            declared = response.headers.get("Content-Length")
            if ((declared is not None and not 0 < int(declared) <= limit)
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or "text/html" in response.headers.get("Content-Type", "").lower()):
                raise ValueError("Unexpected lesson asset size or type")
            with tempfile.NamedTemporaryFile(dir=cache, prefix=".asset-", delete=False) as output:
                temporary = Path(output.name)
                size = 0
                while block := response.read1(128 * 1024):
                    size += len(block)
                    if size > limit or time.monotonic() > deadline:
                        raise ValueError("Lesson asset exceeds download bounds")
                    output.write(block)
            if not size or (declared is not None and size != int(declared)):
                raise ValueError("Incomplete lesson asset")
        if asset.suffix in CAPTIONS and not subtitle_cues(temporary.read_bytes(), 0, float("inf")):
            raise ValueError("Lesson subtitle has no timed text")
        os.replace(temporary, path)
        return str(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def _unique(assets):
    if any(a.english for a in assets):
        assets = [a for a in assets if a.english]
    options = {a.value: a for a in assets}
    return list(options.values())


def _choose(records, identity, cache_dir, fetch, labels=(), selected_labels=(), version=""):
    ids = {r.attempt for r in records if r.attempt}
    requested = identity[2]
    if requested and requested in ids:
        records = [r for r in records if r.attempt == requested]
    elif ids and (requested or len(ids) > 1):
        return {"status": "ambiguous", "reason": "task_id_conflict"}
    versions = {r.version for r in records if r.version}
    if version and version in versions:
        records = [r for r in records if r.version == version]
    elif versions and (version or len(versions) > 1):
        return {"status": "ambiguous", "reason": "answer_version_conflict"}
    sections = {r.section for r in records if r.section}
    selected = sections.intersection(selected_labels) or sections.intersection(labels)
    if len(selected) == 1:
        records = [r for r in records if r.section in selected]
    elif sections:
        # A single exported part can still be the wrong part of this lesson.
        general = [r for r in records if r.declared and not r.section]
        if not general:
            return {"status": "ambiguous", "reason": "lesson_section_unconfirmed"}
        records = general
    def options(formats):
        declared = [a for r in records if r.declared for a in r.assets if a.suffix in formats]
        return _unique(declared or [a for r in records for a in r.assets if a.suffix in formats])
    subtitles, media = options(CAPTIONS), options(DEMUXERS)
    if len(media) > 1:
        return {"status": "ambiguous", "reason": "multiple_lesson_media"}
    text_records = [r for r in records if r.texts and r.declared] or records
    texts = {"\n".join(dict.fromkeys(r.texts)) for r in text_records if r.texts}
    if len(texts) == 1:
        text = next(iter(texts))
        if len(text) <= MAX_TEXT:
            return {"status": "available", "source": "lesson_text", "text_scope": "section" if selected else "lesson",
                    "text": text}
    pairs = set().union(*(r.pairs for r in records))
    failed, linked = False, False
    def get(asset):
        nonlocal failed, linked
        try:
            value = _file_for(asset, (*identity, version), cache_dir, fetch)
        except (OSError, ValueError, HTTPException):
            failed = True
            return None
        if value is None:
            linked = True
        return value
    if len(subtitles) == 1:
        sub = subtitles[0]
        if location := get(sub):
            if len(media) == 1 and not media[0].remote:
                track = media[0]
                if ((sub.value, track.value) in pairs or
                        (not sub.remote and Path(sub.value).parent == Path(track.value).parent
                         and _stem(Path(sub.value))[0] == _stem(Path(track.value))[0])):
                    return {"status": "available", "source": "lesson_media", "material": track.value, "subtitle": location}
            return {"status": "available", "source": "lesson_subtitle", "material": location}
    if len(media) == 1 and (location := get(media[0])):
        return {"status": "available", "source": "lesson_media", "material": location}
    if linked:
        return {"status": "linked", "source": "lesson_link"}
    if max(len(subtitles), len(media), len(texts)) > 1:
        return {"status": "ambiguous", "reason": "multiple_lesson_materials"}
    return {"status": "capture_needed", "reason": "asset_unavailable" if failed else "no_bound_material"}


def capture_receipt(path, uid, root=None):
    """Validate a completed UID recording and return its identity for later reuse."""
    path = _local(path)
    if (root is not None and not path.is_relative_to(_local(root))) or path.name != "capture.wav":
        raise ValueError("Capture outside the active run")
    receipts = []
    for name in ("ready.json", "result.json"):
        receipt_file = path.with_name(name).resolve(strict=True)
        if receipt_file.parent != path.parent:
            raise ValueError("Capture receipts must share the capture folder")
        with receipt_file.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("Invalid capture receipt size")
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            raise ValueError("Invalid capture receipt")
        receipts.append(receipt)
    ready, finished = receipts
    if (ready.get("mode") != "capture" or ready.get("uid") != uid or finished.get("uid", uid) != uid
            or finished.get("policy_released") is not True or finished.get("error") or finished.get("cleanup_warning")):
        raise ValueError("Missing UID-matched capture release receipt")
    with wave.open(str(path)) as wav:
        frames = wav.getnframes()
        if ((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, 16000, "NONE")
                or not frames or finished.get("bytes", frames * 2) != frames * 2):
            raise ValueError("Capture format or recorded length does not match its receipt")
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != 2:
            raise ValueError("Incomplete capture")
    stamp = hashlib.sha256(json.dumps([_stamp(path), receipts], sort_keys=True).encode()).hexdigest()
    return path, stamp


def _capture(capture, identity, uid, version):
    if not isinstance(capture, dict) or type(uid) is not int:
        return None
    try:
        capture_version = str(capture["ansVersion"]).strip() if type(capture.get("ansVersion")) in (str, int) else ""
        if _identity(capture) != identity or capture_version != version:
            return None
        path, _ = capture_receipt(capture["material"], uid)
        return {"status": "available", "source": "uid_capture", "material": str(path)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError, wave.Error):
        pass
    return None


def find_material(task, *, root=None, nodes=(), capture=None, cache_dir=None, fetch=False, uid=None, bound=False):
    """Find one task's evidence. Network reads require its existing CDN reference and fetch=True."""
    identity = _identity(task)
    records = []
    rows = [row for row in (nodes.values() if isinstance(nodes, dict) else nodes) if isinstance(row, dict)
            and not row.get("password") and "password" not in (row.get("flags") or [])
            and not row.get("editable") and row.get("visible") is not False
            and row.get("package", "cn.unipus.cloud") == "cn.unipus.cloud"]
    lines = [segment.strip() for row in page_lines(rows)
             for segment in row.splitlines() if segment.strip()]
    if bound or identity[1] in map(_name, lines):
        if text := _visible(lines, identity[1]):
            return {"status": "available", "source": "visible_transcript", "text_scope": "visible", "text": text}
        visible = _Material(identity[2])
        bodies = set()
        for row in rows:
            rid = str(row.get("id") or row.get("resource-id") or "").split("/")[-1]
            rid = re.sub("[^a-z]", "", rid.lower()).removeprefix("textview").removeprefix("tv")
            if rid in BODY_IDS:
                body = _body(row.get("text") or row.get("t") or row.get("description"))
                if body and len(body) <= MAX_TEXT and body.casefold() not in TRANSCRIPTS and body != identity[1]:
                    bodies.add(body)
            if rid in LINK_IDS:
                for key in ("text", "t", "description"):
                    if asset := _asset(row.get(key), None, None):
                        visible.assets.add(asset)
        if len(bodies) == 1:
            return {"status": "available", "source": "visible_transcript", "text_scope": "visible", "text": bodies.pop()}
        for i, line in enumerate(lines):
            label, _, link = line.replace("：", ":", 1).partition(":")
            if _name(label).casefold() in LINK_LABELS:
                value = link.strip() or (lines[i + 1] if i + 1 < len(lines) else "")
                if asset := _asset(value, None, None):
                    visible.assets.add(asset)
        if visible.assets:
            records.append(visible)
    if root is not None:
        try:
            directory = _local(root)
            if directory.is_dir():
                records.extend(_catalog(directory, identity))
            elif directory.is_file() and directory.suffix.lower() == ".json" and directory.stat().st_size <= MAX_EXPORT:
                base = directory.parent
                direct_track = _track(base.name)
                scoped_title = _name(base.name) == identity[1] and _track(base.parent.name) == identity[0]
                inherited = (identity[0] if scoped_title else direct_track,
                             identity[1] if scoped_title or _name(directory.stem) == identity[1] else None, "")
                records.extend(_records(_export(directory, _stamp(directory)), identity, base, base, inherited))
        except (OSError, ValueError, RecursionError):
            pass
    bound = bound or identity[1] in map(_name, lines)
    selected = {_name(s) for row in rows if row.get("selected") or row.get("checked")
                or "selected" in (row.get("flags") or []) for s in page_lines([row])}
    version = str(task["ansVersion"]).strip() if type(task.get("ansVersion")) in (str, int) else ""
    result = _choose(records, identity, cache_dir, fetch, {_name(s) for s in lines} if bound else (),
                     selected if bound else (), version)
    if result["status"] == "available":
        return result
    return _capture(capture, identity, uid, version) or result
