"""NFO reader against 24 real NFOs (12 from each of two trackers). Each expected value was checked by hand against the NFO text."""
from pathlib import Path

import sqlite3

import httpx
import pytest

from app import nfo
from app.nfo import extract, labels, page_of, parse

DIR = Path(__file__).parent / "nfo"
# file: (resolution, video codec, video kbit/s, ["lang codec channels kbit/s" per audio track], subtitle languages)
EXPECTED = {
    "a_1350019": ["1912×1072", "H.264", None, ["hu AC3 2.0 -", "es AC3 5.1 -"], []],
    "a_1350020": ["1920×1080", None, 7054, ["hu AAC 2.0 127", "en AAC 2.0 127"], []],
    "a_1350036": ["1920×820", "H.264", 11000, ["hu AC3 5.1 448", "fr AC3 5.1 448"], ["hu", "fr", "en"]],
    "a_1350063": ["1920×1080", "H.264", 7976, ["ko E-AC3 2.0 224"], ["ko", "en", "cs", "de", "es", "fr", "hu", "it", "ja", "pl"]],
    "a_1350072": [None, None, None, [], []],
    "a_1350081": ["1920×1080", "H.264", 7813, ["en E-AC3 5.1 384"], ["en", "cs", "es", "hu", "pl"]],
    "a_1350086": ["1920×1080", "H.264", None, ["hu AC3 5.1 448", "en AC3 5.1 640"], ["hu", "en"]],
    "a_1350089": ["1920×1080", "H.264", 10000, ["en E-AC3 5.1 640"], ["en", "cs", "de", "es", "fr", "hu", "it", "ja", "pl", "ru"]],
    "a_1350091": ["1920×1080", "H.264", 4779, ["hu AAC 2.0 96"], []],
    "a_1350092": ["1920×1080", "H.264", 5120, ["hu AC3 2.0 192", "ru AC3 1.0 224", "ru AC3 5.1 448"], ["en"]],
    "a_1350097": ["3840×2160", "HEVC", 94900, ["hu AC3 5.1 448", "en DTS-HD 5.1 2406", "en AC3 5.1 640", "en DTS-HD 2.0 1569", "en AC3 2.0 256", "en AC3 2.0 192"], ["hu", "en"]],
    "a_1350099": ["1920×800", "H.264", 9101, ["hu E-AC3 2.0 128", "en E-AC3 5.1 640"], ["hu", "en"]],
    "b_4293237": ["3840×2160", "HEVC", 14800, ["en E-AC3 5.1 640"], ["en", "cs", "de", "es", "fr", "hu", "it", "ja", "pl"]],
    "b_4293239": [None, None, None, [], []],
    "b_4293248": ["1920×1080", "H.264", 6063, ["en AAC 2.0 132"], ["en"]],
    "b_4293266": ["1920×1080", "H.264", 6647, ["en AC3 2.0 384"], ["en"]],
    "b_4293273": [None, "HEVC", 14600, ["en E-AC3 - 640"], ["en", "es", "fr", "de", "hu", "it", "pl"]],
    "b_4293303": ["1920×1080", None, 7054, ["hu AAC 2.0 127", "en AAC 2.0 127"], []],
    "b_4293361": ["1920×1080", "H.264", 8598, ["en E-AC3 5.1 640"], ["fr"]],
    "b_4293363": ["1920×1080", "H.264", 4779, ["hu AAC 2.0 96"], []],
    "b_4293364": ["3840×2160", "HEVC", 94900, ["hu AC3 5.1 448", "en DTS-HD 5.1 2406", "en AC3 5.1 640", "en DTS-HD 2.0 1569", "en AC3 2.0 256", "en AC3 2.0 192"], ["hu", "en"]],
    "b_4293365": ["1280×692", "H.264", 7743, ["hu AAC 2.0 185", "fr AC3 5.1 640"], ["hu", "fr", "en"]],
    "b_4293368": ["1920×1080", "H.264", 1166, ["ko AAC 2.0 192"], ["de", "en", "es", "fr", "hu", "it", "pl"]],
    "b_4293369": [None, None, None, [], []],
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_sample(name):
    body = (DIR / f"{name}.txt").read_text().partition("\n=====\n")[2]
    r = parse(body)
    tracks = [" ".join(str(t[k] or "-") for k in ("lang", "codec", "ch", "kbps")) for t in r["audio"]]
    assert [r["video"].get("res"), r["video"].get("codec"), r["video"].get("kbps"), tracks, r["subs"]] == EXPECTED[name]


def test_helpers():
    assert parse("") == {"video": {}, "audio": [], "subs": []}
    from app.nfo import channels, langs, rate
    assert rate("9 101 Kbps") == 9101 and rate("14.6 Mb/s") == 14600 and rate("AC3,192 Kbps") == 192
    assert rate("E-AC-3 640 kb/s") == 640 and channels("6 channels") == "5.1" and channels("2 csatorna") == "2.0"
    assert langs("es de magyar", codes=False) == ["hu"] and langs("hu-HU, en-GB") == ["hu", "en"]


def test_labels():
    info = {"video": {"res": "1280×692", "codec": "H.264", "kbps": 7743},
            "audio": [{"lang": "hu", "codec": "AAC", "ch": "2.0", "kbps": 185},
                      {"lang": "fr", "codec": "AC3", "ch": "5.1", "kbps": 640}],
            "subs": ["hu", "fr", "en", "cs", "de", "es", "it", "pl"]}
    assert labels(info) == [("", "videó", "1280×692 · H.264 · 7,7 Mbps"),
                            ("hu weak", "hang", "HU AAC 2.0 · 185 kbps"), ("", "hang", "FR AC3 5.1 · 640 kbps"),
                            ("hu", "felirat", "HU"), ("", "felirat", "FR, EN, CS, DE, ES +2")]
    same = {"audio": [{"lang": "hu", "ch": "5.1"}, {"lang": "en", "ch": "5.1"}, {"lang": "en", "ch": "5.1"}]}
    assert labels(same) == [("hu", "hang", "HU 5.1"), ("", "hang", "EN 5.1")]  # not weaker; duplicate dropped
    assert labels(parse("")) == []


def test_page_and_extract():
    tpl = "https://tracker.example/ajax.php?action=nfo&id={id}"
    assert page_of("https://tracker.example/details.php?id=1350099", tpl) == "https://tracker.example/ajax.php?action=nfo&id=1350099"
    assert page_of("https://tracker.example/details.php?id=1", None) is None  # no NFO page set for this tracker
    assert page_of("https://tracker.example/details.php?id=x", tpl) is None and page_of(None, tpl) is None
    latin2 = httpx.Response(200, content="<pre>Magyar hang: ő</pre>".encode("iso-8859-2"))
    assert nfo.decode(latin2) == "<pre>Magyar hang: ő</pre>"  # no charset named, not UTF-8
    assert extract("<div><pre class=x>Video: x264<br>A &amp; B</pre></div>") == "Video: x264\nA & B"
    assert extract("<html>no nfo here</html>") == ""
    assert extract('<form><input type="password" name="pass"></form>') is None  # session expired


def test_fetch_uses_prowlarr_session(tmp_path, monkeypatch):
    db = tmp_path / "prowlarr.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE Indexers (Id INTEGER, Name TEXT); CREATE TABLE IndexerStatus (ProviderId INTEGER, Cookies TEXT);"
                    "INSERT INTO Indexers VALUES (2, 'TrackerB'); INSERT INTO IndexerStatus VALUES (2, '{\"PHPSESSID\": \"abc\"}');")
    c.commit()
    c.close()
    monkeypatch.setattr(nfo, "PROWLARR_DB", str(db))
    nfo._cookies.clear()
    seen = {}

    def handler(req):
        seen.update(cookie=req.headers.get("cookie"), xhr=req.headers.get("x-requested-with"), url=str(req.url))
        return httpx.Response(200, content="<pre>Hang: Magyar AC3 5.1 448 kbps</pre>".encode())

    url, tpl = "https://tracker.example/details.php?id=7", "https://tracker.example/ajax.php?action=nfo&id={id}"
    assert nfo.fetch(url, "TrackerB", tpl, httpx.MockTransport(handler)) == "Hang: Magyar AC3 5.1 448 kbps"
    assert seen == {"cookie": "PHPSESSID=abc", "xhr": "XMLHttpRequest",
                    "url": "https://tracker.example/ajax.php?action=nfo&id=7"}
    assert nfo.fetch(url, "TrackerA", tpl, httpx.MockTransport(handler)) is None  # no session for it
    fail = httpx.MockTransport(lambda req: httpx.Response(503))
    assert nfo.fetch(url, "TrackerB", tpl, fail) is None


def test_resolution_from_nfo_beats_name():
    from app import db
    from app.arr import resolution_of
    assert resolution_of("Miami.Vice.2006.1080p.UHD.BluRay.x265-GOODWILL") == 1080  # stated number wins
    assert resolution_of("Movie.2020.UHD.BluRay.x265") == 2160 and resolution_of("Movie.4K.WEB") == 2160
    assert nfo.resolution(parse("Resolution: 1920x800")) == 1080
    assert nfo.resolution({"video": {"res": "3840×1600"}}) == 2160 and nfo.resolution({}) == 0
    assert db.resolution("X.2160p.WEB", "Video: 1920x1080 x264") == 1080
    assert db.resolution("X.2160p.WEB", "") == 2160 and db.resolution("X.720p", None) == 720
    conn = db.connect(":memory:")
    db.add_release(conn, {"guid": "g", "title": "X.2160p.WEB"}, None)
    assert db.set_nfo(conn, "g", "Video: 1920x1080") == 1080 and db.release(conn, "g")["resolution"] == 1080
