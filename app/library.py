"""Library sync: Radarr/Sonarr are the source of truth for what is already on disk.

movie : in Radarr with a file → have; in Radarr without file → requested; gone from Radarr → new
series: in Sonarr with ≥1 episode file → have, else requested; plus per-episode state:
        missing = monitored, no file, not downloading · queued = downloading now
"""
import logging

from . import db
from .arr import MOVIE, SERIES, Library

log = logging.getLogger("balimedia.library")


def code(season: int, episode: int) -> str:
    return f"S{season:02d}E{episode:02d}"


def sync(conn, libs: dict[str, Library], only_id: int | None = None) -> None:
    _sync_movies(conn, libs[MOVIE], only_id)
    _sync_series(conn, libs[SERIES], only_id)
    conn.commit()


def _targets(conn, kind, only_id):
    return [t for t in db.library_titles(conn, kind) if only_id is None or t["id"] == only_id]


def _gone(t) -> str:
    return "new" if t["status"] in ("have", "requested") else t["status"]


def _sync_movies(conn, radarr: Library, only_id) -> None:
    targets = _targets(conn, MOVIE, only_id)
    if not targets:
        return
    by_tmdb = {m["tmdbId"]: m for m in radarr.get("/api/v3/movie")}
    for t in targets:
        m = by_tmdb.get(t["ext_id"])
        if not m:
            db.set_library_state(conn, t["id"], _gone(t))
            continue
        res = (((m.get("movieFile") or {}).get("quality") or {}).get("quality") or {}).get("resolution")
        db.set_library_state(conn, t["id"], "have" if m["hasFile"] else "requested", m["id"], res)


def _sync_series(conn, sonarr: Library, only_id) -> None:
    targets = _targets(conn, SERIES, only_id)
    if not targets:
        return
    by_tvdb = {s["tvdbId"]: s for s in sonarr.get("/api/v3/series")}
    queue = sonarr.get("/api/v3/queue", pageSize=1000).get("records", [])
    queued_ids = {r.get("episodeId") for r in queue if r.get("episodeId")}
    for t in targets:
        s = by_tvdb.get(t["ext_id"])
        if not s:
            db.set_library_state(conn, t["id"], _gone(t))
            continue
        missing, queued = [], []
        for e in sonarr.get("/api/v3/episode", seriesId=s["id"]):
            if e["hasFile"] or not e["monitored"] or e["seasonNumber"] == 0:
                continue
            (queued if e["id"] in queued_ids else missing).append(code(e["seasonNumber"], e["episodeNumber"]))
        files = (s.get("statistics") or {}).get("episodeFileCount", 0)
        db.set_library_state(conn, t["id"], "have" if files else "requested", s["id"],
                             missing=missing, queued=queued)


def _poster(item: dict) -> str | None:
    for img in item.get("images", []):
        if img.get("coverType") == "poster":
            return img.get("remoteUrl")
    return None


def _grabs(lib: Library) -> list[dict]:
    """Every 'grabbed' event of the app's history (eventType 1), oldest first."""
    out, page = [], 1
    while True:
        d = lib.get("/api/v3/history", pageSize=1000, page=page, eventType=1)
        out += d.get("records", [])
        if page * 1000 >= d.get("totalRecords", 0):
            return sorted(out, key=lambda r: r.get("date", ""))
        page += 1


def _tracker(grab: dict) -> str | None:
    """'Tracker (Prowlarr)' → 'Tracker'."""
    name = (grab.get("data") or {}).get("indexer")
    return name.split(" (")[0] if name else None


def _sources(grabs: list[dict], key: str, owner_id: int, scene_names: set[str]) -> list[str]:
    """Trackers the files on disk came from: grabs whose release name equals a file's scene name;
    if none match (renamed/imported by hand), every tracker the title was ever grabbed from."""
    mine = [g for g in grabs if g.get(key) == owner_id]
    exact = {_tracker(g) for g in mine if g.get("sourceTitle") in scene_names}
    found = exact or {_tracker(g) for g in mine}
    return sorted(filter(None, found), key=str.lower)


def collection(libs: dict[str, Library]) -> list[dict]:
    """Everything already on disk ("Saját média"), newest file first.
    Movies: Radarr movies with a file, dated by the file. Series: Sonarr series with ≥1 episode file,
    dated by their newest episode file."""
    items = []
    movie_grabs, series_grabs = _grabs(libs[MOVIE]), _grabs(libs[SERIES])
    for m in libs[MOVIE].get("/api/v3/movie"):
        if not m.get("hasFile"):
            continue
        f = m.get("movieFile") or {}
        items.append({
            "kind": MOVIE, "ext_id": m["tmdbId"], "title": m["title"], "year": m.get("year"),
            "poster": _poster(m), "added": f.get("dateAdded") or m.get("added") or "",
            "res": ((f.get("quality") or {}).get("quality") or {}).get("resolution"),
            "slug": m.get("titleSlug"),
            "trackers": _sources(movie_grabs, "movieId", m["id"], {f.get("sceneName")} - {None}),
        })
    for s in libs[SERIES].get("/api/v3/series"):
        st = s.get("statistics") or {}
        if not st.get("episodeFileCount"):
            continue
        files = libs[SERIES].get("/api/v3/episodefile", seriesId=s["id"])
        items.append({
            "kind": SERIES, "ext_id": s["tvdbId"], "title": s["title"], "year": s.get("year"),
            "poster": _poster(s), "added": max((f.get("dateAdded", "") for f in files), default=s.get("added", "")),
            "res": max(((((f.get("quality") or {}).get("quality") or {}).get("resolution")) or 0 for f in files), default=0) or None,
            "slug": s.get("titleSlug"), "eps_have": st.get("episodeFileCount"), "eps_total": st.get("episodeCount"),
            "trackers": _sources(series_grabs, "seriesId", s["id"], {f.get("sceneName") for f in files} - {None}),
        })
    items.sort(key=lambda i: i["added"], reverse=True)
    return items


_CODECS = {"h264": "H.264", "x264": "H.264", "avc": "H.264", "h265": "H.265", "x265": "H.265", "hevc": "H.265",
           "av1": "AV1", "vp9": "VP9", "mpeg2": "MPEG-2", "xvid": "XviD"}


def _langs(text: str | None) -> str:
    """'hun/eng/eng' -> 'hun, eng' (Radarr/Sonarr list one entry per track)."""
    seen = []
    for part in (text or "").replace(",", "/").split("/"):
        part = part.strip().lower()
        if part and part not in seen:
            seen.append(part)
    return ", ".join(seen)


def file_info(f: dict) -> dict:
    """One movie / episode file, in the words the detail page shows."""
    mi = f.get("mediaInfo") or {}
    quality = (f.get("quality") or {}).get("quality") or {}
    codec = _CODECS.get((mi.get("videoCodec") or "").lower(), mi.get("videoCodec") or "")
    channels = mi.get("audioChannels")
    return {
        "quality": quality.get("name"), "res": quality.get("resolution"), "size": f.get("size") or 0,
        "video": " · ".join(filter(None, (codec, mi.get("videoDynamicRangeType") or ("SDR" if codec else "")))),
        "audio": " · ".join(filter(None, (" ".join(filter(None, (mi.get("audioCodec"), str(channels) if channels else ""))),
                                          _langs(mi.get("audioLanguages"))))),
        "subs": _langs(mi.get("subtitles")), "release": f.get("sceneName") or f.get("relativePath"),
        "added": (f.get("dateAdded") or "")[:10],
    }


def details(lib: Library, ext_id: int) -> dict | None:
    """What the library holds of one title, for its detail page; None when it is not in Radarr/Sonarr."""
    item = lib.find(ext_id)
    if not item:
        return None
    profiles = {p["id"]: p["name"] for p in lib.profiles()}
    out = {"arr_id": item["id"], "monitored": item.get("monitored"), "path": item.get("path"),
           "profile": profiles.get(item.get("qualityProfileId"), str(item.get("qualityProfileId"))),
           "slug": item.get("titleSlug"), "added": (item.get("added") or "")[:10]}
    if lib.kind == MOVIE:
        f = item.get("movieFile")
        out["file"] = file_info(f) if f else None
        return out
    files = [file_info(f) for f in lib.get("/api/v3/episodefile", seriesId=item["id"])]
    st = item.get("statistics") or {}
    out["summary"] = {
        "files": len(files), "size": sum(f["size"] for f in files),
        "qualities": sorted({f["quality"] for f in files if f["quality"]}),
        "video": sorted({f["video"] for f in files if f["video"]}),
        "audio": sorted({f["audio"] for f in files if f["audio"]}),
        "subs": sorted({f["subs"] for f in files if f["subs"]}),
        "have": st.get("episodeFileCount", 0), "total": st.get("episodeCount", 0),
    }
    out["seasons"] = [{"season": s["seasonNumber"], "monitored": s.get("monitored"),
                       "have": (s.get("statistics") or {}).get("episodeFileCount", 0),
                       "total": (s.get("statistics") or {}).get("totalEpisodeCount", 0),
                       "size": (s.get("statistics") or {}).get("sizeOnDisk", 0)}
                      for s in item.get("seasons", []) if s["seasonNumber"] > 0]
    return out


def as_lookup(item: dict) -> dict:
    """A Radarr/Sonarr library entry is shaped like a lookup result; add the poster field lookups carry."""
    return dict(item, remotePoster=_poster(item))
