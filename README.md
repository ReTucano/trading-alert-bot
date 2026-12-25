# trading-alert-bot

Bot Telegram che gira 24/7 su un vecchio telefono Android (Termux) e fa due cose:

1. **Alert di mercato** su crypto, azioni (USA e Borsa di Milano) e materie prime: soglie di prezzo, variazioni veloci, RSI, riepilogo serale.
2. **Simulatore di trading** (paper trading, soldi finti) con costi realistici stile eToro: cambio EUR/USD, commissioni, stop loss, target, trailing stop e chiusura automatica a fine giornata. Confronta il portafoglio manuale con due strategie automatiche (Rimbalzo RSI, Trend EMA).

> ⚠️ Progetto didattico. Nessun ordine reale viene inviato e nulla di quanto prodotto è un consiglio di investimento.

## Funzioni

- **Forex simulato** su conto separato: segnali di acquisto e vendita, importo scelto dall'utente, leva, spread, stop, target e obiettivo mensile. Strategie: Breakout 24 ore e Rientro nelle bande, ognuna con un conto automatico di confronto.
- **Crolli in apertura**: segue le azioni USA che aprono a −4% o peggio e confronta il risultato con costi alti e bassi.
- **Ordini usa e getta**: ogni ordine ha un numero, va confermato una volta e non può essere eseguito due volte.
- Interfaccia a pulsanti Telegram (menu fisso + inline keyboard): prezzi, scheda titolo, compra/vendi, stop/target, grafici, report.
- Dati gratuiti senza chiavi: Binance (crypto, EUR/USD), TradingView scanner (azioni, futures), grafici con quickchart.io.
- P&L scomposto in effetto prezzo, effetto cambio e costi.
- Report e grafico dell'andamento dei portafogli per valutare le strategie nel tempo.
- Aggiornamento da Telegram (⚙️ Stato → 🔄 Aggiorna) con rollback automatico se la nuova versione non parte.

## Installazione (Termux)

```bash
pkg install python curl -y
# salva token e chat ID del tuo bot in ~/.bot_env:
#   TELEGRAM_TOKEN=...
#   CHAT_ID=...
curl -fsSL https://raw.githubusercontent.com/ReTucano/trading-alert-bot/main/installa.sh | bash
```

Comandi in Termux: `bot-start`, `bot-stop`, `bot-restart`, `bot-log`, `bot-update`.

## Stack

Python 3 · requests · Telegram Bot API (long polling) · Termux / Termux:Boot
