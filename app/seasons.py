"""Season / episode view of one series: what the trackers offer (all seasons, via a Prowlarr name search)
next to what the library already has, so the user can pick whole seasons or single episodes."""
from collections import defaultdict

from .arr import ep_codes, resolution_of, same_series
from .langs import matches


def res_of(r: dict) -> int:
    """The NFO's resolution when we stored the release's NFO (`nfo_res`), else the name's."""
    return r.get("nfo_res") or resolution_of(r["title"])


def _qualifies(r: dict, title: dict, min_res: int, language: str, tracker: str) -> bool:
    name = r["title"]
    return (same_series(name, title["title"], title.get("year"), title.get("imdb"), r.get("imdbId") or 0)
            and res_of(r) >= min_res and matches(name, language)
            and (not tracker or r.get("indexer", "").lower() == tracker.lower()))


def candidates(releases: list[dict], title: dict, min_res: int, language: str, tracker: str,
               code: str) -> list[dict]:
    """Our own search results that carry `code` (a pack 'S01' or an episode 'S01E02'), best resolution
    first, then most seeders: what to hand to Sonarr when its own search cannot see that season."""
    ok = [r for r in releases if _qualifies(r, title, min_res, language, tracker) and code in ep_codes(r["title"])]
    return sorted(ok, key=lambda r: (res_of(r), r.get("seeders") or 0), reverse=True)


def availability(releases: list[dict], title: dict, min_res: int, language: str, tracker: str,
                 library_eps: list[dict] | None) -> list[dict]:
    """One dict per season, sorted: packs on offer, and every episode with its state.
    Episode state: have (file on disk) · queued (downloading) · get (on a tracker) · none (known, not offered).
    With a tracker chosen, a season offered only by the other trackers gets `elsewhere` = those trackers
    (shown dimmed, nothing to tick), so it does not look missing."""
    view = _availability(releases, title, min_res, language, tracker, library_eps)
    if not tracker:
        return view
    mine = {s["season"]: s for s in view}
    for s in _availability(releases, title, min_res, language, "", library_eps):
        if not s["offered"] or mine.get(s["season"], {}).get("offered"):
            continue
        others = sorted({*s["pack_trackers"], *(t for e in s["eps"] for t in e["trackers"])}, key=str.lower)
        if s["season"] in mine:
            mine[s["season"]]["elsewhere"] = others
        else:
            mine[s["season"]] = dict(s, eps=[], pack_trackers=[], pack_offers=[], pack_best=0, offered=False,
                                     elsewhere=others)
    return [mine[n] for n in sorted(mine)]


def _availability(releases: list[dict], title: dict, min_res: int, language: str, tracker: str,
                  library_eps: list[dict] | None) -> list[dict]:
    seasons: dict[int, dict] = defaultdict(lambda: {"packs": [], "eps": {}})
    for r in releases:
        name = r["title"]
        if not _qualifies(r, title, min_res, language, tracker):
            continue
        for c in ep_codes(name):
            s = int(c[1:3])
            entry = {"tracker": r.get("indexer", ""), "res": res_of(r), "seeders": r.get("seeders") or 0}
            if len(c) == 3:  # season pack
                seasons[s]["packs"].append(entry)
            else:
                seasons[s]["eps"].setdefault(int(c[4:]), []).append(entry)

    have, queued, known = set(), set(), set()
    for e in library_eps or []:
        if e["seasonNumber"] == 0:
            continue
        key = (e["seasonNumber"], e["episodeNumber"])
        known.add(key)
        if e.get("hasFile"):
            have.add(key)
        elif e.get("queued"):
            queued.add(key)

    for s, n in known:
        seasons[s]["eps"].setdefault(n, [])

    out = []
    for s in sorted(seasons):
        data = seasons[s]
        eps = []
        for n in sorted(data["eps"]):
            offers = data["eps"][n]
            state = ("have" if (s, n) in have else "queued" if (s, n) in queued
                     else "get" if offers or data["packs"] else "none")
            eps.append({"code": f"S{s:02d}E{n:02d}", "n": n, "state": state,
                        "trackers": sorted({o["tracker"] for o in offers}, key=str.lower),
                        "best": max((o["res"] for o in offers), default=0)})
        total_known = sum(1 for k in known if k[0] == s)
        have_count = sum(1 for e in eps if e["state"] == "have")
        out.append({
            "season": s, "eps": eps,
            "pack_trackers": sorted({p["tracker"] for p in data["packs"]}, key=str.lower),
            "pack_best": max((p["res"] for p in data["packs"]), default=0),
            # per tracker: best resolution and most seeders of its packs, to choose where a season comes from
            "pack_offers": [{"tracker": tr, "res": max(p["res"] for p in data["packs"] if p["tracker"] == tr),
                             "seeders": max(p["seeders"] for p in data["packs"] if p["tracker"] == tr)}
                            for tr in sorted({p["tracker"] for p in data["packs"]}, key=str.lower)],
            "complete": bool(total_known) and have_count == total_known,
            "have": have_count, "total": total_known or None,
            "offered": bool(data["packs"]) or any(e["state"] == "get" for e in eps),
            "elsewhere": [],
        })
    return out
