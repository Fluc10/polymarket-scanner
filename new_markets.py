"""
Neue-Maerkte-Alarm fuer Polymarket.

Ab 02.01.2027 nur noch Firmen & Technik (themen.py): neue Events (erstellt in den letzten
NEW_MAX_AGE_HOURS Stunden), sobald sie NEW_MIN_VOLUME (1.000 $) Volumen erreichen.
Geprueft wird jede Antwort mit Ja-Preis NEW_P_LOW bis NEW_P_HIGH (10-90 %), auch wenn sie erst
spaeter in den Bereich kommt. Kein Filter fuer Spread, Laufzeit oder Anzahl pro Event.
ArAIstotle, Exa und Exa Pro bewerten jede dieser Antworten. Pro Lauf hoechstens NEW_MAX_PER_RUN,
der Rest kommt im naechsten Lauf dran. Handelsregel und Paper-Trades: paper.py.
Ergebnis: Telegram-Nachricht + eigene Datei neue_maerkte_*.html

Zusaetzlich: Preisverlauf aller neuen Firmen-/Technik-Maerkte in den ersten 48 Stunden
(data/neue_preise.csv), um zu pruefen, ob neue Maerkte am Anfang falsch bepreist sind.
  quelle=live    - bei jedem Lauf mit Bid, Ask und Volumen
  quelle=verlauf - nach 48 h einmal der stuendliche Verlauf von Polymarket, lueckenlos ab Start

Zustand: .state/new_markets_state.json ("maerkte": gepruefte Antworten, "seen": Events vor 2027).
"""
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

import requests

import araistotle
import orderbook
import paper
import themen

GAMMA = "https://gamma-api.polymarket.com"
STATE_FILE = os.path.join(".state", "new_markets_state.json")
# Dauerhaftes Protokoll im Repo (wird vom Workflow committed) fuer exa_tracker.py
LOG_FILE = os.path.join("data", "exa_log.csv")
PREIS_FILE = os.path.join("data", "neue_preise.csv")
PREIS_FIELDS = ["zeit", "event_id", "market_id", "antwort", "alter_h", "ja_prozent", "ja_bid", "ja_ask",
                "volumen", "quelle"]
PREIS_STUNDEN = 48
TZ = ZoneInfo("Europe/Vienna")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
EXA_API_KEY = os.environ.get("EXA_API_KEY", "")


def env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def env_list(name, default):
    raw = os.environ.get(name, "") or default
    return [x.strip().lower() for x in raw.split(",") if x.strip()]


MIN_VOLUME = env_float("NEW_MIN_VOLUME", 1000)
P_LOW = env_float("NEW_P_LOW", 10)
P_HIGH = env_float("NEW_P_HIGH", 90)
MAX_AGE_HOURS = env_float("NEW_MAX_AGE_HOURS", 168)
# Antworten pro Lauf; der Rest kommt im naechsten Lauf dran (kein Tageslimit)
MAX_PER_RUN = int(env_float("NEW_MAX_PER_RUN", 20))
# Exa-Modelle: erstes = Hauptmodell (Signal, Einstieg), zweites = Vergleichsmodell.
# Beide bewerten dieselbe Antwort, damit sie im Tracking direkt verglichen werden koennen.
EXA_MODELS = env_list("EXA_MODELS", "exa,exa-pro")
EXA_MODEL_MAIN = EXA_MODELS[0] if EXA_MODELS else "exa"
EXA_MODEL_PRO = EXA_MODELS[1] if len(EXA_MODELS) > 1 else ""
EXCLUDE_TAGS = env_list(
    "NEW_EXCLUDE_TAGS",
    "sports,games,esports,crypto-prices,up-or-down,recurring,weather,hide-from-new",
)
# Zu allgemeine Tags, die fuer die Themen-Gruppierung nicht zaehlen
GENERIC_TAGS = {
    "politics", "tech", "pop-culture", "culture", "world", "global", "ai", "business",
    "finance", "geopolitics", "celebrities", "big-tech", "united-states", "us", "trump",
    "economy", "music", "movies", "elections", "global-elections", "breaking-news",
    "sports", "games", "esports", "hide-from-new", "props",
}
EXCLUDE_TITLE = re.compile(r"\bvs\.?\b|up or down|price of .* on|above .* on|highest temperature", re.I)

# ---------------------------------------------------------------- API

def get_json(url, params=None, tries=4):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (i + 1))
                continue
            r.raise_for_status()
        except requests.RequestException:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"API nicht erreichbar: {url}")


def parse_time(s):
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_new_events(cutoff, min_volume, tag=None):
    """Offene Events ab min_volume, neueste zuerst, bis zum Cutoff-Zeitpunkt."""
    events, cursor = [], None
    for _ in range(50):
        params = {"closed": "false", "limit": 100, "order": "createdAt",
                  "ascending": "false", "volume_min": int(min_volume)}
        if tag:
            params["tag_slug"] = tag
        if cursor:
            params["after_cursor"] = cursor
        data = get_json(f"{GAMMA}/events/keyset", params)
        page = data.get("events") or []
        events.extend(page)
        cursor = data.get("next_cursor")
        if not cursor or not page:
            break
        last = parse_time(page[-1].get("createdAt"))
        if last and last < cutoff:
            break
    return events


def tag_slugs(e):
    return {str(t.get("slug") or "").lower() for t in (e.get("tags") or [])} - {""}


def is_junk(e):
    tags = tag_slugs(e)
    tags |= {str(t.get("label") or "").lower() for t in (e.get("tags") or [])}
    if tags & set(EXCLUDE_TAGS):
        return True
    return bool(EXCLUDE_TITLE.search(e.get("title") or ""))


# ---------------------------------------------------------------- Exa-Analyse

EXA_SCHEMA = {
    "type": "object",
    "properties": {
        "nachrichtenlage": {
            "type": "string",
            "description": "2-3 Saetze auf Deutsch: was die neuesten Nachrichten zu dieser Frage sagen, mit Datum.",
        },
        "antwort": {
            "type": "string",
            "description": "Die Antwortoption, bei der der Marktpreis am deutlichsten von deiner Einschaetzung abweicht (bei Ja/Nein-Maerkten: 'Ja').",
        },
        "marktpreis_prozent": {
            "type": "number",
            "description": "Aktueller Marktpreis dieser Antwort in Prozent (aus der Frage uebernommen).",
        },
        "einschaetzung_prozent": {
            "type": "number",
            "description": "Deine Wahrscheinlichkeit fuer diese Antwort in Prozent, 0-100, nur auf Basis der Quellen.",
        },
        "signal": {
            "type": "string",
            "description": "Genau eines dieser Woerter: unterbewertet, fair, ueberbewertet, unklar. Ist die Antwort im Markt zu billig (unterbewertet), passend (fair) oder zu teuer (ueberbewertet)? 'unklar' wenn die Quellen nicht reichen.",
        },
        "begruendung": {
            "type": "string",
            "description": "1-2 Saetze auf Deutsch, warum.",
        },
    },
    "required": ["nachrichtenlage", "antwort", "marktpreis_prozent",
                 "einschaetzung_prozent", "signal", "begruendung"],
}

EXA_SYSTEM = (
    "Du analysierst Prognosemaerkte auf Polymarket. Suche die neuesten, verlaesslichen "
    "Nachrichten (bevorzugt die letzten 14 Tage) zur Frage. Beachte genau die Aufloesungsregeln "
    "und die Frist. Sei nuechtern: wenn es keine klaren neuen Informationen gibt, setze signal "
    "auf 'unklar' oder 'fair'. Antworte auf Deutsch."
)


def market_prices(e, n=8):
    rows = []
    for m in e.get("markets") or []:
        if m.get("closed"):
            continue
        try:
            p = float(json.loads(m.get("outcomePrices") or "[]")[0])
        except (ValueError, IndexError, TypeError):
            continue
        rows.append((p, m.get("groupItemTitle") or "Ja"))
    rows.sort(reverse=True)
    return "; ".join(f"{name}: {p * 100:.0f}%" for p, name in rows[:n])


def exa_analyze(e, model=None, focus=None, platform="Polymarket"):
    """Fragt Exa /answer nach einer Einschaetzung. Gibt dict oder None zurueck.
    model: Exa-Modell (exa, exa-pro, ...). focus: Antwort, die gezielt bewertet werden soll.
    platform: Name der Plattform in der Frage (Polymarket oder Kalshi)."""
    rules = re.sub(r"\s+", " ", e.get("description") or "")[:1200]
    end = (e.get("endDate") or "")[:10]
    query = (
        f"{platform}-Frage: \"{e.get('title')}\"\n"
        f"Frist/Enddatum: {end or 'unbekannt'}\n"
        f"Aktuelle Marktpreise (Ja-Preis je Antwort): {market_prices(e.get('_event') or e)}\n"
        f"Aufloesungsregeln: {rules}\n"
        "Was sagen die neuesten Nachrichten? Welche Antwort ist im Vergleich zu den Quellen "
        "am ehesten falsch bepreist?"
    )
    if focus:
        query += (f"\nBewerte gezielt die Antwort \"{focus}\" und trage genau diese Antwort "
                  "im Feld 'antwort' ein.")
    model = model or EXA_MODEL_MAIN
    body = {"query": query, "systemPrompt": EXA_SYSTEM, "outputSchema": EXA_SCHEMA, "model": model}
    for i in range(3):
        try:
            r = requests.post("https://api.exa.ai/answer", json=body, timeout=90,
                              headers={"x-api-key": EXA_API_KEY, "Content-Type": "application/json"})
            if r.status_code == 200:
                data = r.json()
                ans = data.get("answer")
                if isinstance(ans, str):
                    try:
                        ans = json.loads(ans)
                    except ValueError:
                        ans = {"nachrichtenlage": ans, "signal": "unklar"}
                ans = ans or {}
                sig = str(ans.get("signal", "unklar")).lower().replace("ü", "ue").strip()
                ans["signal"] = sig if sig in SIGNAL_ICON else "unklar"
                ans["quellen"] = [
                    {"title": c.get("title") or c.get("url"), "url": c.get("url"),
                     "date": (c.get("publishedDate") or "")[:10]}
                    for c in (data.get("citations") or [])[:3] if c.get("url")
                ]
                ans["kosten"] = (data.get("costDollars") or {}).get("total")
                ans["model"] = model
                ans["focus"] = focus or ""
                return ans
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(3 * (i + 1))
                continue
            if r.status_code == 400 and "outputSchema" in body:
                # Fallback: ohne strukturiertes Schema erneut fragen
                print("Exa lehnt Schema ab, frage ohne Schema:", r.text[:200])
                body = {"query": query, "systemPrompt": EXA_SYSTEM, "model": model}
                continue
            print("Exa-Fehler:", r.status_code, r.text[:200])
            return None
        except requests.RequestException as ex:
            print("Exa-Verbindungsfehler:", ex)
            time.sleep(3 * (i + 1))
    return None


def analyze_all(events):
    """Haupt- und Vergleichsmodell bewerten jede Antwort gezielt (ein Eintrag = eine Antwort)."""
    if not EXA_API_KEY:
        return
    todo = events
    for key, model in (("_exa", EXA_MODEL_MAIN), ("_exa_pro", EXA_MODEL_PRO)):
        if not model:
            continue
        with ThreadPoolExecutor(max_workers=4) as pool:
            for e, res in zip(todo, pool.map(lambda x: exa_analyze(x, model, x.get("_focus")), todo)):
                if res:
                    e[key] = res
    for key, name in (("_exa", EXA_MODEL_MAIN), ("_exa_pro", EXA_MODEL_PRO)):
        if not name:
            continue
        done = [e[key] for e in todo if e.get(key)]
        cost = sum(float(a.get("kosten") or 0) for a in done)
        print(f"Exa {name}: {len(done)}/{len(todo)} analysiert, Kosten ca. ${cost:.3f}")


SIGNAL_ICON = {"unterbewertet": "🟢", "ueberbewertet": "🔴", "fair": "⚪", "unklar": "❔"}
SIGNAL_TEXT = {"unterbewertet": "unterbewertet", "ueberbewertet": "überbewertet",
               "fair": "fair bepreist", "unklar": "unklar"}


def model_label(model):
    return {"exa": "Exa", "exa-pro": "Exa Pro", "exa-fast": "Exa Fast",
            "exa-research": "Exa Research"}.get(model or "", model or "Exa")


def exa_short(a, label="Exa", reason_len=220):
    """Eine Zeile Exa-Fazit fuer Telegram."""
    sig = a.get("signal", "unklar")
    line = f"{SIGNAL_ICON.get(sig, '❔')} <b>{label}: {SIGNAL_TEXT.get(sig, sig)}</b>"
    if a.get("antwort") and sig != "unklar":
        try:
            line += (f" – {escape(str(a['antwort'])[:30])}: Markt {float(a.get('marktpreis_prozent')):.0f}% "
                     f"vs. {label} {float(a.get('einschaetzung_prozent')):.0f}%")
        except (TypeError, ValueError):
            line += f" – {escape(str(a['antwort'])[:30])}"
    text = a.get("begruendung") or a.get("nachrichtenlage") or ""
    if text and reason_len:
        line += f"\n   {escape(str(text)[:reason_len])}"
    return line


def name_match(m, answer):
    a = str(answer or "").strip().lower()
    name = str(m.get("groupItemTitle") or "").strip().lower()
    return bool(a and name and (name == a or name in a or a in name))


def exa_prob(e, key="_exa"):
    """Exa-Wahrscheinlichkeit (Prozent) fuer die getrackte Antwort - nur wenn sie dazu passt."""
    m, p, ok = e.get("_pick") or pick_market(e)
    a = e.get(key) or {}
    if not m or not a or a.get("signal") == "unklar":
        return None
    if key != "_exa":
        ok = len(open_markets(e)) <= 1 or name_match(m, a.get("antwort")) or bool(a.get("focus"))
    if not ok:
        return None
    try:
        return float(a.get("einschaetzung_prozent"))
    except (TypeError, ValueError):
        return None


def exa_direction(e, key="_exa"):
    """'ja' / 'nein' je nach Exa-Delta auf der getrackten Antwort, sonst None."""
    m, p, _ = e.get("_pick") or pick_market(e)
    exa_p = exa_prob(e, key)
    if exa_p is None:
        return None, None
    d = exa_p - p * 100
    if abs(d) < 0.5:
        return None, exa_p
    return ("ja" if d > 0 else "nein"), exa_p


def trade_info(e, key="_exa"):
    """Einstieg in Exas Richtung aus dem Orderbuch: dict oder None."""
    b = e.get("_book")
    side, exa_p = exa_direction(e, key)
    if not b or not side:
        return None
    entry = b.get(f"einstieg_{side}")
    ok, why = orderbook.tradable(b, side)
    fair = exa_p if side == "ja" else 100 - exa_p
    return {"richtung": side, "einstieg": entry, "gefuellt": b.get(f"gefuellt_{side}"),
            "spread": orderbook.spread(b, side), "handelbar": ok, "grund": why,
            "edge": None if entry is None else round(fair - entry, 1)}


def attach_books(events):
    """Waehlt pro Event die getrackte Antwort und holt deren Orderbuch."""
    for e in events:
        e["_pick"] = pick_market(e)
    todo = [e for e in events if e["_pick"][0]]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for e, b in zip(todo, pool.map(lambda x: orderbook.market_book(x["_pick"][0]), todo)):
            e["_book"] = b


def agreement(e):
    """Vergleich Haupt- vs. Vergleichsmodell auf derselben Antwort."""
    s1, p1 = exa_direction(e, "_exa")
    s2, p2 = exa_direction(e, "_exa_pro")
    if p1 is None or p2 is None:
        return ""
    diff = p2 - p1
    if s1 and s1 == s2:
        return f"🤝 Beide Modelle einig: {'Ja' if s1 == 'ja' else 'Nein'} kaufen (Abstand {diff:+.0f} PP)"
    if s1 and s2:
        return f"⚔️ Modelle uneinig ({model_label(EXA_MODEL_MAIN)} {p1:.0f}% vs. {model_label(EXA_MODEL_PRO)} {p2:.0f}%)"
    return ""


# ---------------------------------------------------------------- Gruppierung

def topic_name(group):
    """Name des Themas: das spezifische Tag, das in den meisten Events der Gruppe vorkommt."""
    counts, labels = {}, {}
    for e in group:
        for t in e.get("tags") or []:
            slug = str(t.get("slug") or "").lower()
            if not slug or slug in GENERIC_TAGS:
                continue
            counts[slug] = counts.get(slug, 0) + 1
            labels[slug] = t.get("label") or slug
    if not counts:
        return "Thema"
    best = max(counts, key=lambda s: (counts[s], len(labels[s])))
    return labels[best]


# ---------------------------------------------------------------- Ausgabe

def money(v):
    v = float(v or 0)
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    return f"${v / 1000:.0f}k" if v >= 1000 else f"${v:.0f}"


def top_answers(e, n=3):
    rows = []
    for m in e.get("markets") or []:
        if m.get("closed"):
            continue
        try:
            p = float(json.loads(m.get("outcomePrices") or "[]")[0])
        except (ValueError, IndexError, TypeError):
            continue
        rows.append((p, m.get("groupItemTitle") or ""))
    if len(rows) == 1:
        return f"{escape(rows[0][1] or 'Ja')} {rows[0][0] * 100:.0f}%"
    rows.sort(reverse=True)
    return " · ".join(f"{escape(name[:25])} {p * 100:.0f}%" for p, name in rows[:n])


def pro_html(e):
    a = e.get("_exa_pro")
    if not a:
        return ""
    sig = a.get("signal", "unklar")
    try:
        nums = f" – {float(a.get('einschaetzung_prozent')):.0f}%"
    except (TypeError, ValueError):
        nums = ""
    ag = agreement(e)
    return (f'<hr><b>{SIGNAL_ICON.get(sig, "❔")} {model_label(EXA_MODEL_PRO)}: '
            f'{SIGNAL_TEXT.get(sig, sig)}</b>{nums}'
            f'<br><small><i>{escape(str(a.get("begruendung", "")))}</i></small>'
            + (f"<br><small>{escape(ag)}</small>" if ag else ""))


def build_html(groups, now, stamp):
    """Sortier- und durchsuchbare HTML-Tabelle aller neuen Maerkte (eigene Datei)."""
    rows = []
    for g in groups:
        topic = topic_name(g) if len(g) > 1 else ""
        for e in g:
            created = parse_time(e.get("createdAt"))
            age_h = (now - created).total_seconds() / 3600 if created else 0
            kind = "Esports" if e.get("_esports") else "Allgemein"
            url = f'https://polymarket.com/event/{e.get("slug", "")}'
            vol = float(e.get("volume") or 0)
            liq = float(e.get("liquidity") or 0)
            a = e.get("_exa")
            if a:
                sig = a.get("signal", "unklar")
                order = {"unterbewertet": 0, "ueberbewertet": 1, "fair": 2, "unklar": 3}.get(sig, 3)
                try:
                    nums = (f"<br>{escape(str(a.get('antwort', ''))[:40])}: Markt "
                            f"{float(a.get('marktpreis_prozent')):.0f}% → Exa "
                            f"{float(a.get('einschaetzung_prozent')):.0f}%")
                except (TypeError, ValueError):
                    nums = ""
                srcs = " ".join(
                    f'<a href="{escape(q["url"])}" target="_blank">[{escape(q.get("date") or "Quelle")}]</a>'
                    for q in a.get("quellen") or [])
                exa_cell = (f'<td data-v="{order}"><b>{SIGNAL_ICON.get(sig, "❔")} '
                            f'{SIGNAL_TEXT.get(sig, sig)}</b>{nums}'
                            f'<br><small>{escape(str(a.get("nachrichtenlage", "")))}</small>'
                            f'<br><small><i>{escape(str(a.get("begruendung", "")))}</i></small>'
                            f'<br><small>{srcs}</small>{pro_html(e)}</td>')
            else:
                exa_cell = '<td data-v="9"><small>nicht analysiert</small></td>'
            t = trade_info(e)
            if t and t["einstieg"] is not None:
                side = "Ja" if t["richtung"] == "ja" else "Nein"
                trade_cell = (f'<td data-v="{t["edge"] if t["edge"] is not None else -999}">'
                              f'{side} {t["einstieg"]:.1f}¢ · Spread {t["spread"]:.0f}¢<br>'
                              f'Edge {t["edge"]:+.1f} PP<br>'
                              f'{"✅ handelbar" if t["handelbar"] else "⚠️ " + escape(t["grund"])}</td>')
            else:
                trade_cell = '<td data-v="-999"><small>–</small></td>'
            rows.append(
                "<tr>"
                f"<td>{kind}</td>"
                f"<td>{escape(topic)}</td>"
                f'<td><a href="{escape(url)}" target="_blank">{escape(e.get("title") or "")}</a></td>'
                f'<td class="n" data-v="{vol:.0f}">{vol:,.0f} $</td>'
                f'<td class="n" data-v="{liq:.0f}">{liq:,.0f} $</td>'
                f'<td class="n" data-v="{age_h:.1f}">{age_h:.0f} h</td>'
                f"<td>{top_answers(e)}</td>"
                f"{exa_cell}"
                f"{trade_cell}"
                "</tr>"
            )
    cols = ["Art", "Thema", "Event", "Volumen", "Liquidität", "Alter", "Antwort (Ja-Preis)",
            "Exa-Analyse", f"Einstieg ({orderbook.TRADE_SIZE:.0f} $, ≤{orderbook.FILL_WINDOW:.0f}¢)"]
    head = "".join(f'<th onclick="sortBy({i})">{c}</th>' for i, c in enumerate(cols))
    return f"""<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Neue Märkte {stamp}</title><style>
body{{font-family:system-ui,sans-serif;margin:16px;background:#fafafa}}
input{{padding:8px;width:100%;max-width:400px;margin-bottom:12px;font-size:15px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:14px}}
th,td{{padding:6px 10px;border-bottom:1px solid #e5e5e5;text-align:left;vertical-align:top}}
th{{background:#0b5f3a;color:#fff;cursor:pointer;position:sticky;top:0}}
td.n{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
tr:hover{{background:#f0fff6}} a{{color:#0b5fff;text-decoration:none}}
p{{color:#444;font-size:14px;max-width:900px}}</style></head><body>
<h2>Neue Märkte – {stamp} – {len(rows)} Antworten</h2>
<p>Neu in den letzten {MAX_AGE_HOURS:.0f} h, ab {money(MIN_VOLUME)} Volumen. Nur Firmen &amp; Technik, alle Antworten mit Ja-Preis {P_LOW:.0f}–{P_HIGH:.0f} %.
Exa-Analyse: 🟢 unterbewertet · 🔴 überbewertet · ⚪ fair · ❔ unklar – automatische KI-Einschätzung, immer selbst prüfen.
Spaltenkopf anklicken zum Sortieren.</p>
<input id="q" placeholder="Suchen …" oninput="filter()">
<table id="t"><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>
<script>
let dir={{}};
function sortBy(c){{const tb=document.querySelector('#t tbody');const rows=[...tb.rows];dir[c]=!dir[c];
rows.sort((a,b)=>{{const x=a.cells[c],y=b.cells[c];
const vx=x.dataset.v!==undefined?parseFloat(x.dataset.v):x.innerText.toLowerCase();
const vy=y.dataset.v!==undefined?parseFloat(y.dataset.v):y.innerText.toLowerCase();
return (vx>vy?1:vx<vy?-1:0)*(dir[c]?-1:1);}});rows.forEach(r=>tb.appendChild(r));}}
function filter(){{const q=document.getElementById('q').value.toLowerCase();
for(const r of document.querySelectorAll('#t tbody tr'))r.style.display=r.innerText.toLowerCase().includes(q)?'':'none';}}
</script></body></html>""".encode("utf-8")


def send_document(filename, content, caption=""):
    if not TOKEN or not CHAT_ID:
        with open(filename, "wb") as f:
            f.write(content)
        print("Datei gespeichert:", filename)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendDocument",
        data={"chat_id": CHAT_ID, "caption": caption},
        files={"document": (filename, content, "text/html")},
        timeout=60,
    )
    if r.status_code != 200:
        print("Telegram-Fehler:", r.status_code, r.text[:300])


def send(text):
    if not TOKEN or not CHAT_ID:
        print(text)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": "true"},
        timeout=30,
    )
    if r.status_code != 200:
        print("Telegram-Fehler:", r.status_code, r.text[:300])


def send_blocks(header, blocks):
    msg = header
    for b in blocks:
        if len(msg) + len(b) + 2 > 3800:
            send(msg)
            msg = header + " (Fortsetzung)"
        msg += "\n\n" + b
    if blocks:
        send(msg)


# ---------------------------------------------------------------- Protokoll fuer Tracking

LOG_FIELDS = [
    "erfasst_am", "event_id", "event_slug", "event", "art", "market_id", "antwort", "enddatum",
    "volumen", "liquiditaet", "spread", "markt_prozent", "exa_prozent", "delta_pp", "signal",
    "nachrichtenlage", "begruendung", "quellen",
    # Orderbuch bei Erfassung (Cent) - Einstieg = Durchschnittspreis fuer TRADE_SIZE $ innerhalb FILL_WINDOW
    "ja_bid", "ja_ask", "nein_bid", "nein_ask", "einstieg_ja", "gefuellt_ja", "einstieg_nein",
    "gefuellt_nein", "richtung", "einstieg", "edge_pp", "handelbar", "handelbar_grund", "trade_size",
    # Vergleichsmodell (z. B. exa-pro) auf derselben Antwort
    "modell", "modell_pro", "exa_pro_prozent", "delta_pro_pp", "signal_pro", "begruendung_pro",
    "richtung_pro", "einstieg_pro", "edge_pro_pp", "handelbar_pro", "kosten_exa", "kosten_pro",
    # ArAIstotle (Facticity) auf derselben Antwort
    "ara_prozent", "ara_markt_prozent", "delta_ara_pp", "signal_ara", "begruendung_ara",
    "richtung_ara", "einstieg_ara", "edge_ara_pp", "handelbar_ara", "ara_rri", "ara_credits",
]


def open_markets(e):
    out = []
    for m in e.get("markets") or []:
        if m.get("closed"):
            continue
        try:
            p = float(json.loads(m.get("outcomePrices") or "[]")[0])
        except (ValueError, IndexError, TypeError):
            continue
        out.append((m, p))
    return out


def pick_market(e):
    """Welche Antwort wird getrackt: die von Exa genannte, sonst die einzige / teuerste.
    Rueckgabe: (market, preis, exa_passt) - exa_passt=True, wenn Exas Antwort zu diesem Markt gehoert."""
    mk = open_markets(e)
    if not mk:
        return None, None, False
    if len(mk) == 1:
        return mk[0][0], mk[0][1], True
    a = str((e.get("_exa") or {}).get("antwort") or "").strip().lower()
    if a and a not in ("ja", "yes"):
        for m, p in mk:
            name = str(m.get("groupItemTitle") or "").strip().lower()
            if name and (name == a or name in a or a in name):
                return m, p, True
    m, p = max(mk, key=lambda x: x[1])
    return m, p, False


def log_markets(events, now):
    """Haengt alle neuen Maerkte (mit oder ohne Exa-Analyse) an data/exa_log.csv an."""
    rows = []
    for e in events:
        m, p, _ = e.get("_pick") or pick_market(e)
        if not m:
            continue
        a = e.get("_exa") or {}
        exa_p = exa_prob(e, "_exa")
        a2 = e.get("_exa_pro") or {}
        pro_p = exa_prob(e, "_exa_pro")
        t2 = trade_info(e, "_exa_pro") or {}
        b = e.get("_book") or {}
        sp = orderbook.spread(b, "ja") if b else None
        if sp is None:
            try:
                sp = float(m.get("spread")) * 100
            except (TypeError, ValueError):
                sp = None
        mkt = round(p * 100, 1)
        t = trade_info(e) or {}
        rows.append({
            "erfasst_am": now.strftime("%Y-%m-%d %H:%M"),
            "event_id": (e.get("_event") or e).get("id"),
            "event_slug": e.get("slug", ""),
            "event": e.get("title", ""),
            "art": "Esports" if e.get("_esports") else "Allgemein",
            "market_id": m.get("id"),
            "antwort": m.get("groupItemTitle") or "Ja",
            "enddatum": (m.get("endDate") or e.get("endDate") or "")[:10],
            "volumen": round(float(e.get("volume") or 0)),
            "liquiditaet": round(float(e.get("liquidity") or 0)),
            "spread": "" if sp is None else round(sp, 1),
            "markt_prozent": mkt,
            "exa_prozent": "" if exa_p is None else round(exa_p, 1),
            "delta_pp": "" if exa_p is None else round(exa_p - mkt, 1),
            "signal": a.get("signal", "") if a else "",
            "nachrichtenlage": a.get("nachrichtenlage", "") if a else "",
            "begruendung": a.get("begruendung", "") if a else "",
            "quellen": " | ".join(q["url"] for q in a.get("quellen") or []) if a else "",
            **{k: ("" if b.get(k) is None else b.get(k)) for k in
               ("ja_bid", "ja_ask", "nein_bid", "nein_ask", "einstieg_ja", "gefuellt_ja",
                "einstieg_nein", "gefuellt_nein")},
            "richtung": t.get("richtung", ""),
            "einstieg": "" if t.get("einstieg") is None else t["einstieg"],
            "edge_pp": "" if t.get("edge") is None else t["edge"],
            "handelbar": "" if not t else ("ja" if t["handelbar"] else "nein"),
            "handelbar_grund": t.get("grund", ""),
            "trade_size": orderbook.TRADE_SIZE,
            "modell": a.get("model", "") if a else "",
            "modell_pro": a2.get("model", "") if a2 else "",
            "exa_pro_prozent": "" if pro_p is None else round(pro_p, 1),
            "delta_pro_pp": "" if pro_p is None else round(pro_p - mkt, 1),
            "signal_pro": a2.get("signal", "") if a2 else "",
            "begruendung_pro": a2.get("begruendung", "") if a2 else "",
            "richtung_pro": t2.get("richtung", ""),
            "einstieg_pro": "" if t2.get("einstieg") is None else t2["einstieg"],
            "edge_pro_pp": "" if t2.get("edge") is None else t2["edge"],
            "handelbar_pro": "" if not t2 else ("ja" if t2["handelbar"] else "nein"),
            "kosten_exa": "" if not a or a.get("kosten") is None else a.get("kosten"),
            "kosten_pro": "" if not a2 or a2.get("kosten") is None else a2.get("kosten"),
            **ara_fields(e, mkt),
        })
    orderbook.csv_append(LOG_FILE, LOG_FIELDS, rows)


def ara_fields(e, mkt):
    """Log-Spalten fuer ArAIstotle."""
    a = e.get("_ara") or {}
    p = exa_prob(e, "_ara")
    t = trade_info(e, "_ara") or {}
    blank = lambda v: "" if v is None else v
    return {
        "ara_prozent": "" if p is None else round(p, 1),
        "ara_markt_prozent": blank(a.get("marktpreis_prozent")),
        "delta_ara_pp": "" if p is None else round(p - mkt, 1),
        "signal_ara": a.get("signal", "") if a else "",
        "begruendung_ara": a.get("begruendung", "") if a else "",
        "richtung_ara": t.get("richtung", ""),
        "einstieg_ara": blank(t.get("einstieg")),
        "edge_ara_pp": blank(t.get("edge")),
        "handelbar_ara": "" if not t else ("ja" if t["handelbar"] else "nein"),
        "ara_rri": blank(a.get("rri")),
        "ara_credits": blank(a.get("credits")),
    }


# Seit 02.01.2027 wieder fuer alle neuen Maerkte an. NEW_ARAISTOTLE=0 schaltet es aus.
ARA_IN_NEW = (os.environ.get("NEW_ARAISTOTLE") or "1").strip() != "0"


def run_araistotle(events, state):
    """ArAIstotle fuer jede neue Antwort (dieselbe wie Exa). Neue Analysen, die bis
    zum Ende der Wartezeit nicht fertig sind, werden im naechsten Lauf nachgetragen."""
    if not ARA_IN_NEW or not araistotle.enabled():
        return {}
    items = []
    for e in sorted(events, key=lambda x: -float(x.get("volume") or 0)):
        m = (e.get("_pick") or (None,))[0]
        if m and m.get("id"):
            items.append((str(e["id"]), str(m["id"]), m.get("groupItemTitle") or "Ja"))
    res, info = araistotle.analyze(items)
    by_id = {str(e["id"]): e for e in events}
    for key, a in res.items():
        e = by_id[key]
        _, price, _ = e.get("_pick") or (None, None, None)
        if price is not None:
            set_ara_signal(a, price * 100)
        e["_ara"] = a
    pend = state.setdefault("ara_pending", {})
    now_iso = datetime.now(timezone.utc).isoformat()
    waiting = set(info.get("pending_keys") or []) | set(info.get("rest_keys") or [])
    for key, mid, name in items:
        if key in waiting:
            by_id[key]["_ara_pending"] = True
            pend[mid] = {"name": name, "seit": now_iso}
    return info


def set_ara_signal(a, mkt):
    """Signal aus ArAIstotle-% vs. Marktpreis (falls Facticity keinen Marktpreis mitliefert)."""
    if a.get("marktpreis_prozent") is None:
        a["marktpreis_prozent"] = round(mkt, 1)
    if a.get("signal") in ("offen", "unklar", None, ""):
        d = a["einschaetzung_prozent"] - mkt
        a["signal"] = "fair" if abs(d) < 2 else ("unterbewertet" if d > 0 else "ueberbewertet")


def fill_pending_araistotle(state):
    """Im letzten Lauf nicht fertige ArAIstotle-Analysen abholen und im Protokoll nachtragen.
    Rueckgabe: ({market_id: antwort}, info)."""
    pend = state.get("ara_pending") or {}
    if not pend or not ARA_IN_NEW or not araistotle.enabled():
        if pend and not ARA_IN_NEW:
            state["ara_pending"] = {}
        return {}, {}
    limit = datetime.now(timezone.utc) - timedelta(days=2)
    pend = {k: v for k, v in pend.items() if (parse_time(v.get("seit")) or limit) > limit}
    res, info = araistotle.analyze([(mid, mid, v.get("name") or "Ja") for mid, v in pend.items()], wait=120)
    offen = set(info.get("pending_keys") or []) | set(info.get("rest_keys") or [])
    if res:
        import csv
        try:
            with open(LOG_FILE, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                fields, rows = reader.fieldnames or LOG_FIELDS, list(reader)
        except FileNotFoundError:
            fields, rows = LOG_FIELDS, []
        for k in LOG_FIELDS:
            if k not in fields:
                fields.append(k)
        for r in rows:
            a = res.get(str(r.get("market_id")))
            if not a or r.get("ara_prozent"):
                continue
            mkt = float(r.get("markt_prozent") or 0)
            set_ara_signal(a, mkt)
            book = {k: orderbook_num(r.get(k)) for k in
                    ("ja_bid", "ja_ask", "nein_bid", "nein_ask", "einstieg_ja", "gefuellt_ja",
                     "einstieg_nein", "gefuellt_nein")}
            fake = {"_pick": ({"id": r.get("market_id")}, mkt / 100, True), "_ara": a,
                    "_book": book if book.get("einstieg_ja") is not None or book.get("einstieg_nein") is not None
                    else None, "markets": [{}]}
            r.update(ara_fields(fake, mkt))
        with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        print(f"ArAIstotle: {len(res)} Analysen aus dem letzten Lauf nachgetragen")
    state["ara_pending"] = {k: v for k, v in pend.items() if k in offen}
    return res, info


def orderbook_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- State

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


# ---------------------------------------------------------------- Firmen & Technik: je Antwort ein Eintrag

def antworten(e):
    """Zerlegt ein Event in seine offenen Antworten mit Ja-Preis P_LOW bis P_HIGH."""
    mk = open_markets(e)
    out = []
    for m, p in mk:
        if not (P_LOW <= p * 100 <= P_HIGH) or m.get("acceptingOrders") is False:
            continue
        # Leeres Orderbuch: Polymarket zeigt dann 50 %, obwohl es noch keinen Preis gibt. Spaeter erneut ansehen.
        if float(m.get("bestBid") or 0) <= 0.01 and float(m.get("bestAsk") or 1) >= 0.99:
            continue
        out.append({**e, "id": str(m.get("id")), "markets": [m], "_event": e,
                    "_focus": (m.get("groupItemTitle") or m.get("question")) if len(mk) > 1 else None})
    return out


def alter_stunden(e, now):
    t = parse_time(e.get("createdAt"))
    return None if t is None else (now - t).total_seconds() / 3600


def preise_schreiben(events, now):
    """Preise aller neuen Firmen-/Technik-Maerkte in den ersten 48 Stunden (unabhaengig vom Volumen)."""
    import exa_tracker as et
    cent = lambda v: "" if et.num(v) is None else round(et.num(v) * 100, 1)
    rows = []
    for e in events:
        alter = alter_stunden(e, now)
        if alter is None or alter > PREIS_STUNDEN:
            continue
        for m, p in open_markets(e):
            rows.append({"zeit": now.strftime("%Y-%m-%d %H:%M"), "event_id": e.get("id"),
                         "market_id": m.get("id"), "antwort": m.get("groupItemTitle") or "Ja",
                         "alter_h": round(alter, 1), "ja_prozent": round(p * 100, 1),
                         "ja_bid": cent(m.get("bestBid")), "ja_ask": cent(m.get("bestAsk")),
                         "volumen": round(et.num(m.get("volumeNum")) or et.num(m.get("volume")) or 0),
                         "quelle": "live"})
    # Lueckenloser Stundenverlauf: einmal je Markt, sobald die 48 Stunden vorbei sind
    fertig = {r["market_id"] for r in et.read_csv(PREIS_FILE) if r["quelle"] == "verlauf"}
    todo = [(e, m) for e in events if PREIS_STUNDEN < (alter_stunden(e, now) or 0)
            and float(e.get("volume") or 0) >= MIN_VOLUME
            for m, _ in open_markets(e) if str(m.get("id")) not in fertig]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for (e, m), punkte in zip(todo, pool.map(lambda x: orderbook.price_history(
                x[1], parse_time(x[0]["createdAt"]), PREIS_STUNDEN), todo)):
            start = parse_time(e["createdAt"]).timestamp()
            for t, p in punkte:
                rows.append({"zeit": datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M"),
                             "event_id": e.get("id"), "market_id": m.get("id"),
                             "antwort": m.get("groupItemTitle") or "Ja", "alter_h": round((t - start) / 3600, 1),
                             "ja_prozent": round(p * 100, 1), "quelle": "verlauf"})
    if rows:
        orderbook.csv_append(PREIS_FILE, PREIS_FIELDS, rows)
    print(f"Preisverlauf: {len(rows)} Zeilen ({len(todo)} Märkte nachgeladen)")


def probs_of(e):
    """Ja-% je Tool fuer paper.signale()."""
    return {"ArAIstotle": exa_prob(e, "_ara"), "Exa": exa_prob(e, "_exa"), "Exa Pro": exa_prob(e, "_exa_pro")}


def event_kopf(e, now):
    alter = alter_stunden(e, now) or 0
    return (f'🆕 <a href="https://polymarket.com/event/{e.get("slug", "")}"><b>{escape(e.get("title") or "")}</b></a>\n'
            f'   {money(e.get("volume"))} Vol · ' + (f"{alter:.0f} h alt" if alter < 48 else f"{alter / 24:.0f} Tage alt")
            + f' · Ende {(e.get("endDate") or "")[:10] or "offen"}')


def antwort_block(e, trades):
    """Eine Antwort: Marktpreis und je Tool Seite, Hoechstpreis und Verkaufspreis."""
    m, p = open_markets(e)[0]
    b = e.get("_book") or {}
    sp = orderbook.spread(b, "ja") if b else None
    line = (f'• <b>{escape(str(m.get("groupItemTitle") or "Ja")[:60])}</b>: Markt Ja {p * 100:.0f} %'
            + (f" · Spread {sp:.0f} ¢" if sp is not None else ""))
    for tool, key in (("ArAIstotle", "_ara"), ("Exa", "_exa"), ("Exa Pro", "_exa_pro")):
        a, t = e.get(key), trades.get((str(m.get("id")), tool))
        icon = paper.ICON[tool]
        if t:
            line += "\n" + paper.signal_zeile(t, (a or {}).get("begruendung") if tool != "Exa Pro" else "")
        elif a:
            v = exa_prob(e, key)
            line += f"\n   {icon} {tool}: " + ("unklar" if v is None else f"Ja {v:.0f} %, kein Trade")
        elif tool == "ArAIstotle" and e.get("_ara_pending"):
            line += f"\n   {icon} ArAIstotle rechnet noch, kommt als Nachtrag"
    return line


def nachtrag(res, now):
    """ArAIstotle-Ergebnisse aus frueheren Laeufen: Paper-Trade anlegen, Telegram-Bloecke zurueckgeben."""
    if not res:
        return []
    import exa_tracker as et
    ms = {k: m for k, m in et.fetch_markets(list(res)).items() if not m.get("closed")}
    ev = lambda m: (m.get("events") or [{}])[0]
    trades = paper.signale([(paper.NEU, m, ev(m), {"ArAIstotle": res[k].get("einschaetzung_prozent")})
                            for k, m in ms.items()], now)
    return [f'• <a href="https://polymarket.com/event/{t["event_slug"]}">{escape(t["frage"][:110])}</a>\n'
            + paper.signal_zeile(t, res[mid].get("begruendung")) for (mid, _), t in trades.items()]


def credit_hinweis(info, leer):
    credits = info.get("credits_left")
    if info.get("fehler") and "credit" in info["fehler"].lower():
        return "\n🚨 <b>Facticity-Credits leer</b> – ArAIstotle analysiert nicht mehr. Aufladen auf app.facticity.ai"
    if credits is not None and credits < araistotle.LOW_CREDITS:
        return f"\n⚠️ Facticity-Credits fast leer: noch {credits:.0f} (neue Analyse = 10)"
    if info.get("fehler") and leer:
        return f"\n⚠️ ArAIstotle nicht erreichbar: {escape(info['fehler'][:150])}"
    return ""


# ---------------------------------------------------------------- Main

def main():
    if os.environ.get("GITHUB_ACTIONS") and (not TOKEN or not CHAT_ID):
        raise SystemExit("TELEGRAM_BOT_TOKEN oder TELEGRAM_CHAT_ID fehlt – Secrets prüfen.")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    alle = [e for e in fetch_new_events(cutoff, 0)
            if (parse_time(e.get("createdAt")) or now) >= cutoff and not is_junk(e) and themen.passt(e)]
    try:
        preise_schreiben(alle, now)
    except Exception as ex:
        print("Preisverlauf fehlgeschlagen:", ex)
    events = [e for e in alle if float(e.get("volume") or 0) >= MIN_VOLUME]

    state = load_state()
    seen = state.get("seen", {})          # Events, die schon vor der Umstellung gemeldet wurden
    maerkte = state.get("maerkte", {})    # gepruefte Antworten (market_id)
    keep_after = now - timedelta(days=30)
    seen = {k: v for k, v in seen.items() if (parse_time(v) or now) >= keep_after}
    maerkte = {k: v for k, v in maerkte.items() if (parse_time(v) or now) >= keep_after}

    fresh = [a for e in sorted(events, key=lambda e: e.get("createdAt") or "") if str(e["id"]) not in seen
             for a in antworten(e) if a["id"] not in maerkte]
    rest = len(fresh) - MAX_PER_RUN
    fresh = fresh[:MAX_PER_RUN]           # aelteste zuerst; der Rest bleibt fuer den naechsten Lauf
    maerkte.update({a["id"]: now.isoformat() for a in fresh})
    state.update({"initialized": True, "seen": seen, "maerkte": maerkte})

    # ArAIstotle-Analysen aus frueheren Laeufen nachtragen
    ara_info, late = {}, []
    try:
        res, ara_info = fill_pending_araistotle(state)
        late = nachtrag(res, now)
    except Exception as ex:
        print("ArAIstotle-Nachtrag fehlgeschlagen:", ex)
    save_state(state)

    now_local = now.astimezone(TZ).strftime("%d.%m. %H:%M")
    if late:
        send_blocks(f"🧠 <b>ArAIstotle-Nachtrag</b> ({now_local})" + credit_hinweis(ara_info, False), late)
    if not fresh:
        print(f"Keine neuen Märkte (geprüft: {len(events)} Events)")
        return

    analyze_all(fresh)
    attach_books(fresh)
    try:
        ara_info = run_araistotle(fresh, state) or ara_info
    except Exception as ex:
        print("ArAIstotle-Fehler:", ex)
    save_state(state)
    log_markets(fresh, now)
    trades = {}
    try:
        trades = paper.signale([(paper.NEU, e["markets"][0], e["_event"], probs_of(e)) for e in fresh], now)
    except Exception as ex:
        print("Paper-Trade-Fehler:", ex)

    # Google Sheet sofort mit den neuen Maerkten aktualisieren (Fehler stoppen den Alarm nicht)
    sheet_link = ""
    if os.environ.get("GOOGLE_SHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"):
        try:
            import exa_tracker
            exa_tracker.sync_sheet()
            sheet_link = f'\n📄 <a href="{exa_tracker.gsheet.sheet_url()}">Tracking-Tabelle öffnen</a>'
        except Exception as ex:
            print("Google-Sheet-Fehler:", ex)
        paper.sync_sheet(paper.load())

    je_event = {}
    for e in fresh:
        je_event.setdefault(str(e["_event"]["id"]), []).append(e)
    blocks = []
    for gruppe in je_event.values():
        teile = [antwort_block(e, trades) for e in gruppe]
        blocks.append(event_kopf(gruppe[0]["_event"], now) + "\n" + teile[0])
        blocks.extend(teile[1:])
    header = (f"🆕 <b>Neue Märkte: Firmen &amp; Technik</b> ({now_local})\n{len(fresh)} Antworten in "
              f"{len(je_event)} Märkten, ab {money(MIN_VOLUME)} Volumen, Ja {P_LOW:.0f} bis {P_HIGH:.0f} %"
              + (f" · {rest} weitere im nächsten Lauf" if rest > 0 else "")
              + f"\nNicht gekauft nach {paper.ORDER_STUNDEN:.0f} h: Order löschen")
    header += credit_hinweis(ara_info, not any(e.get("_ara") for e in fresh))
    send_blocks(header + sheet_link, blocks)

    stamp = now.astimezone(TZ).strftime("%Y-%m-%d_%H%M")
    send_document(f"neue_maerkte_{stamp}.html", build_html(list(je_event.values()), now, stamp),
                  f"🆕 {len(fresh)} neue Antworten – im Browser öffnen")
    print(f"{len(fresh)} neue Antworten gemeldet")


if __name__ == "__main__":
    main()
