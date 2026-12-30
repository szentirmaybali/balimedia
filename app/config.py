"""Settings live in the database (Beállítások page). Environment variables only seed them on the first start,
so an existing .env keeps working; after that the page is the source of truth."""
import json
import os
from dataclasses import asdict, dataclass, field, fields

# key -> environment variable used to seed it on the first start
ENV = {
    "prowlarr_url": "PROWLARR_URL", "prowlarr_key": "PROWLARR_API_KEY",
    "indexer_ids": "INDEXER_IDS", "poll_minutes": "POLL_MINUTES",
    "min_resolution": "MIN_RESOLUTION", "language": "LANGUAGE",
    "tmdb_key": "TMDB_API_KEY",
    "qbit_url": "QBIT_URL", "qbit_user": "QBIT_USER", "qbit_password": "QBIT_PASSWORD", "qbit_folder": "QBIT_FOLDER", "movie_folder": "MOVIE_FOLDER", "show_folder": "SHOW_FOLDER",
    "jellyfin_url": "JELLYFIN_URL", "jellyfin_key": "JELLYFIN_API_KEY",
    "plex_url": "PLEX_URL", "plex_key": "PLEX_TOKEN",
}
SECRETS = ("prowlarr_key", "tmdb_key", "jellyfin_key", "plex_key", "qbit_password")


@dataclass
class Settings:
    prowlarr_url: str = "http://localhost:9696"
    prowlarr_key: str = ""
    indexer_ids: tuple = ()
    tracker_short: dict = field(default_factory=dict)  # lowercase tracker name -> chip label
    categories: dict = field(default_factory=dict)  # indexer id (str) -> {"movie": [cat ids], "series": [cat ids]}
    nfo_urls: dict = field(default_factory=dict)  # lowercase tracker name -> NFO page with {id}, e.g. https://x/nfo.php?id={id}
    poll_minutes: int = 15
    min_resolution: int = 1080
    language: str = "hu"  # code from langs.LANGS, "" = any language; also the language of the overviews
    tmdb_key: str = ""  # recognizes every movie and series; also the translated overviews
    jellyfin_url: str = "http://host.docker.internal:8096"  # players, both optional; they tell what is on the disk
    jellyfin_key: str = ""
    plex_url: str = "http://host.docker.internal:32400"
    plex_key: str = ""
    qbit_url: str = "http://host.docker.internal:8080"  # the download client
    qbit_user: str = "admin"
    qbit_password: str = ""
    qbit_folder: str = "/data/downloads"  # as the download client sees it
    movie_folder: str = "/data/media/movies"  # finished movies go here; on the same disk, under the same path for all
    show_folder: str = "/data/media/tv"  # and finished episodes here

    @property
    def configured(self) -> bool:
        """Enough to run; without a download client it only shows what came out."""
        return all((self.prowlarr_key, self.tmdb_key, self.indexer_ids))

    def short(self, tracker: str) -> str:
        name = tracker.lower()
        return self.tracker_short.get(name) or name[:6]


def category_options(indexer: dict) -> dict:
    """Checkbox lists per kind for one tracker: the standard group (2000 / 5000 and its subcategories) plus every
    category of the tracker's own. Prowlarr does not say whether a tracker's own category holds movies or series,
    so those appear in both lists and the user decides."""
    caps = (indexer.get("capabilities") or {}).get("categories") or []
    own = [(c["id"], c["name"]) for c in caps if c["id"] >= 100000]
    out = {}
    for kind, top in (("movie", 2000), ("series", 5000)):
        std = next((c for c in caps if c["id"] == top), None)
        group = [(std["id"], std["name"])] + [(s["id"], s["name"]) for s in std.get("subCategories", [])] if std else []
        out[kind] = group + sorted(own, key=lambda c: c[1].lower())
    return out


INTS = {"poll_minutes", "min_resolution"}


def coerce(name: str, value):
    """Text from a form, the environment or the database -> the field's type."""
    if name == "indexer_ids":
        if isinstance(value, str):
            value = [v for v in value.replace(" ", "").split(",") if v]
        return tuple(int(v) for v in value)
    if name in ("tracker_short", "nfo_urls", "categories"):
        return json.loads(value) if isinstance(value, str) else dict(value)
    if name in INTS:
        return int(value or 0)
    return str(value).strip()


def load(conn) -> Settings:
    names = {f.name for f in fields(Settings)}
    rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
    if not names & rows.keys():
        seed_from_env(conn)
        rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
    return Settings(**{k: coerce(k, json.loads(v)) for k, v in rows.items() if k in names})


def seed_from_env(conn) -> None:
    found = {key: os.environ[var] for key, var in ENV.items() if os.environ.get(var, "").strip()}
    if "language" not in found and os.environ.get("HUNGARIAN_ONLY", "").strip().lower() in ("0", "false", "no"):
        found["language"] = ""  # the old on/off switch, before languages were selectable
    save(conn, found)


def save(conn, values: dict) -> None:
    names = {f.name for f in fields(Settings)}
    good = {k: coerce(k, v) for k, v in values.items() if k in names}  # all of them first: a wrong one must not leave half of it saved
    for k, v in good.items():
        set_raw(conn, k, list(v) if isinstance(v, tuple) else v, commit=False)
    conn.commit()


def as_dict(s: Settings) -> dict:
    return asdict(s)


# Values outside Settings (login secrets) sit in the same table and are never shown on the page.
def get_raw(conn, key: str):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def set_raw(conn, key: str, value, commit: bool = True) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
    if commit:
        conn.commit()


def db_path() -> str:
    return os.environ.get("DB_PATH", "data/balimedia.db").strip()
