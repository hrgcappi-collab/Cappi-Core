#!/usr/bin/env python3
"""API Джарвиса: те же данные, что на экранах бота, — только чтение.

    GET /api/v1/            что есть и какие параметры
    GET /api/v1/<ручка>     данные
    Authorization: Bearer <ключ>

**Записи здесь нет и быть не должно** — ни приказов, ни стоп-листа, ни
плана: то же правило, что у айка.py. Менять может только человек через
бота, с карточкой подтверждения.

Ключи — в ~/.cappi/api_keys.json, и не сами ключи, а их отпечатки
(sha256): прочитавший файл ключа не получит. Выдаёт и отзывает их
`deploy/api-keys.sh`; файл читается на каждый запрос, перезапуск не нужен.

Телефоны, адреса и слова гостей наружу не уходят (`чисто`). Имена
сотрудников уходят: смены и премии без них бессмысленны.
"""
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.parse

import bugs
import cappi

КЛЮЧИ = os.path.expanduser("~/.cappi/api_keys.json")
ПРИСТАВКА = "/api/v1"
МАКС_ДНЕЙ = 92
В_МИНУТУ = 60          # запросов на ключ
ПОМНИМ_СЕК = 60        # одинаковый запрос второй раз Syrve не трогает
# Тяжёлых запросов разом. Сессий к Syrve всего три на всё, и две из них
# должны остаться боту: API не повод, чтобы люди ждали ответа в чате.
_место = threading.Semaphore(1)
_кэш, _частота, _замок = {}, {}, threading.Lock()


class Плохо(ValueError):
    """Запрос составлен не так: скажем, как надо."""


# ------------------------------------------------------------------ очистка
ЛИЧНОЕ = {"phone", "телефон", "customer", "гость", "клиент", "address", "адрес",
          "comment", "комментарий", "email"}
_ТЕЛЕФОН = re.compile(r"(?<!\d)(?:\+?38)?0\d{2}[\s()-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")


def чисто(x):
    """В JSON и без личного: поля гостей выбрасываем, телефоны прячем."""
    if isinstance(x, dict):
        return {str(k): чисто(v) for k, v in x.items()
                if str(k).lower() not in ЛИЧНОЕ}
    if isinstance(x, (set, frozenset)):
        return sorted((чисто(v) for v in x), key=str)
    if isinstance(x, (list, tuple)):
        return [чисто(v) for v in x]
    if isinstance(x, float) and x != x:
        return None
    if isinstance(x, (dt.date, dt.datetime)):
        return x.isoformat()
    if x is None or isinstance(x, (bool, int, float)):
        return x
    return _ТЕЛЕФОН.sub("***", str(x))


# ---------------------------------------------------------------- параметры
def _дата(п, имя, умолчание=None):
    сырое = п.get(имя)
    if not сырое:
        return умолчание or dt.date.today()
    try:
        return dt.date.fromisoformat(сырое)
    except ValueError:
        raise Плохо(f"{имя}: нужна дата вида 2026-12-10") from None


def _период(п, дней=7):
    """from и to включительно."""
    по = _дата(п, "to")
    с = _дата(п, "from", по - dt.timedelta(days=дней - 1))
    if с > по:
        raise Плохо("from позже, чем to")
    if (по - с).days > МАКС_ДНЕЙ:
        raise Плохо(f"период больше {МАКС_ДНЕЙ} дней")
    return с, по


def _список(п, имя, умолчание):
    return [x for x in (п.get(имя) or умолчание).split(",") if x]


# ------------------------------------------------------------------- ручки
def день(п):
    import report
    return report.collect(_дата(п, "date"))


def неделя_(п):
    import неделя
    if п.get("from") or п.get("to"):
        с, по = _период(п)
        return неделя.собрать(с, по)
    return неделя.собрать()


def выручка(п):
    import report
    с, по = _период(п)
    with cappi.Syrve() as s:
        return {"с": с, "по": по, **report.выручка_пиу(s, с, по)}


def прогноз_(п):
    import прогноз
    with cappi.Syrve() as s:
        return прогноз.месяц(s, _дата(п, "date"))


def план(п):
    import report
    return report.load_plan()


def времена(п):
    import report
    с, по = _период(п)
    with cappi.Syrve() as s:
        return report.времена_по_дням(s, с, по)


def продажи(п):
    import report
    с, по = _период(п)
    разрез = _список(п, "group", "DishName")
    считать = _список(п, "count", "DishAmountInt,DishDiscountSumInt")
    чужие = ([x for x in разрез if x not in report.РАЗРЕЗЫ]
             + [x for x in считать if x not in report.СЧИТАЛКИ])
    if чужие:
        raise Плохо(f"не знаю поля {', '.join(чужие)}; группы: "
                    f"{', '.join(report.РАЗРЕЗЫ)}; счёт: {', '.join(report.СЧИТАЛКИ)}")
    with cappi.Syrve() as s:
        return report.свободный_запрос(s, разрез, считать, с, по,
                                       отбор=п.get("filter", ""))


def _айка(имя, *поля):
    def ручка(п):
        import айка
        if "from" in поля:
            с, по = _период(п, 28)
            return айка.ЧТО[имя]([str(с), str(по)])
        return айка.ЧТО[имя]([str(_дата(п, "date"))] if "date" in поля else [])
    return ручка


def потери(п):
    import report
    д = _дата(п, "date")
    with cappi.Syrve() as s:
        причины = report._причины_отмен(s, д)
        return {"отмены": report.cancels(s, д, причины),
                "переносы": report.transfers(s, д, причины),
                "удаления": report.deletions(s, д),
                "списания": report.removals(s, д)}


def смены(п):
    import report
    with cappi.Syrve() as s:
        return report.attendance(s, _дата(п, "date"))


def кпи(п):
    import kpi
    with cappi.Syrve() as s:
        return kpi.посчитать(s, _дата(п, "date"))


def кухня(п):
    import kpi
    with cappi.Syrve() as s:
        return kpi.процент_кухни(s, _дата(п, "date"))


def кпи_админов(п):
    import неделя
    с, по = (_период(п) if п.get("from") else неделя.прошлая())
    return неделя.для_кпи(с, по)


def жалобы(п):
    import report
    return report.complaints(_дата(п, "date"), п.get("group") or "category")


def компенсации(п):
    import report
    return report.компенсации(*_период(п))


def оплаты(п):
    """Только сохранённые дни: живая сверка долгая и нужна боту самому."""
    import mono
    с, по = _период(п)
    дни = [с + dt.timedelta(days=i) for i in range((по - с).days + 1)]
    return {"дни": {д: mono.день_из_истории(д) for д in дни},
            "подсказка": "null — день ещё не сохранён; сохраняется утром за вчера"}


def рассылки_(п):
    import рассылки
    if not рассылки.настроены():
        raise cappi.ВнешнийСбой("Рассылки", "ключи не заданы")
    о = рассылки.за_день(_дата(п, "date", dt.date.today() - dt.timedelta(days=1)))
    # Внутри — псевдонимы гостей и сами заказы. Наружу только счёт.
    return {**о, "кампании": [{
        "имя": к["имя"], "время": к["время"], "отправлено": len(к["кому"]),
        "дошло": len(к["дошло"]), "нажали": len(к["нажали"]),
        "заказов": len(к["заказы"]), "сумма": к["сумма"],
        "обычно_заказов": round(к["обычно"], 1)} for к in о["кампании"]]}


def зоны(п):
    import webhook
    с, по = _период(п)
    дни = [с + dt.timedelta(days=i) for i in range((по - с).days + 1)]
    return {д: webhook.zones_summary(д) for д in дни}


def журнал_цен(п):
    путь = os.path.expanduser("~/.cappi/changes.log")
    try:
        with open(путь, encoding="utf-8") as f:
            return {"строки": [s.rstrip("\n") for s in f][-500:]}
    except FileNotFoundError:
        return {"строки": []}


def сбои(п):
    return [{k: g[k] for k in ("id", "тип", "где", "раз", "первый", "последний", "статус")}
            for g in bugs.группы(14)]


_П = "from, to — даты включительно, до 92 дней"
_Д = "date — день, без него сегодня"
РУЧКИ = {
    "day": (день, "сводка дня: выручка, план, скорость, смена, потери", _Д),
    "week": (неделя_, "недельный отчёт; без дат — прошлая неделя", _П),
    "revenue": (выручка, "выручка по ПиУ, по филиалам", _П),
    "forecast": (прогноз_, "прогноз месяца", _Д),
    "plan": (план, "планы выручки", ""),
    "times": (времена, "время доставки по этапам, по дням", _П),
    "sales": (продажи, "продажи в любом разрезе; деньги брать из revenue",
              _П + "; group, count — поля через запятую; filter — слово в названии"),
    "orders": (_айка("заказы", "date"), "заказы доставки сейчас: сколько и в каком статусе", _Д),
    "prices": (_айка("цены", "date"), "действующий прейскурант", _Д),
    "cost": (_айка("себестоимость", "from"), "себестоимость и фудкост по продажам", _П),
    "sets": (_айка("наборы"), "цена наборов против суммы частей", ""),
    "stop": (_айка("стоп"), "что сейчас в стоп-листе", ""),
    "losses": (потери, "отмены, переносы, удаления, списания", _Д),
    "shifts": (смены, "кто был на смене и сколько часов", _Д),
    "kpi": (кпи, "KPI кухни за месяц", _Д),
    "kitchen": (кухня, "процент кухни: сколько кому", _Д),
    "admins": (кпи_админов, "KPI администраторов: план, факт, смены", _П),
    "complaints": (жалобы, "жалобы гостей по категориям", _Д),
    "compensations": (компенсации, "бонусы, довозы и возвраты гостям", _П),
    "payments": (оплаты, "сверка онлайн-оплат mono с Syrve", _П),
    "mailings": (рассылки_, "результат рассылок; без даты — вчера", _Д),
    "zones": (зоны, "сколько закрывали зоны, по дням", _П),
    "price-log": (журнал_цен, "журнал смены цен через бота", ""),
    "errors": (сбои, "сбои бота за две недели", ""),
}


def каталог():
    return {"сервис": "Cappi Core (Джарвис)", "доступ": "только чтение",
            "время": "Киев", "деньги": "гривны",
            "предел": f"{В_МИНУТУ} запросов в минуту",
            "ручки": [{"адрес": f"{ПРИСТАВКА}/{и}", "что": что, "параметры": пар}
                      for и, (_, что, пар) in РУЧКИ.items()]}


# --------------------------------------------------------------------- вход
def чей(заголовок):
    """Имя ключа или None. Сам ключ нигде не хранится — сверяем отпечаток."""
    if not (заголовок or "").startswith("Bearer "):
        return None
    ключ = заголовок[7:].strip()
    if len(ключ) < 20:
        return None
    try:
        with open(КЛЮЧИ) as f:
            свои = json.load(f)
    except (OSError, ValueError):
        return None
    з = свои.get(hashlib.sha256(ключ.encode("utf-8", "ignore")).hexdigest())
    return (з or {}).get("имя")


def _не_часто(имя):
    сейчас = time.time()
    with _замок:
        мои = [t for t in _частота.get(имя, []) if сейчас - t < 60]
        if len(мои) >= В_МИНУТУ:
            return False
        _частота[имя] = мои + [сейчас]
    return True


def ответить(адрес, заголовок):
    """(код, тело) — без сети, чтобы вход проверялся тестом."""
    имя = чей(заголовок)
    if not имя:
        return 401, {"error": "нужен заголовок Authorization: Bearer <ключ>"}
    if not _не_часто(имя):
        return 429, {"error": f"не больше {В_МИНУТУ} запросов в минуту"}
    u = urllib.parse.urlsplit(адрес)
    что = u.path[len(ПРИСТАВКА):].strip("/")
    if not что:
        return 200, каталог()
    if что not in РУЧКИ:
        return 404, {"error": f"нет такой ручки: {что[:40]}", "есть": list(РУЧКИ)}
    п = dict(urllib.parse.parse_qsl(u.query))
    ключ = (что, u.query, dt.date.today())
    with _замок:
        было = _кэш.get(ключ)
    if было and time.time() - было[0] < ПОМНИМ_СЕК:
        return 200, было[1]
    if not _место.acquire(timeout=20):
        return 503, {"error": "занят другим запросом, повтори через полминуты"}
    try:
        тело = {"data": чисто(РУЧКИ[что][0](п)),
                "at": dt.datetime.now().isoformat(timespec="seconds")}
        # Что не складывается в JSON, должно упасть здесь, а не в сокете.
        json.dumps(тело, ensure_ascii=False)
    except Плохо as e:
        return 400, {"error": str(e)}
    except cappi.ВнешнийСбой as e:
        return 502, {"error": f"источник не отвечает: {e.сервис}"}
    except http.client.HTTPException:
        return 502, {"error": "источник оборвал ответ, повтори"}
    except Exception as e:
        bugs.сбой(f"апи {что}", e)
        # Подробности — в журнал: в тексте ошибки бывает адрес с ключом.
        return 500, {"error": "внутренняя ошибка, она записана"}
    finally:
        _место.release()
    with _замок:
        if len(_кэш) > 64:
            _кэш.clear()
        _кэш[ключ] = (time.time(), тело)
    return 200, тело
