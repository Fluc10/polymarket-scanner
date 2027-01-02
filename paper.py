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
Einsatz PAPER_EINSATZ (10 $) je Signal. Geprueft wird bei jedem Lauf gegen das echte Orderbuch;
was zwischen zwei Laeufen kurz erreicht wurde, zaehlt nicht (eher zu vorsichtig gerechnet).

Datei: data/paper_trades.csv (eine Zeile je Tool und Markt) · Google Sheet: Blatt "Paper-Trades"
Start: python paper.py (Schritt im Workflow "Neue Maerkte")
"""
import csv
import math
import os
import re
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
          "geprueft"]
OFFEN, GEKAUFT = "order offen", "gekauft"
STATUS_ENDE = {"nicht gekauft", "ziel erreicht", "stop-loss", "aufgelöst"}


def num(v):
    return et.num(v)


def load():
    return et.read_csv(FILE)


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


def signal_zeile(t, kurz=""):
    """Telegram-Zeile mit Seite, Hoechstpreis, Verkaufspreis und Stand der Order."""
    s = seite_text(t["seite"])
    ende = "halten bis zum Ende" if t["quelle"] == ENDSPURT else f"verkaufen bei <b>{c(num(t['ziel']))} ¢</b>"
    stand = (f"✅ sofort zu haben für {c(num(t['kaufpreis']))} ¢" if t["status"] == GEKAUFT
             else "⏳ Limit-Order, Markt ist noch teurer")
    line = (f"   {ICON[t['tool']]} {t['tool']}: {s} {c(num(t['schaetzung']))} % → <b>{s} bis "
            f"{c(num(t['hoechstpreis']))} ¢</b> kaufen, {ende}\n      {stand}")
    if kurz:
        line += f"\n      <i>{escape(str(kurz).strip()[:200])}</i>"
    return line


# Zellen fuer die HTML-Tabellen (neue Maerkte und Endspurt)

def kurz_html(text, n=420):
    """Begruendung ohne Links; lange Texte gekuerzt mit "mehr" zum Aufklappen."""
    text = re.sub(r"[,;]?\s*https?://[^\s)\]]+", "", str(text or "")).strip()
    if len(text) <= n:
        return f"<small>{escape(text)}</small>"
    i = text.rfind(" ", 0, n)
    i = i if i > 0 else n
    return (f"<small>{escape(text[:i])} …<details><summary>mehr</summary>{escape(text[i:].strip())}"
            "</details></small>")


def tool_zelle(prob, markt, grund="", mehr=""):
    """Einschaetzung eines Tools: Signal, Markt -> Tool (Ja-%), Begruendung. Sortiert nach Abstand."""
    if prob is None:
        text = "unklar" if grund or mehr else "nicht analysiert"
        return f'<td class="t" data-v="-999"><b>❔ {text}</b><br>{kurz_html(grund)}{mehr}</td>'
    d = prob - markt
    sig = "⚪ fair" if abs(d) < 2 else "🟢 unterbewertet" if d > 0 else "🔴 überbewertet"
    return (f'<td class="t" data-v="{d:.1f}"><b>{sig}</b><br>Ja: Markt {markt:.0f} % → <b>{prob:.0f} %</b>'
            f'<br>{kurz_html(grund)}{mehr}</td>')


def regel_zelle(trades):
    """Limit-Orders nach der Handelsregel, eine je Tool."""
    teile = []
    for t in trades:
        s = seite_text(t["seite"])
        ende = "halten bis Ende" if t["quelle"] == ENDSPURT else f"Verkauf {c(num(t['ziel']))} ¢"
        kauf = num(t["kaufpreis"])
        stand = (f"✅ Paper-Kauf für {c(kauf)} ¢" if kauf is not None
                 else "⏳ Limit-Order offen" if t["status"] == OFFEN else "🗑 nicht gekauft")
        teile.append(f"{ICON[t['tool']]} {t['tool']}: <b>{s} bis {c(num(t['hoechstpreis']))} ¢</b><br>"
                     f"<small>{ende} · {stand}</small>")
    return f'<td class="r">{"<br>".join(teile) or "<small>kein Trade</small>"}</td>'


def signale(eintraege, now):
    """Legt Paper-Trades an. eintraege: Liste (quelle, markt, event, {tool: Ja-% oder None}).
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
        alt = now - zeit(t["erstellt"])
        if alt >= timedelta(hours=ORDER_STUNDEN) or (m or {}).get("closed"):
            t["status"] = "nicht gekauft"
            return "🗑 Order löschen, nicht gekauft"
        limit = num(t["hoechstpreis"])
        if kauf_sofort(asks, limit, EINSATZ) is not None:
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
    if not offen:
        print("Paper-Trades: nichts offen")
        return rows, []
    markets = et.fetch_markets({t["market_id"] for t in offen})
    live = [m for m in markets.values() if not m.get("closed")]
    with ThreadPoolExecutor(max_workers=6) as pool:
        books = dict(zip((str(m.get("id")) for m in live), pool.map(orderbook.books_of, live)))
    ereignisse = []
    for t in offen:
        m = markets.get(t["market_id"])
        if not m:
            continue
        text = schritt(t, m, books.get(t["market_id"]), now)
        if text:
            ereignisse.append((t, text))
    save(rows)
    print(f"Paper-Trades: {len(offen)} geprüft, {len(ereignisse)} Ereignisse")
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
                        "Höchstpreis ¢", "Verkauf bei ¢", "Status", "Kaufpreis ¢", "Preis jetzt ¢", "Stop ¢",
                        "Verkaufspreis ¢", "Gewinn $"],
             "rows": [[t["erstellt"][:16].replace("T", " "), "Endspurt" if t["quelle"] == ENDSPURT else "Neu",
                       t["tool"], t["frage"], seite_text(t["seite"]), num(t["schaetzung"]), num(t["markt"]),
                       num(t["hoechstpreis"]), num(t["ziel"]) if t["ziel"] else "bis Ende", t["status"],
                       num(t["kaufpreis"]), num(t["preis_jetzt"]), num(t["stop"]), num(t["verkaufspreis"]),
                       num(t["gewinn"])] for t in rs],
             "links": [f"https://polymarket.com/event/{t['event_slug']}" if t["event_slug"] else "" for t in rs],
             "link_col": 3, "widths": [16, 10, 11, 60, 7, 11, 9, 12, 12, 14, 11, 12, 8, 14, 10],
             "num_cols": {5: "0.0", 6: "0.0", 7: "0.0", 10: "0.0", 11: "0.0", 12: "0.0", 13: "0.0",
                          14: "+0.00;-0.00;0.00"}, "posneg_cols": [14]}
    return [stats, liste]


def sync_sheet(rows):
    if rows and gsheet.enabled():
        try:
            gsheet.write_tables(sheet_tabs(rows), keep_position=True)
        except Exception as ex:
            print("Google-Sheet-Fehler (Paper-Trades):", ex)


def melden(ereignisse):
    """Alles, was bei den eigenen Orders zu tun waere, in moeglichst wenigen Nachrichten."""
    if not ereignisse:
        return
    msg = kopf = "📒 <b>Orders und Trades: Änderungen</b>"
    for t, text in ereignisse:
        b = (f'\n\n<a href="https://polymarket.com/event/{escape(t["event_slug"])}">{escape(t["frage"][:110])}</a>'
             f"\n{ICON[t['tool']]} {t['tool']} · {seite_text(t['seite'])}: {text}")
        if len(msg) + len(b) > 3800:
            et.send(msg)
            msg = kopf + " (Fortsetzung)"
        msg += b
    et.send(msg)


def main():
    rows, ereignisse = update(datetime.now(timezone.utc))
    sync_sheet(rows)
    melden(ereignisse)


if __name__ == "__main__":
    main()
