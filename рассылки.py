#!/usr/bin/env python3
"""Рассылки: сколько ушло, дошло и сколько после них заказали.

Отчёт уходит утром за вчера — отдельно от итогов дня.

Откуда цифры:
    пуши    API админки сайта: broadcasts — сама рассылка, а
            broadcast_push_results — дошло ли до каждого гостя
    заказы  та же админка, purchases. Телефоны там заменены постоянными
            псевдонимами, поэтому получателя можно связать с его заказом,
            не видя, кто это
    Viber   только суммы из CappiX (/roi): по людям он их не отдаёт

Три ловушки, на которых уже ошибались (10.12.2026):
  - предзаказ с сайта возвращается из Syrve вторым заказом с
    platform=phone — без чистки рассылка «продаёт» одно и то же дважды;
  - заказы ДО отправки к рассылке отношения не имеют;
  - все заказы получателей — не заслуга рассылки: часть гостей заказала бы
    и так. Поэтому рядом стоит «обычно»: сколько таких же гостей (по
    давности последнего заказа) заказывало в те же часы в четыре прошлых
    таких же дня недели.
"""
import http.client
import json
import time
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from datetime import date, timedelta

import cappi

АДМИНКА = "https://api.cappi.ua/api/internal/analysis/tables/"
CAPPIX = "https://cappix.cappi.ua/api/v1/"
ГЛУБИНА = 150          # дней истории: дальше гость одинаково «давно не был»
НЕДЕЛЬ = 4             # с чем сравниваем: столько прошлых таких же дней
МЕЛОЧЬ = 20            # меньше сообщений за день — сценарии, не рассылка
ДУБЛЬ = 0.15           # насколько сумма двойника может отличаться


def настроены():
    c = cappi.cfg()
    return bool(c.get("ANALYSIS_API_TOKEN") and c.get("CAPPIX_API_KEY"))


def кому():
    """Telegram-id получателей — MAILING_REPORT_TO в api.env."""
    сырьё = cappi.cfg().get("MAILING_REPORT_TO", "")
    return [int(x) for x in сырьё.replace(",", " ").split() if x.isdigit()]


_последняя_беда = [""]


def _ответ(url, ключ, сервис):
    """Ответ с повтором: админка на больших страницах рвёт соединение."""
    беда = None
    for попытка in range(3):
        try:
            return cappi.форма(json.loads(cappi._get(
                url, {"Authorization": f"Bearer {ключ}", "Accept": "application/json"})),
                dict, сервис)
        except urllib.error.HTTPError as e:
            # 401/403/400 повтор не лечит.
            _последняя_беда[0] = f"HTTP {e.code}"
            raise cappi.ВнешнийСбой(сервис, f"HTTP {e.code}") from None
        except (http.client.HTTPException, ValueError, cappi.ВнешнийСбой) as e:
            беда = e
            _последняя_беда[0] = str(e)
            time.sleep(1 + попытка)
    raise cappi.ВнешнийСбой(сервис, str(беда)[:80])


def _таблица(имя, страница=800, **q):
    ключ = cappi.cfg()["ANALYSIS_API_TOKEN"]
    строки, дальше = [], {}
    while True:
        адрес = (АДМИНКА + имя + "?"
                 + urllib.parse.urlencode({**q, "limit": страница, **дальше}))
        try:
            r = _ответ(адрес, ключ, "Админка сайта")
        except cappi.ВнешнийСбой:
            # Обрыв посреди большого ответа — обычное дело: просим меньше.
            # Листаем по after_id, поэтому размер страницы менять можно.
            if страница <= 100 or "HTTP" in _последняя_беда[0]:
                raise
            страница //= 2
            continue
        строки += cappi.форма(r.get("rows"), list, "Админка сайта")
        след = r.get("next")
        if not след:
            return строки
        дальше = {k: след[k] for k in ("after_id", "page") if след.get(k)}
        time.sleep(0.5)                      # предел админки — 120 в минуту


def _заказы(с, по):
    строки = _таблица("purchases", **{
        "from": с.isoformat(), "to": по.isoformat(),
        "columns": "id,phone,created_at,status,is_test,is_duplicate,platform,total"})
    return без_двойников([x for x in строки
                          if not int(x["is_test"] or 0)
                          and not int(x["is_duplicate"] or 0)
                          and x["status"] != "Cancelled"
                          and x["platform"] != "glovo" and x["phone"]])


def без_двойников(заказы):
    """Выбросить предзаказы, вернувшиеся из Syrve вторым заказом."""
    по_гостю = defaultdict(list)
    for x in заказы:
        по_гостю[x["phone"], x["created_at"][:10]].append(x)
    итог = []
    for пачка in по_гостю.values():
        свои = [float(x["total"] or 0) for x in пачка if x["platform"] != "phone"]
        for x in пачка:
            сумма = float(x["total"] or 0)
            if x["platform"] == "phone" and any(
                    abs(сумма - с) <= ДУБЛЬ * max(с, 1) for с in свои):
                continue
            итог.append(x)
    return итог


# --------------------------------------------------------------- счёт
def _ступень(дней):
    for i, порог in enumerate((7, 14, 28, 45, 100)):
        if дней <= порог:
            return i
    return 5


def _давности(по_гостю, день):
    """гость → ступень давности последнего заказа на утро этого дня."""
    д = день.isoformat()
    итог = {}
    for гость, когда in по_гостю.items():
        прошлые = [t for t in когда if t[:10] < д]
        if прошлые:
            итог[гость] = _ступень((день - date.fromisoformat(max(прошлые)[:10])).days)
    return итог


def обычно(гости, по_гостю, день, время):
    """Сколько таких же гостей заказало бы и без рассылки — оценка."""
    людей, заказали = Counter(), Counter()
    for н in range(1, НЕДЕЛЬ + 1):
        тогда = день - timedelta(days=7 * н)
        д = тогда.isoformat()
        for гость, ст in _давности(по_гостю, тогда).items():
            людей[ст] += 1
            заказали[ст] += any(t[:10] == д and t[11:16] >= время
                                for t in по_гостю[гость])
    сейчас = _давности(по_гостю, день)
    return sum(заказали[сейчас[г]] / людей[сейчас[г]]
               for г in гости if г in сейчас and людей[сейчас[г]])


def собрать(день, пуши, результаты, нажатия, заказы, история, roi):
    """Чистый счёт — без сети, чтобы его можно было проверить тестом."""
    кампании, чья = {}, {}
    сценарных = 0
    for b in пуши:
        ссылка = str(b.get("external_ref") or "")
        if not ссылка.startswith("masssend:"):
            # Сценарии шлют по одному гостю; тесты — своим. В отчёт о
            # рассылках они не идут, но сценарии считаем отдельно.
            сценарных += b.get("segment_label") == "CappiX · сценарій"
            continue
        код = ссылка.split(":")[1]
        к = кампании.setdefault(код, {
            "имя": (b.get("segment_label") or "без названия").strip(),
            "время": b["sent_at"][11:16], "кому": set(), "дошло": set(),
            "нажали": set(), "заказы": []})
        к["время"] = min(к["время"], b["sent_at"][11:16])
        чья[str(b["id"])] = код
    for r in результаты:
        код = чья.get(str(r["broadcast_id"]))
        if код and r["phone"]:
            кампании[код]["кому"].add(r["phone"])
            if r["result"] == "delivered":
                кампании[код]["дошло"].add(r["phone"])
    for н in нажатия:
        код = чья.get(str(н["broadcast_id"]))
        if код:
            кампании[код]["нажали"].add(н["user_id"])
    for x in заказы:
        подходят = [к for к in кампании.values()
                    if x["phone"] in к["кому"] and x["created_at"][11:16] >= к["время"]]
        if подходят:
            # Две рассылки одному гостю: заказ — за последней перед ним.
            max(подходят, key=lambda к: к["время"])["заказы"].append(x)
    по_гостю = defaultdict(list)
    for x in история:
        по_гостю[x["phone"]].append(x["created_at"])
    for к in кампании.values():
        к["обычно"] = обычно(к["кому"], по_гостю, день, к["время"])
        к["сумма"] = sum(float(x["total"] or 0) for x in к["заказы"])
    ворон = (roi or {}).get("funnel") or {}
    return {"день": день, "сценарных": сценарных,
            "кампании": sorted(кампании.values(), key=lambda к: к["время"]),
            "viber": None if roi is None else {
                **{k: ворон.get(k) or 0 for k in ("sent", "delivered", "opened", "clicked")},
                "заказов": roi.get("orderCount") or 0,
                "сумма": float(roi.get("revenueUah") or 0),
                "цена": float(roi.get("costUah") or 0)}}


def за_день(день):
    д = {"from": день.isoformat(), "to": день.isoformat()}
    пуши = _таблица("broadcasts", **д)
    результаты = _таблица("broadcast_push_results", **д,
                          columns="id,broadcast_id,phone,result")
    нажатия = _таблица("broadcast_push_clicks", **{**д, "date_column": "clicked_at"})
    try:
        roi = _ответ(CAPPIX + f"roi?from={день}&to={день}&windowDays=7",
                     cappi.cfg()["CAPPIX_API_KEY"], "CappiX")
    except cappi.ВнешнийСбой:
        roi = None                 # пуши всё равно покажем, про Viber скажем прямо
    return собрать(день, пуши, результаты, нажатия, _заказы(день, день),
                   _заказы(день - timedelta(days=ГЛУБИНА), день - timedelta(days=1)), roi)


# --------------------------------------------------------------- текст
def _ч(x):
    return f"{x:,.0f}".replace(",", " ")


def _зак(n):
    if n % 10 == 1 and n % 100 != 11:
        return "заказ"
    return "заказа" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "заказов"


def текст(о, э=str):
    """Сообщение для Telegram. э — экранирование чужого текста."""
    к, v = о["кампании"], о["viber"]
    строки = [f"📨 <b>Рассылки</b> · {о['день']:%d.%m}", ""]
    # Единичные Viber — это сценарии, а не рассылка.
    if not к and not (v and v["sent"] >= МЕЛОЧЬ):
        return "\n".join(строки + ["Вчера рассылок не было."]
                         + ([] if v else ["CappiX не ответил, про Viber не знаю."]))
    ушло, дошло = sum(len(x["кому"]) for x in к), sum(len(x["дошло"]) for x in к)
    заказов, сумма = sum(len(x["заказы"]) for x in к), sum(x["сумма"] for x in к)
    if к:
        ждали = sum(x["обычно"] for x in к)
        строки += [f"Рассылок: <b>{len(к)}</b>",
                   f"Пуш: отправили {_ч(ушло)}, дошло {_ч(дошло)}"
                   + (f" ({дошло / ушло:.0%})" if ушло else ""),
                   f"Заказали: <b>{заказов}</b> · <b>{_ч(сумма)} ₴</b>",
                   f"Обычно без рассылки: около {ждали:.0f} · "
                   f"прибавка {заказов - ждали:+.0f}"]
    if v is None:
        строки += ["Viber: CappiX не ответил, цифр нет"]
    elif v["sent"]:
        строки += [f"Viber: отправили {_ч(v['sent'])}, дошло {_ч(v['delivered'])}, "
                   f"открыли {_ч(v['opened'])}, нажали {_ч(v['clicked'])}",
                   f"Viber стоил {_ч(v['цена'])} ₴ · CappiX насчитал "
                   f"{v['заказов']} {_зак(v['заказов'])} на {_ч(v['сумма'])} ₴"]
    for x in к:
        строки += ["", f"<b>{э(x['имя'])}</b> · {x['время']}",
                   f"{_ч(len(x['кому']))} отправили → {_ч(len(x['дошло']))} дошло → "
                   f"нажали {len(x['нажали'])}",
                   f"{len(x['заказы'])} {_зак(len(x['заказы']))} · {_ч(x['сумма'])} ₴ "
                   f"(обычно {x['обычно']:.0f})"]
    if к:
        строки += ["", "<i>Заказы в тот же день после отправки: все, кому "
                       "отправляли пуш. «Обычно» — оценка по четырём прошлым неделям.</i>"]
    return "\n".join(строки)


if __name__ == "__main__":
    import sys
    д = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date.today() - timedelta(days=1)
    print(текст(за_день(д)))
