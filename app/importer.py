"""A finished download gets its place among the movies, by hardlink (the same file under a second name):
no extra space, and the original stays where the download client shares it. Nothing is ever moved, overwritten or
deleted here. When it is not clear which file is the movie, it stops with a reason instead of guessing.

The download client, balimedia and Jellyfin must see the files under the same path (e.g. all three as /data)."""
import errno
import os
import re

VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg"}
SUBS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt"}
ARCHIVE = re.compile(r"(?i)\.(rar|r\d\d|zip|7z)$")
_SAMPLE = re.compile(r"(?i)(?<![a-z0-9])(sample|minta|trailer|proof)(?![a-z0-9])")
_EXTRAS = {"extras", "extra", "featurettes", "featurette", "bonus", "behind the scenes", "deleted scenes", "trailers",
           "sample", "samples", "minta"}
_LANGS = {"hu": "hu", "hun": "hu", "hungarian": "hu", "magyar": "hu", "en": "en", "eng": "en", "english": "en", "angol": "en"}


class ImportProblem(Exception):
    """Readable reason, shown on the movie's page."""


def safe_name(text: str) -> str:
    """A title as a file name on any system."""
    text = re.sub(r"\s*:\s*", " - ", text)
    text = re.sub(r'[/\\*?"<>|\x00-\x1f]', " ", text)
    return " ".join(text.split()).strip(". ")[:150].strip(". ")


def _files(content: str) -> list[str]:
    if os.path.isfile(content):
        return [content]
    out = []
    for folder, dirs, names in os.walk(content):  # does not follow links
        dirs.sort()
        out += [os.path.join(folder, n) for n in sorted(names) if not os.path.islink(os.path.join(folder, n))]
    return out


def _without(title: str, stem: str) -> str:
    """The file's name without the title in it: 'Trailer.Park.Boys.S01E01' is an episode, not a trailer."""
    words = re.findall(r"[^\W_]+", re.sub(r"\s*\(\d{4}\)$", "", title))
    return re.sub(rf"(?i)(?<![^\W_]){r'[\W_]+'.join(words)}(?![^\W_])", " ", stem, count=1) if words else stem


def _extra(path: str, content: str, title: str = "") -> bool:
    """A sample, trailer or bonus, judged by the file's name and its folder inside the download."""
    if path == content:
        return False
    *folders, name = os.path.relpath(path, content).split(os.sep)
    return bool(_SAMPLE.search(_without(title, os.path.splitext(name)[0]))) or any(d.lower() in _EXTRAS for d in folders)


def is_sample(path: str, title: str = "") -> bool:
    """The same for a path inside a release that is not downloaded yet. title: of the movie or series it belongs to."""
    return _extra(os.path.join(os.sep, path), os.sep, title)


def pick(content: str, title: str = "") -> tuple[str, list[str]]:
    """The movie file of a download and its subtitles."""
    if not os.path.exists(content):
        raise ImportProblem(f"a balimedia nem látja a letöltött fájlt itt: {content}")
    files = _files(content)
    if any(os.sep + "BDMV" + os.sep in f or os.sep + "VIDEO_TS" + os.sep in f for f in files) or \
            any(f.lower().endswith(".iso") for f in files):
        raise ImportProblem("teljes lemezmásolat, ezt kézzel kell elrendezni")
    videos = [f for f in files if os.path.splitext(f)[1].lower() in VIDEO]
    videos = [f for f in videos if not _extra(f, content, title)] or videos  # or: its title in another language is like that
    videos.sort(key=os.path.getsize, reverse=True)
    if not videos:
        raise ImportProblem("tömörített kiadás, ezt kézzel kell kicsomagolni" if any(ARCHIVE.search(f) for f in files)
                            else "nincs benne videófájl")
    if len(videos) > 1 and os.path.getsize(videos[1]) > os.path.getsize(videos[0]) * 0.3:
        raise ImportProblem("több film vagy több részre vágott film van benne, ezt kézzel kell elrendezni")
    return videos[0], [f for f in files if os.path.splitext(f)[1].lower() in SUBS and not _extra(f, content, title)]


def sub_suffix(path: str) -> str:
    """'Film.hun.forced.srt' -> '.hu.forced.srt', the way Jellyfin reads it."""
    stem, ext = os.path.splitext(os.path.basename(path))
    words = [w for w in re.split(r"[^a-z]+", stem.lower()) if w][-3:]
    lang = next((_LANGS[w] for w in reversed(words) if w in _LANGS), "")
    return (f".{lang}" if lang else "") + (".forced" if "forced" in words else "") + ext.lower()


def _link(source: str, target: tuple[str, str]) -> str:
    """Hardlink `source` as `target` (path without extension, extension); when another file has that name, the next free ' v2', ' v3'… Returns the path.
    A file that is already there as the same file counts as done."""
    base, ext = target
    for n in range(1, 100):
        path = f"{base}{f' v{n}' if n > 1 else ''}{ext}"
        try:
            os.link(source, path)
            return path
        except FileExistsError:
            if os.path.samefile(source, path):
                return path
        except OSError as e:
            if e.errno == errno.EXDEV:
                raise ImportProblem("a letöltések és a média mappája nem egy lemezen (vagy nem egy csatoláson) van") from None
            raise ImportProblem(f"nem sikerült a média mappájába tenni: {e.strerror}") from None
    raise ImportProblem("túl sok azonos nevű fájl van a média mappájában")


def place(content: str, folder: str, title: str, year: int | None, resolution: int) -> str:
    """Put a finished download among the movies: <folder>/Title (Year)/Title (Year) - 1080p.mkv. Returns that path."""
    if not os.path.isdir(folder):
        raise ImportProblem(f"a balimedia nem látja a filmek mappáját: {folder}")
    video, subs = pick(content, title)
    name = safe_name(title)
    if not name:
        raise ImportProblem("a film címéből nem lehet mappanevet csinálni")
    name += f" ({year})" if year else ""
    return _place(video, subs, _subfolder(folder, name), name, resolution)


def _subfolder(folder: str, name: str) -> str:
    path = os.path.join(folder, name)
    try:
        if not os.path.isdir(path):
            os.mkdir(path)
            owner = os.stat(folder)  # we may run as root: the folder should belong to whoever owns the others
            os.chown(path, owner.st_uid, owner.st_gid)
    except OSError as e:
        raise ImportProblem(f"nem sikerült mappát létrehozni: {e.strerror}") from None
    return path


def _place(video: str, subs: list[str], home: str, name: str, resolution: int) -> str:
    placed = _link(video, (os.path.join(home, name + (f" - {resolution}p" if resolution else "")),
                           os.path.splitext(video)[1].lower()))
    stem = os.path.splitext(placed)[0]
    for sub in subs:
        suffix, ext = os.path.splitext(sub_suffix(sub))
        _link(sub, (stem + suffix, ext))
    return placed


def show_folder(folder: str) -> str:
    """The folder of the series; made when only it is missing (when the one above is not there, the disk is not either)."""
    if not os.path.isdir(folder):
        above, name = os.path.split(folder.rstrip("/"))
        if not name or not os.path.isdir(above):
            raise ImportProblem(f"a balimedia nem látja a sorozatok mappáját: {folder}")
        _subfolder(above, name)
    return folder


def episodes(files: list[str], codes_of, alone: list[str], title: str = "") -> list[tuple[list[str], str, list[str]]]:
    """The episodes among the finished files -> [(its codes, video, subtitles)]. `alone` = the codes of a release that is a
    single episode: then its one video needs no code of its own."""
    videos, subs = {}, {}
    for f in files:
        ext = os.path.splitext(f)[1].lower()
        codes = tuple(codes_of(f))
        if ext in VIDEO and not is_sample(f, title):
            if codes and (codes not in videos or os.path.getsize(f) > os.path.getsize(videos[codes])):
                videos[codes] = f
        elif ext in SUBS and codes:
            subs.setdefault(codes, []).append(f)
    if not videos and alone:
        found = [f for f in files if os.path.splitext(f)[1].lower() in VIDEO and not is_sample(f, title)]
        if len(found) == 1:
            videos = {tuple(alone): found[0]}
            subs = {tuple(alone): [f for f in files if os.path.splitext(f)[1].lower() in SUBS]}
    return [(list(codes), video, subs.get(codes, [])) for codes, video in sorted(videos.items())]


def _season(home: str, n: int) -> str:
    """The season's folder as it is already called there ("Season 1", "Specials"), else "Season 01"."""
    called = re.compile(rf"season\s*0*{n}" + ("|specials" if n == 0 else ""), re.I)
    return next((d for d in sorted(os.listdir(home)) if called.fullmatch(d) and os.path.isdir(os.path.join(home, d))), f"Season {n:02d}")


def place_episode(video: str, subs: list[str], folder: str, title: str, year: int | None, codes: list[str], resolution: int,
                  known: str = "") -> str:
    """<folder>/Title (Year)/Season 01/Title S01E02 - 1080p.mkv; a double episode is S01E01-E02. `known` = the folder where
    the player already has this series: when it is there, the episode joins the others, whatever that folder is called."""
    name = safe_name(title)
    if not name:
        raise ImportProblem("a sorozat címéből nem lehet mappanevet csinálni")
    show_folder(folder)
    if not known or known in (".", "..") or not os.path.isdir(os.path.join(folder, known)):
        known = name + (f" ({year})" if year else "")
    home = _subfolder(folder, known)
    home = _subfolder(home, _season(home, int(codes[0][1:3])))
    mark = codes[0] + (f"-{codes[-1][3:]}" if len(codes) > 1 else "")
    return _place(video, subs, home, f"{name} {mark}", resolution)


def check(downloads: str, folder: str, shows: str = "") -> tuple[bool, str]:
    """For the settings page: can a download be linked among the movies and the series?"""
    if shows and os.path.isdir(shows) and os.path.isdir(downloads) and os.stat(downloads).st_dev != os.stat(shows).st_dev:
        return False, "a sorozatok mappája másik lemezen van, mint a letöltések"
    if shows and not os.path.isdir(shows) and not os.path.isdir(os.path.dirname(shows.rstrip("/"))):
        return False, f"a balimedia nem látja: {shows}"
    for path in (downloads, folder):
        if not os.path.isdir(path):
            return False, f"a balimedia nem látja: {path}"
    if os.stat(downloads).st_dev != os.stat(folder).st_dev:
        return False, "a két mappa nem egy lemezen van"
    if not os.access(folder, os.W_OK):
        return False, "a filmek mappája nem írható"
    return True, "a mappák rendben"
