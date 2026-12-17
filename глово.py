#!/usr/bin/env python3
"""Заказы Glovo: закрыты ли тем типом оплаты, каким их оплатил гость.

Денег по каждому заказу Glovo в банке не видно — Glovo платит раз в
период одной суммой. Поэтому сверяем не с выпиской, а с тем, что сказал
сам Glovo, когда прислал заказ.

Заказ Glovo приходит в Syrve через интеграцию GetOrder (`sourceKey`), и в
комментарии — код: «GLOVO:101862344089;CODE:476;TO_PAY:268.99;…». TO_PAY —
сколько гость отдаст курьеру наличными; нет TO_PAY — заказ оплачен в
Glovo. Операторы этот код стирают и пишут своими словами: «глово опл»,
«глово нал», «глово сдача с 2000» (Марія, 17.12.2026). Поэтому бот
перехватывает код раз в минуту, пока его не стёрли: `deliveries/by_revision`
отдаёт только изменившиеся заказы и отвечает за десятую долю секунды.
Перехваченное — в ~/.cappi/глово.json.

Не успели перехватить (бот лежал) — судим по словам оператора: «нал»,
«наличка», «сдача» — наличные; «опл», «оплачен» — оплачено. Неясно — молчим,
а не угадываем.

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
    return {"номер_glovo": m.group(1), "к_оплате": float(п.group(1)) if п else None}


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
    return bool(код or з.get("источник") == ИСТОЧНИК
                or _СЛОВО_ГЛОВО.search(з.get("коммент") or ""))


def ожидание(з, код):
    """'нал', 'опл' или None — как гость платил, по коду Glovo или словам."""
    if код:
        return "нал" if (код.get("к_оплате") or 0) > 0 else "опл"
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
    out, по_номеру = [], {}
    for з in живые:
        if abs((з["сумма"] or 0) - ТЕСТ_СУММА) < 0.01:
            continue
        код = перехват.get(з["id"]) or разобрать(з.get("коммент"))
        гл = _сумма(з, ТИП_ГЛОВО)
        if not _глово_ли(з, код):
            if гл:
                out.append({"статус": "глово_чужой", "оплата": None, "заказ": з, "глово": None})
            continue
        if код:
            по_номеру.setdefault(код["номер_glovo"], []).append(з)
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
        сколько = f" {mono._грн_(код['к_оплате'])}" if код.get("к_оплате") else ""
        суть = f"гость платил наличными{сколько}, а закрыт как {как}"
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
