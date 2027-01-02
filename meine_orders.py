"""
Meldungen zu den eigenen, echten Polymarket-Orders (nur lesen, es wird nichts gehandelt).

  1. Order gekauft oder verkauft (auch teilweise)
  2. ORDER_STUNDEN (48) nach einem Signal kein Kauf in diesem Markt: Erinnerung, die Order zu loeschen
  3. Gehaltene Position: bestes Gebot hat den Verkaufspreis des Tools erreicht (nicht im Endspurt,
     dort wird bis zum Ende gehalten)

Offene, nicht ausgefuehrte Orders sind bei Polymarket nicht oeffentlich. Meldung 2 geht deshalb von den
Signalen in data/paper_trades.csv aus und fragt nur, ob es seither einen Kauf gab.

DATENSCHUTZ: Dieses Repo und seine Protokolle sind oeffentlich. Adresse, Trades und Positionen duerfen
weder ausgegeben noch in Dateien geschrieben werden, auch nicht in Fehlermeldungen. Der Zustand enthaelt
nur Pruefsummen (HMAC mit dem Bot-Token).

Benoetigt die GitHub-Secrets POLYMARKET_ADRESSE, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
Start: python meine_orders.py (Workflow "Meine Orders")
"""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html import escape

import requests

import exa_tracker as et
import orderbook
import paper

DATA = "https://data-api.polymarket.com/v2"
ADRESSE = os.environ.get("POLYMARKET_ADRESSE", "").strip()
STATE_FILE = os.path.join(".state", "meine_orders.json")
LAUFZEIT = et.env_float("ORDERS_LAUFZEIT_MIN", 0) * 60     # 0 = einmal pruefen
PAUSE = et.env_float("ORDERS_PAUSE_MIN", 10) * 60
RUECKBLICK = timedelta(days=8)       # so weit zurueck werden Kaeufe und Verkaeufe gelesen
ZU_ALT = timedelta(days=5)           # aeltere Erinnerungen werden nicht nachgeholt
ERSTER_LAUF = timedelta(hours=24)    # beim ersten Lauf nur so weit zurueck melden
KOPF = "👤 <b>Deine echten Orders</b>"


class Fehler(Exception):
    """Abruf fehlgeschlagen. Der Text enthaelt nie Adresse oder Antwortinhalt."""


# ---------------------------------------------------------------- Abrufe

def data_api(pfad, **params):
    """Alle Seiten eines Endpunkts fuer die eigene Adresse."""
    params.update(user=ADRESSE)
    rows = []
    for _ in range(20):
        d = None
        for i in range(4):
            try:
                r = requests.get(f"{DATA}/{pfad}", params=params, timeout=30)
                if r.status_code == 200:
                    d = r.json()
                    break
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise Fehler(f"{pfad}: HTTP {r.status_code}")
            except (requests.RequestException, ValueError):
                pass
            time.sleep(2 * (i + 1))
        if not isinstance(d, dict) or not isinstance(d.get("data"), list):
            raise Fehler(f"{pfad}: keine gueltige Antwort")
        rows += d["data"]
        cursor = (d.get("pagination") or {}).get("next_cursor")
        if not cursor:
            return rows
        params["cursor"] = cursor
    raise Fehler(f"{pfad}: zu viele Seiten")


def signale():
    """Neuester Stand von paper_trades.csv; der Lauf dauert Stunden, die Datei aendert sich dabei."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo:
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{repo}/main/data/paper_trades.csv", timeout=30)
            if r.status_code == 200:
                return list(csv.DictReader(io.StringIO(r.content.decode("utf-8"), newline="")))
        except requests.RequestException:
            pass
    return paper.load()


def senden(text):
    """True, wenn Telegram die Nachricht angenommen hat. Gibt den Inhalt nie aus."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{et.TOKEN}/sendMessage",
                          data={"chat_id": et.CHAT_ID, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=30)
        if r.status_code == 200:
            return True
        print("Telegram-Fehler: HTTP", r.status_code)
    except requests.RequestException:
        print("Telegram nicht erreichbar")
    return False


# ---------------------------------------------------------------- Zustand

def marke(text):
    return hmac.new(et.TOKEN.encode(), f"{ADRESSE.lower()}|{text}".encode(), hashlib.sha256).hexdigest()


def lade_zustand():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def speichere_zustand(z):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(z, f)


# ---------------------------------------------------------------- Meldungen
# Jede Funktion liefert [(marken, text)]; text "" heisst: nur als erledigt merken.

def link(slug, titel):
    return f'<a href="https://polymarket.com/event/{escape(slug or "")}">{escape((titel or "Markt")[:110])}</a>'


def seite_von(outcome):
    return {"yes": "Ja", "no": "Nein"}.get(str(outcome or "").lower(), str(outcome or ""))


def ausfuehrungen(trades, bekannt, ab):
    """Neue Kaeufe und Verkaeufe, je Markt, Seite und Richtung zusammengefasst."""
    gruppen, alt, zaehler = {}, [], {}
    for t in trades:
        k = "|".join(str(t.get(f)) for f in ("transaction_hash", "token_id", "side", "size", "price"))
        zaehler[k] = zaehler.get(k, 0) + 1           # gleiche Teilausfuehrungen in einer Transaktion
        m = marke(f"trade|{k}|{zaehler[k]}")
        if m in bekannt:
            continue
        if t["timestamp"] < ab.timestamp():
            alt.append(m)
        else:
            gruppen.setdefault((t["token_id"], t["side"]), []).append((m, t))
    out = [(alt, "")] if alt else []
    for (_, side), ts in gruppen.items():
        t = ts[0][1]
        anteile = sum(float(x["size"]) for _, x in ts)
        if anteile <= 0:
            continue
        cent = 100 * sum(float(x["size"]) * float(x["price"]) for _, x in ts) / anteile
        zeit = datetime.fromtimestamp(max(x["timestamp"] for _, x in ts), et.TZ)
        kauf = side == "BUY"
        text = (f"{'🛒 <b>Gekauft</b>' if kauf else '💰 <b>Verkauft</b>'}: {link(t.get('event_slug'), t.get('title'))}\n"
                f"{escape(seite_von(t.get('outcome')))} · {anteile:.1f} Anteile zu {paper.c(round(cent, 1))} ¢ "
                f"= {anteile * cent / 100:.2f} $ · {zeit:%d.%m. %H:%M}\n"
                "<i>War deine Order größer, ist der Rest noch offen.</i>")
        out.append(([m for m, _ in ts], text))
    return out


def token_ids(m):
    try:
        ids = json.loads(m.get("clobTokenIds") or "[]")
    except (ValueError, TypeError):
        ids = []
    return ids if len(ids) == 2 else None


def token_von(row, m):
    ids = token_ids(m) if m else None
    return ids[0 if row["seite"] == "ja" else 1] if ids else None


def erinnerungen(rows, trades, bekannt, now, ab):
    """Signale, deren Frist um ist, ohne Kauf seit dem Signal. Je Markt und Seite eine Zeile."""
    faellig, out = [], []
    for r in rows:
        start, m = paper.zeit(r["erstellt"]), marke(f"frist|{r['id']}")
        if not start or m in bekannt:
            continue
        frist = start + timedelta(hours=paper.ORDER_STUNDEN)
        if frist > now:
            continue
        if frist < ab or now - frist > ZU_ALT:
            out.append(([m], ""))
        else:
            faellig.append((m, r, start))
    if not faellig:
        return out
    maerkte = et.fetch_markets({r["market_id"] for _, r, _ in faellig})
    gruppen = {}
    for m, r, start in faellig:
        markt = maerkte.get(r["market_id"])
        token = token_von(r, markt)
        if not token:
            continue                                  # Abruf fehlgeschlagen, naechstes Mal erneut
        gekauft = any(t["token_id"] == token and t["side"] == "BUY" and t["timestamp"] >= start.timestamp()
                      for t in trades)
        if gekauft or markt.get("closed"):
            out.append(([m], ""))
        else:
            gruppen.setdefault((r["market_id"], r["seite"]), []).append((m, r))
    for (_, seite), ms in gruppen.items():
        r = ms[0][1]
        preise = ", ".join(f"{x['tool']} {paper.c(paper.num(x['hoechstpreis']))} ¢" for _, x in ms)
        out.append(([m for m, _ in ms],
                    f"⏰ <b>{paper.ORDER_STUNDEN:.0f} Stunden um, kein Kauf</b>: {link(r['event_slug'], r['frage'])}\n"
                    f"{paper.seite_text(seite)} · Limit {escape(preise)}\n"
                    "<i>Falls du hier eine Order gesetzt hast: jetzt löschen.</i>"))
    return out


def ziele(rows, positionen, bekannt, maerkte):
    """Gehaltene Positionen, deren bestes Gebot den Verkaufspreis eines Tools erreicht hat."""
    gehalten = {p["token_id"]: p for p in positionen if float(p.get("current_size") or 0) >= 1}
    offen = [(marke(f"ziel|{r['id']}"), r) for r in rows if r["quelle"] == paper.NEU and paper.num(r["ziel"])]
    offen = [(m, r) for m, r in offen if m not in bekannt]
    if not gehalten or not offen:
        return []
    fehlt = {r["market_id"] for _, r in offen} - maerkte.keys()
    if fehlt:                                         # Token-Nummern aendern sich nie, je Lauf einmal laden
        maerkte.update(et.fetch_markets(fehlt))
    je_token = {}
    for m, r in offen:
        token = token_von(r, maerkte.get(r["market_id"]))
        if token in gehalten:
            je_token.setdefault(token, []).append((m, r))
    out = []
    for token, ms in je_token.items():
        buch = orderbook.get_book(token)
        if not buch or not buch[0]:
            continue
        gebot = buch[0][0][0] * 100
        da = [(m, r) for m, r in ms if gebot >= paper.num(r["ziel"]) - 1e-6]
        if not da:
            continue
        p, r = gehalten[token], da[0][1]
        preise = ", ".join(f"{x['tool']} {paper.c(paper.num(x['ziel']))} ¢" for _, x in da)
        kauf = paper.num(p.get("avg_price"))
        out.append(([m for m, _ in da],
                    f"🎯 <b>Verkaufspreis erreicht</b>: {link(r['event_slug'], r['frage'])}\n"
                    f"{paper.seite_text(r['seite'])} · Ziel {escape(preise)} · bestes Gebot jetzt "
                    f"{paper.c(round(gebot, 1))} ¢\n"
                    f"Du hältst {float(p['current_size']):.1f} Anteile"
                    + (f", gekauft zu {paper.c(round(kauf * 100, 1))} ¢" if kauf else "")))
    return out


# ---------------------------------------------------------------- Ablauf

def pruefen(zustand, maerkte, now):
    erster = zustand is None
    zustand = zustand or {"bekannt": {}}
    bekannt = zustand["bekannt"]
    ab = now - (ERSTER_LAUF if erster else RUECKBLICK)
    trades = data_api("activity", type="TRADE", limit=1000, start=int((now - RUECKBLICK).timestamp()))
    positionen = data_api("positions", status="OPEN", limit=100)
    rows = signale()
    if erster and not senden(f"{KOPF}\n\n✅ Die Meldungen sind aktiv. Offene Positionen gefunden: {len(positionen)}"):
        return None
    meldungen = (ausfuehrungen(trades, bekannt, ab) + erinnerungen(rows, trades, bekannt, now, ab)
                 + ziele(rows, positionen, bekannt, maerkte))
    heute = now.strftime("%Y-%m-%d")

    def merken(marken):
        bekannt.update((m, heute) for m in marken)

    text, offen = KOPF, []
    for marken, zeile in meldungen:
        if not zeile:
            merken(marken)
            continue
        if offen and len(text) + len(zeile) > 3800:
            if senden(text):
                merken(offen)
            text, offen = KOPF, []
        text += "\n\n" + zeile
        offen += marken
    if offen and senden(text):
        merken(offen)
    return zustand


def main():
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", ADRESSE):
        print("Secret POLYMARKET_ADRESSE fehlt oder ist keine gültige Adresse – nichts zu tun")
        return
    if not et.TOKEN or not et.CHAT_ID:
        print("Telegram-Zugang fehlt – nichts zu tun")
        return
    ende, maerkte, zustand = time.monotonic() + LAUFZEIT, {}, lade_zustand()
    while True:
        try:
            zustand = pruefen(zustand, maerkte, datetime.now(timezone.utc))
            if zustand:
                speichere_zustand(zustand)
            print("Prüfung fertig", flush=True)
        except Fehler as ex:
            print("Prüfung übersprungen:", ex, flush=True)
        except Exception as ex:                       # kein Traceback: er koennte private Daten enthalten
            print("Prüfung fehlgeschlagen:", type(ex).__name__, flush=True)
        if time.monotonic() + PAUSE > ende:
            return
        time.sleep(PAUSE)


if __name__ == "__main__":
    main()
