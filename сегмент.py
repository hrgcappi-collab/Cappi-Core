#!/usr/bin/env python3
"""Сегмент для рассылки: номера гостей по условию — из заказов в Syrve.

    python3 сегмент.py --orders 4 --days 14-42           → только счёт
    python3 сегмент.py --orders 4 --days 14-42 --phones  → номера, по одному

Условия (все необязательные, действуют вместе):
    --period 365     за сколько дней смотреть заказы
    --orders 4 | 2-5 сколько заказов за период
    --days 14-42     сколько дней назад последний заказ
    --check 800      средний чек от
    --branch laz|lev где гость заказывает чаще
    --weekday 5,6    обычный день заказа: 1 — понедельник, 7 — воскресенье
    --dish слово     брал блюдо с этим словом (пробел — «_»)
    --nodish слово   не брал такого блюда за период
    --bonus 100      бонусов на счету от (спрашивается в Loyalty по одному)
    --phones         вывести номера; без этого — только сколько их

Номера печатаются лишь по прямой просьбе и идут сразу в буфер обмена, а
не на экран: это личные данные, и ассистенту их видеть незачем. Итог
всегда в stderr, поэтому трубу он не портит.

Только чтение. Согласия, стоп-лист и частоту сообщений здесь не
проверяем — это делает сам CappiX при отправке. Заказы Glovo сюда не
попадают: телефона гостя Glovo не отдаёт.
"""
import argparse
import datetime as dt
import hashlib
import hmac
import http.client
import os
import secrets
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(__file__) or ".")
import cappi
import kpi
import report

КУСОК = 30             # дней на один запрос к OLAP
МАКС_БОНУСОВ = 2000    # больше по одному не спрашиваем
БРЕНЧИ = {"laz": "Лазарева", "lev": "Левітана"}
# Тем же, кто считает, а не гостям: заглушки вместо телефона.
МУСОР = {"380000000000", "380999999999"}


class Отказ(ValueError):
    """Условие написано не так — говорим человеку, что исправить."""


СОЛЬ = os.path.expanduser("~/.cappi/гость_соль")


def _соль():
    """Секрет псевдонимов. Создаётся один раз и больше не меняется: новая
    соль — новые псевдонимы, и журнал рассылок перестанет узнавать гостей."""
    if not os.path.exists(СОЛЬ):
        черновик = f"{СОЛЬ}.{secrets.token_hex(4)}.tmp"
        fd = os.open(черновик, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_hex(32).encode())
        try:
            os.link(черновик, СОЛЬ)   # не затрёт соль, созданную соседним потоком
        except FileExistsError:
            pass
        os.unlink(черновик)
    with open(СОЛЬ, "rb") as f:
        соль = f.read().strip()
    if len(соль) < 32:
        # Молча заменить нельзя: все прежние псевдонимы стали бы чужими.
        raise RuntimeError(f"соль псевдонимов испорчена ({СОЛЬ}) — восстановить из бэкапа")
    return соль


def псевдоним(телефон):
    """Постоянное имя гостя без номера: «p_» и 16 знаков HMAC от телефона.
    Один номер — всегда один псевдоним; по псевдониму номер не восстановить."""
    return "p_" + hmac.new(_соль(), телефон.encode(), hashlib.sha256).hexdigest()[:16]


def диапазон(s):
    """«4» → (4, ∞), «14-42» → (14, 42)."""
    if not s:
        return None
    части = str(s).split("-")
    try:
        числа = [int(x) for x in части]
    except ValueError:
        raise Отказ(f"не понял «{s}»: нужно число или «14-42»") from None
    if len(числа) == 1:
        return числа[0], float("inf")
    if len(числа) == 2 and числа[0] <= числа[1]:
        return числа[0], числа[1]
    raise Отказ(f"не понял «{s}»: нужно число или «14-42»")


def телефон(сырой):
    """Украинский номер цифрами или None. В Syrve бывает два через запятую."""
    for кусок in str(сырой or "").split(","):
        цифры = "".join(c for c in кусок if c.isdigit())
        if len(цифры) == 12 and цифры.startswith("380") and цифры not in МУСОР:
            return цифры
    return None


def гости(строки):
    """Строки OLAP → гость: заказы, даты, сумма, филиалы."""
    заказы = {}
    for r in строки:
        т = телефон(r.get("Delivery.CustomerPhone"))
        день = (r.get("OpenDate.Typed") or "")[:10]
        if not т or not день:
            continue
        # Заказ с двумя строками (например, по двум залам) — один заказ.
        з = заказы.setdefault(r.get("UniqOrderId.Id"),
                              {"т": т, "день": день, "сумма": 0.0,
                               "филиал": str(r.get("Conception") or "")})
        з["сумма"] += float(r.get("DishDiscountSumInt") or 0)
    итог = defaultdict(list)
    for з in заказы.values():
        итог[з["т"]].append(з)
    return dict(итог)


def отобрать(по_гостю, сегодня, заказов=None, дней=None, чек=None, филиал=None,
             дни_недели=None, брали=None, не_брали=None):
    """Чистый отбор — без сети, проверяется тестом."""
    итог = []
    for т, зз in по_гостю.items():
        if заказов and not заказов[0] <= len(зз) <= заказов[1]:
            continue
        последний = dt.date.fromisoformat(max(з["день"] for з in зз))
        if дней and not дней[0] <= (сегодня - последний).days <= дней[1]:
            continue
        if чек and sum(з["сумма"] for з in зз) / len(зз) < чек:
            continue
        if филиал:
            сколько = Counter(next((и for и in БРЕНЧИ.values() if и in з["филиал"]), "")
                              for з in зз)
            # Только строгое большинство: при равенстве гость не «ходит» никуда.
            if сколько[филиал] * 2 <= len(зз):
                continue
        if дни_недели:
            обычный = Counter(dt.date.fromisoformat(з["день"]).isoweekday()
                              for з in зз).most_common(1)[0][0]
            if обычный not in дни_недели:
                continue
        if брали is not None and т not in брали:
            continue
        if не_брали is not None and т in не_брали:
            continue
        итог.append(т)
    return sorted(итог)


def _куски(с, по):
    while с < по:
        до = min(с + dt.timedelta(КУСОК), по)
        yield с, до
        с = до


def _кусок(s, поля, а, б, попыток=3):
    """Один кусок. Оборвался посреди ответа — просим половинками."""
    try:
        return kpi._olap(s, "SALES", поля, ["DishDiscountSumInt"], а, б,
                         {**report.НЕ_УДАЛЁННЫЕ, **report.ЕДА})
    except (http.client.HTTPException, cappi.ВнешнийСбой) as e:
        дней = (б - а).days
        if дней > 4:
            середина = а + dt.timedelta(дней // 2)
            return (_кусок(s, поля, а, середина) + _кусок(s, поля, середина, б))
        if попыток <= 1:
            raise cappi.ВнешнийСбой("Syrve", f"обрыв ответа: {e}"[:80]) from None
        time.sleep(1)
        return _кусок(s, поля, а, б, попыток - 1)


def _строки(s, поля, с, по):
    out = []
    for а, б in _куски(с, по):
        out += _кусок(s, поля, а, б)
    return out


def _брали(строки, слово):
    н = _норм(слово.replace("_", " "))
    return {т for r in строки if н in _норм(r.get("DishName"))
            for т in [телефон(r.get("Delivery.CustomerPhone"))] if т}


def _норм(s):
    """і→и, ї→и, є→е, ґ→г, без апострофов — как везде в проекте."""
    s = str(s or "").lower()
    for а, б in (("і", "и"), ("ї", "и"), ("є", "е"), ("ґ", "г"), ("ё", "е"),
                 ("'", ""), ("’", ""), ("`", "")):
        s = s.replace(а, б)
    return s


def _с_бонусами(номера, минимум):
    if len(номера) > МАКС_БОНУСОВ:
        raise Отказ(f"под остальные условия подходит {len(номера)} гостей — спрашивать "
                    f"бонусы у всех долго; сузь условие до {МАКС_БОНУСОВ}")
    c = cappi.cfg()
    токен = cappi._post(f"{c['SYRVE_CLOUD_URL'].rstrip('/')}/api/1/access_token",
                        {"apiLogin": c["SYRVE_CLOUD_API_KEY"]})["token"]
    адрес = f"{c['SYRVE_CLOUD_URL'].rstrip('/')}/api/1/loyalty/iiko/customer/info"
    молчат = []

    def остаток(т):
        for попытка in range(3):
            try:
                r = cappi._post(адрес, {"organizationId": c["SYRVE_ORG_ID"],
                                        "type": "phone", "phone": "+" + т},
                                {"Authorization": f"Bearer {токен}"}, timeout=30)
                return т, sum(float(w.get("balance") or 0)
                              for w in r.get("walletBalances") or [])
            except cappi.ВнешнийСбой:
                time.sleep(1 + попытка)
            except Exception:
                break
        молчат.append(т)
        return т, 0.0

    with ThreadPoolExecutor(4) as пул:
        итог = sorted(т for т, б in пул.map(остаток, номера) if б >= минимум)
    return итог, len(молчат)


def признаки(зз, сегодня):
    """Что сервису рассылок нужно знать о госте для разбивки по слоям."""
    сколько = Counter(next((и for и in БРЕНЧИ.values() if и in з["филиал"]), "")
                      for з in зз)
    филиал, раз = сколько.most_common(1)[0]
    return {
        "заказов": len(зз),
        "давность": (сегодня - dt.date.fromisoformat(max(з["день"] for з in зз))).days,
        # Как в отборе: только строгое большинство, иначе филиала нет.
        "филиал": филиал if филиал and раз * 2 > len(зз) else None,
        "чек": round(sum(з["сумма"] for з in зз) / len(зз)),
    }


def собрать(а):
    номера, база, не_ответили = собрать_с_базой(а)
    return номера, len(база), не_ответили


def собрать_с_базой(а):
    """Как собрать(), но отдаёт и всех гостей с их заказами."""
    сегодня = dt.date.today()
    заказов, дней = диапазон(а.orders), диапазон(а.days)
    филиал = None
    if а.branch:
        филиал = БРЕНЧИ.get(а.branch)
        if not филиал:
            raise Отказ("филиал: laz или lev")
    try:
        дни_недели = {int(x) for x in а.weekday.split(",")} if а.weekday else None
    except ValueError:
        raise Отказ("дни недели — числами от 1 до 7 через запятую") from None
    if not 1 <= а.period <= 730:
        raise Отказ("период — от 1 до 730 дней")
    с, по = сегодня - dt.timedelta(а.period), сегодня + dt.timedelta(1)
    with cappi.Syrve() as s:
        база = гости(_строки(s, ["Delivery.CustomerPhone", "UniqOrderId.Id",
                                 "OpenDate.Typed", "Conception"], с, по))
        блюда = (_строки(s, ["Delivery.CustomerPhone", "DishName"], с, по)
                 if а.dish or а.nodish else [])
    номера = отобрать(база, сегодня, заказов, дней, а.check, филиал, дни_недели,
                      _брали(блюда, а.dish) if а.dish else None,
                      _брали(блюда, а.nodish) if а.nodish else None)
    не_ответили = 0
    if а.bonus:
        номера, не_ответили = _с_бонусами(номера, а.bonus)
    return номера, база, не_ответили


def main(аргументы=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--period", type=int, default=365)
    for имя in ("--orders", "--days", "--branch", "--weekday", "--dish", "--nodish"):
        p.add_argument(имя)
    p.add_argument("--check", type=float)
    p.add_argument("--bonus", type=float)
    p.add_argument("--phones", action="store_true")
    а = p.parse_args(аргументы)
    try:
        номера, всего, не_ответили = собрать(а)
    except Отказ as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2
    except cappi.ВнешнийСбой as e:
        print(f"❌ источник не отвечает: {e}", file=sys.stderr)
        return 1
    print(f"Подходит {len(номера)} из {всего} гостей с заказами за {а.period} дней"
          + (f"; у {не_ответили} бонусы узнать не удалось" if не_ответили else ""),
          file=sys.stderr)
    if а.phones:
        print("\n".join("+" + т for т in номера))
    return 0


if __name__ == "__main__":
    sys.exit(main())
