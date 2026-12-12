"""
Team-name matching between Svenska Spel's coupon names and a data provider's names.

Shared by the fixture resolvers (Bzzoiro, FotMob): 'Hull' ~ 'Hull City',
'Sheffield W' ~ 'Sheffield Wednesday', but never 'Manchester City' ~ 'Manchester United'.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

MIN_NAME_SCORE = 0.75

_DROP_TOKENS = {"fc", "afc", "cf", "sc", "the"}
_TOKEN_ALIASES = {"utd": "united", "man": "manchester", "nottm": "nottingham", "sheff": "sheffield"}
_NAME_ALIASES = {
    "qpr": "queens park rangers",
    "wolves": "wolverhampton wanderers",
    "athletic bilbao": "athletic club",
    # Svenska Spel names national teams in Swedish (Nations League / qualifiers)
    "spanien": "spain", "tyskland": "germany", "italien": "italy", "frankrike": "france",
    "nederlanderna": "netherlands", "belgien": "belgium", "skottland": "scotland",
    "schweiz": "switzerland", "sverige": "sweden", "norge": "norway", "danmark": "denmark",
    "osterrike": "austria", "turkiet": "turkey", "grekland": "greece", "polen": "poland",
    "tjeckien": "czechia", "kroatien": "croatia", "serbien": "serbia", "rumanien": "romania",
    "ungern": "hungary", "irland": "ireland", "nordirland": "northern ireland",
    "cypern": "cyprus", "bulgarien": "bulgaria", "ukraina": "ukraine", "slovenien": "slovenia",
    "slovakien": "slovakia", "nordmakedonien": "north macedonia", "island": "iceland",
    "albanien": "albania", "bosnien och hercegovina": "bosnia and herzegovina",
    "montenegro": "montenegro", "georgien": "georgia", "armenien": "armenia",
    "azerbajdzjan": "azerbaijan", "litauen": "lithuania", "lettland": "latvia",
    "estland": "estonia", "vitryssland": "belarus", "moldavien": "moldova",
}


# Letters NFKD can't strip to ASCII ('Bodø' would otherwise lose its 'o')
_FOLD = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "ß": "ss", "ł": "l", "Ł": "L", "đ": "d"})


def _tokens(name: str) -> list[str]:
    text = unicodedata.normalize("NFKD", name.translate(_FOLD)).encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ").replace("'", "")
    text = _NAME_ALIASES.get(text.strip(), text)
    tokens = [_TOKEN_ALIASES.get(t, t) for t in re.split(r"[^a-z0-9]+", text) if t]
    return [t for t in tokens if t not in _DROP_TOKENS]


def _name_score(ours: str, theirs: str) -> float:
    """1.0 exact; 0.9 when every token of the shorter name prefixes a token of the
    longer ('Hull' ~ 'Hull City', 'Sheffield W' ~ 'Sheffield Wednesday'); else a
    fuzzy ratio over the tokens that DIFFER — so a shared city name can't make
    'Manchester City' look like 'Manchester United'."""
    a, b = _tokens(ours), _tokens(theirs)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if all(any(t.startswith(s) for t in long_) for s in short):
        return 0.9
    only_a = " ".join(t for t in a if t not in b)
    only_b = " ".join(t for t in b if t not in a)
    return SequenceMatcher(None, only_a, only_b).ratio()
