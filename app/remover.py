"""Taking a movie or episodes off the disk. The file in the library and the one the download client shares are one
file under two names, so space is only freed when both are gone. The download is found by that identity (device and inode),
never by its name, and one that also holds something else is left alone.

Nothing is deleted here that `look` has not listed: look() says what there is, delete_files() removes just that."""
import logging
import os

from .importer import SUBS, VIDEO, is_sample

log = logging.getLogger("balimedia")
HELPER = ".plexmatch"  # a few lines other programs leave in a series' folder for Plex; worth nothing without the series
SHORT_DAYS = 3  # sharing for less than this gets a warning: many trackers mind it


def _inside(path: str, folder: str) -> bool:
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return folder != os.sep and path.startswith(folder.rstrip(os.sep) + os.sep)


def _identity(path: str) -> str:
    s = os.stat(path, follow_symlinks=False)
    return f"{s.st_dev}:{s.st_ino}"


def _videos(content: str, title: str = "") -> dict[str, str]:
    """{path: identity} of the video files of a download, without samples (when it looks like nothing but samples, all count)."""
    found = [content] if os.path.isfile(content) else [os.path.join(d, n) for d, _, names in os.walk(content) for n in names]
    found = [p for p in found if os.path.splitext(p)[1].lower() in VIDEO]
    out = {}
    for path in [p for p in found if p == content or not is_sample(os.path.relpath(p, content), title)] or found:
        try:
            out[path] = _identity(path)
        except OSError:
            pass
    return out


def subtitles(video: str) -> list[str]:
    """The subtitles beside a video that carry its name: 'Film - 1080p.hu.srt', but not those of 'Film - 1080p v2'."""
    folder, stem = os.path.dirname(video), os.path.splitext(os.path.basename(video))[0]
    return sorted(os.path.join(folder, n) for n in os.listdir(folder)
                  if n.startswith(stem + ".") and os.path.splitext(n)[1].lower() in SUBS)


def look(paths, items: list[dict], folder: str, download_folder: str, together: bool = False, title: str = "") -> list[dict]:
    """What can be deleted: one entry for each file, with the downloads that hold the same file. together = all of these go at
    once (episodes), so a pack may go when every video in it is one of them; else a download may hold only that one file.
    items: the client's downloads (hash, name, path, days, ratio), [] when it cannot be asked."""
    contents = [(i, _videos(i["path"], title)) for i in items if i["path"] and _inside(i["path"], download_folder)]
    out, seen, wanted = [], set(), set()
    if together:
        wanted = {_identity(p) for p in paths if os.path.isfile(p) and not os.path.islink(p) and _inside(p, folder)}
    for path in paths:
        entry = {"id": "", "path": path, "size": 0, "subs": [], "downloads": [], "kept": [], "why": "", "frees": 0, "links": 1}
        if os.path.islink(path) or not os.path.isfile(path):
            entry["why"] = "a balimedia ezen az útvonalon nem látja"
        elif not _inside(path, folder):
            entry["why"] = "nincs a beállított médiamappában"
        elif not os.access(os.path.dirname(path), os.W_OK):
            entry["why"] = "a mappája nem írható"
        if entry["why"]:
            out.append(entry)
            continue
        me = _identity(path)
        if me in seen:
            continue
        seen.add(me)
        stat, names = os.stat(path), set()
        for i, videos in contents:
            same = {p for p, identity in videos.items() if identity == me}
            if same and (len(same) == len(videos) or together and set(videos.values()) <= wanted):
                entry["downloads"].append(i)
                names |= same
            elif same:
                entry["kept"].append(i)
        entry |= {"id": me, "size": stat.st_size, "subs": subtitles(path), "links": stat.st_nlink}
        entry["frees"] = stat.st_size if stat.st_nlink <= 1 + len(names) else 0
        out.append(entry)
    return out


def only_this(item: dict, download_folder: str, title: str = "") -> bool:
    """May a download with nothing in the library go? Not when one of its videos has another name somewhere: it is in use."""
    return bool(item["path"]) and _inside(item["path"], download_folder) and all(os.stat(p).st_nlink == 1 for p in _videos(item["path"], title))


def delete_files(entry: dict, folder: str) -> None:
    """The video, its subtitles, and the folders this leaves empty. Raises OSError when the video stays."""
    if _identity(entry["path"]) != entry["id"] or not _inside(entry["path"], folder):
        raise OSError(0, "a fájl közben megváltozott")
    os.unlink(entry["path"])
    for sub in entry["subs"]:
        try:
            os.unlink(sub)
        except OSError as e:
            log.warning("a subtitle could not be deleted: %s", e.strerror)
    home = os.path.dirname(entry["path"])
    while _inside(home, folder):  # never the media folder itself
        try:
            if os.listdir(home) == [HELPER]:
                os.unlink(os.path.join(home, HELPER))
            os.rmdir(home)  # refuses when anything is left in it
        except OSError:
            break
        home = os.path.dirname(home)
