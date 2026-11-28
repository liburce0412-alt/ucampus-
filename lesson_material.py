"""Collect time-bounded listening evidence from one explicitly chosen local file."""
import html
import json
import math
from pathlib import Path
import re
import subprocess
import wave

import numpy as np


DEMUXERS = {".mp4": "mov", ".m4a": "mov", ".mov": "mov", ".m4v": "mov",
            ".mkv": "matroska", ".webm": "matroska", ".mp3": "mp3", ".aac": "aac",
            ".ogg": "ogg", ".opus": "ogg", ".flac": "flac", ".wav": "wav"}
CAPTIONS = {".srt", ".vtt"}
MAX_SUBTITLE_BYTES = 1024 * 1024
STAMP = r"(?:\d{2,}:)?\d{2}:[0-5]\d[.,]\d{3}"
TIMELINE = re.compile(rf"({STAMP})[ \t]+-->[ \t]+({STAMP})(?:[ \t].*)?")


def local_file(name, formats):
    if not isinstance(name, str) or not name or name.startswith(("\\\\", "//")) or "://" in name:
        raise ValueError("Provide a local file path")
    path = Path(name)
    if path.suffix.lower() not in formats:
        raise ValueError("Unsupported local material format")
    path = path.resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in formats or str(path).startswith(("\\\\", "//")):
        raise ValueError("Expected a regular local media or subtitle file")
    return path


def timestamp(value):
    parts = value.replace(",", ".").split(":")
    return sum(float(part) * 60 ** i for i, part in enumerate(reversed(parts)))


def subtitle_cues(raw, start, end):
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise ValueError("Subtitle exceeds 1 MiB")
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = block.strip().splitlines()
        if not lines or lines[0].split(" ", 1)[0] in {"WEBVTT", "NOTE", "STYLE", "REGION"}:
            continue
        for i, line in enumerate(lines[:2]):
            match = TIMELINE.fullmatch(line.strip())
            if match:
                left, right = map(timestamp, match.groups())
                body = " ".join(lines[i + 1:])
                body = " ".join(html.unescape(re.sub(r"<[^>]*>", "", body)).split())
                if body and left < right and left < end and right > start:
                    cues.append([left, right, body])
                break
    return sorted(cues, key=lambda cue: cue[0])


def _run(tool, args):
    result = subprocess.run([tool, "-v", "error", *args], capture_output=True, timeout=45)
    if result.returncode:
        raise ValueError(f"{tool} could not read this material")
    return result.stdout


def input_options(path):
    # Restrict the demuxer as well as the protocol so a renamed playlist cannot pull other files.
    return ["-protocol_whitelist", "file", "-max_streams", "64", "-f", DEMUXERS[path.suffix.lower()], "-i", str(path)]


def stream_index(streams, kind):
    candidates = [s for s in streams if s.get("codec_type") == kind]
    if kind == "subtitle":
        candidates = [s for s in candidates if s.get("codec_name") in {"subrip", "webvtt", "ass", "ssa", "mov_text", "text"}]
    def language(s):
        return s.get("tags", {}).get("language", "").lower().split("-")[0]
    english = [s for s in candidates if language(s) in {"en", "eng"}]
    if len(english) == 1:
        return english[0]["index"]
    if kind == "audio" and len(candidates) == 1 and language(candidates[0]) in {"", "und"}:
        return candidates[0]["index"]
    return None


def capture_cues(file, start, end):
    """Reuse only contiguous, already-transcribed chunks of the same UID capture."""
    with file.open("rb") as stream:
        raw = stream.read(MAX_SUBTITLE_BYTES + 1)
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise ValueError("Transcript exceeds 1 MiB")
    through = start
    cues = []
    for line in raw.splitlines():
        row = json.loads(line)
        left, duration = row["start"], row["seconds"]
        if type(left) not in (float, int) or type(duration) not in (float, int) or not (
            math.isfinite(left) and math.isfinite(duration) and left >= 0 and duration > 0
        ):
            raise ValueError("Invalid transcript chunk")
        right = left + duration
        if right <= start or left >= end:
            continue
        if left > through + 1 / 16000:
            return []
        through = max(through, right)
        for segment in row["segments"]:
            a, b, body = segment["start"], segment["end"], segment["text"].strip()
            if not math.isfinite(a) or not math.isfinite(b):
                raise ValueError("Invalid segment timestamps")
            a, b = max(a, left), min(b, right)
            if body and a < b and a < end and b > start:
                cues.append([a, b, body])
    if through < end - 1 / 16000:
        return []
    merged, last_by_text = [], {}
    for cue in sorted(cues, key=lambda c: c[0]):
        previous = last_by_text.get(cue[2])
        if previous and previous[1] > cue[0]:
            previous[1] = max(previous[1], cue[1])
        else:
            merged.append(cue)
            last_by_text[cue[2]] = cue
    return merged


def collect(material, start, seconds, *, subtitle=None, subtitle_offset=None, read_wav, transcribe, uid=None):
    if type(start) not in (int, float) or type(seconds) not in (int, float) or not (
        math.isfinite(start) and 0 <= start <= 86400 and 1 <= seconds <= 900
    ):
        raise ValueError("Use a finite local interval of 1..900 seconds")
    if subtitle_offset is not None and (subtitle is None or type(subtitle_offset) not in (int, float)
                                        or not math.isfinite(subtitle_offset)):
        raise ValueError("Subtitle offset needs a separate subtitle and a finite offset in seconds")
    path = local_file(material, DEMUXERS.keys() | CAPTIONS)
    end = start + seconds
    result = {"file": path.name, "interval": [start, end]}
    notices = []
    is_capture = path.name.casefold() == "capture.wav" and path.with_name("ready.json").is_file()
    if is_capture:
        with path.with_name("ready.json").open("rb") as stream:
            ready = json.loads(stream.read(8193))
        if not isinstance(ready, dict) or ready.get("mode") != "capture" or uid is None or ready.get("uid") != uid:
            raise ValueError("Capture identity does not match this worker")

    def from_cues(cues, source, name):
        if not cues:
            return None
        if sum(len(c[2]) for c in cues) > 20000:
            raise ValueError("Split this subtitle interval into smaller windows")
        cursor, gaps = start, []
        for left, right, _ in cues:
            if left > cursor:
                gaps.append([cursor, left])
            cursor = max(cursor, right)
        if cursor < end:
            gaps.append([cursor, end])
        return {**result, "source": source, "track": name, "cues": cues, "without_cues": gaps, "notices": notices}

    if is_capture and subtitle is not None and subtitle_offset is None:
        notices.append("subtitle_alignment_unknown")
    elif path.suffix.lower() in CAPTIONS or subtitle is not None:
        if path.suffix.lower() in CAPTIONS and subtitle is not None:
            raise ValueError("Provide a subtitle alone or alongside media")
        try:
            subpath = path if subtitle is None else local_file(subtitle, CAPTIONS)
            offset = subtitle_offset or 0
            with subpath.open("rb") as stream:
                cues = subtitle_cues(stream.read(MAX_SUBTITLE_BYTES + 1), start - offset, end - offset)
            if offset:
                cues = [[a + offset, b + offset, body] for a, b, body in cues]
            packet = from_cues(cues, "subtitle_file", subpath.name)
            if packet:
                if subtitle_offset is not None:
                    packet["subtitle_offset"] = subtitle_offset
                return packet
            notices.append("no_subtitle_cues_in_interval")
        except (OSError, ValueError):
            notices.append("subtitle_unreadable")
        if path.suffix.lower() in CAPTIONS:
            return {**result, "source": "unavailable", "notices": notices}

    transcript = path.with_name("transcript.jsonl")
    if is_capture and transcript.is_file():
        try:
            packet = from_cues(capture_cues(transcript, start, end), "capture_transcript", transcript.name)
            if packet:
                return packet
            notices.append("no_complete_transcript_for_interval")
        except (ValueError, OSError, TypeError, AttributeError, KeyError):
            notices.append("transcript_unreadable")

    def from_audio(data):
        if not len(data):
            return {**result, "source": "unavailable", "notices": [*notices, "no_audio_in_interval"]}
        text = transcribe(data)
        if not text.strip():
            return {**result, "source": "unavailable", "notices": [*notices, "no_speech_recognized"]}
        return {**result, "source": "local_asr", "audio_interval": [start, round(start + len(data) / 16000, 3)],
                "text": text, "notices": notices}

    if path.suffix.lower() == ".wav":
        try:
            data = read_wav(path, start, seconds)
        except (wave.Error, EOFError, ValueError):
            pass  # Compressed or non-PCM16 WAV: use the same decoder as other finalized media.
        else:
            return from_audio(data)

    options = input_options(path)
    info = _run("ffprobe", ["-show_entries", "stream=index,codec_type,codec_name:stream_tags=language",
                            "-of", "json", *options])
    streams = json.loads(info)["streams"]
    index = stream_index(streams, "subtitle")
    if index is not None:
        try:
            # Starting at the beginning retains a cue that starts before the requested interval.
            raw = _run("ffmpeg", ["-nostdin", *options, "-map", f"0:{index}", "-t", str(end),
                                   "-fs", str(MAX_SUBTITLE_BYTES + 1), "-f", "webvtt", "pipe:1"])
            packet = from_cues(subtitle_cues(raw, start, end), "embedded_subtitle", index)
            if packet:
                return packet
            notices.append("no_subtitle_cues_in_interval")
        except (ValueError, subprocess.TimeoutExpired):
            notices.append("subtitle_unreadable")
    index = stream_index(streams, "audio")
    if index is None:
        return {**result, "source": "unavailable", "notices": [*notices, "no_unique_english_audio"]}
    raw = _run("ffmpeg", ["-nostdin", "-ss", str(start), *options, "-map", f"0:{index}", "-t", str(seconds),
                          "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"])
    return from_audio(np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768)
