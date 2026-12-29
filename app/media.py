"""Standalone mode: what is on the disk, as the players (Jellyfin, Plex) know it: they have already read every file. Movies
are tied to ours by TMDB id only; one the player could not identify is shown, but never taken for a movie we know."""
from .arr import MOVIE, SERIES

_CODECS = {"h264": "H.264", "hevc": "H.265", "av1": "AV1", "vp9": "VP9", "mpeg2video": "MPEG-2", "mpeg4": "XviD", "vc1": "VC-1"}
_AUDIO = {"eac3": "E-AC3", "ac3": "AC3", "truehd": "TrueHD", "dts": "DTS", "aac": "AAC", "flac": "FLAC", "opus": "Opus", "mp3": "MP3"}


def resolution(width: int | None, height: int | None) -> int:
    """By the width too: films are often cropped in height (1920×800 is 1080p)."""
    w, h = width or 0, height or 0
    if not w and not h:
        return 0
    return 2160 if w >= 3200 or h >= 2000 else 1080 if w >= 1800 or h >= 1000 else 720 if w >= 1200 or h >= 700 else 480


def _unique(items) -> str:
    return ", ".join(dict.fromkeys(i for i in items if i))


def version(source: dict, added: str) -> dict:
    """One file of a movie, in the words of the "a lemezen" box."""
    streams = source.get("MediaStreams") or []
    of = lambda kind: [s for s in streams if s.get("Type") == kind]
    video = (of("Video") or [{}])[0]
    res = resolution(video.get("Width"), video.get("Height"))
    audio = [" ".join(filter(None, (s.get("Language"), _AUDIO.get(s.get("Codec"), (s.get("Codec") or "").upper()), s.get("ChannelLayout"))))
             for s in of("Audio")]
    path = source.get("Path") or ""
    return {"quality": f"{res}p" if res else "?", "res": res, "size": source.get("Size") or 0, "path": path,
            "video": " · ".join(filter(None, (_CODECS.get(video.get("Codec"), (video.get("Codec") or "").upper()),
                                              video.get("VideoRangeType") or ""))),
            "audio": _unique(audio), "subs": _unique(s.get("Language") for s in of("Subtitle")),
            "release": path.replace("\\", "/").rsplit("/", 1)[-1], "added": added[:10]}


def merge(collections) -> list[dict]:
    """The titles of several players as one list; the first player's word counts for one that more of them have."""
    out = {}
    for i in (i for c in collections for i in c):
        out.setdefault((i.get("kind"), i["ext_id"] or (i["files"][0]["path"] if i["files"] else i["title"])), i)
    return sorted(out.values(), key=lambda i: i["added"], reverse=True)


def shows_without_gone(items: list[dict], gone) -> list[dict]:
    """The same for the episodes of series; a series with none left goes too."""
    out = []
    for i in items:
        paths = {c: [p for p in files if not gone(p)] for c, files in i["paths"].items()}
        eps = {c: res for c, res in i["eps"].items() if paths.get(c) or not i["paths"].get(c)}
        if eps:
            out.append(dict(i, eps=eps, paths={c: paths.get(c, []) for c in eps}, eps_have=len(eps), res=max(eps.values()) or None))
    return out


def without_gone(items: list[dict], gone) -> list[dict]:
    """Without the files that were deleted since the player last looked: it lists them until its next scan is over."""
    out = []
    for i in items:
        files = [f for f in i["files"] if not gone(f["path"])]
        if files or not i["files"]:
            out.append(i if len(files) == len(i["files"]) else dict(i, files=files, res=files[0]["res"] or None))
    return out


def collection(items: list[dict], player: str) -> list[dict]:
    """A player's movies in the shape of library.collection, newest first; `files` holds the versions, best first."""
    out = []
    for i in items:
        ids = {k.lower(): str(v) for k, v in (i.get("ProviderIds") or {}).items()}
        added = i.get("DateCreated") or ""
        files = sorted((version(s, added) for s in i.get("MediaSources") or []), key=lambda f: (f["res"], f["size"]), reverse=True)
        if not files:
            continue
        out.append({"kind": MOVIE, "ext_id": int(ids["tmdb"]) if ids.get("tmdb", "").isdigit() else None, "title": i.get("Name") or "", "year": i.get("ProductionYear"), "added": added, "res": files[0]["res"] or None,
                    "poster": f"/media/poster/{player}/{i['Id']}" if (i.get("ImageTags") or {}).get("Primary") else None,
                    "trackers": [], "files": files})
    return sorted(out, key=lambda i: i["added"], reverse=True)


def shows(items: list[dict], player: str) -> list[dict]:
    """A player's series that have a file; ext_id = the TMDB id, `eps` = {"S01E02": resolution}, `paths` = its files."""
    out = []
    for i in items:
        eps, paths = {}, {}
        for e in i["Episodes"]:
            for n in range(e["e"], max(e["to"] or 0, e["e"]) + 1):  # one file may hold several
                code = f"S{e['s']:02d}E{n:02d}"
                eps[code] = max(eps.get(code, 0), resolution(e["w"], e["h"]))
                paths.setdefault(code, []).extend(e.get("files") or [])
        if not eps:
            continue
        ids = {k.lower(): str(v) for k, v in (i.get("ProviderIds") or {}).items()}
        out.append({"kind": SERIES, "ext_id": int(ids["tmdb"]) if ids.get("tmdb", "").isdigit() else None, "title": i.get("Name") or "",
                    "year": i.get("ProductionYear"), "added": i.get("DateCreated") or "", "res": max(eps.values()) or None,
                    "poster": f"/media/poster/{player}/{i['Id']}" if (i.get("ImageTags") or {}).get("Primary") else None,
                    "trackers": [], "files": [], "eps": eps, "paths": paths, "folder": (i.get("Path") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1], "eps_have": len(eps), "eps_total": None})
    return out
