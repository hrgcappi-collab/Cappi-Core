#!/usr/bin/env python3
"""Карточки сервиса рассылок в Джарвисе: показать и передать нажатие.

Связь в обе стороны одним общим ключом `MAILINGS_JARVIS_KEY` (одинаковый в
~/.cappi/api.env Core и в api.env рассылок).

    рассылки → Джарвис   POST /mailings/v1/card  (webhook.py)
        {"вид": "card"|"stop"|"note", "кому": [id], "текст", "код", "токен"}
    Джарвис → рассылки   POST {MAILINGS_URL}/v1/launch|cancel|stop

Джарвис ничего не решает и ничего не проверяет, кроме того, что человек
есть в доступе бота: право на запуск, окно, коды, баланс — проверяет
`карточка.запустить()` у рассылок. Ответ «почему нет» показываем как есть.
"""
import hmac
import json
import urllib.request

import access
import cappi

ВИДЫ = ("card", "stop", "note")


def _ключ():
    return (cappi.cfg().get("MAILINGS_JARVIS_KEY") or "").strip()


def свой(заголовок):
    к = _ключ()
    дано = (заголовок or "").removeprefix("Bearer ").strip()
    return len(к) >= 32 and hmac.compare_digest(дано.encode(), к.encode())


def кнопки(вид, код, токен):
    if вид == "card":
        return [[{"text": "✅ Запускай", "callback_data": f"ml:go:{токен}"}],
                [{"text": "✏️ Править", "callback_data": f"ml:ed:{токен}"},
                 {"text": "✖️ Отмена", "callback_data": f"ml:no:{токен}"}]]
    if вид == "stop":
        return [[{"text": "⛔ Стоп", "callback_data": f"ml:st:{код}"}]]
    return None


def показать(тело, say):
    """Разослать карточку тем из `кому`, у кого есть доступ к боту."""
    вид = тело.get("вид")
    if вид not in ВИДЫ:
        raise ValueError(f"неизвестный вид {вид}")
    код, токен = str(тело.get("код", "")), str(тело.get("токен", ""))
    if вид == "card" and not токен:
        raise ValueError("карточка без токена")
    if len(f"ml:go:{токен}".encode()) > 64 or len(f"ml:st:{код}".encode()) > 64:
        raise ValueError("слишком длинный токен или код для кнопки")
    ушло = 0
    for кто in тело.get("кому") or []:
        if not access.есть_доступ(int(кто)):
            continue
        say(int(кто), str(тело.get("текст", ""))[:3800], inline=кнопки(вид, код, токен))
        ушло += 1
    return ушло


def _post(путь, тело):
    url = (cappi.cfg().get("MAILINGS_URL") or "http://cappi-mailings:8790").rstrip("/") + путь
    req = urllib.request.Request(url, data=json.dumps(тело, ensure_ascii=False).encode(),
                                 headers={"Authorization": f"Bearer {_ключ()}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode() or "{}")


def нажали(q, say, post=None):
    """Кнопка ml:… из карточки. Возвращает текст для человека."""
    post = post or _post
    _, _, arg = q["data"].partition(":")
    act, _, значение = arg.partition(":")
    кто = q["from"]["id"]
    chat = q["message"]["chat"]["id"]
    try:
        if act == "go":
            о = post("/v1/launch", {"токен": значение, "кто": кто,
                                    "слова": "Запускай (кнопка в Джарвисе)"})
            текст = (f"✅ Запущено. Старт {о.get('старт', '')} UTC — до него можно нажать «Стоп»."
                     if о.get("ok") else "Не запустил:\n• " + "\n• ".join(о.get("причины", ["?"])))
            if о.get("ok"):
                return say(chat, текст, inline=кнопки("stop", о.get("рассылка", ""), ""))
        elif act == "no":
            о = post("/v1/cancel", {"токен": значение, "кто": кто})
            текст = "✖️ Карточка отменена." if о.get("ok") else "Не отменил: " + ", ".join(о.get("причины", ["?"]))
        elif act == "st":
            о = post("/v1/stop", {"код": значение, "кто": кто})
            текст = "⛔ Остановлено: кому ещё не ушло — не уйдёт." if о.get("ok") else \
                "Не остановил: " + ", ".join(о.get("причины", ["?"]))
        elif act == "ed":
            текст = "✏️ Напиши в чат рассылок, что поправить, — придёт новая карточка. Эта гаснет при правке."
        else:
            текст = "Кнопка устарела."
    except Exception as e:  # noqa: BLE001 — человеку важнее знать, что не вышло
        текст = f"Сервис рассылок не ответил ({type(e).__name__}). Ничего не запущено — попробуй ещё раз."
    return say(chat, текст)
