#!/bin/sh
# Ключи для отчёта о рассылках — вписать на сервер. Запускает человек.
#
# Ключи набираются вслепую, на Mac никуда не пишутся и в командной строке
# не видны: уходят на сервер через stdin ssh, прямо в data/api.env.
set -e
echo "Ключи вставляются вслепую: на экране ничего не появится — это нормально."
printf "1. Ключ админки сайта (API для анализа): "
stty -echo; trap 'stty echo' EXIT INT TERM
read -r ADM; echo
printf "2. Ключ CappiX (cpx_...): "
read -r CPX; stty echo; echo
[ -n "$ADM" ] && [ -n "$CPX" ] || { echo "Пусто - ничего не записал."; exit 1; }
printf '%s\n%s\n' "$ADM" "$CPX" | ssh cappi-bot '
  set -e; umask 077; cd ~/app/cappi-core/data
  read -r A; read -r C
  cp api.env api.env.before-mailing
  grep -vE "^(ANALYSIS_API_TOKEN|CAPPIX_API_KEY|MAILING_REPORT_TO)=" api.env.before-mailing > api.env.new
  printf "\n# --- Отчёт о рассылках: админка сайта и CappiX, только чтение ---\nANALYSIS_API_TOKEN=%s\nCAPPIX_API_KEY=%s\nMAILING_REPORT_TO=395687418,770891676\n" "$A" "$C" >> api.env.new
  cat api.env.new > api.env; rm api.env.new; chmod 600 api.env
  docker exec cappi-core python3 /app/рассылки.py | head -6'
echo "Готово. Отчёт будет приходить утром в 10:00 тебе и Марине."
