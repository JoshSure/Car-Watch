# Japanese car watcher

Scans Papera and Be Forward, filters (<= 6 yrs old, RHD, <= 50,000 km, 1500-2400 cc),
alerts you on Telegram for new matches.

## Setup
1. Telegram: message @BotFather -> /newbot -> copy the token.
   Send any message to your new bot, then open
   https://api.telegram.org/bot<TOKEN>/getUpdates and copy `"chat":{"id": ...}`.
2. Push this folder to a GitHub repo.
3. Repo -> Settings -> Secrets and variables -> Actions -> add
   `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID`.
4. Actions tab -> car-watch -> Run workflow (first run baselines existing stock).

## Local test (no Telegram messages sent)
    pip install -r requirements.txt
    DRY_RUN=1 python main.py

Edit the filters at the top of main.py.
