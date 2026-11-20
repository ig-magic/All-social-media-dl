#!/usr/bin/env bash
set -e
cd /home/user/insta_dp_bot
python3 -c "import telegram, requests, dotenv, instaloader" 2>/dev/null || pip install -q -r requirements.txt
exec python3 -u bot.py
