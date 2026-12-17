#!/usr/bin/env python3
"""Паспорт гостя для личного оффера — из заказов в Syrve, на сервере.

    GET /segment/v1/passports?orders=4&days=14-42          паспорта без номеров
    GET /segment/v1/passports?orders=4&days=14-42&phones=1 с номерами

Тот же отбор, что у /segment/v1/guests (сегмент.py), плюс по каждому гостю
за 12 месяцев:

- чек — медиана суммы заказа; порог подарка — чек +10%, вверх до сотни,
  не ниже 700 и не выше 2000 ₴;
- вкус — категория, которую гость брал в большем числе заказов;
- любимое — ролл/темпура/запечённое, взятое в 2+ заказах, с себестоимостью
  до 90 ₴ и в продаже; его и дарим, иначе подарок по вкусу (ПОДАРОК);
- когда слать — за полтора часа до обычного часа заказа, 10:00–19:30;
- ритм недели — пт–нд, пн–чт или любой; цикл — медиана дней между
  заказами; давность — дней с последнего.

Сотрудники выпадают здесь же: номера из справочника сотрудников Syrve
сравниваются с номерами гостей на сервере, наружу не уходят ни те, ни
другие. Это повторяет расчёт micro.py треда «Найти гостей с наибольшей
отдачей», только на настоящих заказах, а не на обезличенной выгрузке сайта.

Только чтение.
"""
import datetime as dt
import math
import re
import statistics as st
from collections import Counter, defaultdict

import cappi
import report
import сегмент

ДНЕЙ = 365
ПОТОЛОК_СС = 90.0      # дороже по себестоимости любимое не дарим
# Подарок по вкусу, если любимого нет: (название в меню, артикул Syrve).
ПОДАРОК = {
    "роли": ("Філадельфія Класік", "00459"),
    "темпура": ("Креветка в темпурі", None),
    "запечені": ("Які Спайсі Краб", None),
    "піца": ("Піца М'ясна", None),
    "сети": ("Боніто з лососем", "00154"),
    "гаряче та інше": ("Суші бургер з креветкою", None),
    None: ("Філадельфія Класік", "00459"),
}
ДАРИМ_ЛЮБИМОЕ = ("роли", "темпура", "запечені")


def вкус(категория):
    c = (категория or "").lower()
    if "темпур" in c:
        return "темпура"
    if "запеч" in c:
        return "запечені"
    if "піц" in c or "пицц" in c:
        return "піца"
    if "сет" in c or "комбо" in c:
        return "сети"
    if "рол" in c:
        return "роли"
    if any(w in c for w in ("wok", "вок", "суп", "боул", "бургер", "рито", "ріто")):
        return "гаряче та інше"
    return None


def порог(чек):
    return int(min(2000, max(700, math.ceil(чек * 1.1 / 100) * 100)))


def _час(r):
    """Час открытия заказа дробью: 13:30 → 13.5."""
    s = str(r.get("OpenTime") or "")
    m = re.search(r"(\d{1,2}):(\d{2})", s[10:] if len(s) > 16 else s)
    return int(m.group(1)) + int(m.group(2)) / 60 if m else None


def заказы(строки):
    """Строки OLAP по блюдам → гость → заказы с суммой, временем и блюдами."""
    з = {}
    for r in строки:
        т = сегмент.телефон(r.get("Delivery.CustomerPhone"))
        день = (r.get("OpenDate.Typed") or "")[:10]
        if not т or not день:
            continue
        о = з.setdefault(r.get("UniqOrderId.Id"), {"т": т, "день": день, "час": _час(r),
                                                   "сумма": 0.0, "блюда": []})
        о["сумма"] += float(r.get("DishDiscountSumInt") or 0)
        if о["час"] is None:
            о["час"] = _час(r)
        о["блюда"].append((r.get("DishCode"), r.get("DishName"), r.get("DishCategory")))
    итог = defaultdict(list)
    for о in з.values():
        итог[о["т"]].append(о)
    return итог


def паспорт(зз, сегодня, цены):
    """Один гость. цены: артикул → (себестоимость, в продаже ли)."""
    зз = sorted(зз, key=lambda о: о["день"])
    год = [о for о in зз if (сегодня - dt.date.fromisoformat(о["день"])).days <= ДНЕЙ]
    if not год:
        return None
    чек = st.median(о["сумма"] for о in год)
    вкусы = Counter()
    любимые = Counter()
    for о in год:
        for в in {вкус(к) for _, _, к in о["блюда"]} - {None}:
            вкусы[в] += 1
        for код, имя in {(код, имя) for код, имя, к in о["блюда"] if вкус(к) in ДАРИМ_ЛЮБИМОЕ}:
            любимые[(код, имя)] += 1
    в = вкусы.most_common(1)[0][0] if вкусы else None
    любимое = None
    for (код, имя), раз in любимые.most_common():
        if раз < 2:
            break
        сс, в_продаже = цены.get(код, (None, False))
        if сс is not None and сс <= ПОТОЛОК_СС and в_продаже:
            любимое = {"название": имя, "артикул": код, "раз": раз}
            break
    if любимое:
        подарок = {"название": любимое["название"], "артикул": любимое["артикул"], "своё": True}
    else:
        имя, арт = ПОДАРОК[в]
        # Артикул подарка по вкусу — из продаж по названию, если не задан.
        подарок = {"название": имя, "своё": False,
                   "артикул": арт or цены.get("_имена", {}).get(_имя(имя))}
    часы = sorted(о["час"] for о in год if о["час"] is not None)
    if часы:
        мед = часы[len(часы) // 2]
        слать = min(19.5, max(10.0, round((мед - 1.5) * 2) / 2))
        ровно = sum(abs(ч - мед) <= 1.5 for ч in часы) / len(часы) >= 0.6
    else:
        слать, ровно = 12.0, False
    выходные = sum(dt.date.fromisoformat(о["день"]).isoweekday() >= 5 for о in год) / len(год)
    дни = [dt.date.fromisoformat(о["день"]) for о in зз]
    промежутки = [(б - а).days for а, б in zip(дни, дни[1:])]
    цикл = st.median(промежутки) if промежутки else None
    давность = (сегодня - дни[-1]).days
    return {"заказов_за_год": len(год), "чек": round(чек), "порог": порог(чек),
            "вкус": в, "любимое": любимое, "подарок": подарок,
            "слать_в": слать, "час_ровный": ровно,
            "ритм": "пт–нд" if выходные >= 0.6 else ("пн–чт" if выходные <= 0.4 else "будь-який"),
            "цикл": цикл, "давность": давность,
            "просрочка": round(давность / цикл, 2) if цикл else None}


# ------------------------------------------------------------- сотрудники
def номера_сотрудников(s):
    """Все номера из справочника сотрудников Syrve, цифрами. Наружу не уходят."""
    xml = s.get("employees", includeDeleted="false") or ""
    номера = set()
    for поле in re.findall(r"<(?:cellPhone|phone|mobilePhone)>([^<]*)<", xml):
        т = сегмент.телефон(поле)
        if not т:
            цифры = "".join(c for c in поле if c.isdigit())
            if len(цифры) == 10 and цифры.startswith("0"):
                т = "38" + цифры
        if т:
            номера.add(т)
    return номера


def _цены(s, с, по):
    """Артикул → (себестоимость порции, продавалось ли за последние 30 дней)."""
    body = {"reportType": "SALES", "buildSummary": False,
            "groupByRowFields": ["DishCode", "DishName"],
            "aggregateFields": ["DishAmountInt", "ProductCostBase.ProductCost"],
            "filters": {"OpenDate.Typed": {"filterType": "DateRange", "periodType": "CUSTOM",
                                           "from": с.isoformat(), "to": по.isoformat()},
                        **report.НАШ_ОТДЕЛ(), **report.НЕ_УДАЛЁННЫЕ, **report.ЕДА}}
    строки = cappi.олап(cappi._post(f"{s.host}/resto/api/v2/reports/olap?key={s.key}",
                                    body, timeout=180))
    итог = {}
    for r in строки:
        шт = r.get("DishAmountInt") or 0
        if шт:
            итог[r.get("DishCode")] = ((r.get("ProductCostBase.ProductCost") or 0) / шт, True)
            итог.setdefault("_имена", {})[_имя(r.get("DishName"))] = r.get("DishCode")
    return итог


def _имя(s):
    return " ".join(str(s or "").lower().replace("’", "'").split())


def собрать(а):
    """Отбор как у сегмента → паспорта отобранных, без сотрудников.
    → (список (телефон, паспорт), всего гостей в базе, выпало сотрудников)."""
    номера, база, _ = сегмент.собрать_с_базой(а)
    сегодня = dt.date.today()
    с, по = сегодня - dt.timedelta(ДНЕЙ), сегодня + dt.timedelta(1)
    with cappi.Syrve() as s:
        штат = номера_сотрудников(s)
        свои = [т for т in номера if т not in штат]
        цены = _цены(s, сегодня - dt.timedelta(30), по)
        поля = ["Delivery.CustomerPhone", "UniqOrderId.Id", "OpenDate.Typed", "OpenTime",
                "DishCode", "DishName", "DishCategory"]
        нужные = set(свои)
        строки = [r for r in сегмент._строки(s, поля, с, по)
                  if сегмент.телефон(r.get("Delivery.CustomerPhone")) in нужные]
    по_гостю = заказы(строки)
    итог = []
    for т in свои:
        п = паспорт(по_гостю.get(т, []), сегодня, цены)
        if п:
            итог.append((т, п))
    return итог, len(база), len(номера) - len(свои)
