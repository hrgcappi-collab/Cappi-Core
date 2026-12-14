#!/usr/bin/env python3
"""Карточки сервиса рассылок в Джарвисе: показать и передать нажатие.

Связь в обе стороны одним общим ключом `MAILINGS_JARVIS_KEY` (одинаковый в
~/.cappi/api.env Core и в api.env рассылок).

    рассылки → Джарвис   POST /mailings/v1/card    (webhook.py)
        {"вид": "card"|"stop"|"note", "кому": [id], "текст", "код", "токен",
         "название"?, "pdf"? (base64), "kpi"? {метрика, цель, срез, окно_часов, расход}}
    рассылки → Джарвис   POST /mailings/v1/groups  состав групп после старта —
                         для итога по KPI (см. согласование.py)
    Джарвис → рассылки   POST {MAILINGS_URL}/v1/launch|cancel|rework|stop

Кнопки карточки — «Утвердить», «Отклонить», «Переделать» (решение Дмитра
14.12.2026). «Переделать» не шлёт пустую команду: бот спрашивает, что
поменять, показывает, как понял, и только по «Отправить» передаёт слова
сервису целиком.

Право на запуск, окно, коды, баланс проверяет `карточка.запустить()` у
рассылок, и его ответ «почему нет» показываем как есть. Свои проверки
Джарвиса — две: у человека право «рассылки» (при нажатии, не при показе), и
по одной карточке решает один — кто нажал первым.
"""
import hmac
import html
import json
import urllib.request

import access
import cappi
import согласование

ВИДЫ = ("card", "stop", "note")


def _ключ():
    return (cappi.cfg().get("MAILINGS_JARVIS_KEY") or "").strip()


def свой(заголовок):
    к = _ключ()
    дано = (заголовок or "").removeprefix("Bearer ").strip()
    return len(к) >= 32 and hmac.compare_digest(дано.encode(), к.encode())


def кнопки(вид, код, токен):
    if вид == "card":
        return [[{"text": "✅ Утвердить", "callback_data": f"ml:go:{токен}"},
                 {"text": "❌ Отклонить", "callback_data": f"ml:no:{токен}"}],
                [{"text": "✏️ Переделать", "callback_data": f"ml:ed:{токен}"}]]
    if вид == "stop":
        return [[{"text": "⛔ Стоп", "callback_data": f"ml:st:{код}"}]]
    return None


def _э(текст):
    return html.escape(str(текст if текст is not None else ""), quote=False)


def показать(тело, say, файл=None, э=_э):
    """Разослать карточку тем из `кому`, у кого есть доступ к боту.

    PDF — отдельным документом перед текстом с кнопками: подпись документа
    в Телеграме обрезается на 1024 знаках, а карточка длиннее.
    """
    вид = тело.get("вид")
    if вид not in ВИДЫ:
        raise ValueError(f"неизвестный вид {вид}")
    код, токен = str(тело.get("код", "")), str(тело.get("токен", ""))
    if вид == "card" and not токен:
        raise ValueError("карточка без токена")
    if len(f"ml:go:{токен}".encode()) > 64 or len(f"ml:st:{код}".encode()) > 64:
        raise ValueError("слишком длинный токен или код для кнопки")
    kpi = согласование.kpi(тело.get("kpi")) if вид == "card" else None
    документ = согласование.pdf(тело.get("pdf")) if вид == "card" else None
    название = str(тело.get("название") or код)[:120]
    текст = э(str(тело.get("текст", ""))[:3500])
    if kpi:
        текст += "\n\n" + э(согласование.kpi_словами(kpi))
    сообщения = []
    for кто in тело.get("кому") or []:
        if not access.есть_доступ(int(кто)):
            continue
        if документ and файл:
            имя = "".join(c if c.isalnum() or c in "-_." else "-" for c in название)[:60]
            файл(int(кто), f"{имя}.pdf", документ, f"📨 {название}", тип="application/pdf")
        r = say(int(кто), текст, inline=кнопки(вид, код, токен))
        mid = ((r or {}).get("result") or {}).get("message_id")
        if mid:
            сообщения.append([int(кто), mid, текст])
    if вид == "card":
        согласование.запомнить(код, токен, название, kpi, сообщения)
    return len(сообщения) if сообщения else sum(
        1 for кто in тело.get("кому") or [] if access.есть_доступ(int(кто)))


def _post(путь, тело):
    url = (cappi.cfg().get("MAILINGS_URL") or "http://cappi-mailings:8790").rstrip("/") + путь
    req = urllib.request.Request(url, data=json.dumps(тело, ensure_ascii=False).encode(),
                                 headers={"Authorization": f"Bearer {_ключ()}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode() or "{}")


def _имя(кто):
    return (кто.get("first_name") or кто.get("username") or str(кто.get("id")))[:40]


def погасить(к, tg, э=_э):
    """Убрать кнопки у всех, кому карточка пришла, и подписать, чем кончилось."""
    отметка = согласование.отметка_решения(к, э)
    for chat, mid, текст in (к.get("сообщения") or []):
        try:
            tg("editMessageText", chat_id=chat, message_id=mid,
               text=f"{текст}\n\n{отметка}"[:4000], parse_mode="HTML",
               reply_markup={"inline_keyboard": []})
        except Exception:
            pass         # сообщение удалили или ему больше двух суток — не беда
    for chat, mid, *_ in (к.get("погасить") or []):
        try:
            tg("editMessageReplyMarkup", chat_id=chat, message_id=mid,
               reply_markup={"inline_keyboard": []})
        except Exception:
            pass
    согласование.отметить(к["код"], погасить=[])


def _решить(q, say, tg, post, путь, решение, слова=""):
    """Передать решение сервису; первый нажавший держит карточку.

    Возвращает ответ сервиса, если он принял решение, иначе None — и тогда
    человеку уже сказано почему. Не результат say(): ответ Телеграма тоже
    несёт ok:true, и отказ сервиса читался бы как «Утверждено».
    """
    кто, chat, токен = q["from"]["id"], q["message"]["chat"]["id"], q["data"].split(":", 2)[2]
    имя = _имя(q["from"])
    к, почему = согласование.занять(токен, кто, имя)
    if почему:
        say(chat, f"Не передал: {почему}.")
        return None
    тело = {"токен": токен, "кто": кто}
    if путь != "/v1/cancel":
        тело["слова"] = слова
    try:
        о = post(путь, тело)
    except Exception as e:  # noqa: BLE001 — человеку важнее знать, что не вышло
        согласование.отпустить(токен)
        say(chat, f"Сервис рассылок не ответил ({type(e).__name__}). Ничего не передано — "
                  f"попробуй ещё раз.")
        return None
    if not isinstance(о, dict) or о.get("ok") is not True:
        согласование.отпустить(токен)
        say(chat, "Сервис рассылок не принял:\n• " + "\n• ".join(
            _э(п) for п in (о or {}).get("причины", ["?"])))
        return None
    к = согласование.решено(токен, решение, кто, имя, слова) if к else None
    if к:
        погасить(к, tg)
    return о


def нажали(q, say, tg=None, post=None, ждать=None):
    """Кнопка ml:… из карточки. `ждать(chat, токен)` — бот ждёт текст правки."""
    post = post or _post
    tg = tg or (lambda *a, **k: None)
    _, _, arg = q["data"].partition(":")
    act, _, значение = arg.partition(":")
    chat = q["message"]["chat"]["id"]
    # Право — при нажатии, а не при показе: роль могли сменить, пока
    # карточка лежала в чате.
    if not access.можно(chat, "рассылки"):
        return say(chat, "Решать по рассылкам может админ или оператор.")
    if act == "go":
        о = _решить(q, say, tg, post, "/v1/launch", "утвердить", "Утвердить (кнопка в Джарвисе)")
        if о:
            return say(chat, f"✅ Утверждено. Старт {_э(о.get('старт', ''))} UTC — до него можно "
                             f"нажать «Стоп».", inline=кнопки("stop", о.get("рассылка", ""), ""))
        return None
    if act == "no":
        if _решить(q, say, tg, post, "/v1/cancel", "отклонить"):
            return say(chat, "❌ Отклонено. Сервис рассылок знает.")
        return None
    if act == "ed":
        почему = согласование.почему_нельзя(согласование.по_токену(значение))
        if почему and почему != "карточки уже нет":
            return say(chat, f"Не выйдет: {почему}.")
        if ждать:
            ждать(chat, значение)
        return say(chat, "✏️ Что переделать? Напиши или надиктуй голосом. Передам сервису "
                         "рассылок слово в слово, но сначала покажу, как понял.")
    if act == "ок":                                   # «Отправить» правку
        слова = согласование.черновик(q["from"]["id"], значение)
        if not слова:
            return say(chat, "Черновик правки потерялся (бот перезапускался). "
                             "Нажми «Переделать» на карточке и напиши заново.")
        if _решить(q, say, tg, post, "/v1/rework", "переделать", слова):
            return say(chat, "📤 Отправил сервису рассылок. Новая карточка придёт сюда же, "
                             "эта погашена.")
        return None
    if act == "st":
        try:
            о = post("/v1/stop", {"код": значение, "кто": q["from"]["id"]})
            текст = ("⛔ Остановлено: кому ещё не ушло — не уйдёт." if о.get("ok") else
                     "Не остановил: " + ", ".join(_э(п) for п in о.get("причины", ["?"])))
        except Exception as e:  # noqa: BLE001
            текст = f"Сервис рассылок не ответил ({type(e).__name__}). Не остановлено — нажми ещё раз."
        return say(chat, текст)
    return say(chat, "Кнопка устарела.")


def правка(chat, кто, токен, текст, say):
    """Человек написал, что переделать: показать, как поняли, и спросить."""
    if not access.можно(chat, "рассылки"):
        return say(chat, "Решать по рассылкам может админ или оператор.")
    почему = согласование.почему_нельзя(согласование.по_токену(токен))
    if почему and почему != "карточки уже нет":
        return say(chat, f"Правку не передаю: {почему}.")
    слова = текст.strip()
    согласование.черновик(кто, токен, слова)
    return say(chat, f"Передам сервису рассылок так:\n\n<i>«{_э(слова)}»</i>", inline=[[
        {"text": "📤 Отправить", "callback_data": f"ml:ок:{токен}"},
        {"text": "✏️ Написать заново", "callback_data": f"ml:ed:{токен}"}]])
