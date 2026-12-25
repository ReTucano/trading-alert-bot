#!/usr/bin/env python3
"""ReTucano Alert Bot - alert + simulatore di trading (soldi finti) su Telegram.

Fonti dati (gratuite, senza chiavi):
  - crypto e cambio EUR/USD: Binance public market data
  - azioni e materie prime: TradingView scanner (può avere qualche minuto di ritardo)
  - grafici: quickchart.io

Tutto il trading è SIMULATO: il bot non compra e non vende nulla di reale.
"""
import html
import json
import logging
import os
import queue
import re
import threading
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

import requests
from dotenv import load_dotenv

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Rome")
    TZ_NY = ZoneInfo("America/New_York")
except Exception:
    TZ = TZ_NY = None

VERSIONE = "8.4"
NOVITA = "Nuova strategia: Crolli in apertura, con il giudizio sulle notizie"
REPO_RAW = "https://raw.githubusercontent.com/ReTucano/trading-alert-bot/main"

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE, "config.json")
STATE_FILE = os.path.join(BASE, "state.json")
PF_FILE = os.path.join(BASE, "portafogli.json")
LOG_FILE = os.path.join(BASE, "bot.log")

load_dotenv(os.path.expanduser("~/.bot_env"))
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.environ.get("CHAT_ID", ""))
TG = f"https://api.telegram.org/bot{TOKEN}"
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 8.0) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"}
BINANCE = ["https://data-api.binance.vision", "https://api.binance.com"]

log = logging.getLogger("bot")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2)
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)

DEFAULT_CONFIG = {
    "intervallo_minuti": 5,
    "intervallo_azioni_minuti": 5,
    "ora_riepilogo": "21:00",
    "variazione_pct": {"crypto": 3.0, "azione": 2.0},
    "rsi": {"attivo": False, "periodo": 14, "basso": 30, "alto": 70},
    "cooldown_minuti": 60,
    # costi stile eToro (Italia, conto in EUR) - modificabili
    "costi": {"cambio_pct": 0.75, "comm_azioni_usd": 1.0, "crypto_pct": 1.0, "materie_pct": 0.15},
    "simulatore": {"capitale": 700.0, "stop_default": 5.0, "target_default": 10.0,
                   "importo_strategie": 100.0, "notifica_segnali": True},
    # day trading: chiude tutte le posizioni a fine giornata (orari italiani)
    "giornaliero": {"attivo": True, "milano": "17:25", "usa": "21:50", "crypto": "21:50"},
    # Forex simulato: conto separato. notte_pct è una stima del costo overnight
    "forex": {"attivo": True, "capitale": 700.0, "obiettivo_pct": 5.0, "giorni": 30, "leva": 30,
              "coppie": ["EURUSD", "GBPUSD", "USDJPY", "USDCAD", "AUDUSD", "EURJPY"], "importi": [50, 100, 200],
              "importo_auto": 100.0, "avvisi": ["brk"], "chiusura_sera": False, "notte_pct": 0.008,
              "intervallo_minuti": 2},
    # crolli in apertura: azioni USA che aprono molto sotto la chiusura precedente
    "crolli": {"attivo": True, "soglia": -4.0, "importo": 100.0, "costo_basso_pct": 0.10,
               "titoli": ["NASDAQ:AAPL", "NASDAQ:MSFT", "NASDAQ:NVDA", "NASDAQ:AMZN", "NASDAQ:META",
                          "NASDAQ:GOOGL", "NASDAQ:TSLA", "NASDAQ:AMD", "NASDAQ:NFLX", "NASDAQ:AVGO",
                          "NASDAQ:PLTR", "NASDAQ:COIN", "NASDAQ:MU", "NYSE:ORCL", "NASDAQ:SPCX", "NASDAQ:ANT"]},
    "lista": {
        "BTC": {"tipo": "crypto", "sopra": None, "sotto": None},
        "ETH": {"tipo": "crypto", "sopra": None, "sotto": None},
        "SOL": {"tipo": "crypto", "sopra": None, "sotto": None},
        "AAPL": {"tipo": "azione", "sopra": None, "sotto": None},
        "NVDA": {"tipo": "azione", "sopra": None, "sotto": None},
        "MSFT": {"tipo": "azione", "sopra": None, "sotto": None},
    },
}

# Strategie automatiche: ognuna ha il suo portafoglio finto da confrontare col tuo
STRATEGIE = {
    "rsi": {"nome": "Rimbalzo RSI", "stop": 5.0, "target": 10.0, "trailing": None,
            "regola": "Compra quando l'RSI 1h risale sopra 30 (il prezzo era sceso troppo in fretta e riparte). Stop -5%, target +10%."},
    "trend": {"nome": "Trend EMA", "stop": 7.0, "target": None, "trailing": 10.0,
              "regola": "Compra quando la media EMA20 giornaliera supera la SMA50. Vende quando torna sotto, "
                        "o con stop -7% / trailing stop 10%."},
}
NOMI_PF = {"man": "Manuale (tu)", "rsi": "Strategia " + STRATEGIE["rsi"]["nome"],
           "trend": "Strategia " + STRATEGIE["trend"]["nome"]}

MENU = {"keyboard": [["💱 Forex"], ["💰 Prezzi", "💼 Portafoglio"], ["📈 Grafico", "📊 Report"],
                     ["📢 Strategie", "⚙️ Stato", "❓ Aiuto"]],
        "resize_keyboard": True, "is_persistent": True}
MENU_TESTI = {"💱 Forex": "/forex", "💰 Prezzi": "/prezzi", "💼 Portafoglio": "/portafoglio", "📈 Grafico": "/grafico",
              "📊 Report": "/report", "📢 Strategie": "/strategie", "⚙️ Stato": "/stato", "❓ Aiuto": "/aiuto"}


# ================================================================= utilità
def now():
    return datetime.now(TZ) if TZ else datetime.now()


def _copia(x):
    return json.loads(json.dumps(x))


def load_json(path, default):
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(default, dict):
            merged = _copia(default)
            for k, v in data.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict) and k != "lista":
                    merged[k].update(v)
                else:
                    merged[k] = v
            return merged
        return data
    except (FileNotFoundError, json.JSONDecodeError):
        return _copia(default)


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def fmt(p, dec=None):
    if p is None:
        return "n/d"
    if dec is None:
        dec = 2 if abs(p) >= 1 else 4
    s = f"{p:,.{dec}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_eur(v, segno=False):
    if v is None:
        return "n/d"
    s = fmt(abs(v), 2) + " €"
    if segno:
        return ("+" if v >= 0 else "-") + s
    return ("-" if v < 0 else "") + s


def freccia(v, dec=2):
    if v is None:
        return "  n/d "
    return f"{'▲' if v >= 0 else '▼'}{abs(v):.{dec}f}%".replace(".", ",")


def pct(v):
    if v is None:
        return "n/d"
    return f"{'🟢' if v >= 0 else '🔴'} {v:+.2f}%".replace(".", ",")


def parse_num(s):
    return float(s.replace("€", "").replace("%", "").replace(",", "."))


def pre(righe):
    return "<pre>" + "\n".join(righe) + "</pre>"


# ================================================================= telegram
_BUFFER = None  # se è una lista, i messaggi vengono raccolti invece che inviati


def _kb(righe):
    """righe = [[(testo, callback_data), ...], ...] -> inline keyboard"""
    return {"inline_keyboard": [[{"text": t, "callback_data": c[:64]} for t, c in r] for r in righe]}


def send(text, kb=None):
    if _BUFFER is not None and kb is None:
        _BUFFER.append(text)
        return None
    data = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb is not None:
        data["reply_markup"] = json.dumps(kb)
    try:
        r = requests.post(f"{TG}/sendMessage", timeout=20, data=data)
        if not r.ok:
            log.warning("Telegram %s: %s", r.status_code, r.text[:200])
            return None
        return r.json().get("result", {}).get("message_id")
    except Exception as e:
        log.warning("Invio Telegram fallito: %s", e)
        return None


def edit(mid, text, kb=None):
    data = {"chat_id": CHAT_ID, "message_id": mid, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True}
    if kb is not None:
        data["reply_markup"] = json.dumps(kb)
    try:
        r = requests.post(f"{TG}/editMessageText", timeout=20, data=data)
        if not r.ok and "not modified" not in r.text:
            log.warning("edit %s: %s", r.status_code, r.text[:200])
            send(text, kb)
    except Exception as e:
        log.warning("edit fallito: %s", e)
        send(text, kb)


def answer_cb(cb_id, testo=""):
    if cb_id in _CB_RISPOSTI:
        _CB_RISPOSTI.discard(cb_id)
        return
    try:
        requests.post(f"{TG}/answerCallbackQuery", timeout=10,
                      data={"callback_query_id": cb_id, "text": testo[:190]})
    except Exception:
        pass


def send_photo(png, caption="", kb=None):
    data = {"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"}
    if kb is not None:
        data["reply_markup"] = json.dumps(kb)
    try:
        r = requests.post(f"{TG}/sendPhoto", timeout=60, data=data,
                          files={"photo": ("grafico.png", png, "image/png")})
        if not r.ok:
            log.warning("sendPhoto %s: %s", r.status_code, r.text[:200])
    except Exception as e:
        log.warning("sendPhoto fallito: %s", e)


def get_updates(offset):
    r = requests.get(f"{TG}/getUpdates", timeout=35,
                     params={"offset": offset, "timeout": 25,
                             "allowed_updates": json.dumps(["message", "callback_query"])})
    r.raise_for_status()
    return r.json().get("result", [])


# ================================================================= dati: crypto
def _get(bases, path, params):
    last = None
    for b in bases:
        try:
            r = requests.get(b + path, params=params, headers=UA, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
    raise last


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    ag, al = g / n, l / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def ema(vals, n):
    if len(vals) < n:
        return None
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


_DAILY_CACHE = {}  # pair -> (ts, closes giornalieri)


def klines(pair, interval, limit):
    k = _get(BINANCE, "/api/v3/klines", {"symbol": pair, "interval": interval, "limit": limit})
    return [(int(c[0]) // 1000, float(c[4])) for c in k]


def dati_crypto(sym, n_rsi):
    pair = sym if sym.endswith("USDT") else sym + "USDT"
    t1h = _get(BINANCE, "/api/v3/ticker", {"symbol": pair, "windowSize": "1h"})
    t24 = _get(BINANCE, "/api/v3/ticker/24hr", {"symbol": pair})
    h1 = [c for _, c in klines(pair, "1h", 100)]
    dc = _DAILY_CACHE.get(pair)
    if not dc or time.time() - dc[0] > 3600:
        dc = (time.time(), [c for _, c in klines(pair, "1d", 80)])
        _DAILY_CACHE[pair] = dc
    d1 = dc[1][:-1] + [float(t24["lastPrice"])]
    return {"prezzo": float(t24["lastPrice"]), "var_1h": float(t1h["priceChangePercent"]),
            "var_giorno": float(t24["priceChangePercent"]), "rsi": rsi(h1, n_rsi),
            "ema20": ema(d1, 20), "sma50": sma(d1, 50), "aperto": True,
            "valuta": "$", "classe": "crypto"}


_FX = {"t": 0.0, "eurusd": None}


def eurusd():
    """Dollari per 1 euro (da Binance EURUSDT), aggiornato ogni 5 minuti."""
    if _FX["eurusd"] is None or time.time() - _FX["t"] > 300:
        try:
            j = _get(BINANCE, "/api/v3/ticker/price", {"symbol": "EURUSDT"})
            _FX.update(t=time.time(), eurusd=float(j["price"]))
        except Exception as e:
            log.warning("cambio EURUSD: %s", e)
            if _FX["eurusd"] is None:
                try:
                    d = tv_scan(["FX:EURUSD"]).get("FX:EURUSD", {})
                    if d.get("close"):
                        _FX.update(t=time.time(), eurusd=float(d["close"]))
                except Exception:
                    pass
            if _FX["eurusd"] is None:
                raise RuntimeError("cambio EUR/USD non disponibile")
    return _FX["eurusd"]


# ================================================================= dati: azioni / materie prime
TV_HEADERS = {**UA, "Origin": "https://www.tradingview.com",
              "Referer": "https://www.tradingview.com/", "Content-Type": "application/json"}
TV_COLS = ["close", "change", "change|60", "RSI|60", "currency", "EMA20", "SMA50"]
_TV_CACHE = {}  # ticker -> (timestamp, dati)
FUTURES = {"GC=F": "COMEX:GC1!", "SI=F": "COMEX:SI1!", "HG=F": "COMEX:HG1!",
           "CL=F": "NYMEX:CL1!", "NG=F": "NYMEX:NG1!", "PL=F": "NYMEX:PL1!",
           "ORO": "COMEX:GC1!", "GOLD": "COMEX:GC1!", "ARGENTO": "COMEX:SI1!",
           "SILVER": "COMEX:SI1!", "RAME": "COMEX:HG1!", "COPPER": "COMEX:HG1!",
           "PETROLIO": "NYMEX:CL1!", "PLATINO": "NYMEX:PL1!"}
SUFFISSI = {".MI": ["MIL"], ".DE": ["XETR", "FWB"], ".PA": ["EURONEXT"], ".AS": ["EURONEXT"],
            ".L": ["LSE"], ".MC": ["BME"], ".SW": ["SIX"]}


def candidati_tv(sym):
    s = sym.upper()
    if ":" in s:
        return [s]
    if s in FUTURES:
        return [FUTURES[s]]
    for suf, borse in SUFFISSI.items():
        if s.endswith(suf):
            return [f"{b}:{s[:-len(suf)]}" for b in borse]
    return [f"{b}:{s}" for b in ("NASDAQ", "NYSE", "AMEX", "MIL", "XETR")]


def _mercato(ticker):
    if ticker.endswith("!"):
        return "futures"
    if ticker.startswith("FX:"):
        return "forex"
    return "global"


def tv_scan(tickers):
    out = {}
    gruppi = {}
    for t in tickers:
        gruppi.setdefault(_mercato(t), []).append(t)
    for mercato, lista in gruppi.items():
        r = requests.post(f"https://scanner.tradingview.com/{mercato}/scan", timeout=20,
                          headers=TV_HEADERS,
                          data=json.dumps({"symbols": {"tickers": lista, "query": {"types": []}},
                                           "columns": TV_COLS}))
        r.raise_for_status()
        for row in r.json().get("data") or []:
            d = dict(zip(TV_COLS, row.get("d") or []))
            out[row["s"]] = d
            _TV_CACHE[row["s"]] = (time.time(), d)
    return out


def risolvi_tv(sym):
    cand = candidati_tv(sym)
    trovati = tv_scan(cand)
    for c in cand:
        if c in trovati and trovati[c].get("close") is not None:
            return c
    raise ValueError(f"{sym} non trovato (provati: {', '.join(cand)})")


def precarica_azioni(cfg):
    tick = [i["tv"] for i in cfg["lista"].values() if i["tipo"] == "azione" and i.get("tv")]
    if tick:
        tv_scan(tick)


def dati_azione(sym, info):
    if not info.get("tv"):
        info["tv"] = risolvi_tv(sym)
    t = info["tv"]
    c = _TV_CACHE.get(t)
    if not c or time.time() - c[0] > 60:
        tv_scan([t])
        c = _TV_CACHE.get(t)
    if not c:
        raise ValueError(f"nessun dato per {t}")
    d = c[1]
    cur = (d.get("currency") or "USD").upper()
    return {"prezzo": d.get("close"), "var_1h": d.get("change|60"), "var_giorno": d.get("change"),
            "rsi": d.get("RSI|60"), "ema20": d.get("EMA20"), "sma50": d.get("SMA50"),
            "aperto": None, "valuta": {"USD": "$", "EUR": "€", "GBP": "£"}.get(cur, cur),
            "classe": "materia" if t.endswith("!") else "azione"}


def dati(sym, info, cfg):
    if info["tipo"] == "crypto":
        return dati_crypto(sym, cfg["rsi"]["periodo"])
    return dati_azione(sym, info)


def prezzo_eur(d):
    """Valore in euro di 1 unità al prezzo attuale (senza costi)."""
    if d["valuta"] == "€":
        return d["prezzo"]
    return d["prezzo"] / eurusd()


# ================================================================= simulatore
def nuovo_pf(capitale):
    return {"cassa": capitale, "iniziale": capitale, "pos": {}, "storico": [], "equity": [],
            "costi_tot": 0.0, "creato": time.time()}


def load_pf(cfg):
    pf = load_json(PF_FILE, {})
    cap = cfg["simulatore"]["capitale"]
    for k in NOMI_PF:
        pf.setdefault(k, nuovo_pf(cap))
    pf.setdefault("prezzi", {})  # sym -> [[ts, prezzo], ...] per i grafici
    return pf


def _costi_acquisto(importo_eur, d, cfg):
    """Ritorna (quantità, dettaglio costi in €)."""
    c = cfg["costi"]
    fx = eurusd()
    dett = {}
    if d["valuta"] == "€":
        netto_loc = importo_eur
        to_eur = 1.0
    else:
        dett["cambio"] = importo_eur * c["cambio_pct"] / 100
        netto_loc = (importo_eur - dett["cambio"]) * fx
        to_eur = 1 / fx
    if d["classe"] == "crypto":
        fee = netto_loc * c["crypto_pct"] / 100
        dett["commissione"] = fee * to_eur
    elif d["classe"] == "materia":
        fee = netto_loc * c["materie_pct"] / 100
        dett["spread"] = fee * to_eur
    else:  # commissione fissa in dollari, convertita se il titolo è in euro
        fee = c["comm_azioni_usd"] if d["valuta"] != "€" else c["comm_azioni_usd"] / fx
        dett["commissione"] = fee * to_eur
    netto_loc -= fee
    if netto_loc <= 0:
        raise ValueError("importo troppo piccolo rispetto ai costi")
    return netto_loc / d["prezzo"], dett


def _ricavo_vendita(qta, d, cfg):
    """Ritorna (euro incassati, dettaglio costi in €)."""
    c = cfg["costi"]
    fx = eurusd()
    lordo_loc = qta * d["prezzo"]
    to_eur = 1.0 if d["valuta"] == "€" else 1 / fx
    dett = {}
    if d["classe"] == "crypto":
        fee = lordo_loc * c["crypto_pct"] / 100
        dett["commissione"] = fee * to_eur
    elif d["classe"] == "materia":
        fee = lordo_loc * c["materie_pct"] / 100
        dett["spread"] = fee * to_eur
    else:
        fee = c["comm_azioni_usd"] / fx if d["valuta"] == "€" else c["comm_azioni_usd"]
        dett["commissione"] = fee * to_eur
    netto_eur = (lordo_loc - fee) * to_eur
    if d["valuta"] != "€":
        dett["cambio"] = netto_eur * c["cambio_pct"] / 100
        netto_eur -= dett["cambio"]
    return netto_eur, dett


def compra(pf_all, chiave, sym, importo, d, cfg, stop=None, target=None, trailing=None, motivo="manuale"):
    pf = pf_all[chiave]
    importo = round(float(importo), 2)
    if importo < 1:
        raise ValueError("importo minimo 1 €")
    if importo > pf["cassa"] + 1e-9:
        raise ValueError(f"liquidità insufficiente ({fmt_eur(pf['cassa'])} disponibili)")
    qta, dett = _costi_acquisto(importo, d, cfg)
    sim = cfg["simulatore"]
    stop = sim["stop_default"] if stop is None and chiave == "man" else stop
    target = sim["target_default"] if target is None and chiave == "man" else target
    fx = eurusd()
    p = pf["pos"].get(sym)
    if p:  # media del prezzo di carico
        tot = p["qta"] + qta
        p["entrata"] = (p["entrata"] * p["qta"] + d["prezzo"] * qta) / tot
        p["fx_entrata"] = (p["fx_entrata"] * p["qta"] + fx * qta) / tot
        p["qta"] = tot
        p["costo_eur"] += importo
        p["max"] = max(p["max"], d["prezzo"])
    else:
        p = pf["pos"][sym] = {"qta": qta, "entrata": d["prezzo"], "fx_entrata": fx, "costo_eur": importo,
                              "valuta": d["valuta"], "classe": d["classe"], "aperta": time.time(),
                              "stop_pct": stop, "target_pct": target, "trailing_pct": trailing,
                              "max": d["prezzo"], "costi_eur": 0.0}
    costi = sum(dett.values())
    p["costi_eur"] += costi
    pf["cassa"] -= importo
    pf["costi_tot"] += costi
    pf["storico"].append({"t": time.time(), "tipo": "compra", "sym": sym, "prezzo": d["prezzo"],
                          "eur": importo, "qta": qta, "costi": costi, "motivo": motivo})
    return p, dett


def livelli(p):
    """Prezzi di stop / target / trailing della posizione."""
    stop = p["entrata"] * (1 - p["stop_pct"] / 100) if p.get("stop_pct") else None
    target = p["entrata"] * (1 + p["target_pct"] / 100) if p.get("target_pct") else None
    trail = p["max"] * (1 - p["trailing_pct"] / 100) if p.get("trailing_pct") else None
    eff = max([x for x in (stop, trail) if x is not None], default=None)
    return stop, target, trail, eff


def valuta_pos(p, d):
    """P&L attuale in € scomposto in prezzo, cambio e costi già pagati."""
    fx_now = eurusd() if p["valuta"] != "€" else 1.0
    fx_in = p["fx_entrata"] if p["valuta"] != "€" else 1.0
    valore = p["qta"] * d["prezzo"] / fx_now
    eff_prezzo = p["qta"] * (d["prezzo"] - p["entrata"]) / fx_in
    eff_cambio = p["qta"] * d["prezzo"] * (1 / fx_now - 1 / fx_in)
    return {"valore": valore, "pnl": valore - p["costo_eur"], "prezzo": eff_prezzo,
            "cambio": eff_cambio, "costi": -p["costi_eur"],
            "pnl_pct": (valore - p["costo_eur"]) / p["costo_eur"] * 100 if p["costo_eur"] else 0}


def vendi(pf_all, chiave, sym, d, cfg, motivo="manuale"):
    pf = pf_all[chiave]
    p = pf["pos"].get(sym)
    if not p:
        raise ValueError(f"nessuna posizione su {sym}")
    incasso, dett = _ricavo_vendita(p["qta"], d, cfg)
    costi = sum(dett.values())
    fx_now = eurusd() if p["valuta"] != "€" else 1.0
    fx_in = p["fx_entrata"] if p["valuta"] != "€" else 1.0
    eff_prezzo = p["qta"] * (d["prezzo"] - p["entrata"]) / fx_in
    eff_cambio = p["qta"] * d["prezzo"] * (1 / fx_now - 1 / fx_in)
    pnl = incasso - p["costo_eur"]
    pf["cassa"] += incasso
    pf["costi_tot"] += costi
    rec = {"t": time.time(), "tipo": "vendi", "sym": sym, "prezzo": d["prezzo"], "eur": incasso,
           "qta": p["qta"], "costi": costi, "pnl": pnl, "pnl_pct": pnl / p["costo_eur"] * 100,
           "eff_prezzo": eff_prezzo, "eff_cambio": eff_cambio,
           "costi_totali": p["costi_eur"] + costi, "entrata": p["entrata"],
           "durata_h": (time.time() - p["aperta"]) / 3600, "motivo": motivo, "valuta": p["valuta"], "classe": p["classe"]}
    pf["storico"].append(rec)
    del pf["pos"][sym]
    return rec


def valore_pf(pf, cache_dati):
    tot = pf["cassa"]
    for sym, p in pf["pos"].items():
        d = cache_dati.get(sym)
        if d:
            tot += valuta_pos(p, d)["valore"]
        else:
            tot += p["costo_eur"]
    return tot


# ================================================================= messaggi formattati
def riga_prezzo(sym, d, w=8):
    return f"{sym[:w]:<{w}} {fmt(d['prezzo']):>10} {d['valuta']:<1} {freccia(d['var_giorno']):>8}"


def msg_vendita(rec, chiave, sym):
    e = "✅" if rec["pnl"] >= 0 else "❌"
    motivi = {"stop": "🛑 STOP LOSS", "target": "🎯 TARGET RAGGIUNTO", "trailing": "📉 TRAILING STOP",
              "manuale": "🔴 VENDUTO", "segnale": "📢 SEGNALE DI USCITA",
              "fine giornata": "🔔 CHIUSURA GIORNATA"}
    v = rec.get("valuta", "")
    r = [f"Prezzo vendita {fmt(rec['prezzo']):>10} {v}",
         f"Prezzo carico  {fmt(rec['entrata']):>10} {v}",
         f"Incassato      {fmt_eur(rec['eur']):>12}",
         "",
         f"Effetto prezzo {fmt_eur(rec['eff_prezzo'], True):>12}",
         f"Effetto cambio {fmt_eur(rec['eff_cambio'], True):>12}",
         f"Costi totali   {fmt_eur(-rec['costi_totali'], True):>12}",
         "──────────────────────────",
         f"RISULTATO      {fmt_eur(rec['pnl'], True):>12}",
         f"               {freccia(rec['pnl_pct']):>12}"]
    return (f"{motivi.get(rec['motivo'], '🔴 VENDUTO')} · <b>{sym}</b> (simulato)\n"
            f"<i>{NOMI_PF[chiave]}</i>\n" + pre(r) + f"\n{e} Durata: {rec['durata_h']:.0f} ore")


def msg_acquisto(p, dett, chiave, sym, d, importo, cassa):
    stop, target, trail, _ = livelli(p)
    r = [f"Investito    {fmt_eur(importo):>12}"]
    for k, v in dett.items():
        r.append(f"{k.capitalize():<12} {fmt_eur(-v, True):>12}")
    r += [f"Prezzo       {fmt(d['prezzo']):>10} {d['valuta']}",
          f"Quantità     {fmt(p['qta'], 4):>12}"]
    if stop:
        r.append(f"Stop loss    {fmt(stop):>10} {d['valuta']} (-{p['stop_pct']:g}%)")
    if target:
        r.append(f"Target       {fmt(target):>10} {d['valuta']} (+{p['target_pct']:g}%)")
    if trail:
        r.append(f"Trailing     {fmt(trail):>10} {d['valuta']} ({p['trailing_pct']:g}%)")
    return (f"🟢 COMPRATO · <b>{sym}</b> (simulato)\n<i>{NOMI_PF[chiave]}</i>\n" + pre(r) +
            f"\n💶 Liquidità rimasta: <b>{fmt_eur(cassa)}</b>")


def tastiera_simbolo(sym, pf_all):
    has = sym in pf_all["man"]["pos"]
    r = [[("🟢 50 €", f"b|{sym}|50"), ("🟢 100 €", f"b|{sym}|100"), ("🟢 200 €", f"b|{sym}|200")]]
    if has:
        r.append([("🔴 Vendi tutto", f"s|{sym}"), ("🎯 Stop/Target", f"st|{sym}")])
    r.append([("📈 Grafico", f"g|{sym}"), ("🔄 Aggiorna", f"x|{sym}")])
    r.append([("⬅️ Prezzi", "menu|prezzi")])
    return _kb(r)


def scheda(sym, cfg, st, pf_all):
    info = cfg["lista"][sym]
    d = dati(sym, info, cfg)
    v = d["valuta"]
    r = [f"Prezzo      {fmt(d['prezzo']):>12} {v}",
         f"Oggi        {freccia(d['var_giorno']):>12}",
         f"Ultima ora  {freccia(d['var_1h']):>12}"]
    if d["rsi"] is not None:
        z = "sceso in fretta" if d["rsi"] <= 30 else "salito in fretta" if d["rsi"] >= 70 else "normale"
        r.append(f"RSI 1h      {d['rsi']:>12.0f}  {z}")
    if d["ema20"] and d["sma50"]:
        trend = "rialzo ↑" if d["ema20"] > d["sma50"] else "ribasso ↓"
        dist = (d["prezzo"] - d["sma50"]) / d["sma50"] * 100
        r.append(f"Trend       {trend:>12}")
        r.append(f"vs SMA50    {freccia(dist):>12}")
    for k, lato in (("sopra", "Alert sopra"), ("sotto", "Alert sotto")):
        if info.get(k) is not None:
            r.append(f"{lato:<11} {fmt(info[k]):>12} {v}")
    testo = f"🔍 <b>{sym}</b>" + (f"  <code>{info['tv']}</code>" if info.get("tv") else "") + "\n" + pre(r)
    p = pf_all["man"]["pos"].get(sym)
    if p:
        val = valuta_pos(p, d)
        stop, target, trail, _ = livelli(p)
        r2 = [f"Investito   {fmt_eur(p['costo_eur']):>12}",
              f"Valore ora  {fmt_eur(val['valore']):>12}",
              f"P&L         {fmt_eur(val['pnl'], True):>12} {freccia(val['pnl_pct'], 1)}",
              f" di cui prezzo {fmt_eur(val['prezzo'], True):>9}",
              f" di cui cambio {fmt_eur(val['cambio'], True):>9}",
              f" di cui costi  {fmt_eur(val['costi'], True):>9}"]
        if stop:
            r2.append(f"Stop        {fmt(stop):>12} {v}")
        if target:
            r2.append(f"Target      {fmt(target):>12} {v}")
        if trail:
            r2.append(f"Trailing    {fmt(trail):>12} {v}")
        testo += "\n💼 <b>La tua posizione</b>\n" + pre(r2)
    sig = []
    for k, s in STRATEGIE.items():
        if sym in pf_all[k]["pos"]:
            sig.append(f"• {s['nome']}: in posizione")
    if sig:
        testo += "\n🤖 " + "\n".join(sig)
    testo += f"\n<i>Agg. {now().strftime('%H:%M')} · i pulsanti 🟢 comprano con soldi finti</i>"
    return testo, tastiera_simbolo(sym, pf_all)


def tastiera_prezzi(cfg):
    syms = list(cfg["lista"])
    righe, riga = [], []
    for s in syms:
        riga.append((s[:10], f"x|{s}"))
        if len(riga) == 4:
            righe.append(riga)
            riga = []
    if riga:
        righe.append(riga)
    righe.append([("🔄 Aggiorna", "menu|prezzi")])
    return _kb(righe)


def msg_prezzi(cfg):
    try:
        precarica_azioni(cfg)
    except Exception as e:
        log.warning("TradingView: %s", e)
    gruppi = {"crypto": ("🪙 CRYPTO", []), "azione": ("📈 AZIONI", []), "materia": ("🥇 MATERIE PRIME", [])}
    for sym, info in cfg["lista"].items():
        try:
            d = dati(sym, info, cfg)
            gruppi[d["classe"]][1].append(riga_prezzo(sym, d))
        except Exception as e:
            gr = "crypto" if info["tipo"] == "crypto" else "azione"
            gruppi[gr][1].append(f"{sym[:8]:<8} errore: {str(e)[:18]}")
    out = [f"💰 <b>Prezzi</b> · {now().strftime('%d/%m %H:%M')}"]
    for titolo, righe in gruppi.values():
        if righe:
            out.append(f"\n<b>{titolo}</b>\n" + pre(righe))
    out.append("\n👇 Tocca un simbolo per scheda, compra/vendi e grafico")
    return "\n".join(out)


def msg_portafoglio(chiave, cfg, pf_all):
    pf = pf_all[chiave]
    cache = {}
    righe = []
    for sym, p in pf["pos"].items():
        info = cfg["lista"].get(sym) or {"tipo": "crypto" if p["classe"] == "crypto" else "azione"}
        try:
            d = dati(sym, info, cfg)
            cache[sym] = d
            v = valuta_pos(p, d)
            righe.append(f"{sym[:8]:<8} {fmt_eur(v['valore']):>10} {fmt_eur(v['pnl'], True):>10}")
        except Exception:
            righe.append(f"{sym[:8]:<8} {fmt_eur(p['costo_eur']):>10}     n/d")
    tot = valore_pf(pf, cache)
    rend = (tot - pf["iniziale"]) / pf["iniziale"] * 100
    testa = [f"Valore totale {fmt_eur(tot):>12}",
             f"Rendimento    {fmt_eur(tot - pf['iniziale'], True):>12}",
             f"              {freccia(rend):>12}",
             f"Liquidità     {fmt_eur(pf['cassa']):>12}",
             f"Costi pagati  {fmt_eur(pf['costi_tot']):>12}"]
    testo = f"💼 <b>{NOMI_PF[chiave]}</b>\n" + pre(testa)
    if righe:
        testo += "\n<b>Posizioni aperte</b>\n" + pre([f"{'':8} {'valore':>10} {'P&L':>10}"] + righe)
    else:
        testo += "\nNessuna posizione aperta."
    if chiave != "man":
        testo += f"\n<i>{STRATEGIE[chiave]['regola']}</i>"
    kb = [[(("• " if k == chiave else "") + n.split()[0] if k == "man" else
            ("• " if k == chiave else "") + STRATEGIE[k]["nome"], f"pf|{k}") for k, n in NOMI_PF.items()]]
    if chiave == "man" and pf["pos"]:
        kb.append([(s[:10], f"x|{s}") for s in list(pf["pos"])[:4]])
    kb.append([("📜 Storico", f"h|{chiave}"), ("📈 Grafico", "g|_pf"), ("📊 Report", "menu|report")])
    return testo, _kb(kb)


def msg_storico(chiave, pf_all):
    st = [t for t in pf_all[chiave]["storico"] if t["tipo"] == "vendi"][-12:]
    if not st:
        return f"📜 <b>{NOMI_PF[chiave]}</b>\nNessuna operazione chiusa finora."
    r = []
    for t in reversed(st):
        dt = datetime.fromtimestamp(t["t"], TZ).strftime("%d/%m") if TZ else \
            datetime.fromtimestamp(t["t"]).strftime("%d/%m")
        e = "✅" if t["pnl"] >= 0 else "❌"
        r.append(f"{e}{dt} {t['sym'][:7]:<7} {fmt_eur(t['pnl'], True):>9} {t['motivo'].replace('fine giornata', 'fine gg')[:7]}")
    return f"📜 <b>{NOMI_PF[chiave]}</b> · ultime chiusure\n" + pre(r)


def msg_report(cfg, pf_all):
    out = ["📊 <b>Report simulazione</b>"]
    cache = {}
    for sym, info in cfg["lista"].items():
        try:
            cache[sym] = dati(sym, info, cfg)
        except Exception:
            pass
    for k, nome in NOMI_PF.items():
        pf = pf_all[k]
        tot = valore_pf(pf, cache)
        chiuse = [t for t in pf["storico"] if t["tipo"] == "vendi"]
        vinte = [t for t in chiuse if t["pnl"] > 0]
        giorni = (time.time() - pf.get("creato", time.time())) / 86400
        r = [f"Valore      {fmt_eur(tot):>12}",
             f"Rendimento  {freccia((tot - pf['iniziale']) / pf['iniziale'] * 100):>12}",
             f"Operazioni  {len(chiuse):>12}",
             f"Vincenti    {(f'{len(vinte) / len(chiuse) * 100:.0f}%' if chiuse else 'n/d'):>12}",
             f"Costi       {fmt_eur(pf['costi_tot']):>12}",
             f"Aperte      {len(pf['pos']):>12}"]
        if chiuse:
            best = max(chiuse, key=lambda t: t["pnl"])
            worst = min(chiuse, key=lambda t: t["pnl"])
            r.append(f"Migliore    {best['sym'][:6]:>6} {fmt_eur(best['pnl'], True):>8}")
            r.append(f"Peggiore    {worst['sym'][:6]:>6} {fmt_eur(worst['pnl'], True):>8}")
        out.append(f"\n<b>{nome}</b> · {giorni:.0f} giorni\n" + pre(r))
    out.append("\n<i>Rendimenti passati simulati: non garantiscono risultati futuri.</i>")
    return "\n".join(out)


def msg_strategie(cfg):
    sim = cfg["simulatore"]
    r = ["📢 <b>Strategie automatiche</b>",
         f"Ognuna ha un portafoglio finto da {fmt_eur(sim['capitale'])} e investe "
         f"{fmt_eur(sim['importo_strategie'])} a segnale, con gli stessi costi eToro del tuo.\n"]
    for k, s in STRATEGIE.items():
        r.append(f"🤖 <b>{s['nome']}</b>\n{s['regola']}\n")
    r.append(f"Notifiche segnali: <b>{'attive' if sim['notifica_segnali'] else 'spente'}</b>")
    g = cfg["giornaliero"]
    r.append(f"Chiusura giornaliera: <b>{'attiva' if g['attivo'] else 'spenta'}</b> "
             f"(Milano {g['milano']}, USA {g['usa']}, crypto {g['crypto']})")
    kb = _kb([[("🔕 Spegni notifiche" if sim["notifica_segnali"] else "🔔 Accendi notifiche", "sig|toggle"),
               ("🔔 Chiusura giornaliera", "gio|menu")],
              [(STRATEGIE[k]["nome"], f"pf|{k}") for k in STRATEGIE], [("📉 Crolli in apertura", "cr|")]])
    return "\n".join(r), kb


# ================================================================= grafici (quickchart.io)
def _quickchart(config, w=800, h=450):
    r = requests.post("https://quickchart.io/chart", timeout=30,
                      json={"chart": config, "width": w, "height": h, "format": "png",
                            "backgroundColor": "white", "version": "2"})
    r.raise_for_status()
    return r.content


def _etichette(ts_list):
    f = (lambda t: datetime.fromtimestamp(t, TZ)) if TZ else datetime.fromtimestamp
    return [f(t).strftime("%d/%m %Hh") for t in ts_list]


def _riduci(serie, n=120):
    if len(serie) <= n:
        return serie
    passo = len(serie) / n
    return [serie[int(i * passo)] for i in range(n)] + [serie[-1]]


def grafico_portafogli(pf_all):
    colori = {"man": "#1f77b4", "rsi": "#ff7f0e", "trend": "#2ca02c"}
    base = max((pf_all[k]["equity"] for k in NOMI_PF), key=len)
    base = _riduci(base)
    if len(base) < 2:
        return None
    ts = [t for t, _ in base]
    datasets = []
    for k, nome in NOMI_PF.items():
        eq = pf_all[k]["equity"]
        vals = []
        for t in ts:  # valore più vicino nel tempo
            v = None
            for tt, vv in eq:
                if tt <= t + 60:
                    v = vv
                else:
                    break
            vals.append(round(v, 2) if v is not None else None)
        datasets.append({"label": nome, "data": vals, "fill": False, "borderColor": colori[k],
                         "pointRadius": 0, "borderWidth": 2})
    iniziale = pf_all["man"]["iniziale"]
    datasets.append({"label": "Capitale iniziale", "data": [iniziale] * len(ts), "fill": False,
                     "borderColor": "#999", "borderDash": [5, 5], "pointRadius": 0, "borderWidth": 1})
    cfgc = {"type": "line", "data": {"labels": _etichette(ts), "datasets": datasets},
            "options": {"title": {"display": True, "text": "Valore portafogli simulati (€)"},
                        "legend": {"position": "bottom"},
                        "scales": {"xAxes": [{"ticks": {"maxTicksLimit": 8}}]}}}
    return _quickchart(cfgc)


def grafico_simbolo(sym, cfg, pf_all):
    info = cfg["lista"][sym]
    if info["tipo"] == "crypto":
        pair = sym if sym.endswith("USDT") else sym + "USDT"
        serie = klines(pair, "1h", 168)  # ultima settimana
    else:
        serie = [tuple(x) for x in pf_all["prezzi"].get(sym, [])]
    serie = _riduci(serie, 150)
    if len(serie) < 2:
        return None
    ts = [t for t, _ in serie]
    compra_pt = [None] * len(ts)
    vendi_pt = [None] * len(ts)
    for k in NOMI_PF:
        for op in pf_all[k]["storico"]:
            if op["sym"] != sym or op["t"] < ts[0] - 3600:
                continue
            i = min(range(len(ts)), key=lambda j: abs(ts[j] - op["t"]))
            (compra_pt if op["tipo"] == "compra" else vendi_pt)[i] = op["prezzo"]
    datasets = [{"label": sym, "data": [round(p, 4) for _, p in serie], "fill": False,
                 "borderColor": "#1f77b4", "pointRadius": 0, "borderWidth": 2},
                {"label": "Acquisti", "data": compra_pt, "showLine": False, "pointRadius": 7,
                 "pointStyle": "triangle", "backgroundColor": "#2ca02c", "borderColor": "#2ca02c"},
                {"label": "Vendite", "data": vendi_pt, "showLine": False, "pointRadius": 7,
                 "pointStyle": "rectRot", "backgroundColor": "#d62728", "borderColor": "#d62728"}]
    p = pf_all["man"]["pos"].get(sym)
    if p:
        stop, target, trail, eff = livelli(p)
        for val, nome, col in ((eff, "Stop", "#d62728"), (target, "Target", "#2ca02c")):
            if val:
                datasets.append({"label": nome, "data": [round(val, 4)] * len(ts), "fill": False,
                                 "borderColor": col, "borderDash": [6, 4], "pointRadius": 0,
                                 "borderWidth": 1})
    cfgc = {"type": "line", "data": {"labels": _etichette(ts), "datasets": datasets},
            "options": {"title": {"display": True, "text": f"{sym} · prezzo e operazioni simulate"},
                        "legend": {"position": "bottom"},
                        "scales": {"xAxes": [{"ticks": {"maxTicksLimit": 8}}]}}}
    return _quickchart(cfgc)


# ================================================================= controlli periodici
def _chiudi_auto(pf_all, chiave, sym, d, cfg, motivo):
    rec = vendi(pf_all, chiave, sym, d, cfg, motivo)
    if chiave == "man" or cfg["simulatore"]["notifica_segnali"]:
        send(msg_vendita(rec, chiave, sym), _kb([[("📈 Grafico", f"g|{sym}"), ("💼 Portafoglio", f"pf|{chiave}")]]))


def gestisci_posizioni(sym, d, cfg, pf_all):
    """Stop loss / target / trailing su tutti i portafogli."""
    for k in NOMI_PF:
        p = pf_all[k]["pos"].get(sym)
        if not p:
            continue
        p["max"] = max(p["max"], d["prezzo"])
        stop, target, trail, _ = livelli(p)
        if stop and d["prezzo"] <= stop:
            _chiudi_auto(pf_all, k, sym, d, cfg, "stop")
        elif trail and d["prezzo"] <= trail:
            _chiudi_auto(pf_all, k, sym, d, cfg, "trailing")
        elif target and d["prezzo"] >= target:
            _chiudi_auto(pf_all, k, sym, d, cfg, "target")


def strategie(sym, d, s, cfg, pf_all, agisci=True, st=None):
    """Segnali delle strategie automatiche (servono 2 controlli per vedere un incrocio).
    Con agisci=False aggiorna solo lo stato degli indicatori (mercato fermo)."""
    sim = cfg["simulatore"]
    importo = sim["importo_strategie"]
    segnali = []
    # --- Rimbalzo RSI
    r_prev, r_now = s.get("rsi_prev"), d.get("rsi")
    if r_prev is not None and r_now is not None and r_prev < 30 <= r_now:
        segnali.append(("rsi", "compra", f"RSI 1h risalito da {r_prev:.0f} a {r_now:.0f}"))
    if r_now is not None:
        s["rsi_prev"] = r_now
    # --- Trend EMA20/SMA50
    if d.get("ema20") and d.get("sma50"):
        sopra = d["ema20"] > d["sma50"]
        prev = s.get("trend_prev")
        if prev is False and sopra:
            segnali.append(("trend", "compra", "EMA20 ha superato la SMA50 (inizio trend rialzista)"))
        elif prev is True and not sopra:
            segnali.append(("trend", "vendi", "EMA20 è scesa sotto la SMA50 (fine trend)"))
        s["trend_prev"] = sopra
    if not agisci:
        return
    for k, azione, motivo in segnali:
        strat = STRATEGIE[k]
        pf = pf_all[k]
        try:
            gr = "crypto" if d["classe"] == "crypto" else ("milano" if d["valuta"] == "€" else "usa")
            if azione == "compra" and cfg["giornaliero"].get("attivo") and chiuso_oggi(gr, st or {}):
                continue  # giornata già chiusa per questo mercato
            if azione == "compra" and sym not in pf["pos"] and pf["cassa"] >= importo:
                p, dett = compra(pf_all, k, sym, importo, d, cfg, strat["stop"], strat["target"],
                                 strat["trailing"], motivo="segnale")
                if sim["notifica_segnali"]:
                    send(f"📢 <b>SEGNALE ACQUISTO · {sym}</b>\n🤖 {strat['nome']}: {motivo}\n" +
                         pre([f"Prezzo {fmt(d['prezzo']):>12} {d['valuta']}"]) +
                         f"\nLa strategia ha comprato {fmt_eur(importo)} (simulato).\nSe vuoi seguirla col tuo portafoglio:",
                         _kb([[("🟢 Compra 100 €", f"b|{sym}|100"), ("🔍 Scheda", f"x|{sym}")]]))
            elif azione == "vendi" and sym in pf["pos"]:
                _chiudi_auto(pf_all, k, sym, d, cfg, "segnale")
                if sim["notifica_segnali"] and sym in pf_all["man"]["pos"]:
                    send(f"📢 <b>SEGNALE USCITA · {sym}</b>\n🤖 {strat['nome']}: {motivo}\n"
                         "Hai questo titolo nel tuo portafoglio.",
                         _kb([[("🔴 Vendi tutto", f"s|{sym}"), ("🔍 Scheda", f"x|{sym}")]]))
        except Exception as e:
            log.warning("strategia %s %s: %s", k, sym, e)


def controlla(cfg, st, pf_all):
    cool = cfg["cooldown_minuti"] * 60
    fai_azioni = time.time() - st.get("t_azioni", 0) >= cfg.get("intervallo_azioni_minuti", 5) * 60 - 5
    if fai_azioni:
        st["t_azioni"] = time.time()
        try:
            precarica_azioni(cfg)
        except Exception as e:
            log.warning("TradingView: %s", e)
    cache = {}
    for sym, info in list(cfg["lista"].items()):
        elabora_coda(cfg, st, pf_all)  # i tuoi tocchi hanno la precedenza sui prezzi
        if sym not in cfg["lista"]:
            continue
        s = st.setdefault("simboli", {}).setdefault(sym, {})
        if info["tipo"] == "azione" and not fai_azioni:
            continue
        try:
            d = dati(sym, info, cfg)
        except Exception as e:
            s["errori"] = s.get("errori", 0) + 1
            log.warning("%s: errore dati %s", sym, e)
            if s["errori"] == 3:
                send(f"⚠️ Non riesco a leggere i dati di <b>{sym}</b> da 3 controlli.\n"
                     f"<code>{str(e)[:120]}</code>")
            continue
        s["errori"] = 0
        p, v = d["prezzo"], d["valuta"]
        if p is None:
            continue
        cache[sym] = d
        if d["aperto"] is None:  # azioni: aperto se il prezzo si è mosso dall'ultimo controllo
            prima = (s.get("ultimo") or {}).get("prezzo")
            d["aperto"] = prima is not None and prima != p

        # 1) soglie di prezzo
        for lato in ("sopra", "sotto"):
            soglia = info.get(lato)
            key = f"scattato_{lato}"
            if soglia is None:
                s.pop(key, None)
                continue
            hit, reset = (p >= soglia, p < soglia * 0.99) if lato == "sopra" else (p <= soglia, p > soglia * 1.01)
            if hit and not s.get(key):
                send(f"{'🚀' if lato == 'sopra' else '📉'} <b>{sym}</b> {lato} {fmt(soglia)} {v}\n" +
                     pre([f"Prezzo {fmt(p):>12} {v}", f"Oggi   {freccia(d['var_giorno']):>12}"]),
                     _kb([[("🔍 Scheda", f"x|{sym}"), ("📈 Grafico", f"g|{sym}")]]))
                s[key] = True
            elif reset:
                s[key] = False

        # 2) variazioni veloci
        lim = cfg["variazione_pct"].get("crypto" if info["tipo"] == "crypto" else "azione", 3.0)
        if d["aperto"] and d["var_1h"] is not None and abs(d["var_1h"]) >= lim:
            if time.time() - s.get("t_var", 0) >= cool:
                send(f"⚡ <b>{sym}</b> {freccia(d['var_1h'])} nell'ultima ora\n" +
                     pre([f"Prezzo {fmt(p):>12} {v}"]), _kb([[("🔍 Scheda", f"x|{sym}")]]))
                s["t_var"] = time.time()

        # 3) RSI
        r = cfg["rsi"]
        if r["attivo"] and d["rsi"] is not None:
            zona = "basso" if d["rsi"] <= r["basso"] else "alto" if d["rsi"] >= r["alto"] else "neutro"
            prec = s.get("zona_rsi")
            if zona != "neutro" and prec is not None and zona != prec:
                testo = "è sceso molto in fretta 🔻" if zona == "basso" else "è salito molto in fretta 🔺"
                send(f"📊 <b>{sym}</b> {testo}\nSolo informazione: non è un segnale.\n" + pre([f"RSI 1h {d['rsi']:>10.0f}", f"Prezzo {fmt(p):>10} {v}"]),
                     _kb([[("🔍 Scheda", f"x|{sym}")]]))
            s["zona_rsi"] = zona

        # 4) simulatore: stop/target e strategie (solo se il prezzo è "vivo")
        try:
            gestisci_posizioni(sym, d, cfg, pf_all)
            strategie(sym, d, s, cfg, pf_all, agisci=bool(d["aperto"]), st=st)
        except Exception:
            log.exception("simulatore %s", sym)
        s["ultimo"] = {"prezzo": p, "ora": now().strftime("%H:%M")}
    st["ultimo_controllo"] = now().strftime("%d/%m %H:%M")
    foto_oraria(st, pf_all, cache)
    save_json(CONFIG_FILE, cfg)
    save_json(PF_FILE, pf_all)


def foto_oraria(st, pf_all, cache):
    """Ogni ora salva valore dei portafogli e prezzi (per grafici e report)."""
    if time.time() - st.get("t_foto", 0) < 3600 - 60:
        return
    st["t_foto"] = time.time()
    t = int(time.time())
    for sym, d in cache.items():
        serie = pf_all["prezzi"].setdefault(sym, [])
        serie.append([t, d["prezzo"]])
        del serie[:-24 * 45]
    for k in NOMI_PF:
        pf = pf_all[k]
        dati_pf = {s: cache[s] for s in pf["pos"] if s in cache}
        pf["equity"].append([t, round(valore_pf(pf, dati_pf), 2)])
        del pf["equity"][:-24 * 60]


GRUPPI = {"milano": "🇮🇹 Borsa di Milano", "usa": "🇺🇸 Borse USA e materie prime", "crypto": "🪙 Crypto"}


def gruppo_pos(p):
    if p["classe"] == "crypto":
        return "crypto"
    return "milano" if p["valuta"] == "€" else "usa"


def chiuso_oggi(gruppo, st):
    return st.get("chiusura", {}).get(gruppo) == now().strftime("%Y-%m-%d")


def forse_chiusura(cfg, st, pf_all):
    g = cfg["giornaliero"]
    if not g.get("attivo"):
        return
    n = now()
    oggi = n.strftime("%Y-%m-%d")
    for gruppo in GRUPPI:
        try:
            hh, mm = map(int, g[gruppo].split(":"))
        except Exception:
            continue
        ora = n.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if n < ora or chiuso_oggi(gruppo, st):
            continue
        st.setdefault("chiusura", {})[gruppo] = oggi
        chiudi_gruppo(gruppo, cfg, pf_all, st)


def chiudi_gruppo(gruppo, cfg, pf_all, st):
    """Vende tutte le posizioni del gruppo e manda il resoconto della giornata."""
    oggi0 = now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    try:
        precarica_azioni(cfg)
    except Exception as e:
        log.warning("TradingView: %s", e)
    righe_pf = []
    for k, nome in NOMI_PF.items():
        pf = pf_all[k]
        for sym in [x for x, p in pf["pos"].items() if gruppo_pos(p) == gruppo]:
            info = cfg["lista"].get(sym) or {"tipo": "crypto" if gruppo == "crypto" else "azione"}
            try:
                vendi(pf_all, k, sym, dati(sym, info, cfg), cfg, "fine giornata")
            except Exception as e:
                log.warning("chiusura %s %s: %s", k, sym, e)
                send(f"⚠️ Non riesco a chiudere {sym} ({nome}): {str(e)[:80]}")
        chiuse = [t for t in pf["storico"] if t["tipo"] == "vendi" and t["t"] >= oggi0 and
                  gruppo_pos({"classe": t.get("classe", "azione"), "valuta": t.get("valuta", "$")}) == gruppo]
        if not chiuse:
            continue
        pnl = sum(t["pnl"] for t in chiuse)
        costi = sum(t["costi_totali"] for t in chiuse)
        vinte = sum(1 for t in chiuse if t["pnl"] > 0)
        dett = [f"{('✅' if t['pnl'] >= 0 else '❌')}{t['sym'][:7]:<7} {fmt_eur(t['pnl'], True):>9} {t['motivo'].replace('fine giornata', 'fine gg')[:8]}"
                for t in chiuse]
        righe_pf.append(f"\n<b>{nome}</b>\n" + pre(
            dett + ["─────────────────────────",
                    f"Totale giorno {fmt_eur(pnl, True):>11}",
                    f"Vincenti      {vinte}/{len(chiuse):<10}",
                    f"Costi pagati  {fmt_eur(costi):>11}",
                    f"Liquidità     {fmt_eur(pf['cassa']):>11}"]))
    save_json(PF_FILE, pf_all)
    if righe_pf:
        send(f"🔔 <b>Chiusura giornata</b> · {GRUPPI[gruppo]}\nTutte le posizioni sono state vendute (simulato)." +
             "".join(righe_pf), _kb([[("📊 Report", "menu|report"), ("📈 Grafico", "g|_pf")]]))


def riepilogo(cfg, pf_all):
    testo = msg_prezzi(cfg).replace("💰 <b>Prezzi</b>", "🌙 <b>Riepilogo</b>")
    testo = testo.replace("\n👇 Tocca un simbolo per scheda, compra/vendi e grafico", "")
    pf = pf_all["man"]
    cache = {}
    for sym in pf["pos"]:
        try:
            cache[sym] = dati(sym, cfg["lista"][sym], cfg)
        except Exception:
            pass
    tot = valore_pf(pf, cache)
    testo += f"\n\n💼 Il tuo portafoglio: <b>{fmt_eur(tot)}</b> ({freccia((tot - pf['iniziale']) / pf['iniziale'] * 100)})"
    a = pf_all.get("fx", {}).get("man")
    if a:
        tot = fx_totale(a, fx_prezzi(list(a["pos"])) if a["pos"] else {})
        testo += f"\n💱 Conto Forex: <b>{fmt_eur(tot)}</b> ({freccia((tot / a['iniziale'] - 1) * 100)})"
    return testo


def forse_riepilogo(cfg, st, pf_all):
    try:
        hh, mm = map(int, cfg["ora_riepilogo"].split(":"))
    except Exception:
        return
    n = now()
    target = n.replace(hour=hh, minute=mm, second=0, microsecond=0)
    oggi = n.strftime("%Y-%m-%d")
    if target <= n < target + timedelta(hours=1) and st.get("riepilogo_del") != oggi:
        st["riepilogo_del"] = oggi
        send(riepilogo(cfg, pf_all), _kb([[("💼 Portafoglio", "pf|man"), ("📊 Report", "menu|report")]]))


# ================================================================= analisi del mattino (da Google Doc)
def documento(cfg):
    """Testo del Google Doc in cui Claude scrive analisi e giudizi."""
    r = requests.get(f"https://docs.google.com/document/d/{cfg['analisi_doc']}/export",
                     params={"format": "txt", "t": int(time.time())}, timeout=30, headers=UA)
    r.raise_for_status()
    return r.content.decode("utf-8-sig", "replace").replace("\r", "")


def analisi_leggi(cfg):
    """Ritorna (data, testo, [(simbolo, lato), ...]) dall'ultima analisi pubblicata, o None se non è completa."""
    m = re.search(r"===ANALISI (\d{4}-\d\d-\d\d)===\s*(.*?)\s*===FINE===", documento(cfg), re.S)
    if not m:
        return None
    righe, prev = [], []
    for riga in m.group(2).split("\n"):
        q = [x.strip() for x in riga.split("|")]
        if q[0] == "PREVISIONE" and len(q) >= 4:
            sym, lato = q[1].upper().replace("/", ""), 1 if q[2].upper() == "SALE" else -1
            righe.append(f"{'📈' if lato > 0 else '📉'} <b>{html.escape(q[1])} {'sale' if lato > 0 else 'scende'}</b>: "
                         f"{html.escape(' '.join(q[3:]))}")
            prev.append((sym, lato))
        elif riga.strip() and riga.strip() == riga.strip().upper() and len(riga.strip()) < 40 and riga.strip()[0].isalpha():
            righe.append(f"<b>{html.escape(riga.strip().capitalize())}</b>")
        else:
            righe.append(html.escape(riga.rstrip()))
    return m.group(1), re.sub(r"\n{3,}", "\n\n", "\n".join(righe))[:3500], prev


def analisi_invia(a, cfg):
    data, testo, prev = a
    kb = []
    for sym, lato in prev[:4]:
        if sym in cfg["forex"]["coppie"]:
            kb.append([(f"✋ Prova: {fx_nome(sym)} {'sale' if lato > 0 else 'scende'}", f"fn|{sym}|{lato}")])
        elif lato > 0 and sym in cfg["lista"]:
            kb.append([(f"🔍 Apri la scheda di {sym}", f"x|{sym}")])
    g = datetime.strptime(data, "%Y-%m-%d").strftime("%d/%m")
    send(f"🌅 <b>Analisi mercati · {g}</b>\n\n{testo}\n\n<i>Ipotesi da provare con soldi finti.</i>",
         _kb(kb + [[("💱 Forex", "fh|")]]))


def forse_analisi(cfg, st):
    """Ogni 10 minuti guarda se c'è un'analisi nuova e la manda una volta sola."""
    if not cfg.get("analisi_doc") or time.time() - st.get("t_analisi", 0) < 600:
        return
    st["t_analisi"] = time.time()
    try:
        a = analisi_leggi(cfg)
    except Exception as e:
        log.warning("analisi: %s", e)
        return
    if a and a[0] > st.get("analisi_del", ""):
        st["analisi_del"] = a[0]
        analisi_invia(a, cfg)


def cmd_analisi(testo, cfg, st):
    m = re.search(r"docs\.google\.com/document/(?:u/\d+/)?d/([\w-]{20,})", testo)
    if m:
        vecchio, cfg["analisi_doc"] = cfg.get("analisi_doc"), m.group(1)
    if not cfg.get("analisi_doc"):
        send("🌅 Non è ancora collegata. Incolla qui il link del documento con le analisi.")
        return
    try:
        a = analisi_leggi(cfg)
    except Exception as e:
        a = None
        log.warning("analisi: %s", e)
    if not a:
        if m:
            cfg["analisi_doc"] = vecchio
        send("❌ Non riesco a leggere l'analisi" + (": controlla che il link sia quello giusto." if m else ", riprova più tardi."))
        return
    if m:
        save_json(CONFIG_FILE, cfg)
        send("✅ <b>Analisi collegata</b>\nD'ora in poi ti arriva qui ogni mattina. Ecco l'ultima:")
    st["analisi_del"] = a[0]
    analisi_invia(a, cfg)


# ================================================================= crolli in apertura (simulato)
CR_VOCI = {"ESAGERATO": "esagerato", "GIUSTIFICATO": "giustificato", "": "non noto"}


def cr_giudizi(cfg, oggi):
    """{titolo: (ESAGERATO|GIUSTIFICATO, motivo)} scritti da Claude per oggi; None se non ci sono ancora."""
    if not cfg.get("analisi_doc"):
        return None
    m = re.search(rf"===CROLLI {oggi}===\s*(.*?)\s*===FINECROLLI===", documento(cfg), re.S)
    if not m:
        return None
    out = {}
    for riga in m.group(1).split("\n"):
        q = [x.strip() for x in riga.split("|")]
        if q[0] == "GIUDIZIO" and len(q) >= 4 and q[2].upper() in ("ESAGERATO", "GIUSTIFICATO"):
            out[q[1].upper()] = (q[2].upper(), " ".join(q[3:])[:400])
    return out


def cr_prezzi(titoli):
    """{ticker: (apertura, prezzo, chiusura precedente)}"""
    out = {}
    r = requests.post("https://scanner.tradingview.com/global/scan", timeout=20, headers=TV_HEADERS,
                      data=json.dumps({"symbols": {"tickers": titoli, "query": {"types": []}},
                                       "columns": ["open", "close", "change"]}))
    r.raise_for_status()
    for x in r.json().get("data") or []:
        o, c, ch = (x.get("d") or [None] * 3)[:3]
        if o and c and ch is not None and ch > -99:
            out[x["s"]] = (o, c, c / (1 + ch / 100))
    return out


def cr_chiudi(x, prezzo, cfg):
    """Calcola il risultato con i costi eToro e con un broker quasi senza commissioni."""
    d = {"prezzo": x["entrata"], "valuta": "$", "classe": "azione"}
    imp = x["importo"]
    fx_ora, qta = eurusd(), _costi_acquisto(imp, d, cfg)[0]
    x.update(uscita=prezzo, chiusa=time.time(), lordo=(prezzo / x["entrata"] - 1) * 100,
             etoro=_ricavo_vendita(qta, {**d, "prezzo": prezzo}, cfg)[0] - imp,
             basso=imp * (prezzo / x["entrata"] * x["fx"] / fx_ora - 1) - imp * cfg["crolli"]["costo_basso_pct"] / 100)


def cr_segnale(x, cfg):
    nome = x["tv"].split(":")[1]
    x["avvisato"] = True
    r = [f"Ieri ha chiuso {fmt(x['prec']):>10} $", f"Oggi ha aperto {fmt(x['apertura']):>10} $  {freccia(x['gap'], 1)}",
         f"Adesso         {fmt(x['entrata']):>10} $"]
    fine = "La sera si chiude tutto alle " + cfg["giornaliero"]["usa"] + "." if cfg["giornaliero"].get("attivo") else \
        "⚠️ La chiusura giornaliera è spenta: se compri, ricordati di vendere stasera."
    send(f"📢 <b>SEGNALE · 🟢 COMPRA {nome}</b>\n📉 È crollato in apertura e il calo sembra <b>esagerato</b>.\n" + pre(r) +
         f"\n📰 {html.escape(x['motivo'])}\n\n{fine} Soldi finti.",
         _kb([[(f"🟢 {i} €", f"cb|{x['tv']}|{i}") for i in (50, 100, 200)], [("🚫 Ignora", "cn|")]]))


def cr_controlla(cfg, st, pf_all):
    f = cfg["crolli"]
    if not f["attivo"] or TZ_NY is None:
        return
    n = datetime.fromtimestamp(time.time(), TZ_NY)
    ora, oggi = n.hour * 60 + n.minute, n.strftime("%Y-%m-%d")
    casi = pf_all.setdefault("crolli", [])
    aperti = [x for x in casi if "uscita" not in x]
    s = st.setdefault("crolli", {})
    # chiusura: 10 minuti prima della fine della borsa USA, o appena possibile se il bot era spento
    da_chiudere = [x for x in aperti if x["giorno"] < oggi or ora >= 15 * 60 + 50]
    if da_chiudere:
        pr = cr_prezzi([x["tv"] for x in da_chiudere])
        for x in da_chiudere:
            if x["tv"] in pr:
                cr_chiudi(x, pr[x["tv"]][1], cfg)
                if x.get("avvisato"):
                    send(f"🔔 <b>{x['tv'].split(':')[1]}</b> · com'è finito il segnale di oggi\n" + pre(
                        [f"Dall'ingresso    {freccia(x['lordo']):>9}", f"Con costi eToro {fmt_eur(x['etoro'], True):>10}",
                         f"Con costi bassi {fmt_eur(x['basso'], True):>10}"]) + "\nConto automatico, 100 € finti.",
                        _kb([[("📉 Tutti i risultati", "cr|")]]))
        save_json(PF_FILE, pf_all)
    if n.weekday() > 4:
        return
    # prima dell'apertura: memorizza l'apertura di ieri, per riconoscere quando arriva quella di oggi
    if 8 * 60 <= ora < 9 * 60 + 28:
        if s.get("giorno") != oggi:
            s.update(giorno=oggi, ieri={k: v[0] for k, v in cr_prezzi(f["titoli"]).items()}, visti=[])
        return
    if s.get("giorno") != oggi or not 9 * 60 + 32 <= ora <= 11 * 60:
        return
    nuovi = [t for t in f["titoli"] if t in s["ieri"] and t not in s["visti"]]
    if nuovi and ora <= 10 * 60 + 30:
        for t, (ap, prezzo, prec) in cr_prezzi(nuovi).items():
            if ap == s["ieri"][t]:
                continue  # è ancora il prezzo di ieri
            s["visti"].append(t)
            gap = (ap / prec - 1) * 100
            if -40 < gap <= f["soglia"]:
                casi.append({"tv": t, "giorno": oggi, "gap": gap, "apertura": ap, "prec": prec, "entrata": prezzo,
                             "fx": eurusd(), "importo": f["importo"], "t": time.time(), "giudizio": "", "motivo": ""})
                s["t_giudizi"] = 0
        save_json(PF_FILE, pf_all)
    # giudizio sulle notizie: se è in ritardo riprova ogni 3 minuti fino alle 11 di New York
    attesa = [x for x in casi if x["giorno"] == oggi and "uscita" not in x and not x["giudizio"]]
    if attesa and time.time() - s.get("t_giudizi", 0) >= 180:
        s["t_giudizi"] = time.time()
        g = cr_giudizi(cfg, oggi) or {}
        for x in attesa:
            v = g.get(x["tv"].split(":")[1])
            if v:
                x["giudizio"], x["motivo"] = v
                if v[0] == "ESAGERATO":
                    cr_segnale(x, cfg)
        save_json(PF_FILE, pf_all)


def cr_msg(cfg, st, pf_all):
    f, casi = cfg["crolli"], pf_all.get("crolli", [])
    out = ["📉 <b>Crolli in apertura</b>\nSe un'azione USA apre a " + fmt(f["soglia"], 0) +
           "% o peggio, a volte in giornata recupera. Prima dell'apertura Claude legge le notizie e dice se il calo è "
           "esagerato o giustificato. <b>Ti avviso solo se è esagerato.</b>"]
    chiusi = [x for x in casi if "uscita" in x]
    r = [f"{'':14}{'casi':>5}{'eToro':>9}{'bassi':>9}"]
    for nome, q in (("Tutti", chiusi), ("Esagerati", [x for x in chiusi if x["giudizio"] == "ESAGERATO"]),
                    ("Giustificati", [x for x in chiusi if x["giudizio"] == "GIUSTIFICATO"])):
        r.append(f"{nome:<14}{len(q):>5}{fmt(sum(x['etoro'] for x in q), 2):>9}{fmt(sum(x['basso'] for x in q), 2):>9}")
    out.append("\n<b>Risultati in € (100 € finti per caso)</b>\n" + pre(r) +
               "\n<i>eToro = con le sue commissioni. Bassi = con un broker quasi gratis.</i>")
    if len(chiusi) < 30:
        out.append(f"Con meno di 30 casi è presto per giudicare ({len(chiusi)} finora).")
    ult = [f"{x['giorno'][8:]}/{x['giorno'][5:7]} {x['tv'].split(':')[1]:<5} {fmt(x['gap'], 1):>5}% "
           f"{freccia(x['lordo'], 1) if 'uscita' in x else 'aperto':<7} {CR_VOCI[x['giudizio']]}" for x in casi[-6:][::-1]]
    if ult:
        out.append("\n<b>Ultimi casi</b>\n" + pre(ult))
    if not cfg.get("analisi_doc"):
        out.append("\n⚠️ Manca il collegamento con le analisi: senza, non ricevi segnali. Incolla qui il link del documento.")
    out.append("\n<b>Prova su dati veri</b> (10 titoli, 3 anni, senza leggere le notizie): 96 casi, +0,9% in media, "
               "ma solo +0,4% nel 2026. I costi eToro su 100 € sono circa il 3,4%.")
    return "\n".join(out), _kb([[("🔕 Spegni" if f["attivo"] else "🔔 Accendi", "ct|"), ("📢 Strategie", "cs|")]])


# ================================================================= aggiornamento da GitHub
FLAG_PROVA = os.path.join(BASE, ".in_prova")


def _vers_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def scarica_ultima():
    """Scarica bot.py da GitHub e ritorna (versione, novità, testo)."""
    r = requests.get(f"{REPO_RAW}/bot.py", params={"t": int(time.time())}, timeout=30, headers=UA)
    r.raise_for_status()
    testo = r.text
    m = re.search(r'^VERSIONE = "([^"]+)"', testo, re.M)
    if not m or "def main():" not in testo:
        raise ValueError("il file scaricato non sembra il bot")
    compile(testo, "bot.py", "exec")  # controllo: niente errori di sintassi
    n = re.search(r'^NOVITA = "([^"]*)"', testo, re.M)
    return m.group(1), (n.group(1) if n else ""), testo


def aggiorna(forza=False):
    try:
        ver, novita, testo = scarica_ultima()
    except Exception as e:
        send(f"❌ Aggiornamento non riuscito: {str(e)[:120]}")
        return
    if not forza and _vers_tuple(ver) <= _vers_tuple(VERSIONE):
        send(f"✅ Hai già l'ultima versione (<b>{VERSIONE}</b>).")
        return
    me = os.path.abspath(__file__)
    with open(me) as f:
        vecchio = f.read()
    with open(me + ".bak", "w") as f:
        f.write(vecchio)
    with open(me + ".new", "w") as f:
        f.write(testo)
    os.replace(me + ".new", me)
    open(FLAG_PROVA, "w").write(VERSIONE)
    send(f"🔄 Aggiornato <b>{VERSIONE} → {ver}</b>\n{novita}\nRiavvio tra qualche secondo…")
    log.info("aggiornato a %s, riavvio", ver)
    os._exit(0)  # loop.sh lo fa ripartire con il codice nuovo


def controlla_aggiornamenti(st):
    if time.time() - st.get("t_check_agg", 0) < 6 * 3600:
        return
    st["t_check_agg"] = time.time()
    try:
        ver, novita, _ = scarica_ultima()
    except Exception as e:
        log.info("check aggiornamenti: %s", e)
        return
    if _vers_tuple(ver) > _vers_tuple(VERSIONE) and st.get("avvisato_ver") != ver:
        st["avvisato_ver"] = ver
        send(f"📦 <b>Nuova versione disponibile: {ver}</b>\n{novita}",
             _kb([[("🔄 Aggiorna ora", "agg|ok")]]))


def ripristina():
    me = os.path.abspath(__file__)
    if not os.path.exists(me + ".bak"):
        send("Non c'è una versione precedente da ripristinare.")
        return
    os.replace(me + ".bak", me)
    send("↩️ Versione precedente ripristinata. Riavvio…")
    os._exit(0)


# ================================================================= ordini: conferma usa e getta
CODA = queue.Queue()      # aggiornamenti Telegram da elaborare
_ORDINI_PRESI = set()     # ordini già confermati: un secondo tocco non fa nulla
_CB_RISPOSTI = set()
ORDINE_VALIDO = 300       # secondi per confermare


def ack_subito(u):
    """Gira nel thread di ricezione: risponde al tocco anche se il bot sta scaricando i prezzi.
    Ritorna False se il tocco è un doppione da scartare."""
    cq = u.get("callback_query")
    if not cq or str(cq.get("message", {}).get("chat", {}).get("id")) != CHAT_ID:
        return True
    parti = cq.get("data", "").split("|")
    if parti[0] == "ok":
        oid = parti[1]
        if oid in _ORDINI_PRESI:
            answer_cb(cq["id"], f"Ordine #{oid} già ricevuto: non lo ripeto")
            return False
        _ORDINI_PRESI.add(oid)
        answer_cb(cq["id"], f"Ordine #{oid} ricevuto")
        edit(cq["message"]["message_id"], f"⏳ <b>ORDINE #{oid} RICEVUTO</b>\nLo sto eseguendo, non serve ripremere.")
        _CB_RISPOSTI.add(cq["id"])
    elif parti[0] in ("b", "s", "fs", "fc", "cb"):
        answer_cb(cq["id"], "Ricevuto, preparo l'ordine…")
        _CB_RISPOSTI.add(cq["id"])
    return True


def ricevitore(offset):
    while True:
        try:
            for u in get_updates(offset):
                offset = u["update_id"] + 1
                if ack_subito(u):
                    CODA.put(u)
        except Exception as e:
            log.warning("getUpdates: %s", e)
            time.sleep(5)


def mostra(mid, testo, kb=None):
    """Modifica il messaggio premuto, oppure ne manda uno nuovo se l'ordine arriva da un comando."""
    if mid:
        edit(mid, testo, kb)
    else:
        send(testo, kb or {"inline_keyboard": []})


def chiedi_ordine(st, mid, **o):
    """Registra un ordine in attesa. Ritorna il numero, o None se è un doppione."""
    ordini = st.setdefault("ordini", {})
    ora = time.time()
    for k in [k for k, v in ordini.items() if ora - v["t"] > 86400]:
        del ordini[k]
    for v in ordini.values():
        if v["stato"] != "attesa" or v["mid"] != mid or ora - v["t"] > ORDINE_VALIDO:
            continue
        if all(v.get(k) == x for k, x in o.items()):
            return None
        if mid:
            v["stato"] = "annullato"
    st["n_ordine"] = st.get("n_ordine", 0) + 1
    oid = str(st["n_ordine"])
    ordini[oid] = {"t": ora, "stato": "attesa", "mid": mid, **o}
    return oid


def kb_conferma(oid, testo):
    return _kb([[(f"✅ {testo}", f"ok|{oid}")], [("❌ Annulla", f"no|{oid}")]])


def chiedi_compra(sym, importo, cfg, st, pf_all, mid=None):
    if not _sym_ok(sym, cfg):
        return
    importo = round(float(importo), 2)
    pf = pf_all["man"]
    if importo < 1:
        raise ValueError("importo minimo 1 €")
    if importo > pf["cassa"]:
        raise ValueError(f"liquidità insufficiente ({fmt_eur(pf['cassa'])} disponibili)")
    d = dati(sym, cfg["lista"][sym], cfg)
    _, dett = _costi_acquisto(importo, d, cfg)
    oid = chiedi_ordine(st, mid, tipo="compra", sym=sym, imp=importo)
    if oid is None:
        return
    r = [f"Spendi       {fmt_eur(importo):>12}", f"di cui costi {fmt_eur(sum(dett.values())):>12}",
         f"Prezzo       {fmt(d['prezzo']):>10} {d['valuta']}",
         f"Liquidità    {fmt_eur(pf['cassa']):>12}", f"dopo         {fmt_eur(pf['cassa'] - importo):>12}"]
    p = pf["pos"].get(sym)
    gia = f"\n⚠️ Hai già <b>{fmt_eur(p['costo_eur'])}</b> di {sym}: questo ordine si aggiunge." if p else ""
    mostra(mid, f"🛒 <b>ORDINE #{oid} DA CONFERMARE</b>\nCompra <b>{sym}</b> (soldi finti)\n" + pre(r) + gia +
           "\nFinché non confermi, non ho comprato niente.", kb_conferma(oid, f"Compra {importo:g} € di {sym}"))


def chiedi_vendi(sym, cfg, st, pf_all, mid=None):
    p = pf_all["man"]["pos"].get(sym)
    if not p:
        raise ValueError(f"non hai {sym} nel portafoglio simulato")
    d = dati(sym, cfg["lista"].get(sym) or {"tipo": "crypto" if p["classe"] == "crypto" else "azione"}, cfg)
    incasso, _ = _ricavo_vendita(p["qta"], d, cfg)
    oid = chiedi_ordine(st, mid, tipo="vendi", sym=sym)
    if oid is None:
        return
    r = [f"Investito    {fmt_eur(p['costo_eur']):>12}", f"Incassi circa {fmt_eur(incasso):>11}",
         f"Risultato    {fmt_eur(incasso - p['costo_eur'], True):>12}"]
    mostra(mid, f"🛒 <b>ORDINE #{oid} DA CONFERMARE</b>\nVendi tutto <b>{sym}</b> (soldi finti)\n" + pre(r) +
           "\nFinché non confermi, non ho venduto niente.", kb_conferma(oid, f"Vendi tutto {sym}"))


def esegui_ordine(oid, mid, cfg, st, pf_all):
    o = st.get("ordini", {}).get(oid)
    if not o:
        edit(mid, f"⌛ L'ordine #{oid} non è più valido. Non ho fatto nulla.")
        return
    if o["stato"] != "attesa":
        edit(mid, f"ℹ️ L'ordine #{oid} era già stato gestito ({o['stato']}): non l'ho ripetuto.",
             _kb([[("💼 Portafoglio", "pf|man"), ("💱 Forex", "fh|")]]))
        return
    if time.time() - o["t"] > ORDINE_VALIDO:
        o["stato"] = "scaduto"
        edit(mid, f"⌛ <b>ORDINE #{oid} SCADUTO</b>\nSono passati più di 5 minuti e il prezzo può essere cambiato. "
                  "Non ho usato soldi: rifai l'ordine.")
        return
    o["stato"] = "in corso"
    save_json(STATE_FILE, st)  # prima di eseguire: dopo un crash l'ordine non riparte
    try:
        if o["tipo"] == "compra":
            sym = o["sym"]
            d = dati(sym, cfg["lista"][sym], cfg)
            prima = pf_all["man"]["cassa"]
            p, dett = compra(pf_all, "man", sym, o["imp"], d, cfg)
            testo = msg_acquisto(p, dett, "man", sym, d, o["imp"], pf_all["man"]["cassa"]) + \
                f" (prima {fmt_eur(prima)})\n📦 In totale hai investito in {sym}: <b>{fmt_eur(p['costo_eur'])}</b>"
            kb = _kb([[("🎯 Stop/Target", f"st|{sym}"), ("🔍 Scheda", f"x|{sym}")], [("💼 Portafoglio", "pf|man")]])
        elif o["tipo"] == "vendi":
            sym = o["sym"]
            p = pf_all["man"]["pos"].get(sym)
            if not p:
                raise ValueError(f"{sym} è già stato venduto")
            info = cfg["lista"].get(sym) or {"tipo": "crypto" if p["classe"] == "crypto" else "azione"}
            rec = vendi(pf_all, "man", sym, dati(sym, info, cfg), cfg, "manuale")
            testo = msg_vendita(rec, "man", sym) + f"\n💶 Liquidità ora: <b>{fmt_eur(pf_all['man']['cassa'])}</b>"
            kb = _kb([[("💼 Portafoglio", "pf|man")]])
        elif o["tipo"] == "fx":
            testo, kb = fx_esegui_apri(o, cfg, st, pf_all)
        else:
            testo, kb = fx_esegui_chiudi(o, cfg, pf_all)
        o["stato"] = "eseguito"
        save_json(PF_FILE, pf_all)
        edit(mid, f"✅ <b>ORDINE #{oid} ESEGUITO</b>\n\n{testo}", kb)
    except Exception as e:
        if o["stato"] == "eseguito":
            raise
        o["stato"] = "rifiutato"
        if not isinstance(e, ValueError):
            log.exception("ordine %s", oid)
        edit(mid, f"❌ <b>ORDINE #{oid} NON ESEGUITO</b>\n{str(e)[:150]}\nNon ho usato soldi.",
             _kb([[("💼 Portafoglio", "pf|man"), ("💱 Forex", "fh|")]]))


def annulla_ordine(oid, mid, st):
    o = st.get("ordini", {}).get(oid)
    if o and o["stato"] == "attesa":
        o["stato"] = "annullato"
        edit(mid, f"🚫 <b>ORDINE #{oid} ANNULLATO</b>\nNon ho usato soldi.",
             _kb([[("💼 Portafoglio", "pf|man"), ("💱 Forex", "fh|")]]))


# ================================================================= Forex (simulato)
# spread in pip: listino eToro; leva massima per clienti privati UE (30 sulle valute principali, 20 sulle altre)
FX_COPPIE = {
    "EURUSD": {"pip": 0.0001, "spread": 1.0, "leva": 30}, "GBPUSD": {"pip": 0.0001, "spread": 2.0, "leva": 30},
    "USDJPY": {"pip": 0.01, "spread": 1.0, "leva": 30}, "USDCAD": {"pip": 0.0001, "spread": 1.5, "leva": 30},
    "AUDUSD": {"pip": 0.0001, "spread": 1.0, "leva": 20}, "EURJPY": {"pip": 0.01, "spread": 2.0, "leva": 30},
    "USDCHF": {"pip": 0.0001, "spread": 1.5, "leva": 30}, "EURGBP": {"pip": 0.0001, "spread": 1.5, "leva": 30},
    "GBPJPY": {"pip": 0.01, "spread": 3.0, "leva": 30}}
FX_STRAT = {
    "brk": {"nome": "Breakout 24 ore", "stop": 2.0, "target": 4.0, "barre": 26,
            "regola": "Quando il prezzo chiude un'ora sopra il massimo delle ultime 24 ore, compra. "
                      "Se chiude sotto il minimo, vende. Segue la forza del movimento. "
                      "Stop a 2 ATR, target a 4 ATR, chiude comunque dopo 48 ore."},
    "bande": {"nome": "Rientro nelle bande", "stop": 1.5, "target": 3.0, "barre": 32,
              "regola": "Quando il mercato è senza direzione (ADX sotto 25) e il prezzo rientra nelle bande di "
                        "Bollinger, punta sul ritorno verso la media. Stop a 1,5 ATR, target a 3 ATR, "
                        "chiude la sera alle 21."}}
# operazioni aperte dall'utente (per esempio dopo aver letto un'analisi): non generano segnali
FX_TUTTE = {**FX_STRAT, "mia": {"nome": "Scelta tua", "stop": 3.0, "target": 6.0, "ore": 120}}
FX_NOMI = {"man": "Tu", "brk": "Auto: Breakout 24 ore", "bande": "Auto: Rientro nelle bande"}
FX_PROVA = ["              Breakout    Bande", "Operazioni         119       89",
            "Vincenti           47%      42%", "Totale 10 mesi  +133 €     +3 €",
            "", "Breakout, 30 giorni qualsiasi:", "  100 € → +5% nel 26% dei casi",
            "  200 € → +5% nel 51% dei casi", "  in perdita    30% dei casi"]
FX_MOTIVI = {"stop": "🛑 STOP LOSS", "target": "🎯 TARGET RAGGIUNTO", "tempo": "⏰ TEMPO SCADUTO",
             "manuale": "🔴 CHIUSA DA TE", "weekend": "📅 CHIUSA PER IL WEEKEND", "sera": "🌙 CHIUSURA SERALE",
             "margine": "⚠️ CHIUSA PER MARGINE"}


def fx_nome(c):
    return c[:3] + "/" + c[3:]


def fx_p(c, p):
    return fmt(p, 3 if c.endswith("JPY") else 5)


def fx_pip(c, dist):
    return dist / FX_COPPIE[c]["pip"]


def fx_verso(lato):
    return "🟢 COMPRA" if lato > 0 else "🔴 VENDI"


def fx_aperto(n):
    """Mercato valute: da domenica 23:00 a venerdì 23:00 ora italiana, chiuso a Natale e Capodanno."""
    if (n.month, n.day) in ((12, 25), (1, 1)):
        return False
    g = n.weekday()
    return g < 4 or (g == 4 and n.hour < 23) or (g == 6 and n.hour >= 23)


def fx_prezzi(coppie):
    """{coppia: prezzo medio} da TradingView; EUR/USD ha Binance come riserva."""
    out = {}
    for mercato, fonti in (("forex", ("FX_IDC", "FX", "OANDA")), ("global", ("FX_IDC", "FX", "OANDA"))):
        manca = [c for c in coppie if c not in out]
        if not manca:
            break
        try:
            r = requests.post(f"https://scanner.tradingview.com/{mercato}/scan", timeout=20, headers=TV_HEADERS,
                              data=json.dumps({"symbols": {"tickers": [f"{f}:{c}" for f in fonti for c in manca],
                                                           "query": {"types": []}}, "columns": ["close"]}))
            r.raise_for_status()
            trovati = {x["s"]: x["d"][0] for x in r.json().get("data") or [] if x.get("d") and x["d"][0]}
            for c in manca:
                for f in fonti:
                    if f"{f}:{c}" in trovati:
                        out[c] = float(trovati[f"{f}:{c}"])
                        break
        except Exception as e:
            log.warning("forex %s: %s", mercato, e)
    if "EURUSD" in coppie and "EURUSD" not in out:
        try:
            out["EURUSD"] = float(_get(BINANCE, "/api/v3/ticker/price", {"symbol": "EURUSDT"})["price"])
        except Exception as e:
            log.warning("forex riserva: %s", e)
    return out


def fx_barra(barre, prezzo, t):
    """Costruisce le candele da 1 ora [ora, apertura, max, min, chiusura]. True se ne è iniziata una nuova."""
    h = int(t // 3600) * 3600
    if barre and barre[-1][0] == h:
        b = barre[-1]
        b[2], b[3], b[4] = max(b[2], prezzo), min(b[3], prezzo), prezzo
        return False
    barre.append([h, prezzo, prezzo, prezzo, prezzo])
    del barre[:-120]
    return True


def fx_storia_eurusd(prezzo):
    """Ultimi giorni di EUR/USD da Binance (EURUSDT), riportati al prezzo attuale: evita l'attesa iniziale."""
    k = _get(BINANCE, "/api/v3/klines", {"symbol": "EURUSDT", "interval": "1h", "limit": 120})
    f = prezzo / float(k[-1][4])
    out = []
    for c in k[:-1]:
        t = int(c[0]) // 1000
        if fx_aperto(datetime.fromtimestamp(t, TZ) if TZ else datetime.fromtimestamp(t)):
            out.append([t] + [float(x) * f for x in c[1:5]])
    return out


def _media_wilder(v, n):
    m = sum(v[:n]) / n
    for x in v[n:]:
        m += (x - m) / n
    return m


def fx_indicatori(b):
    """Indicatori sulle candele chiuse."""
    tr, pdm, mdm = [], [], []
    for i in range(1, len(b)):
        _, _, h, lo, _ = b[i]
        _, _, h0, l0, c0 = b[i - 1]
        tr.append(max(h - lo, abs(h - c0), abs(lo - c0)))
        up, dn = h - h0, l0 - lo
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    d = {"atr": _media_wilder(tr, 14), "adx": None}
    if len(tr) >= 28:
        a, p, m, dx = sum(tr[:14]) / 14, sum(pdm[:14]) / 14, sum(mdm[:14]) / 14, []
        for i in range(14, len(tr)):
            a += (tr[i] - a) / 14
            p += (pdm[i] - p) / 14
            m += (mdm[i] - m) / 14
            dx.append(100 * abs(p - m) / (p + m) if p + m else 0.0)
        d["adx"] = _media_wilder(dx, 14)
    for nome, fine in (("ora", len(b)), ("prima", len(b) - 1)):
        c = [x[4] for x in b[fine - 20:fine]]
        m = sum(c) / 20
        s = (sum((x - m) ** 2 for x in c) / 20) ** 0.5
        d[nome] = {"c": c[-1], "su": m + 2 * s, "giu": m - 2 * s,
                   "max24": max(x[2] for x in b[max(0, fine - 25):fine - 1]),
                   "min24": min(x[3] for x in b[max(0, fine - 25):fine - 1])}
    return d


def fx_segnale(strat, b):
    """(lato, motivo, atr) oppure None. lato +1 = compra, -1 = vendi."""
    if len(b) < FX_STRAT[strat]["barre"]:
        return None
    d = fx_indicatori(b)
    o, p = d["ora"], d["prima"]
    if d["atr"] <= 0:
        return None
    if strat == "brk":
        if o["c"] > o["max24"] and p["c"] <= p["max24"]:
            return 1, "ha superato il massimo delle ultime 24 ore", d["atr"]
        if o["c"] < o["min24"] and p["c"] >= p["min24"]:
            return -1, "è sceso sotto il minimo delle ultime 24 ore", d["atr"]
    elif d["adx"] is not None and d["adx"] < 25:
        if p["c"] < p["giu"] and o["c"] >= o["giu"]:
            return 1, "è rientrato dopo una discesa eccessiva", d["atr"]
        if p["c"] > p["su"] and o["c"] <= o["su"]:
            return -1, "è rientrato dopo una salita eccessiva", d["atr"]
    return None


# ----------------------------------------------------------------- conto Forex
def fx_conto(cfg):
    cap = cfg["forex"]["capitale"]
    cambio = cap * cfg["costi"]["cambio_pct"] / 100  # euro -> dollari una volta sola
    return {"cassa": cap - cambio, "iniziale": cap, "pos": {}, "storico": [], "equity": [],
            "cambio": cambio, "creato": time.time()}


def fx_conti(cfg, pf_all):
    fx = pf_all.setdefault("fx", {})
    for k in FX_NOMI:
        if k not in fx:
            fx[k] = fx_conto(cfg)
    return fx


def fx_piano(c, lato, strat, atr, prezzo, margine, cfg):
    """Calcola ingresso, stop, target e quanto si vince o perde in euro."""
    i, s = FX_COPPIE[c], FX_TUTTE[strat]
    leva = min(cfg["forex"]["leva"], i["leva"])
    mezzo = i["spread"] * i["pip"] / 2
    ent = prezzo + lato * mezzo
    p = {"lato": lato, "strat": strat, "margine": margine, "leva": leva, "noz": margine * leva, "entrata": ent,
         "stop": prezzo - lato * s["stop"] * atr, "target": prezzo + lato * s["target"] * atr,
         "atr": atr, "swap": 0.0, "t": time.time()}
    p["perdita"] = p["noz"] * lato * (p["stop"] - ent) / ent
    p["guadagno"] = p["noz"] * lato * (p["target"] - ent) / ent
    p["costo_spread"] = p["noz"] * 2 * mezzo / ent
    return p


def fx_valore(c, p, prezzo):
    """(prezzo di uscita, risultato in euro) se chiudessi adesso."""
    i = FX_COPPIE[c]
    usc = prezzo - p["lato"] * i["spread"] * i["pip"] / 2
    return usc, max(p["noz"] * p["lato"] * (usc - p["entrata"]) / p["entrata"] + p["swap"], -p["margine"])


def fx_apri(conto, c, piano):
    if c in conto["pos"]:
        raise ValueError(f"hai già una posizione aperta su {fx_nome(c)}: chiudila prima")
    if piano["margine"] > conto["cassa"] + 1e-9:
        raise ValueError(f"soldi insufficienti nel conto Forex ({fmt_eur(conto['cassa'])} liberi)")
    conto["cassa"] -= piano["margine"]
    conto["pos"][c] = piano


def fx_chiudi(conto, c, prezzo, motivo):
    p = conto["pos"].pop(c)
    usc, pnl = fx_valore(c, p, prezzo)
    conto["cassa"] += p["margine"] + pnl
    rec = {"t": time.time(), "c": c, "lato": p["lato"], "strat": p["strat"], "margine": p["margine"],
           "entrata": p["entrata"], "uscita": usc, "pnl": pnl, "swap": p["swap"], "spread": p["costo_spread"],
           "durata_h": (time.time() - p["t"]) / 3600, "motivo": motivo}
    conto["storico"].append(rec)
    return rec


def fx_totale(conto, prezzi):
    return conto["cassa"] + sum(p["margine"] + (fx_valore(c, p, prezzi[c])[1] if c in prezzi else 0.0)
                                for c, p in conto["pos"].items())


# ----------------------------------------------------------------- messaggi Forex
def fx_msg_segnale(s, cfg, conto):
    c, lato = s["c"], s["lato"]
    base = fx_piano(c, lato, s["strat"], s["atr"], s["prezzo"], 100, cfg)
    verso = "guadagni se il prezzo sale" if lato > 0 else "guadagni se il prezzo scende"
    r = [f"Prezzo  {fx_p(c, base['entrata']):>10}",
         f"Stop    {fx_p(c, base['stop']):>10}  {fmt(fx_pip(c, abs(base['stop'] - s['prezzo'])), 0):>4} pip",
         f"Target  {fx_p(c, base['target']):>10}  {fmt(fx_pip(c, abs(base['target'] - s['prezzo'])), 0):>4} pip"]
    t = [f"{'Metti':>6} {'se perdi':>10} {'se vinci':>10}"]
    for m in cfg["forex"]["importi"]:
        t.append(f"{m:>4} € {fmt_eur(base['perdita'] * m / 100, True):>10} {fmt_eur(base['guadagno'] * m / 100, True):>10}")
    mia = s["strat"] == "mia"
    testo = (f"{'✋ <b>SCELTA TUA' if mia else '📢 <b>SEGNALE'} · {fx_verso(lato)} {fx_nome(c)}</b>\n<i>{verso}</i>\n" +
             ("" if mia else f"🤖 {FX_STRAT[s['strat']]['nome']}: {s['motivo']}\n") + pre(r) + "\n" + pre(t) +
             f"\nLeva 1:{base['leva']} · valido 1 ora · soldi finti\n<b>Quanto ci metti?</b> "
             f"(liberi {fmt_eur(conto['cassa'])})")
    kb = _kb([[(f"{m} €", f"fs|{s['id']}|{m}") for m in cfg["forex"]["importi"]],
              [("✏️ Altro importo", f"fs|{s['id']}|altro"), ("🚫 Ignora", f"fs|{s['id']}|no")]])
    return testo, kb


def fx_msg_chiusa(rec, conto):
    c = rec["c"]
    r = [f"Entrata    {fx_p(c, rec['entrata']):>12}", f"Uscita     {fx_p(c, rec['uscita']):>12}",
         f"Investito  {fmt_eur(rec['margine']):>12}", "───────────────────────",
         f"RISULTATO  {fmt_eur(rec['pnl'], True):>12}",
         f"spread incluso {fmt_eur(-rec['spread'], True):>8}"]
    if rec["swap"]:
        r.append(f"notte (stima) {fmt_eur(rec['swap'], True):>9}")
    return (f"{FX_MOTIVI[rec['motivo']]} · <b>{fx_nome(c)}</b> (soldi finti)\n" + pre(r) +
            f"\n{'✅' if rec['pnl'] >= 0 else '❌'} Durata {rec['durata_h']:.0f} ore · liberi ora <b>{fmt_eur(conto['cassa'])}</b>")


def fx_obiettivo(conto, tot, cfg):
    f = cfg["forex"]
    guad, meta = tot - conto["iniziale"], conto["iniziale"] * f["obiettivo_pct"] / 100
    q = max(0.0, min(1.0, guad / meta))
    giorni = max(0, f["giorni"] - int((time.time() - conto["creato"]) / 86400))
    return guad, meta, "█" * round(q * 10) + "░" * (10 - round(q * 10)), giorni


def fx_home(cfg, st, pf_all):
    conto = fx_conti(cfg, pf_all)["man"]
    prezzi = fx_prezzi(list(conto["pos"])) if conto["pos"] else {}
    tot = fx_totale(conto, prezzi)
    guad, meta, barra, giorni = fx_obiettivo(conto, tot, cfg)
    r = [f"Valore     {fmt_eur(tot):>12}", f"Risultato  {fmt_eur(guad, True):>12}",
         f"Liberi     {fmt_eur(conto['cassa']):>12}", "",
         f"Obiettivo  {fmt_eur(meta, True):>12}", f"{barra}  {fmt(guad / meta * 100, 0)}%", f"Mancano {giorni} giorni"]
    testo = "💱 <b>Forex</b> · conto finto separato\n" + pre(r)
    righe = []
    for c, p in conto["pos"].items():
        v = fmt_eur(fx_valore(c, p, prezzi[c])[1], True) if c in prezzi else "n/d"
        righe.append(f"{'▲' if p['lato'] > 0 else '▼'} {fx_nome(c)} {fmt(p['margine'], 0):>4} € {v:>10}")
    testo += "\n<b>Posizioni aperte</b>\n" + pre(righe) if righe else "\nNessuna posizione aperta."
    pronte = sum(1 for c in cfg["forex"]["coppie"] if len(st.get("fx_barre", {}).get(c, [])) > FX_STRAT["brk"]["barre"])
    testo += f"\n📡 Coppie pronte per i segnali: <b>{pronte}/{len(cfg['forex']['coppie'])}</b>"
    if not fx_aperto(now()):
        testo += "\n🌙 Mercato valute chiuso adesso."
    kb = [[(f"🔍 {fx_nome(c)}", f"fp|{c}") for c in list(conto["pos"])[i:i + 3]] for i in range(0, len(conto["pos"]), 3)]
    kb += [[("✋ Apri tu", "fm|"), ("🌅 Analisi", "an|")], [("📡 Coppie", "fd|"), ("📚 Strategie", "ft|")], [("📊 Report", "fr|"), ("📈 Grafico", "fg|")],
           [("⚙️ Rischio", "fi|"), ("🔄 Aggiorna", "fh|")]]
    return testo, _kb(kb)


def fx_msg_posizione(c, cfg, pf_all):
    p = fx_conti(cfg, pf_all)["man"]["pos"].get(c)
    if not p:
        return f"Non hai posizioni aperte su {fx_nome(c)}.", _kb([[("💱 Forex", "fh|")]])
    pr = fx_prezzi([c])
    r = [f"Investito  {fmt_eur(p['margine']):>12}", f"Leva               1:{p['leva']}",
         f"Entrata    {fx_p(c, p['entrata']):>12}"]
    if c in pr:
        usc, pnl = fx_valore(c, p, pr[c])
        r += [f"Adesso     {fx_p(c, usc):>12}", f"P&amp;L        {fmt_eur(pnl, True):>12}"]
    r += [f"Stop       {fx_p(c, p['stop']):>12}  {fmt_eur(p['perdita'], True)}",
          f"Target     {fx_p(c, p['target']):>12}  {fmt_eur(p['guadagno'], True)}"]
    return (f"{fx_verso(p['lato'])} · <b>{fx_nome(c)}</b> (soldi finti)\n" + pre(r) +
            f"\n🤖 {FX_TUTTE[p['strat']]['nome']}\nSi chiude da sola a stop, target o fine tempo.",
            _kb([[("🔴 Chiudi adesso", f"fc|{c}")], [("🔄 Aggiorna", f"fp|{c}"), ("💱 Forex", "fh|")]]))


def fx_msg_report(cfg, pf_all):
    fx = fx_conti(cfg, pf_all)
    prezzi = fx_prezzi(sorted({c for k in FX_NOMI for c in fx[k]["pos"]}))
    out = ["📊 <b>Report Forex</b>"]
    for k, nome in FX_NOMI.items():
        a, st = fx[k], fx[k]["storico"]
        tot = fx_totale(a, prezzi)
        vinte = sum(1 for x in st if x["pnl"] > 0)
        r = [f"Valore      {fmt_eur(tot):>12}", f"Rendimento  {freccia((tot / a['iniziale'] - 1) * 100):>12}",
             f"Chiuse      {len(st):>12}", f"Vincenti    {(f'{vinte / len(st) * 100:.0f}%' if st else 'n/d'):>12}",
             f"Costi       {fmt_eur(a['cambio'] + sum(x['spread'] - x['swap'] for x in st)):>12}"]
        out.append(f"\n<b>{nome}</b>\n" + pre(r))
    ult = [f"{'✅' if x['pnl'] >= 0 else '❌'}{'▲' if x['lato'] > 0 else '▼'} {fx_nome(x['c'])} "
           f"{fmt_eur(x['pnl'], True):>9} {x['motivo']}" for x in fx["man"]["storico"][-8:][::-1]]
    if ult:
        orig = {}
        for x in fx["man"]["storico"]:
            orig.setdefault(x["strat"], []).append(x["pnl"])
        out.append("\n<b>Da dove arrivano i tuoi risultati</b>\n" + pre(
            [f"{FX_TUTTE[k]['nome'][:20]:<20} {len(v):>2} op {fmt_eur(sum(v), True):>10}" for k, v in orig.items()]))
        out.append("\n<b>Le tue ultime operazioni</b>\n" + pre(ult))
    out.append(f"\nI conti automatici mettono {fmt_eur(cfg['forex']['importo_auto'])} su ogni segnale. "
               "Il cambio iniziale in dollari è già nei costi.")
    return "\n".join(out), _kb([[("📈 Grafico", "fg|"), ("💱 Forex", "fh|")]])


def fx_msg_strategie(cfg):
    att = cfg["forex"]["avvisi"]
    out = ["📚 <b>Strategie Forex</b>\nL'ATR è quanto si muove in media il prezzo in un'ora."]
    for k, s in FX_STRAT.items():
        out.append(f"\n🤖 <b>{s['nome']}</b> · avvisi {'accesi 🔔' if k in att else 'spenti 🔕'}\n{s['regola']}")
    out.append("\n<b>Prova su dati veri</b> (EUR/USD, apr 2017 – feb 2018, 100 € a leva 30)\n" + pre(FX_PROVA) +
               "\nÈ una sola coppia in un solo periodo: serve a scartare le idee pessime, non a prevedere.")
    kb = [[(f"{'🔕 Spegni' if k in att else '🔔 Accendi'} {s['nome']}", f"fa|{k}")] for k, s in FX_STRAT.items()]
    return "\n".join(out), _kb(kb + [[("💱 Forex", "fh|")]])


def fx_msg_rischio(cfg):
    f = cfg["forex"]
    testo = ("⚙️ <b>Rischio Forex</b>\nLa leva moltiplica guadagni <b>e</b> perdite: con 100 € a leva 30 muovi 3.000 €, "
             "quindi se il prezzo va contro dell'1% perdi 30 €.\n" +
             pre([f"Leva massima      1:{f['leva']}", f"Chiusura serale   {'sì, 21:00' if f['chiusura_sera'] else 'no'}",
                  "Chiusura weekend  venerdì 21:30"]))
    return testo, _kb([[(("✅ " if f["leva"] == x else "") + f"1:{x}", f"fl|{x}") for x in (5, 10, 20, 30)],
                       [("🌙 " + ("Spegni" if f["chiusura_sera"] else "Accendi") + " chiusura serale", "fe|")],
                       [("💱 Forex", "fh|")]])


def fx_msg_coppie(cfg, st):
    coppie = cfg["forex"]["coppie"]
    prezzi = fx_prezzi(coppie)
    r = []
    for c in coppie:
        n = max(0, len(st.get("fx_barre", {}).get(c, [])) - 1)
        serve = FX_STRAT["brk"]["barre"]
        r.append(f"{fx_nome(c)} {fx_p(c, prezzi[c]) if c in prezzi else 'n/d':>10}  "
                 + ("pronta" if n >= serve else f"{n}/{serve} ore"))
    return ("📡 <b>Coppie seguite</b>\n" + pre(r) + "\nOgni coppia dà segnali dopo 26 ore di prezzi raccolti. "
            "I segnali arrivano dal lunedì al venerdì, tra le 8 e le 19 (venerdì fino alle 17).",
            _kb([[("🔄 Aggiorna", "fd|"), ("💱 Forex", "fh|")]]))


def fx_msg_apri(c, cfg, st):
    if not c:
        cc = cfg["forex"]["coppie"]
        return ("✋ <b>Apri tu un'operazione</b> (soldi finti)\nScegli la coppia.",
                _kb([[(fx_nome(x), f"fm|{x}") for x in cc[i:i + 3]] for i in range(0, len(cc), 3)] + [[("💱 Forex", "fh|")]]))
    a, b = c[:3], c[3:]
    return (f"✋ <b>{fx_nome(c)}</b>\nCosa pensi che succeda?\n📈 Sale = {a} si rafforza su {b}\n"
            f"📉 Scende = {a} si indebolisce su {b}",
            _kb([[("📈 Sale", f"fn|{c}|1"), ("📉 Scende", f"fn|{c}|-1")], [("⬅️ Coppie", "fm|")]]))


def fx_scelta_tua(c, lato, cfg, st, pf_all):
    """Prepara un'operazione scelta dall'utente, con stop e target calcolati come per i segnali."""
    if not fx_aperto(now()):
        raise ValueError("il mercato delle valute è chiuso adesso")
    b = st.get("fx_barre", {}).get(c, [])[:-1]
    if len(b) < 21:
        raise ValueError(f"su {fx_nome(c)} ho solo {len(b)} ore di prezzi: ne servono 21 per calcolare lo stop")
    pr = fx_prezzi([c])
    if c not in pr:
        raise ValueError("prezzo non disponibile in questo momento, riprova")
    st["n_segnale"] = st.get("n_segnale", 0) + 1
    s = {"id": str(st["n_segnale"]), "c": c, "strat": "mia", "lato": lato, "motivo": "", "t": time.time(),
         "atr": fx_indicatori(b)["atr"], "prezzo": pr[c]}
    st.setdefault("fx_segnali", {})[s["id"]] = s
    return fx_msg_segnale(s, cfg, fx_conti(cfg, pf_all)["man"])


def fx_grafico(cfg, pf_all):
    fx = fx_conti(cfg, pf_all)
    ts = [t for t, _ in _riduci(fx["man"]["equity"])]
    if len(ts) < 2:
        return None
    ds = []
    for k, col in (("man", "#1f77b4"), ("brk", "#ff7f0e"), ("bande", "#2ca02c")):
        v = dict((t, x) for t, x in fx[k]["equity"])
        ds.append({"label": FX_NOMI[k], "data": [v.get(t) for t in ts], "fill": False, "borderColor": col,
                   "pointRadius": 0, "borderWidth": 2})
    meta = cfg["forex"]["capitale"] * (1 + cfg["forex"]["obiettivo_pct"] / 100)
    ds.append({"label": "Obiettivo", "data": [round(meta, 2)] * len(ts), "fill": False, "borderColor": "#999",
               "borderDash": [5, 5], "pointRadius": 0, "borderWidth": 1})
    return _quickchart({"type": "line", "data": {"labels": _etichette(ts), "datasets": ds},
                        "options": {"title": {"display": True, "text": "Conti Forex simulati (€)"},
                                    "legend": {"position": "bottom"},
                                    "scales": {"xAxes": [{"ticks": {"maxTicksLimit": 8}}]}}})


# ----------------------------------------------------------------- ordini Forex
def fx_chiedi_apri(sid, importo, cfg, st, pf_all, mid):
    s = st.get("fx_segnali", {}).get(sid)
    if not s or time.time() - s["t"] > 3600:
        edit(mid, "⌛ Questo segnale è scaduto (vale 1 ora). Non ho usato soldi.", _kb([[("💱 Forex", "fh|")]]))
        return
    conto, c = fx_conti(cfg, pf_all)["man"], s["c"]
    if importo < 10:
        raise ValueError("importo minimo 10 €")
    if c in conto["pos"]:
        raise ValueError(f"hai già una posizione aperta su {fx_nome(c)}: chiudila prima")
    if importo > conto["cassa"]:
        raise ValueError(f"soldi insufficienti nel conto Forex ({fmt_eur(conto['cassa'])} liberi)")
    oid = chiedi_ordine(st, mid, tipo="fx", sid=sid, imp=importo)
    if oid is None:
        return
    p = fx_piano(c, s["lato"], s["strat"], s["atr"], s["prezzo"], importo, cfg)
    r = [f"Metti      {fmt_eur(importo):>12}", f"Muovi      {fmt_eur(p['noz']):>12} (1:{p['leva']})",
         f"Se perdi   {fmt_eur(p['perdita'], True):>12}", f"Se vinci   {fmt_eur(p['guadagno'], True):>12}",
         f"Liberi dopo {fmt_eur(conto['cassa'] - importo):>11}"]
    alto = -p["perdita"] / conto["iniziale"] * 100
    avv = f"\n⚠️ Se va male perdi il {fmt(alto, 1)}% del conto in un colpo solo." if alto > 3 else ""
    mostra(mid, f"🛒 <b>ORDINE #{oid} DA CONFERMARE</b>\n{fx_verso(s['lato'])} <b>{fx_nome(c)}</b> (soldi finti)\n" + pre(r) +
           avv + "\nFinché non confermi, non ho aperto niente.", kb_conferma(oid, f"Conferma {importo:g} €"))


def fx_esegui_apri(o, cfg, st, pf_all):
    s = st.get("fx_segnali", {}).get(o["sid"])
    if not s or time.time() - s["t"] > 3600 + ORDINE_VALIDO:
        raise ValueError("il segnale è scaduto")
    if not fx_aperto(now()):
        raise ValueError("il mercato delle valute è chiuso")
    c = s["c"]
    pr = fx_prezzi([c])
    if c not in pr:
        raise ValueError("prezzo non disponibile in questo momento, riprova")
    if abs(pr[c] - s["prezzo"]) > s["atr"]:
        raise ValueError("dal segnale il prezzo si è già spostato troppo")
    conto = fx_conti(cfg, pf_all)["man"]
    p = fx_piano(c, s["lato"], s["strat"], s["atr"], pr[c], o["imp"], cfg)
    fx_apri(conto, c, p)
    r = [f"Investito  {fmt_eur(p['margine']):>12}", f"Entrata    {fx_p(c, p['entrata']):>12}",
         f"Stop       {fx_p(c, p['stop']):>12}  {fmt_eur(p['perdita'], True)}",
         f"Target     {fx_p(c, p['target']):>12}  {fmt_eur(p['guadagno'], True)}",
         f"Liberi ora {fmt_eur(conto['cassa']):>12}"]
    return (f"{fx_verso(p['lato'])} <b>{fx_nome(c)}</b> (soldi finti)\n" + pre(r) +
            "\nLa seguo io: ti scrivo quando si chiude.", _kb([[("🔍 Posizione", f"fp|{c}"), ("💱 Forex", "fh|")]]))


def fx_chiedi_chiudi(c, cfg, st, pf_all, mid):
    p = fx_conti(cfg, pf_all)["man"]["pos"].get(c)
    if not p:
        raise ValueError(f"nessuna posizione aperta su {fx_nome(c)}")
    pr = fx_prezzi([c])
    if c not in pr:
        raise ValueError("prezzo non disponibile in questo momento, riprova")
    oid = chiedi_ordine(st, mid, tipo="fxc", c=c)
    if oid is None:
        return
    mostra(mid, f"🛒 <b>ORDINE #{oid} DA CONFERMARE</b>\nChiudi <b>{fx_nome(c)}</b> (soldi finti)\n" +
           pre([f"Risultato circa {fmt_eur(fx_valore(c, p, pr[c])[1], True):>10}"]), kb_conferma(oid, "Chiudi adesso"))


def fx_esegui_chiudi(o, cfg, pf_all):
    conto, c = fx_conti(cfg, pf_all)["man"], o["c"]
    if c not in conto["pos"]:
        raise ValueError(f"{fx_nome(c)} si era già chiusa")
    pr = fx_prezzi([c])
    if c not in pr:
        raise ValueError("prezzo non disponibile in questo momento, riprova")
    if not fx_aperto(now()):
        raise ValueError("il mercato delle valute è chiuso")
    return fx_msg_chiusa(fx_chiudi(conto, c, pr[c], "manuale"), conto), _kb([[("💱 Forex", "fh|")]])


# ----------------------------------------------------------------- controllo periodico Forex
def fx_uscita(c, p, prezzo, n, cfg):
    """Motivo per cui la posizione va chiusa adesso, o None."""
    usc, pnl = fx_valore(c, p, prezzo)
    if (usc - p["stop"]) * p["lato"] <= 0:
        return "stop"
    if (usc - p["target"]) * p["lato"] >= 0:
        return "target"
    if pnl <= -p["margine"] / 2:
        return "margine"
    if n.weekday() == 4 and (n.hour, n.minute) >= (21, 30):
        return "weekend"
    if n.hour >= 21 and (cfg["forex"]["chiusura_sera"] or p["strat"] == "bande"):
        return "sera"
    if time.time() - p["t"] >= FX_TUTTE[p["strat"]].get("ore", 48) * 3600:
        return "tempo"
    return None


def fx_controlla(cfg, st, pf_all):
    f, n = cfg["forex"], now()
    if not f["attivo"] or not fx_aperto(n):
        return
    fx = fx_conti(cfg, pf_all)
    coppie = list(dict.fromkeys(f["coppie"] + [c for k in FX_NOMI for c in fx[k]["pos"]]))
    prezzi = fx_prezzi(coppie)
    if not prezzi:
        st["fx_errori"] = st.get("fx_errori", 0) + 1
        if st["fx_errori"] == 10:
            send("⚠️ Non riesco a leggere i prezzi del Forex da 10 controlli. Mandami <code>bot-log</code>.")
        return
    st["fx_errori"] = 0
    # 1) costo della notte, una volta al giorno dopo le 23 (mercoledì vale triplo)
    oggi = n.strftime("%Y-%m-%d")
    if n.hour >= 23 and st.get("fx_notte") != oggi:
        st["fx_notte"] = oggi
        for k in FX_NOMI:
            for p in fx[k]["pos"].values():
                p["swap"] -= p["noz"] * f["notte_pct"] / 100 * (3 if n.weekday() == 2 else 1)
    # 2) stop, target e scadenze
    for k in FX_NOMI:
        for c in list(fx[k]["pos"]):
            if c not in prezzi:
                continue
            motivo = fx_uscita(c, fx[k]["pos"][c], prezzi[c], n, cfg)
            if motivo:
                rec = fx_chiudi(fx[k], c, prezzi[c], motivo)
                if k == "man":
                    save_json(PF_FILE, pf_all)
                    send(fx_msg_chiusa(rec, fx[k]), _kb([[("💱 Forex", "fh|"), ("📊 Report", "fr|")]]))
    # 3) candele e segnali alla chiusura di ogni ora
    tutte = st.setdefault("fx_barre", {})
    for c in f["coppie"]:
        if c not in prezzi:
            continue
        b = tutte.setdefault(c, [])
        if c == "EURUSD" and len(b) < 26:
            try:
                b[:] = fx_storia_eurusd(prezzi[c])
            except Exception as e:
                log.warning("storia EURUSD: %s", e)
        t = time.time()
        if not fx_barra(b, prezzi[c], t) or len(b) < 3:
            continue
        ora = b[-1][0]
        if b[-2][0] != ora - 3600 or b[-3][0] != ora - 7200 or t - ora > 900:
            continue  # manca qualche ora: niente segnali su dati bucati
        if n.weekday() > 4 or not 8 <= n.hour <= (17 if n.weekday() == 4 else 19):
            continue
        for strat in FX_STRAT:
            s = fx_segnale(strat, b[:-1])
            if s:
                fx_nuovo_segnale(c, strat, *s, prezzi[c], cfg, st, fx)
    # 4) valore dei conti ogni ora e obiettivo
    if time.time() - st.get("fx_foto", 0) >= 3540:
        st["fx_foto"] = time.time()
        for k in FX_NOMI:
            fx[k]["equity"].append([int(st["fx_foto"]), round(fx_totale(fx[k], prezzi), 2)])
            del fx[k]["equity"][:-24 * 60]
    a = fx["man"]
    tot = fx_totale(a, prezzi)
    if not a.get("meta") and tot >= a["iniziale"] * (1 + f["obiettivo_pct"] / 100):
        a["meta"] = True
        send(f"🏁 <b>Obiettivo raggiunto!</b> Il conto Forex vale {fmt_eur(tot)}, cioè almeno il "
             f"{f['obiettivo_pct']:g}% in più (soldi finti).", _kb([[("💱 Forex", "fh|"), ("📊 Report", "fr|")]]))
    save_json(PF_FILE, pf_all)


def fx_nuovo_segnale(c, strat, lato, motivo, atr, prezzo, cfg, st, fx):
    f = cfg["forex"]
    auto = fx[strat]
    if c not in auto["pos"] and auto["cassa"] >= f["importo_auto"]:
        fx_apri(auto, c, fx_piano(c, lato, strat, atr, prezzo, f["importo_auto"], cfg))
    if strat not in f["avvisi"]:
        return
    mia = fx["man"]["pos"].get(c)
    if mia:
        if mia["lato"] != lato:
            pnl = fx_valore(c, mia, prezzo)[1]
            send(f"📢 <b>SEGNALE DI USCITA · {fx_nome(c)}</b>\n🤖 Il prezzo {motivo}: va contro la tua posizione.\n" +
                 pre([f"Risultato ora {fmt_eur(pnl, True):>10}"]) + "\nSe non fai nulla resta aperta fino a stop o target.",
                 _kb([[("🔴 Chiudi adesso", f"fc|{c}")], [("🔍 Posizione", f"fp|{c}")]]))
        return
    seg = st.setdefault("fx_segnali", {})
    for k in [k for k, v in seg.items() if time.time() - v["t"] > 86400]:
        del seg[k]
    st["n_segnale"] = st.get("n_segnale", 0) + 1
    s = {"id": str(st["n_segnale"]), "c": c, "strat": strat, "lato": lato, "motivo": motivo, "atr": atr,
         "prezzo": prezzo, "t": time.time()}
    seg[s["id"]] = s
    send(*fx_msg_segnale(s, cfg, fx["man"]))


def fx_callback(parti, cq, cfg, st, pf_all):
    tipo, arg, mid = parti[0], parti[1], cq["message"]["message_id"]
    if tipo == "fs":
        if parti[2] == "no":
            edit(mid, "🚫 Segnale ignorato. Non ho usato soldi.", _kb([[("💱 Forex", "fh|")]]))
        elif parti[2] == "altro":
            st["attesa_importo"] = {"sid": arg, "t": time.time()}
            send("✏️ Scrivimi solo la cifra in euro, per esempio <code>150</code>.")
        else:
            fx_chiedi_apri(arg, float(parti[2]), cfg, st, pf_all, mid)
        return
    if tipo == "fc":
        fx_chiedi_chiudi(arg, cfg, st, pf_all, mid)
        return
    answer_cb(cq["id"])
    if tipo == "fn":
        vista = fx_scelta_tua(arg, int(parti[2]), cfg, st, pf_all)
        edit(mid, *vista) if cq["message"].get("text") else send(*vista)
        return
    if tipo == "fg":
        png = fx_grafico(cfg, pf_all)
        if png:
            send_photo(png, "📈 <b>Conti Forex simulati</b>: tu e le due strategie", _kb([[("💱 Forex", "fh|")]]))
        else:
            send("📈 Il grafico Forex aggiunge un punto all'ora: riprova tra qualche ora.")
        return
    if tipo == "fa":
        av = cfg["forex"]["avvisi"]
        av.remove(arg) if arg in av else av.append(arg)
    elif tipo == "fl":
        cfg["forex"]["leva"] = int(arg)
    elif tipo == "fe":
        cfg["forex"]["chiusura_sera"] = not cfg["forex"]["chiusura_sera"]
    if tipo in ("fa", "fl", "fe"):
        save_json(CONFIG_FILE, cfg)
    vista = {"fh": lambda: fx_home(cfg, st, pf_all), "fp": lambda: fx_msg_posizione(arg, cfg, pf_all),
             "fr": lambda: fx_msg_report(cfg, pf_all), "fm": lambda: fx_msg_apri(arg, cfg, st), "fd": lambda: fx_msg_coppie(cfg, st),
             "ft": lambda: fx_msg_strategie(cfg), "fa": lambda: fx_msg_strategie(cfg),
             "fi": lambda: fx_msg_rischio(cfg), "fl": lambda: fx_msg_rischio(cfg),
             "fe": lambda: fx_msg_rischio(cfg)}[tipo]()
    edit(mid, *vista) if cq["message"].get("text") else send(*vista)


# ================================================================= comandi testuali
AIUTO = """🤖 <b>Come si usa</b>
Usa i pulsanti in basso 👇 oppure i comandi.

<b>Forex</b> (soldi finti, conto separato)
/forex – conto, obiettivo, segnali, strategie
/analisi – l'ultima analisi dei mercati
/crolli – azioni USA crollate in apertura
/fxreset – ricomincia il conto Forex

<b>Simulatore</b> (soldi finti, costi eToro)
Ogni ordine va confermato e ha un numero.
/compra NVDA 100 – compra 100 € di NVDA
/vendi NVDA – vende tutta la posizione
/stop NVDA 5 · /target NVDA 10 · /trailing NVDA 8
/portafoglio · /storico · /report · /grafico
/reset – ricomincia da capo (700 €)
/giornaliero – chiusura automatica a fine giornata
/aggiorna – scarica l'ultima versione da GitHub

<b>Simboli</b>
/aggiungi NVDA · /aggiungi ISP.MI · /aggiungi oro
/aggiungi BTC crypto · /rimuovi BTC

<b>Alert</b>
/sopra BTC 100000 · /sotto BTC 80000 · /sopra BTC off
/variazione crypto 3 · /rsi on|off · /orario 21:00

<b>Costi</b>
/costi – mostra commissioni usate

Più comandi in un solo messaggio: uno per riga.
⚠️ Tutto simulato: nessun ordine reale, non è un consiglio di investimento."""


def _sym_ok(sym, cfg):
    if sym not in cfg["lista"]:
        send(f"{sym} non è nella lista: prima /aggiungi {sym}")
        return False
    return True


def imposta_livello(sym, campo, val, pf_all):
    p = pf_all["man"]["pos"].get(sym)
    if not p:
        send(f"Non hai {sym} nel portafoglio simulato.")
        return
    p[campo] = val
    save_json(PF_FILE, pf_all)


def comando(testo, cfg, st, pf_all):
    testo = MENU_TESTI.get(testo.strip(), testo)
    parti = testo.strip().split()
    if not parti:
        return
    cmd = parti[0].lower().split("@")[0]
    a = parti[1:]
    lista = cfg["lista"]

    if cmd in ("/start", "/aiuto", "/help"):
        send(AIUTO, MENU)
    elif cmd == "/prezzi":
        send(msg_prezzi(cfg), tastiera_prezzi(cfg))
    elif cmd in ("/forex", "/fx"):
        send(*fx_home(cfg, st, pf_all))
    elif cmd == "/crolli":
        send(*cr_msg(cfg, st, pf_all))
    elif cmd == "/analisi":
        cmd_analisi(testo, cfg, st)
    elif cmd == "/fxreset":
        pf_all["fx"] = {k: fx_conto(cfg) for k in FX_NOMI}
        save_json(PF_FILE, pf_all)
        send(f"🔄 Conto Forex ricominciato: {fmt_eur(cfg['forex']['capitale'])} finti, obiettivo "
             f"{cfg['forex']['obiettivo_pct']:g}% in {cfg['forex']['giorni']} giorni.")
    elif cmd == "/riepilogo":
        send(riepilogo(cfg, pf_all))
    elif cmd in ("/portafoglio", "/pf"):
        t, kb = msg_portafoglio("man", cfg, pf_all)
        send(t, kb)
    elif cmd == "/storico":
        send(msg_storico("man", pf_all))
    elif cmd == "/report":
        send(msg_report(cfg, pf_all), _kb([[("📈 Grafico", "g|_pf")]]))
    elif cmd == "/strategie":
        t, kb = msg_strategie(cfg)
        send(t, kb)
    elif cmd == "/grafico":
        if a and a[0].upper() in lista:
            invia_grafico(a[0].upper(), cfg, pf_all)
        else:
            invia_grafico("_pf", cfg, pf_all)
    elif cmd == "/compra" and len(a) == 2:
        try:
            chiedi_compra(a[0].upper(), parse_num(a[1]), cfg, st, pf_all)
        except ValueError as e:
            send(f"❌ {e}")
    elif cmd == "/vendi" and len(a) >= 1:
        try:
            chiedi_vendi(a[0].upper(), cfg, st, pf_all)
        except ValueError as e:
            send(f"❌ {e}")
    elif cmd in ("/stop", "/target", "/trailing") and len(a) == 2:
        campo = {"/stop": "stop_pct", "/target": "target_pct", "/trailing": "trailing_pct"}[cmd]
        val = None if a[1].lower() == "off" else abs(parse_num(a[1]))
        imposta_livello(a[0].upper(), campo, val, pf_all)
        send(f"🎯 {cmd[1:].capitalize()} di {a[0].upper()}: {'tolto' if val is None else f'{val:g}%'}",
             _kb([[("🔍 Scheda", f"x|{a[0].upper()}")]]))
    elif cmd == "/reset":
        if a and a[0].lower() == "conferma":
            cap = cfg["simulatore"]["capitale"]
            prezzi, forex, crolli = pf_all.get("prezzi", {}), pf_all.get("fx", {}), pf_all.get("crolli", [])
            pf_all.clear()
            pf_all.update({k: nuovo_pf(cap) for k in NOMI_PF})
            pf_all["prezzi"], pf_all["fx"], pf_all["crolli"] = prezzi, forex, crolli
            save_json(PF_FILE, pf_all)
            send(f"🔄 Simulazione ricominciata: {fmt_eur(cap)} per ogni portafoglio.")
        else:
            send("⚠️ Cancella tutte le operazioni simulate e riparte da 700 €.",
                 _kb([[("✅ Sì, ricomincia", "reset|ok"), ("❌ Annulla", "reset|no")]]))
    elif cmd == "/giornaliero":
        g = cfg["giornaliero"]
        if a and a[0].lower() in ("on", "off"):
            g["attivo"] = a[0].lower() == "on"
        elif len(a) == 2 and a[0].lower() in GRUPPI:
            try:
                hh, mm = map(int, a[1].split(":"))
                g[a[0].lower()] = f"{hh:02d}:{mm:02d}"
            except Exception:
                send("Esempio: /giornaliero usa 21:50")
                return
        elif a and a[0].lower() == "ora":
            for gr in GRUPPI:
                chiudi_gruppo(gr, cfg, pf_all, st)
            return
        save_json(CONFIG_FILE, cfg)
        send("🔔 <b>Chiusura giornaliera</b>: " + ("attiva" if g["attivo"] else "spenta") + "\n" + pre([
            f"Milano      {g['milano']}", f"USA/materie {g['usa']}", f"Crypto      {g['crypto']}"]) +
             "\n/giornaliero on|off · /giornaliero usa 21:50 · /giornaliero ora",
             _kb([[("🔕 Spegni" if g["attivo"] else "🔔 Accendi", "gio|toggle"),
                   ("⏹ Chiudi tutto ora", "gio|ora")]]))
    elif cmd == "/costi":
        c = cfg["costi"]
        send("💸 <b>Costi simulati</b> (stile eToro, conto in EUR)\n" + pre([
            f"Cambio EUR↔USD   {fmt(c['cambio_pct'], 2)}%",
            f"Azioni           {fmt(c['comm_azioni_usd'], 2)} $ a operazione",
            f"Crypto           {fmt(c['crypto_pct'], 2)}% acquisto e vendita",
            f"Materie prime    {fmt(c['materie_pct'], 2)}% spread (CFD)"]) +
             "\n<i>Commissioni overnight dei CFD non incluse.</i>")
    elif cmd == "/lista":
        righe = []
        for sym, i in lista.items():
            sog = []
            if i.get("sopra") is not None:
                sog.append(f"↑{fmt(i['sopra'])}")
            if i.get("sotto") is not None:
                sog.append(f"↓{fmt(i['sotto'])}")
            righe.append(f"{sym[:8]:<8} {i.get('tv', i['tipo'])[:14]:<14} {' '.join(sog)}")
        vp = cfg["variazione_pct"]
        send("📋 <b>Lista</b>\n" + pre(righe) +
             f"\nVariazione 1h: crypto ±{vp['crypto']:g}%, azioni ±{vp['azione']:g}%\n"
             f"RSI: {'on' if cfg['rsi']['attivo'] else 'off'} · Riepilogo: {cfg['ora_riepilogo']}")
    elif cmd == "/aggiungi":
        if not a:
            send("Esempi:\n/aggiungi NVDA\n/aggiungi ISP.MI\n/aggiungi oro\n/aggiungi BTC crypto")
            return
        sym = a[0].upper().replace("$", "")
        t = a[1].lower() if len(a) > 1 else ""
        if t.startswith(("cry", "cri", "coin")):
            tipi = ["crypto"]
        elif t.startswith(("az", "stock", "titol", "etf", "mat", "comm")) or sym in FUTURES or "." in sym \
                or "=" in sym or ":" in sym:
            tipi = ["azione"]
        else:
            tipi = ["azione", "crypto"]  # prima le azioni: evita token crypto omonimi
        errori = []
        for tipo in tipi:
            info = {"tipo": tipo, "sopra": None, "sotto": None}
            try:
                d = dati(sym, info, cfg)
                if d["prezzo"] is None:
                    raise ValueError("nessun prezzo")
                lista[sym] = info
                save_json(CONFIG_FILE, cfg)
                extra = f" [{info['tv']}]" if info.get("tv") else " [crypto]"
                send(f"✅ {sym}{extra}: {fmt(d['prezzo'])} {d['valuta']}")
                return
            except Exception as e:
                log.warning("aggiungi %s %s: %s", sym, tipo, e)
                errori.append(f"{tipo}: {str(e)[:90]}")
        send(f"❌ Non trovo {sym}.\n" + "\n".join(errori))
    elif cmd == "/rimuovi" and len(a) == 1:
        sym = a[0].upper()
        if lista.pop(sym, None):
            st.get("simboli", {}).pop(sym, None)
            save_json(CONFIG_FILE, cfg)
            send(f"🗑 Rimosso {sym}")
        else:
            send(f"{sym} non è nella lista")
    elif cmd in ("/sopra", "/sotto") and len(a) == 2:
        sym, lato = a[0].upper(), cmd[1:]
        if not _sym_ok(sym, cfg):
            return
        if a[1].lower() == "off":
            lista[sym][lato] = None
            send(f"Alert {lato} di {sym} rimosso")
        else:
            lista[sym][lato] = parse_num(a[1])
            st.get("simboli", {}).get(sym, {}).pop(f"scattato_{lato}", None)
            send(f"🔔 Ti avviso quando {sym} va {lato} {fmt(lista[sym][lato])}")
        save_json(CONFIG_FILE, cfg)
    elif cmd == "/variazione" and len(a) == 2:
        tipo = "azione" if a[0].lower().startswith("azion") else "crypto"
        cfg["variazione_pct"][tipo] = abs(parse_num(a[1]))
        save_json(CONFIG_FILE, cfg)
        send(f"Ok: alert {tipo} se ±{cfg['variazione_pct'][tipo]:g}% in 1h")
    elif cmd == "/rsi" and len(a) == 1 and a[0].lower() in ("on", "off"):
        cfg["rsi"]["attivo"] = a[0].lower() == "on"
        save_json(CONFIG_FILE, cfg)
        send(f"RSI {a[0].lower()}")
    elif cmd == "/orario" and len(a) == 1:
        try:
            hh, mm = map(int, a[0].split(":"))
            assert 0 <= hh < 24 and 0 <= mm < 60
        except Exception:
            send("Esempio: /orario 21:00")
            return
        cfg["ora_riepilogo"] = f"{hh:02d}:{mm:02d}"
        st.pop("riepilogo_del", None)
        save_json(CONFIG_FILE, cfg)
        send(f"Ok: riepilogo ogni giorno alle {cfg['ora_riepilogo']}")
    elif cmd == "/stato":
        up = int((time.time() - st.get("avvio", time.time())) / 60)
        send("🟢 <b>Stato</b>\n" + pre([f"Versione    {VERSIONE}",
                                        f"Attivo da   {up // 60}h {up % 60}m",
                                        f"Controllo   {st.get('ultimo_controllo', 'mai')}",
                                        f"Simboli     {len(lista)}",
                                        f"Ogni        {cfg['intervallo_minuti']} min"]),
             _kb([[("🔄 Aggiorna", "agg|ok"), ("↩️ Versione prima", "agg|back")]]))
    elif cmd == "/aggiorna":
        save_json(STATE_FILE, st)
        save_json(PF_FILE, pf_all)
        aggiorna(forza=bool(a and a[0].lower() == "forza"))
    elif cmd == "/ripristina":
        ripristina()
    else:
        send("Comando non riconosciuto. Usa i pulsanti in basso o /aiuto", MENU)


def invia_grafico(cosa, cfg, pf_all):
    try:
        if cosa == "_pf":
            png = grafico_portafogli(pf_all)
            if not png:
                send("📈 Il grafico dei portafogli si riempie ora dopo ora: riprova tra qualche ora.")
                return
            send_photo(png, "📈 <b>Portafogli simulati</b>: tu vs strategie",
                       _kb([[("📊 Report", "menu|report"), ("💼 Portafoglio", "pf|man")]]))
        else:
            png = grafico_simbolo(cosa, cfg, pf_all)
            if not png:
                send(f"📈 Per {cosa} sto ancora raccogliendo i prezzi (1 punto all'ora): riprova più tardi.")
                return
            send_photo(png, f"📈 <b>{cosa}</b> · ▲ acquisti  ◆ vendite",
                       _kb([[("🔍 Scheda", f"x|{cosa}")]]))
    except Exception as e:
        log.warning("grafico: %s", e)
        send(f"❌ Grafico non disponibile: {str(e)[:80]}")


# ================================================================= pulsanti
def tastiera_livelli(sym, p):
    def b(t, c, attivo):
        return (("✅ " if attivo else "") + t, c)
    s, tg, tr = p.get("stop_pct"), p.get("target_pct"), p.get("trailing_pct")
    return _kb([
        [b(f"Stop {x}%", f"lv|{sym}|stop_pct|{x}", s == x) for x in (3, 5, 8, 10)],
        [b(f"Target {x}%", f"lv|{sym}|target_pct|{x}", tg == x) for x in (5, 10, 15, 20)],
        [b(f"Trailing {x}%", f"lv|{sym}|trailing_pct|{x}", tr == x) for x in (5, 8, 10)],
        [("Togli stop", f"lv|{sym}|stop_pct|off"), ("Togli target", f"lv|{sym}|target_pct|off"),
         ("Togli trail", f"lv|{sym}|trailing_pct|off")],
        [("⬅️ Scheda", f"x|{sym}")]])


def callback(cq, cfg, st, pf_all):
    data = cq.get("data", "")
    mid = cq["message"]["message_id"]
    if (cq["message"].get("text") or "").startswith("🌅"):
        cq["message"]["text"] = ""  # l'analisi resta leggibile: le risposte arrivano in un messaggio nuovo
    parti = data.split("|")
    tipo = parti[0]
    try:
        if tipo == "x":  # scheda simbolo
            sym = parti[1]
            if sym not in cfg["lista"]:
                answer_cb(cq["id"], "Simbolo non più in lista")
                return
            answer_cb(cq["id"])
            t, kb = scheda(sym, cfg, st, pf_all)
            edit(mid, t, kb) if cq["message"].get("text") else send(t, kb)
        elif tipo == "menu":
            answer_cb(cq["id"])
            if parti[1] == "prezzi":
                edit(mid, msg_prezzi(cfg), tastiera_prezzi(cfg)) if cq["message"].get("text") \
                    else send(msg_prezzi(cfg), tastiera_prezzi(cfg))
            elif parti[1] == "report":
                send(msg_report(cfg, pf_all), _kb([[("📈 Grafico", "g|_pf")]]))
        elif tipo == "b":  # compra
            sym, imp = parti[1], float(parti[2])
            answer_cb(cq["id"])
            chiedi_compra(sym, imp, cfg, st, pf_all, mid)
        elif tipo == "s":  # vendi
            answer_cb(cq["id"])
            chiedi_vendi(parti[1], cfg, st, pf_all, mid)
        elif tipo == "ok":
            answer_cb(cq["id"])
            esegui_ordine(parti[1], mid, cfg, st, pf_all)
        elif tipo == "no":
            answer_cb(cq["id"], "Annullato")
            annulla_ordine(parti[1], mid, st)
        elif tipo in ("cr", "ct", "cs"):
            answer_cb(cq["id"])
            if tipo == "ct":
                cfg["crolli"]["attivo"] = not cfg["crolli"]["attivo"]
                save_json(CONFIG_FILE, cfg)
            vista = msg_strategie(cfg) if tipo == "cs" else cr_msg(cfg, st, pf_all)
            edit(mid, *vista) if cq["message"].get("text") else send(*vista)
        elif tipo == "cn":
            answer_cb(cq["id"])
            edit(mid, "🚫 Segnale ignorato. Non ho usato soldi.", _kb([[("📉 Crolli in apertura", "cr|")]]))
        elif tipo == "cb":  # compra da un segnale di crollo: il titolo entra nella lista per seguirne stop e target
            answer_cb(cq["id"])
            sym = parti[1].split(":")[1]
            if sym not in cfg["lista"]:
                cfg["lista"][sym] = {"tipo": "azione", "sopra": None, "sotto": None, "tv": parti[1]}
                save_json(CONFIG_FILE, cfg)
            chiedi_compra(sym, float(parti[2]), cfg, st, pf_all, mid)
        elif tipo == "an":
            answer_cb(cq["id"])
            cmd_analisi("", cfg, st)
        elif tipo in ("fh", "fp", "fr", "fd", "ft", "fa", "fi", "fl", "fe", "fg", "fs", "fc", "fm", "fn"):
            fx_callback(parti, cq, cfg, st, pf_all)
        elif tipo == "st":  # menu stop/target
            sym = parti[1]
            p = pf_all["man"]["pos"].get(sym)
            if not p:
                answer_cb(cq["id"], "Non hai questa posizione")
                return
            answer_cb(cq["id"])
            edit(mid, f"🎯 <b>{sym}</b> · scegli stop loss, target e trailing stop\n"
                      f"<i>Percentuali calcolate dal prezzo di carico ({fmt(p['entrata'])} {p['valuta']}).</i>",
                 tastiera_livelli(sym, p))
        elif tipo == "lv":  # imposta livello
            sym, campo, val = parti[1], parti[2], parti[3]
            v = None if val == "off" else float(val)
            imposta_livello(sym, campo, v, pf_all)
            p = pf_all["man"]["pos"].get(sym)
            answer_cb(cq["id"], "Fatto")
            if p:
                stop, target, trail, _ = livelli(p)
                r = []
                if stop:
                    r.append(f"Stop     {fmt(stop):>10} {p['valuta']}")
                if target:
                    r.append(f"Target   {fmt(target):>10} {p['valuta']}")
                if trail:
                    r.append(f"Trailing {fmt(trail):>10} {p['valuta']}")
                edit(mid, f"🎯 <b>{sym}</b> · livelli aggiornati\n" + (pre(r) if r else "Nessun livello attivo"),
                     tastiera_livelli(sym, p))
        elif tipo == "g":  # grafico
            answer_cb(cq["id"], "Preparo il grafico…")
            invia_grafico(parti[1], cfg, pf_all)
        elif tipo == "pf":  # portafoglio
            answer_cb(cq["id"])
            t, kb = msg_portafoglio(parti[1], cfg, pf_all)
            edit(mid, t, kb) if cq["message"].get("text") else send(t, kb)
        elif tipo == "h":  # storico
            answer_cb(cq["id"])
            send(msg_storico(parti[1], pf_all), _kb([[("💼 Portafoglio", f"pf|{parti[1]}")]]))
        elif tipo == "sig":
            sim = cfg["simulatore"]
            sim["notifica_segnali"] = not sim["notifica_segnali"]
            save_json(CONFIG_FILE, cfg)
            answer_cb(cq["id"], "Notifiche " + ("accese" if sim["notifica_segnali"] else "spente"))
            t, kb = msg_strategie(cfg)
            edit(mid, t, kb)
        elif tipo == "gio":
            answer_cb(cq["id"])
            if parti[1] == "menu":
                comando("/giornaliero", cfg, st, pf_all)
            elif parti[1] == "toggle":
                comando("/giornaliero " + ("off" if cfg["giornaliero"]["attivo"] else "on"), cfg, st, pf_all)
            else:
                comando("/giornaliero ora", cfg, st, pf_all)
        elif tipo == "agg":
            answer_cb(cq["id"], "Controllo aggiornamenti…")
            save_json(STATE_FILE, st)
            save_json(PF_FILE, pf_all)
            if parti[1] == "back":
                ripristina()
            else:
                aggiorna()
        elif tipo == "reset":
            answer_cb(cq["id"])
            if parti[1] == "ok":
                comando("/reset conferma", cfg, st, pf_all)
            edit(mid, "Reset " + ("fatto ✅" if parti[1] == "ok" else "annullato"))
        else:
            answer_cb(cq["id"])
    except ValueError as e:
        answer_cb(cq["id"], str(e))
        send(f"❌ {e}")
    except Exception as e:
        log.exception("callback %s", data)
        answer_cb(cq["id"], "Errore")
        send(f"❌ Errore: {str(e)[:100]}")


def elabora(u, cfg, st, pf_all):
    """Gestisce un aggiornamento di Telegram (messaggio o pulsante)."""
    global _BUFFER
    st["offset"] = u["update_id"] + 1
    if "callback_query" in u:
        cq = u["callback_query"]
        if str(cq.get("message", {}).get("chat", {}).get("id")) == CHAT_ID:
            callback(cq, cfg, st, pf_all)
        return
    msg = u.get("message") or {}
    if str(msg.get("chat", {}).get("id")) != CHAT_ID:
        return  # ignora chiunque non sia tu
    testo = msg.get("text", "")
    att = st.pop("attesa_importo", None)
    if att and time.time() - att["t"] < 600 and re.fullmatch(r"\s*\d+([.,]\d+)?\s*€?\s*", testo):
        try:
            fx_chiedi_apri(att["sid"], round(parse_num(testo.strip()), 2), cfg, st, pf_all, None)
        except ValueError as e:
            send(f"❌ {e}")
        return
    if "docs.google.com/document/" in testo and not testo.strip().startswith("/"):
        cmd_analisi(testo, cfg, st)
        return
    righe = [r.strip() for r in testo.splitlines()
             if r.strip().startswith("/") or r.strip() in MENU_TESTI]
    if not righe:
        if testo.strip():
            send("Usa i pulsanti in basso 👇 o /aiuto", MENU)
        return
    multi = len(righe) > 1
    if multi:
        _BUFFER = []
    for r in righe:
        try:
            comando(r, cfg, st, pf_all)
        except Exception as e:
            log.exception("comando %s", r)
            send(f"❌ Errore in {r}: {str(e)[:100]}")
    if multi:
        risposte, _BUFFER = _BUFFER, None
        testo = "\n".join(risposte)
        for i in range(0, len(testo), 3800):
            send(testo[i:i + 3800])


def elabora_coda(cfg, st, pf_all, attesa=0):
    """Elabora i messaggi arrivati; aspetta al massimo `attesa` secondi il primo."""
    while True:
        try:
            u = CODA.get(timeout=attesa) if attesa else CODA.get_nowait()
        except queue.Empty:
            return
        attesa = 0
        try:
            elabora(u, cfg, st, pf_all)
        except Exception:
            log.exception("elabora")
        salva_stato(st)


_ULTIMO_STATO = ""


def salva_stato(st):
    """Scrive su disco solo se qualcosa è cambiato."""
    global _ULTIMO_STATO
    ora = json.dumps(st)
    if ora != _ULTIMO_STATO:
        save_json(STATE_FILE, st)
        _ULTIMO_STATO = ora


# ================================================================= main
def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("Manca TELEGRAM_TOKEN o CHAT_ID in ~/.bot_env")
    cfg = load_json(CONFIG_FILE, DEFAULT_CONFIG)
    if not cfg.get("migrato_81"):  # avvisi RSI spenti una volta sola: si riaccendono con /rsi on
        cfg["rsi"]["attivo"], cfg["migrato_81"] = False, True
    save_json(CONFIG_FILE, cfg)
    st = load_json(STATE_FILE, {})
    pf_all = load_pf(cfg)
    st["avvio"] = time.time()
    log.info("Bot avviato")
    send(f"🟢 <b>Bot avviato</b> · versione {VERSIONE}\nUsa i pulsanti in basso 👇", MENU)
    threading.Thread(target=ricevitore, args=(st.get("offset", 0),), daemon=True).start()
    ultimo = ultimo_fx = ultimo_cr = 0.0
    partenza = time.time()
    while True:
        elabora_coda(cfg, st, pf_all, attesa=2)
        if time.time() - ultimo_fx >= cfg["forex"]["intervallo_minuti"] * 60:
            ultimo_fx = time.time()
            try:
                fx_controlla(cfg, st, pf_all)
            except Exception:
                log.exception("forex")
        if time.time() - ultimo_cr >= 60:
            ultimo_cr = time.time()
            try:
                cr_controlla(cfg, st, pf_all)
            except Exception:
                log.exception("crolli")
        if time.time() - ultimo >= cfg["intervallo_minuti"] * 60:
            ultimo = time.time()
            try:
                controlla(cfg, st, pf_all)
            except Exception:
                log.exception("controllo")
        try:
            forse_riepilogo(cfg, st, pf_all)
            forse_chiusura(cfg, st, pf_all)
            forse_analisi(cfg, st)
            controlla_aggiornamenti(st)
        except Exception:
            log.exception("riepilogo/chiusura/aggiornamenti")
        if os.path.exists(FLAG_PROVA) and time.time() - partenza > 120:
            os.remove(FLAG_PROVA)  # la nuova versione gira da 2 minuti: ok
        salva_stato(st)


if __name__ == "__main__":
    main()
