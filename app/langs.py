"""Release languages, judged from the tag in the release name (HUN, GERMAN, iTA …), like Radarr/Sonarr do.
English releases usually carry no tag at all, so English is not a choice: "any language" covers it."""
import re

# code -> (label on the page, tags that mark it in a release name)
LANGS = {
    "hu": ("Magyar", ("hun", "hungarian", "magyar")),
    "de": ("Német", ("german", "ger", "deutsch")),
    "fr": ("Francia", ("french", "truefrench", "vff", "vfq", "vf2")),
    "it": ("Olasz", ("ita", "italian")),
    "es": ("Spanyol", ("spanish", "spa", "esp", "castellano", "latino")),
    "pl": ("Lengyel", ("pl", "polish", "pldub")),
    "cs": ("Cseh", ("cz", "cze", "czech")),
}
_PATTERNS = {code: re.compile(rf"(?i)(?<![a-z])({'|'.join(tags)})(?![a-z])") for code, (_, tags) in LANGS.items()}


def languages_of(name: str) -> list[str]:
    """Language codes tagged in a release name, e.g. ['hu'] or ['de', 'hu'] for a dual release."""
    return [code for code, p in _PATTERNS.items() if p.search(name)]


def matches(name: str, language: str) -> bool:
    """Does the release fit the chosen language ('' = any)?"""
    return not language or language in languages_of(name)


def label(language: str) -> str:
    return LANGS[language][0] if language in LANGS else "bármely nyelv"
