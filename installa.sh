#!/data/data/com.termux/files/usr/bin/bash
# Installer / aggiornamento di trading-alert-bot per Termux
# Uso:  curl -fsSL https://raw.githubusercontent.com/ReTucano/trading-alert-bot/main/installa.sh | bash
set -e
REPO="https://raw.githubusercontent.com/ReTucano/trading-alert-bot/main"
echo "📦 Installo trading-alert-bot..."
if ! grep -q "CHAT_ID" ~/.bot_env 2>/dev/null; then
  echo "❌ Manca ~/.bot_env con TELEGRAM_TOKEN e CHAT_ID"
  exit 1
fi
pip install -q requests python-dotenv tzdata
mkdir -p ~/bot ~/.termux/boot
curl -fsSL "$REPO/bot.py?t=$(date +%s)" -o ~/bot/bot.py.new
python -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" ~/bot/bot.py.new
[ -f ~/bot/bot.py ] && cp ~/bot/bot.py ~/bot/bot.py.bak
mv ~/bot/bot.py.new ~/bot/bot.py

cat > ~/bot/start.sh << 'EOF'
#!/data/data/com.termux/files/usr/bin/bash
if pgrep -f "bot/loop.sh" > /dev/null; then echo "Il bot è già acceso"; exit 0; fi
termux-wake-lock
nohup bash ~/bot/loop.sh > /dev/null 2>&1 &
echo "🟢 Bot avviato (controlla Telegram)"
EOF

cat > ~/bot/loop.sh << 'EOF'
#!/data/data/com.termux/files/usr/bin/bash
cd ~/bot
while true; do
  python bot.py >> crash.log 2>&1
  code=$?
  if [ $code -ne 0 ] && [ -f .in_prova ] && [ -f bot.py.bak ]; then
    echo "$(date) - nuova versione in errore, ripristino la precedente" >> crash.log
    cp bot.py.bak bot.py
    rm -f .in_prova
    . ~/.bot_env
    curl -s -X POST "https://api.telegram.org/bot$TELEGRAM_TOKEN/sendMessage" \
      -d chat_id="$CHAT_ID" \
      -d text="⚠️ La nuova versione si è bloccata all'avvio: ho rimesso quella precedente." > /dev/null
  fi
  if [ $code -eq 0 ]; then sleep 3; else
    echo "$(date) - bot fermato (codice $code), riavvio tra 30 secondi" >> crash.log
    sleep 30
  fi
done
EOF

cat > ~/bot/stop.sh << 'EOF'
#!/data/data/com.termux/files/usr/bin/bash
pkill -f "bot/loop.sh"; pkill -f "python bot.py"
echo "🔴 Bot fermato"
EOF

cat > ~/.termux/boot/avvia-bot.sh << 'EOF'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
bash ~/bot/start.sh
EOF

chmod +x ~/bot/*.sh ~/.termux/boot/avvia-bot.sh
if ! grep -q "alias bot-update" ~/.bashrc 2>/dev/null; then
  sed -i '/alias bot-/d' ~/.bashrc 2>/dev/null || true
  cat >> ~/.bashrc << 'EOF'
alias bot-start='bash ~/bot/start.sh'
alias bot-stop='bash ~/bot/stop.sh'
alias bot-restart='bash ~/bot/stop.sh; sleep 2; bash ~/bot/start.sh'
alias bot-log='tail -n 40 ~/bot/bot.log ~/bot/crash.log'
alias bot-update='curl -fsSL https://raw.githubusercontent.com/ReTucano/trading-alert-bot/main/installa.sh | bash'
EOF
fi
bash ~/bot/stop.sh > /dev/null 2>&1 || true
sleep 1
bash ~/bot/start.sh
echo ""
echo "✅ Fatto! Da ora gli aggiornamenti si fanno dal bot: ⚙️ Stato → 🔄 Aggiorna"
