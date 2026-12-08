#!/usr/bin/env python3
"""Fetch lyrics for the Noctalia Lyrics plugin.

Usage: fetch_lyrics.py --title TITLE [--artist ARTIST] [--album ALBUM]
                       [--duration SECONDS]
                       (--provider NAME... | --all-providers)
                       [--enhanced] [--no-plain]

Duration is seconds. Repeat --provider to set the search order, or pass
--all-providers to query every provider. The script prints one JSON object
per line, flushing each line so a reader can act before the process exits:
  {"type": "lyrics", "source": str, "synced": bool, "lines": [...]}
  {"type": "done"}
  {"type": "none", "error": "..."}
A lyrics line is emitted as soon as that provider accepts. done follows one
or more lyrics lines; none is the only line when nothing was accepted.

Each line is {"time": int, "duration": int, "text": str, "chars": [int]}.
`time` is milliseconds from the start of the track, or -1 for plain text.
`chars[i]` is when character i of `text` lights up. Word-timed sources are
spread across each word before the line is returned.
Timed lyrics may include synthetic cue lines with `"cue": true`.

Parsers, each returning [] when the text is not that format:
  parse_lrc           standard and enhanced LRC
  parse_krc           KRC / YRC / QRC line text
  parse_yrc           JSON word list
  parse_lyricsfile    LRCLIB Lyricsfile YAML
  parse_lrcmux        lrcmux JSON (word, line, or plain)
  parse_lyricsplus    LyricsPlus JSON (syllables or lines)
  parse_plain         unsynced text
NetEase YRC is either JSON or KRC text; that choice lives in parse_netease_yrc.
"""

import argparse
import base64
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

try:
    import yaml

    HAS_YAML = True
except ImportError:
    HAS_YAML = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

USER_AGENT = "Noctalia-Lyrics/2.0"
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
}

TIME_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.,:]\d{1,3})?)\]")
OFFSET_TAG = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.I)
META_TAG = re.compile(r"^\[(ar|al|ti|by|re|ve|length|offset|tool|encoding)\s*:", re.I)
WORD_TAG = re.compile(r"<(\d{1,2}):(\d{1,2}(?:[.,:]\d{1,3})?)>")
KRC_LINE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
PREFIX_WORD = re.compile(r"(?:<|\()(\d+),(\d+)(?:,\d+)?(?:>|\))([^<(]*)")
SUFFIX_WORD = re.compile(r"(.*?)<(\d+),(\d+)(?:,\d+)?>")
QRC_WORD = re.compile(r"(.*?)\((\d+),(\d+)\)")
CREDIT = re.compile(
    r"^(词|曲|歌词|作詞|作词|作曲|編曲|编曲|制作|製作|制作人|監制|监制"
    r"|lyricist|composer|arranger|producer)\s*[:：]",
    re.I,
)

# A last word with no recorded end sweeps at most this long, so a multi-second
# instrumental gap does not turn into a slow crawl across the whole silence.
LINE_SPAN_CAP_MS = 6000

T = TypeVar("T")
_FETCH_ERRORS = (
    urllib.error.URLError,
    urllib.error.HTTPError,
    TimeoutError,
    ValueError,
    OSError,
    KeyError,
    TypeError,
)


# ---------------------------------------------------------------------------
# Values passed between the CLI, the providers, and the parsers
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Track:
    title: str
    artist: str = ""
    album: str = ""
    duration: int = 0  # seconds


@dataclass(frozen=True, slots=True)
class Options:
    providers: tuple[str, ...]
    enhanced: bool = False
    allow_plain_text: bool = True


@dataclass(slots=True)
class Line:
    time: int
    duration: int
    text: str
    chars: list[int] = field(default_factory=list)
    cue: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "duration": self.duration,
            "text": self.text,
            "chars": list(self.chars),
            "cue": self.cue,
        }


@dataclass(frozen=True, slots=True)
class Lyrics:
    source: str
    synced: bool
    lines: tuple[Line, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "lyrics",
            "source": self.source,
            "synced": self.synced,
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass(frozen=True, slots=True)
class AllLyrics:
    results: tuple[Lyrics, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "all",
            "results": [
                {
                    "source": item.source,
                    "synced": item.synced,
                    "lines": [line.to_dict() for line in item.lines],
                }
                for item in self.results
            ],
        }


@dataclass(frozen=True, slots=True)
class NoLyrics:
    error: str

    def to_dict(self) -> dict[str, Any]:
        return {"type": "none", "error": self.error}


FetchResult = AllLyrics | NoLyrics


@dataclass(frozen=True, slots=True)
class LrclibHit:
    id: str
    title: str
    artist: str
    album: str
    duration: int
    synced: str
    plain: str
    lyricsfile: str


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def clean(value: Any) -> str:
    return html.unescape(str(value or "")).replace("\ufeff", "").strip()


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def folded(value: Any) -> str:
    return "".join(ch.lower() for ch in clean(value) if ch.isalnum())


def timestamp_ms(minutes: str, seconds: str) -> int:
    seconds = str(seconds).replace(":", ".").replace(",", ".")
    return int(round(as_int(minutes) * 60000 + float(seconds) * 1000))


def duration_ms(value: Any) -> int:
    """Accept seconds, milliseconds, or microseconds and return milliseconds."""
    n = as_int(value)
    if n <= 0:
        return 0
    if n < 10_000:
        return n * 1000
    if n > 10_000_000:
        return n // 1000
    return n


def make_line(start: Any, text: Any, duration: Any = 0, chars: Sequence[Any] | None = None) -> Line:
    return Line(
        time=as_int(start, -1),
        duration=max(0, as_int(duration)),
        text=clean(text),
        chars=[as_int(item) for item in (chars or [])],
    )


def artist_names(value: Any) -> str:
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                parts.append(clean(item.get("name")))
            else:
                parts.append(clean(item))
        return " ".join(part for part in parts if part)
    return clean(value)


def lyric_body(value: Any) -> str:
    """Lyric text from a provider field that is either a string or {"lyric": ...}."""
    if isinstance(value, dict):
        return str(value.get("lyric") or "")
    return str(value or "")


debug_log = False

def log(message: str) -> None:
    """Diagnostics go to stderr so stdout stays a stream of JSON lines."""
    if debug_log: print(f"lyrics: {message}", file=sys.stderr, flush=True)


def emit(payload: Mapping[str, Any]) -> None:
    """One JSON object, flushed so a pipe delivers it before the next provider runs."""
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)


def describe_lines(lines: Sequence[Line]) -> str:
    if not lines:
        return "0 lines"
    timed = sum(1 for item in lines if item.time >= 0)
    worded = sum(1 for item in lines if item.chars)
    parts = [f"{len(lines)} lines"]
    parts.append(f"{timed} timed" if timed else "plain")
    if worded:
        parts.append(f"{worded} word-timed")
    first = lines[0]
    if first.time >= 0 and first.text:
        parts.append(f'first="{first.text[:48]}" @{first.time}ms')
    return ", ".join(parts)


def _newlines(text: str) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n")


def _offset(text: str) -> int:
    match = OFFSET_TAG.search(text)
    return as_int(match.group(1)) if match else 0


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def _word_timings(body: str) -> tuple[str, list[int]]:
    """Split an enhanced-LRC body into visible text and per-character times."""
    if not WORD_TAG.search(body):
        return body, []

    segments: list[tuple[str, int]] = []
    cursor = 0
    for match in WORD_TAG.finditer(body):
        if match.start() > cursor:
            segments.append((body[cursor:match.start()], -1))
        segments.append(("", timestamp_ms(match.group(1), match.group(2))))
        cursor = match.end()
    if cursor < len(body):
        segments.append((body[cursor:], -1))

    text_parts: list[str] = []
    chars: list[int] = []
    active = -1
    for fragment, start in segments:
        if fragment:
            text_parts.append(fragment)
            chars.extend([max(0, active)] * len(fragment))
        else:
            active = start
    return "".join(text_parts), chars


def parse_lrc(text: str) -> list[Line]:
    """Parse standard LRC and enhanced LRC word tags. KRC lines are ignored."""
    text = _newlines(text)
    offset = _offset(text)
    lines: list[Line] = []
    for raw in text.split("\n"):
        raw = raw.strip()
        if not raw or META_TAG.match(raw) or KRC_LINE.match(raw):
            continue
        tags = TIME_TAG.findall(raw)
        if not tags:
            continue
        body = TIME_TAG.sub("", raw).strip()
        if not body or CREDIT.match(body):
            continue
        content, chars = _word_timings(body)
        if not clean(content):
            continue
        for minutes, seconds in tags:
            start = timestamp_ms(minutes, seconds) + offset
            shifted = [item + offset for item in chars] if chars else []
            lines.append(make_line(start, content, chars=shifted))
    lines.sort(key=lambda item: item.time)
    return lines


def _krc_words(body: str) -> tuple[list[tuple[str, int, int]], bool]:
    absolute = body.startswith("(")
    if re.match(r"^[<(]\d+,", body):
        found = PREFIX_WORD.findall(body)
        return [(word, as_int(off), as_int(dur)) for off, dur, word in found], absolute
    found = SUFFIX_WORD.findall(body)
    if found:
        return [(word, as_int(off), as_int(dur)) for word, off, dur in found], False
    found = QRC_WORD.findall(body)
    if found:
        return [(word, as_int(off), as_int(dur)) for word, off, dur in found], True
    return [], False


def _krc_line(start: int, duration: int, body: str, offset: int) -> Line | None:
    words, absolute = _krc_words(body)
    if not words:
        text = clean(body)
        return make_line(start + offset, text, duration) if text else None
    text = ""
    chars: list[int] = []
    for word, word_off, word_dur in words:
        word_start = word_off if absolute else start + word_off
        length = max(1, len(word))
        for index, char in enumerate(word):
            text += char
            chars.append(word_start + (index * word_dur // length))
    if not clean(text):
        return None
    return make_line(start + offset, text, duration, chars=chars)


def parse_krc(text: str) -> list[Line]:
    """Parse KRC, YRC, and QRC lines: [start,duration] plus word marks."""
    text = _newlines(text)
    offset = _offset(text)
    lines: list[Line] = []
    for raw in text.split("\n"):
        raw = raw.strip()
        if not raw or META_TAG.match(raw):
            continue
        match = KRC_LINE.match(raw)
        if not match:
            continue
        parsed = _krc_line(as_int(match.group(1)), as_int(match.group(2)), match.group(3), offset)
        if parsed is not None:
            lines.append(parsed)
    lines.sort(key=lambda item: item.time)
    return lines


def _yrc_lines(data: Any) -> list[Line]:
    if isinstance(data, dict) and "c" in data:
        data = [data]
    if not isinstance(data, list):
        return []
    lines: list[Line] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        start = as_int(item.get("t", item.get("start")))
        words = item.get("c") or item.get("words") or []
        parts: list[str] = []
        chars: list[int] = []
        if isinstance(words, list):
            for word in words:
                if isinstance(word, dict):
                    token = str(word.get("tx") or word.get("c") or "")
                    word_time = as_int(word.get("t", start))
                else:
                    token, word_time = str(word), start
                if not token:
                    continue
                parts.append(token)
                chars.extend([word_time] * len(token))
        text = "".join(parts) or str(item.get("text") or "")
        if text:
            lines.append(make_line(start, text, chars=chars or None))
    return lines


def parse_yrc(text: str) -> list[Line]:
    """Parse a JSON word list ({"t", "c": [{"tx", "t"}, ...]})."""
    stripped = str(text or "").strip().lstrip("\ufeff")
    if not stripped or stripped[0] not in "[{":
        return []
    try:
        data = json.loads(stripped)
    except ValueError:
        return []
    return _yrc_lines(data)


def parse_plain(text: str) -> list[Line]:
    """One unsynced line per non-empty, non-credit row."""
    return [
        make_line(-1, value)
        for value in str(text or "").splitlines()
        if clean(value) and not CREDIT.match(value)
    ]


def parse_lyricsfile(raw: str) -> list[Line]:
    """Parse a Lyricsfile YAML document into lines.

    Word-level timing is copied onto each character of the word. Spreading
    those plateaus into per-character times happens later, in accept().
    """
    if not HAS_YAML or not raw:
        return []
    try:
        doc = yaml.safe_load(raw)
    except yaml.YAMLError:
        return []
    if not isinstance(doc, dict):
        return []
    if doc.get("version") != "1.0":
        return []
    meta = doc.get("metadata")
    if not isinstance(meta, dict):
        return []
    if meta.get("instrumental") is True:
        return []
    raw_lines = doc.get("lines")
    if not isinstance(raw_lines, list):
        return []
    lines: list[Line] = []
    for item in raw_lines:
        if not isinstance(item, dict):
            continue
        text = clean(item.get("text"))
        start = as_int(item.get("start_ms"))
        if not text or start < 0:
            continue
        end = as_int(item.get("end_ms"))
        duration = max(0, end - start) if end >= start else 0
        chars: list[int] = []
        words = item.get("words")
        if isinstance(words, list) and words:
            for word in words:
                if not isinstance(word, dict):
                    continue
                word_text = str(word.get("text") or "")
                word_start = as_int(word.get("start_ms"))
                if word_text and word_start >= 0:
                    chars.extend([word_start] * len(word_text))
        lines.append(make_line(start, text, duration, chars=chars or None))
    return lines


def _aligned_chars(text: str, words: Sequence[tuple[str, int]]) -> list[int]:
    """Stamp each word's start onto the characters it occupies in `text`."""
    if not text or not words:
        return []
    chars = [-1] * len(text)
    cursor = 0
    for word, start in words:
        if not word or start < 0:
            continue
        at = text.find(word, cursor)
        if at < 0:
            continue
        for offset in range(len(word)):
            chars[at + offset] = start
        cursor = at + len(word)
    if all(item < 0 for item in chars):
        return []
    active = next(item for item in chars if item >= 0)
    filled: list[int] = []
    for item in chars:
        if item >= 0:
            active = item
        filled.append(active)
    return filled


def parse_lrcmux(data: Any, *, enhanced: bool) -> list[Line]:
    """Parse an lrcmux `get` body. Word times are kept only when enhanced."""
    body = as_dict(data)
    level = clean(as_dict(body.get("meta")).get("level"))
    if level not in {"word", "line", "none"}:
        return []
    lines: list[Line] = []
    for item in as_list(body.get("lines")):
        if not isinstance(item, dict):
            continue
        text = clean(item.get("text"))
        if not text or CREDIT.match(text):
            continue
        if level == "none":
            lines.append(make_line(-1, text))
            continue
        start = as_int(item.get("start"), -1)
        if start < 0:
            continue
        end = as_int(item.get("end"), -1)
        duration = max(0, end - start) if end >= start else 0
        chars: list[int] = []
        if enhanced and level == "word":
            words = [
                (str(word.get("text") or ""), as_int(word.get("start"), -1))
                for word in as_list(item.get("words"))
                if isinstance(word, dict)
            ]
            chars = _aligned_chars(text, words)
        lines.append(make_line(start, text, duration, chars=chars or None))
    lines.sort(key=lambda item: (item.time < 0, item.time))
    return lines


def parse_lyricsplus(data: Any, *, enhanced: bool) -> list[Line]:
    """Parse a LyricsPlus `v2/lyrics/get` body.

    Syllable times are kept only when enhanced and the body says `Word`.
    Background syllables are left out of the line.
    """
    body = as_dict(data)
    items = as_list(body.get("lyrics"))
    if not items:
        return []
    kind = clean(body.get("type"))
    timed = kind in {"Word", "Line"}
    lines: list[Line] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        chars: list[int] = []
        text = ""
        syllables = as_list(item.get("syllabus"))
        if enhanced and kind == "Word" and syllables:
            pieces: list[str] = []
            spans: list[tuple[str, int]] = []
            for syllable in syllables:
                if not isinstance(syllable, dict) or syllable.get("isBackground") is True:
                    continue
                start = as_int(syllable.get("time"), -1)
                if start < 0:
                    continue
                piece = html.unescape(str(syllable.get("text") or ""))
                pieces.append(piece)
                spans.append((piece, start))
            raw = "".join(pieces)
            raw_chars: list[int] = []
            for piece, start in spans:
                raw_chars.extend([start] * len(piece))
            left = len(raw) - len(raw.lstrip())
            trimmed = raw.rstrip()
            text = trimmed[left:]
            chars = raw_chars[left:left + len(text)]
        else:
            text = clean(item.get("text"))
        if not text or CREDIT.match(text):
            continue
        if not timed:
            lines.append(make_line(-1, text))
            continue
        start = as_int(item.get("time"), -1)
        if chars and (start < 0 or chars[0] < start):
            start = chars[0]
        if start < 0:
            continue
        duration = max(0, as_int(item.get("duration")))
        lines.append(make_line(start, text, duration, chars=chars or None))
    lines.sort(key=lambda item: item.time)
    return lines


def parse_netease_yrc(text: str) -> list[Line]:
    """NetEase YRC is either a JSON word list or KRC/QRC text."""
    stripped = text.lstrip("\ufeff").lstrip()
    if stripped[:1] in "[{":
        parsed = parse_yrc(stripped)
        if parsed:
            return parsed
    return parse_krc(text)


def maybe_decode(text: str) -> str:
    text = text or ""
    if not text or TIME_TAG.search(text) or KRC_LINE.search(text):
        return text
    try:
        decoded = base64.b64decode(text).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return text
    return decoded or text


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def title_score(wanted: str, got: str) -> int:
    if not wanted or not got:
        return 0
    if wanted == got:
        return 6
    if wanted in got or got in wanted:
        return 3
    return 0


def artist_score(wanted: str, got: str) -> int:
    if not wanted or not got:
        return 0
    if wanted == got:
        return 4
    if wanted in got or got in wanted:
        return 2
    return 0


_ALTERNATE_TAKES = frozenset({"live", "remix", "karaoke", "instrumental", "acoustic", "cover"})
_LATIN_WORD = re.compile(r"[0-9A-Za-z]+")


def latin_words(value: Any) -> set[str]:
    return {word.lower() for word in _LATIN_WORD.findall(clean(value))}


def clock_seconds(value: Any) -> int:
    """`m:ss` or `h:mm:ss` (fractional seconds allowed) as whole seconds."""
    text = clean(value)
    parts = text.split(":") if text else []
    if len(parts) == 2:
        return timestamp_ms(parts[0], parts[1]) // 1000
    if len(parts) == 3:
        return (as_int(parts[0]) * 3600000 + timestamp_ms(parts[1], parts[2])) // 1000
    return 0


def same_recording(track: Track, title: Any, artist: Any = "", duration: int = 0) -> bool:
    """Whether one provider payload names this track.

    A missing title does not match. Live, remix, and the other alternate takes
    are rejected unless the request asked for them. Durations more than 30
    seconds apart are rejected. Artist names in different scripts are kept.
    """
    got_title = clean(title)
    if title_score(folded(track.title), folded(got_title)) == 0:
        return False
    wanted_words = latin_words(track.title)
    if any(word in _ALTERNATE_TAKES and word not in wanted_words for word in latin_words(got_title)):
        return False
    if track.duration > 0 and duration > 0 and abs(track.duration - duration) > 30:
        return False
    got_artist = clean(artist)
    if (
        track.artist
        and got_artist
        and artist_score(folded(track.artist), folded(got_artist)) == 0
        and latin_words(track.artist)
        and latin_words(got_artist)
    ):
        return False
    return True


def album_score(wanted: str, got: str) -> int:
    if not wanted or not got:
        return 0
    if wanted == got:
        return 2
    if wanted in got or got in wanted:
        return 1
    return 0


def pick_best(
    items: Iterable[T],
    track: Track,
    title_of: Callable[[T], Any],
    artist_of: Callable[[T], Any],
    album_of: Callable[[T], Any] | None = None,
) -> T | None:
    """Return the best catalog match, or None if the title does not match."""
    wanted_title = folded(track.title)
    wanted_artist = folded(track.artist)
    wanted_album = folded(track.album)
    best: T | None = None
    best_score = -1
    for item in items:
        match = title_score(wanted_title, folded(title_of(item)))
        if match == 0:
            continue
        score = match + artist_score(wanted_artist, folded(artist_of(item)))
        if album_of is not None:
            score += album_score(wanted_album, folded(album_of(item)))
        if score > best_score:
            best, best_score = item, score
    return best if best_score >= 3 else None


def _lrclib_hit(item: Any) -> LrclibHit | None:
    if not isinstance(item, dict):
        return None
    hit_id = clean(item.get("id"))
    if not hit_id:
        return None
    return LrclibHit(
        id=hit_id,
        title=clean(item.get("trackName")),
        artist=clean(item.get("artistName")),
        album=clean(item.get("albumName")),
        duration=as_int(item.get("duration")),
        synced=str(item.get("syncedLyrics") or ""),
        plain=str(item.get("plainLyrics") or ""),
        lyricsfile=str(item.get("lyricsfile") or ""),
    )


def rank_lrclib(items: Any, track: Track) -> list[LrclibHit]:
    """Order LRCLIB hits: identity, then duration, then synced over plain."""
    wanted_title = folded(track.title)
    wanted_artist = folded(track.artist)
    wanted_album = folded(track.album)
    wanted_sec = duration_ms(track.duration) / 1000
    ranked: list[tuple[int, int, int, float, int, LrclibHit]] = []
    seen: set[str] = set()
    for index, item in enumerate(as_list(items)):
        hit = _lrclib_hit(item)
        if hit is None or hit.id in seen:
            continue
        synced = bool(clean(hit.synced))
        plain = bool(clean(hit.plain))
        if not synced and not plain:
            continue

        identity = title_score(wanted_title, folded(hit.title))
        if wanted_title and identity == 0:
            continue
        artist = artist_score(wanted_artist, folded(hit.artist))
        if wanted_artist and artist == 0:
            continue
        identity += artist + album_score(wanted_album, folded(hit.album))

        duration_bucket = 5
        duration_diff = float("inf")
        if wanted_sec > 0 and hit.duration > 0:
            duration_diff = abs(wanted_sec - hit.duration)
            if duration_diff <= 2:
                duration_bucket = 0
            elif duration_diff <= 5:
                duration_bucket = 1
            elif duration_diff <= 10:
                duration_bucket = 2
            elif duration_diff <= 20:
                duration_bucket = 3
            else:
                duration_bucket = 4

        if identity >= 3:
            seen.add(hit.id)
            ranked.append((-identity, duration_bucket, -int(synced), duration_diff, index, hit))

    ranked.sort(key=lambda row: row[:-1])
    return [row[-1] for row in ranked]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def with_query(base: str, params: Mapping[str, Any]) -> str:
    return base + ("&" if "?" in base else "?") + urllib.parse.urlencode(params)


def request_text(url: str, headers: Mapping[str, str] | None = None, timeout: int = 8) -> str:
    req = urllib.request.Request(url, headers={**HEADERS, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, "replace")


def request_json(url: str, headers: Mapping[str, str] | None = None, timeout: int = 8) -> Any:
    return json.loads(request_text(url, headers, timeout).strip())


# ---------------------------------------------------------------------------
# Providers
# Each function takes (track, options) and returns Lyrics or None.
# ---------------------------------------------------------------------------

def from_lrclib(track: Track, options: Options) -> Lyrics | None:
    """LRCLIB. Lyricsfile when enhanced, otherwise synced LRC, otherwise plain."""
    params: dict[str, str] = {"track_name": track.title, "artist_name": track.artist}
    if track.album:
        params["album_name"] = track.album
    matches = rank_lrclib(request_json(with_query("https://lrclib.net/api/search", params)), track)
    if not matches:
        log("lrclib: no match")
        return None
    hit = matches[0]
    synced = bool(clean(hit.synced))
    log(
        f'lrclib: picked "{hit.title}" / "{hit.artist}" '
        f"duration={hit.duration}s synced={synced} candidates={len(matches)}"
    )
    if options.enhanced:
        lyricsfile = clean(hit.lyricsfile)
        if lyricsfile:
            lines = parse_lyricsfile(lyricsfile)
            if lines:
                log(f"lrclib: using lyricsfile ({len(lines)} lines)")
                return accept("lrclib", lines, options, track)
            log("lrclib: lyricsfile parse failed, falling back to LRC")
    if hit.synced:
        lines = parse_lrc(hit.synced)
    elif options.allow_plain_text and hit.plain:
        log("lrclib: using plain lyrics")
        lines = parse_plain(hit.plain)
    else:
        lines = []
    return accept("lrclib", lines, options, track)


def from_netease(track: Track, options: Options) -> Lyrics | None:
    """NetEase. Enhanced prefers YRC, then KRC, then LRC. Otherwise LRC first."""
    term = " ".join(part for part in (track.title, track.artist) if part)
    headers = {"Referer": "https://music.163.com/"}
    search = as_dict(request_json(with_query("https://music.163.com/api/search/get", {
        "type": 1, "s": term, "limit": 10,
    }), headers))
    songs = as_list(as_dict(search.get("result")).get("songs"))
    best = pick_best(
        songs, track,
        lambda item: as_dict(item).get("name"),
        lambda item: artist_names(as_dict(item).get("artists")),
        lambda item: as_dict(as_dict(item).get("album")).get("name"),
    )
    if not isinstance(best, dict):
        log(f"netease: no match among {len(songs)} search hits")
        return None
    log(
        f'netease: picked "{clean(best.get("name"))}" / '
        f'"{artist_names(best.get("artists"))}" id={best.get("id")}'
    )
    data = as_dict(request_json(with_query("https://music.163.com/api/song/lyric", {
        "id": best.get("id"), "lv": 1, "kv": 1, "yv": 1,
    }), headers))

    fields = ("yrc", "klyric", "lrc") if options.enhanced else ("lrc", "yrc", "klyric")
    lines: list[Line] = []
    used = ""
    for name in fields:
        text = lyric_body(data.get(name))
        if name == "yrc":
            lines = parse_netease_yrc(text)
        elif name == "klyric":
            lines = parse_krc(text)
        else:
            lines = parse_lrc(text)
        if lines:
            used = name
            break
    if not lines and options.allow_plain_text:
        lines = parse_plain(lyric_body(data.get("lrc")))
        if lines:
            used = "lrc(plain)"
    if used:
        log(f"netease: using {used}")
    return accept("netease", lines, options, track)


def from_kugou(track: Track, options: Options) -> Lyrics | None:
    """Kugou. Search the song, search lyric candidates, then download LRC."""
    term = " ".join(part for part in (track.title, track.artist) if part)
    search = as_dict(request_json(with_query("https://mobilecdn.kugou.com/api/v3/search/song", {
        "format": "json", "keyword": term, "page": 1, "pagesize": 10, "showtype": 1,
    })))
    songs = as_list(as_dict(search.get("data")).get("info"))
    best = pick_best(
        songs, track,
        lambda item: as_dict(item).get("songname") or as_dict(item).get("filename"),
        lambda item: as_dict(item).get("singername"),
        lambda item: as_dict(item).get("album_name"),
    )
    if not isinstance(best, dict):
        log(f"kugou: no match among {len(songs)} search hits")
        return None
    log(
        f'kugou: picked "{clean(best.get("songname") or best.get("filename"))}" / '
        f'"{clean(best.get("singername"))}"'
    )
    candidates = as_list(as_dict(request_json(with_query("https://lyrics.kugou.com/search", {
        "ver": 1, "man": "yes", "client": "pc", "keyword": term,
        "duration": best.get("duration") or duration_ms(track.duration),
        "hash": best.get("hash", ""),
    }))).get("candidates"))
    if not candidates:
        log("kugou: lyrics unavailable")
        return None
    candidate = as_dict(candidates[0])
    data = as_dict(request_json(with_query("https://lyrics.kugou.com/download", {
        "ver": 1, "client": "pc", "id": candidate.get("id"),
        "accesskey": candidate.get("accesskey"), "fmt": "lrc", "charset": "utf8",
    })))
    text = maybe_decode(str(data.get("content") or ""))
    lines = parse_lrc(text)
    if not lines and options.allow_plain_text:
        lines = parse_plain(text)
    return accept("kugou", lines, options, track)


def _track_query(track: Track) -> dict[str, Any]:
    params: dict[str, Any] = {"title": track.title, "artist": track.artist}
    if track.album:
        params["album"] = track.album
    if track.duration > 0:
        params["duration"] = track.duration
    return params


def from_lrcmux(track: Track, options: Options) -> Lyrics | None:
    """lrcmux. One recording; word times when enhanced and the body has them."""
    params = {"format": "json", "level": "word", **_track_query(track)}
    data = as_dict(request_json(with_query("https://api.lrcmux.dev/get", params)))
    recording = as_dict(data.get("track"))
    title = recording.get("title")
    duration = as_int(recording.get("duration"))
    if not same_recording(track, title, recording.get("artist"), duration):
        log(
            f'lrcmux: rejected "{clean(title)}" / "{clean(recording.get("artist"))}" '
            f"duration={duration}s"
        )
        return None
    level = clean(as_dict(data.get("meta")).get("level"))
    log(f'lrcmux: using "{clean(title)}" level={level or "?"} duration={duration}s')
    return accept("lrcmux", parse_lrcmux(data, enhanced=options.enhanced), options, track)


def from_lyricsplus(track: Track, options: Options) -> Lyrics | None:
    """LyricsPlus. Syllable times when enhanced and the body says Word."""
    data = as_dict(request_json(with_query(
        "https://lyricsplus.binimum.org/v2/lyrics/get", _track_query(track),
    )))
    meta = as_dict(data.get("metadata"))
    title = meta.get("title")
    if clean(title):
        duration = clock_seconds(meta.get("totalDuration"))
        if not same_recording(track, title, meta.get("artist"), duration):
            log(
                f'lyricsplus: rejected "{clean(title)}" / "{clean(meta.get("artist"))}" '
                f"duration={duration}s"
            )
            return None
    else:
        log("lyricsplus: response has no title; keeping the queried track")
    kind = clean(data.get("type")) or "?"
    source = clean(meta.get("source"))
    log(f"lyricsplus: using type={kind}" + (f" source={source}" if source else ""))
    return accept("lyricsplus", parse_lyricsplus(data, enhanced=options.enhanced), options, track)


Adapter = Callable[[Track, Options], Lyrics | None]

ADAPTERS: dict[str, Adapter] = {
    "lrclib": from_lrclib,
    "netease": from_netease,
    "kugou": from_kugou,
    "lrcmux": from_lrcmux,
    "lyricsplus": from_lyricsplus,
}


def _line_stop(line: Line, next_time: int | None, track_end: int) -> int | None:
    """When the last characters of a line should reach."""
    start = line.time
    if start < 0:
        return None
    stops: list[int] = []
    if line.duration > 0:
        stops.append(start + line.duration)
    if next_time is not None and next_time > start:
        stops.append(next_time)
    elif track_end > start:
        stops.append(track_end)
    if not stops:
        return None
    stop = min(stops)
    if stop - start > LINE_SPAN_CAP_MS:
        return start + LINE_SPAN_CAP_MS
    return stop


def spread_char_times(lines: Sequence[Line], track_end_ms: int = 0) -> None:
    """Give every character its own light-up time.

    A word arrives as one start copied onto each of its characters. Those
    characters ramp from that start to the next word. The last word ramps to
    the line end, the next line, or the end of the track.
    """
    for index, line in enumerate(lines):
        chars = line.chars
        if len(chars) < 2:
            continue
        next_time: int | None = None
        for later in lines[index + 1:]:
            if later.time > line.time:
                next_time = later.time
                break
        line_stop = _line_stop(line, next_time, track_end_ms)
        spread: list[int] = []
        cursor = 0
        while cursor < len(chars):
            run_end = cursor + 1
            while run_end < len(chars) and chars[run_end] == chars[cursor]:
                run_end += 1
            start = chars[cursor]
            if run_end < len(chars):
                stop = chars[run_end]
            elif line_stop is not None and line_stop > start:
                stop = line_stop
            else:
                stop = start
            length = run_end - cursor
            if length > 1 and stop > start:
                for offset in range(length):
                    spread.append(start + offset * (stop - start) // length)
            else:
                spread.extend([start] * length)
            cursor = run_end
        line.chars = spread


INTRO_MIN_MS = 6000
INTERLUDE_MIN_MS = 5000
ESTIMATED_MIN_MS = 3200
ESTIMATED_MAX_MS = 6000
CUE_TEXT = "•••••"


def _estimate_line_duration_ms(line: Line, next_time: int, track_end_ms: int) -> int:
    """Estimate how long a lyric line should stay active."""
    start = line.time
    if start < 0:
        return 0
    if line.duration > 0:
        return line.duration
    if line.chars and len(line.chars) >= 2 and line.chars[-1] > line.chars[0]:
        stop = line.chars[-1] + 600
        return max(0, min(next_time, stop) - start)
    estimated = min(ESTIMATED_MAX_MS, max(ESTIMATED_MIN_MS, len(line.text) * 320))
    if next_time > start:
        estimated = min(estimated, next_time - start)
    elif track_end_ms > start:
        estimated = min(estimated, track_end_ms - start)
    return max(0, estimated)


def inject_cues(lines: list[Line], track_end_ms: int) -> list[Line]:
    """Insert intro/interlude/outro cue lines so the widget can render directly."""
    if not lines or lines[0].time < 0:
        return lines
    text = CUE_TEXT
    enriched: list[Line] = []
    first_time = lines[0].time
    if first_time >= INTRO_MIN_MS:
        intro_duration = max(0, first_time - 1)
        enriched.append(Line(time=0, duration=intro_duration, text=text, cue=True))

    for index, line in enumerate(lines):
        next_time = lines[index + 1].time if index + 1 < len(lines) else track_end_ms
        next_time = max(next_time, line.time)
        duration = _estimate_line_duration_ms(line, next_time, track_end_ms)
        enriched.append(Line(
            time=line.time,
            duration=duration,
            text=line.text,
            chars=list(line.chars),
            cue=False,
        ))
        if index + 1 < len(lines):
            interlude_start = line.time + duration
            gap = lines[index + 1].time - interlude_start
            if gap >= INTERLUDE_MIN_MS:
                cue_duration = max(1, gap - 1)
                enriched.append(Line(
                    time=interlude_start,
                    duration=cue_duration,
                    text=text,
                    cue=True,
                ))

    if track_end_ms > 0:
        last = enriched[-1]
        last_end = last.time + max(0, last.duration)
        outro_gap = track_end_ms - last_end
        if outro_gap >= INTERLUDE_MIN_MS:
            enriched.append(Line(
                time=last_end,
                duration=outro_gap,
                text=text,
                cue=True,
            ))
    return enriched


def accept(source: str, lines: list[Line], options: Options, track: Track | None = None) -> Lyrics | None:
    if not lines:
        log(f"{source}: empty lyrics after parse")
        return None
    if lines[0].time < 0 and not options.allow_plain_text:
        log(f"{source}: plain text rejected (allow_plain_text=false)")
        return None
    track_end = duration_ms(track.duration) if track is not None else 0
    spread_char_times(lines, track_end)
    lines = inject_cues(lines, track_end)
    log(f"{source}: accepting {describe_lines(lines)}")
    return Lyrics(source=source, synced=lines[0].time >= 0, lines=tuple(lines))


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def fetch(
    track: Track,
    options: Options,
    on_hit: Callable[[Lyrics], None] | None = None,
) -> FetchResult:
    """Query every configured provider and return each hit.

    Providers run in configured order. on_hit is called with each accepted
    result before the next provider starts.
    """
    if not track.title:
        return NoLyrics("no track title")
    log(
        f'search "{track.title}" / "{track.artist}" '
        f'providers={",".join(options.providers)} '
        f"enhanced={options.enhanced} plain={options.allow_plain_text}"
    )
    results: list[Lyrics] = []
    last_error = "no lyrics found"
    for name in options.providers:
        log(f"try {name}")
        try:
            result = ADAPTERS[name](track, options)
        except _FETCH_ERRORS as error:
            last_error = f"{name}: {error}"
            log(f"{name}: error {error}")
            continue
        if result is None:
            log(f"{name}: skip")
            continue
        log(f'{name}: ok ({"synced" if result.synced else "plain"})')
        results.append(result)
        if on_hit is not None:
            on_hit(result)
    if not results:
        log(f"decided none ({last_error})")
        return NoLyrics(last_error)
    log(f"decided all ({len(results)} providers)")
    return AllLyrics(tuple(results))


def parse_request(argv: Sequence[str]) -> tuple[Track | None, Options | None, str | None]:
    """Turn argv into the track and options fetch() already accepts."""
    parser = argparse.ArgumentParser(prog="fetch_lyrics.py", exit_on_error=False)
    parser.add_argument("--title", default="")
    parser.add_argument("--artist", default="")
    parser.add_argument("--album", default="")
    parser.add_argument("--duration", type=int, default=0)
    chosen = parser.add_mutually_exclusive_group(required=True)
    chosen.add_argument("--provider", action="append", dest="providers")
    chosen.add_argument("--all-providers", action="store_true")
    parser.add_argument("--enhanced", action="store_true")
    parser.add_argument("--no-plain", action="store_true")
    parser.add_argument("--debug", action="store_true")
    try:
        args = parser.parse_args(list(argv))
    except argparse.ArgumentError as error:
        return None, None, str(error)

    debug_log = args.debug

    track = Track(
        title=clean(args.title),
        artist=clean(args.artist),
        album=clean(args.album),
        duration=args.duration,
    )
    options = Options(
        providers=tuple(ADAPTERS) if args.all_providers else tuple(args.providers),
        enhanced=args.enhanced,
        allow_plain_text=not args.no_plain,
    )
    return track, options, None


def main() -> None:
    track, options, error = parse_request(sys.argv[1:])
    if error or track is None or options is None:
        emit(NoLyrics(f"bad request: {error}").to_dict())
        return
    try:
        response = fetch(track, options, on_hit=lambda lyrics: emit(lyrics.to_dict()))
    except Exception as error:  # noqa: BLE001 — always answer with valid JSON
        emit(NoLyrics(f"unexpected: {error}").to_dict())
        return
    if isinstance(response, NoLyrics):
        emit(response.to_dict())
    else:
        emit({"type": "done"})


if __name__ == "__main__":
    main()
