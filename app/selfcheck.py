"""What the installer asks a running balimedia: do its connections and folders work?   python -m app.selfcheck
Prints one `ok|bad|warn<TAB>text` line for each; never a key or a password. Changes nothing."""
import sqlite3
from pathlib import Path

from . import config, detect, importer, jellyfin, plex, qbit, tmdb


def results(cfg: config.Settings) -> list[tuple[str, str]]:
    out = []

    def add(name: str, answer: tuple[bool, str], needed: bool = True) -> None:
        out.append(("ok" if answer[0] else "bad" if needed else "warn", f"{name}: {answer[1]}"))

    add("Prowlarr", detect.check("prowlarr", cfg.prowlarr_url, cfg.prowlarr_key))
    if not cfg.standalone:
        return out + [("warn", "ez a balimedia még a Radarr és a Sonarr segítségével dolgozik; az áttérés a Beállításokban választható")]
    out.append(("ok", f"{len(cfg.indexer_ids)} figyelt tracker") if cfg.indexer_ids else ("bad", "nincs kiválasztva egy tracker sem"))
    add("TMDB", tmdb.Tmdb(cfg.tmdb_key, timeout=6).check() if cfg.tmdb_key else (False, "nincs kulcs"))
    add("qBittorrent", qbit.Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_password).check() if cfg.qbit_password else (False, "nincs jelszó"))
    add("Mappák", importer.check(cfg.qbit_folder, cfg.movie_folder, cfg.show_folder))
    players = [c for c in (jellyfin.Jellyfin, plex.Plex) if getattr(cfg, f"{c.name}_url") and getattr(cfg, f"{c.name}_key")]
    for c in players:
        add(c.label, c(getattr(cfg, f"{c.name}_url"), getattr(cfg, f"{c.name}_key"), timeout=6).check())
    if not players:
        out.append(("warn", "nincs beállított lejátszó: a balimedia nem tudja, mi van már meg"))
    return out


def main() -> None:
    path = Path(config.db_path())
    if not path.is_file():
        print("bad\ta balimedia adatbázisa nem található")
        return
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    if not conn.execute("SELECT 1 FROM settings WHERE key = 'prowlarr_key'").fetchone():
        print("warn\ta balimedia fut, de még nincs beállítva: nyisd meg a Beállítások oldalát")
        return
    for state, text in results(config.load(conn)):
        print(f"{state}\t{text}")


if __name__ == "__main__":
    main()
