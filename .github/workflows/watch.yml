name: vinted-watch

# Les scans sont déclenchés par cron-job.org toutes les 10 minutes (fiable).
# Le cron GitHub interne est DÉSACTIVÉ pour éviter les runs concurrents
# qui provoquaient des conflits de sauvegarde.
on:
  workflow_dispatch:           # bouton "Run workflow" + appels de cron-job.org

permissions:
  contents: write              # pour sauvegarder seen.json dans le repo

concurrency:
  group: vinted-watch
  cancel-in-progress: false

jobs:
  watch:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Récupérer le code
        uses: actions/checkout@v4

      - name: Installer Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Installer les dépendances
        run: python3 -m pip install -r requirements.txt

      - name: Scanner Vinted
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          NTFY_TOPIC: ${{ secrets.NTFY_TOPIC }}
        run: python3 bot.py --config config.iphone.json --once

      - name: Sauvegarder la mémoire des annonces déjà vues
        run: |
          git config user.name "vinted-bot"
          git config user.email "vinted-bot@users.noreply.github.com"
          git add seen.json
          if git diff --cached --quiet; then
            echo "Rien à sauvegarder."
            exit 0
          fi
          git commit -m "maj seen.json"
          # jusqu'à 5 tentatives : on récupère les changements distants puis on repush
          for i in 1 2 3 4 5; do
            if git push; then
              echo "Sauvegardé (essai $i)."
              exit 0
            fi
            echo "Push refusé, synchronisation et nouvel essai ($i)..."
            git pull --rebase --autostash origin main || true
            sleep 5
          done
          echo "Impossible de sauvegarder après 5 essais."
          exit 1
