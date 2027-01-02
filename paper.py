"""
Handelsregel + Paper-Trades (ab 02.01.2027, keine echten Orders).

Fuer jede Einschaetzung von ArAIstotle, Exa und Exa Pro - je Tool getrennt:
  1. Seite: Ja, wenn das Tool ueber dem Marktpreis liegt, sonst Nein.
  2. Hoechstpreis = Schaetzung des Tools fuer diese Seite minus Abstand
     (ArAIstotle 5 ¢, Exa und Exa Pro 10 ¢). Sofort eine Limit-Order zu diesem Preis;
     ist das Orderbuch schon billiger, wird zum besseren Preis gekauft.
  3. Nach PAPER_ORDER_STUNDEN (48) nicht gekauft: Order loeschen.
  4. Neue Maerkte: Limit-Verkauf zur Schaetzung des Tools, die ganze Zeit aktiv.
     Ab Tag PAPER_STOP_TAGE (14) nach dem Kauf zusaetzlich ein Stop-Loss: PAPER_STOP_PUNKTE (15)
     unter dem dann aktuellen Preis, unter 30 ¢ die Haelfte des Preises. Kein Zwangsverkauf.
  5. Endspurt: gleicher Einstieg, dann bis zur Aufloesung halten.

Taker-Gebuehr (Schaetzung wie in endgame_sim.py) zaehlt bei Sofortkauf und Stop-Loss; wartende
Limit-Orders sind gebuehrenfrei.
Einsatz PAPER_EINSATZ (10 $) je Signal. Geprueft wird bei jedem Lauf gegen das echte Orderbuch und
gegen jeden echten Trade seit dem letzten Lauf. Eine wartende Order gilt als ausgefuehrt, wenn genug
Anteile zu einem BESSEREN Preis als dem Limit gehandelt wurden (Kauf: darunter, Verkauf: darueber) -
dann waere unsere Order vorher dran gewesen. Trades genau zum Limit zaehlen nicht als Kauf, weil andere
Orders zuerst dran gewesen sein koennten; "beruehrt" haelt fest, wann das Limit zum ersten Mal erreicht war.

Preisverlauf: data/signal_verlauf_JJJJ-MM.csv, je Markt mit Signal eine Zeile pro Stunde (Ja-Seite):
ja_prozent = Preis, ja_tief / ja_hoch = niedrigster / hoechster echter Trade, anteile, trades.
Damit laesst sich jede Limit-Order nachrechnen: Ja-Order erreicht, wenn ja_tief <= Limit,
Nein-Order, wenn ja_hoch >= 100 - Limit. Laeuft mindestens VERLAUF_TAGE und solange ein Trade offen ist.

Datei: data/paper_trades.csv (eine Zeile je Tool und Markt) · Google Sheet: Blatt "Paper-Trades"
Start: python paper.py (Schritt im Workflow "Neue Maerkte")
"""
import csv
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape

import exa_tracker as et
import gsheet
import orderbook
import themen

FILE = os.path.join("data", "paper_trades.csv")
EINSATZ = et.env_float("PAPER_EINSATZ", 10)
ORDER_STUNDEN = et.env_float("PAPER_ORDER_STUNDEN", 48)
STOP_TAGE = et.env_float("PAPER_STOP_TAGE", 14)
STOP_PUNKTE = et.env_float("PAPER_STOP_PUNKTE", 15)
STOP_HALB_UNTER = et.env_float("PAPER_STOP_HALB_UNTER", 30)
ABSTAND = {"ArAIstotle": et.env_float("PAPER_ABSTAND_ARA", 5),
           "Exa": et.env_float("PAPER_ABSTAND_EXA", 10),
           "Exa Pro": et.env_float("PAPER_ABSTAND_EXA", 10)}
ICON = {"ArAIstotle": "🧠", "Exa": "🔎", "Exa Pro": "🔬"}
NEU, ENDSPURT = "neu", "endspurt"

FIELDS = ["id", "erstellt", "quelle", "tool", "market_id", "frage", "event_slug", "enddatum", "seite",
          "schaetzung", "markt", "hoechstpreis", "ziel", "status", "kauf_zeit", "kaufpreis", "anteile",
          "einsatz", "gebuehr", "stop", "stop_zeit", "verkauf_zeit", "verkaufspreis", "gewinn", "preis_jetzt",
          "geprueft", "beruehrt", "menge", "trades_bis"]
OFFEN, GEKAUFT = "order offen", "gekauft"
VERLAUF_TAGE = et.env_float("PAPER_VERLAUF_TAGE", 14)
VERLAUF_FIELDS = ["stunde", "market_id", "ja_prozent", "ja_tief", "ja_hoch", "anteile", "trades"]
PUFFER = 300                                 # Sekunden, bis neue Trades sicher in der Schnittstelle stehen
STATUS_ENDE = {"nicht gekauft", "ziel erreicht", "stop-loss", "aufgelöst"}


def num(v):
    return et.num(v)


def load():
    return [{k: r.get(k) or "" for k in FIELDS} for r in et.read_csv(FILE)]   # aeltere Dateien: neue Spalten leer


def save(rows):
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, FILE)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def zeit(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------- Regel

def tick_of(m):
    """Preisraster des Markts in Cent (meist 1 oder 0,1)."""
    t = num(m.get("orderPriceMinTickSize"))
    return t * 100 if t else 1.0


def abrunden(preis, tick):
    return round(math.floor(preis / tick + 1e-6) * tick, 2)


def regel(tool, prob, markt, tick=1.0):
    """{'seite', 'schaetzung', 'hoechstpreis'} oder None. prob und markt: Ja-Prozent."""
    if prob is None or markt is None or abs(prob - markt) < 1e-9:
        return None
    seite = "ja" if prob > markt else "nein"
    fair = prob if seite == "ja" else 100 - prob
    limit = abrunden(fair - ABSTAND[tool], tick)
    if limit < tick:
        return None
    return {"seite": seite, "schaetzung": round(fair, 1), "hoechstpreis": limit}


def side_book(books, seite):
    """(bids, asks) der Seite in Cent."""
    if not books:
        return [], []
    bids, asks = books[0] if seite == "ja" else books[1]
    return [(p * 100, s) for p, s in bids], [(p * 100, s) for p, s in asks]


def kauf_sofort(asks, limit, usd):
    """Durchschnittspreis, wenn `usd` $ bis zum Limit gefuellt werden, sonst None."""
    spent = shares = 0.0
    for p, s in asks:
        if p > limit + 1e-9 or p <= 0:
            break
        take = min(p / 100 * s, usd - spent)
        spent += take
        shares += take / (p / 100)
        if spent >= usd - 1e-9:
            return round(100 * spent / shares, 2)
    return None


def verkauf(bids, anteile, ab=0.0):
    """Durchschnittspreis fuer den Verkauf aller Anteile an Gebote >= ab, sonst None."""
    rest, erloes = anteile, 0.0
    for p, s in bids:
        if p < ab - 1e-9:
            break
        take = min(s, rest)
        erloes += take * p
        rest -= take
        if rest <= 1e-9:
            return round(erloes / anteile, 2)
    return None


def stop_preis(preis):
    return round(preis / 2 if preis < STOP_HALB_UNTER else preis - STOP_PUNKTE, 1)


def ja_preis(m):
    p = et.yes_price(m) if m else None
    return None if p is None else p * 100


def frage_von(m, event=None):
    q = m.get("question") or (event or {}).get("title") or ""
    name = m.get("groupItemTitle")
    if name and name.lower() not in q.lower():
        q = f"{(event or {}).get('title') or q} – {name}"
    return q


def seite_text(seite):
    return "Ja" if seite == "ja" else "Nein"


def c(v):
    return f"{v:.1f}".rstrip("0").rstrip(".") if v % 1 else f"{v:.0f}"


def markt_meldung(slug, titel, markt, probs, offen=()):
    """Telegram-Block je Markt, bewusst kurz: Link, Marktpreis, je Tool Prozent und Abstand zum Markt (Ja-Seite)."""
    line = (f'<a href="https://polymarket.com/event/{escape(slug or "")}">{escape(titel[:120])}</a>\n'
            f"Markt: <b>{markt:.0f} %</b>")
    for tool, p in probs.items():
        if p is None:
            line += f"\n{tool}: " + ("läuft noch" if tool in offen else "unklar")
        else:
            d = round(p) - round(markt)
            line += f"\n{tool}: <b>{p:.0f} %</b> ({'±0' if d == 0 else f'{d:+d}'})"
    return line


# Zelle fuer die HTML-Tabellen (neue Maerkte und Endspurt)

def tool_zelle(prob, markt, trade=None, offen=False):
    """Je Tool: Ja-Prozent, Abstand zum Marktpreis, darunter Limit-Preis und Verkaufspreis. Keine Begruendung."""
    if prob is None:
        return f'<td data-v="-999">{"läuft noch" if offen else "–"}</td>'
    d = round(prob) - round(markt)
    farbe = "plus" if d > 0 else "minus" if d < 0 else ""
    zelle = (f'<td data-v="{d}"><b class="p">{prob:.0f} %</b> '
             f'<span class="{farbe}">({"±0" if d == 0 else f"{d:+d}"})</span>')
    if trade:
        zelle += f'<br><small>{seite_text(trade["seite"])} bis {c(num(trade["hoechstpreis"]))} ¢'
        if num(trade["ziel"]) is not None:
            zelle += f', Verkauf {c(num(trade["ziel"]))} ¢'
        zelle += "</small>"
    return zelle + "</td>"


TABELLEN_CSS = (".p{font-size:17px} .plus{color:#0a7a3d} .minus{color:#c22} "
                "small{color:#555;white-space:nowrap} td{white-space:nowrap} td:first-child{white-space:normal;min-width:180px}")


def signale(eintraege, now):
    """Legt Paper-Trades an. eintraege: Liste (quelle, markt, event, {tool: Ja-% oder None}).
    now: Zeitpunkt NACH der Analyse, vorher haette es die Order nicht geben koennen.
    Je Quelle, Tool und Markt nur einmal. Rueckgabe: {(market_id, tool): trade}."""
    rows = load()
    ids = {r["id"] for r in rows}
    todo = [x for x in eintraege if any(v is not None for v in x[3].values())]
    with ThreadPoolExecutor(max_workers=6) as pool:
        books = list(pool.map(lambda x: orderbook.books_of(x[1]), todo))
    neu = {}
    for (quelle, m, ev, probs), b in zip(todo, books):
        mid, markt = str(m.get("id")), ja_preis(m)
        for tool, prob in probs.items():
            key = f"{quelle}|{tool}|{mid}"
            r = regel(tool, prob, markt, tick_of(m))
            if key in ids or not r:
                continue
            ids.add(key)
            t = {k: "" for k in FIELDS}
            t.update({"id": key, "erstellt": iso(now), "quelle": quelle, "tool": tool, "market_id": mid,
                      "frage": frage_von(m, ev), "event_slug": (ev or {}).get("slug") or m.get("slug") or "",
                      "enddatum": (m.get("endDate") or (ev or {}).get("endDate") or "")[:16],
                      "seite": r["seite"], "schaetzung": r["schaetzung"],
                      "markt": round(markt if r["seite"] == "ja" else 100 - markt, 1),
                      "hoechstpreis": r["hoechstpreis"],
                      "ziel": "" if quelle == ENDSPURT else r["schaetzung"], "status": OFFEN})
            _, asks = side_book(b, r["seite"])
            preis = kauf_sofort(asks, r["hoechstpreis"], EINSATZ)
            if preis is not None:
                kaufen(t, preis, now, m)
            rows.append(t)
            neu[(mid, tool)] = t
    if neu:
        save(rows)
    print(f"Paper-Trades: {len(neu)} neue Signale, {sum(t['status'] == GEKAUFT for t in neu.values())} sofort gekauft")
    return neu


# ---------------------------------------------------------------- Verlauf

def taker_gebuehr(m, anteile, preis):
    """Geschaetzte Gebuehr in $: Anteile x Rate x p x (1 - p)."""
    import endgame_sim                            # spaet importieren (endgame_sim -> endgame -> paper)
    p = preis / 100
    return round(anteile * endgame_sim.fee_rate(m, themen.slugs(m)) * p * (1 - p), 4)


def kaufen(t, preis, now, taker_markt=None):
    anteile = EINSATZ / (preis / 100)
    t.update({"gebuehr": taker_gebuehr(taker_markt, anteile, preis) if taker_markt else 0,"status": GEKAUFT, "kauf_zeit": iso(now), "kaufpreis": preis, "einsatz": EINSATZ,
              "anteile": round(anteile, 4)})


def beenden(t, status, preis, now, taker_markt=None):
    if taker_markt:
        t["gebuehr"] = round((num(t["gebuehr"]) or 0) + taker_gebuehr(taker_markt, num(t["anteile"]), preis), 4)
    t.update({"status": status, "verkauf_zeit": iso(now), "verkaufspreis": round(preis, 2),
              "gewinn": round(num(t["anteile"]) * preis / 100 - num(t["einsatz"])
                                - (num(t["gebuehr"]) or 0), 2)})


def endwert(m, seite):
    """Auszahlung je Anteil in Cent nach der Aufloesung, None solange offen."""
    if not m or not m.get("closed"):
        return None
    o = et.outcome_of(m)
    p = ja_preis(m)
    if o is not None:
        v = o * 100
    elif str(m.get("umaResolutionStatus") or "").lower() == "resolved" and p is not None:
        v = p                                     # z. B. 50/50
    else:
        return None
    return v if seite == "ja" else 100 - v


def bis_trade(t, trades, ab, bis, treffer, bedarf):
    """Zaehlt Trades im Zeitraum (ab, bis], die `treffer` erfuellen, in t["menge"] weiter.
    Rueckgabe: Zeitpunkt, an dem `bedarf` Anteile erreicht sind, sonst None."""
    menge = num(t["menge"]) or 0.0
    for zeitpunkt, ja, anteile in trades:
        preis = ja if t["seite"] == "ja" else 100 - ja
        if ab < zeitpunkt <= bis and treffer(preis):
            menge += anteile
            if menge >= bedarf - 1e-6:
                t["menge"] = ""
                return datetime.fromtimestamp(zeitpunkt, timezone.utc)
    t["menge"] = round(menge, 2) if menge else ""
    return None


def trades_pruefen(t, trades, now):
    """Echte Trades seit der letzten Pruefung auswerten. Rueckgabe: Liste der Ereignisse."""
    ereignisse = []
    bis = now.timestamp() - PUFFER
    ab = (zeit(t["trades_bis"]) or zeit(t["erstellt"])).timestamp()
    if t["status"] == OFFEN:
        limit = num(t["hoechstpreis"])
        ende = min(bis, (zeit(t["erstellt"]) + timedelta(hours=ORDER_STUNDEN)).timestamp())
        if not t["beruehrt"]:
            for zeitpunkt, ja, _ in trades:
                if ab < zeitpunkt <= ende and (ja if t["seite"] == "ja" else 100 - ja) <= limit + 1e-6:
                    t["beruehrt"] = iso(datetime.fromtimestamp(zeitpunkt, timezone.utc))
                    break
        wann = bis_trade(t, trades, ab, ende, lambda p: p < limit - 1e-6, EINSATZ / (limit / 100))
        if wann:
            kaufen(t, limit, wann)
            ereignisse.append(f"🛒 gekauft für {c(limit)} ¢ ({wann:%d.%m. %H:%M} UTC)")
    if t["status"] == GEKAUFT and t["quelle"] == NEU:
        ziel = num(t["ziel"])
        wann = bis_trade(t, trades, max(ab, zeit(t["kauf_zeit"]).timestamp()), bis,
                         lambda p: p > ziel + 1e-6, num(t["anteile"]))
        if wann:
            beenden(t, "ziel erreicht", ziel, wann)
            ereignisse.append(f"🎯 Ziel {c(ziel)} ¢ erreicht, {num(t['gewinn']):+.2f} $")
    t["trades_bis"] = iso(datetime.fromtimestamp(bis, timezone.utc))
    return ereignisse


def verlauf_dateien(now):
    vor = now.replace(day=1) - timedelta(days=1)
    return [os.path.join("data", f"signal_verlauf_{d:%Y-%m}.csv") for d in (vor, now)]


def verlauf_stand(now):
    """{market_id: letzte gespeicherte Stunde (unix)}"""
    stand = {}
    for f in verlauf_dateien(now):
        for x in et.read_csv(f):
            h = zeit(x["stunde"]).timestamp()
            stand[x["market_id"]] = max(h, stand.get(x["market_id"], 0))
    return stand


def verlauf_zeilen(m, trades, ab, now):
    """Abgeschlossene Stunden ab `ab` (unix, volle Stunde) fuer einen Markt."""
    ende = int((now.timestamp() - PUFFER) // 3600) * 3600
    if ab >= ende:
        return []
    preise = {t // 3600 * 3600: p for t, p in orderbook.price_history(
        m, datetime.fromtimestamp(ab, timezone.utc), (ende - ab) / 3600)}
    je_stunde = {}
    for t, ja, n in trades:
        je_stunde.setdefault(t // 3600 * 3600, []).append((ja, n))
    rows = []
    for h in range(int(ab), ende, 3600):
        x = je_stunde.get(h, [])
        rows.append({"stunde": datetime.fromtimestamp(h, timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                     "market_id": str(m.get("id")),
                     "ja_prozent": round(preise[h] * 100, 1) if h in preise else "",
                     "ja_tief": min(p for p, _ in x) if x else "", "ja_hoch": max(p for p, _ in x) if x else "",
                     "anteile": round(sum(n for _, n in x), 1) if x else "", "trades": len(x) or ""})
    return rows


def schritt(t, m, books, now):
    """Ein Pruefschritt fuer einen laufenden Trade. Rueckgabe: Ereignis-Text oder ''."""
    seite = t["seite"]
    bids, asks = side_book(books, seite)
    p = ja_preis(m)
    preis = None if p is None else (p if seite == "ja" else 100 - p)
    if preis is not None:
        t["preis_jetzt"] = round(preis, 1)
    t["geprueft"] = iso(now)
    ende = endwert(m, seite)

    if t["status"] == OFFEN:
        alt = now - timedelta(seconds=PUFFER) - zeit(t["erstellt"])
        if alt >= timedelta(hours=ORDER_STUNDEN) or (m or {}).get("closed"):
            t["status"] = "nicht gekauft"
            return "🗑 Order löschen, nicht gekauft"
        limit = num(t["hoechstpreis"])
        if (now - zeit(t["erstellt"]) < timedelta(hours=ORDER_STUNDEN)
                and kauf_sofort(asks, limit, EINSATZ) is not None):
            kaufen(t, limit, now)                 # wartende Order wird zum eigenen Limit bedient
            return f"🛒 gekauft für {c(limit)} ¢"
        return ""

    if ende is not None:
        beenden(t, "aufgelöst", ende, now)
        return f"🏁 aufgelöst, {num(t['gewinn']):+.2f} $"
    if t["quelle"] == ENDSPURT:
        return ""
    ziel = num(t["ziel"])
    if verkauf(bids, num(t["anteile"]), ziel) is not None:
        beenden(t, "ziel erreicht", ziel, now)
        return f"🎯 Ziel {c(ziel)} ¢ erreicht, {num(t['gewinn']):+.2f} $"
    if preis is None:
        return ""
    stop = num(t["stop"])
    if stop is None:
        if now - zeit(t["kauf_zeit"]) >= timedelta(days=STOP_TAGE):
            t["stop"], t["stop_zeit"] = stop_preis(preis), iso(now)
            return f"🛡 {STOP_TAGE:.0f} Tage um: Stop-Loss bei {c(t['stop'])} ¢ setzen (Preis {c(round(preis, 1))} ¢)"
        return ""
    if preis <= stop:
        erloes = verkauf(bids, num(t["anteile"]))
        if erloes is not None:                    # ohne Gebote ist kein Verkauf moeglich, spaeter erneut
            beenden(t, "stop-loss", erloes, now, m)
            return f"🛑 Stop-Loss ausgelöst, verkauft für {c(erloes)} ¢, {num(t['gewinn']):+.2f} $"
    return ""


def update(now):
    rows = load()
    offen = [t for t in rows if t["status"] not in STATUS_ENDE]
    frisch = [t for t in rows if now - zeit(t["erstellt"]) < timedelta(days=VERLAUF_TAGE)]
    if not offen and not frisch:
        print("Paper-Trades: nichts offen")
        return rows, []
    markets = et.fetch_markets({t["market_id"] for t in offen + frisch})
    offen_ids = {t["market_id"] for t in offen}
    live = [m for k, m in markets.items() if k in offen_ids and not m.get("closed")]

    # Ab wann je Markt Trades gebraucht werden: letzte Pruefung bzw. letzte gespeicherte Stunde
    stand = verlauf_stand(now)
    start, ab_stunde = {}, {}
    for t in offen + frisch:
        k = t["market_id"]
        erste = zeit(t["erstellt"]).timestamp() // 3600 * 3600
        ab_stunde[k] = stand[k] + 3600 if k in stand else min(erste, ab_stunde.get(k, erste))
        ab = ab_stunde[k]
        if t["status"] not in STATUS_ENDE:
            ab = min(ab, (zeit(t["trades_bis"]) or zeit(t["erstellt"])).timestamp())
        start[k] = min(ab, start.get(k, ab))
    with ThreadPoolExecutor(max_workers=6) as pool:
        books = dict(zip((str(m.get("id")) for m in live), pool.map(orderbook.books_of, live)))
        alle = dict(zip(markets, pool.map(lambda k: orderbook.trades_since(markets[k], start[k] - 1), markets)))
        teile = list(pool.map(lambda k: [] if alle[k] is None else
                              verlauf_zeilen(markets[k], alle[k], ab_stunde[k], now), markets))
    for datei in verlauf_dateien(now):
        monat = datei[-11:-4]
        neu = [x for teil in teile for x in teil if x["stunde"][:7] == monat]
        if neu:
            orderbook.csv_append(datei, VERLAUF_FIELDS, neu)

    ereignisse = []
    for t in offen:
        k = t["market_id"]
        m = markets.get(k)
        if not m:
            continue
        if alle[k] is None:                       # ohne Trades nichts entscheiden, naechster Lauf holt es nach
            continue
        texte = trades_pruefen(t, alle[k], now)
        if t["status"] not in STATUS_ENDE:
            texte.append(schritt(t, m, books.get(k), now))
        ereignisse += [(t, x) for x in texte if x]
    save(rows)
    print(f"Paper-Trades: {len(offen)} geprüft, {len(ereignisse)} Ereignisse, "
          f"{sum(map(len, teile))} Stunden Preisverlauf für {len(markets)} Märkte")
    return rows, ereignisse


# ---------------------------------------------------------------- Ausgabe

def auswertung(rows):
    """Je Quelle und Tool: Signale, Kaeufe, Ergebnis."""
    out = []
    for quelle, qname in ((NEU, "Neue Märkte"), (ENDSPURT, "Endspurt")):
        for tool in ABSTAND:
            ts = [t for t in rows if t["quelle"] == quelle and t["tool"] == tool]
            if not ts:
                continue
            kauf = [t for t in ts if num(t["kaufpreis"]) is not None]
            fertig = [t for t in kauf if t["status"] in STATUS_ENDE]
            lauf = [t for t in kauf if t["status"] == GEKAUFT and num(t["preis_jetzt"]) is not None]
            out.append([qname, tool, len(ts), len(kauf),
                        sum(t["status"] == "ziel erreicht" for t in ts),
                        sum(t["status"] == "stop-loss" for t in ts),
                        sum(t["status"] == "aufgelöst" for t in ts),
                        round(sum(num(t["gewinn"]) for t in fertig), 2),
                        round(sum(num(t["anteile"]) * num(t["preis_jetzt"]) / 100 - num(t["einsatz"])
                                  - (num(t["gebuehr"]) or 0) for t in lauf), 2)])
    return out


def sheet_tabs(rows):
    stats = {"title": "Paper-Auswertung",
             "header": ["Bereich", "Tool", "Signale", "Gekauft", "Ziel erreicht", "Stop-Loss", "Aufgelöst",
                        "Gewinn abgeschlossen $", "Stand offene Trades $"],
             "rows": auswertung(rows), "widths": [14, 12, 9, 9, 12, 10, 10, 20, 20],
             "num_cols": {7: "+0.00;-0.00;0.00", 8: "+0.00;-0.00;0.00"}, "posneg_cols": [7, 8]}
    rs = sorted(rows, key=lambda t: t["erstellt"], reverse=True)
    liste = {"title": "Paper-Trades",
             "header": ["Erstellt (UTC)", "Bereich", "Tool", "Frage", "Seite", "Schätzung %", "Markt ¢",
                        "Höchstpreis ¢", "Verkauf bei ¢", "Status", "Limit erreicht (UTC)", "Kaufpreis ¢", "Preis jetzt ¢", "Stop ¢",
                        "Verkaufspreis ¢", "Gewinn $"],
             "rows": [[t["erstellt"][:16].replace("T", " "), "Endspurt" if t["quelle"] == ENDSPURT else "Neu",
                       t["tool"], t["frage"], seite_text(t["seite"]), num(t["schaetzung"]), num(t["markt"]),
                       num(t["hoechstpreis"]), num(t["ziel"]) if t["ziel"] else "bis Ende", t["status"],
                       (t["beruehrt"] or t["kauf_zeit"])[:16].replace("T", " "),
                       num(t["kaufpreis"]), num(t["preis_jetzt"]), num(t["stop"]), num(t["verkaufspreis"]),
                       num(t["gewinn"])] for t in rs],
             "links": [f"https://polymarket.com/event/{t['event_slug']}" if t["event_slug"] else "" for t in rs],
             "link_col": 3, "widths": [16, 10, 11, 60, 7, 11, 9, 12, 12, 14, 16, 11, 12, 8, 14, 10],
             "num_cols": {5: "0.0", 6: "0.0", 7: "0.0", 11: "0.0", 12: "0.0", 13: "0.0", 14: "0.0",
                          15: "+0.00;-0.00;0.00"}, "posneg_cols": [15]}
    return [stats, liste]


def sync_sheet(rows):
    if rows and gsheet.enabled():
        try:
            gsheet.write_tables(sheet_tabs(rows), keep_position=True)
        except Exception as ex:
            print("Google-Sheet-Fehler (Paper-Trades):", ex)


def main():
    # Ohne Telegram-Meldung (Wunsch vom 02.01.2027: nur das Wesentliche). Stand im Google Sheet, Verlauf im Log.
    rows, ereignisse = update(datetime.now(timezone.utc))
    for t, text in ereignisse:
        print(f"  {t['tool']} · {t['frage'][:80]} · {seite_text(t['seite'])}: {text}")
    sync_sheet(rows)


if __name__ == "__main__":
    main()
