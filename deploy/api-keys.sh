#!/bin/bash
# Ключи на чтение: отдельно к Джарвису, отдельно к Джамшуту.
#
#   bash deploy/api-keys.sh core        новый ключ к Джарвису
#   bash deploy/api-keys.sh dzhamshut   новый ключ к Джамшуту
#   bash deploy/api-keys.sh core stop   отключить ключ
#   bash deploy/api-keys.sh segment     ключ сервиса рассылок к сегменту
#                                       гостей (выдача.py) — он отдаёт телефоны,
#                                       поэтому свой файл и своё имя
#
# Ключ попадает только в буфер обмена. На сервер уходит его отпечаток
# (sha256): по нему ключ проверить можно, а восстановить нельзя. Новый
# ключ отменяет прежний с тем же именем, перезапуск ботам не нужен.
set -euo pipefail
WHO=dmytro
FILE=api_keys.json
KIND=read
case "${1:-}" in
  core)      DIR=cappi-core;  NAME="Джарвис" ;;
  dzhamshut) DIR=deliverybot; NAME="Джамшут" ;;
  segment)   DIR=cappi-core;  NAME="Джарвис (сегмент для рассылок)"
             FILE=segment_keys.json; WHO=mailings; KIND=phones ;;
  *) echo "Как запускать: bash deploy/api-keys.sh core | dzhamshut | segment [stop]"; exit 1 ;;
esac
HASH=-
if [ "${2:-}" != stop ]; then
  KEY="${1}_${KIND}_$(openssl rand -hex 24)"
  HASH=$(printf %s "$KEY" | shasum -a 256 | cut -d' ' -f1)
fi
# Имя и отпечаток — не секрет, их можно передать в команде.
ssh -o BatchMode=yes cappi-bot "cd ~/app/$DIR/data && python3 - $WHO $HASH $FILE" <<'P'
import json, os, sys
who, h, f = sys.argv[1:4]
try:
    d = json.load(open(f))
except FileNotFoundError:
    d = {}
d = {k: v for k, v in d.items() if v.get("имя") != who}
if h != "-":
    d[h] = {"имя": who}
fd = os.open(f + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as o:
    json.dump(d, o, ensure_ascii=False)
os.replace(f + ".tmp", f)
P
if [ "$HASH" = - ]; then echo "✅ Ключ к боту $NAME отключён."; exit 0; fi
printf %s "$KEY" | pbcopy
echo "✅ Ключ к боту $NAME создан и лежит в буфере обмена. Вставь его туда, где будешь хранить: второй раз показать нельзя."
