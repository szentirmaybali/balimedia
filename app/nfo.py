"""Read video and audio quality out of a release NFO.

NFOs have no standard layout: every release group writes its own. This reader looks for the parts most of
them share: `Key....: value` lines grouped under a Video / Audio / Subtitles heading, one-line tracks
(`AUDiO: HUNGARiAN | AC-3 | 448 kb/s | 6 CHANNELS`), two tracks side by side in columns, and tracks split by
` / ` (`Language: hun / eng`). What it cannot read stays empty: a missing label is better than a wrong one.
"""
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx

log = logging.getLogger("balimedia.nfo")

LANGS = {
    "hu": "hungarian magyar hun hu hu-hu",
    "en": "english angol eng en en-gb en-us",
    "fr": "french francia fre fra fr fr-fr français francais",
    "de": "german német nemet ger deu de de-de deutsch",
    "es": "spanish spanyol spa es es-es español espanol",
    "it": "italian olasz ita it italiano",
    "ru": "russian orosz rus ru",
    "ko": "korean koreai kor ko",
    "ja": "japanese japán japan jpn ja",
    "pl": "polish lengyel pol pl polski",
    "cs": "czech cseh cze ces cs",
}
LANG = {w: code for code, words in LANGS.items() for w in words.split()}
AUDIO_CODECS = [("e-ac-3", "E-AC3"), ("e-ac3", "E-AC3"), ("eac3", "E-AC3"), ("dolby digital plus", "E-AC3"),
                ("dd+", "E-AC3"), ("ddp", "E-AC3"), ("truehd", "TrueHD"), ("dts-hd", "DTS-HD"), ("dts", "DTS"),
                ("ac-3", "AC3"), ("ac3", "AC3"), ("dolby digital", "AC3"), ("dd", "AC3"), ("aac", "AAC"),
                ("flac", "FLAC"), ("opus", "Opus"), ("mp3", "MP3")]
VIDEO_CODECS = [("hevc", "HEVC"), ("h.265", "HEVC"), ("h265", "HEVC"), ("x265", "HEVC"), ("avc", "H.264"),
                ("h.264", "H.264"), ("h264", "H.264"), ("x264", "H.264"), ("mpeg4", "H.264"), ("av1", "AV1")]
ART = re.compile(r"[█▓▒░▄▀▌▐■│┃║╟╢╠╣═─┌┐└┘├┤━]+")
NUM = r"(?<![\w.\-])(\d{1,3}(?: \d{3})+|\d+(?:[.,]\d+)?)"
RATE = re.compile(NUM + r"\s*(k|m)(?:bps|b/s|bit/s)\b", re.I)
RANGE = re.compile(NUM + r"\s*[-–]\s*(\d{1,3}(?: \d{3})+|\d+(?:[.,]\d+)?)\s*(k|m)(?:bps|b/s|bit/s)\b", re.I)  # "19 736-29 719 kb/s"
BITRATE = ("bitrate", "adatsebesseg", "bitrata")  # Hungarian NFOs: "Adatsebesség", "Bitráta"
PAIR = re.compile(r"([A-Za-z](?:[A-Za-z0-9()/#.]| (?! ))*?)\s*(?:\.{2,}\s*:?|\.?\s*:(?!//))\s*")
SECTION = re.compile(r"(?i)\b(video|audio|sound|text|subtitles?|subtitle\(s\)|feliratok?)(?=\d|\b)")


def _fix(line):
    """UTF-8 text that was shown as code page 437 (`ΓöÇ`, `├¬`) back to UTF-8."""
    if "Γö" in line or "├" in line or "╨" in line:
        try:
            return line.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return line


def _lines(body):
    for raw in body.splitlines():
        line = ART.sub(" ", _fix(raw))
        line = re.sub(r"^[\s|*:.\-]+|[\s|*:.\-]+$", "", line)
        if line:
            yield line


def langs(text, codes=True):
    """Language codes named in text. codes=False skips 2-3 letter codes: in loose prose "es" and "de" are
    Hungarian words, not Spanish and German."""
    out = []
    for w in re.findall(r"[^\W\d_]+(?:-[a-z]{2})?", text.lower()):
        w = w if w in LANG else w.split("-")[0]
        if w in LANG and (codes or len(w) > 3):
            out.append(LANG[w])
    return out


def _put(d, key, value):
    if value and not d.get(key):
        d[key] = value


def _num(n, unit):
    return round(float(n.replace(" ", "").replace(",", ".")) * (1000 if unit.lower() == "m" else 1))


def rate(text):
    """kbit/s, or None."""
    m = RATE.search(text)
    return _num(m.group(1), m.group(2)) if m else None


def rate_range(text):
    """(low, high) kbit/s of a range such as a series pack's episode averages, or None."""
    m = RANGE.search(text)
    return (_num(m.group(1), m.group(3)), _num(m.group(2), m.group(3))) if m else None


def channels(text):
    m = re.search(r"(?<![\d.])([1-8])\.([01])(?![\d])", text)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    m = re.search(r"(?<![\d.])([1-8])\s*(?:ch\b|channels?|csatorna)", text, re.I)
    if m:
        return {"1": "1.0", "2": "2.0", "6": "5.1", "8": "7.1"}.get(m.group(1), m.group(1))
    return None


def _codec(text, table):
    low = f" {text.lower()} "
    for key, name in table:
        if re.search(r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])", low):
            return name
    return None


def _track(text):
    lg = langs(text)
    kbps = rate(text)
    if kbps is None:  # "[AC3] HuN 5.1 448" - a bare number after the channels is the bitrate
        m = re.search(r"\d\.\d\s+(\d{2,4})\b", text)
        kbps = int(m.group(1)) if m else None
    return {"lang": lg[0] if lg else None, "codec": _codec(text, AUDIO_CODECS), "ch": channels(text), "kbps": kbps}


def _pairs(line):
    """`Key....: value   Key....: value` -> [(key, value), ...]; a line with no key -> [(None, line)]."""
    marks = list(PAIR.finditer(line))
    marks = [m for m in marks if m.start() == 0 or line[m.start() - 1] == " " and re.search(r"\s{2,}$", line[:m.start()])]
    if not marks or marks[0].start() != 0:
        return [(None, line)]
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(line)
        out.append((m.group(1).strip().lower(), line[m.end():end].strip()))
    return out


def parse(body):
    """{"video": {"res", "codec", "kbps"}, "audio": [{"lang", "codec", "ch", "kbps"}], "subs": [lang]}"""
    video, audio, subs = {}, [], []
    section, cols = None, []  # cols: the audio tracks the current section's columns fill
    for line in _lines(body):
        pairs = _pairs(line)
        key, val = pairs[0]
        if key is None or not val:  # a heading ("Audio #2", "..: ViDEO :..", "AUDIO 1   AUDIO 2") or loose text
            heads = SECTION.findall(line)
            if heads and len(line) < 60 and not rate(line):
                kind = heads[0].lower()
                section = "v" if kind == "video" else "a" if kind in ("audio", "sound") else "s"
                if section == "a":
                    cols = [{"lang": (langs(line) or [None])[0]} for _ in heads]
                    audio += cols
                continue
            if section == "a" and key is None:
                t = _track(line)
                if t["lang"] and (t["codec"] or t["kbps"]):  # a further track on its own line: "French DD 5.1 640 Kbps"
                    audio.append(t)
                    cols = [t]
                elif cols:
                    _put(cols[-1], "ch", channels(line))
            elif section == "s" and key is None:
                subs += langs(line, codes=False)
            continue
        if len(pairs) > 1 and section == "a" and len(cols) < len(pairs):
            extra = [{} for _ in range(len(pairs) - len(cols))]
            cols += extra
            audio += extra
        for i, (key, val) in enumerate(pairs):
            k = re.sub(r"[^a-z]", "", key)
            if re.fullmatch(r"(audio|hang)\d*|audio\d*\(\w+\)", k) and val:  # whole track(s) in one line
                parts = re.split(r",\s*(?=[A-Za-z]{2,}\s+\d\.\d)", val)
                codec = _codec(val, AUDIO_CODECS)
                for p in parts:
                    t = _track(p)
                    t["codec"] = t["codec"] or codec
                    audio.append(t)
                section, cols = "a", [audio[-1]]
                continue
            if re.fullmatch(r"sub(title)?s?|subtitles?|feliratok?|subs", k):
                subs += langs(val)
                section = "s"
                continue
            if re.fullmatch(r"video", k):
                _put(video, "codec", _codec(val, VIDEO_CODECS))
                _put(video, "kbps", rate(val))
                section = "v"
                continue
            if k in ("videocodec", "codecid") and section != "a":
                _put(video, "codec", _codec(val, VIDEO_CODECS))
            if (k in BITRATE or k == "videobitrate") and section in (None, "v") and not video.get("kbps"):
                span = rate_range(val)
                if span:
                    video["kbps"], video["kbps_max"] = span
                else:
                    _put(video, "kbps", rate(val) or rate(val + " kbps"))
            if k in ("width", "height") and section == "v":
                video[k] = re.sub(r"\D", "", val)
            if section == "v" and k in ("codec", "encoding", "format", "formatum"):
                _put(video, "codec", _codec(val, VIDEO_CODECS))
            if section == "s" and k in ("language", "tracks"):
                subs += langs(val)
            if section != "a":
                continue
            if not cols:
                cols = [{}]
                audio += cols
            vals = [v.strip() for v in val.split(" / ")] if len(pairs) == 1 and " / " in val else [val]
            if len(vals) > 1 and len(cols) < len(vals):
                extra = [{} for _ in range(len(vals) - len(cols))]
                cols += extra
                audio += extra
            if len(pairs) > 1:
                targets = [cols[min(i, len(cols) - 1)]]
                vals = [val]
            else:
                targets = cols[:len(vals)] if len(vals) > 1 else [cols[-1]]
            for t, v in zip(targets, vals):
                if k in ("language", "nyelv"):
                    lg = langs(v)
                    if lg and t.get("lang") and t["lang"] != lg[0] and len(cols) == 1:
                        t = {}
                        audio.append(t)
                        cols = [t]
                    if lg:
                        t["lang"] = lg[0]
                elif k in ("format", "formatum", "codec", "encoding"):
                    _put(t, "codec", _codec(v, AUDIO_CODECS))
                elif k in ("channels", "channel", "csatornak", "csatornakszama", "csatornaszam"):
                    _put(t, "ch", channels(v) or channels(v + " ch"))
                elif k in BITRATE:
                    _put(t, "kbps", rate(v) or rate(v + " kbps"))
    res = None
    if video.get("width") and video.get("height"):
        res = f"{video['width']}×{video['height']}"
    else:
        m = re.search(r"(\d{3,4})\s*[x×]\s*(\d{3,4})", body)
        res = f"{m.group(1)}×{m.group(2)}" if m else None
    tracks = [t for t in audio if any(t.get(x) for x in ("codec", "ch", "kbps"))]
    return {
        "video": {k: v for k, v in (("res", res), ("codec", video.get("codec")), ("kbps", video.get("kbps")),
                                     ("kbps_max", video.get("kbps_max"))) if v},
        "audio": [{k: t.get(k) for k in ("lang", "codec", "ch", "kbps")} for t in tracks],
        "subs": list(dict.fromkeys(subs)),
    }


# --- fetching -------------------------------------------------------------------------------------------------
PROWLARR_DB = "/arr-config/prowlarr/prowlarr.db"  # Prowlarr's config folder, mounted read-only
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"
PRE = re.compile(r"<pre[^>]*>(.*?)</pre>", re.S | re.I)
_gate = threading.BoundedSemaphore(2)  # at most 2 tracker requests at a time
_cookies: dict[str, tuple[float, dict]] = {}


def cookies(indexer: str) -> dict:
    """The tracker session Prowlarr keeps (IndexerStatus.Cookies), from a copy of its database: no new login.
    Cached for 10 minutes."""
    hit = _cookies.get(indexer)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    found, db_path = {}, PROWLARR_DB
    if os.path.exists(db_path):
        with tempfile.TemporaryDirectory() as tmp:
            for suffix in ("", "-wal"):  # the WAL holds the latest writes
                if os.path.exists(db_path + suffix):
                    shutil.copy(db_path + suffix, os.path.join(tmp, "p.db" + suffix))
            c = sqlite3.connect(os.path.join(tmp, "p.db"))
            try:
                row = c.execute("SELECT s.Cookies FROM IndexerStatus s JOIN Indexers i ON i.Id = s.ProviderId "
                                "WHERE i.Name = ?", (indexer,)).fetchone()
            finally:
                c.close()
        found = json.loads(row[0]) if row and row[0] else {}
    _cookies[indexer] = (time.time(), found)
    return found


def page_of(info_url: str | None, template: str | None) -> str | None:
    """The NFO page of a release: the tracker's template (Beállítások) with the `id=` of its tracker page."""
    if not info_url or not template or "{id}" not in template:
        return None
    tid = (parse_qs(urlsplit(info_url).query).get("id") or [""])[0]
    return template.replace("{id}", tid) if tid.isdigit() else None


def decode(r: httpx.Response) -> str:
    """The page as text: the charset the server names, else UTF-8, else the Central European ISO-8859-2."""
    if r.charset_encoding:
        return r.content.decode(r.charset_encoding, "replace")
    try:
        return r.content.decode("utf-8")
    except UnicodeDecodeError:
        return r.content.decode("iso-8859-2", "replace")


def extract(body: str) -> str | None:
    """The NFO text out of the tracker page: '' when the release has none, None for a login page."""
    m = PRE.search(body)
    if m:
        return html.unescape(re.sub(r"<br\s*/?>", "\n", m.group(1))).strip()
    if re.search(r'type=["\']?password', body, re.I):
        return None
    return ""


def fetch(info_url: str | None, indexer: str, template: str | None, transport=None) -> str | None:
    """A release's NFO text from its tracker ('' = it has none), or None when it cannot be read now."""
    url = page_of(info_url, template)
    if not url:
        return None
    jar = cookies(indexer)
    if not jar:
        log.warning("no %s session in Prowlarr, NFO skipped", indexer)
        return None
    with _gate:
        try:
            with httpx.Client(timeout=20, transport=transport, cookies=jar,
                              headers={"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"}) as client:
                r = client.get(url)
        except httpx.HTTPError as e:
            log.warning("NFO fetch from %s failed: %s", indexer, type(e).__name__)
            return None
    if r.status_code != 200:
        log.warning("NFO fetch from %s: HTTP %s", indexer, r.status_code)
        return None
    text = extract(decode(r))
    if text is None:
        log.warning("%s session expired, NFO skipped", indexer)
    return text


def resolution(info: dict) -> int:
    """Resolution class from the NFO picture size, 0 if it gives none. Judged by the width, because films are
    often cropped in height (1920×800 is 1080p)."""
    m = re.match(r"(\d+)×(\d+)", (info.get("video") or {}).get("res") or "")
    if not m:
        return 0
    w, h = int(m.group(1)), int(m.group(2))
    return 2160 if w >= 3200 or h >= 2000 else 1080 if w >= 1800 or h >= 1000 else 720 if w >= 1200 or h >= 700 else 480


# --- labels for the detail page -------------------------------------------------------------------------------
def _ch(ch) -> float:
    try:
        return float(ch)
    except (TypeError, ValueError):
        return 0


def _kbps(k) -> str:
    return f"{k / 1000:.1f}".replace(".", ",") + " Mbps" if k >= 1000 else f"{k} kbps"


def video_rate(info: dict) -> str:
    """The video bitrate for the detail page's Minőség column ('' when the NFO gives none)."""
    v = info.get("video") or {}
    if not v.get("kbps"):
        return ""
    if v.get("kbps_max"):
        lo, hi = _kbps(v["kbps"]), _kbps(v["kbps_max"])
        return f"{lo.split()[0]}–{hi}" if lo.split()[1] == hi.split()[1] else f"{lo}–{hi}"
    return _kbps(v["kbps"])


def labels(info: dict) -> list[tuple[str, str, str]]:
    """(css class, heading, text) per label: video (without its bitrate), every audio track, subtitles. Hungarian is "hu"; a Hungarian
    track with fewer channels than another language's best is also "weak"."""
    out = []
    v = info.get("video") or {}
    text = " · ".join(filter(None, [v.get("res"), v.get("codec")]))  # the bitrate goes to the Minőség column
    if text:
        out.append(("", "videó", text))
    other = max((_ch(t["ch"]) for t in info.get("audio", []) if t.get("lang") != "hu"), default=0)
    seen = set()
    for t in info.get("audio", []):
        text = " ".join(filter(None, [(t.get("lang") or "").upper(), t.get("codec"), t.get("ch")]))
        if t.get("kbps"):
            text += " · " + _kbps(t["kbps"])
        if text in seen:
            continue
        seen.add(text)
        cls = ""
        if t.get("lang") == "hu":
            cls = "hu weak" if 0 < _ch(t.get("ch")) < other else "hu"
        out.append((cls, "hang", text))
    subs = info.get("subs") or []
    if "hu" in subs:
        out.append(("hu", "felirat", "HU"))
    rest = [s.upper() for s in subs if s != "hu"]
    if rest:
        out.append(("", "felirat", ", ".join(rest[:5]) + (f" +{len(rest) - 5}" if len(rest) > 5 else "")))
    return out
