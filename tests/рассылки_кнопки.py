"""Кнопки карточки рассылок: ключ, доступ, передача нажатия без своих проверок. Офлайн."""
import sys
sys.path.insert(0, '.')

import os
import tempfile

import access
import cappi
import согласование
import рассылки_кнопки as рк

_п = tempfile.mkdtemp()
согласование.ПАПКА, согласование.КАРТОЧКИ, согласование.РЕШЕНИЯ = (
    _п, os.path.join(_п, "к.json"), os.path.join(_п, "р.jsonl"))

беды = []
КЛЮЧ = "m" * 40
cappi.cfg = lambda: {"MAILINGS_JARVIS_KEY": КЛЮЧ, "MAILINGS_URL": "http://x:8790"}
access.есть_доступ = lambda uid: int(uid) in (1, 2)
access.можно = lambda uid, что: int(uid) in (1, 2)

if not рк.свой("Bearer " + КЛЮЧ):
    беды.append("свой ключ не принят")
for плохой in ("Bearer чужой", "", None, "Bearer " + КЛЮЧ[:-1]):
    if рк.свой(плохой):
        беды.append(f"принят чужой ключ {плохой!r}")

сказано = []
say = lambda chat, текст, inline=None: сказано.append((chat, текст, inline)) or {"ok": True}
n = рк.показать({"вид": "card", "кому": [1, 2, 3], "текст": "Карточка", "код": "ZIMA14", "токен": "t1"}, say)
if n != 2 or [c for c, _, _ in сказано] != [1, 2]:
    беды.append(f"карточку получил не тот: {сказано}")
if сказано[0][2][0][0]["callback_data"] != "ml:go:t1":
    беды.append("нет кнопки Утвердить")
for плохо in ({"вид": "rm", "кому": [1]}, {"вид": "card", "кому": [1], "токен": ""},
              {"вид": "card", "кому": [1], "токен": "x" * 70}):
    try:
        рк.показать(плохо, say)
        беды.append(f"принял {плохо}")
    except ValueError:
        pass

зовы = []
def post(путь, тело):
    зовы.append((путь, тело))
    return {"ok": False, "причины": ["старт 22:00 вне окна 10:00–21:00"]}
сказано.clear()
q = {"data": "ml:go:t1", "from": {"id": 2}, "message": {"chat": {"id": 2}}}
рк.нажали(q, say, post=post)
if зовы != [("/v1/launch", {"токен": "t1", "кто": 2, "слова": "Утвердить (кнопка в Джарвисе)"})]:
    беды.append(f"нажатие ушло не так: {зовы}")
if "вне окна" not in сказано[-1][1]:
    беды.append("причину отказа не показал")
def лёг(путь, тело):
    raise OSError("нет связи")
рк.нажали({"data": "ml:st:ZIMA14", "from": {"id": 1}, "message": {"chat": {"id": 1}}}, say, post=лёг)
if "не ответил" not in сказано[-1][1]:
    беды.append("падение сервиса не объяснил")

print("\n".join(беды) or "рассылки_кнопки: всё сходится")
sys.exit(1 if беды else 0)
