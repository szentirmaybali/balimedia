"""telepito.sh against a made-up docker command."""
import os
import subprocess
from pathlib import Path

import pytest

from app import config, db, selfcheck

SCRIPT = Path(__file__).parent.parent / "telepito.sh"
FAKE = r'''#!/bin/bash
echo "$*" | head -n1 >> "$FAKE/calls"
case "$1 ${2:-}" in
  "version "*) [ -f "$FAKE/err" ] && { cat "$FAKE/err" >&2; exit 1; }; echo 29.1.3 ;;
  "compose version") cat "$FAKE/compose" ;;
  "info "*) echo /var/lib/docker ;;
  "ps "*) cut -d'|' -f1 "$FAKE/ps" ;;
  "inspect "*) case "${!#}" in vpnid) echo "8080/tcp=8080@;" ;; *) cat "$FAKE/ps" ;; esac ;;
  "compose "*) cat > "$FAKE/stdin"; case "$*" in *logs*) echo "The WebUI administrator password was not set. A temporary password is provided for this session: abc123XYZ" ;;
    *"setup apps"*) mv "$FAKE/stdin" "$FAKE/answers"; printf 'ok\tProwlarr: kész\n' ;; *"setup trackers"*) printf 'ok\tTrackerA: 15 friss kiadás\n' ;; *"setup folders"*) printf 'ok\tMappák: jó\n' ;; esac ;;
  "exec "*) case "$*" in *DefaultSavePath*) cat "$FAKE/save" ;; *"test -w"*) [ ! -f "$FAKE/readonly" ] ;; *selfcheck.py) exit 0 ;; *) cat "$FAKE/self" ;; esac ;;
esac
'''


@pytest.fixture
def machine(tmp_path):
    """run(*containers, ...) -> (exit code, text)"""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/docker").write_text(FAKE)
    (tmp_path / "bin/docker").chmod(0o755)
    (tmp_path / "bin/curl").write_text("#!/bin/bash\nexit 0\n")
    (tmp_path / "bin/curl").chmod(0o755)
    disk = tmp_path / "disk"
    for d in ("downloads", "media/movies", "media/tv"):
        (disk / d).mkdir(parents=True)

    def run(*containers, compose="2.40.3", err=None, own="ok\tminden jó", args=("--check",), save="/downloads/", writable=True, answers=()):
        (tmp_path / "ps").write_text("".join(c + "\n" for c in containers))
        (tmp_path / "compose").write_text(compose + "\n")
        (tmp_path / "self").write_text(own + "\n")
        (tmp_path / "save").write_text(save + "\n")
        (tmp_path / "readonly").unlink(missing_ok=True)
        if not writable:
            (tmp_path / "readonly").touch()
        (tmp_path / "err").unlink(missing_ok=True)
        if err:
            (tmp_path / "err").write_text(err)
        r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, input="".join(a + "\n" for a in answers),
                           env={**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "FAKE": str(tmp_path), "HOME": str(tmp_path)})
        assert r.stderr == ""
        return r.returncode, r.stdout
    run.disk, run.calls = disk, tmp_path / "calls"
    return run


def box(name, image, mounts="", ports="", net="stack", env="", running="true"):
    return f"/{name}|{image}|{running}|{net}|{mounts}|{ports}|{env}|{net} "


def stack(disk, **qbit):
    q = {"mounts": f"/opt/q>/config;{disk}>/data;", "ports": "8080/tcp=8080@;6881/udp=6881@;", "env": "PUID=1000;PGID=1000;WEBUI_PORT=8080;"} | qbit
    return [box("prowlarr", "lscr.io/linuxserver/prowlarr:latest", "/opt/p>/config;", "9696/tcp=9696@;"),
            box("qb", "lscr.io/linuxserver/qbittorrent:5.1@sha256:ab", **q),
            box("jellyfin", "jellyfin/jellyfin", f"{disk}/media>/media;", net="host")]


def test_an_existing_stack(machine):
    code, text = machine(*stack(machine.disk))
    assert code == 0, text
    assert "minden app megvan" in text and "Jellyfin látja: media/movies (nála /media/movies)" in text
    assert f"MEDIA_DIR={machine.disk}\n" in text and "COMPOSE_PROFILES=\n" in text and "PROWLARR_CONFIG=/opt/p\n" in text
    assert "PUID=1000" in text and "QBIT_PORT" not in text
    asked = {line.split()[0] for line in machine.calls.read_text().splitlines()}
    assert asked <= {"version", "compose", "info", "ps", "inspect", "exec"}  # it only looks


def test_separate_mounts_cannot_be_linked(machine):
    d = machine.disk
    code, text = machine(*stack(d, mounts=f"{d}/downloads>/data/downloads;{d}/media>/data/media;"))
    assert code == 1 and "nem egyben, /data néven" in text and f"{d}/downloads néven /data/downloads" in text and "MEDIA_DIR=" not in text
    code, text = machine(*stack(d, mounts=f"{d}/downloads>/downloads;"))
    assert code == 1 and "néven /downloads" in text
    code, text = machine(*stack(d, mounts=f"{d}>/data;/masik/lemez>/data/downloads;"))  # another disk inside it
    assert code == 1 and "nem egyben" in text


def test_where_the_client_really_saves(machine):
    (machine.disk / "letoltes").mkdir()
    code, text = machine(*stack(machine.disk), save="/data/letoltes/")
    assert code == 0 and "letoltes megvan" in text and "QBIT_FOLDER=/data/letoltes\n" in text and "downloads" not in text
    assert "QBIT_FOLDER" not in machine(*stack(machine.disk))[1]  # saves elsewhere by default: balimedia names its own folder
    code, text = machine(*stack(machine.disk), writable=False)
    assert code == 1 and f"nem tud írni a letöltések mappájába: {machine.disk}/downloads" in text and "chown 1000:1000" in text


def test_two_disks_under_one_folder(machine):
    if os.stat("/dev/shm").st_dev == os.stat(machine.disk).st_dev:
        pytest.skip("no second file system here")
    (machine.disk / "downloads").rmdir()
    (machine.disk / "downloads").symlink_to("/dev/shm")
    code, text = machine(*stack(machine.disk))
    assert code == 1 and "külön lemezen" in text


def test_ports(machine):
    code, text = machine(*stack(machine.disk, ports="8080/tcp=8181@;"))
    assert code == 1 and "külső portja (8181) nem egyezik a sajátjával (8080)" in text
    code, text = machine(*stack(machine.disk, ports="8181/tcp=8181@;", env="WEBUI_PORT=8181;"))
    assert code == 0 and "QBIT_PORT=8181" in text
    code, text = machine(*stack(machine.disk, ports="6881/tcp=6881@;"))
    assert "nem ad ki portot" in text and "http://qb:8080" in text
    code, text = machine(*stack(machine.disk, ports="8080/tcp=8080@127.0.0.1;"))
    assert "csak a gépről magáról" in text
    code, text = machine(*stack(machine.disk, ports="", net="container:vpnid"))  # behind a VPN container
    assert "nem ad ki portot" not in text and "port: 8080" in text or "a 8080 porton nem válaszol" in text


def test_what_is_missing(machine):
    code, text = machine()
    assert code == 0 and "üres gép" in text and "COMPOSE_PROFILES=prowlarr,qbittorrent,jellyfin\n" in text
    prowlarr, qb, _ = stack(machine.disk)
    (machine.disk / "media/tv").rmdir()
    code, text = machine(prowlarr, qb, box("plex", "plexinc/pms-docker", "/mas>/data;", net="host"), box("kometa", "kometateam/plex-meta-manager"))
    assert code == 1 and "Plex nem látja" in text and "media/tv nincs" in text and "több Plex" not in text
    code, text = machine(qb, box("old", "linuxserver/prowlarr", running="false"))
    assert "Prowlarr: van konténere (old), de áll" in text


def test_more_containers_of_one_app(machine):
    own = lambda name, running="true": box(name, "balimedia:x", f"/x>/config;{machine.disk}>/data;", "8095/tcp=8095@;", running=running)
    code, text = machine(*stack(machine.disk), own("balimedia-old", "false"), own("balimedia"))
    assert code == 0 and "több balimedia" not in text and "minden jó" in text  # the stopped one does not count
    for order in (("trial", "balimedia"), ("balimedia", "trial")):
        text = machine(*stack(machine.disk), *map(own, order))[1]
        assert "több balimedia konténer fut; ezt nem nézem: trial" in text


def test_docker_problems(machine):
    assert "nincs jogod használni" in machine(err="permission denied while trying to connect")[1]
    code, text = machine(err="Cannot connect to the Docker daemon")
    assert code == 1 and "nem fut" in text and "Összegzés" not in text
    assert "túl régi: 2.9.0" in machine(compose="2.9.0")[1] and "túl régi" not in machine(compose="v2.24.0")[1]
    assert machine(args=("--valami",))[0] == 2


def test_a_running_balimedia_checks_itself(machine):
    own = box("balimedia", "ghcr.io/szentirmaybali/balimedia:latest", f"/x>/config;{machine.disk}>/data;", "8095/tcp=8095@;")
    code, text = machine(*stack(machine.disk), own, own="ok\tTMDB: elérhető\nbad\tqBittorrent: nincs jelszó")
    assert code == 1 and "TMDB: elérhető" in text and "qBittorrent: nincs jelszó" in text and "már telepítve van" in text


def test_selfcheck(monkeypatch, tmp_path, capsys):
    path = tmp_path / "b.db"
    monkeypatch.setenv("DB_PATH", str(path))
    selfcheck.main()
    assert "nem található" in capsys.readouterr().out
    conn = db.connect(str(path))
    selfcheck.main()
    assert "még nincs beállítva" in capsys.readouterr().out
    config.save(conn, {"prowlarr_key": "titok1", "qbit_password": "titok2", "indexer_ids": [1], "plex_url": "", "qbit_folder": str(tmp_path),
                       "movie_folder": str(tmp_path), "show_folder": str(tmp_path)})
    monkeypatch.setattr(selfcheck.detect, "check", lambda *a: (True, "Prowlarr 2"))
    monkeypatch.setattr(selfcheck.qbit.Qbit, "check", lambda self: (False, "hibás jelszó"))
    selfcheck.main()
    out = capsys.readouterr().out
    assert "ok\tProwlarr: Prowlarr 2\n" in out and "bad\tqBittorrent: hibás jelszó" in out and "bad\tTMDB: nincs kulcs" in out
    assert "ok\tMappák" in out and "warn\tnincs beállított lejátszó" in out and "titok" not in out


def answers(machine, **change):
    a = {"dir": str(machine.disk.parent / "app"), "media": str(machine.disk.parent / "uj/lemez"), "player": "1", "user": "bali",
         "password": 'jel$zo "1" \\x', "again": 'jel$zo "1" \\x', "tmdb": "tmdbkey", "go": "i", "trackers": ""} | change
    return [v for v in a.values() if v is not None]


def test_an_empty_machine(machine):
    code, text = machine(args=(), answers=answers(machine))
    assert code == 0, text
    app, media = machine.disk.parent / "app", machine.disk.parent / "uj/lemez"
    assert all((media / d).is_dir() for d in ("downloads", "media/movies", "media/tv")) and not [p for p in media.rglob("*") if p.is_file()]
    env = (app / ".env").read_text()
    assert f"MEDIA_DIR='{media}'\n" in env and "COMPOSE_PROFILES=prowlarr,qbittorrent,jellyfin\n" in env and "PROWLARR_URL=http://prowlarr:9696\n" in env
    assert "TZ=Europe/Budapest\n" in env  # the test container runs on UTC, as a fresh server does
    assert (app / ".env").stat().st_mode & 0o77 == 0 and (app / "compose.yaml").read_text() == (SCRIPT.parent / "compose.yaml").read_text()
    told = (machine.disk.parent / "answers").read_text()
    assert 'password=jel$zo "1" \\x\n' in told and "qbit_first=abc123XYZ\n" in told and "tmdb=tmdbkey\n" in told and "jellyfin=1\n" in told
    for secret in ("jel$zo", "tmdbkey", "abc123XYZ"):
        assert secret not in env + text + machine.calls.read_text()
    assert "TrackerA: 15 friss kiadás" in text and "Kész." in text and "Jellyfin:    http://" in text


def test_nothing_happens_without_a_yes(machine):
    code, text = machine(args=(), answers=answers(machine, go="n", trackers=None))
    assert code == 1 and "semmit nem módosítottam" in text
    assert not (machine.disk.parent / "app").exists() and not (machine.disk.parent / "uj").exists()
    assert {line.split()[0] for line in machine.calls.read_text().splitlines()} <= {"version", "compose", "info", "ps", "inspect"}
    code, text = machine(args=(), answers=answers(machine)[:3])  # the input ends
    assert code == 1 and "Megszakítva" in text and not (machine.disk.parent / "app").exists()


def test_wrong_answers_are_asked_again(machine):
    d = machine.disk.parent
    code, text = machine(args=(), answers=["valahol", "/a'b", str(d / "app"), str(d / "uj"), "9", "2", "é", "bali", "rovid", "jelszo-123", "masik-123",
                                           "jelszo-123", "jelszo-123", "", "i", "", "k"])  # no TMDB key, yes, no Plex code, no trackers yet
    assert code == 0, text
    assert text.count("teljes útvonal kell") == 2 and "ékezet nélküli" in text and "legalább 8 karakter kell" in text and "nem egyezik" in text
    assert "Belépés a Plexszel" in text and "tracker még nincs" in text and "COMPOSE_PROFILES=prowlarr,qbittorrent,plex\n" in (d / "app/.env").read_text()


def test_other_apps_are_left_alone(machine):
    code, text = machine(*stack(machine.disk), args=())
    assert code == 1 and "már van: Prowlarr, qBittorrent, Jellyfin" in text and "Semmit nem módosítottam" in text
    code, text = machine(args=(), compose="2.20.1")
    assert code == 1 and "túl régi" in text
    (machine.disk.parent / "app").mkdir(), (machine.disk.parent / "app/.env").write_text("x")
    code, text = machine(args=(), answers=answers(machine))
    assert code == 1 and "már van egy telepítés" in text and (machine.disk.parent / "app/.env").read_text() == "x"


def test_an_interrupted_installation_goes_on(machine):
    d = machine.disk.parent
    assert machine(args=(), answers=answers(machine)[:-1])[0] == 1  # broken off at the trackers
    before = (d / "app/.env").read_text()
    code, text = machine(args=(), answers=[str(d / "app"), "bali", "jelszo-123", "", ""])
    assert code == 0 and "ezt a telepítést folytatom" in text and "Mehet?" not in text and (d / "app/.env").read_text() == before
    assert "password=jelszo-123\n" in (d / "answers").read_text() and "jellyfin=1\n" in (d / "answers").read_text() and "Jellyfin:    http" in text
