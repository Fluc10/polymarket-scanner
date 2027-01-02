"""
Themenfilter: nur Firmen & Technik (ab 02.01.2027 fuer neue Maerkte und Endspurt).

Dazu gehoeren KI-Modelle und -Ranglisten, Chips, Boersengaenge, Firmenzahlen und Bewertungen,
Chefwechsel, Uebernahmen und Raumfahrt. Entschieden wird ueber die Polymarket-Tags (Slugs).

Abschalten (wieder alle Themen): Repo-Variable THEMEN_FILTER=0
"""
import os

AN = (os.environ.get("THEMEN_FILTER") or "1").strip() != "0"

# Ein Treffer reicht
TAGS = {
    "tech", "ai", "big-tech", "ai-releases", "ai-rankings", "ai-benchmarks", "ai-bubble", "llm",
    "openai", "chatgpt", "anthropic", "claude", "google", "gemini", "xai", "grok",
    "deepseek", "nvidia", "nvda", "apple", "microsoft", "amazon", "meta", "tesla",
    "ipo", "ipos", "openai-ipo", "anthropic-ipo", "privates", "market-cap", "kpi", "kpis",
    "corporate-financials", "earnings", "acquisitions", "mergers", "ceo", "ceos", "chips",
    "semiconductors", "space", "spacex", "spcx", "nasa", "quantum",
}
# "business" allein ist zu breit: nicht, wenn es um Gesamtmarkt oder Konjunktur geht
BUSINESS = {"business", "companies"}
BUSINESS_NICHT = {"economy", "stocks", "indicies", "indices", "macro-indicators", "fed-rates", "oil"}
# Diese Themen nie, auch wenn ein Technik-Tag dranhaengt
NIE = {"mention-markets", "esports", "sports", "crypto-prices", "up-or-down",
       "weather", "tweet-markets", "music", "movies", "awards", "box-office", "youtube", "mrbeast"}


def slugs(obj):
    """Tag-Slugs eines Events oder Markts (Markt: auch die Tags seiner Events)."""
    out = set()
    for src in [obj] + list(obj.get("events") or []):
        for t in src.get("tags") or []:
            out.add(str(t.get("slug") or "").lower())
    return out - {""}


def passt(obj):
    """True, wenn Event/Markt zu Firmen & Technik gehoert."""
    if not AN:
        return True
    s = slugs(obj)
    if s & NIE:
        return False
    if s & TAGS:
        return True
    return bool(s & BUSINESS) and not s & BUSINESS_NICHT
