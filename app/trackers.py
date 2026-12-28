"""Prowlarr's indexer list against the ones the user has already seen on the settings page (`known_indexers`
in the settings table, {"<id>": "<name>"}): new trackers to set up, renamed ones, and watched ones that are gone."""


def first_known(indexers: list[dict], watched, configured: dict) -> dict[str, str]:
    """The seen set the first time this runs: the trackers the user already watches or labelled. Any other tracker
    in Prowlarr then counts as new, so one added just before an upgrade is not missed."""
    names = {n.lower() for n in configured}
    return {str(i["id"]): i["name"] for i in indexers if i["id"] in watched or i["name"].lower() in names}


def changes(known: dict[str, str], indexers: list[dict], watched) -> dict:
    """{"new": [indexer], "renamed": [(id, old name, new name)], "gone": [name of a watched tracker not in Prowlarr]}"""
    now = {str(i["id"]): i for i in indexers}
    return {
        "new": sorted((i for k, i in now.items() if k not in known and i.get("enable", True)),
                      key=lambda i: i["name"].lower()),
        "renamed": [(k, known[k], now[k]["name"]) for k in known if k in now and now[k]["name"] != known[k]],
        "gone": [known.get(str(w), f"#{w}") for w in watched if str(w) not in now],
    }


def rename_keys(d: dict, old: str, new: str) -> dict:
    """Per-tracker settings are keyed by the lowercase name: move them to the new name."""
    return {(new.lower() if k == old.lower() else k): v for k, v in d.items()}


def in_arr(name: str, arr_indexers: list[dict] | None) -> bool | None:
    """Does Radarr / Sonarr know the tracker (Prowlarr adds it as "<Name> (Prowlarr)")? None = could not ask."""
    if arr_indexers is None:
        return None
    return any(i.get("name", "").lower().startswith(name.lower() + " (prowlarr)") for i in arr_indexers)
