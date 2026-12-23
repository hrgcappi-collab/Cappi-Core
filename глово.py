#!/usr/bin/env python3
"""Заказы Glovo: закрыты ли тем типом оплаты, каким их оплатил гость.

Денег по каждому заказу Glovo в банке не видно — Glovo платит раз в
период одной суммой. Поэтому сверяем не с выпиской, а с тем, что сказал
сам Glovo, когда прислал заказ.

Заказ Glovo приходит в Syrve через интеграцию GetOrder (`sourceKey`), и в
комментарии — код Glovo: «GLOVO:101862344089;CODE:476;TO_PAY:268.99;…». У
оплаченного в Glovo в коде стоит ONLINE_PAY, у наличного — CASH. Операторы код стирают и пишут своими словами:
«глово опл», «глово нал», «глово сдача с 2000». Поэтому бот перехватывает
код раз в минуту, пока его не стёрли (`deliveries/by_revision`, десятая
доля секунды), и хранит в ~/.cappi/глово.json только служебное из кода (`служебное`):
адрес гостя и код выдачи курьеру туда не попадают.

Как платил гость: по коду, если перехватили, — он важнее слов оператора,
который может ошибиться. Кода нет — по словам: «нал», «наличка», «сдача» —
наличные; «опл», «оплачен» — оплачено. Неясно — молчим, а не угадываем.

TO_PAY признаком наличных НЕ является: он стоит на каждом заказе Glovo.
И сверять с ним сумму нельзя: это «Разом» по Glovo, а в Syrve операторы
добавляют служебные строки (доставка 50 ₴, иногда 90–150): из 22
заказов 16–18.12 TO_PAY совпал с суммой Syrve в 10, с едой — в 8.
Поэтому проверяем тип оплаты, а не сумму. И перехват попадает на «двойника»
заказа (тот же номер, «Готівкова оплата 0»), а не на сам заказ — поэтому
перехваченное ищется и по номеру.

Безнал за прошлые дни — из OLAP (см. «безнал Glovo из OLAP» ниже): номер
Glovo там лежит в «Внешнем номере заказа», его не стирают.

Заказы на 99 ₴ — тестовые: так проверяют связь с Glovo (11.12 десять
таких подряд за шесть минут). Их пропускаем.

Отмены Glovo сюда не входят: при отмене деньги гостю возвращает Glovo,
сверять нечего (решение Марії, 17.12.2026).
"""
import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timedelta

import cappi

ТИП_ГЛОВО = "Глово_Каппи (безнал)"
ТИП_НАЛ = "Готівкова оплата"
ИСТОЧНИК = "GetOrder"
ТЕСТ_СУММА = 99.0
ФАЙЛ = os.path.expanduser("~/.cappi/глово.json")
ХРАНИТЬ_ДНЕЙ = 14
ШАГ_СЕК = 60

_КОД = re.compile(r"GLOVO:\s*(\d+)", re.I)
_К_ОПЛАТЕ = re.compile(r"TO_PAY:\s*([\d.]+)", re.I)
_НАЛИЧНЫЕ_В_КОДЕ = re.compile(r"(?:^|;)CASH(?:;|$)")
_ОПЛАЧЕНО_В_КОДЕ = re.compile(r"(?:^|;)ONLINE_PAY(?:;|$)")
# Из кода храним только служебное: «GLOVO:номер», «TO_PAY:782», флаги
# вроде ONLINE_PAY. В коде ещё адрес гостя и код выдачи курьеру — их нет.
_СЛУЖЕБНОЕ = re.compile(r"^(?:GLOVO:\d+|(?!CODE:)[A-Z_]+(?::[\d.]+)?)$")


def служебное(коммент):
    """Код Glovo без адреса, кода выдачи и прочего вольного текста."""
    return ";".join(ч.strip() for ч in (коммент or "").split(";")
                    if _СЛУЖЕБНОЕ.match(ч.strip()))[:300]
_СЛОВО_ГЛОВО = re.compile(r"глово|glovo", re.I)
_НАЛ = re.compile(r"нал|налич|сдач|готів|готов", re.I)
_ОПЛ = re.compile(r"\bоп", re.I)          # «опл», «оплачен», «опол» (89279 16.12)

_замок = threading.Lock()
_поток = None


# ------------------------------------------------------------- перехват
def разобрать(коммент):
    """{номер_glovo, к_оплате} из кода Glovo — или None, если кода нет."""
    m = _КОД.search(коммент or "")
    if not m:
        return None
    п = _К_ОПЛАТЕ.search(коммент)
    return {"номер_glovo": m.group(1), "к_оплате": float(п.group(1)) if п else None,
            "текст": служебное(коммент)}


def _читать():
    try:
        with open(ФАЙЛ, encoding="utf-8") as f:
            д = json.load(f)
        return д if isinstance(д, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _писать(д):
    os.makedirs(os.path.dirname(ФАЙЛ), exist_ok=True)
    with open(ФАЙЛ + ".tmp", "w", encoding="utf-8") as f:
        json.dump(д, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(ФАЙЛ + ".tmp", ФАЙЛ)


def перехваченное():
    """{id заказа Syrve: {номер_glovo, к_оплате, номер, когда}}."""
    with _замок:
        return dict(_читать().get("заказы") or {})


def запомнить(заказы):
    """Сохранить код Glovo из сырых заказов Cloud, если он ещё в
    комментарии. Уже записанное не перезаписываем: первое — самое верное."""
    новые = {}
    for o in заказы:
        z = (o or {}).get("order") or {}
        код = разобрать(z.get("comment"))
        if код and o.get("id"):
            # Служебное из кода (см. служебное): по нему видно, как платил гость,
            # ONLINE_PAY или CASH. Адреса гостя и кода выдачи там нет.
            код.update(номер=z.get("number"), когда=(z.get("whenCreated") or "")[:19])
            новые[o["id"]] = код
    if not новые:
        return 0
    with _замок:
        д = _читать()
        было = д.setdefault("заказы", {})
        свежие = {k: v for k, v in новые.items() if k not in было}
        if not свежие:
            return 0
        было.update(свежие)
        порог = (datetime.now() - timedelta(days=ХРАНИТЬ_ДНЕЙ)).isoformat()
        д["заказы"] = {k: v for k, v in было.items() if (v.get("когда") or порог) >= порог}
        _писать(д)
    return len(свежие)


def _ревизия(д):
    return д.get("ревизия")


def шаг():
    """Один проход перехвата: новое с прошлой ревизии."""
    import mono
    c, H = mono._cloud()
    url = c["SYRVE_CLOUD_URL"]
    with _замок:
        рев = _ревизия(_читать())
    сырые = []
    if рев:
        try:
            r = cappi._post(f"{url}/api/1/deliveries/by_revision",
                            {"organizationIds": [c["SYRVE_ORG_ID"]], "startRevision": рев},
                            H, timeout=60)
        except RuntimeError as e:
            if "TOO_OLD_REVISION" not in str(e):
                raise
            рев = None           # бот долго лежал — начнём заново
    if not рев:
        f = "%Y-%m-%d %H:%M:%S.000"
        сейчас = datetime.now()
        r = cappi._post(f"{url}/api/1/deliveries/by_delivery_date_and_status",
                        {"organizationIds": [c["SYRVE_ORG_ID"]],
                         "deliveryDateFrom": (сейчас - timedelta(hours=3)).strftime(f),
                         "deliveryDateTo": (сейчас + timedelta(hours=6)).strftime(f)},
                        H, timeout=120)
    r = cappi.форма(r, dict, "Syrve Cloud")
    for org in r.get("ordersByOrganizations") or []:
        сырые += [o for o in org.get("orders") or [] if isinstance(o, dict)]
    n = запомнить(сырые)
    if r.get("maxRevision"):
        with _замок:
            д = _читать()
            д["ревизия"] = r["maxRevision"]
            _писать(д)
    return n


def _цикл():
    while True:
        try:
            шаг()
        except Exception:
            traceback.print_exc()
        time.sleep(ШАГ_СЕК)


def запустить():
    """Перехват в фоне — один на процесс. Зовётся из дневного сторожа
    оплат (mono.состояние), а не при импорте: тесты и скрипты, которые
    просто импортируют модуль, ходить в Syrve не должны."""
    global _поток
    with _замок:
        if _поток and _поток.is_alive():
            return
        _поток = threading.Thread(target=_цикл, name="глово-перехват", daemon=True)
        _поток.start()


# -------------------------------------------------------------- проверка
def _сумма(з, тип):
    return round(sum(s for n, s in з["платежи"] if n == тип), 2)


def _глово_ли(з, код):
    return bool(код or з.get("номер_glovo") or з.get("источник") == ИСТОЧНИК
                or _СЛОВО_ГЛОВО.search(з.get("коммент") or ""))


def ожидание(з, код=None):
    """'нал', 'опл' или None — как гость платил.

    Главное — перехваченный код Glovo: у оплаченного в Glovo стоит
    ONLINE_PAY (№89389 18.12.2026, в GetOrder «Тип оплати: 💳»), у
    наличного — CASH (Марія). Код важнее слов: оператор может написать
    «опл» по ошибке, а код пишет сам Glovo. Ни того ни другого (или оба) —
    решают слова, не угадываем.

    TO_PAY признаком НЕ служит: он стоит на каждом заказе и обычно равен
    сумме (89350 оплачен, 89361 наличными — у обоих TO_PAY = сумма). Код,
    перехваченный до 18.12, хранил только номер и TO_PAY, без текста, —
    по таким, как и без кода вовсе, судим по словам оператора."""
    т = (код or {}).get("текст") or ""
    нал_к, опл_к = bool(_НАЛИЧНЫЕ_В_КОДЕ.search(т)), bool(_ОПЛАЧЕНО_В_КОДЕ.search(т))
    if нал_к != опл_к:
        return "нал" if нал_к else "опл"
    к = з.get("коммент") or ""
    нал, опл = bool(_НАЛ.search(к)), bool(_ОПЛ.search(к))
    if нал == опл:
        return None
    return "нал" if нал else "опл"


def проверить(зк, перехват=None):
    """Строки расхождений по заказам Glovo среди закрытых заказов зк.

    Статусы:
      глово_опл   — оплачено в Glovo, а закрыт не (только) по «Глово»;
      глово_нал   — гость платил наличными, а закрыт по «Глово» или Mono;
      глово_дубль — один заказ Glovo проведён дважды;
      глово_чужой — «Глово» стоит на заказе, который пришёл не из Glovo.
    """
    import mono
    перехват = перехват if перехват is not None else перехваченное()
    живые = [з for з in зк if з.get("статус") == "Closed" and not з["удалён"]
             and any(s for _, s in з["платежи"])]
    # Перехват ложится на «двойника» заказа (та же цифра номера, оплата 0),
    # а не на сам заказ — поэтому ищем и по номеру за тот же день.
    по_номеру_перехват = {(str(v.get("номер")), (v.get("когда") or "")[:10]): v
                          for v in перехват.values() if v.get("номер") is not None}
    out, по_номеру = [], {}
    for з in живые:
        if abs((з["сумма"] or 0) - ТЕСТ_СУММА) < 0.01:
            continue
        код = (перехват.get(з["id"]) or разобрать(з.get("коммент"))
               or по_номеру_перехват.get((str(з["номер"]), f"{з['создан']:%Y-%m-%d}")))
        гл = _сумма(з, ТИП_ГЛОВО)
        if not _глово_ли(з, код):
            if гл:
                out.append({"статус": "глово_чужой", "оплата": None, "заказ": з, "глово": None})
            continue
        номер_gl = (код or {}).get("номер_glovo") or з.get("номер_glovo")
        if номер_gl:
            по_номеру.setdefault(номер_gl, []).append(з)
        ж = ожидание(з, код)
        if ж == "опл" and abs(гл - (з["сумма"] or 0)) > 0.01:
            out.append({"статус": "глово_опл", "оплата": None, "заказ": з, "глово": код})
        elif ж == "нал" and (гл or з["mono"]):
            out.append({"статус": "глово_нал", "оплата": None, "заказ": з, "глово": код})
    for номер, зз in по_номеру.items():
        if len({з["номер"] for з in зз}) > 1:
            for з in зз[1:]:
                out.append({"статус": "глово_дубль", "оплата": None, "заказ": з,
                            "глово": {"номер_glovo": номер}, "также": [x["номер"] for x in зз if x is not з]})
    return out


def за_день(день):
    """Расхождения по заказам с доставкой в этот день — живьём из Cloud.

    Из Cloud, а не из OLAP: у OLAP свои id, и утренняя проверка не узнала
    бы то, о чём чат уже предупредили днём."""
    import mono
    return sorted(проверить(mono.заказы(день, день + timedelta(days=1))),
                  key=lambda r: r["заказ"]["создан"])


def карточка(r, э=lambda s: s, с_датой=False):
    import mono
    з, код = r["заказ"], r.get("глово") or {}
    время = f"{з['создан']:%d.%m %H:%M}" if с_датой else f"{з['создан']:%H:%M}"
    шапка = " · ".join(x for x in (f"№{з['номер']}", время, з.get("филиал"),
                                   f"Glovo {код['номер_glovo']}" if код.get("номер_glovo") else "") if x)
    как = ", ".join(f"{n} {mono._грн_(s)}" for n, s in з["платежи"] if s) or "без оплаты"
    ст = r["статус"]
    if ст == "глово_опл":
        суть = f"оплачено в Glovo, а закрыт как {как}"
    elif ст == "глово_нал":
        суть = f"гость платил наличными, а закрыт как {как}"
    elif ст == "глово_дубль":
        суть = (f"этот заказ Glovo проведён ещё и как №"
                + ", №".join(str(x) for x in r.get("также") or []) + " — выручка Glovo задвоена")
    else:
        суть = f"закрыт как {как}, а заказ пришёл не из Glovo"
    return f"<blockquote>{э(шапка)}\n{э(суть)}</blockquote>"


def исправлено(ид, строки_глово, зк, э=lambda s: s):
    """Карточка «исправлено» по заказу, о котором предупреждали."""
    if any(r["заказ"]["id"] == ид for r in строки_глово):
        return None
    з = next((x for x in зк if str(x["id"]) == ид), None)
    if not з:
        return None
    import mono
    шапка = " · ".join(x for x in (f"№{з['номер']}", f"{з['создан']:%H:%M}", з.get("филиал")) if x)
    if з["удалён"]:
        суть = "заказ отменён"
    else:
        как = ", ".join(f"{n} {mono._грн_(s)}" for n, s in з["платежи"] if s) or "без оплаты"
        суть = f"теперь закрыт как {как}"
    return f"<blockquote>{э(шапка)}\n{э(суть)}</blockquote>"


# -------------------------------------------------- безнал Glovo из OLAP
# Cloud помнит заказы неделю, OLAP — всегда. И OLAP хранит всё, что нужно
# для сверки безнала: номер Glovo в «Внешний номер заказа»
# («581-101835195101» — после дефиса номер Glovo), тип оплаты по каждому
# заказу и слова оператора в комментарии к доставке («глово опл»). Код
# Glovo в старых заказах стёрт, но номер Glovo в своём поле операторы не
# трогают. Поэтому экран безнала строится из OLAP за любой день, хоть
# прошлогодний, а перехваченный код (последние две недели) только уточняет,
# платил ли гость наличными.

_ВНЕШНИЙ = re.compile(r"(?:^|-)(\d{9,})$")


def номер_из_внешнего(внешний):
    m = _ВНЕШНИЙ.search((внешний or "").strip())
    return m.group(1) if m else None


def _олап(с, по, фильтр):
    import mono
    тело = {
        "reportType": "SALES", "buildSummary": False,
        "groupByRowFields": ["OrderNum", "OpenDate.Typed", "OpenTime", "Conception",
                             "Delivery.SourceKey", "ExternalNumber", "PayTypes",
                             "Delivery.DeliveryComment"],
        "aggregateFields": ["DishDiscountSumInt"],
        "filters": {"OpenDate.Typed": {"filterType": "DateRange", "periodType": "CUSTOM",
                                       "from": с.isoformat(), "to": по.isoformat()},
                    "Department.Id": {"filterType": "IncludeValues", "values": [cappi.отдел()]},
                    "OrderDeleted": {"filterType": "IncludeValues", "values": ["NOT_DELETED"]},
                    "DeletedWithWriteoff": {"filterType": "IncludeValues", "values": ["NOT_DELETED"]},
                    **фильтр},
    }
    with cappi.Syrve() as s:
        return cappi.олап(cappi._post(f"{s.host}/resto/api/v2/reports/olap?key={s.key}",
                                      тело, timeout=120))


def заказы_olap(ряды):
    """Ряды OLAP (заказ × тип оплаты) → заказы в форме заказов Cloud."""
    import mono
    out = {}
    for r in ряды:
        номер, день = r.get("OrderNum"), r.get("OpenDate.Typed")
        if номер is None or not день:
            continue
        ключ = f"olap:{номер}:{день}"
        з = out.get(ключ)
        if з is None:
            когда = r.get("OpenTime") or день
            з = out[ключ] = {
                "id": ключ, "номер": номер,
                "создан": datetime.fromisoformat(str(когда)[:19]),
                "доставка": None, "сумма": 0.0, "mono": 0.0, "платежи": [],
                "удалён": False, "статус": "Closed",
                "филиал": mono._ФИЛИАЛЫ.get(r.get("Conception")),
                "источник": r.get("Delivery.SourceKey"),
                "коммент": (r.get("Delivery.DeliveryComment") or "").strip(),
                "номер_glovo": номер_из_внешнего(r.get("ExternalNumber")),
            }
        сумма = round(float(r.get("DishDiscountSumInt") or 0), 2)
        тип = r.get("PayTypes") or "(без оплаты)"
        if сумма:
            з["платежи"].append((тип, сумма))
            з["сумма"] = round(з["сумма"] + сумма, 2)
            if "mono" in тип.lower():
                з["mono"] = round(з["mono"] + сумма, 2)
    return list(out.values())


def заказы_периода(с, по):
    """Заказы, которые касаются Glovo, за [с, по): пришедшие из Glovo и
    закрытые «Глово» — двумя узкими запросами вместо всех заказов."""
    ряды = _олап(с, по, {"Delivery.SourceKey": {"filterType": "IncludeValues",
                                                "values": [ИСТОЧНИК]}})
    гл = _олап(с, по, {"PayTypes": {"filterType": "IncludeValues", "values": [ТИП_ГЛОВО]}})
    # Второй запрос отдаёт только строку «Глово» заказа — остальные оплаты
    # того же заказа берём из первого, если он там есть.
    есть = {(r.get("OrderNum"), r.get("OpenDate.Typed")) for r in ряды}
    ряды += [r for r in гл if (r.get("OrderNum"), r.get("OpenDate.Typed")) not in есть]
    return заказы_olap(ряды)


def безнал(с, по, перехват=None):
    """(заказы с безналом Glovo, расхождения) за [с, по)."""
    зк = заказы_периода(с, по)
    # Перехват ключом — id заказа Cloud, у OLAP свои id: проверить() найдёт
    # перехваченное по номеру и дню.
    расхождения = проверить(зк, перехваченное() if перехват is None else перехват)
    заказы = sorted((з for з in зк if _сумма(з, ТИП_ГЛОВО)
                     and abs((з["сумма"] or 0) - ТЕСТ_СУММА) >= 0.01),
                    key=lambda з: з["создан"])
    return заказы, sorted(расхождения, key=lambda r: r["заказ"]["создан"])


def блок(заказы, расхождения, э=lambda s: s, с_датой=False, карточек=None):
    """Блок «Glovo · безнал» под онлайн-оплатами: итог и только расхождения."""
    import mono
    n = len(заказы)
    out = ["", "🛵 <b>Glovo · безнал</b>",
           f"<blockquote>{mono._грн_(sum(_сумма(з, ТИП_ГЛОВО) for з in заказы))} · {n} "
           f"{mono._слово(n, 'заказ', 'заказа', 'заказов')}</blockquote>"]
    if not расхождения:
        out.append("✅ Всё сошлось")
        return "\n".join(out)
    out.append(f"❌ {mono._слово(len(расхождения), 'Расхождение', 'Расхождения', 'Расхождений')} "
               f"{len(расхождения)}")
    показать = расхождения if not карточек else расхождения[-карточек:]
    скрыто = len(расхождения) - len(показать)
    out += [карточка(r, э, с_датой) for r in показать]
    if скрыто:
        out.append(f"<i>…и ещё {скрыто} раньше — в таблице Glovo</i>")
    return "\n".join(out)


def _суть(r):
    з, код = r["заказ"], r.get("глово") or {}
    как = ", ".join(f"{n} {s:g}" for n, s in з["платежи"] if s) or "без оплаты"
    return {"глово_опл": f"оплачено в Glovo, а закрыт как {как}",
            "глово_нал": "гость платил наличными, а закрыт как " + как,
            "глово_дубль": "проведён дважды: ещё №" + ", №".join(str(x) for x in r.get("также") or []),
            "глово_чужой": f"«Глово» на заказе не из Glovo: {как}"}.get(r["статус"], "")


_КОЛОНКИ = [  # (заголовок, ширина, тип)
    ("Дата", 11, "т"), ("Время", 7, "т"), ("Филиал", 11, "т"), ("Заказ №", 9, "ч"),
    ("Номер Glovo", 16, "т"), ("Безнал Glovo", 13, "₴"), ("Сумма заказа", 13, "₴"),
    ("Оплаты в Syrve", 40, "т"), ("Комментарий", 24, "т"), ("Проверка", 46, "т"),
]


def в_xlsx(заказы, расхождения, лист="Glovo безнал"):
    """Таблица для сверки с выплатами Glovo: каждый заказ с безналом Glovo
    и каждое расхождение (оно может быть и без безнала — тогда тоже строка)."""
    import mono
    беды = {r["заказ"]["id"]: r for r in расхождения}
    все = {з["id"]: з for з in заказы}
    for r in расхождения:
        все.setdefault(r["заказ"]["id"], r["заказ"])
    ряды = [[(з, 1) for з, _, _ in _КОЛОНКИ]]
    for з in sorted(все.values(), key=lambda з: з["создан"]):
        r = беды.get(з["id"])
        стиль = {"т": 3 if r else 0, "₴": 4 if r else 2, "ч": 8 if r else 7}
        гл = _сумма(з, ТИП_ГЛОВО)
        номер_gl = з.get("номер_glovo") or ((r or {}).get("глово") or {}).get("номер_glovo") or ""
        значения = [f"{з['создан']:%d.%m.%Y}", f"{з['создан']:%H:%M}", з.get("филиал") or "",
                    з["номер"], номер_gl, гл or None, з["сумма"],
                    ", ".join(f"{n} {s:g}" for n, s in з["платежи"] if s),
                    з.get("коммент") or "", _суть(r) if r else "сошлось"]
        ряды.append([(v, стиль[т]) for v, (_, _, т) in zip(значения, _КОЛОНКИ)])
    последний = len(ряды)
    итог = [("Итого", 5)] + [("", 5)] * 4 + [
        (("f", f"SUBTOTAL(9,F2:F{последний})", round(sum(_сумма(з, ТИП_ГЛОВО) for з in заказы), 2)), 6),
        ("", 5), ("", 5), ("", 5), (f"Расхождений: {len(расхождения)}", 5)]
    ряды.append(итог)
    return mono.собрать_xlsx(_КОЛОНКИ, ряды, последний, лист)
