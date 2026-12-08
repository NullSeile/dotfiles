# Noctalia Lyrics 2.1

Synchronized lyrics for the Noctalia bar, fetched directly from public
providers (no extra Python packages), with karaoke highlighting,
marquee scrolling, and flexible layout controls.

## Plugin

| Field | Value |
| --- | --- |
| ID | `nullptr/lyrics` |
| Entries | Bar widget: `lyrics`; service: `service` |

## Architecture

- `lyrics_service.luau` follows the shell's active MPRIS player through
  `noctalia.mediaPlayer()` (the same player as the bar media widget), honors
  the allow/block lists, and publishes playback state.
- On every track change it runs `fetch_lyrics.py` with the title, artist, and
  provider list as arguments. The script prints one JSON line per provider as
  soon as that provider accepts, then `{"type":"done"}`. The service publishes
  each hit immediately; the bar shows the best line so far while the rest run.
- `lyrics.luau` is a pure presentation widget: it mirrors the published state
  and renders karaoke-highlighted lines.

## Requirements

- `python3` — fetch lyrics (`urllib`, `json`). No pip packages.
- `python3-yaml` — PyYAML, used to read LRCLIB Lyricsfile documents.

`scripts/setup-deps.sh [--check] [--yes]` installs the system commands.

## Providers

`fetch_lyrics.py` queries every configured provider, in order, and prints each hit
as a JSON line as soon as it is accepted:

| ID | Notes |
| --- | --- |
| `lrclib` | Public LRCLIB search. Ranked by title/artist/album, then duration, then synced over plain. |
| `netease` | NetEase Cloud Music. Line LRC, plus YRC (JSON or KRC text) and KRC when enhanced. |
| `kugou` | Kugou Music. Line LRC. |
| `lrcmux` | One recording from lrcmux. Word times when the body is word-timed. A live, remix, or far-off duration is dropped. |
| `lyricsplus` | LyricsPlus syllables or lines. A named metadata mismatch is dropped. A body with no title is kept. |

The `providers` setting reorders or disables them. `allow_plain_text` permits
unsynced lyrics when nothing timed is found.

`enhanced` asks providers that have word timing to use it (LRCLIB Lyricsfile,
NetEase YRC/KRC, lrcmux words, LyricsPlus syllables).

## Usage

Enable `nullptr/lyrics`, start its `service` entry, and add the `lyrics` bar
widget. Right-click toggles play/pause and scrolling skips tracks, through the
shell's media actions. Hover the widget for a tooltip showing the current source.

## External protocol

Address the singleton service with:

```sh
noctalia msg plugin nullptr/lyrics:service all <event> '<payload>'
```

Supported events:

- `push-lrc`: LRC text (or plain lines); replaces current lyrics.
- `clear`: clears current lyrics.

## Local development

Add the parent directory of this checkout as a local Noctalia source:

```sh
noctalia msg plugins source add lyrics-dev path /path/to/plugin-parent
noctalia msg plugins enable nullptr/lyrics
noctalia msg config-reload
```

Run validation after every change:

```sh
sh lyrics/scripts/setup-deps.sh --check
cd lyrics
python3 -m py_compile fetch_lyrics.py
python3 test_fetch_lyrics.py
```

## Lyric model

Lines always carry the same shape; times are milliseconds and `chars[i]` is
the activation time of character i (filled only for word-timed lyrics):

```json
{
  "time": 1200,
  "duration": 0,
  "text": "Original lyric",
  "chars": []
}
```

MPRIS track duration and position are microseconds; everything inside a line
is milliseconds.
