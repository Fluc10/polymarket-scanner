"""
eSports-Props-Tracker fuer Polymarket und Kalshi (eigene Kategorie, getrennt von Endspurt und Neue-Maerkte-Alarm).

Props = allgemeine Esports-Ereignisse, keine einzelnen Spiele: Turniersieger, Qualifikation,
Roster/Transfers, Awards/MVP, Saisonrekorde. Spiel-, Map-, Spread-, Total- und "First X"-Maerkte
werden ausgefiltert.

Zwei Modi (Umgebungsvariable PROPS_MODE, Workflow esports_props.yml):

  voll    (alle 2 Stunden)
    1. Alle offenen Esports-Props auf Polymarket (Tag "esports") und Kalshi (Serien mit Tag "Esports").
    2. Neue Events -> Telegram + Analyse mit Exa und Exa Pro (gleiche Antwort, wie im Neue-Maerkte-Alarm).
    3. Preis-Snapshot aller offenen Props -> data/esports_props/prices_JJJJ-MM.csv
    4. Preisentwicklung: Veraenderung ueber 2 h und 24 h; starke Bewegungen -> Telegram + Exa-Check.
    5. Preisalarme pruefen (siehe unten).
    6. Google Sheet: Blaetter "eSports-Props" und "eSports-Alarme".

  alarme  (in den Stunden dazwischen und jeweils zur halben Stunde -> alle 30 Minuten)
    Nur die Preisalarme pruefen (billig, wenige API-Aufrufe).

ArAIstotle (Facticity): prueft dieselbe Antwort wie Exa bei neuen Events, starken Bewegungen und
ausgeloesten Preisalarmen (nur Polymarket - Facticity kennt keine Kalshi-Maerkte). Neue Analysen
brauchen einige Minuten; der Lauf wartet bis PROPS_ARA_WAIT Sekunden (Standard 900) und schickt die
Meldung erst danach. Was dann noch nicht fertig ist, kommt im naechsten vollen Lauf als Nachtrag.
PROPS_ARAISTOTLE=0 schaltet es aus. Kosten: neue Analyse 10 Credits, vorhandene 2.

Preisalarme: config/esports_alarme.json (wird im Chat gepflegt). Pro Alarm:
  id          eindeutiger Name, z. B. "t1-worlds-ja-30"
  plattform   "polymarket" oder "kalshi"
  markt       Polymarket: Markt-ID oder Markt-Slug · Kalshi: Markt-Ticker
  seite       "ja" oder "nein"
  bedingung   "kaufen_bis"   bester Ask der Seite <= preis  (du koenntest jetzt zu deinem Preis kaufen)
              "verkaufen_ab" bester Bid der Seite >= preis
              "unter"        Mid der Seite <= preis
              "ueber"        Mid der Seite >= preis
  preis       Cent (0-100)
  notiz       optional
  aktiv       true/false (Standard true)
  wiederholen optional; true = nach dem Ausloesen wieder scharf, sobald die Bedingung nicht mehr gilt
Ausgeloest wird einmal; die Meldung enthaelt Orderbuch, verfuegbares Volumen bis zum Preis und eine
frische Analyse von Exa und Exa Pro zu genau dieser Antwort. Es werden KEINE Orders abgeschickt.

Dateien (data/esports_props/, werden vom Workflow committed):
  markets.csv    alle getrackten Maerkte (Stammdaten, erster Preis)
  prices_*.csv   Preis-Snapshots alle 2 h
  exa.csv        alle Exa- und ArAIstotle-Analysen (Anlass: neu / bewegung / alarm; modell "araistotle")
  alarme.csv     Protokoll ausgeloester Alarme
  state.json     bekannte Events, offene Exa- und ArAIstotle-Analysen, Alarm- und Bewegungsstatus
"""
import csv
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

import araistotle
import gsheet
import kalshi_endgame as kalshi
import new_markets as nm
import orderbook

TZ = ZoneInfo("Europe/Vienna")
DIR = os.path.join("data", "esports_props")
MARKETS_FILE = os.path.join(DIR, "markets.csv")
EXA_FILE = os.path.join(DIR, "exa.csv")
ALERT_LOG = os.path.join(DIR, "alarme.csv")
STATE_FILE = os.path.join(DIR, "state.json")
ALERTS_FILE = os.path.join("config", "esports_alarme.json")

env = orderbook.env_float
MODE = (os.environ.get("PROPS_MODE") or "voll").strip().lower()
MIN_VOLUME = env("PROPS_MIN_VOLUME", 0)          # Mindestvolumen fuer die Meldung neuer Events ($ bzw. Kontrakte)
EXA_MAX_NEW = int(env("PROPS_EXA_MAX", 10))      # Exa-Analysen neuer Events pro Lauf (Rest im naechsten Lauf)
EXA_MAX_MOVES = int(env("PROPS_EXA_MOVES", 5))   # Exa-Analysen fuer starke Bewegungen pro Lauf
MOVE_2H = env("PROPS_MOVE_2H", 6)                # Prozentpunkte in ca. 2 h fuer eine Bewegungsmeldung
MOVE_24H = env("PROPS_MOVE_24H", 10)             # Prozentpunkte in ca. 24 h
MOVE_MAX_SPREAD = env("PROPS_MOVE_MAX_SPREAD", 10)  # nur Maerkte mit Spread <= X Cent (sonst Rauschen)
USE_KALSHI = os.environ.get("PROPS_KALSHI", "1").strip() != "0"
ARA_ON = os.environ.get("PROPS_ARAISTOTLE", "1").strip() != "0"
ARA_WAIT = int(env("PROPS_ARA_WAIT", 900))      # Sekunden Warten auf neue ArAIstotle-Analysen

# Polymarket: Spielwetten (wie im Neue-Maerkte-Alarm) + Map/Game/Spread/Total/First-X
PM_GAME_RE = re.compile(r"\bvs\.?\b|\bv\.\s|game \d+|map \d+|\bspread\b|o/u|over/under|total (maps|games|kills)"
                        r"|first (blood|dragon|baron|tower|herald)|\bbo[1357]\b|\bhandicap\b", re.I)
# Kalshi: Serien fuer einzelne Spiele
K_SERIES_GAME_RE = re.compile(r"GAME|MAPWINNER|SPREAD|TOTAL|KILLS|FDRAGON|FBARON|FHERALD|FBLOOD|FTOWER|"
                              r"FIRSTBLOOD|ROUND|MATCH|RLMAP", re.I)
K_TITLE_GAME_RE = re.compile(r"\b(game|games|map|maps|spread|total|kills|match|round)\b|"
                             r"first (dragon|baron|herald|blood|tower)|\bvs\.?\b|\bv\.\s", re.I)

MARKET_FIELDS = ["erfasst_am", "plattform", "markt_id", "event_id", "event", "antwort", "enddatum", "url",
                 "erster_mid", "erster_bid", "erster_ask", "volumen_erfassung", "herkunft"]
PRICE_FIELDS = ["zeit", "plattform", "markt_id", "ja_bid", "ja_ask", "ja_mid", "spread_ct", "letzter",
                "volumen"]
EXA_FIELDS = ["zeit", "anlass", "plattform", "event_id", "event", "markt_id", "antwort", "modell",
              "markt_prozent", "exa_prozent", "delta_pp", "signal", "nachrichtenlage", "begruendung",
              "quellen", "kosten"]
ALERT_FIELDS = ["zeit", "alarm_id", "plattform", "markt", "event", "antwort", "seite", "bedingung", "preis",
                "bid", "ask", "mid", "usd_bis_preis", "exa_prozent", "exa_pro_prozent", "ara_prozent", "notiz"]
COND_TEXT = {"kaufen_bis": "Ask ≤", "verkaufen_ab": "Bid ≥", "unter": "Mid ≤", "ueber": "Mid ≥"}


# ---------------------------------------------------------------- Hilfen

def now_utc():
    return datetime.now(timezone.utc)


def stamp(t):
    return t.strftime("%Y-%m-%d %H:%M")


def local(t):
    return t.astimezone(TZ).strftime("%d.%m. %H:%M")


def fnum(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    os.makedirs(DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def pct(v, digits=0):
    return "–" if v is None else f"{v:.{digits}f}%"


# ---------------------------------------------------------------- Polymarket

def pm_quote(m):
    """(bid, ask, mid, letzter) des Ja-Tokens in Cent aus den Gamma-Feldern."""
    bid, ask = fnum(m.get("bestBid")), fnum(m.get("bestAsk"))
    bid = round(bid * 100, 2) if bid else None
    ask = round(ask * 100, 2) if ask and ask < 1 else None
    last = fnum(m.get("lastTradePrice"))
    last = round(last * 100, 2) if last is not None else None
    if bid and ask and bid < ask:
        mid = round((bid + ask) / 2, 2)
    else:
        try:
            mid = round(float(json.loads(m.get("outcomePrices") or "[]")[0]) * 100, 2)
        except (ValueError, IndexError, TypeError):
            mid = last
    return bid, ask, mid, last


def pm_fetch_events():
    """Alle offenen Esports-Events auf Polymarket (inkl. Spiele; Filter danach)."""
    events, cursor = [], None
    for _ in range(40):
        params = {"closed": "false", "limit": 100, "order": "createdAt", "ascending": "false",
                  "tag_slug": "esports"}
        if cursor:
            params["after_cursor"] = cursor
        data = nm.get_json(f"{nm.GAMMA}/events/keyset", params)
        page = data.get("events") or []
        events.extend(page)
        cursor = data.get("next_cursor")
        if not cursor or not page:
            break
    return events


def pm_is_prop(e):
    title = e.get("title") or ""
    if PM_GAME_RE.search(title):
        return False
    # Events, deren offene Maerkte alle Spielwetten sind, ebenfalls weg
    qs = [m.get("question") or "" for m in e.get("markets") or [] if not m.get("closed")]
    return bool(qs) and not all(PM_GAME_RE.search(q) for q in qs)


def pm_event_record(e):
    url = f"https://polymarket.com/event/{e.get('slug', '')}"
    markets = []
    opened = [m for m in e.get("markets") or [] if not m.get("closed")]
    for m in opened:
        if PM_GAME_RE.search(m.get("question") or ""):
            continue
        bid, ask, mid, last = pm_quote(m)
        markets.append({
            "plattform": "polymarket", "markt_id": str(m.get("id")), "event_id": str(e.get("id")),
            "event": e.get("title") or "", "antwort": m.get("groupItemTitle") or ("Ja" if len(opened) == 1 else m.get("question") or ""),
            "enddatum": (m.get("endDate") or e.get("endDate") or "")[:10], "url": url,
            "bid": bid, "ask": ask, "mid": mid, "letzter": last,
            "spread": round(ask - bid, 2) if bid is not None and ask is not None else None,
            "volumen": fnum(m.get("volumeNum")) or fnum(m.get("volume")) or 0.0, "_raw": m,
        })
    return {"key": f"pm:{e.get('id')}", "plattform": "polymarket", "event_id": str(e.get("id")),
            "event": e.get("title") or "", "url": url, "erstellt": e.get("createdAt") or "",
            "volumen": fnum(e.get("volume")) or 0.0, "beschreibung": e.get("description") or "",
            "enddatum": (e.get("endDate") or "")[:10], "markets": markets}


def pm_market(ident):
    """Gamma-Markt per ID oder Slug."""
    ident = str(ident).strip()
    params = {"id": ident} if ident.isdigit() else {"slug": ident}
    data = nm.get_json(f"{nm.GAMMA}/markets", params)
    if isinstance(data, list) and data:
        return data[0]
    return None


# ---------------------------------------------------------------- Kalshi

def k_series():
    d = kalshi.get_json("/series", {"tags": "Esports"}) or {}
    out = []
    for s in d.get("series") or []:
        t, title = str(s.get("ticker") or ""), str(s.get("title") or "")
        if not t or K_SERIES_GAME_RE.search(t) or K_TITLE_GAME_RE.search(title):
            continue
        out.append(s)
    return out


def k_events_of(series_ticker):
    out, cursor = [], None
    for _ in range(10):
        p = {"series_ticker": series_ticker, "status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        d = kalshi.get_json("/events", p)
        if not d:
            break
        out.extend(d.get("events") or [])
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


def k_fetch_events():
    series = k_series()
    events = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for evs in pool.map(lambda s: k_events_of(s.get("ticker")), series):
            events.extend(evs)
    print(f"Kalshi: {len(series)} Prop-Serien, {len(events)} offene Events")
    return events


def k_event_record(ev):
    st = str(ev.get("series_ticker") or "")
    url = f"https://kalshi.com/markets/{st.lower()}" if st else "https://kalshi.com"
    markets = []
    for m in ev.get("markets") or []:
        if not kalshi.is_open(m):
            continue
        label = f"{m.get('title') or ''} {m.get('yes_sub_title') or ''}"
        if re.search(r"\bvs\.?\b", label, re.I):
            continue
        bid, ask, mid = kalshi.yes_quote(m)
        markets.append({
            "plattform": "kalshi", "markt_id": m.get("ticker"), "event_id": ev.get("event_ticker"),
            "event": ev.get("title") or "", "antwort": m.get("yes_sub_title") or m.get("title") or "Ja",
            "enddatum": str(m.get("close_time") or "")[:10], "url": url,
            "bid": bid or None, "ask": ask or None, "mid": mid, "letzter": kalshi.cents(m, "last_price"),
            "spread": round(ask - bid, 2) if bid and ask else None,
            "volumen": kalshi.num(m, "volume"), "_raw": m,
        })
    first = (ev.get("markets") or [{}])[0]
    created = min((str(m.get("open_time") or "") for m in ev.get("markets") or [] if m.get("open_time")),
                  default="")
    return {"key": f"k:{ev.get('event_ticker')}", "plattform": "kalshi", "event_id": ev.get("event_ticker"),
            "event": ev.get("title") or "", "url": url, "erstellt": created,
            "volumen": sum(m["volumen"] for m in markets), "beschreibung": first.get("rules_primary") or "",
            "enddatum": max((m["enddatum"] for m in markets), default=""), "markets": markets}


# ---------------------------------------------------------------- Exa

def named(rec):
    """True, wenn die Antwort einen eigenen Namen hat (Mehrfach-Event oder einzelne benannte Antwort)."""
    return len(rec["markets"]) > 1 or any(str(m["antwort"]) not in ("", "Ja", rec["event"]) for m in rec["markets"])


def pseudo_event(rec):
    """Event im Gamma-Format fuer new_markets.exa_analyze (auch fuer Kalshi)."""
    mk = rec["markets"]
    return {
        "title": rec["event"], "description": rec.get("beschreibung") or "", "endDate": rec.get("enddatum") or "",
        "markets": [{"groupItemTitle": m["antwort"] if named(rec) else "Ja",
                     "outcomePrices": json.dumps([(m["mid"] or 0) / 100, 1 - (m["mid"] or 0) / 100]),
                     "closed": False} for m in mk if m["mid"] is not None],
    }


def match_market(rec, answer):
    """Markt des Events, den Exa meint (bei Ja/Nein-Events der einzige)."""
    if len(rec["markets"]) == 1:
        return rec["markets"][0]
    a = str(answer or "").strip().lower()
    for m in rec["markets"]:
        name = str(m["antwort"]).strip().lower()
        if a and name and (a == name or a in name or name in a):
            return m
    return None


def exa_pair(rec, focus_market=None):
    """Exa (Hauptmodell) + Exa Pro auf derselben Antwort. Rueckgabe: (markt, exa, exa_pro)."""
    if not nm.EXA_API_KEY:
        return focus_market, None, None
    platform = "Polymarket" if rec["plattform"] == "polymarket" else "Kalshi"
    ev = pseudo_event(rec)
    multi = named(rec)
    focus = focus_market["antwort"] if (focus_market and multi) else None
    main = nm.exa_analyze(ev, nm.EXA_MODEL_MAIN, focus, platform)
    m = focus_market or (match_market(rec, (main or {}).get("antwort")) if main else None)
    if m is None and rec["markets"]:
        m = max(rec["markets"], key=lambda x: x["mid"] or 0)
    pro = None
    if nm.EXA_MODEL_PRO and m:
        pro = nm.exa_analyze(ev, nm.EXA_MODEL_PRO, m["antwort"] if multi else None, platform)
    return m, main, pro


def exa_rows(anlass, rec, m, main, pro, t):
    rows = []
    for a in (main, pro):
        if not a:
            continue
        mp, ep = fnum(a.get("marktpreis_prozent")), fnum(a.get("einschaetzung_prozent"))
        rows.append({
            "zeit": stamp(t), "anlass": anlass, "plattform": rec["plattform"], "event_id": rec["event_id"],
            "event": rec["event"], "markt_id": m["markt_id"] if m else "", "antwort": a.get("antwort") or "",
            "modell": a.get("model") or "", "markt_prozent": mp if mp is not None else "",
            "exa_prozent": ep if ep is not None else "",
            "delta_pp": round(ep - mp, 1) if ep is not None and mp is not None else "",
            "signal": a.get("signal") or "", "nachrichtenlage": a.get("nachrichtenlage") or "",
            "begruendung": a.get("begruendung") or "",
            "quellen": " | ".join(q.get("url") or "" for q in a.get("quellen") or []),
            "kosten": a.get("kosten") or "",
        })
    return rows


def exa_lines(main, pro):
    out = []
    if main:
        out.append(nm.exa_short(main, nm.model_label(nm.EXA_MODEL_MAIN)))
    if pro:
        out.append(nm.exa_short(pro, nm.model_label(nm.EXA_MODEL_PRO), reason_len=150))
    return out


# ---------------------------------------------------------------- ArAIstotle (Facticity)

def ara_enabled():
    return ARA_ON and araistotle.enabled()


def ara_check(pairs, state, now, wait=None):
    """ArAIstotle fuer [(key, anlass, rec, markt)] - nur Polymarket.
    Rueckgabe: ({key: antwort}, {key: True wenn noch offen}, info). Ergebnisse landen in exa.csv,
    nicht fertige Analysen in state["ara_offen"] (Nachtrag im naechsten vollen Lauf)."""
    pairs = [x for x in pairs if x[3] and x[2]["plattform"] == "polymarket"]
    if not pairs or not ara_enabled():
        return {}, {}, {}
    by = {k: (anl, rec, m) for k, anl, rec, m in pairs}
    items = [(k, m["markt_id"], m["antwort"] if len(rec["markets"]) > 1 else "Ja") for k, anl, rec, m in pairs]
    res, info = araistotle.analyze(items, wait=ARA_WAIT if wait is None else wait)
    rows = []
    for k, a in res.items():
        anl, rec, m = by[k]
        if m["mid"] is not None:
            nm.set_ara_signal(a, m["mid"])
        rows += exa_rows(anl, rec, m, a, None, now)
    orderbook.csv_append(EXA_FILE, EXA_FIELDS, rows)
    pend = state.setdefault("ara_offen", {})
    open_keys = {}
    for k in info.get("pending_keys") or []:
        anl, rec, m = by[k]
        pend[m["markt_id"]] = {"anlass": anl, "event": rec["key"], "seit": stamp(now)}
        open_keys[k] = True
    return res, open_keys, info


def ara_line(a, pending=False):
    if a:
        return nm.exa_short(a, "ArAIstotle", reason_len=150)
    if pending:
        return "⏳ ArAIstotle rechnet noch – kommt im nächsten Lauf als Nachtrag"
    return ""


def ara_credit_note(info):
    """Hinweis bei leeren/knappen Facticity-Credits (sonst leer)."""
    if not info:
        return ""
    c = info.get("credits_left")
    if info.get("fehler") and "credit" in info["fehler"].lower():
        return "\n🚨 <b>Facticity-Credits leer</b> – ArAIstotle analysiert nicht mehr. Aufladen auf app.facticity.ai"
    if c is not None and c < araistotle.LOW_CREDITS:
        return f"\n⚠️ Facticity-Credits fast leer: noch {c:.0f} (neue Analyse = 10)"
    return ""


def ara_fill_pending(records, state, now):
    """Im letzten Lauf nicht fertig gewordene ArAIstotle-Analysen abholen -> exa.csv + Telegram-Nachtrag."""
    pend = state.get("ara_offen") or {}
    if not pend or not ara_enabled():
        return
    limit = now - timedelta(days=2)
    by_mid = {m["markt_id"]: (rec, m) for rec in records if rec["plattform"] == "polymarket"
              for m in rec["markets"]}
    pairs = []
    for mid, v in list(pend.items()):
        try:
            too_old = kalshi.parse_utc(v.get("seit")) < limit
        except (TypeError, ValueError):
            too_old = True
        if too_old or mid not in by_mid:
            pend.pop(mid, None)
            continue
        rec, m = by_mid[mid]
        pairs.append((mid, v.get("anlass") or "neu", rec, m))
    for mid, *_ in pairs:
        pend.pop(mid, None)          # ara_check traegt noch offene wieder ein
    res, _, info = ara_check(pairs, state, now, wait=120)
    if not res:
        return
    blocks = []
    for mid, anl, rec, m in pairs:
        a = res.get(mid)
        if not a:
            continue
        title = rec["event"] if len(rec["markets"]) == 1 else f"{rec['event']} – {m['antwort']}"
        blocks.append(f'🧠 <a href="{escape(rec["url"])}">{escape(title[:90])}</a> · Anlass: {anl}\n'
                      f"   Mid {m['mid'] if m['mid'] is not None else '–'}% · Bid {m['bid'] or '–'}¢ / Ask {m['ask'] or '–'}¢\n"
                      f"   {ara_line(a)}")
    if blocks:
        nm.send_blocks(f"🧠 <b>eSports-Props: ArAIstotle-Nachtrag</b> ({local(now)})" + ara_credit_note(info), blocks)


# ---------------------------------------------------------------- Preisverlauf

def price_file(t):
    return os.path.join(DIR, f"prices_{t.strftime('%Y-%m')}.csv")


def load_history(now, hours=31):
    """{plattform:markt_id: [(zeit, mid, spread)]} der letzten `hours` Stunden."""
    files = {price_file(now), price_file(now - timedelta(hours=hours))}
    hist, since = {}, now - timedelta(hours=hours)
    for f in files:
        for r in read_csv(f):
            try:
                t = kalshi.parse_utc(r["zeit"])
            except (KeyError, ValueError, TypeError):
                continue
            if t < since:
                continue
            hist.setdefault(f"{r['plattform']}:{r['markt_id']}", []).append(
                (t, fnum(r.get("ja_mid")), fnum(r.get("spread_ct"))))
    for v in hist.values():
        v.sort(key=lambda x: x[0])
    return hist


def mid_at(series, target, lo_h, hi_h, now):
    """Mid des Snapshots, der am naechsten an `target` liegt (nur Snapshots lo_h..hi_h Stunden alt,
    Spread <= MOVE_MAX_SPREAD)."""
    best = None
    for t, mid, sp in series:
        age = (now - t).total_seconds() / 3600
        if not (lo_h <= age <= hi_h) or mid is None or (sp is not None and sp > MOVE_MAX_SPREAD):
            continue
        d = abs((t - target).total_seconds())
        if best is None or d < best[0]:
            best = (d, mid)
    return None if best is None else best[1]


def deltas(m, hist, now):
    s = hist.get(f"{m['plattform']}:{m['markt_id']}", [])
    if m["mid"] is None:
        return None, None
    d2 = mid_at(s, now - timedelta(hours=2), 1.5, 3.5, now)
    d24 = mid_at(s, now - timedelta(hours=24), 20, 30, now)
    return (None if d2 is None else round(m["mid"] - d2, 1)), (None if d24 is None else round(m["mid"] - d24, 1))


# ---------------------------------------------------------------- Preisalarme

def load_alerts():
    try:
        with open(ALERTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as ex:
        print("Alarm-Datei fehlerhaft:", ex)
        nm.send(f"⚠️ <b>eSports-Alarme</b>: {escape(ALERTS_FILE)} ist kein gültiges JSON ({escape(str(ex))})")
        return []
    alerts = data.get("alarme") if isinstance(data, dict) else data
    return [a for a in alerts or [] if isinstance(a, dict) and a.get("id")]


def alert_book(a):
    """Aktueller Stand einer Alarm-Seite: dict(bid, ask, mid, asks, bids, event, antwort, rec, markt, offen)."""
    plat, ident, side = str(a.get("plattform", "")).lower(), a.get("markt"), str(a.get("seite", "ja")).lower()
    if plat == "polymarket":
        m = pm_market(ident)
        if not m:
            return None
        books = orderbook.books_of(m)
        ev = (m.get("events") or [{}])[0]
        bid, ask, mid, last = pm_quote(m)
        rec_m = {"plattform": "polymarket", "markt_id": str(m.get("id")), "event_id": str(ev.get("id") or ""),
                 "event": ev.get("title") or m.get("question") or "", "antwort": m.get("groupItemTitle") or "Ja",
                 "enddatum": (m.get("endDate") or "")[:10], "url": f"https://polymarket.com/event/{ev.get('slug', '')}",
                 "bid": bid, "ask": ask, "mid": mid, "letzter": last, "spread": None, "volumen": 0}
        rec = {"plattform": "polymarket", "event_id": rec_m["event_id"],
               "event": rec_m["event"] if m.get("groupItemTitle") else (m.get("question") or rec_m["event"]),
               "url": rec_m["url"], "beschreibung": m.get("description") or ev.get("description") or "",
               "enddatum": rec_m["enddatum"], "markets": [rec_m]}
        is_open = not m.get("closed") and m.get("active", True)
    elif plat == "kalshi":
        found = kalshi.fetch_markets([ident])
        m = found.get(ident)
        if not m:
            return None
        books = kalshi.get_books(ident)
        bid, ask, mid = kalshi.yes_quote(m)
        rec_m = {"plattform": "kalshi", "markt_id": ident, "event_id": m.get("event_ticker") or "",
                 "event": m.get("title") or "", "antwort": m.get("yes_sub_title") or "Ja",
                 "enddatum": str(m.get("close_time") or "")[:10],
                 "url": f"https://kalshi.com/markets/{str(m.get('event_ticker') or '').split('-')[0].lower()}",
                 "bid": bid, "ask": ask, "mid": mid, "letzter": None, "spread": None, "volumen": 0}
        rec = {"plattform": "kalshi", "event_id": rec_m["event_id"], "event": rec_m["event"], "url": rec_m["url"],
               "beschreibung": m.get("rules_primary") or "", "enddatum": rec_m["enddatum"], "markets": [rec_m]}
        is_open = kalshi.is_open(m)
    else:
        return None
    if not books:
        return {"offen": is_open, "rec": rec, "markt": rec_m, "bid": None, "ask": None, "mid": None,
                "asks": [], "bids": []}
    (yb, ya), (nb, na) = books
    bids, asks = (yb, ya) if side == "ja" else (nb, na)
    b = round(bids[0][0] * 100, 2) if bids else None
    k = round(asks[0][0] * 100, 2) if asks else None
    md = round((b + k) / 2, 2) if b is not None and k is not None else None
    return {"offen": is_open, "rec": rec, "markt": rec_m, "bid": b, "ask": k, "mid": md,
            "asks": asks, "bids": bids}


def condition_met(a, st):
    cond, price = a.get("bedingung"), fnum(a.get("preis"))
    if price is None:
        return False, None
    val = {"kaufen_bis": st["ask"], "verkaufen_ab": st["bid"], "unter": st["mid"], "ueber": st["mid"]}.get(cond)
    if val is None:
        return False, None
    if cond in ("kaufen_bis", "unter"):
        return val <= price + 1e-9, val
    return val >= price - 1e-9, val


def usd_at_price(a, st):
    """$, die bis zum Alarmpreis im Buch liegen (Kauf: Asks <= Preis, Verkauf: Bids >= Preis)."""
    price = (fnum(a.get("preis")) or 0) / 100
    if a.get("bedingung") == "verkaufen_ab":
        return round(sum(p * s for p, s in st["bids"] if p >= price - 1e-9), 0)
    return round(sum(p * s for p, s in st["asks"] if p <= price + 1e-9), 0)


def check_alerts(state, now):
    """Prueft alle aktiven Alarme. Rueckgabe: Liste (alarm, status-dict, aktueller Wert, ausgeloest)."""
    alerts = load_alerts()
    astate = state.setdefault("alarme", {})
    overview, fired_rows = [], []
    for a in alerts:
        aid = str(a["id"])
        s = astate.setdefault(aid, {})
        if a.get("aktiv", True) is False:
            overview.append((a, s, None, "inaktiv"))
            continue
        if s.get("ausgeloest") and not a.get("wiederholen"):
            overview.append((a, s, s.get("wert"), "ausgelöst"))
            continue
        try:
            st = alert_book(a)
        except Exception as ex:  # ein kaputter Alarm stoppt die anderen nicht
            print(f"Alarm {aid}: Fehler {ex}")
            st = None
        if st is None:
            overview.append((a, s, None, "Markt nicht gefunden"))
            continue
        if not st["offen"]:
            s["beendet"] = stamp(now)
            overview.append((a, s, None, "Markt geschlossen"))
            continue
        met, val = condition_met(a, st)
        s["wert"], s["geprueft"] = val, stamp(now)
        if s.get("ausgeloest") and a.get("wiederholen"):
            if not met:
                s.pop("ausgeloest", None)          # wieder scharf
            overview.append((a, s, val, "wartet" if not met else "ausgelöst"))
            continue
        if not met:
            overview.append((a, s, val, "wartet"))
            continue
        s["ausgeloest"] = stamp(now)
        overview.append((a, s, val, "ausgelöst"))
        fired_rows.append(fire_alert(a, st, now, state))
    if fired_rows:
        orderbook.csv_append(ALERT_LOG, ALERT_FIELDS, fired_rows)
    return overview, bool(fired_rows)


def fire_alert(a, st, now, state):
    rec, m = st["rec"], st["markt"]
    side = "Ja" if str(a.get("seite", "ja")).lower() == "ja" else "Nein"
    usd = usd_at_price(a, st)
    with ThreadPoolExecutor(max_workers=2) as pool:
        exa_f = pool.submit(exa_pair, rec, m)
        ara_f = pool.submit(ara_check, [("alarm", "alarm", rec, m)], state, now)
        _, main, pro = exa_f.result()
        ara_res, ara_open, ara_info = ara_f.result()
    orderbook.csv_append(EXA_FILE, EXA_FIELDS, exa_rows("alarm", rec, m, main, pro, now))
    ara = ara_res.get("alarm")
    fmt = lambda v: "–" if v is None else f"{v:.1f}¢"
    title = rec["event"] + ("" if len(rec["markets"]) == 1 and m["antwort"] in ("Ja", rec["event"])
                            else f" – {m['antwort']}")
    lines = [
        f"🎯 <b>eSports-Preisalarm</b> ({local(now)})",
        f'<a href="{escape(rec["url"])}">{escape(title)}</a> · {rec["plattform"].capitalize()}',
        f"<b>{side}: {COND_TEXT.get(a.get('bedingung'), a.get('bedingung'))} {fnum(a.get('preis')):.0f}¢ erreicht</b>",
        f"   Bid {fmt(st['bid'])} · Ask {fmt(st['ask'])} · Mid {fmt(st['mid'])}",
        f"   💧 Im Buch bis {fnum(a.get('preis')):.0f}¢: ${usd:,.0f}",
    ]
    if a.get("notiz"):
        lines.append(f"   📝 {escape(str(a['notiz']))}")
    lines += ["   " + x for x in exa_lines(main, pro)]
    al = ara_line(ara, "alarm" in ara_open)
    if al:
        lines.append("   " + al)
    lines.append("   ℹ️ Keine Order abgeschickt – manuell entscheiden.")
    nm.send("\n".join(lines) + ara_credit_note(ara_info))
    return {"zeit": stamp(now), "alarm_id": a["id"], "plattform": rec["plattform"], "markt": a.get("markt"),
            "event": rec["event"], "antwort": m["antwort"], "seite": side.lower(), "bedingung": a.get("bedingung"),
            "preis": a.get("preis"), "bid": st["bid"], "ask": st["ask"], "mid": st["mid"], "usd_bis_preis": usd,
            "exa_prozent": (main or {}).get("einschaetzung_prozent", ""),
            "exa_pro_prozent": (pro or {}).get("einschaetzung_prozent", ""),
            "ara_prozent": (ara or {}).get("einschaetzung_prozent", ""), "notiz": a.get("notiz") or ""}


# ---------------------------------------------------------------- Telegram-Texte

def answers_line(rec, n=3):
    mk = sorted([m for m in rec["markets"] if m["mid"] is not None], key=lambda m: -m["mid"])
    if len(mk) == 1:
        return f"Ja {mk[0]['mid']:.0f}%"
    return " · ".join(f"{escape(str(m['antwort'])[:25])} {m['mid']:.0f}%" for m in mk[:n])


def vol_text(rec):
    v = rec["volumen"]
    return nm.money(v) + " Vol" if rec["plattform"] == "polymarket" else f"{v:,.0f} Kontrakte"


def new_block(rec, main, pro, m, ara=None, ara_pending=False):
    icon = "🟣" if rec["plattform"] == "polymarket" else "🟢"
    line = (f'{icon} <a href="{escape(rec["url"])}">{escape(rec["event"])}</a> · {rec["plattform"].capitalize()}\n'
            f"   {vol_text(rec)} · Ende {rec['enddatum'] or '?'} · {len(rec['markets'])} Antworten\n"
            f"   {answers_line(rec)}")
    if m and (main or pro) and len(rec["markets"]) > 1:
        line += f"\n   Geprüft: {escape(str(m['antwort'])[:40])} (Bid {m['bid'] or '–'}¢ / Ask {m['ask'] or '–'}¢)"
    for x in exa_lines(main, pro):
        line += "\n   " + x
    al = ara_line(ara, ara_pending)
    if al:
        line += "\n   " + al
    return line


# ---------------------------------------------------------------- Google Sheet

def sheet_tabs(records, hist, now, overview):
    exa = {}
    for r in read_csv(EXA_FILE):
        key = (r["plattform"], r["markt_id"])
        slot = ("ara" if r.get("modell") == "araistotle"
                else "pro" if r.get("modell") == nm.EXA_MODEL_PRO else "main")
        exa.setdefault(key, {})[slot] = r            # letzte Analyse gewinnt
    alerts_by_market = {}
    for a, s, val, status in overview:
        alerts_by_market.setdefault(str(a.get("markt")), []).append(
            f"{a.get('seite', 'ja')} {COND_TEXT.get(a.get('bedingung'), '')} {a.get('preis')}¢ ({status})")
    first = {(r["plattform"], r["markt_id"]): fnum(r.get("erster_mid")) for r in read_csv(MARKETS_FILE)}
    rows, links = [], []
    for rec in sorted(records, key=lambda r: (r["plattform"], r["event"])):
        for m in sorted(rec["markets"], key=lambda x: -(x["mid"] or 0)):
            d2, d24 = deltas(m, hist, now)
            f0 = first.get((m["plattform"], m["markt_id"]))
            e = exa.get((m["plattform"], m["markt_id"]), {})
            main, pro, ara = e.get("main") or {}, e.get("pro") or {}, e.get("ara") or {}
            rows.append([
                m["plattform"], rec["event"], m["antwort"], m["enddatum"], m["mid"], m["bid"], m["ask"],
                m["spread"], d2, d24, None if f0 is None or m["mid"] is None else round(m["mid"] - f0, 1),
                round(m["volumen"]), fnum(main.get("exa_prozent")), main.get("signal", ""),
                fnum(pro.get("exa_prozent")), pro.get("signal", ""), fnum(ara.get("exa_prozent")),
                ara.get("signal", ""), (main or pro or ara).get("zeit", ""),
                "; ".join(alerts_by_market.get(m["markt_id"], [])), m["markt_id"],
            ])
            links.append(rec["url"])
    props = {
        "title": "eSports-Props",
        "header": ["Plattform", "Event", "Antwort", "Ende", "Mid %", "Bid", "Ask", "Spread", "Δ 2h", "Δ 24h",
                   "Δ seit Erfassung", "Volumen", "Exa %", "Exa Signal", "Exa Pro %", "Pro Signal",
                   "ArAIstotle %", "ArAIstotle Signal", "Check", "Alarme", "Markt-ID / Ticker"],
        "rows": rows, "links": links, "link_col": 1,
        "widths": [10, 45, 24, 10, 7, 6, 6, 7, 7, 7, 9, 10, 7, 13, 8, 13, 9, 13, 15, 30, 22],
        "num_cols": {4: "0.0", 5: "0.0", 6: "0.0", 7: "0.0", 8: "+0.0;-0.0;0", 9: "+0.0;-0.0;0",
                     10: "+0.0;-0.0;0", 11: "#,##0", 12: "0", 14: "0", 16: "0"},
        "posneg_cols": [8, 9, 10],
    }
    arows = []
    for a, s, val, status in overview:
        arows.append([a.get("id"), a.get("plattform"), a.get("markt"), a.get("seite", "ja"),
                      COND_TEXT.get(a.get("bedingung"), a.get("bedingung")), fnum(a.get("preis")), val, status,
                      s.get("ausgeloest", ""), s.get("geprueft", ""), a.get("notiz", "")])
    alarms = {
        "title": "eSports-Alarme",
        "header": ["ID", "Plattform", "Markt", "Seite", "Bedingung", "Preis ¢", "Aktuell ¢", "Status",
                   "Ausgelöst", "Geprüft", "Notiz"],
        "rows": arows, "widths": [22, 10, 30, 6, 10, 8, 9, 18, 16, 16, 40],
        "num_cols": {5: "0.0", 6: "0.0"}, "wrap_cols": [10],
    }
    return [props, alarms]


def write_sheet(tabs):
    if not gsheet.enabled():
        return ""
    try:
        gsheet.write_tables(tabs, keep_position=True)
        return gsheet.sheet_url()
    except Exception as ex:
        print("Google-Sheet-Fehler:", ex)
        return ""


# ---------------------------------------------------------------- Hauptlauf

def collect():
    records = []
    try:
        evs = pm_fetch_events()
        pm = [pm_event_record(e) for e in evs if pm_is_prop(e)]
        records += [r for r in pm if r["markets"]]
        print(f"Polymarket: {len(evs)} offene Esports-Events, davon {len(pm)} Props")
    except Exception as ex:
        print("Polymarket-Fehler:", ex)
    if USE_KALSHI:
        try:
            records += [r for r in (k_event_record(e) for e in k_fetch_events()) if r["markets"]]
        except Exception as ex:
            print("Kalshi-Fehler:", ex)
    return records


def register_markets(records, known, now, herkunft):
    rows = []
    for rec in records:
        for m in rec["markets"]:
            k = f"{m['plattform']}:{m['markt_id']}"
            if k in known:
                continue
            known.add(k)
            rows.append({"erfasst_am": stamp(now), "plattform": m["plattform"], "markt_id": m["markt_id"],
                         "event_id": rec["event_id"], "event": rec["event"], "antwort": m["antwort"],
                         "enddatum": m["enddatum"], "url": rec["url"], "erster_mid": m["mid"],
                         "erster_bid": m["bid"], "erster_ask": m["ask"], "volumen_erfassung": m["volumen"],
                         "herkunft": herkunft})
    if rows:
        orderbook.csv_append(MARKETS_FILE, MARKET_FIELDS, rows)
    return rows


def snapshot(records, now):
    rows = [{"zeit": stamp(now), "plattform": m["plattform"], "markt_id": m["markt_id"], "ja_bid": m["bid"],
             "ja_ask": m["ask"], "ja_mid": m["mid"], "spread_ct": m["spread"], "letzter": m["letzter"],
             "volumen": m["volumen"]}
            for rec in records for m in rec["markets"]]
    orderbook.csv_append(price_file(now), PRICE_FIELDS, rows)
    return len(rows)


def movers(records, hist, state, now):
    """Starke Bewegungen seit der letzten Meldung desselben Markts."""
    marks = state.setdefault("bewegungen", {})
    out = []
    for rec in records:
        for m in rec["markets"]:
            if m["mid"] is None or m["spread"] is None or m["spread"] > MOVE_MAX_SPREAD:
                continue
            d2, d24 = deltas(m, hist, now)
            hit = (d2 is not None and abs(d2) >= MOVE_2H) or (d24 is not None and abs(d24) >= MOVE_24H)
            if not hit:
                continue
            k = f"{m['plattform']}:{m['markt_id']}"
            last = marks.get(k)
            if last and abs(m["mid"] - float(last["mid"])) < MOVE_2H:
                continue                              # schon gemeldet, seitdem kaum weiter bewegt
            marks[k] = {"mid": m["mid"], "zeit": stamp(now)}
            out.append((rec, m, d2, d24))
    out.sort(key=lambda x: -max(abs(x[2] or 0), abs(x[3] or 0)))
    # alte Markierungen (> 14 Tage) aufraeumen
    cutoff = now - timedelta(days=14)
    for k in [k for k, v in marks.items() if kalshi.parse_utc(v["zeit"]) < cutoff]:
        marks.pop(k)
    return out


def run_full(state, now):
    records = collect()
    if not records:
        print("Keine Props gefunden – API-Problem?")
        return
    seen = state.setdefault("seen", {})
    first_run = not state.get("initialized")
    known = {f"{r['plattform']}:{r['markt_id']}" for r in read_csv(MARKETS_FILE)}
    hist = load_history(now)

    fresh = [r for r in records if r["key"] not in seen]
    for r in fresh:
        seen[r["key"]] = stamp(now)
    register_markets(records, known, now, "bestand" if first_run else "neu")
    n = snapshot(records, now)
    hist = load_history(now)
    print(f"{len(records)} Props-Events, {n} Märkte gespeichert, {len(fresh)} neue Events")

    # ArAIstotle-Nachtraege aus dem letzten Lauf
    if not first_run:
        try:
            ara_fill_pending(records, state, now)
        except Exception as ex:
            print("ArAIstotle-Nachtrag fehlgeschlagen:", ex)

    # Neue Events: Exa (Rest wartet auf den naechsten Lauf)
    pending = state.setdefault("exa_offen", [])
    new_items, new_late, ara_pairs = [], [], []
    if first_run:
        state["initialized"] = True
        pm_n = sum(1 for r in records if r["plattform"] == "polymarket")
        top = sorted(records, key=lambda r: -r["volumen"])[:15]
        msg = (f"🎮 <b>eSports-Props-Tracker gestartet</b> ({local(now)})\n"
               f"{len(records)} offene Props-Events werden ab jetzt alle 2 h getrackt "
               f"(Polymarket {pm_n}, Kalshi {len(records) - pm_n}).\n"
               "Neue Events kommen ab dem nächsten Lauf mit Exa- und Exa-Pro-Analyse.\n\n"
               + "\n".join(f'• <a href="{escape(r["url"])}">{escape(r["event"][:70])}</a> · {vol_text(r)}'
                           for r in top))
        nm.send(msg)
    else:
        by_key = {r["key"]: r for r in records}
        new_keys = [r["key"] for r in fresh if r["volumen"] >= MIN_VOLUME]
        pending[:] = [k for k in pending if k in by_key and k not in new_keys]
        queue = new_keys + pending
        todo, rest = queue[:EXA_MAX_NEW], queue[EXA_MAX_NEW:]
        state["exa_offen"] = rest
        exa_out = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda k: exa_pair(by_key[k]), todo))
        for k, (m, main, pro) in zip(todo, results):
            rec = by_key[k]
            exa_out += exa_rows("neu", rec, m, main, pro, now)
            if m is None and rec["markets"]:
                m = max(rec["markets"], key=lambda x: x["mid"] or 0)
            ara_pairs.append((f"neu|{k}", "neu", rec, m))   # ArAIstotle auf dieselbe Antwort wie Exa
            if k in new_keys:
                new_items.append((k, rec, main, pro, m))
        new_late = new_keys[EXA_MAX_NEW:]
        orderbook.csv_append(EXA_FILE, EXA_FIELDS, exa_out)

    # Preisentwicklung: Exa fuer die staerksten Bewegungen
    move_items = []
    if not first_run:
        mv = movers(records, hist, state, now)
        exa_out = []
        for i, (rec, m, d2, d24) in enumerate(mv[:15]):
            main = pro = None
            if i < EXA_MAX_MOVES:
                _, main, pro = exa_pair(rec, m)
                exa_out += exa_rows("bewegung", rec, m, main, pro, now)
                ara_pairs.append((f"bew|{m['plattform']}:{m['markt_id']}", "bewegung", rec, m))
            move_items.append((rec, m, d2, d24, main, pro))
        orderbook.csv_append(EXA_FILE, EXA_FIELDS, exa_out)

    # ArAIstotle fuer neue Events + Bewegungen in einem Durchgang (wartet bis PROPS_ARA_WAIT)
    ara_res, ara_open, ara_info = {}, {}, {}
    if ara_pairs:
        try:
            ara_res, ara_open, ara_info = ara_check(ara_pairs, state, now)
        except Exception as ex:
            print("ArAIstotle-Fehler:", ex)
    note = ara_credit_note(ara_info)

    # Telegram: neue Events
    if not first_run:
        blocks = [new_block(rec, main, pro, m, ara_res.get(f"neu|{k}"), f"neu|{k}" in ara_open)
                  for k, rec, main, pro, m in new_items]
        by_key = {r["key"]: r for r in records}
        for k in new_late:
            blocks.append(new_block(by_key[k], None, None, None) + "\n   ⏳ Exa-Analyse folgt im nächsten Lauf")
        if blocks:
            nm.send_blocks(f"🎮 <b>Neue eSports-Props</b> ({local(now)})" + note, blocks)
            note = ""

    # Telegram: starke Bewegungen
    if move_items:
        mblocks = []
        for rec, m, d2, d24, main, pro in move_items:
            parts = []
            if d2 is not None:
                parts.append(f"2h {d2:+.0f} PP")
            if d24 is not None:
                parts.append(f"24h {d24:+.0f} PP")
            arrow = "📈" if (d2 or d24 or 0) > 0 else "📉"
            title = rec["event"] if len(rec["markets"]) == 1 else f"{rec['event']} – {m['antwort']}"
            b = (f'{arrow} <a href="{escape(rec["url"])}">{escape(title[:90])}</a> · {rec["plattform"].capitalize()}\n'
                 f"   Mid {m['mid']:.0f}% ({' · '.join(parts)}) · Bid {m['bid']}¢ / Ask {m['ask']}¢")
            for x in exa_lines(main, pro):
                b += "\n   " + x
            key = f"bew|{m['plattform']}:{m['markt_id']}"
            al = ara_line(ara_res.get(key), key in ara_open)
            if al:
                b += "\n   " + al
            mblocks.append(b)
        nm.send_blocks(f"📊 <b>eSports-Props: starke Bewegung</b> ({local(now)})" + note, mblocks)

    overview, _ = check_alerts(state, now)
    url = write_sheet(sheet_tabs(records, hist, now, overview))
    if url:
        print("Sheet aktualisiert:", url)


def run_alerts(state, now):
    overview, fired = check_alerts(state, now)
    print(f"{len(overview)} Alarme geprüft, ausgelöst: {fired}")


def main():
    if os.environ.get("GITHUB_ACTIONS") and (not nm.TOKEN or not nm.CHAT_ID):
        raise SystemExit("TELEGRAM_BOT_TOKEN oder TELEGRAM_CHAT_ID fehlt – Secrets prüfen.")
    os.makedirs(DIR, exist_ok=True)
    now = now_utc()
    state = load_state()
    mode = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ("voll", "alarme") else MODE
    try:
        if mode.startswith("alarm"):
            run_alerts(state, now)
        else:
            run_full(state, now)
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
