#!/bin/sh
# Выкатка Cappi Core: тесты → rsync → docker compose. Красный тест — стоп.
#
# Раньше тесты перед выкаткой запускались по договорённости. Скрипт делает
# договорённость обязательной: без зелёных тестов ничего не уезжает.
#
# В гейте тринадцать файлов из пятнадцати. До 05.10.2026 их было пять, и среди них
# не было ни одной сверки цифр с Syrve: «данные» и «отказы» гоняли руками
# и по памяти. Порядок не алфавитный — впереди то, что считается быстро и
# без сети, чтобы красное падало раньше, чем мы займём слоты лицензии.
# Вне гейта остались «краш», «хаос» и «скорость»: первые два проверяют
# то же, что «отказы», только шире и вдесятеро дольше, третий меряет
# время живых экранов и зависит от того, как сейчас отвечает Syrve.
set -e
set -f        # маски в EXCL — для rsync, шелл их разворачивать не должен
cd "$(dirname "$0")/.."

# .claude (рабочие деревья соседних сессий) и analytics_* (выгрузки для
# аналитиков, в том числе заказы с хешами клиентов) на сервер не нужны:
# 06.12.2026 они уехали бы туда вместе с кодом — 70 МБ чужого боту.
EXCL="--exclude .git --exclude __pycache__ --exclude menu.json --exclude *.log --exclude data
      --exclude выгрузка --exclude аналитика --exclude .claude --exclude analytics_*
      --exclude .mcp.json"
if [ "${1:-}" = "--check" ]; then
    # Ничего не меняет: что уедет и что сотрётся на сервере.
    rsync -azn --delete --itemize-changes $EXCL ./ cappi-bot:~/app/cappi-core/ | grep -v '^\.d'
    echo "=== сверка готова"; exit 0
fi

if pgrep -f "Cappi-Core/bot.py" >/dev/null 2>&1; then
    echo "локальный bot.py запущен — второй поллер поделит сообщения с сервером"; exit 1
fi
for t in tests/сеть.py tests/неделя_расписание.py tests/прогноз.py tests/чат_смены.py \
         tests/приказ.py tests/таблица.py tests/права.py tests/рассылки.py tests/рассылки_кнопки.py tests/паспорт.py tests/согласование.py tests/апи.py tests/выдача.py tests/непонятые.py \
         tests/отказы.py tests/данные.py selftest.py; do
    echo "== $t"; python3 "$t" >/tmp/выкатка.log 2>&1 || { tail -15 /tmp/выкатка.log; echo "❌ $t красный — не выкатываю"; exit 1; }
    tail -1 /tmp/выкатка.log
done

rsync -az --delete $EXCL ./ cappi-bot:~/app/cappi-core/
ssh cappi-bot 'cd ~/app/cappi-core && docker compose -f deploy/docker-compose.yml up -d --build 2>&1 | tail -1 \
  && sleep 5 && docker logs cappi-core --tail 3 && [ "$(docker ps -q -f name=^cappi-core$ | wc -l)" = 1 ]'
echo "✅ выкачено"
