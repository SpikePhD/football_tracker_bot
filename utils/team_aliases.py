# utils/team_aliases.py
"""
Nicknames fans type, mapped to the names ESPN uses, plus forgiving name matching.
Shared by !next (ESPN team search) and !ask (lookups in the bot's own data).
"""

from __future__ import annotations

import re
import unicodedata

# Keys are normalized (see norm()); values are ESPN display names.
TEAM_ALIASES = {
    "milan": "AC Milan",
    "inter": "Internazionale",
    "inter milan": "Internazionale",
    "juve": "Juventus",
    "roma": "AS Roma",
    "napoli": "Napoli",
    "spurs": "Tottenham Hotspur",
    "tottenham": "Tottenham Hotspur",
    "man utd": "Manchester United",
    "man united": "Manchester United",
    "united": "Manchester United",
    "man city": "Manchester City",
    "city": "Manchester City",
    "wolves": "Wolverhampton Wanderers",
    "villa": "Aston Villa",
    "newcastle": "Newcastle United",
    "west ham": "West Ham United",
    "forest": "Nottingham Forest",
    "psg": "Paris Saint-Germain",
    "paris": "Paris Saint-Germain",
    "barca": "Barcelona",
    "real": "Real Madrid",
    "atleti": "Atlético Madrid",
    "atletico": "Atlético Madrid",
    "atletico madrid": "Atlético Madrid",
    "betis": "Real Betis",
    "sociedad": "Real Sociedad",
    "bayern": "Bayern Munich",
    "bvb": "Borussia Dortmund",
    "dortmund": "Borussia Dortmund",
    "gladbach": "Borussia Mönchengladbach",
    "leverkusen": "Bayer Leverkusen",
    "leipzig": "RB Leipzig",
    "sporting": "Sporting CP",
    "porto": "FC Porto",
}

# Aliases too common as plain words to count as a mention in a sentence.
_AMBIGUOUS_IN_TEXT = {"united", "city", "real", "paris", "forest", "villa", "sporting"}


def norm(text: str | None) -> str:
    """Lowercase, strip accents and punctuation, collapse spaces."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def expand(query: str) -> list[str]:
    """Names to try for a query: the alias target first (if any), then the query itself."""
    alias = TEAM_ALIASES.get(norm(query))
    return [alias, query] if alias and norm(alias) != norm(query) else [query]


def best_name_match(query: str, names: list[str]) -> str | None:
    """
    Pick the name a fan most likely meant: exact (or alias) match first, then a name
    containing the query as whole words, preferring the shortest such name.
    """
    by_norm = {norm(name): name for name in names if name}
    for candidate in expand(query):
        exact = by_norm.get(norm(candidate))
        if exact:
            return exact
    q = norm(query)
    if not q:
        return None
    pattern = re.compile(rf"\b{re.escape(q)}\b")
    contains = [name for key, name in by_norm.items() if pattern.search(key)]
    return min(contains, key=len) if contains else None


def mentioned_names(text: str, names: list[str]) -> list[str]:
    """
    Names (or their aliases) mentioned in free text, longest mention first, without
    counting a shorter mention inside a longer one ("Inter Milan" is not also "Milan").
    """
    haystack = f" {norm(text)} "
    known = {norm(name): name for name in names if name}
    phrases = {key: name for key, name in known.items() if len(key) >= 3}
    for alias, target in TEAM_ALIASES.items():
        if alias not in _AMBIGUOUS_IN_TEXT and norm(target) in known:
            phrases.setdefault(alias, known[norm(target)])
    found: list[str] = []
    for phrase in sorted(phrases, key=len, reverse=True):
        token = f" {phrase} "
        if token in haystack:
            haystack = haystack.replace(token, " | ")
            if phrases[phrase] not in found:
                found.append(phrases[phrase])
    return found
