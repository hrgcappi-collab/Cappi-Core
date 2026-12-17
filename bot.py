#!/usr/bin/env python3
"""Телеграм-бот Cappi: смена цен в Syrve и контроль, что цена доехала до сайта и Glovo.

Запуск:  python3 bot.py
Конфиг:  ~/.cappi/api.env  (TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_IDS)
"""
import html, itertools, json, os, re, sys, threading, time, traceback, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from datetime import date, datetime, timedelta

import access
import bugs
import cappi
import jamshut
import kpi
import cost
import неделя
import выученное
import мозг
import рассылки
import mono
import настройки
import nomenclature
import promo
import stoplist
import report
import таблица
import планировщик
import прогноз
import webhook
import согласование
import рассылки_кнопки

HERE = os.path.dirname(os.path.abspath(__file__))
START = time.time()

CFG = cappi.cfg()
TOKEN = CFG.get("TELEGRAM_BOT_TOKEN", "")
access.bootstrap()          # перенос старого списка в роли, если ещё не было
API = f"https://api.telegram.org/bot{TOKEN}"

STATE_DIR = os.path.expanduser("~/.cappi")
PENDING = os.path.join(STATE_DIR, "pending.json")   # отложенные проверки цен
AUDIT = os.path.join(STATE_DIR, "changes.log")      # журнал изменений цен
UNKNOWN = os.path.join(STATE_DIR, "unknown.log")    # что бот не понял — на ревизию
ALERTS = os.path.join(STATE_DIR, "alerts_seen.json")  # о чём уже сообщали
DENIED = os.path.join(STATE_DIR, "denied.log")      # кто стучался без доступа

REPORT_AT = "22:30"         # когда присылать итоги дня
CHECK_AFTER_MIN = 30        # через сколько проверять, доехала ли цена
MAX_CHANGE_PCT = 50         # скачок больше этого бот не проводит

# Цену по умолчанию меняем следующей датой: приказ вступает в силу, когда
# закроется ночная кассовая смена, около трёх ночи. Так цена не прыгает
# посреди рабочего дня и не задевает уже открытые смены и принятые заказы.
DEFAULT_TOMORROW = True
СЕГОДНЯ_СЛОВА = ("сегодня", "сейчас", "today", "now", "срочно")

_confirm = {}               # токен → подготовленное изменение
_ссылки = {}                # короткий ключ → длинные идентификаторы
_счётчик_ссылок = itertools.count(1)
_await = {}                 # чат → чего ждём от следующего сообщения
_lock = threading.Lock()

# Меню трёхуровневое: главный экран → модуль → действия. Плоский список из
# семи кнопок читался как свалка; здесь каждый блок живёт отдельно, и добавить
# в него кнопку можно, не трогая остальные.
МЕНЮ = {
    "главное": [["💰 Цены", "🛒 Продажи"],
                ["📈 Показатели", "🧑‍🍳 Персонал"],
                ["🏭 Производство", "🤖 Джамшут"],
                ["📨 Рассылки", "⚙️ Настройки"],
                ["🛠 Админка", "🐞 Ошибка"]],
    "рассылки": [["📨 Рассылки сегодня", "📨 Рассылки вчера"],
                 ["📨 Рассылки за неделю", "📅 Рассылки за день"],
                 ["📊 Итоги рассылок"],
                 ["◀️ Назад", "🐞 Ошибка"]],
    "производство": [["🧮 Себестоимость блюда"],
                     ["📋 Просчёт по составу"],
                     ["➕ Новое блюдо"],
                     ["◀️ Назад", "🐞 Ошибка"]],
    "цены": [["🔍 Найти позицию"],
             ["📊 Сайт и Glovo", "⏳ На проверке"],
             ["◀️ Назад", "🐞 Ошибка"]],
    # Продажи — про то, что происходит с заказами прямо сейчас: что не
    # продаётся, что готовится, что отвалилось. Стоп-лист жил в «Ценах»,
    # но цена и наличие — разные вещи, и путать их не стоит.
    "продажи": [["🍽 Продано блюд"],
                ["🏷 Акционные", "⭐ Спецпредложение"],
                ["🛑 Стоп-лист"],
                ["🚚 В работе", "❌ Отмены"],
                ["🗑 Списания"],
                ["◀️ Назад", "🐞 Ошибка"]],
    "показатели": [["⚡ Сейчас", "📅 За вчера"],
                   ["📅 Выбрать день", "📅 Неделя"],
                   ["🎯 План", "⏱ Время работы"],
                   ["🗺 Зоны", "😠 Жалобы"],
                   ["💳 Онлайн-оплаты", "💳 За месяц"],
                   ["◀️ Назад", "🐞 Ошибка"]],
    # Персонал — про людей на смене. Отдельно от показателей: там про
    # деньги, здесь про тех, кто их зарабатывает, и вопросы разные.
    "персонал": [["👥 Смена сегодня", "👥 Смена вчера"],
                 ["📅 Смена за день", "⚠️ Правки явок"],
                 ["🏆 KPI кухни", "💵 Процент кухни"],
                 ["👤 KPI админов"],
                 ["🕵️ Тайный гость"],
                 ["◀️ Назад", "🐞 Ошибка"]],
    # Джамшут — подчинённый бот. Core им управляет, он о Core не знает.
    "джамшут": [["🚦 Зоны сейчас", "☔ Непогода"],
                ["🚧 Закрыть зону", "✅ Открыть зону"],
                ["🕓 История", "👤 Кто закрывал"],
                ["🩺 Здоровье"],
                ["◀️ Назад", "🐞 Ошибка"]],
    "админка": [["🔌 Проверка связи", "📜 Журнал цен"],
                ["💸 Расходы на ИИ", "🧠 Выученное"],
                ["🐞 Сбои"],
                ["🗣 Непонятые", "🔐 Отказы"],
                ["🔑 Доступ"],
                ["🧭 Состояние бота"],
                ["◀️ Назад", "🐞 Ошибка"]],
    # Финансисту — только оплаты. Отдельное меню, а не урезанное главное:
    # из главного у него остались бы одни «Настройки» и «Ошибка».
    "финансы": [["💳 Онлайн-оплаты", "💳 За месяц"]],
}

_menu = {}          # чат → в каком модуле он сейчас


# Какой пункт главного меню какого права требует. Показывать кнопку,
# которая ответит «нельзя», — хуже, чем не показывать её вовсе.
ТРЕБУЕТ = {"💰 Цены": "площадки", "🛒 Продажи": "площадки",
           "📈 Показатели": "показатели", "🧑‍🍳 Персонал": "показатели",
           "🤖 Джамшут": "показатели", "🛠 Админка": "админка",
           "🏭 Производство": "показатели", "📨 Рассылки": "показатели"}


def keyboard(chat):
    ряды = []
    меню = "финансы" if access.только(chat) == "оплаты" else _menu.get(chat, "главное")
    for row in МЕНЮ[меню]:
        видимые = [b for b in row
                   if b not in ТРЕБУЕТ or access.можно(chat, ТРЕБУЕТ[b])]
        if видимые:
            ряды.append([{"text": b} for b in видимые])
    return {"keyboard": ряды, "resize_keyboard": True}


# ------------------------------------------------------------------ Telegram
def tg(method, **params):
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
         for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data)
    for попытка in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=70) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            # 429 от Telegram приходит с точным сроком ожидания. Один раз
            # переждать дешевле, чем потерять вечерний отчёт для одного из
            # трёх адресатов — а именно так он и терялся, молча.
            if e.code != 429 or попытка == 2:
                raise
            try:
                пауза = int(json.loads(e.read()).get("parameters", {}).get("retry_after", 1))
            except Exception:
                пауза = 1
            time.sleep(min(пауза, 30))


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def tg_файл(chat, имя, данные, подпись="", тип="text/csv"):
    """Отправить файл документом. sendDocument требует multipart — urlencode
    тут не годится, поэтому тело собираем руками."""
    граница = f"----cappi{int(time.time() * 1000)}"
    части = []
    for k, v in (("chat_id", str(chat)), ("caption", подпись)):
        части.append(f'--{граница}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    части.append(f'--{граница}\r\nContent-Disposition: form-data; name="document"; '
                 f'filename="{urllib.parse.quote(имя)}"; filename*=UTF-8\'\'{urllib.parse.quote(имя)}\r\n'
                 f'Content-Type: {тип}\r\n\r\n'.encode() + данные + b"\r\n")
    части.append(f"--{граница}--\r\n".encode())
    req = urllib.request.Request(f"{API}/sendDocument", data=b"".join(части),
                                 headers={"Content-Type": f"multipart/form-data; boundary={граница}"})
    with urllib.request.urlopen(req, timeout=70) as r:
        return json.loads(r.read())


def ссылка(*части):
    """Короткий ключ вместо длинных идентификаторов в callback_data.

    Telegram отводит на неё 64 байта, а пара GUID — это 76: кнопка со
    стоп-листом молча превращала весь экран в «HTTP 400 Bad Request».
    Кладём значения в память и передаём номер.
    """
    # Ключ — счётчик, а не размер словаря: при `len % 100000` на
    # стотысячной записи ключ навсегда становился «0», и каждая новая
    # кнопка вела бы на последнюю созданную ссылку. Держим 5000 последних:
    # кнопка старше и так уже перекрыта следующими экранами.
    ключ = str(next(_счётчик_ссылок))
    _ссылки[ключ] = части
    while len(_ссылки) > 5000:
        _ссылки.pop(next(iter(_ссылки)))
    return ключ


def развернуть(ключ, сколько=2):
    части = _ссылки.get(ключ)
    if not части:
        return (None,) * сколько
    return части


def э(текст):
    """Чужой текст в HTML-сообщение только через это.

    Названия из Syrve, комментарии из Loopa и то, что набрал человек,
    вставлялись как есть. В номенклатуре есть «Glovo <800», и любое
    «цена < 50» от человека — Telegram отвечает отказом, человек видит
    «Сломалось». Одно место экранирования вместо двадцати семи.
    """
    return html.escape(str(текст if текст is not None else ""), quote=False)


ПРЕДЕЛ_TELEGRAM = 4000        # официальный 4096, оставляем запас на теги


# Чаты, которым следующее сообщение обязано принести нижнюю клавиатуру.
# Телеграм в одном сообщении умеет либо кнопки под текстом, либо
# клавиатуру снизу — не оба сразу. Поэтому при входе в модуль первое
# сообщение отдаёт клавиатуру: без неё человек видит данные и не может
# двинуться дальше (ровно это и сломалось 13.09).
_ждут_клавиатуру = set()


def say(chat, text, inline=None, keys=True):
    # У групп id отрицательный. Нижнее меню там вешать нельзя: оно
    # появится у всех участников чата, а команды у них разные.
    if isinstance(chat, int) and chat < 0:
        keys = False
    markup = None
    if chat in _ждут_клавиатуру:
        _ждут_клавиатуру.discard(chat)
        markup = keyboard(chat)
    elif inline:
        markup = {"inline_keyboard": inline}
    elif keys:
        markup = keyboard(chat)
    # Telegram отказывает сообщению длиннее 4096 символов целиком — и
    # человек не получает ничего. Режем по строкам; кнопки — к последнему.
    куски, текущий = [], ""
    for строка in text.split("\n"):
        if len(текущий) + len(строка) + 1 > ПРЕДЕЛ_TELEGRAM and текущий:
            куски.append(текущий)
            текущий = ""
        текущий += ("\n" if текущий else "") + строка
    куски.append(текущий)
    ответ = None
    for i, кусок in enumerate(куски):
        ответ = tg("sendMessage", chat_id=chat, text=кусок, parse_mode="HTML",
                   reply_markup=markup if i == len(куски) - 1 else None)
    # Разговор помним целиком — иначе по кнопке «Ошибка» придёт одно
    # «не работает» без единой подробности.
    bugs.запомнить(chat, "бот", re.sub(r"<[^>]+>", "", text))
    return ответ


def правка(q, text=None, inline=None):
    """Переписать сообщение, на кнопку которого нажали.

    Нужно там, где список меняется от нажатия. Новое сообщение оставило бы
    в чате старое — с кнопками на позиции, которых уже нет, и человек видел
    бы «такого в списке уже нет» на кнопку, нажатую секунду назад
    (23.10.2026, спецпредложение).

    Телеграм отвергает правку, если текст и клавиатура не изменились —
    это не ошибка, а отказ от пустой работы, поэтому молчим.
    """
    m = q.get("message") or {}
    chat, mid = (m.get("chat") or {}).get("id"), m.get("message_id")
    if not chat or not mid:
        return None
    разметка = {"inline_keyboard": inline} if inline else None
    if text is None:
        return tg("editMessageReplyMarkup", chat_id=chat, message_id=mid,
                  reply_markup=разметка)
    bugs.запомнить(chat, "бот", re.sub(r"<[^>]+>", "", text))
    return tg("editMessageText", chat_id=chat, message_id=mid, text=text,
              parse_mode="HTML", reply_markup=разметка)


# -------------------------------------------------------------------- служебное
def audit(line):
    with open(AUDIT, "a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}\t{line}\n")


def load_pending():
    try:
        return json.load(open(PENDING))
    except Exception:
        return []


_очередь = threading.Lock()      # pending.json пишут и watcher, и обработчик


def save_pending(items):
    _записать_json(PENDING, items)


# Меню украинское, ищут вперемешку. Часть слов не сводится заменой букв:
# «сок» и «сік» — разные слова. Держим словарь основ: ключ — русская основа,
# значение — украинская, которую и ищем в названии.
RU_UA = {
    "сок": "сик", "напит": "напий", "куриц": "курк", "курин": "куряч",
    "сыр": "сир", "сливочн": "вершков", "говядин": "яловичин",
    "тунец": "тунець", "угор": "вугор", "овощ": "овоч", "гриб": "гриб",
    "остр": "гостр", "копчен": "копчен", "запечен": "запечен",
    "кофе": "кава", "мороженое": "морозив", "картофел": "картопл",
    "яйц": "яйц", "хлеб": "хлиб", "лапш": "локшин", "клубни": "полуни",
    "яблок": "яблук", "огурец": "огирок", "перец": "перець",
    "креветк": "креветк", "лосос": "лосос", "напиток": "напий",
}


def load_aliases():
    """Словарь написаний из aliases.json. Пересобирается `python3 aliases.py`,
    правится руками — потому и читается с диска, а не зашит в код."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "aliases.json")) as f:
            return json.load(f)
    except Exception:
        return {}


ALIASES = load_aliases()


def _close(q, name, cutoff=0.75):
    """Похоже ли слово из названия на запрос. Ловит то, чего не берёт словарь:
    «моти» против «мочі» — обе транслитерации японского, обе в ходу; плюс
    обычные опечатки."""
    return any(SequenceMatcher(None, q, w).ratio() >= cutoff
               for w in name.split() if abs(len(w) - len(q)) <= 3)


def _needles(word):
    """Как ещё может выглядеть это слово в названии.

    Кроме словаря — основа слова: «тунец» должен находить «з тунцем»,
    а окончания в украинском и русском расходятся почти всегда."""
    out = {word} | {ua for ru, ua in RU_UA.items() if ru in word}
    # Основу берём только у слов. У чисел она вредна: от артикула 03395
    # остаётся «033», а это «0,33 л» в названии каждого напитка.
    if len(word) >= 5 and not word.isdigit():
        out.add(word[:len(word) - 2])
    return out


def find(query):
    """Ищем по артикулу или куску названия. Цена — из Cloud API, карточке не верим."""
    q = cappi.norm_full(query)
    menu = cappi.cloud_prices()

    цифры = re.fullmatch(r"\d{3,}", q)

    def matches(code, p):
        if q == str(code).lower():
            return True
        if цифры:
            # Ищут артикул — значит по названию искать нечего.
            return False
        name = cappi.norm_full(p["name"])
        alias = " ".join(ALIASES.get(code, []))
        # Каждое слово запроса должно найтись, иначе «сливочная креветка»
        # вернёт все креветки подряд.
        return all(any(n in name or n in alias for n in _needles(w))
                   for w in q.split())

    hits = [(c, p) for c, p in menu.items() if matches(c, p)]
    if re.fullmatch(r"\d{3,}", q):
        # Похоже на артикул: либо он есть, либо его нет. Приблизительный
        # поиск по цифрам выдал бы десяток случайных позиций — как было с
        # несуществующим 03395, нашедшим двенадцать напитков.
        return sorted(hits, key=lambda x: x[1]["name"])
    if not hits and len(q) >= 3:
        # Точного совпадения нет — пробуем приблизительно, но только тогда,
        # иначе точный запрос утонет в похожих.
        hits = [(c, p) for c, p in menu.items()
                if _close(q, cappi.norm_full(p["name"]))]
    return sorted(hits, key=lambda x: x[1]["name"])


def where_shown(guid, name):
    """Какую цену показывают гостю. Сайт — точно по guid, Glovo — по названию."""
    site = glovo = None
    try:
        row = cappi.site_prices().get(guid)
        site = row["price"] if row else None
    except Exception:
        pass
    try:
        glovo = cappi.glovo_prices().get(cappi.norm(name))
    except Exception:
        pass
    return site, glovo


def fmt(p):
    """Цена без хвоста .0 — 46, а не 46.0."""
    return f"{p:g}"


# ------------------------------------------------------------------- экраны
def помощь(chat):
    """Короткая, под роль. Всё, что можно нажать, — в кнопках; здесь
    только то, что быстрее написать словами."""
    роль = access.роль(chat) or "—"
    т = [f"<b>Джарвис</b> · роль: {роль}",
         "Кнопки внизу, но можно просто сказать или написать словами —",
         "не понял командой, разберусь смыслом.", ""]
    if access.можно(chat, "показатели"):
        т += ["<b>Цифры</b>",
              "    <code>итоги за вчера</code> · <code>за 9.09</code> · <code>отмены вчера</code>",
              f"    итоги дня приходят сами в {REPORT_AT}"]
    if access.можно(chat, "цены"):
        т += ["<b>Цены</b>",
              "    <code>окрошка</code> — найти позицию",
              "    <code>/set 03275 46</code> — цена с ночи · <code>/set 03275 46 сейчас</code> — сразу",
              "    список — пришли прейскурант, по строке на позицию",
              f"    бот сам проверит сайт и Glovo и напишет · скачок больше {MAX_CHANGE_PCT}% переспросит"]
    if access.можно(chat, "показатели"):
        т += ["<b>Люди</b>",
              "    <code>Лазарева 5/4</code> — тайный гость: было 5, прошло 4"]
    if access.можно(chat, "админка"):
        т += ["<b>Служебное</b>",
              "    <code>/people шеф_id 123456789</code> — кому слать запрос правок часов",
              "    <code>/group</code> в чате — слать туда итоги дня"]
    say(chat, "\n".join(т))


def screen_item(chat, code, p):
    """Карточка позиции с кнопками действий."""
    txt = (f"<b>{э(p['name'])}</b>\n"
           f"артикул <code>{code}</code>\n\n"
           f"в Syrve: <b>{fmt(p['price'])} ₴</b>")
    if p["next"] is not None:
        txt += f"\nзапланировано: <b>{fmt(p['next'])} ₴</b> с {(p['next_date'] or '')[:10]}"
    if not p["in_menu"]:
        txt += "\n<i>не показывается в меню</i>"
    кнопки = [[{"text": "✏️ Изменить цену", "callback_data": f"ed:{code}"}],
              [{"text": "👀 Где и почём показывается", "callback_data": f"sh:{code}"}]]
    try:
        в_стопе = [s for s in stoplist.список() if s["productId"] == p["id"]]
    except Exception:
        в_стопе = []
    if в_стопе:
        txt += "\n<b>🛑 в стопе:</b> " + ", ".join(s["точка"] for s in в_стопе)
        кнопки += [[{"text": f"▶️ Снять со стопа · {s['точка']}",
                     "callback_data": f"sr:{ссылка(p['id'], s['terminalGroupId'])}"}]
                   for s in в_стопе]
    else:
        кнопки += [[{"text": f"🛑 В стоп · {имя}",
                     "callback_data": f"sa:{ссылка(p['id'], tid)}"}]
                   for tid, имя in stoplist.терминалы().items()
                   if имя not in ("Отменённый заказ",)]
    say(chat, txt, inline=кнопки)


def cmd_price(chat, query):
    if not query:
        _await[chat] = {"what": "search"}
        return say(chat, "Что искать? Напиши часть названия или артикул.")
    hits = find(query)
    if not hits:
        if re.fullmatch(r"\d{3,}", query.strip()):
            return say(chat, f"Артикула <b>{query.strip()}</b> в меню нет.\n"
                             f"<i>Проверь номер или найди позицию по названию.</i>")
        return say(chat, f"Не нашёл: <b>{э(query)}</b>")
    if len(hits) == 1:
        return screen_item(chat, *hits[0])
    if len(hits) > 20:
        return say(chat, f"Слишком много совпадений ({len(hits)}). Уточни запрос.")
    say(chat, f"Нашёл {len(hits)}:", inline=[
        [{"text": f"{fmt(p['price'])} ₴  ·  {p['name'][:34]}",
          "callback_data": f"it:{code}"}] for code, p in hits])


def расхождения_витрин():
    """Где Syrve, сайт и Glovo показывают разные цены.

    Гость платит ту цену, которую видит на сайте или в Glovo, а не ту,
    что стоит в Syrve. Пока сверку надо было запускать руками,
    «Моршинська без газу 0,5 л» продавалась на Glovo за 99 ₴ при цене 49 в
    Syrve — и узнали об этом случайно.
    """
    syr = {k: v for k, v in cappi.cloud_prices().items() if v["in_menu"]}
    site, glovo = cappi.site_prices(), cappi.glovo_prices()
    расхождения = []
    for code, v in sorted(syr.items(), key=lambda x: x[1]["name"]):
        row = site.get(v["id"])                       # сайт — точно по guid
        сайт = row["price"] if row else None
        гл = glovo.get(cappi.norm(v["name"]))         # Glovo — только по названию
        if сайт is None and гл is None:
            continue
        if ((сайт is not None and сайт != v["price"])
                or (гл is not None and abs(гл - v["price"]) > 0.01)):
            расхождения.append({"код": code, "название": v["name"],
                                "guid": v["id"], "syrve": v["price"],
                                "сайт": сайт, "glovo": гл, "запланировано": None})
    _отметить_запланированные(расхождения)
    return расхождения, {"syrve": len(syr), "сайт": len(site), "glovo": len(glovo)}


def _отметить_запланированные(расхождения):
    """Проставляем цену, которая встанет ночью, если приказ уже есть.

    Без этого бот ругался на расхождение, которое сам же и закрывает через
    несколько часов: цена на Glovo уже новая, в Syrve ещё старая, приказ
    стоит на сегодняшнюю ночь — и всё равно тревога.
    """
    if not расхождения:
        return
    завтра = (date.today() + timedelta(days=1)).isoformat()
    try:
        with cappi.Syrve() as s:
            for r in расхождения:
                план, _ = s.price_of(r["guid"], завтра)
                if план is not None and abs(план - r["syrve"]) > 0.005:
                    r["запланировано"] = план
    except Exception as e:
        bugs.записать("апи", f"не смог прочитать запланированные цены: {e}",
                      где="сверка")


def _строка_расхождения(r):
    хвост = (f"\n     <i>ночью встанет {fmt(r['запланировано'])} — приказ уже есть</i>"
             if r.get("запланировано") else "")
    return (f"<code>{r['код']}</code> {r['название'][:34]}\n"
            f"     Syrve <b>{fmt(r['syrve'])}</b> · "
            f"сайт {fmt(r['сайт']) if r['сайт'] is not None else '—'} · "
            f"Glovo {fmt(r['glovo']) if r['glovo'] is not None else '—'}{хвост}")


def cmd_check(chat):
    _печатает(chat)
    плохие, сколько = расхождения_витрин()
    m = fmt
    строки = [f"<b>Цены</b> · Syrve {сколько['syrve']} · сайт {сколько['сайт']} · Glovo {сколько['glovo']}"]
    if not плохие:
        строки.append("🟢 расхождений нет")
        return say(chat, "\n".join(строки))
    ждут = [r for r in плохие if r.get("запланировано")]
    строки.append(f"🔴 расхождений <b>{len(плохие)}</b>" + (f" · {len(ждут)} выровняются ночью" if ждут else ""))
    for r in плохие[:15]:
        цены = f"Syrve {m(r['syrve'])}"
        if r["сайт"] is not None:
            цены += f" · сайт {m(r['сайт'])}"
        if r["glovo"] is not None:
            цены += f" · Glovo {m(r['glovo'])}"
        строки.append(f"    {r['код']} {э(r['название'][:30])} — {цены}"
                      + (f" → ночью {m(r['запланировано'])}" if r.get("запланировано") else ""))
    if len(плохие) > 15:
        строки.append(f"    ещё {len(плохие) - 15}")
    say(chat, "\n".join(строки))


def cmd_pending(chat):
    items = [i for i in load_pending() if i["chat"] == chat]
    if not items:
        return say(chat, "Ничего не стоит на проверке.")
    say(chat, "\n".join(
        f"<code>{i['code']}</code> {i['name'][:28]} → {fmt(i['price'])} ₴\n"
        f"     {'приказ принят?' if i.get('stage') == 'planned' else 'сайт и Glovo'}"
        f" — {datetime.fromisoformat(i['due']):%d.%m %H:%M}" for i in items))


def _рабочий_день():
    """До открытия (10:00) сегодняшних данных ещё нет — показываем вчера."""
    return date.today() - timedelta(days=1) if datetime.now().hour < 10 else date.today()


def cmd_report(chat, day=None, live=True, коротко=False):
    """Отчёт дня. Под ним две кнопки — полный и короткий (06.12.2026):
    короткий читают с телефона на ходу, полный — когда разбираются.
    Кнопки периода сохраняют выбранную форму."""
    _печатает(chat)
    day = day or date.today()
    н = настройки.мои(chat)
    код = "отк" if коротко else "отч"
    форма = [[{"text": ("• " if not коротко else "") + "📋 полный",
               "callback_data": f"пр:отч:{day.isoformat()}"},
              {"text": ("• " if коротко else "") + "⚡ короткий",
               "callback_data": f"пр:отк:{day.isoformat()}"}]]
    say(chat, report.render(report.collect(day), live=live, блоки=н["блоки"], точка=н["точка"],
                            коротко=коротко),
        inline=форма + _период(код, day))


НЕДЕЛЯ_ПЕРИОДЫ = {"тек": "эта неделя", "прош": "прошлая неделя"}


def cmd_неделя(chat, период="тек"):
    """Недельная сводка: план/факт, чек, потери, отзывы, времена, фудкост.

    Форму задал заказчик: строки — показатели, столбцы — точки и сеть.
    Рисуется таблицей в <pre>, иначе три колонки цифр не прочесть.
    """
    _печатает(chat)
    с, по = (неделя.границы(date.today()) if период == "тек"
             else неделя.прошлая())
    # Незакрытая неделя — это срез, а не итог, и молчать об этом нельзя:
    # 98% плана в среду и 98% в воскресенье — разные новости.
    хвост = ("\n\n<i>Неделя не закрыта — цифры на сейчас.</i>"
             if по >= date.today() else "")
    say(chat, неделя.нарисовать(неделя.собрать(с, по)) + хвост,
        inline=[[{"text": ("• " if п == период else "") + подпись,
                  "callback_data": f"нд:{п}"}
                 for п, подпись in НЕДЕЛЯ_ПЕРИОДЫ.items()]])


def cmd_кпи_админов(chat, период="прош"):
    """Премия администраторов за неделю: выполнен план филиала — начислено.

    Отдельным экраном, а не строкой в отчёте: по нему начисляют, и лезть
    за ним в середину большого отчёта неудобно.
    """
    _печатает(chat)
    с, по = (неделя.границы(date.today()) if период == "тек"
             else неделя.прошлая())
    строки = неделя.кпи(неделя.для_кпи(с, по))
    if по >= date.today():
        # Неделя ещё идёт: показывать это как начисление нельзя.
        строки += ["", "<i>Неделя не закрыта — это прикидка, а не начисление.</i>"]
    say(chat, "\n".join(строки),
        inline=[[{"text": ("• " if п == период else "") + подпись,
                  "callback_data": f"ка:{п}"}
                 for п, подпись in (("прош", "прошлая неделя"),
                                    ("тек", "эта неделя"))]])


def план_на_месяц(chat, аргументы):
    """«месяц 4350000 4450000» — раскладка на филиалы, недели и дни.

    Ничего не записываем: показываем карточку и ждём нажатия. План решает,
    кому и сколько начислят премию, — такое не должно ложиться от опечатки
    в свободном тексте.
    """
    if not access.можно(chat, "ввод"):
        return say(chat, "Ставить план может оператор или админ.")
    числа = []
    for a in аргументы:
        n = _номер(re.sub(r"[^\d.,]", "", a).replace(",", "."))
        if n:
            числа.append(n)
    if not числа:
        return say(chat, "Жду суммы: <code>месяц 4350000 4450000</code>\n"
                         "<i>Первая — операционный план, вторая — админский. "
                         "Вторую можно не писать, тогда он будет равен первому.</i>")
    суммы = {"опер": числа[0], "админ": числа[1] if len(числа) > 1 else числа[0]}
    след = date.today().replace(day=1) + timedelta(days=32)
    цель = след.replace(day=1)
    say(chat, f"Считаю раскладку на {цель:%m.%Y}… "
              f"<i>смотрю восемь недель факта, это полминуты.</i>")
    try:
        проп = планировщик.пропорции()
        план = планировщик.разложить(цель.year, цель.month, суммы, проп)
        св = планировщик.сводка(цель.year, цель.month, план, проп)
    except Exception as e:
        return say(chat, f"❌ Не получилось посчитать: {э(str(e)[:150])}")

    tok = f"P{int(time.time())}{chat % 1000}"
    with _lock:
        _confirm[tok] = {"создан": time.time(), "план": план, "год": цель.year,
                         "месяц": цель.month, "chat": chat}
    m = report.money
    строки = [f"🎯 <b>План на {цель:%m.%Y}</b>", ""]
    for вид, подпись in (("опер", "операционный"), ("админ", "админский")):
        по_ф = св["по_филиалам"][вид]
        строки.append(f"<b>{подпись.capitalize()} · {m(св['итого'][вид])} ₴</b>")
        строки.append("    " + " · ".join(f"{ф} {m(v)}" for ф, v in sorted(по_ф.items())))
    строки += ["", "<b>По неделям</b> (опер / админ)"]
    for n, нач, кон in св["границы"]:
        строки.append(f"{нач:%d.%m}–{кон:%d.%m} · {m(св['недели']['опер'][n])}"
                      f" / {m(св['недели']['админ'][n])}")
    п = св["пропорции"]
    доли = " · ".join(f"{ф} {v * 100:.1f}%" for ф, v in sorted(п["доли"].items()))
    строки += ["", f"<i>Доли филиалов и вес дней недели — из факта "
                   f"{п['с']:%d.%m}–{п['по']:%d.%m}: {доли}. "
                   f"Неделя — сумма своих дней, отдельно не задаётся.</i>"]
    return say(chat, "\n".join(строки), inline=[[
        {"text": "✅ Поставить", "callback_data": f"пм:{tok}"},
        {"text": "✖️ Отмена", "callback_data": f"no:{tok}"}]])


def cmd_plan(chat, текст):
    """Показывает план или принимает его таблицей — в том виде, как ведут."""
    p = report.load_plan()
    args = текст.split()

    if not текст.strip():
        today = date.today()
        сумма, по_точкам, откуда = report.plan_for(today)
        строки = [f"<b>План · {today:%d.%m}</b> · "
                  + (f"<b>{report.money(сумма)} ₴</b>" if сумма else "не задан")]
        if по_точкам:
            строки.append("    " + " · ".join(f"{report.ТОЧКИ.get(т, т)} {report.money(v)}"
                                             for т, v in sorted(по_точкам.items(), key=lambda x: -x[1])))
        if p.get("weekly"):
            строки.append("")
            # План хранится по датам; показываем текущую неделю по дням,
            # а не «пн 0 вт 0» из пустых ключей.
            пн = date.today() - timedelta(days=date.today().weekday())
            неделя = [пн + timedelta(days=i) for i in range(7)]
            for точка, дни in p["weekly"].items():
                суммы = [дни.get(d.isoformat()) or дни.get(report.ДНИ[d.weekday()]) or 0
                         for d in неделя]
                строки.append(f"{report.ТОЧКИ.get(точка, точка)} <b>{report.money(sum(суммы))} ₴</b> · неделя с {пн:%d.%m}")
                строки.append("    " + " · ".join(
                    f"{report.ДНИ[d.weekday()]} {report.money(v) if v else '—'}"
                    for d, v in zip(неделя, суммы)))
        строки += ["", "Поменять: пришли таблицу как есть — точка, под ней дни с суммами.",
                   "На месяц: <code>месяц 4350000 4450000</code> — операционный и админский, "
                   "разложу по филиалам, неделям и дням сам.",
                   "На один день: <code>/plan 45000</code>"]
        кнопки = []
        if таблица.настроена():
            кнопки = [[{"text": "📊 Перезалить таблицу", "callback_data": "тз:м"}]]
        return say(chat, "\n".join(строки), inline=кнопки or None)

    # Месячная цифра — раскладывает бот. Человеку остаётся назвать две суммы,
    # а не тридцать один день на два филиала и два плана.
    if args[0].lower().startswith("месяц"):
        return план_на_месяц(chat, args[1:])

    # Одно число — точечный план на сегодня.
    if len(args) == 1:
        try:
            сумма = float(re.sub(r"[^\d.,]", "", args[0]).replace(",", "."))
        except ValueError:
            return say(chat, f"Не понял сумму: <b>{args[0]}</b>")
        p.setdefault("days", {})[date.today().isoformat()] = сумма
        report.save_plan(p)
        return say(chat, f"План на {date.today():%d.%m}: "
                         f"<b>{report.money(сумма)} ₴</b>\n"
                         f"<i>Он перебивает недельный только на сегодня.</i>")

    план, ошибки = report.parse_plan(текст)
    недели = план.pop("__недели__", None)
    if недели:
        p.setdefault("month_weeks", {})[date.today().strftime("%Y-%m")] = недели
    заполненные = {т: д for т, д in план.items() if д}
    if недели and not заполненные:
        report.save_plan(p)
        итого = sum(недели.values())
        строки = [f"✅ <b>Накопительный план на {date.today():%B %Y}</b>", ""]
        for n, (_, нач, кон) in enumerate(report.недели_месяца(date.today()), 1):
            сумма = недели.get(n)
            if сумма:
                дней = (кон - нач).days + 1
                строки.append(f"  неделя {n}: {нач:%d.%m}–{кон:%d.%m} "
                              f"({дней} дн) — {report.money(сумма)} ₴")
        строки += ["", f"Итого <b>{report.money(итого)} ₴</b> за месяц"]
        return say(chat, "\n".join(строки))
    if not заполненные:
        return say(chat, "Не нашёл в тексте дней с суммами.\n"
                         "Ожидаю строку с названием точки, а под ней дни — "
                         "<code>Пн  58420</code> или <code>14.09.2026  59004,2</code>.")
    # Дописываем, а не заменяем: план часто присылают по одной точке, и
    # затирать этим вторую значит молча обнулить ей план.
    было = p.setdefault("weekly", {})
    for точка, дни in заполненные.items():
        было.setdefault(точка, {}).update(дни)
    report.save_plan(p)
    строки = ["✅ <b>Недельный план принят</b>", ""]
    for точка, дни in заполненные.items():
        строки.append(f"<b>{report.ТОЧКИ.get(точка, точка)}</b> — "
                      f"{report.money(sum(дни.values()))} ₴/нед")
        # Показываем в том виде, в каком прислали: план датами по дням
        # недели — это семь нулей, и человек решает, что запись не прошла.
        по_датам = sorted(д for д in дни if re.fullmatch(r"\d{4}-\d\d-\d\d", д))
        if по_датам:
            строки.append("    " + "  ".join(
                f"{date.fromisoformat(д):%d.%m} {report.money(дни[д])}"
                for д in по_датам))
        недельные = [d for d in report.ДНИ if d in дни]
        if недельные:
            строки.append("    " + "  ".join(
                f"{d} {report.money(дни[d])}" for d in недельные))
    итого = sum(sum(д.values()) for д in заполненные.values())
    строки += ["", f"Итого <b>{report.money(итого)} ₴</b> в неделю"]
    if ошибки:
        строки += ["", "⚠️ <b>Суммы не сходятся с итогами в таблице:</b>"]
        строки += [f"    {o}" for o in ошибки]
        строки.append("<i>План записал по дням — проверь исходную таблицу.</i>")
    say(chat, "\n".join(строки))


def cmd_healthcheck(chat):
    _печатает(chat)
    import subprocess
    # Таймаут здесь — не исключение, а один из возможных ответов: экран
    # ровно про то, отвечают ли источники. 02.11.2026 сайт залипал на
    # 29–30 секунд на каждом шестом запросе, проверка не уложилась в
    # минуту, и TimeoutExpired уходил наружу — человек жал «проверка
    # связи» и получал «Сломалось», то есть ответ хуже молчания.
    # У суточного сторожа (_watch_здоровье) такая защита была с самого
    # начала, у кнопки — нет; перекос тот же, что был у _get и _post.
    # TimeoutExpired несёт частичный вывод: показываем, что успело.
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "healthcheck.py")],
                           capture_output=True, text=True, timeout=90)
        вывод = r.stdout or r.stderr or ""
    except subprocess.TimeoutExpired as e:
        частично = e.stdout or ""
        if isinstance(частично, bytes):
            частично = частично.decode("utf-8", "replace")
        вывод = (частично.rstrip() + "\n\n"
                 "⏳ проверка не уложилась в 90 секунд — об остальных "
                 "источниках сказать нечего")
    say(chat, "<pre>" + вывод[-3500:] + "</pre>")


def cmd_audit(chat, n=15):
    """Журнал смен цен — кто, что и когда менял."""
    try:
        строки = open(AUDIT).read().strip().splitlines()[-n:]
    except FileNotFoundError:
        строки = []
    if not строки:
        return say(chat, "Журнал пуст — цены через бота ещё не меняли.")
    out = ["<b>Последние изменения цен</b>", ""]
    for s in строки:
        ч = s.split("\t")
        out.append(f"<code>{ч[0][5:16]}</code> {ч[1]} · {ч[3] if len(ч)>3 else ''}"
                   f"\n     {ч[2][:34] if len(ч)>2 else ''}"
                   f"  {ч[5] if len(ч)>5 else ''}")
    say(chat, "\n".join(out))


def cmd_access(chat):
    """Список людей с ролями и кнопками управления."""
    if not access.можно(chat, "доступ"):
        return say(chat, "Управлять доступом может только админ.")
    люди = access.все()
    строки = [f"<b>Доступ к боту</b> — {len(люди)} чел.", ""]
    кнопки = []
    for uid, v in sorted(люди.items(), key=lambda x: x[1]["роль"]):
        сам = "  ← ты" if int(uid) == chat else ""
        имя = f" {v['имя']}" if v.get("имя") else ""
        строки.append(f"  <code>{uid}</code>{имя} — <b>{v['роль']}</b>{сам}")
        кнопки.append([{"text": f"{v['роль'][:4]}· {uid}{имя}",
                        "callback_data": f"ac:{uid}"}])
    строки += ["", "<b>Роли</b>"]
    строки += [f"  <b>{r}</b> — {access.ОПИСАНИЕ[r]}" for r in access.РОЛИ]
    строки += ["", "Нажми на человека, чтобы сменить роль или убрать.",
               "Добавить: <code>/access 123456789 смотрящий</code>",
               "<i>Свой id человек увидит, написав боту.</i>"]
    say(chat, "\n".join(строки), inline=кнопки or None)


def экран_человека(chat, uid):
    v = access.все().get(str(uid))
    if not v:
        return say(chat, "Такого уже нет в списке.")
    кнопки = [[{"text": f"→ {r}", "callback_data": f"ar:{uid}:{r}"}]
              for r in access.РОЛИ if r != v["роль"]]
    кнопки.append([{"text": "🚫 Убрать доступ", "callback_data": f"ax:{uid}"}])
    say(chat, f"<code>{uid}</code>" + (f" {v['имя']}" if v.get("имя") else "")
              + f"\nсейчас: <b>{v['роль']}</b>"
                f"\nдобавлен: {v.get('когда', '—')[:16]}"
                f" ({v.get('кто_добавил', '—')})",
        inline=кнопки)


def cmd_access_add(chat, args):
    if not access.можно(chat, "доступ"):
        return say(chat, "Управлять доступом может только админ.")
    if not args:
        return say(chat, "Формат: <code>/access 123456789 смотрящий</code>\n"
                         "Роли: " + ", ".join(access.РОЛИ))
    uid = re.sub(r"\D", "", args[0])
    if not uid:
        return say(chat, f"Не похоже на id: <b>{args[0]}</b>")
    роль = args[1].lower() if len(args) > 1 else "смотрящий"
    if роль not in access.РОЛИ:
        return say(chat, f"Неизвестная роль: <b>{роль}</b>\n"
                         "Есть: " + ", ".join(access.РОЛИ))
    имя = " ".join(args[2:]) or None
    access.добавить(uid, роль, кто=chat, имя=имя)
    say(chat, f"✅ <code>{uid}</code> — <b>{роль}</b>\n"
              f"<i>{access.ОПИСАНИЕ[роль]}</i>")
    try:
        say(int(uid), f"Тебе выдали доступ к боту Cappi Core.\n"
                      f"Роль: <b>{роль}</b> — {access.ОПИСАНИЕ[роль]}\n\n"
                      f"Напиши /start.")
    except Exception:
        pass


def cmd_botstate(chat):
    очередь = load_pending()
    строки = [
        "<b>Состояние бота</b>", "",
        f"запущен: <code>{datetime.fromtimestamp(START):%d.%m %H:%M}</code>",
        f"в очереди проверок: <b>{len(очередь)}</b>",
        f"словарь написаний: <b>{sum(len(v) for v in ALIASES.values())}</b>",
        f"итоги дня в <b>{REPORT_AT}</b>",
        f"проверка цен на сайте и в Glovo через <b>{CHECK_AFTER_MIN} мин</b>",
        f"порог опечатки: <b>{MAX_CHANGE_PCT}%</b>",
        "", f"папка: <code>{HERE}</code>",
    ]
    say(chat, "\n".join(строки))


# --------------------------------------------------------------- смена цены
def дата_из_текста(строка):
    """Дата из аргумента команды или None, если это не дата.

    Раньше `date.fromisoformat` вызывался прямо на пользовательском вводе:
    «/report абв» или «/report 2026-13-45» роняли обработчик, и человек
    получал «Сломалось» вместо «это не дата».
    """
    строка = (строка or "").strip()
    for формат in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%d.%m"):
        try:
            д = datetime.strptime(строка, формат).date()
            return д.replace(year=date.today().year) if формат == "%d.%m" else д
        except ValueError:
            continue
    return None


def _default_date():
    """Завтра — чтобы цена сменилась ночью, а не в рабочий день."""
    return date.today() + timedelta(days=1) if DEFAULT_TOMORROW else date.today()


def prepare(chat, code, new_price, when, user, несмотря=False):
    """Готовим изменение и показываем карточку подтверждения.

    Ещё ничего не меняем. `несмотря` — человек увидел предупреждение о
    крупном скачке и подтвердил, что цена верная.
    """
    if not access.можно(chat, "цены"):
        return say(chat, f"Менять цены может оператор или админ, "
                         f"а у тебя роль «{access.роль(chat) or 'без роли'}». "
                         f"Посмотреть цену могу.")
    hits = [h for h in find(code) if str(h[0]).lower() == str(code).lower()]
    if not hits:
        return say(chat, f"Нет позиции с артикулом <code>{code}</code>.")
    _, p = hits[0]
    old = p["price"]
    скачок = abs(new_price - old) / max(old, 1) * 100
    if скачок > MAX_CHANGE_PCT and not несмотря:
        # Порог защищает от опечатки, а не запрещает крупные правки. Раньше
        # здесь был тупик и совет «делай в Syrve руками» — а руками как раз
        # и не надо: приказ, сделанный мимо бота, никто потом не проверит на
        # сайте и в Glovo. Спрашиваем второй раз и проводим.
        куда = "дороже" if new_price > old else "дешевле"
        тк = f"J{int(time.time())}{chat % 1000}"
        with _lock:
            _confirm[тк] = {"создан": time.time(), "скачок": True, "code": code, "price": new_price,
                            "date": when.isoformat(), "chat": chat, "user": user}
        return say(chat,
                   f"⚠️ <b>{э(p['name'])}</b>\n"
                   f"<b>{fmt(old)} → {fmt(new_price)} ₴</b> — "
                   f"на {скачок:.0f}% {куда}\n\n"
                   f"Это больше порога в {MAX_CHANGE_PCT}%, который стоит "
                   f"против опечатки. Если цена верная — проведу.",
                   inline=[[{"text": "⚠️ Да, цена верная",
                             "callback_data": f"gv:{тк}"},
                            {"text": "✖️ Отмена", "callback_data": f"no:{тк}"}]])
    with cappi.Syrve() as s:
        match = [x for x in s.products() if str(x.get("num")) == str(code)]
        if not match:
            return say(chat, f"Артикул <code>{code}</code> есть в меню, "
                             f"но нет в номенклатуре.")
        pid = match[0]["id"]
        cur, dep = s.price_of(pid, when.isoformat())
    if dep is None:
        return say(chat, f"У позиции нет действующей цены на {when:%d.%m} — "
                         f"приказ вслепую делать не буду.")

    tok = f"{int(time.time())}{chat % 1000}"
    with _lock:
        _confirm[tok] = {"создан": time.time(), "pid": pid, "dep": dep, "price": new_price,
                         "date": when.isoformat(), "code": code, "name": p["name"],
                         "old": cur, "chat": chat, "user": user}
    сегодня = when == date.today()
    other = date.today() if сегодня is False else date.today() + timedelta(days=1)
    когда = ("<b>сейчас</b>, посреди дня — задену открытые кассовые смены"
             if сегодня else
             f"ночью с {date.today():%d.%m} на {when:%d.%m}, около 3:00")
    say(chat,
        f"<b>{э(p['name'])}</b>\nартикул <code>{code}</code>\n\n"
        f"<b>{fmt(cur)} ₴  →  {fmt(new_price)} ₴</b>\n"
        f"{когда}",
        inline=[
            [{"text": "✅ Провести", "callback_data": f"go:{tok}"},
             {"text": "✖️ Отмена", "callback_data": f"no:{tok}"}],
            [{"text": ("⚡️ Поменять сейчас" if not сегодня
                       else f"🌙 Лучше ночью, на {other:%d.%m}"),
              "callback_data": f"dt:{tok}"}],
        ])


def do_change(c):
    with cappi.Syrve() as s:
        doc = s.set_price(c["pid"], c["dep"], c["price"], c["date"])
    audit(f'{c["user"]}\t{c["code"]}\t{c["name"]}\t{c["old"]} -> {c["price"]}\t'
          f'с {c["date"]}\tприказ №{doc["documentNumber"]}')
    сегодня = c["date"] == date.today().isoformat()
    # Приказ на завтра проверять сегодня бессмысленно — цена ещё
    # не должна была измениться. Сначала убеждаемся, что Syrve его принял и
    # показывает как запланированный, а сайт и Glovo смотрим в тот день.
    with _очередь:
        items = load_pending()
        items.append({**{k: c[k] for k in ("code", "name", "price", "old",
                                           "chat", "date")},
                      "guid": c["pid"],
                      "doc": doc["documentNumber"],
                      "stage": "showcase" if сегодня else "planned",
                      "due": (datetime.now() + timedelta(
                          minutes=CHECK_AFTER_MIN if сегодня else 5)).isoformat()})
        save_pending(items)
    return doc



# ------------------------------------------------------------- цены списком
# Прейскурант присылают так, как он лежит в таблице: строка = позиция, в
# конце цена. Отвечать на такое «Не понял» — заставлять человека делать
# тридцать раз /set вручную, ради чего бот и не нужен.
СТРОКА_ЦЕНЫ = re.compile(
    r"^\s*(?P<имя>.*?[^\d\s.,])[\s.]+(?P<цена>\d+(?:[.,]\d{1,2})?)\s*(?:грн|₴|uah)?\s*$",
    re.I)


def разобрать_список(текст):
    """Строки «название … цена». Цена — последнее число: в названиях свои
    числа («20 гр», «2 шт», «0,33 л»), и брать первое нельзя."""
    строки, мусор = [], []
    for сырое in текст.splitlines():
        s = сырое.strip().strip("•*-–—|\t ")
        if not s or s.lower().startswith(("итого", "всего", "цена", "назва")):
            continue
        m = СТРОКА_ЦЕНЫ.match(s)
        if not m:
            мусор.append(s)
            continue
        имя = m.group("имя").strip(" .,–—-")
        цена = float(m.group("цена").replace(",", "."))
        if len(имя) < 3 or not 0 < цена < 100000:
            мусор.append(s)
            continue
        строки.append({"имя": имя, "цена": цена})
    return строки, мусор


def похоже_на_список(текст):
    """Список — это когда так выглядит большинство строк, а не одна.

    Порог в три строки нарочный: «Пепероні 96» — это поиск позиции, а не
    прейскурант, и уводить одиночный запрос в массовую смену цен нельзя.
    """
    строки, мусор = разобрать_список(текст)
    return len(строки) >= 3 and len(строки) >= len(мусор)


def cmd_price_list(chat, текст, who):
    if not access.можно(chat, "цены"):
        return say(chat, f"Менять цены может оператор или админ, "
                         f"а у тебя роль «{access.роль(chat) or 'без роли'}». "
                         f"Показать, что в списке, могу — менять нет.")
    строки, мусор = разобрать_список(текст)
    _печатает(chat)

    когда = _default_date()
    нашёл, спорные, нет_позиции, без_цены, скачки, совпали = [], [], [], [], [], []
    with cappi.Syrve() as s:
        товары = [p for p in s.products() if not p.get("deleted")]
        индекс = {}
        for p in товары:
            индекс.setdefault(cappi.norm_full(p["name"]), []).append(p)
        for r in строки:
            варианты = индекс.get(cappi.norm_full(r["имя"]), [])
            if not варианты:
                нет_позиции.append(r)
                continue
            if len(варианты) > 1:
                # Два товара с одним названием — какой из них имели в виду,
                # знает только человек. Молча выбрать первый значит с шансом
                # 50% поменять цену не тому.
                спорные.append({**r, "сколько": len(варианты)})
                continue
            p = варианты[0]
            цена, отдел = s.price_of(p["id"], когда.isoformat())
            строка = {**r, "pid": p["id"], "dep": отдел, "было": цена,
                      "название": p["name"], "код": p.get("num"),
                      "price": r["цена"]}
            if отдел is None:
                без_цены.append(строка)
            elif цена is not None and abs(цена - r["цена"]) < 0.005:
                совпали.append(строка)
            elif (цена and abs(r["цена"] - цена) / max(цена, 1) * 100
                  > MAX_CHANGE_PCT):
                скачки.append(строка)
            else:
                нашёл.append(строка)

    if not нашёл and not скачки:
        причины = ", ".join(filter(None, [
            f"{len(совпали)} уже с такой ценой" if совпали else "",
            f"{len(нет_позиции)} не нашёл" if нет_позиции else "",
            f"{len(спорные)} с одинаковыми названиями" if спорные else "",
            f"{len(без_цены)} без действующей цены" if без_цены else ""]))
        return say(chat, f"Менять нечего: {причины}." if причины else
                   "Менять нечего — в списке нет ни одной цены, "
                   "отличной от текущей.")

    tok = f"L{int(time.time())}{chat % 1000}"
    with _lock:
        _confirm[tok] = {"создан": time.time(), "строки": нашёл, "скачки": скачки,
                         "date": когда.isoformat(), "chat": chat, "user": who}

    текст_ = [f"<b>Прейскурант: {len(нашёл)} позиций</b>", ""]
    for r in нашёл[:20]:
        текст_.append(f"• {r['название']} — <b>{fmt(r['было'])} → "
                      f"{fmt(r['цена'])} ₴</b>")
    if len(нашёл) > 20:
        текст_.append(f"<i>…и ещё {len(нашёл) - 20}</i>")

    def хвост(заголовок, список, как=lambda r: r["имя"]):
        if список:
            текст_.append("")
            текст_.append(f"<i>{заголовок}:</i> " +
                          ", ".join(как(r) for r in список[:8]) +
                          (f" <i>и ещё {len(список) - 8}</i>"
                           if len(список) > 8 else ""))

    хвост("Уже с такой ценой", совпали)
    хвост("Не нашёл в номенклатуре", нет_позиции)
    хвост("Несколько товаров с таким названием", спорные)
    хвост("Нет действующей цены", без_цены)
    if скачки:
        текст_ += ["", f"⚠️ <b>Не беру — скачок больше {MAX_CHANGE_PCT}%:</b>"]
        текст_ += [f"• {r['название']}: {fmt(r['было'])} → {fmt(r['цена'])} ₴"
                   for r in скачки[:8]]
        текст_.append("<i>Порог против опечатки. Если цены верные — "
                      "жми «взять и скачки» внизу.</i>")

    сегодня = когда == date.today()
    текст_ += ["", ("Проведу <b>сейчас</b>, посреди дня — задену открытые смены."
                    if сегодня else
                    f"Проведу ночью на {когда:%d.%m}, около 3:00.")]
    другая = date.today() + timedelta(days=1) if сегодня else date.today()
    кнопки = [[{"text": f"✅ Провести {len(нашёл)}", "callback_data": f"gl:{tok}"},
               {"text": "✖️ Отмена", "callback_data": f"no:{tok}"}]]
    if скачки:
        кнопки.append([{"text": f"⚠️ Взять и скачки ({len(скачки)})",
                        "callback_data": f"gj:{tok}"}])
    if нашёл:
        кнопки.append([{"text": ("⚡️ Поменять сейчас" if not сегодня
                                 else f"🌙 Лучше ночью, на {другая:%d.%m}"),
                        "callback_data": f"ld:{tok}"}])
    say(chat, "\n".join(текст_), inline=кнопки)


def провести_список(chat, c, who):
    строки, когда = c["строки"], c["date"]
    if not строки:
        return say(chat, "Список пуст.")
    try:
        with cappi.Syrve() as s:
            doc = s.set_prices(строки, когда)
    except cappi.PriceOrderExists as e:
        имена = ", ".join(r["название"] for r, _ in e.позиции[:5]) or "позиции"
        return say(chat,
                   f"⚠️ Не провёл <b>ничего</b>: на "
                   f"{date.fromisoformat(e.date):%d.%m} уже есть приказ "
                   f"<b>№{e.number}</b> — там {имена}"
                   f"{' и другие' if len(e.позиции) > 5 else ''}.\n\n"
                   f"Второй приказ на ту же дату Syrve не примет, а провести "
                   f"половину списка хуже, чем не проводить: часть цен уедет "
                   f"на сайт, часть нет.\n\n"
                   f"Поставь список на другую дату или закрой тот приказ.")
    except Exception as e:
        return say(chat, f"❌ Не получилось: {e}")

    for r in строки:
        audit(f'{who}\t{r.get("код")}\t{r["название"]}\t{r["было"]} -> '
              f'{r["цена"]}\tс {когда}\tприказ №{doc["documentNumber"]} (списком)')
    сегодня = когда == date.today().isoformat()
    with _очередь:
        items = load_pending()
        for r in строки:
            items.append({"code": r.get("код"), "name": r["название"],
                          "price": r["цена"], "old": r["было"], "chat": chat,
                          "date": когда, "guid": r["pid"],
                          "doc": doc["documentNumber"],
                          "stage": "showcase" if сегодня else "planned",
                          "due": (datetime.now() + timedelta(
                              minutes=CHECK_AFTER_MIN if сегодня else 5)
                                  ).isoformat()})
        save_pending(items)
    say(chat, f"✅ Приказ <b>№{doc['documentNumber']}</b> проведён — "
              f"<b>{склонение(len(строки), 'позиция', 'позиции', 'позиций')}</b> с "
              f"{date.fromisoformat(когда):%d.%m}.\n\n"
              + ("<i>Цены уже в Syrve. Выгрузка идёт раз в 20 минут — "
                 "слежу и напишу, как только встанут на сайте.</i>" if сегодня else
                 "<i>Сайт и Glovo проверю сам и напишу, если где-то "
                 "не совпадёт.</i>"))


# ------------------------------------------------------- фоновая проверка
def _check_planned(it):
    """Приказ на будущее: он ещё не сработал, но Syrve уже должен знать цену
    на ту дату. Это и есть доказательство, что цена сменится.

    Спрашиваем у Syrve ТП, а не у Cloud API. Cloud отдаёт `nextPrice`
    только после выгрузки, и для приказа на завтра там честный `None` —
    из-за этого бот писал «Syrve не показывает запланированную цену» по
    совершенно исправному приказу №0093 и пугал на ровном месте.
    """
    nxt = None
    try:
        with cappi.Syrve() as s:
            nxt, _ = s.price_of(it["guid"], it["date"])
    except Exception as e:
        bugs.записать("апи", f"проверка приказа {it.get('doc')}: {e}",
                      где="_check_planned")
    ok = nxt is not None and abs(nxt - it["price"]) < 0.01
    when = it["date"]
    when_h = datetime.fromisoformat(it["date"]).strftime("%d.%m")
    if ok:
        say(it["chat"],
            f"✅ Приказ принят и стоит в очереди\n\n<b>{э(it['name'])}</b>\n"
            f"приказ №{it['doc']}, {fmt(it['old'])} → {fmt(it['price'])} ₴\n"
            f"сменится ночью, {when_h} около 3:00\n\n"
            f"<i>Проверю сайт и Glovo утром {when_h}.</i>")
    else:
        say(it["chat"],
            f"⚠️ <b>Цена на {when_h} не встала</b>\n\n<b>{э(it['name'])}</b>\n"
            f"приказ №{it['doc']} создан, но на {when_h} Syrve отдаёт "
            f"{f'{fmt(nxt)} ₴' if nxt is not None else 'пусто'}, "
            f"а должен {fmt(it['price'])} ₴.\n\n"
            f"<i>Стоит открыть приказ в Syrve и проверить, что он "
            f"проведён.</i>")
    # В любом случае смотрим цены в день, когда они должны смениться.
    return {**it, "stage": "showcase",
            "due": datetime.fromisoformat(it["date"]).replace(hour=10).isoformat()}


# Сколько ждём «сейчас»: выгрузка идёт раз в 20 минут, Glovo подтягивается
# позже. Ждать молча целый час нельзя — человек поменял цену среди дня
# именно потому, что она нужна сейчас.
БЫСТРАЯ_ПРОВЕРКА_МИН = 2
ЖДЁМ_ВЫГРУЗКУ_МИН = 75


def _проверить_снятие(it):
    """Дошло ли снятие со стопа. Возвращает элемент очереди или None."""
    try:
        ещё = [s for s in stoplist.список() if s["productId"] == it["guid"]]
    except Exception:
        return {**it, "due": (datetime.now() + timedelta(minutes=3)).isoformat()}
    if not ещё:
        say(it["chat"], f"✅ <b>{э(it['name'])}</b> снята со стопа ({э(it['точки'])}) "
                        f"— снова продаётся.")
        return None
    попытка = it.get("попытка", 0) + 1
    if попытка >= 4:
        say(it["chat"], f"⚠️ <b>{э(it['name'])}</b> всё ещё в стопе "
                        f"({э(', '.join(s['точка'] for s in ещё))}) — Syrve команду не "
                        f"применил.\n<i>Так бывает, когда касса филиала не на связи. "
                        f"Снять можно с самой кассы.</i>")
        bugs.записать("апи", f"снятие со стопа не применилось: {it['name']}", где="стоп")
        return None
    return {**it, "попытка": попытка,
            "due": (datetime.now() + timedelta(minutes=2)).isoformat()}


def _check_showcase(it):
    """Цена уже должна была смениться — сверяем сайт и Glovo.

    Для смены «прямо сейчас» проверяем часто и коротко: как только цена
    появилась — говорим. Одна проверка через полчаса отвечала на вопрос
    «доехало?» ровно один раз и почти всегда не вовремя.
    """
    site, glovo = where_shown(it.get("guid", ""), it["name"])
    p = it["price"]
    ok_site = site is not None and abs(site - p) < 0.01
    ok_glovo = glovo is not None and abs(glovo - p) < 0.01
    сейчас = it["date"] == date.today().isoformat()
    ждём = it.get("ждём_с") or datetime.now().isoformat()
    прошло = (datetime.now() - datetime.fromisoformat(ждём)).total_seconds() / 60
    # Сайт — главное: Glovo тянет с задержкой и своим расписанием, из-за
    # него можно ждать час и в итоге сказать то же самое.
    доехало = ok_site or (site is None and ok_glovo)
    if сейчас and not доехало and прошло < ЖДЁМ_ВЫГРУЗКУ_МИН:
        if not it.get("ждём_с"):
            say(it["chat"],
                f"⏳ <b>{э(it['name'])}</b> — приказ проведён, жду выгрузку.\n"
                f"<i>Она идёт раз в 20 минут. Проверяю каждые "
                f"{БЫСТРАЯ_ПРОВЕРКА_МИН} минуты и напишу, как только цена "
                f"встанет на сайте.</i>")
        return {**it, "ждём_с": ждём,
                "due": (datetime.now()
                        + timedelta(minutes=БЫСТРАЯ_ПРОВЕРКА_МИН)).isoformat()}
    if сейчас and доехало and it.get("ждём_с"):
        say(it["chat"],
            f"✅ <b>Цена на сайте</b> — через {прошло:.0f} мин после приказа\n"
            f"{it['name']}: <b>{fmt(it['old'])} → {fmt(p)} ₴</b>"
            + ("" if ok_glovo else "\n\n<i>Glovo подтянется позже, "
                                   "у него своё расписание.</i>"))
        return None
    mark = lambda ok, v: ("✅" if ok else "❌") + f" {fmt(v) if v is not None else 'нет'}"
    say(it["chat"],
        ("✅ Цена доехала везде" if ok_site and ok_glovo
         else "⚠️ Цена доехала не везде")
        + f"\n\n<b>{э(it['name'])}</b>\n"
          f"приказ №{it['doc']}, {fmt(it['old'])} → {fmt(p)} ₴\n\n"
          f"сайт:  {mark(ok_site, site)}\n"
          f"Glovo: {mark(ok_glovo, glovo)}"
        + ("" if ok_site and ok_glovo else
           "\n\n<i>Выгрузка идёт раз в 20 минут, Glovo подтягивается позже — "
           "до часа. Проверь ещё раз кнопкой «Сайт и Glovo».</i>"))
    return None


def _день_отправлен(день):
    """Пережил ли рестарт факт отправки. В памяти он терялся, и контейнер,
    перезапущенный после 22:00, слал итоги дня второй раз."""
    return _виденное("отчёт") == {день.isoformat()}


def _пометить_день(день):
    _запомнить("отчёт", [день.isoformat()])


def _send_daily(sent):
    """Итоги дня в REPORT_AT. sent помнит дату, чтобы не отправить дважды."""
    now = datetime.now()
    if now.strftime("%H:%M") < REPORT_AT or _день_отправлен(now.date()):
        return
    # Строим ДО отметки: сбой Syrve в 22:00 иначе молча убивал сводку дня —
    # день помечен отправленным, а ничего не ушло.
    try:
        данные = report.collect()
    except Exception:
        traceback.print_exc()
        return
    дошло = False
    # Каждому — его сводка: свои блоки, своя точка. Кто выключил итоги —
    # не получает. Данные собраны один раз, рисуются по-разному.
    for uid in настройки.получатели("итоги", access.подписчики_отчёта()):
        н = настройки.мои(uid)
        try:
            say(uid, report.render(данные, live=False, блоки=н["блоки"], точка=н["точка"]))
            дошло = True
        except Exception:
            traceback.print_exc()
    if _в_группу(данные):
        дошло = True
    if дошло:
        _пометить_день(now.date())
        sent["day"] = now.date()
    # Пишем сегодня и вчера. Сегодня — тот же день, что показан в итогах:
    # писать вчерашний значит отставать от собственного отчёта на сутки.
    # Вчера — потому что кассовая смена закрывается около трёх ночи, и
    # окончательные цифры дня появляются уже после вечерней рассылки.
    _залить_в_таблицу([now.date() - timedelta(days=1), now.date()])


def _залить_в_таблицу(дни):
    """Факт дня в таблицу заказчика. Молча, но не бесследно.

    Заливка идёт после рассылки и её не держит: таблица — удобство, а
    итоги дня — обязанность. Если книга не ответит, люди всё равно уже
    получили отчёт, а про сбой узнаем из журнала.
    """
    if not таблица.настроена():
        return
    try:
        о = таблица.залить(list(дни))
        # Строки нет — значит день не из того месяца, на который заведён
        # лист. Это не поломка, но и не «записали»: говорим как есть.
        if о.get("ненайдены"):
            bugs.записать("апи", f"в таблице нет строк: {', '.join(о['ненайдены'][:5])}",
                          где="заливка факта")
    except Exception as e:
        дата = ", ".join(f"{д:%d.%m}" for д in дни)
        bugs.записать("апи", f"заливка факта за {дата}: {str(e)[:120]}",
                      где="заливка факта")


def _сказать_смене(текст, где):
    """Строку — в чат администраторов. Сначала Джамшутом, потом сами.

    Джамшут в том чате уже живёт, и второго бота туда добавлять не стали.
    Если ручка не настроена — шлём сами, но тогда Core должен быть
    участником чата.

    Через `/say` уходят только цифры и факты. Всё, что говорит от первого
    лица — представление, объявление, ответ человеку, — в чате прочитается
    как слова Джамшута: так 14.09.2026 он назвал себя Джарвисом.
    """
    if jamshut.можно_писать():
        try:
            jamshut.сказать(текст)
            return True
        except Exception as e:
            bugs.записать("апи", f"Джамшут не отправил: {str(e)[:120]}", где=где)
    чат = настройки.группа_отчёта()
    if not чат:
        return False
    try:
        say(чат, текст, keys=False)
        return True
    except Exception as e:
        # Бота выкинули из чата или чат удалили — это не повод ронять
        # рассылку людям, но и молчать нельзя.
        bugs.записать("апи", f"не отправил в чат {чат}: {str(e)[:120]}", где=где)
        return False


def _в_группу(данные):
    """Итоги дня в общий чат смены — полностью, без личных настроек.

    В группе нет «своей точки» и нет выключенных блоков: там читают все,
    и урезать общий отчёт под чьи-то настройки значит отнять данные у
    остальных.
    """
    # В группу уходит только админский план. Операционный — внутренняя
    # цифра, и попасть в чат смены он не должен ни одной строкой: там его
    # прочитают как настоящую планку и будут сравнивать себя с ней.
    текст = report.render(данные, live=False, планы=("админ",))
    return _сказать_смене(текст, "итоги дня в группу")


НЕДЕЛЯ_ДЕНЬ = 0             # понедельник: к утру воскресенье уже закрыто
НЕДЕЛЯ_В = "09:00"          # киевское — у контейнера TZ=Europe/Kyiv
РАСХОДЫ_ДЕНЬ = 0            # расходы ИИ остаются в понедельник утром
РАСХОДЫ_В = "10:00"


def _неделя_к_отправке(сегодня):
    """Неделя, которая закрывается этим днём.

    В воскресенье закрывается текущая Пн–Вс — её и шлём. В любой другой
    день уже закрылась предыдущая, и брать надо её. Ошибка здесь не
    падает, а молча отдаёт не ту неделю: в понедельник хватает
    `неделя.прошлая()`, а в воскресенье она отдала бы неделю позапрошлую.
    День отправки — одна константа, и её уже дважды переносили, поэтому
    правило оставлено общим на все семь дней и покрыто тестом.
    """
    if сегодня.weekday() == 6:
        return неделя.границы(сегодня)
    return неделя.границы(сегодня - timedelta(days=сегодня.weekday() + 1))


def _send_weekly():
    """Итоги недели — в понедельник в 9:00, когда воскресенье уже закрыто.

    До 16.11.2026 отчёт уходил в воскресенье в 23:00 и был заведомо
    неполным: заказы после одиннадцати и закрытие кассовой смены около
    трёх ночи в него не попадали, а воскресенье даёт шестую часть недели.
    Процент плана выходил занижен, и к утру числа «сами» подрастали. В
    понедельник в девять неделя посчитана целиком — и ложится прямо перед
    карточкой нового плана, которую ритуал показывает в то же время.

    Отметка о том, что неделя отправлена, лежит на диске: контейнер,
    перезапущенный позже в тот же день, иначе разослал бы её второй раз —
    ровно то, что уже случалось с итогами дня.
    """
    now = datetime.now()
    if now.weekday() != НЕДЕЛЯ_ДЕНЬ or now.strftime("%H:%M") < НЕДЕЛЯ_В:
        return
    с, по = _неделя_к_отправке(now.date())
    метка = с.isoformat()
    if _виденное("неделя") == {метка}:
        return
    try:
        текст = неделя.нарисовать(неделя.собрать(с, по))
    except Exception:
        traceback.print_exc()
        return
    # Оговорка на случай, если день отправки вернут внутрь недели: пока
    # НЕДЕЛЯ_ДЕНЬ = понедельник, это условие не срабатывает никогда.
    # Оставлено нарочно — чтобы перенос дня не вернул тихо неполные
    # цифры без предупреждения, как было до 16.11.2026.
    if по == now.date():
        текст += ("\n<i>Воскресенье ещё не закрыто: заказы после 23:00 и "
                  "закрытие смены в эти цифры не вошли.</i>")
    дошло = False
    for uid in настройки.получатели("неделя", access.подписчики_отчёта()):
        try:
            say(uid, текст)
            дошло = True
        except Exception:
            traceback.print_exc()
    if дошло:
        _запомнить("неделя", [метка])


РИТУАЛ_СЧЁТ = "09:00"       # пересчёт админского плана и карточка на утверждение
РИТУАЛ_НАПОМНИТЬ = "09:40"  # молчит — напоминаем один раз
РИТУАЛ_ОТПРАВИТЬ = "09:50"  # молчит и дальше — отправляем сами
_ритуал = {}                # день → что посчитали и чем кончилось


def _ритуал_день(now):
    """Когда сводка уходит: по понедельникам и первого числа.

    Первое число добавлено нарочно: месяц закрылся, и ждать до понедельника
    значит обсуждать его через неделю, когда уже ничего не поправить.
    """
    return now.weekday() == 0 or now.day == 1


def _кому_на_утверждение():
    return [uid for uid in access.все() if access.можно(int(uid), "ввод")]


def _ритуал_текст(сегодня):
    """Сводка для чата смены: прошлая неделя фактом, текущая планом."""
    return неделя.сводка_для_смены(сегодня)


def _send_ritual():
    """Понедельничный ритуал: пересчёт → утверждение → отправка.

    Человеку даётся пятьдесят минут и одно напоминание. Дальше бот делает
    сам: сводка в чат смены нужна в начале недели, а не тогда, когда до неё
    дошли руки. Молчание — не запрет, но и не согласие: что ушло без
    ответа, видно в журнале.
    """
    now = datetime.now()
    if not _ритуал_день(now):
        return
    метка = now.date().isoformat()
    час = now.strftime("%H:%M")
    сост = _ритуал.get(метка)
    if сост is None and _виденное("ритуал") == {метка}:
        return                                  # уже отработали, перезапуск

    if сост is None and час >= РИТУАЛ_СЧЁТ:
        try:
            п = планировщик.пересчёт(now.date(), "админ")
            текст = _ритуал_текст(now.date())
        except Exception as e:
            bugs.записать("апи", f"ритуал не собрался: {str(e)[:120]}", где="ритуал")
            return
        _ритуал[метка] = {"п": п, "текст": текст, "спрошено": now, "решено": None}
        строки = ["🗓 <b>Понедельничная сводка</b>", ""]
        if п.get("нет_плана"):
            строки.append("Пересчитывать нечего — админского плана на месяц нет.")
        elif п["добавка"]:
            строки += [f"Неделя {п['с']:%d.%m}–{п['по']:%d.%m}",
                       f"План был · {report.money(п['исходный'])} ₴",
                       f"Недобор месяца · {report.money(п['недобор'])} ₴",
                       f"<b>Предлагаю · {report.money(п['новый'])} ₴</b> "
                       f"(+{report.money(п['добавка'])})"]
            if п["урезано"]:
                строки.append(f"<i>Уперлось в потолок {report.money(п['потолок'])} ₴ — "
                              f"больше чем на 15% неделю не поднимаю.</i>")
        else:
            строки.append(f"Пересчёт не нужен: недобора нет, неделя остаётся "
                          f"{report.money(п['исходный'])} ₴.")
        # Прогноз месяца — отдельным блоком и в своём try: если Syrve не
        # ответит, сводка о пересчёте всё равно должна уйти. Молчать тоже
        # нельзя — пустое место читается как «всё в порядке».
        try:
            строки += [""] + прогноз.блок(now.date())
        except Exception as e:
            bugs.записать("апи", f"прогноз месяца не собрался: {str(e)[:120]}",
                          где="ритуал")
            строки += ["", "📈 <b>Прогноз месяца</b>",
                       "Не посчитал: сервис не ответил. Это сбой источника, "
                       "а не ноль."]
        строки += ["", "<i>В 9:50 отправлю в чат смены. Ответа нет — отправлю "
                       "как предложил.</i>"]
        for uid in _кому_на_утверждение():
            try:
                say(int(uid), "\n".join(строки), inline=[[
                    {"text": "✅ Согласен", "callback_data": "рд:да"},
                    {"text": "✖️ Без пересчёта", "callback_data": "рд:нет"}]])
            except Exception:
                traceback.print_exc()
        return

    if not сост or сост.get("ушло"):
        return

    if сост["решено"] is None and РИТУАЛ_НАПОМНИТЬ <= час < РИТУАЛ_ОТПРАВИТЬ \
            and not сост.get("напомнили"):
        сост["напомнили"] = True
        for uid in _кому_на_утверждение():
            try:
                say(int(uid), "⏰ Через десять минут отправлю недельную сводку "
                              "в чат смены. Если пересчёт не нужен — скажи сейчас.")
            except Exception:
                pass
        return

    if час >= РИТУАЛ_ОТПРАВИТЬ:
        _ритуал_отправить(метка, сост, сам=сост["решено"] is None)


def _ритуал_отправить(метка, сост, сам=False):
    п = сост.get("п") or {}
    if сост.get("решено") != "нет" and not п.get("нет_плана") and п.get("добавка"):
        try:
            планировщик.применить_пересчёт(date.fromisoformat(метка), п["новый"], "админ")
        except Exception as e:
            bugs.записать("апи", f"пересчёт не применился: {str(e)[:120]}", где="ритуал")
    текст = сост["текст"]
    ушло = False
    if jamshut.можно_писать():
        try:
            jamshut.сказать(текст)
            ушло = True
        except Exception as e:
            bugs.записать("апи", f"Джамшут не отправил сводку недели: {str(e)[:120]}",
                          где="ритуал")
    if not ушло:
        чат = настройки.группа_отчёта()
        if чат:
            try:
                say(чат, текст, keys=False)
                ушло = True
            except Exception as e:
                bugs.записать("апи", f"сводка недели в чат {чат}: {str(e)[:120]}",
                              где="ритуал")
    сост["ушло"] = ушло
    if ушло:
        _запомнить("ритуал", [метка])
        for uid in _кому_на_утверждение():
            try:
                say(int(uid), "📤 Сводка недели ушла в чат смены"
                              + (" — ответа не было, отправил как предложил."
                                 if сам else "."))
            except Exception:
                pass


def _строка_расходов(дней, заголовок):
    """Короткая сводка по ИИ: сколько потратили и кто именно."""
    р = мозг.расходы(дней)
    if not р["вызовов"]:
        return None
    по_ботам = " · ".join(f"{б} ${я['доллары']:.2f}"
                          for б, я in sorted(р["боты"].items(),
                                             key=lambda x: -x[1]["доллары"]))
    в_месяц = р["доллары"] / max(дней, 1) * 30
    строки = [f"💸 <b>ИИ · {заголовок}</b>",
              f"<b>${р['доллары']:.2f}</b> · "
              f"{склонение(р['вызовов'], 'вызов', 'вызова', 'вызовов')}",
              по_ботам,
              f"<i>темп ${в_месяц:.2f} в месяц</i>"]
    if р["без_цены"]:
        строки.append(f"<i>⚠️ цена не задана: {', '.join(р['без_цены'])}</i>")
    return "\n".join(строки)


def _send_ai_daily(sent):
    """Расходы на ИИ вечером, вместе с итогами дня."""
    now = datetime.now()
    if now.strftime("%H:%M") < REPORT_AT or _виденное("ии_день") == {now.date().isoformat()}:
        return
    текст = _строка_расходов(1, "за сегодня")
    if текст is None:
        # Ни одного вызова — молчим. Сообщение «потрачено ноль» каждый
        # вечер быстро перестают читать, а вместе с ним и остальные.
        _запомнить("ии_день", [now.date().isoformat()])
        return
    дошло = False
    for uid in настройки.получатели("расходы", access.подписчики_отчёта()):
        try:
            say(uid, текст)
            дошло = True
        except Exception:
            traceback.print_exc()
    if дошло:
        _запомнить("ии_день", [now.date().isoformat()])


def _send_ai_weekly():
    """Расходы за неделю — в понедельник утром.

    Свой день и своё время: итоги недели уехали в воскресенье в 23:00, а
    расходы к смене не относятся и ночью никому не нужны. Пока обе
    рассылки делили НЕДЕЛЯ_В, перенос итогов тащил бы за собой и расходы.
    """
    now = datetime.now()
    if now.weekday() != РАСХОДЫ_ДЕНЬ or now.strftime("%H:%M") < РАСХОДЫ_В:
        return
    метка = now.date().isoformat()
    if _виденное("ии_неделя") == {метка}:
        return
    текст = _строка_расходов(7, "за неделю")
    if текст is None:
        _запомнить("ии_неделя", [метка])
        return
    дошло = False
    for uid in настройки.получатели("расходы", access.подписчики_отчёта()):
        try:
            say(uid, текст)
            дошло = True
        except Exception:
            traceback.print_exc()
    if дошло:
        _запомнить("ии_неделя", [метка])


def _зона_изменилась(e):
    """Событие о зоне — сообщаем сразу, не дожидаясь отчёта.

    Пишем словами, а не полями: «зоны: 17, 18, 19» и «без филиала» — это
    дамп ответа API, а читает его человек в час пик. Номера зон
    разворачиваем в названия, пустые поля просто не показываем.
    """
    закрытие = e.get("event") == "zone.close"
    зоны = e.get("zone_ids") or []

    # Названия вместо номеров; повторы убираем — «Фіолетова, Рожева,
    # Фіолетова» получается, когда под одним именем несколько зон.
    район = (e.get("district")
             or next(((jamshut.зона_имя(z) or {}).get("district") for z in зоны
                      if (jamshut.зона_имя(z) or {}).get("district")), None)
             or "")

    # «Фіолетова зона Котовського» при шапке «Закрыт Котовського» — район
    # написан дважды. Оставляем только то, чем зоны отличаются: цвет.
    имена = []
    for z in зоны:
        имя = ((jamshut.зона_имя(z) or {}).get("name") or f"зона {z}")
        for лишнее in (" зона", район, район.capitalize(), район.title()):
            if лишнее:
                имя = имя.replace(лишнее, "")
        имя = " ".join(имя.split()) or f"зона {z}"
        if имя not in имена:
            имена.append(имя)

    минут = e.get("duration_min")
    шапка = ("🚧 <b>Закрыт" if закрытие else "✅ <b>Открыт")
    шапка += f" {район.capitalize()}</b>" if район else "</b>"
    if закрытие and минут:
        шапка += f" — на {минут} мин"

    строки = [шапка]
    if имена:
        строки.append(", ".join(имена))

    авто = e.get("auto") or e.get("source") == "bot"
    кто = "по таймеру" if авто else (e.get("actor") or "—")
    if закрытие:
        хвост = ""
        try:
            до = datetime.fromisoformat(e["at"]) + timedelta(minutes=int(минут or 0))
            хвост = f" · до {до:%H:%M}"
        except Exception:
            pass
        строки.append(f"Закрыл: {кто}{хвост}")
    else:
        было = f"Простоял {минут} мин · " if минут else ""
        строки.append(f"{было}открыл: {кто}")

    ctx = e.get("context") or {}
    if ctx:
        штат = ctx.get("staff") or {}
        строки.append("")
        части = []
        if ctx.get("kitchen") is not None:
            части.append(f"кухня {ctx['kitchen']}")
        if ctx.get("onway") is not None:
            части.append(f"в пути {ctx['onway']}")
        строки.append(f"Заказов в работе {ctx.get('in_work', '?')}"
                      + (f" — {', '.join(части)}" if части else ""))
        if штат:
            смена = []
            if штат.get("cooks") is not None:
                смена.append(f"{штат['cooks']} поваров")
            занято, всего = штат.get("couriers_busy"), штат.get("couriers")
            if всего is not None:
                смена.append(f"{занято} из {всего} курьеров" if занято is not None
                             else f"{всего} курьеров")
            if штат.get("admins") is not None:
                смена.append(f"{штат['admins']} админа")
            if смена:
                строки.append("Смена: " + ", ".join(смена))
    else:
        # Пустой контекст — это «Syrve не ответил», а не «всё спокойно».
        строки += ["", "<i>обстановка неизвестна — Syrve не ответил</i>"]

    for uid in настройки.получатели("зоны", access.подписчики_отчёта()):
        try:
            say(uid, "\n".join(строки))
        except Exception as e:
            bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")


ВИТРИНА_САЙТА = os.path.join(STATE_DIR, "витрина_сайта.json")   # слепок меню
ВОПРОСЫ_САЙТА = os.path.join(STATE_DIR, "сайт_вопросы.json")     # что спросили и что ответили
НАПОМНИТЬ_ЧЕРЕЗ = 45 * 60      # если никто не ответил — один раз переспросить
ПОМНИМ_ВОПРОСЫ = 3 * 86400


def _вопросы_сайта():
    try:
        return json.load(open(ВОПРОСЫ_САЙТА))
    except Exception:
        return {}


def _записать_вопросы(d):
    порог = (datetime.now() - timedelta(seconds=ПОМНИМ_ВОПРОСЫ)).isoformat()
    d = {k: v for k, v in d.items() if v.get("когда", "") >= порог}
    cappi.записать_json(ВОПРОСЫ_САЙТА, d)


def _виденное(раздел):
    try:
        return set(json.load(open(ALERTS)).get(раздел, []))
    except Exception:
        return set()


def _записать_json(путь, данные):
    """Пишем через временный файл и переименование.

    Обычный open('w') при обрыве (деплой, OOM) оставляет обрезанный файл;
    читатели глотают ошибку и считают состояние пустым — а это значит
    повторную рассылку всех сегодняшних алертов и потерю очереди проверок.
    """
    # Одна реализация на весь проект — в cappi: там же замок на путь.
    cappi.записать_json(путь, данные)


def _запомнить(раздел, ключи):
    try:
        d = json.load(open(ALERTS))
    except Exception:
        d = {}
    # Держим только сегодняшнее: вчерашние ключи ни с чем не сравниваются,
    # а файл иначе растёт без конца.
    d[раздел] = sorted(ключи)
    _записать_json(ALERTS, d)


МАРКЕТОЛОГ_ПО_УМОЛЧАНИЮ = 770891676     # пока не задан /people маркетолог_id


def _маркетолог():
    """Кому уходит запрос по тайному гостю. Задаётся `/people маркетолог_id`,
    как и шеф: личный id в коде — это человек, которого нельзя сменить без
    выкатки."""
    return _номер(str(kpi.люди().get("маркетолог_id") or "")) or МАРКЕТОЛОГ_ПО_УМОЛЧАНИЮ
ШЕФ = None                 # telegram-id шефа; ставится командой /people


def _просить_корректировки(последний):
    """2-го числа — запрос шефу: кто стоял на кухне не своей ролью.

    В явках роль записана та, под которой человек отметился. Если
    администратор отстоял смену на кухне, часы уйдут не туда, и процент
    разделится неправильно. Знает об этом только шеф.
    """
    if time.time() - последний[0] < 3600:
        return
    последний[0] = time.time()
    if date.today().day != kpi.ЗАПРОС_КОРРЕКТИРОВОК_ДЕНЬ:
        return
    месяц, конец = kpi.прошлый_месяц()
    if kpi.состояние_запроса("правки:" + месяц).get("отправлен"):
        return
    имя_месяца = МЕСЯЦЫ[конец.month - 1]
    шеф = kpi.люди().get("шеф_id")
    if not шеф:
        # Молчать в этом месте — худшее, что можно сделать: проценты
        # разделятся по неисправленным часам, и никто не узнает, что запрос
        # вообще не уходил. Поэтому говорим администраторам.
        for admin in (int(u) for u, v in access.все().items()
                      if v.get("роль") == "админ"):
            try:
                say(admin, f"⚠️ <b>Некому отправить запрос правок за "
                           f"{имя_месяца}</b>\n"
                           f"Шеф не привязан к боту, поэтому часы кухни "
                           f"останутся такими, как в явках — со всеми "
                           f"ошибками ролей.\n\n"
                           f"Привязать: <code>/people шеф_id 123456789</code>\n"
                           f"<i>id шефа — пусть напишет боту, бот покажет его "
                           f"в ответе.</i>")
            except Exception:
                pass
        kpi.состояние_запроса("правки:" + месяц,
                              {"отправлен": date.today().isoformat(),
                               "некому": True})
        return
    try:
        say(int(шеф),
            f"🍳 <b>Часы кухни за {имя_месяца}</b>\n\n"
            f"Процент делится по отработанным часам. Если кто-то стоял на "
            f"кухне, а в явке записан другой ролью — поправь:\n\n"
            f"<code>/fix Фамилия +12</code>\n"
            f"<i>плюс часы, которые надо добавить</i>\n\n"
            f"Посмотреть, как сейчас делится: кнопка «💵 Процент кухни».\n"
            f"Если всё верно — ничего делать не надо.")
        kpi.состояние_запроса("правки:" + месяц,
                              {"отправлен": date.today().isoformat()})
    except Exception:
        traceback.print_exc()


def _подчистить_журналы(когда):
    """Раз в сутки убираем из журнала сбоев старьё.

    Функция чистки была написана и не вызывалась ниоткуда: файл рос
    вечно, а вместе с ним — время открытия экрана сбоев.
    """
    if time.time() - когда[0] < 86400:
        return
    когда[0] = time.time()
    try:
        осталось = bugs.подчистить()
        print(f"журнал сбоев подчищен: {осталось} записей")
    except Exception as e:
        print(f"не смог подчистить журнал сбоев: {e}")


def _просить_тайники(последний):
    """3-го числа — запрос маркетологу, 5-го и дальше — напоминание.

    Проверяем раз в час, а не раз в минуту: событие суточное, и частить
    незачем. Само письмо уходит один раз в день — в состоянии записана
    дата последней отправки.
    """
    if time.time() - последний[0] < 3600:
        return
    последний[0] = time.time()
    try:
        действие, месяц, с = kpi.нужен_запрос()
    except Exception:
        return
    if not действие:
        return

    имя_месяца = МЕСЯЦЫ[int(месяц[5:]) - 1]
    просьба = (f"Сколько тайных гостей было и сколько прошло за "
               f"<b>{имя_месяца}</b>?\n\n"
               f"Жми кнопку ниже — там точка и две цифры, ничего писать "
               f"не нужно.\n"
               f"<i>Или ответь сообщением: <code>Лазарева 5/4</code> — "
               f"из пяти прошли четыре.</i>")
    кнопка = [[{"text": f"🕵️ Внести за {имя_месяца.lower()}",
                "callback_data": f"тм:{месяц}"}]]

    if действие == "запрос":
        try:
            say(_маркетолог(), f"🕵️ <b>Тайный гость за {имя_месяца}</b>\n\n"
                            f"{просьба}\n\nСрок — до {kpi.ДЕДЛАЙН_ДЕНЬ}-го числа.",
                inline=кнопка)
        except Exception:
            traceback.print_exc()
        kpi.состояние_запроса(месяц, {"отправлен": date.today().isoformat(),
                                      "последний": date.today().isoformat(),
                                      "напоминаний": 0})
        return

    # Дедлайн прошёл. Пишем обоим: маркетологу — что просрочено, владельцу —
    # что данных нет и KPI посчитать нельзя.
    н = с.get("напоминаний", 0) + 1
    try:
        say(_маркетолог(), f"⚠️ <b>Просрочено: тайный гость за {имя_месяца}</b>\n"
                        f"Срок был до {kpi.ДЕДЛАЙН_ДЕНЬ}-го.\n\n{просьба}",
            inline=кнопка)
    except Exception as e:
        bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")
    for admin in (int(u) for u, v in access.все().items() if v.get("роль") == "админ"):
        try:
            say(admin, f"⚠️ <b>Нет данных по тайному гостю за {имя_месяца}</b>\n"
                       f"Запрошено {с.get('отправлен')}, "
                       f"напоминание {н}-е.\n"
                       f"<i>Без них KPI за {имя_месяца} посчитать нельзя.</i>")
        except Exception:
            pass
    kpi.состояние_запроса(месяц, {**с, "последний": date.today().isoformat(),
                                  "напоминаний": н})


ЗДОРОВЬЕ_В = 9      # час, когда сторож сам проверяет источники


def _watch_здоровье(последний):
    """Раз в сутки — те же проверки, что за кнопкой «🔌 проверка связи».

    Кнопку жмут, когда уже что-то не так. Loopa отдавала 401 с 16.09.2026,
    и узнали об этом из строки «негатив — нет данных» в KPI через жалобу
    человека. Говорим только о переменах: источник упал — одно сообщение,
    поднялся — одно. Список состояний живёт в alerts_seen, поэтому
    перезапуск не заставит рассказывать всё заново.
    """
    сейчас = datetime.now()
    if сейчас.hour != ЗДОРОВЬЕ_В or последний[0] == сейчас.date().isoformat():
        return
    последний[0] = сейчас.date().isoformat()
    import subprocess
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "healthcheck.py")],
                           capture_output=True, text=True, timeout=90)
    except Exception as e:
        bugs.записать("апи", f"проверка источников не прошла: {e}", где="сторож")
        return
    состояние = {}
    for строка in (r.stdout or "").splitlines():
        s = строка.strip()
        if s[:1] in ("✅", "❌"):
            имя = s[1:].strip().split("  ")[0].strip()
            состояние[имя] = s[:1]
    if not состояние:
        return
    было = {x.split("=", 1)[0]: x.split("=", 1)[1]
            for x in _виденное("источники") if "=" in x}
    упали = [и for и, з in состояние.items() if з == "❌" and было.get(и) != "❌"]
    ожили = [и for и, з in состояние.items() if з == "✅" and было.get(и) == "❌"]
    _запомнить("источники", [f"{и}={з}" for и, з in состояние.items()])
    if not упали and not ожили:
        return
    строки = ["🩺 <b>Источники данных</b>"]
    for и in упали:
        деталь = next((l.strip()[1:].strip() for l in r.stdout.splitlines()
                       if l.strip().startswith("❌") and и in l), и)
        строки.append(f"❌ {э(деталь[:160])}")
    for и in ожили:
        строки.append(f"✅ {э(и)} — снова отвечает")
    if упали:
        строки.append("\n<i>Пока источник лежит, его блок в итогах и KPI "
                      "будет с прочерком, а не с нулём.</i>")
    for uid in настройки.получатели("источники", access.подписчики_отчёта()):
        try:
            say(uid, "\n".join(строки))
        except Exception as e:
            bugs.записать("апи", f"не доставил про источники {uid}: {e}", где="сторож")


САЙТ_КАЖДЫЕ = 30 * 60
МИНИМУМ_ПОЗИЦИЙ = 150      # меньше — это сбой выгрузки, а не пропажа блюд


def _watch_сайт(последний):
    """Что пропало с витрины сайта — и точно ли так задумано.

    Сайт живёт своей жизнью: стоп-лист его не прячет (22 позиции из 28 в
    стопе 24.09.2026 на сайте висели), а «Бао бургери» с сайта исчезли,
    хотя в стопе стояли только на одном филиале. Значит, единственный
    честный способ узнать, что гость перестал видеть позицию, — сравнить
    само меню сайта со вчерашним.

    Спрашиваем, а не сообщаем: выключить позицию может быть решением
    кухни, а может быть случайностью, и отличить их отсюда нельзя.
    """
    if time.time() - последний[0] < САЙТ_КАЖДЫЕ:
        return
    последний[0] = time.time()
    try:
        сейчас = cappi.site_prices()
    except Exception as e:
        bugs.записать("апи", f"меню сайта не прочиталось: {str(e)[:120]}", где="сторож")
        return
    if len(сейчас) < МИНИМУМ_ПОЗИЦИЙ:
        # Половина меню за раз не пропадает. Это оборванная выгрузка.
        bugs.записать("апи", f"сайт отдал {len(сейчас)} позиций — не верю, пропускаю",
                      где="сторож")
        return
    try:
        было = json.load(open(ВИТРИНА_САЙТА)).get("позиции", {})
    except Exception:
        было = {}
    стало = {g: {"имя": v.get("name", ""), "цена": v.get("price") or 0,
                 "раздел": v.get("category", "")} for g, v in сейчас.items()}
    cappi.записать_json(ВИТРИНА_САЙТА, {"позиции": стало,
                                        "когда": datetime.now().isoformat()})
    if not было:
        return                      # первый запуск: всё меню — не новость
    пропали = [(g, v) for g, v in было.items() if g not in стало]
    вернулись = [(g, v) for g, v in стало.items() if g not in было]
    вопросы = _вопросы_сайта()
    for g, _ in вернулись:
        if g[:8] in вопросы:
            вопросы[g[:8]]["ответ"] = "вернулась сама"
    новые = [(g, v) for g, v in пропали if g[:8] not in вопросы]
    if новые:
        пакет = datetime.now().strftime("%m%d%H%M")
        for g, v in новые:
            вопросы[g[:8]] = {"guid": g, "имя": v.get("имя", ""), "цена": v.get("цена", 0),
                              "раздел": v.get("раздел", ""), "пакет": пакет,
                              "когда": datetime.now().isoformat(),
                              "ответ": None, "напомнил": False}
        _записать_вопросы(вопросы)
        _спросить_про_сайт([g for g, _ in новые], пакет, повтор=False)
    else:
        _записать_вопросы(вопросы)
    if вернулись:
        строки = [f"🌐 <b>Вернулось на сайт: {len(вернулись)}</b>"]
        строки += [f"    {э(v['имя'][:40])}" for _, v in вернулись[:8]]
        for uid in настройки.получатели("сайт", access.подписчики_отчёта()):
            try:
                say(uid, "\n".join(строки))
            except Exception as e:
                bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")
    _переспросить_про_сайт()


def _спросить_про_сайт(гиды, пакет, повтор):
    """Вопрос людям: это решение или случайность."""
    вопросы = _вопросы_сайта()
    позиции = [вопросы[g[:8]] for g in гиды if g[:8] in вопросы]
    if not позиции:
        return
    деньги = sum(п.get("цена") or 0 for п in позиции)
    строки = [("🔁 <b>Никто не ответил — переспрашиваю</b>\n" if повтор else "")
              + f"🌐 <b>С сайта пропало: {len(позиции)}</b>",
              "<i>Гость больше не видит эти позиции.</i>", ""]
    for п in позиции[:10]:
        строки.append(f"    {э(п['имя'][:40])}"
                      + (f" — {report.money(п['цена'])} ₴" if п.get("цена") else "")
                      + (f"  <i>{э(п['раздел'])}</i>" if п.get("раздел") else ""))
    строки += ["", "<b>Точно так и надо?</b>"]
    кнопки = [[{"text": f"↩️ Вернуть: {п['имя'][:28]}",
                "callback_data": f"вс:{п['guid'][:8]}"}] for п in позиции[:6]]
    кнопки.append([{"text": "✅ Так и надо", "callback_data": f"сг:{пакет}"}])
    for uid in настройки.получатели("сайт", access.подписчики_отчёта()):
        try:
            say(uid, "\n".join(строки), inline=кнопки)
        except Exception as e:
            bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")


def _переспросить_про_сайт():
    """Молчание — не ответ. Через сорок пять минут спрашиваем ещё раз, один."""
    вопросы = _вопросы_сайта()
    порог = (datetime.now() - timedelta(seconds=НАПОМНИТЬ_ЧЕРЕЗ)).isoformat()
    ждут = [п for п in вопросы.values()
            if not п.get("ответ") and not п.get("напомнил") and п.get("когда", "") < порог]
    if not ждут:
        return
    for п in ждут:
        п["напомнил"] = True
    _записать_вопросы(вопросы)
    по_пакетам = {}
    for п in ждут:
        по_пакетам.setdefault(п.get("пакет", "—"), []).append(п["guid"])
    for пакет, гиды in по_пакетам.items():
        _спросить_про_сайт(гиды, пакет, повтор=True)


def _watch_витрины(последний):
    """Раз в сутки сверяем цены на сайте и в Glovo с Syrve.

    Сверка была только кнопкой. Кнопку жмут, когда что-то заподозрили, —
    а цена расходится молча, и заметить это можно лишь случайно.
    Говорим только о новом: одно и то же расхождение каждый день
    превращается в шум, который перестают читать.
    """
    if time.time() - последний[0] < 86400:
        return
    последний[0] = time.time()
    try:
        плохие, _ = расхождения_витрин()
    except Exception as e:
        bugs.записать("апи", f"сверка витрин не прошла: {e}", где="сторож")
        return
    было = _виденное("площадки")
    # Про то, что уже поставлено в приказ, молчим: это не расхождение, а
    # несколько часов ожидания. Скажем завтра, если не выровняется.
    ждут = [r for r in плохие if r.get("запланировано")]
    новые = [r for r in плохие if not r.get("запланировано")
             and f"{r['код']}|{r['syrve']}|{r['сайт']}|{r['glovo']}" not in было]
    if not новые:
        return
    _запомнить("площадки", [f"{r['код']}|{r['syrve']}|{r['сайт']}|{r['glovo']}"
                           for r in плохие])
    хвост_план = (f"\n\n<i>Ещё {len(ждут)} выровняются ночью — там приказ "
                  f"уже стоит.</i>" if ждут else "")
    текст = ("💸 <b>Цена для гостя не совпадает с Syrve</b>\n"
             "<i>Гость платит то, что видит на сайте или в Glovo.</i>\n\n"
             + "\n".join(_строка_расхождения(r) for r in новые[:10]))
    if len(новые) > 10:
        текст += f"\n\n<i>…и ещё {len(новые) - 10}</i>"
    текст += хвост_план
    for кому in настройки.получатели("цены", access.подписчики_отчёта()):
        try:
            say(кому, текст)
        except Exception as e:
            bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")


def _watch_losses(последний):
    """Списания блюд и правки явок — то, что происходит тихо.

    Обе вещи законны по отдельности и обе стоят денег. Списание видно
    только в отчёте назавтра, правка явки — вообще нигде. Раз в десять
    минут сверяемся с тем, о чём уже сообщали, и говорим только о новом.
    """
    if time.time() - последний[0] < 600:
        return
    последний[0] = time.time()
    сегодня = date.today()
    try:
        with cappi.Syrve() as s:
            списания = report.deletions(s, сегодня)
            явки = report.attendance(s, сегодня)
    except Exception:
        return

    было = _виденное(f"списания:{сегодня}")
    новые = [x for x in списания
             if f"{x['чек']}|{x['блюдо']}|{x['причина']}" not in было]
    if новые:
        сумма = sum(x["сумма"] for x in новые)
        строки = [f"🗑 <b>Списано за счёт компании: {len(новые)}</b>"
                  + (f" на {report.money(сумма)} ₴" if сумма else "")]
        for x in новые[:12]:
            строки.append(f"    {x['блюдо'][:30]} — {report.money(x['сумма'])} ₴"
                          f"\n      чек {x['чек']} · {x['причина'][:24]} · {x['кто'][:20]}")
        for uid in настройки.получатели("списания", access.подписчики_отчёта()):
            try:
                say(uid, "\n".join(строки))
            except Exception as e:
                bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")
    _запомнить(f"списания:{сегодня}",
               [f"{x['чек']}|{x['блюдо']}|{x['причина']}" for x in списания])

    было = _виденное(f"правки:{сегодня}")
    правки = явки.get("правки") or []
    новые = [p for p in правки
             if f"{p['кто']}|{p['смена']}|{p['правил']}" not in было]
    if новые:
        строки = [f"⚠️ <b>Правки явок задним числом: {len(новые)}</b>"]
        for p in новые[:10]:
            строки.append(f"    {p['кто'][:24]} · {p['роль']} · смена {p['смена']}"
                          f"\n      правка через {p['через']:.0f} мин, {p['правил']}")
        for uid in настройки.получатели("списания", access.подписчики_отчёта()):
            try:
                say(uid, "\n".join(строки))
            except Exception as e:
                bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")
    _запомнить(f"правки:{сегодня}",
               [f"{p['кто']}|{p['смена']}|{p['правил']}" for p in правки])


def _watch_stoplist(последний):
    """Что появилось в стопе и что ушло с прошлой проверки.

    API отдаёт только «как сейчас», поэтому сравниваем со слепком: сам
    момент попадания в стоп иначе проходит незамеченным, а он и есть то,
    о чём стоит сказать сразу — позиция перестала продаваться.
    """
    if time.time() - последний[0] < 300:
        return
    последний[0] = time.time()
    try:
        изм = stoplist.изменения()
    except Exception:
        return
    if not (изм["новые"] or изм["ушли"]):
        return
    строки = []
    if изм["новые"]:
        потери = sum(п["цена"] or 0 for п in изм["новые"])
        строки.append(f"🛑 <b>В стоп ушло: {len(изм['новые'])}</b>"
                      + (f" · {report.money(потери)} ₴ по прайсу" if потери else ""))
        for п in изм["новые"]:
            строки.append(f"    {п['название'][:36]} — "
                          f"{report.money(п['цена'] or 0)} ₴  <i>{п['точка']}</i>")
    if изм["ушли"]:
        строки.append(f"✅ <b>Вернулось в продажу: {len(изм['ушли'])}</b>")
        for п in изм["ушли"]:
            строки.append(f"    {п['название'][:36]}  <i>{п['точка']}</i>")
    строки.append(f"\n<i>всего в стопе сейчас: {len(изм['всего'])}</i>")
    # Вопрос, а не сводка: в стоп ставят и по делу, и случайно — второе
    # заметно только тому, кто видит позицию целиком, а не свою смену.
    кнопки = None
    if изм["новые"]:
        строки.insert(1, "<b>Точно так и надо?</b>")
        кнопки = [[{"text": f"↩️ Вернуть: {п['название'][:26]}",
                    "callback_data": f"sr:{ссылка(п['productId'], п['terminalGroupId'])}"}]
                  for п in изм["новые"][:6]]
    for uid in настройки.получатели("стоп", access.подписчики_отчёта()):
        try:
            say(uid, "\n".join(строки), inline=кнопки)
        except Exception as e:
            bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")


def _pull_zones(последний):
    """Раз в пять минут забираем у Джамшута новые события о зонах.

    Опрос, а не только вебхук: пуш требует публичного адреса, которого у
    бота пока нет. Хранилище и отпечаток общие, поэтому если позже включим
    и вебхук, история не задвоится.
    """
    if time.time() - последний[0] < 300:
        return
    последний[0] = time.time()
    try:
        было = {e["_fp"] for e in webhook.events(date.today())}
        webhook.pull()
        for e in webhook.events(date.today()):
            if e["_fp"] not in было:
                _зона_изменилась(e)
    except Exception:
        traceback.print_exc()


МОНО_УТРО = "11:00"   # после 10:15, когда сайт отдаёт ночные предзаказы в Syrve

# Какие расхождения онлайн-оплат уходят в чат администраторов. Без
# «удалён» и «отменён»: там речь о возврате денег, его разбирают
# кол-центр с финансистом, и в чате смены это чужая работа (решение
# заказчика 18.11.2026). Остальные пять — работа самой смены: закрыли не
# тем способом, не на ту сумму, не оформили оплаченный заказ.
ОПЛАТЫ_В_ЧАТ = ("нет_денег", "нет_заказа", "другой_тип", "сумма", "перенос",
                "глово_опл", "глово_нал", "глово_дубль", "глово_чужой")

# Тревоги, у которых дорога в чат смены действительно проложена.
# Выключатель для тревоги без такой дороги ничего бы не выключал.
ЧАТНЫЕ_ТРЕВОГИ = ("оплаты",)


def _оплаты_для_чата(новые, исправленные, видел, день):
    """Строки для чата смены — или пусто, если говорить не о чем.

    Чат видит не то же, что финансист. Виды с возвратом сюда не идут
    вовсе, повторно о том же не пишем, а «исправлено» уходит только про
    то, о чём чату сообщали: иначе в чате появляется отчёт о починке
    того, чего там никогда не было.
    """
    свои = [r for r in новые
            if r["статус"] in ОПЛАТЫ_В_ЧАТ and mono.сущность(r) not in видел]
    чинёные = [к for с, к in исправленные if с in видел]
    if not свои and not чинёные:
        return []
    строки = [f"💳 <b>Онлайн-оплаты</b> · {день:%d.%m}"]
    if свои:
        строки += ["", f"❌ Не сходится: {len(свои)}"]
        строки += [mono.карточка(r, э) for r in свои]
    if чинёные:
        строки += ["", f"✅ Исправлено: {len(чинёные)}"]
        строки += чинёные
    return строки


def _оплаты_в_чат(новые, исправленные, день):
    """Те же расхождения — в чат администраторов, если это включено.

    Отметка о виденном здесь своя: личный список чат не повторяет,
    потому что в чат уходит не всё. Ставится она только после удачной
    отправки — иначе расхождение считалось бы объявленным, а в чате его
    не было бы. Промолчавший Джамшут уже записан в журнал сбоев, и людям
    в личку расхождение всё равно ушло.
    """
    if not настройки.в_чат("оплаты"):
        return
    видел = _виденное(f"моно_чат:{день}")
    строки = _оплаты_для_чата(новые, исправленные, видел, день)
    if not строки:
        return
    if not _сказать_смене("\n".join(строки), "расхождения оплат в чат"):
        return
    _запомнить(f"моно_чат:{день}",
               (видел - {с for с, _ in исправленные})
               | {mono.сущность(r) for r in новые if r["статус"] in ОПЛАТЫ_В_ЧАТ})


# ------------------------------------------------------ согласование рассылок
# Карточки и кнопки — рассылки_кнопки.py, память и итог — согласование.py.
def _мл_ждать(chat, токен):
    _await[chat] = {"what": "мл_правка", "токен": токен}


def _watch_согласование(последний):
    """Раз в минуту: погасить кнопки заменённых карточек, подвести итоги KPI."""
    if time.time() - последний[0] < 60:
        return
    последний[0] = time.time()
    for к in согласование.все().values():
        if к.get("погасить"):
            рассылки_кнопки.погасить(к, tg, э)
    for к in согласование.пора_считать():
        # Syrve не ответил — следующая попытка через полчаса, а не каждую минуту.
        if time.time() - (к.get("попытка_итога") or 0) < 1800:
            continue
        согласование.отметить(к["код"], попытка_итога=time.time())
        try:
            согласование.подвести(к["код"])
        except Exception as e:
            bugs.сбой("итог рассылки", e)
    for к in согласование.все().values():
        if к.get("итог") and not к.get("итог_отправлен"):
            текст = согласование.итог_словами(к, э)
            for uid in настройки.получатели("согласование", access.с_правом("рассылки")):
                try:
                    say(uid, текст)
                except Exception as e:
                    bugs.сбой("итог рассылки", e)
            согласование.отметить(к["код"], итог_отправлен=True)


def _watch_оплаты(последний):
    """Онлайн-оплаты mono за сегодня: о новом расхождении — сразу.

    Раз в полчаса. Сообщаем только о том, чему больше часа (см.
    mono.тревоги), и каждое — один раз: ключ запоминается до конца дня.
    """
    if time.time() - последний[0] < 1800:
        return
    последний[0] = time.time()
    сегодня = date.today()
    try:
        новые_всё, все_строки, заказы = mono.состояние(сегодня)
    except Exception as e:
        bugs.сбой("сверка mono", e)
        return
    было = _виденное(f"моно:{сегодня}")
    новые = [r for r in новые_всё if mono.ключ(r) not in было]
    # О чём уже предупредили и что ещё не исправили — по оплате или заказу,
    # без статуса: смена «без заказа» на «отменён» — не исправление.
    открытые = _виденное(f"моно_откр:{сегодня}")
    исправленные = []
    for сущ in sorted(открытые):
        карточка = mono.исправлено(сущ, все_строки, заказы, э)
        if карточка:
            исправленные.append((сущ, карточка))
    if not новые and not исправленные:
        return
    строки = [f"💳 Онлайн-оплаты · {сегодня:%d.%m}"]
    if новые:
        строки += ["", f"❌ Новые расхождения: {len(новые)}"]
        строки += [mono.карточка(r, э) for r in новые]
    if исправленные:
        строки += ["", f"✅ Исправлено: {len(исправленные)}"]
        строки += [к for _, к in исправленные]
    for uid in настройки.получатели("оплаты", access.с_правом("оплаты")):
        try:
            say(uid, "\n".join(строки), inline=_период("моно", сегодня))
        except Exception:
            traceback.print_exc()
    if новые:
        _запомнить(f"моно:{сегодня}", было | {mono.ключ(r) for r in новые})
    _запомнить(f"моно_откр:{сегодня}",
               (открытые - {с for с, _ in исправленные}) | {mono.сущность(r) for r in новые})
    _оплаты_в_чат(новые, исправленные, сегодня)


def _утро_оплаты(последний):
    """Утром: сохранить вчера (и всё, что Cloud ещё помнит) и прислать
    вчерашние расхождения. Если всё сошлось — молчим."""
    вчера = date.today() - timedelta(days=1)
    if (datetime.now().strftime("%H:%M") < МОНО_УТРО
            or вчера.isoformat() in _виденное("моно_утро")
            or time.time() - последний[0] < 900):
        return
    последний[0] = time.time()
    try:
        mono.досохранить(вчера)
        строки = mono.день_из_истории(вчера) or []
    except Exception as e:
        bugs.сбой("сверка mono утром", e)
        return
    проблемы = [r for r in строки if r["статус"] in mono.ПРОБЛЕМЫ]
    if проблемы:
        текст = mono.описать(вчера, date.today(), строки, э=э)
        for uid in настройки.получатели("оплаты", access.с_правом("оплаты")):
            try:
                say(uid, текст, inline=_кнопки_оплат(вчера))
            except Exception:
                traceback.print_exc()
        # В чат — только то, что он ещё не видел: за ночь сторож успел
        # сообщить почти обо всём, и утром это было бы второй раз. А вот
        # оплаты после закрытия смены он застать не мог.
        _оплаты_в_чат(проблемы, [], вчера)
    _запомнить("моно_утро", [вчера.isoformat()])


_СТАТУС_РАССЫЛКИ = {"ждёт": "⏳ ждёт решения", "решается": "⏳ решается",
                    "утверждена": "✅ утверждена", "отклонена": "❌ отклонена",
                    "переделать": "✏️ на доработке", "заменена": "🔁 заменена"}


def _карточки_рассылок():
    """Карточки от новой к старой."""
    return sorted(согласование.все().values(), key=lambda к: к.get("показана") or "",
                  reverse=True)


def cmd_рассылки(chat):
    """Вход в «Рассылки»: что ждёт решения и что сейчас идёт.

    Счёт по заказам сюда не тянем — он качается около минуты. Ждущую
    карточку показываем целиком, с кнопками: искать её в чате не нужно.
    """
    if not access.можно(chat, "показатели"):
        return say(chat, "Результаты рассылок тебе закрыты.")
    карточки = _карточки_рассылок()
    строки = ["📨 <b>Рассылки</b>", ""]
    if not карточки:
        строки.append("Карточек на согласование ещё не было.")
    for к in карточки[:8]:
        р = к.get("решение") or {}
        строка = f"{_СТАТУС_РАССЫЛКИ.get(к['статус'], э(к['статус']))} · <b>{э(к['название'])}</b>"
        if р.get("кто"):
            строка += f" — {э(р['кто'])}, {datetime.fromisoformat(р['когда']):%d.%m %H:%M}"
        строки.append(строка)
        if к["статус"] == "утверждена" and к.get("kpi"):
            срез = согласование._время(к["kpi"]["срез"])
            строки.append("    📊 итог готов" if к.get("итог") else
                          f"    итог — {срез:%d.%m в %H:%M}" if к.get("группы") else
                          "    сервис ещё не прислал состав групп, итога пока не будет")
    строки += ["", "Результаты — кнопками ниже. Первый счёт за день идёт около минуты."]
    say(chat, "\n".join(строки), inline=_кнопки_рассылок())
    if not access.можно(chat, "рассылки"):
        return
    for к in карточки:
        if к["статус"] != "ждёт" or not к.get("сообщения"):
            continue
        текст = к["сообщения"][0][2]
        r = say(chat, текст, inline=рассылки_кнопки.кнопки("card", к["код"], к["токен"]))
        mid = ((r or {}).get("result") or {}).get("message_id")
        if mid:
            согласование.показана_ещё(к["код"], chat, mid, текст)


def _кнопки_рассылок(day=None):
    """Под каждым экраном раздела: соседний день и неделя."""
    return _период("расс", day or date.min) + [
        [{"text": "📨 За неделю", "callback_data": "рн:"},
         {"text": "📊 Итоги", "callback_data": "ри:"}]]


def _счёт_рассылок(chat, считать, inline=None):
    if not access.можно(chat, "показатели"):
        return say(chat, "Результаты рассылок тебе закрыты.")
    if not рассылки.настроены():
        return say(chat, "Отчёт о рассылках не настроен — нет ANALYSIS_API_TOKEN "
                         "или CAPPIX_API_KEY.", inline=inline)
    _печатает(chat)
    if not рассылки.прошлое_готово():
        say(chat, "Считаю рассылки — первый раз за день это около минуты.", keys=False)
    return say(chat, считать(), inline=inline)


def cmd_рассылки_день(chat, day=None):
    day = day or date.today() - timedelta(days=1)
    return _счёт_рассылок(chat, lambda: рассылки.текст(рассылки.за_день(day), э),
                          _кнопки_рассылок(day))


def cmd_рассылки_неделя(chat):
    return _счёт_рассылок(chat, lambda: рассылки.текст_недели(рассылки.за_неделю(), э),
                          _кнопки_рассылок())


def cmd_рассылки_итоги(chat):
    """Итоги против контрольной группы — те же, что пришли в срез KPI."""
    if not access.можно(chat, "показатели"):
        return say(chat, "Результаты рассылок тебе закрыты.")
    готовые = [к for к in _карточки_рассылок() if к.get("итог")]
    if готовые:
        for к in готовые[:3]:
            say(chat, согласование.итог_словами(к, э), inline=_кнопки_рассылок())
        return
    ждут = [к for к in _карточки_рассылок() if к["статус"] == "утверждена" and к.get("kpi")]
    say(chat, "📊 <b>Итоги рассылок</b>\n\nГотовых итогов пока нет. Итог появляется, когда "
              "рассылку утвердили здесь и подошёл её срок."
              + "".join(f"\n• {э(к['название'])} — {согласование._время(к['kpi']['срез']):%d.%m в %H:%M}"
                        for к in ждут), inline=_кнопки_рассылок())


РАССЫЛКИ_УТРО, РАССЫЛКИ_ДО = "10:00", "20:00"
_рассылки_считаются = threading.Lock()


def _утро_рассылки(последний):
    """Утром: сколько вчера разослали и сколько после этого заказали.

    Отдельно от итогов дня. Кому — MAILING_REPORT_TO в api.env: получатели
    названы заказчиком поимённо, а не «все админы». Считается в своём
    потоке: история заказов качается около минуты, и всё это время стояли
    бы тревоги.
    """
    вчера = date.today() - timedelta(days=1)
    if (not РАССЫЛКИ_УТРО <= datetime.now().strftime("%H:%M") < РАССЫЛКИ_ДО
            or time.time() - последний[0] < 900
            or not рассылки.настроены()
            or вчера.isoformat() in _виденное("рассылки_утро")):
        return
    последний[0] = time.time()
    if not _рассылки_считаются.acquire(blocking=False):
        return
    threading.Thread(target=_послать_рассылки, args=(вчера,), daemon=True).start()


def _послать_рассылки(день):
    try:
        текст = рассылки.текст(рассылки.за_день(день), э)
        дошло = False
        for uid in настройки.получатели("рассылки", рассылки.кому()):
            if not access.можно(uid, "показатели"):
                continue
            try:
                say(uid, текст, keys=False)
                дошло = True
            except Exception:
                traceback.print_exc()
        # Никому не ушло — не считаем отправленным: через 15 минут ещё раз.
        if дошло:
            _запомнить("рассылки_утро", [день.isoformat()])
    except Exception as e:
        bugs.сбой("отчёт о рассылках", e)
    finally:
        _рассылки_считаются.release()


def watcher():
    """Догоняет проверки, опрашивает Джамшута и стоп-лист, шлёт итоги дня."""
    sent = {}
    последний_опрос = [0.0]
    последний_стоп = [0.0]
    последний_потери = [0.0]
    последний_тайник = [0.0]
    последняя_сверка = [0.0]
    последнее_здоровье = [""]
    последний_сайт = [0.0]
    последняя_негода = [0.0]
    последняя_чистка = [0.0]
    последний_правки = [0.0]      # свой таймер: общий с тайниками не срабатывал
    последняя_оплата = [0.0]
    последнее_утро = [0.0]
    последние_рассылки = [0.0]
    последнее_согласование = [0.0]
    while True:
        try:
            _send_daily(sent)
            _send_weekly()
            _send_ritual()
            _send_ai_daily(sent)
            _send_ai_weekly()
            _утро_оплаты(последнее_утро)
            _утро_рассылки(последние_рассылки)
            _watch_оплаты(последняя_оплата)
            _watch_согласование(последнее_согласование)
            _подчистить_журналы(последняя_чистка)
            _просить_тайники(последний_тайник)
            _просить_корректировки(последний_правки)
            _pull_zones(последний_опрос)
            _watch_витрины(последняя_сверка)
            _watch_сайт(последний_сайт)
            _watch_здоровье(последнее_здоровье)
            _watch_негода(последняя_негода)
            _watch_stoplist(последний_стоп)
            _watch_losses(последний_потери)
            with _очередь:
                keep = []
                for it in load_pending():
                    if datetime.now() < datetime.fromisoformat(it["due"]):
                        keep.append(it)
                        continue
                    try:
                        стадия = it.get("stage")
                        if стадия == "стоп_снят":
                            nxt = _проверить_снятие(it)
                        elif стадия == "новая_цена":
                            nxt = _ждать_позицию(it)
                        elif стадия == "planned":
                            nxt = _check_planned(it)
                        else:
                            nxt = _check_showcase(it)
                    except Exception as e:
                        # Сбой по одному элементу не должен ронять цикл: иначе
                        # уже обработанные шлются повторно, а вечно падающий
                        # элемент блокирует очередь навсегда.
                        traceback.print_exc()
                        bugs.сбой(f"проверка {it.get('code')}", e)
                        nxt = {**it, "due": (datetime.now()
                                             + timedelta(minutes=15)).isoformat()}
                    if nxt:
                        keep.append(nxt)
                save_pending(keep)
        except Exception:
            traceback.print_exc()
        time.sleep(60)


# ------------------------------------------------------------------- кнопки
def _номер(значение):
    """Число из аргумента кнопки или None.

    Кнопки живут в чате вечно: нажатую вчера жмут сегодня, старый экран
    открывают после обновления бота. Аргумент в ней может быть каким
    угодно, и падать на этом — значит писать «Сломалось» вместо «кнопка
    устарела».
    """
    try:
        return int(str(значение).strip())
    except (TypeError, ValueError):
        return None


# Кнопки, работающие по токену подтверждения: только они разбираются
# после проверки токена. Список держим рядом с проверкой, а selftest
# сверяет его с кодом — забытая кнопка иначе отвечает «устарела».
ТОКЕННЫЕ = {"go", "gl", "gv", "gj", "ld", "dt", "бк", "нц", "тк", "пм", "no"}


def _что_нажали(q):
    """Подпись нажатой кнопки, а не её код.

    В ленту разговора нажатия не попадали вовсе: были видны ответы бота
    подряд, без причины — «Убрать позицию», следом «кнопка устарела», и
    поди пойми, на что человек нажал. Подпись лежит в самом сообщении,
    рядом с `callback_data`.
    """
    данные = q.get("data")
    for ряд in ((q.get("message") or {}).get("reply_markup") or {}).get(
            "inline_keyboard", []):
        for b in ряд:
            if b.get("callback_data") == данные:
                return b.get("text") or данные
    return данные


def on_button(q):
    chat = q["message"]["chat"]["id"]
    if not access.есть_доступ(q["from"]["id"]):
        return
    act, _, arg = q["data"].partition(":")
    who = q["from"].get("username") or str(q["from"]["id"])
    bugs.запомнить(chat, "человек", f"[кнопка] {_что_нажали(q)}",
                   кто=q["from"]["id"])

    if act == "ml":                                   # карточка сервиса рассылок
        return рассылки_кнопки.нажали(q, say, tg=tg, ждать=_мл_ждать)

    if act == "рн":                                   # рассылки за неделю
        return cmd_рассылки_неделя(chat)

    if act == "ри":                                   # итоги рассылок
        return cmd_рассылки_итоги(chat)

    if act == "ag":                                   # выдать доступ по id
        if not access.можно(chat, "доступ"):
            return say(chat, "Выдавать доступ может только админ. "
                             "Попроси того, кто тебя сюда добавил.")
        uid, _, роль = arg.partition(":")
        if роль not in access.РОЛИ:
            return say(chat, "Кнопка устарела — пришли id заново.")
        try:
            access.добавить(uid, роль, кто=chat)
        except ValueError as e:
            return say(chat, f"Не выйдет: {e}")
        say(chat, f"✅ <code>{uid}</code> — <b>{роль}</b>\n"
                  f"<i>{access.ОПИСАНИЕ[роль]}</i>")
        try:
            say(int(uid), f"Тебе выдали доступ к боту Cappi Core.\n"
                          f"Роль: <b>{роль}</b> — {access.ОПИСАНИЕ[роль]}\n\n"
                          f"Напиши /start.")
        except Exception:
            pass
        return

    if act == "zc":                                   # выбрали зону → на сколько
        зид = _номер(arg)
        if зид is None:
            return say(chat, "Кнопка устарела — открой список зон заново.")
        зона = (jamshut.справочник_зон().get(зид) or {}).get("name", arg)
        return say(chat, f"На сколько закрыть <b>{зона}</b>?", inline=[
            [{"text": f"{м} мин", "callback_data": f"zd:{arg}:{м}"} for м in (15, 30, 45)],
            [{"text": f"{м} мин", "callback_data": f"zd:{arg}:{м}"} for м in (60, 90, 120)],
        ])

    if act == "zd":                                   # подтверждение закрытия
        зид, _, минут = arg.partition(":")
        if _номер(зид) is None or _номер(минут) is None:
            return say(chat, "Кнопка устарела — открой список зон заново.")
        z = jamshut.справочник_зон().get(_номер(зид)) or {}
        return say(chat,
            f"🚧 Закрыть <b>{z.get('name', зид)}</b>\n"
            f"район: {z.get('district', '—')}\n"
            f"на <b>{минут} мин</b>\n\n"
            f"<i>Доставка в эту зону прекратится сразу.</i>",
            inline=[[{"text": "✅ Закрыть", "callback_data": f"zy:{зид}:{минут}"},
                     {"text": "✖️ Отмена", "callback_data": "no:—"}]])

    if act in ("zy", "zo"):                           # выполняем
        if not access.можно(chat, "зоны"):
            return say(chat, "Закрывать и открывать зоны может оператор или "
                         "админ — доставка это чувствует сразу.")
        if act == "zy" and not jamshut.можно_управлять():
            return say(chat, "Нет ключа на запись — закрывать зоны бот не "
                             "может.\n<i>Нужен JAMSHUT_WRITE_TOKEN в конфиге.</i>")
        зид, _, минут = arg.partition(":")
        if _номер(зид) is None or (act == "zy" and _номер(минут) is None):
            return say(chat, "Кнопка устарела — открой список зон заново.")
        z = jamshut.справочник_зон().get(_номер(зид)) or {}
        имя = z.get("name", зид)
        try:
            if act == "zy":
                jamshut.закрыть_зону([_номер(зид)], _номер(минут), who, z.get("district"))
                say(chat, f"🚧 <b>{имя}</b> закрыта на {минут} мин.")
                audit(f"{who}\tзона\tзакрыта\t{имя}\t{минут} мин")
            else:
                return say(chat, f"Открыть <b>{имя}</b>?",
                    inline=[[{"text": "✅ Открыть", "callback_data": f"zk:{зид}"},
                             {"text": "✖️ Отмена", "callback_data": "no:—"}]])
        except jamshut.НетУправления as e:
            say(chat, f"⚠️ {e}")
        except Exception as e:
            say(chat, f"❌ Не получилось: {str(e)[:140]}")
        return

    if act == "zk":                                   # подтверждённое открытие
        if not access.можно(chat, "зоны"):
            return
        if not jamshut.можно_управлять():
            return say(chat, "Нет ключа на запись — открывать зоны бот не "
                             "может.\n<i>Нужен JAMSHUT_WRITE_TOKEN в конфиге.</i>")
        зид = _номер(arg)
        if зид is None:
            return say(chat, "Кнопка устарела — открой список зон заново.")
        z = jamshut.справочник_зон().get(зид) or {}
        имя = z.get("name", arg)
        try:
            jamshut.открыть_зону([зид], who)
            say(chat, f"✅ <b>{имя}</b> открыта.")
            audit(f"{who}\tзона\tоткрыта\t{имя}")
        except Exception as e:
            say(chat, f"❌ Не получилось: {str(e)[:140]}")
        return

    if act in ("sr", "sa"):                           # снять / поставить в стоп
        if not access.можно(chat, "цены"):
            return say(chat, "Управлять стоп-листом может оператор или админ.")
        pid, tid = развернуть(arg)
        if not pid:
            return say(chat, "Кнопка устарела — открой стоп-лист заново.")
        снять = act == "sr"
        имя = next((p["name"] for c_, p in find(pid) if p["id"] == pid), pid[:8])
        точка = stoplist.терминалы().get(tid, tid[:8])
        return say(chat,
            f"{'Снять со стопа' if снять else 'Поставить в стоп'}:\n"
            f"<b>{имя}</b>\nточка: {точка}\n\n"
            + ("<i>Позиция снова начнёт продаваться.</i>" if снять
               else "<i>Продажа прекратится сразу.</i>"),
            inline=[[{"text": "✅ Да", "callback_data":
                      f"{'sy' if снять else 'sn'}:{ссылка(pid, tid)}"},
                     {"text": "✖️ Отмена", "callback_data": "no:—"}]])

    if act == "вс":                                   # вернуть пропавшее с сайта
        if not access.можно(chat, "цены"):
            return say(chat, "Возвращать позиции может оператор или админ.")
        вопросы = _вопросы_сайта()
        п = вопросы.get(arg)
        if not п:
            return say(chat, "Не помню этой позиции — открой «📊 Сайт и Glovo».")
        try:
            в_стопе = [s for s in stoplist.список() if s["productId"] == п["guid"]]
        except Exception as e:
            return say(chat, f"Стоп-лист не ответил: {э(str(e)[:80])}")
        if not в_стопе:
            п["ответ"] = f"не стоп ({who})"
            _записать_вопросы(вопросы)
            return say(chat,
                f"<b>{э(п['имя'])}</b> с сайта пропала, но в стопе её нет.\n\n"
                "Значит, её убрали из меню доставки в самой Syrve — снаружи я "
                "это вернуть не могу. Номенклатура → позиция → «В меню "
                "доставки».\n\n<i>Проверю витрину через полчаса и скажу, "
                "вернулась ли.</i>")
        ошибки = []
        for s in в_стопе:
            try:
                stoplist.снять(п["guid"], s["terminalGroupId"])
                audit(f'{who}\tстоп\t{п["guid"]}\tснят с сайта\t{s["terminalGroupId"]}')
            except Exception as e:
                ошибки.append(f"{s['точка']}: {str(e)[:60]}")
        п["ответ"] = f"вернул {who}"
        _записать_вопросы(вопросы)
        точки = ", ".join(s["точка"] for s in в_стопе)
        # Команда уходит в Syrve и применяется не сразу: снятие доезжало до
        # стоп-листа за 20–75 секунд (замер 24.09.2026). Поэтому не обещаем
        # результат, а ставим проверку и говорим, чем кончилось.
        if not ошибки:
            with _очередь:
                save_pending(load_pending() + [{
                    "stage": "стоп_снят", "guid": п["guid"], "name": п["имя"],
                    "code": п.get("код", ""), "chat": chat, "кто": who,
                    "точки": точки, "попытка": 0,
                    "due": (datetime.now() + timedelta(minutes=2)).isoformat()}])
        итог = (f"↩️ <b>{э(п['имя'])}</b> — снимаю со стопа ({э(точки)}).\n"
                f"<i>Syrve применяет это за минуту-полторы. Проверю и скажу.</i>"
                if not ошибки else
                f"⚠️ <b>{э(п['имя'])}</b>: частично. Не вышло — {э('; '.join(ошибки))}")
        say(chat, итог)
        for uid in настройки.получатели("сайт", access.подписчики_отчёта()):
            if uid != chat:
                try:
                    say(uid, f"{итог}\n<i>вернул: {э(who)}</i>")
                except Exception as e:
                    bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")
        return

    if act == "сг":                                   # «так и надо», пакетом
        вопросы = _вопросы_сайта()
        свои = [п for п in вопросы.values() if п.get("пакет") == arg and not п.get("ответ")]
        for п in свои:
            п["ответ"] = f"так и надо ({who})"
        _записать_вопросы(вопросы)
        имена = ", ".join(п["имя"][:24] for п in свои[:4]) or "позиции"
        say(chat, f"✅ Принято: {э(имена)} — так и задумано. Больше не спрашиваю.")
        for uid in настройки.получатели("сайт", access.подписчики_отчёта()):
            if uid != chat:
                try:
                    say(uid, f"✅ {э(who)}: «{э(имена)}» — так и надо, вопрос закрыт.")
                except Exception as e:
                    bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")
        return

    if act in ("sy", "sn"):                           # подтверждено
        if not access.можно(chat, "цены"):
            return
        pid, tid = развернуть(arg)
        if not pid:
            return say(chat, "Кнопка устарела — открой стоп-лист заново.")
        try:
            if act == "sy":
                stoplist.снять(pid, tid)
                say(chat, "✅ Снято со стопа — позиция снова продаётся.")
            else:
                stoplist.поставить(pid, tid)
                say(chat, "🛑 Поставлено в стоп — продажа прекращена.")
            audit(f'{who}\tстоп\t{pid}\t{"снят" if act == "sy" else "поставлен"}\t{tid}')
        except Exception as e:
            say(chat, f"❌ Не получилось: {e}")
        return

    if act == "ус":                                   # спец: режим удаления
        if not access.можно(chat, "цены"):
            return say(chat, "Только оператор или админ.")
        return _спец_удаление(q)

    if act == "ун":                                   # спец: назад к сводке
        if not promo.спецпредложения():
            return правка(q, "Спецпредложение пустое.", inline=None)
        _печатает(chat)
        d = promo.спецпредложения()
        позиции = [{"код": к, "название": v["название"], "guid": v.get("guid")}
                   for к, v in d.items()]
        день = date.today()
        кнопки = _период("спец", день, окно=True)
        if access.можно(chat, "цены"):
            кнопки = кнопки + [[{"text": "➕ добавить", "callback_data": "дб:спец"},
                                {"text": "🗑 убрать",
                                 "callback_data": f"ус:{день:%Y-%m-%d}"}]]
        return правка(q, _текст_позиций(день, позиции, "⭐ Спецпредложение"),
                      inline=кнопки)

    if act == "дб":                                   # спец: ждём артикул
        if not access.можно(chat, "цены"):
            return say(chat, "Только оператор или админ.")
        _await[chat] = {"what": "special"}
        return say(chat, "Пришли артикул — добавлю. Например <code>03275</code>.\n"
                         "<i>Можно несколько сразу — в столбик или через пробел. "
                         "С пометкой: 03275 новинка сентября</i>")

    if act == "sx":                                   # убрать из спецпредложения
        if not access.можно(chat, "цены"):
            return say(chat, "Только оператор или админ.")
        try:
            ушло = promo.убрать_спец(arg)
        except KeyError:
            # Кнопка из старого сообщения: позиции уже нет. Не ругаемся —
            # просто показываем, что в списке сейчас.
            return _спец_удаление(q, убрано=None)
        return _спец_удаление(q, убрано=ушло["название"])

    if act == "bg":                                   # карточка сбоя
        return cmd_bug_карточка(chat, arg)

    if act == "bd":                                   # сбои за N дней
        return cmd_bugs(chat, дней=_номер(arg) or 14)

    if act == "bf":                                   # сбои по типу
        return cmd_bugs(chat, тип=arg)

    if act == "bs":                                   # пометить сбой
        if not access.можно(chat, "админка"):
            return say(chat, "Помечать сбои может только админ.")
        ид, _, статус = arg.partition(":")
        if статус not in bugs.СТАТУСЫ:
            return say(chat, "Кнопка устарела — открой журнал заново.")
        bugs.пометить(ид, статус, кто=chat)
        say(chat, f"Помечено: <b>{статус}</b>." +
                  ("\n<i>Если повторится — снова появится в списке.</i>"
                   if статус in ("починен", "не баг") else ""))
        return cmd_bugs(chat)

    if act == "нг":                                   # непогода за другой день
        return cmd_негода(chat, date.today() - timedelta(days=1))

    if act == "нгв":                                  # включить/выключить непогоду
        if not access.можно(chat, "зоны"):
            return say(chat, "Включать и выключать непогоду может оператор "
                             "или админ — это деньги гостя.")
        try:
            if arg == "on":
                jamshut.погода_включить(None, who)
                say(chat, "☔ Непогода включена.")
            else:
                jamshut.погода_выключить(who)
                say(chat, "☀️ Непогода выключена.")
            audit(f"{who}\tнепогода\t{arg}")
        except jamshut.НетУправления as e:
            say(chat, f"⚠️ {e}")
        except Exception as e:
            say(chat, f"❌ Не получилось: {str(e)[:140]}")
        return

    if act == "нг":                                   # выбрали группу
        ждём = _await.get(chat)
        группа = next((g for g in _группы() if g["id"].startswith(arg)), None)
        if not ждём or not группа:
            return say(chat, "Кнопка устарела — начни заново.")
        д = ждём.get("блюдо", {})
        д["группа"] = группа
        _await[chat] = {"what": "блюдо_цена", "блюдо": д}
        return say(chat, f"Группа: <b>{группа['name']}</b>\n\nЦена продажи?")

    if act == "сс":                                   # себестоимость блюда
        товар = nomenclature.одна(arg, типы=("DISH", "PREPARED"))
        if not товар:
            return say(chat, "Кнопка устарела — начни заново.")
        return _показать_сс(chat, товар)

    if act == "сз":                                   # выбрали ингредиент
        ждём = _await.pop(chat, None)
        if not ждём or "текст" not in ждём:
            return say(chat, "Кнопка устарела — пришли состав заново.")
        товар = nomenclature.одна(arg, типы=("GOODS", "PREPARED"))
        if not товар:
            return say(chat, "Не нашёл эту позицию.")
        # Запоминаем выбор: в следующий раз «рис» уже не спросим.
        nomenclature.запомнить(ждём["имя"], товар.get("num"))
        if ждём["what"] == "техкарта_выбор":
            return записать_техкарту(chat, ждём["текст"],
                                     {"товар": ждём["товар"]}, who)
        return показать_состав(chat, ждём["текст"])

    if act == "тм":                                   # тайник: выбрали месяц
        return cmd_secret_точка(chat, arg)

    if act == "тт":                                   # тайник: выбрали точку
        месяц, _, точка = arg.partition(":")
        return cmd_secret_ждём(chat, месяц, точка)

    if act == "вр":                                   # время работы: период
        return cmd_время(chat, arg)

    if act == "pc":                                   # процент кухни за месяц
        return cmd_процент(chat, arg)

    if act == "kr":                                   # выбрали роль → месяц
        return cmd_kpi_месяц(chat, arg)

    if act == "km":                                   # роль и месяц → расчёт
        роль, _, месяц = arg.partition(":")
        return cmd_kpi_показать(chat, роль, месяц)

    if act == "см":                                   # смена: ФИО показать/скрыть
        дата_, _, флаг = arg.partition(":")
        d = дата_из_текста(дата_)
        if d is None:
            return say(chat, "Кнопка устарела — открой смену заново.")
        return cmd_shift(chat, d, поимённо=(флаг == "1"))

    if act == "sd":                                   # смена за выбранный день
        d = дата_из_текста(arg)
        if d is None:
            return say(chat, "Кнопка устарела — выбери день заново.")
        return cmd_shift(chat, d)

    if act == "sp":
        return cmd_pick_shift_day(chat, _номер(arg) or 0)

    if act == "нт":                                   # настройки: точка
        if arg in настройки.ТОЧКИ:
            настройки.сохранить(chat, точка=arg)
        return cmd_настройки(chat)

    if act == "нч":                                   # настройки: в чат смены
        # Настройка общая, не личная: в чате читают все. Право проверяем
        # при нажатии, а не только при показе кнопки — клавиатура живёт в
        # чате вечно, и роль у человека могла к этому времени смениться.
        if not access.можно(chat, "админ"):
            return say(chat, "Дублировать тревогу в чат смены может только админ.")
        if arg in ЧАТНЫЕ_ТРЕВОГИ:
            настройки.переключить_чат(arg)
        return cmd_настройки(chat)

    if act in ("нб", "нв"):                           # настройки: блок / тревога
        поле = "блоки" if act == "нб" else "тревоги"
        допустимые = {к for к, _ in (настройки.БЛОКИ if act == "нб" else настройки.ТРЕВОГИ)}
        if arg in допустимые:
            настройки.переключить(chat, поле, arg)
        return cmd_настройки(chat)

    if act == "пр":                                   # экран за выбранный день
        код, _, дата_ = arg.partition(":")
        d = дата_из_текста(дата_)
        экран = ЭКРАНЫ_ДНЯ.get(код)
        if d is None or экран is None:
            return say(chat, "Кнопка устарела — открой экран заново.")
        if d > date.today():
            return say(chat, f"{d:%d.%m} ещё не наступило.")
        _печатает(chat)
        return экран(chat, d)

    if act in ("мм", "мф"):                           # онлайн-оплаты за месяц / файл
        м = _месяц_из(arg)
        if м is None or м > date.today():
            return say(chat, "Кнопка устарела — открой экран заново.")
        return cmd_mono_месяц(chat, м) if act == "мм" else cmd_mono_файл(chat, м)

    if act == "пк":                                   # календарь для этого экрана
        код, _, сдвиг = arg.partition(":")
        if код not in ЭКРАНЫ_ДНЯ:
            return say(chat, "Кнопка устарела — открой экран заново.")
        return cmd_pick_day(chat, _номер(сдвиг) or 0, код)

    if act == "по":                                   # сводка позиций за период
        код, _, n = arg.partition(":")
        экран = ЭКРАНЫ_ПЕРИОДА.get(код)
        дней = _номер(n)
        if экран is None or дней not in (7, 30):
            return say(chat, "Кнопка устарела — открой экран заново.")
        _печатает(chat)
        return экран(chat, date.today() - timedelta(days=дней - 1), date.today())

    if act == "пд":                                   # окно в N дней
        код, _, n = arg.partition(":")
        экран = ЭКРАНЫ_ДНЕЙ.get(код)
        if экран is None or _номер(n) not in (7, 14, 30):
            return say(chat, "Кнопка устарела — открой экран заново.")
        _печатает(chat)
        return экран(chat, _номер(n))

    if act in ("rd", "rp"):                           # кнопки из старых сообщений
        return say(chat, "Кнопка из старой версии — открой экран заново.")

    if act == "ac":                                   # карточка человека
        return экран_человека(chat, arg)

    if act in ("ar", "ax"):                           # смена роли или удаление
        if not access.можно(chat, "доступ"):
            return say(chat, "Менять роли может только админ.")
        uid, _, новая = arg.partition(":")
        try:
            if act == "ax":
                access.убрать(uid)
                say(chat, f"🚫 Доступ у <code>{uid}</code> убран.")
            else:
                access.сменить_роль(uid, новая)
                say(chat, f"✅ <code>{uid}</code> теперь <b>{новая}</b>")
                try:
                    say(int(uid), f"Твоя роль в боте изменена: <b>{новая}</b>\n"
                                  f"<i>{access.ОПИСАНИЕ[новая]}</i>")
                except Exception:
                    pass
        except Exception as e:
            say(chat, f"❌ {e}")
        return cmd_access(chat)

    if act == "it":                                   # выбрали позицию из списка
        hits = [h for h in find(arg) if str(h[0]) == arg]
        return screen_item(chat, *hits[0]) if hits else say(chat, "Позиция пропала из меню.")

    if act == "ed":                                   # «изменить цену»
        hits = [h for h in find(arg) if str(h[0]) == arg]
        if not hits:
            return say(chat, "Позиция пропала из меню.")
        _, p = hits[0]
        _await[chat] = {"what": "price", "code": arg}
        return say(chat, f"<b>{э(p['name'])}</b>\nсейчас <b>{fmt(p['price'])} ₴</b>\n\n"
                         f"Напиши новую цену числом.")

    if act == "sh":                                   # «где показывается»
        hits = [h for h in find(arg) if str(h[0]) == arg]
        if not hits:
            return say(chat, "Позиция пропала из меню.")
        _, p = hits[0]
        _печатает(chat)
        s, g = where_shown(p["id"], p["name"])
        m = lambda v: fmt(v) if v is not None else "не нашёл"
        return say(chat, f"<b>{э(p['name'])}</b>\n\n"
                         f"Syrve:  <b>{fmt(p['price'])} ₴</b>\n"
                         f"сайт:   {m(s)}\nGlovo:  {m(g)}")

    if act == "ии":                                   # расходы на модель
        return cmd_расходы_ии(chat, _номер(arg) or 30)

    if act == "зб":                                   # забыть выученное
        if not access.можно(chat, "админка"):
            return say(chat, "Только админ.")
        ключ_, = развернуть(arg, 1)
        убрали = выученное.забыть(ключ_) if ключ_ else None
        say(chat, f"Забыл: «{э((убрали.get('фразы') or ['—'])[0])}»"
                  if убрали else "Такой записи уже нет.")
        return cmd_выученное(chat)

    if act == "ка":                                   # премия админов за неделю
        return cmd_кпи_админов(chat, arg if arg in ("тек", "прош") else "прош")

    if act == "нд":                                   # неделя: какой период
        return cmd_неделя(chat, arg if arg in НЕДЕЛЯ_ПЕРИОДЫ else "тек")

    if act == "жо":                                   # дописать к жалобе
        _await[chat] = {"what": "жалоба", "ид": arg}
        return say(chat, "Напиши, что должно было произойти и что произошло.\n"
                         "<i>Одной фразы хватит — ленту разговора я уже "
                         "сохранил.</i>")

    if act == "рд":                                   # ответ на пересчёт недели
        if not access.можно(chat, "ввод"):
            return say(chat, "Решать по плану может оператор или админ.")
        метка = date.today().isoformat()
        сост = _ритуал.get(метка)
        if not сост:
            return say(chat, "Этот пересчёт уже не актуален — сводка ушла или "
                             "бот перезапускался.")
        if сост.get("ушло"):
            return say(chat, "Сводка уже ушла в чат смены.")
        сост["решено"] = "да" if arg == "да" else "нет"
        if сост["решено"] == "нет":
            return say(chat, "Понял — пересчёт не применяю, неделя остаётся как была.\n"
                             "<i>Сводку отправлю в 9:50.</i>")
        return say(chat, "Принято. Пересчёт применю и отправлю сводку в 9:50.\n"
                         "<i>Передумаешь — нажми «Без пересчёта».</i>")

    if act == "тз":                                   # перезалить факт в таблицу
        if not access.можно(chat, "ввод"):
            return say(chat, "Заливать таблицу может оператор или админ.")
        if not таблица.настроена():
            return say(chat, "Таблица не подключена — нет PLAN_SHEET_URL.")
        say(chat, "Заливаю месяц в таблицу…")
        try:
            о = таблица.залить_месяц()
        except Exception as e:
            return say(chat, f"❌ Таблица не ответила: {э(str(e)[:150])}")
        хвост = ""
        if о.get("ненайдены"):
            # Не находим строку — значит в книге нет такого дня. Молчать про
            # это нельзя: человек решит, что залилось всё.
            хвост = ("\n⚠️ не нашёл строк: "
                     + э(", ".join(str(x) for x in о["ненайдены"][:8])))
        return say(chat, f"✅ Записал <b>{о['записано']}</b> значений "
                         f"за {report.счёт(о['дней'], 'день', 'дня', 'дней')}." + хвост)

    # Ниже — только кнопки, у которых в аргументе токен подтверждения.
    # Всё остальное обязано разобраться выше: иначе человек получит
    # «кнопка устарела» на кнопку, нажатую секунду назад. Ровно так и
    # случилось 13.09.2026 с «Дописать словами» — три раза подряд.
    if act not in ТОКЕННЫЕ:
        bugs.записать("сбой", f"кнопка «{act}» не разобрана", где="on_button",
                      кто=q["from"]["id"])
        return say(chat, "Не знаю такую кнопку — записал, разберу.\n"
                         "<i>Открой экран заново.</i>")
    with _lock:
        c = _confirm.pop(arg, None)
    if not c:
        return say(chat, "Кнопка устарела — открой экран заново.\n"
                         "<i>Бот помнит подтверждения недолго, чтобы вчерашнее "
                         "нажатие не поменяло сегодняшнюю цену.</i>")
    # Карточка живёт полчаса. Нажатая через неделю она провела бы приказ
    # датой недельной давности — дата берётся из токена как есть.
    if time.time() - c.get("создан", time.time()) > 1800:
        return say(chat, "Карточка устарела — прошло больше получаса. "
                         "Начни заново: цены могли измениться.")
    if c.get("date") and c["date"] < date.today().isoformat():
        return say(chat, f"Дата в карточке уже прошла ({c['date']}). Начни заново.")
    # Права — при выполнении, а не только при подготовке: роль могли
    # отобрать между двумя нажатиями.
    if act in ("go", "gl", "gv", "gj", "ld", "dt", "бк", "нц", "тк") \
            and not access.можно(chat, "цены"):
        return say(chat, "У тебя больше нет права менять цены.")

    if act == "no":
        return say(chat, "Отменено, ничего не менял.")

    if act == "пм":                                   # поставить план месяца
        # Право проверяем при выполнении, а не только при подготовке: роль
        # могли отобрать между показом карточки и нажатием.
        if not access.можно(chat, "ввод"):
            return say(chat, "У тебя больше нет права ставить план.")
        try:
            нед = планировщик.записать(c["год"], c["месяц"], c["план"])
        except Exception as e:
            return say(chat, f"❌ Не записал: {э(str(e)[:150])}")
        audit(f'{who}\tплан месяца\t{c["год"]}-{c["месяц"]:02d}\t'
              + " · ".join(f'{в} {sum(нед[в].values()):.0f}' for в in нед))
        цель = date(c["год"], c["месяц"], 1)
        return say(chat, f"✅ <b>План на {цель:%m.%Y} поставлен</b>\n\n"
                         + "\n".join(f"{в} · {report.money(sum(нед[в].values()))} ₴"
                                     for в in нед)
                         + "\n\n<i>Отчёты берут его со следующего дня месяца. "
                           "Светофор и итог дня считаются по операционному, "
                           "в группу уходит админский.</i>")

    if act == "dt":                                   # перенести дату
        cur = date.fromisoformat(c["date"])
        new = date.today() + timedelta(days=1) if cur == date.today() else date.today()
        return prepare(chat, c["code"], c["price"], new, who)

    if act == "бк":                                   # создать карточку блюда
        if not access.можно(chat, "цены"):
            return say(chat, "Заводить блюда может оператор или админ.")
        return создать_блюдо(chat, c, who)

    if act == "нц":                                   # цена новому блюду
        if not access.можно(chat, "цены"):
            return say(chat, "Ставить цену может оператор или админ.")
        return цена_новому(chat, c, who)

    if act == "тк":                                   # перейти к техкарте
        return техкарта_для(chat, c)

    if act == "gv":                                   # скачок подтверждён
        д = дата_из_текста(c["date"])
        if д is None:
            return say(chat, "Кнопка устарела — начни заново.")
        return prepare(chat, c["code"], c["price"], д, who, несмотря=True)

    if act == "gl":                                   # провести список
        return провести_список(chat, c, who)

    if act == "gj":                                   # список: взять и скачки
        # Порог в 50% защищает от опечатки, а не запрещает крупные правки.
        # Показываем ровно то, что добавляем, и просим подтвердить второй раз.
        добавились = c.get("скачки", [])
        if not добавились:
            return say(chat, "Крупных правок в этом списке нет.")
        c["строки"] = c["строки"] + добавились
        c["скачки"] = []
        with _lock:
            _confirm[arg] = c
        добавка = "\n".join(
            f"• {r['название']}: <b>{fmt(r['было'])} → {fmt(r['цена'])} ₴</b> "
            f"(+{(r['цена'] - r['было']) / max(r['было'], 1) * 100:.0f}%)"
            for r in добавились[:8])
        return say(chat, f"Добавляю крупные правки:\n{добавка}\n\n"
                         f"Итого <b>{len(c['строки'])} позиций</b>. Проводим?",
                   inline=[[{"text": f"✅ Провести {len(c['строки'])}",
                             "callback_data": f"gl:{arg}"},
                            {"text": "✖️ Отмена", "callback_data": f"no:{arg}"}]])

    if act == "ld":                                   # список: другая дата
        cur = date.fromisoformat(c["date"])
        нов = date.today() + timedelta(days=1) if cur == date.today() else date.today()
        with cappi.Syrve() as s:
            for r in c["строки"]:
                r["было"], r["dep"] = s.price_of(r["pid"], нов.isoformat())
        c["строки"] = [r for r in c["строки"] if r["dep"]]
        c["date"] = нов.isoformat()
        with _lock:
            _confirm[arg] = c
        return say(chat, f"Ок, тогда на <b>{нов:%d.%m}</b> — "
                         f"{len(c['строки'])} позиций.",
                   inline=[[{"text": f"✅ Провести {len(c['строки'])}",
                             "callback_data": f"gl:{arg}"},
                            {"text": "✖️ Отмена", "callback_data": f"no:{arg}"}]])

    if act == "go":
        try:
            doc = do_change(c)
            сейчас = c["date"] == date.today().isoformat()
            say(chat, f"✅ Приказ <b>№{doc['documentNumber']}</b> проведён\n"
                      f"{c['name']}: <b>{fmt(c['old'])} → {fmt(c['price'])} ₴</b> "
                      f"с {date.fromisoformat(c['date']):%d.%m}\n\n"
                      + ("<i>Цена уже в Syrve. Выгрузка на сайт идёт раз в "
                         "20 минут — слежу и напишу, как только встанет.</i>"
                         if сейчас else
                         f"<i>Проверю сайт и Glovo утром "
                         f"{date.fromisoformat(c['date']):%d.%m}.</i>"))
        except cappi.PriceOrderExists as e:
            other = date.fromisoformat(c["date"]) + timedelta(days=1)
            say(chat,
                f"⚠️ Не меняю: на {date.fromisoformat(e.date):%d.%m} по этой позиции "
                f"уже есть приказ <b>№{e.number}</b>.\n\n"
                f"Syrve не принимает второй приказ на ту же дату, а править "
                f"существующий бесполезно — в Syrve цена изменится, а до сайта "
                f"и Glovo не дойдёт.\n\n"
                f"Поставь на другую дату: <code>/set {c['code']} {fmt(c['price'])} "
                f"{other:%d.%m}</code> — или поправь приказ №{e.number} "
                f"в Syrve руками.")
        except Exception as e:
            say(chat, f"❌ Не получилось: {e}")


# ------------------------------------------------------------------ сообщения
# Текстовые команды. Смысл не в том, чтобы угадать все формулировки — это
# невозможно, — а в том, чтобы покрыть ходовые, а остальное записать в
# unknown.log и раз в пару дней разобрать. Порядок важен: первое совпадение
# выигрывает, поэтому узкие правила стоят выше широких.
ФРАЗЫ = [
    # ── показатели. Порядок важен: узкое выше широкого, иначе широкое
    # правило съедает уточнение. «итоги за вчера» должны дать ВЧЕРА, а не
    # сегодняшний незакрытый день.
    (r"^(за\s+)?позавчера", lambda chat, m, txt: cmd_report(
        chat, date.today() - timedelta(days=2), live=False)),
    # Уточнённые экраны со словом «вчера» — раньше их перехватывал отчёт.
    (r"^(причин\w*\s+отмен|отмен\w*)\s+(за\s+)?вчера",
     lambda chat, m, txt: cmd_cancels(chat, date.today() - timedelta(days=1))),
    (r"^(списан|удален)\w*\s+(за\s+)?вчера",
     lambda chat, m, txt: cmd_deletions(chat, date.today() - timedelta(days=1))),
    (r"(^|\s)(за\s+)?вчера\b", lambda chat, m, txt: cmd_report(
        chat, date.today() - timedelta(days=1), live=False)),
    (r"^(выручк|показател|как дела|что по деньгам|итог|сводк|результат)",
     lambda chat, m, txt: cmd_report(chat, None, live=True)),
    (r"^(выбер|выбрать день|календар|за день|какой день)",
     lambda chat, m, txt: cmd_pick_day(chat)),
    (r"^(за )?(\d+) дн", lambda chat, m, txt: cmd_report(
        chat, date.today() - timedelta(days=int(m.group(2))), live=False)),
    # Дата — только с ведущим нулём или явным «за»/годом, иначе «0.5» и
    # «1.5» (объём напитка) уходили в отчёт вместо поиска позиции.
    (r"^(за\s+)(\d{1,2})\.(\d{1,2})(\.(\d{4}))?$|^(\d{2})\.(\d{2})(\.\d{4})?$",
     lambda chat, m, txt: _отчёт_за_дату(chat, m)),
    (r"^(план|сколько нужно|сколько надо)", lambda chat, m, txt: cmd_plan(chat, "")),
    (r"(в работе|сейчас готов|активные заказ|что готовится)",
     lambda chat, m, txt: cmd_live(chat)),
    (r"(причин\w*\s+отмен|^отмен|сколько отмен)",
     lambda chat, m, txt: cmd_cancels(chat)),
    (r"^(списан|удален|что списал)", lambda chat, m, txt: cmd_deletions(chat)),
    (r"^(акци|скидк|что по акци)", lambda chat, m, txt: cmd_promo(chat)),
    (r"^(спец|спецпредлож)", lambda chat, m, txt: cmd_special(chat)),

    # цены
    (r"^(стоп|что в стопе|стоп.?лист)", lambda chat, m, txt: cmd_stoplist(chat)),
    (r"^(сверк|проверь цен|расхожден|сравни цен)", lambda chat, m, txt: cmd_check(chat)),
    (r"^(помен|измен|постав|обнов)\w*\s+цен\w*\s+(?:на\s+)?(.+?)\s+(?:на|=|до)\s+(\d+)",
     lambda chat, m, txt: команда_цены(chat, m.group(2), m.group(3))),
    (r"^(скольк[оа] стоит|цена|почём|почем|сколько за)\s+(.+)",
     lambda chat, m, txt: cmd_price(chat, m.group(2))),
    (r"^(найди|поиск|покажи)\s+(.+)", lambda chat, m, txt: cmd_price(chat, m.group(2))),
    (r"^(на проверке|что проверя|очеред)", lambda chat, m, txt: cmd_pending(chat)),

    # админское
    (r"^(связь|проверь подключ|healthcheck|что работает)",
     lambda chat, m, txt: cmd_healthcheck(chat)),
    (r"^(журнал|истори|кто мен)", lambda chat, m, txt: cmd_audit(chat)),
    (r"^(доступ|прав|кто может)", lambda chat, m, txt: cmd_access(chat)),
    (r"^(джарвис|jarvis)\b", lambda chat, m, txt: помощь(chat)),
    (r"^(помощ|что умеешь|команды|help|что это|что ты|как польз)",
     lambda chat, m, txt: помощь(chat)),

    # то, чего ещё нет — честно говорим, а не молчим
    (r"^(жалоб|негатив|отзыв)", lambda chat, m, txt: cmd_complaints(chat)),
    (r"^(джамшут|dzhamshut)", lambda chat, m, txt: cmd_jam_state(chat)),
    (r"^(зон|закрыт)", lambda chat, m, txt: cmd_zones(chat)),
]


def команда_цены(chat, что, цена):
    """«поменяй цену садочок на 46» — находим позицию и предлагаем подтвердить."""
    hits = find(что)
    if not hits:
        return say(chat, f"Не нашёл: <b>{что}</b>")
    if len(hits) > 1:
        return say(chat, f"Нашёл {len(hits)} — уточни, какую менять:", inline=[
            [{"text": f"{fmt(p['price'])} ₴ · {p['name'][:32]}",
              "callback_data": f"ed:{code}"}] for code, p in hits[:12]])
    return prepare(chat, hits[0][0], float(цена), _default_date(), "текст")


ДНИ_НЕДЕЛИ = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


# Период — одной строкой кнопок на каждом экране с данными. До этого
# фильтр по дате был у одного экрана из четырнадцати: списания за
# прошлый вторник посмотреть было негде.
ЭКРАНЫ_ДНЯ = {}          # код → функция(chat, day); заполняется ниже, после определений


def шапка(значок, название, день=None):
    """Заголовок экрана в языке отчётов: значок, название, дата.

    До 13.09.2026 у каждого экрана была своя форма заголовка, и переход
    между ними читался как переход между разными программами. Форма
    отчёта, которую задал заказчик, — теперь форма всех дневных экранов.
    """
    строка = f"{значок} <b>{название.upper()}</b>"
    if день is not None:
        строка += f" · {день:%d.%m}"
    return [строка, ""]


def _период(код, day, окно=False):
    """Кнопки периода: сегодня · вчера · позавчера · другой день.

    `окно=True` добавляет ряд «за 7 / 30 дней»: у спецпредложения и акций
    один день ничего не говорит — позиция может не продаться сегодня и
    прекрасно идти всю неделю.
    """
    day = day or date.today()
    ряд = []
    for i, подпись in ((0, "сегодня"), (1, "вчера"), (2, "позавчера")):
        d = date.today() - timedelta(days=i)
        текст = f"• {подпись}" if d == day else подпись
        ряд.append({"text": текст, "callback_data": f"пр:{код}:{d.isoformat()}"})
    ряды = [ряд, [{"text": "📅 другой день", "callback_data": f"пк:{код}:0"}]]
    if окно:
        ряды.append([{"text": f"📆 {n} дней", "callback_data": f"по:{код}:{n}"}
                     for n in (7, 30)])
    return ряды


def _дни(код, дней):
    """Кнопки окна для экранов «за N дней»."""
    return [[{"text": (f"• {n} дн" if n == дней else f"{n} дн"),
              "callback_data": f"пд:{код}:{n}"} for n in (7, 14, 30)]]


def _печатает(chat):
    """«Печатает…» вместо отдельного сообщения «Считаю…».

    Восемь экранов из тридцати девяти отвечали двумя сообщениями: сначала
    «Считаю…», потом результат. Индикатор набора даёт то же ощущение
    «бот живой», не засоряя чат.
    """
    try:
        tg("sendChatAction", chat_id=chat, action="typing")
    except Exception:
        pass


def cmd_pick_day(chat, сдвиг=0, код="отч"):
    """Выбор дня для отчёта. Кнопками, потому что дату руками набирают с
    опечатками, а формат каждый раз вспоминают заново."""
    кнопки, ряд = [], []
    for i in range(сдвиг, сдвиг + 14):
        d = date.today() - timedelta(days=i)
        подпись = ("сегодня" if i == 0 else "вчера" if i == 1
                   else f"{d:%d.%m} {ДНИ_НЕДЕЛИ[d.weekday()]}")
        ряд.append({"text": подпись, "callback_data": f"пр:{код}:{d.isoformat()}"})
        if len(ряд) == 3:
            кнопки.append(ряд); ряд = []
    if ряд:
        кнопки.append(ряд)
    кнопки.append([{"text": "← ещё раньше", "callback_data": f"пк:{код}:{сдвиг + 14}"}])
    say(chat, "За какой день?", inline=кнопки)


def cmd_complaints(chat, day=None):
    day = day or date.today()
    try:
        ж = report.complaints(day)
    except cappi.ВнешнийСбой as e:
        return say(chat, f"😠 Жалобы · {day:%d.%m}\nLoopa не отвечает: {э(str(e))}",
                   inline=_период("жал", day))
    if ж is None:
        return say(chat, "Loopa не настроена — нет LOOPA_TOKEN.")
    строки = [f"<b>Жалобы · {day:%d.%m}</b>"]
    if not ж["жалоб"]:
        строки.append("Жалоб нет" + (f" · отзывов {ж['отзывов']}" if ж["отзывов"] else ""))
        return say(chat, "\n".join(строки), inline=_период("жал", day))
    крит = ж["срочность"].get("critical", 0) + ж["срочность"].get("high", 0)
    строки.append(f"<b>{ж['жалоб']}</b>" + (f" из {ж['отзывов']} отзывов" if ж["отзывов"] else "")
                  + (f" · срочных {крит}" if крит else ""))
    for p, n in sorted(ж["по_поводам"].items(), key=lambda x: -x[1]):
        строки.append(f"    {report.повод_по_русски(p)} {n}")
    if len(ж["по_точкам"]) > 1:
        строки.append(" · ".join(f"{т} {n}" for т, n in sorted(ж["по_точкам"].items(), key=lambda x: -x[1])))
    say(chat, "\n".join(строки), inline=_период("жал", day))


def cmd_zones(chat, day=None):
    day = day or date.today()
    строки = [f"<b>Зоны · {day:%d.%m}</b>"]
    try:
        закрыты = jamshut.закрытые()
        if закрыты:
            зоны = jamshut.справочник_зон()
            строки.append(f"🔴 Сейчас закрыто <b>{len(закрыты)}</b>: "
                          + ", ".join((зоны.get(z) or {}).get("name", str(z)) for z in закрыты))
        else:
            строки.append("🟢 Сейчас все открыты")
    except Exception:
        строки.append("Состояние сейчас недоступно")
    з = webhook.zones_summary(day)
    if not з["закрытий"]:
        строки.append("За день не закрывали")
    else:
        строки.append(f"За день закрывали <b>{report.счёт(з['закрытий'], 'раз', 'раза', 'раз')}</b> · "
                      f"{з['минут'] / 60:.1f} ч")
        for район, r in sorted(з["по_районам"].items(), key=lambda x: -x[1]["минут"]):
            строки.append(f"    {район} {r['раз']} · {r['минут']:.0f} мин")
        if з["ещё_закрыты"]:
            строки.append(f"    {з['ещё_закрыты']} ещё закрыты — время по заявке, не по факту")
    say(chat, "\n".join(строки), inline=_период("зон", day))


def cmd_live(chat):
    """Только живые заказы — без остального отчёта, когда спрашивают про них."""
    ж = report.live_orders()
    if not ж["в_работе"]:
        return say(chat, "\n".join(шапка("🚚", "в работе", date.today())
                                   + ["🟢 сейчас ничего не готовится"]))
    m = report.money

    def разбивка(статусы, суммы):
        пары = []
        for st, n in sorted(статусы.items(), key=lambda x: -x[1]):
            if st not in report.В_РАБОТЕ:
                continue
            сумма = (суммы or {}).get(st) or 0
            имя = report.статус(st)
            пары.append((имя[:1].upper() + имя[1:],
                         f"{n}" + (f" · {m(сумма)} ₴" if сумма else "")))
        return report.ветки(пары) if пары else []

    строки = шапка("🚚", "в работе", date.today())
    строки.append(f"<b>Всего</b> · "
                  f"<b>{report.счёт(ж['в_работе'], 'заказ', 'заказа', 'заказов')}</b>"
                  f" · <b>{m(ж.get('сумма_в_работе', 0))} ₴</b>")
    строки += разбивка(ж["статусы"], ж.get("суммы"))
    # По филиалам — отдельными блоками: «где именно встало» без этого не
    # виден, а решения по кухням разные.
    н = настройки.мои(chat)
    своя = lambda т: н["точка"] not in (None, "обе") and т == н["точка"]
    точки = sorted((ж.get("точки") or {}).items(),
                   key=lambda x: (not своя(x[0]), -x[1]["в_работе"]))
    for т, v in точки:
        строки += ["", f"{f'<b>{т}</b>' if своя(т) else т} · "
                       f"<b>{report.счёт(v['в_работе'], 'заказ', 'заказа', 'заказов')}"
                       f"</b> · {m(v['сумма'])} ₴"]
        строки += разбивка(v["статусы"], v["суммы"])
    say(chat, "\n".join(строки))


def cmd_cancels(chat, day=None):
    day = day or date.today()
    with cappi.Syrve() as s:
        причины = report._причины_отмен(s, day)
        уд = report.removals(s, day)
    от, переносы = report.cancels(s, day, причины), report.transfers(s, day, причины)
    m = report.money
    строки = шапка("❌", "отмены", day)
    if от:
        всего_отмен = sum(от.values())
        строки.append(f"🔴 <b>{report.счёт(всего_отмен, 'заказ', 'заказа', 'заказов')}</b>")
        строки += report.ветки([(э(п[:1].upper() + п[1:].lower()), str(n))
                                for п, n in sorted(от.items(), key=lambda x: -x[1])])
    else:
        строки.append("🟢 отмен нет")
    # Перенос на другой филиал — не отмена: заказ живёт дальше у соседа.
    if переносы:
        строки.append(f"↪ перенесено на другой филиал · {переносы}")
    if уд:
        всего = sum(v["штук"] for v in уд.values())
        зак = sum(v.get("заказов", 0) for v in уд.values())
        строки += ["", "🗑 <b>УДАЛЕНИЯ</b>",
                   f"<b>{report.счёт(всего, 'блюдо', 'блюда', 'блюд')}</b> · "
                   f"{report.счёт(зак, 'заказ', 'заказа', 'заказов')}"]
        пары = []
        for п, v in sorted(уд.items(), key=lambda x: -x[1]["штук"]):
            комм = next(iter(sorted((v.get("комментарии") or {}).items(),
                                    key=lambda x: -x[1])), (None,))[0]
            пары.append((э(п[:1].upper() + п[1:].lower()),
                         f"{v['штук']:.0f}"
                         + (f" · {m(v['сумма'])} ₴" if v["сумма"] else "")
                         + (f" — «{э(комм[:40])}»" if комм else "")))
        строки += report.ветки(пары)
    say(chat, "\n".join(строки), inline=_период("отм", day))


def cmd_mono(chat, day=None):
    """Сверка онлайн-оплат mono с заказами Syrve за день.

    По умолчанию — вчера: сегодняшний день ещё идёт, и заказ, оплаченный
    минуту назад, может не успеть доехать до Syrve. Показываем итог и
    только расхождения — полный список сошедшихся никому не нужен.
    """
    if not access.можно(chat, "оплаты"):
        return say(chat, "Сверка оплат — это деньги, нужен доступ к "
                         "онлайн-оплатам. У тебя его нет.")
    day = day or date.today() - timedelta(days=1)
    _печатает(chat)
    try:
        строки = mono.день(day)
    except mono.СлишкомСтаро as e:
        return say(chat, f"💳 {э(e)}", inline=_кнопки_оплат(day))
    say(chat, mono.описать(day, day + timedelta(days=1), строки, э=э),
        inline=_кнопки_оплат(day))


def _кнопки_оплат(day):
    """Дни — как у всех экранов, и переход к месяцу этого дня."""
    return _период("моно", day) + [[{"text": "💳 За месяц",
                                     "callback_data": f"мм:{day:%Y-%m}"}]]


# Карточек за месяц может быть много, а сообщение режется по строкам —
# посреди цитаты. Показываем последние, остальные лежат в таблице.
КАРТОЧЕК_ЗА_МЕСЯЦ = 20


_ИМЯ_МЕСЯЦА = ("", "январь", "февраль", "март", "апрель", "май", "июнь", "июль",
          "август", "сентябрь", "октябрь", "ноябрь", "декабрь")


def _месяц_из(текст):
    try:
        г, м = (int(x) for x in str(текст).split("-"))
        return date(г, м, 1)
    except (TypeError, ValueError):
        return None


def _кнопки_месяца(м):
    пред = (м - timedelta(days=1)).replace(day=1)
    след = (м + timedelta(days=32)).replace(day=1)
    ряд = [{"text": f"◀️ {_ИМЯ_МЕСЯЦА[пред.month]}", "callback_data": f"мм:{пред:%Y-%m}"}]
    if след <= date.today():
        ряд.append({"text": f"{_ИМЯ_МЕСЯЦА[след.month]} ▶️", "callback_data": f"мм:{след:%Y-%m}"})
    return [ряд, [{"text": "📎 Excel за месяц", "callback_data": f"мф:{м:%Y-%m}"}]]


def cmd_mono_месяц(chat, м=None):
    """Онлайн-оплаты за месяц — из сохранённых дней.

    Cloud помнит заказы неделю, поэтому месяц собирается не запросом, а
    из истории, которую бот пишет каждое утро. Дни, которых в истории
    нет, называем прямо — иначе сумма за месяц тихо врала бы.
    """
    if not access.можно(chat, "оплаты"):
        return say(chat, "Сверка оплат — это деньги, нужен доступ к "
                         "онлайн-оплатам. У тебя его нет.")
    м = (м or date.today()).replace(day=1)
    _печатает(chat)
    if м.year == date.today().year and м.month == date.today().month:
        try:
            mono.досохранить()       # чтобы последние дни были в истории
        except Exception:
            traceback.print_exc()
    строки, пропущены = mono.месяц(м.year, м.month)
    заголовок = f"💳 Онлайн-оплаты · {_ИМЯ_МЕСЯЦА[м.month]} {м.year}"
    хвост = ""
    if пропущены:
        хвост = (f"\n<i>Нет в истории: {', '.join(f'{д:%d.%m}' for д in пропущены[:10])}"
                 + (f" и ещё {len(пропущены) - 10}" if len(пропущены) > 10 else "")
                 + ". Syrve Cloud помнит заказы неделю — эти дни уже не сверить.</i>")
    if not строки:
        out = [заголовок, "", "За этот месяц сохранённых сверок нет."]
    else:
        # Хвост про пропущенные дни тоже занимает экран — пусть сводка о
        # нём знает и уберёт столько ранних карточек, сколько нужно.
        out = [mono.сводка(заголовок, строки, э, с_датой=True,
                           карточек=КАРТОЧЕК_ЗА_МЕСЯЦ,
                           запас=len(re.sub(r"<[^>]+>", "", хвост)) + 1)]
    if хвост:
        out.append(хвост)
    say(chat, "\n".join(out), inline=_кнопки_месяца(м))


def cmd_mono_файл(chat, м):
    if not access.можно(chat, "оплаты"):
        return say(chat, "Нужен доступ к онлайн-оплатам.")
    строки, _ = mono.месяц(м.year, м.month)
    if not строки:
        return say(chat, "За этот месяц сохранённых сверок нет.")
    tg_файл(chat, f"mono-{м:%Y-%m}.xlsx", mono.в_xlsx(строки),
            f"Онлайн-оплаты mono ↔ Syrve, {_ИМЯ_МЕСЯЦА[м.month]} {м.year}", тип=XLSX)


def _отказ(m, текст):
    """Кто стучался без доступа.

    Бот отвечает «нет доступа» и забывал об этом. Между «человек ошибся
    ботом» и «кто-то методично подбирается к смене цен» разница только в
    том, повторяется ли попытка, — а без записи этого не увидеть.
    Первую попытку от нового человека показываем админам сразу.
    """
    f = m.get("from") or {}
    uid = f.get("id")
    кто = "@" + f["username"] if f.get("username") else (f.get("first_name") or "—")
    новый = True
    try:
        новый = not any(f"\t{uid}\t" in s for s in open(DENIED))
    except FileNotFoundError:
        pass
    with open(DENIED, "a") as файл:
        файл.write(f"{datetime.now():%Y-%m-%d %H:%M}\t{uid}\t{кто}\t{текст[:120]}\n")
    if новый:
        for admin in (int(u) for u, v in access.все().items()
                      if v.get("роль") == "админ"):
            try:
                say(admin, f"🔐 <b>Попытка входа без доступа</b>\n"
                           f"{кто} · <code>{uid}</code>\n"
                           f"написал: <i>{текст[:80]}</i>\n\n"
                           f"Выдать доступ — пришли <code>{uid}</code>.")
            except Exception:
                pass


def cmd_denied(chat, n=30):
    """Журнал отказов — кто пробовал войти."""
    if not access.можно(chat, "админка"):
        return say(chat, "Журнал отказов — админский экран.")
    try:
        строки = open(DENIED).read().strip().splitlines()
    except FileNotFoundError:
        строки = []
    if not строки:
        return say(chat, "🔐 Попыток входа без доступа не было.")
    from collections import Counter
    люди = Counter(s.split("\t")[1] for s in строки if "\t" in s)
    out = [f"🔐 <b>Попытки входа без доступа: {len(строки)}</b>",
           f"разных людей: {len(люди)}", ""]
    for s in строки[-n:]:
        ч = s.split("\t")
        if len(ч) >= 4:
            out.append(f"  <code>{ч[0][5:]}</code> {ч[2]} · <code>{ч[1]}</code>"
                       f"\n      <i>{ч[3][:60]}</i>")
    повторные = [(u, c) for u, c in люди.most_common() if c > 2]
    if повторные:
        out += ["", "<b>Стучались настойчиво</b>"]
        out += [f"  <code>{u}</code> — {c} раз" for u, c in повторные]
    say(chat, "\n".join(out))


def не_понял(chat, текст, кто):
    """Записываем непонятое — это материал для ревизии, а не мусор."""
    with open(UNKNOWN, "a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M}\t{кто}\t{текст[:200]}\n")
    bugs.записать("непонял", текст[:200], где="свободный текст", кто=кто)


def cmd_unknown(chat, n=25):
    """Что бот не понял — экран для ревизии раз в пару дней."""
    try:
        строки = open(UNKNOWN).read().strip().splitlines()
    except FileNotFoundError:
        строки = []
    if not строки:
        return say(chat, "Непонятых запросов нет — всё, что писали, бот разобрал.")
    from collections import Counter
    тексты = Counter(s.split("\t")[-1].strip().lower() for s in строки)
    out = [f"<b>Непонятые запросы</b> — всего {len(строки)}", ""]
    for текст, раз in тексты.most_common(n):
        out.append(f"  <code>{текст[:60]}</code>" + (f"  ×{раз}" if раз > 1 else ""))
    out += ["", "<i>Разберём на ревизии: что из этого стоит добавить командой.</i>"]
    say(chat, "\n".join(out))


def открыть(chat, модуль, текст, затем=None):
    """Вход в модуль. Если у модуля есть главный экран — показываем его
    сразу: нажатие, после которого видна только подпись к кнопке, —
    потерянное нажатие."""
    _menu[chat] = модуль
    if затем:
        _печатает(chat)
        _ждут_клавиатуру.add(chat)
        try:
            return затем(chat)
        finally:
            # Экран мог ничего не отправить (ошибка, пустой ответ) — тогда
            # клавиатуру всё равно надо отдать, иначе человек застрянет.
            if chat in _ждут_клавиатуру:
                _ждут_клавиатуру.discard(chat)
                say(chat, f"<b>{модуль.capitalize()}</b>")
    say(chat, текст)


ДНИ_НЕДЕЛИ = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


# ------------------------------------------------------------------ продажи
# ------------------------------------------------------------------ Джамшут
def cmd_jam_state(chat):
    if not jamshut.настроен():
        return say(chat, "Джамшут не настроен — нет JAMSHUT_URL или токена.")
    try:
        st = jamshut.состояние()
        закрыты = jamshut.закрытые()
    except Exception as e:
        return say(chat, f"Джамшут не отвечает: {э(str(e)[:80])}")
    когда = (st.get("at") or "")[11:16]
    if not закрыты:
        return say(chat, f"<b>Зоны</b> · 🟢 все открыты" + (f" · {когда}" if когда else ""))
    try:
        зоны = jamshut.справочник_зон()
    except Exception:
        зоны = {}
    строки = [f"<b>Зоны</b> · 🔴 закрыто <b>{len(закрыты)}</b>" + (f" · {когда}" if когда else "")]
    for z in закрыты:
        з = зоны.get(z) or {}
        строки.append(f"    {э(з.get('name', f'зона {z}'))}" + (f" · {э(з['district'])}" if з.get("district") else ""))
    say(chat, "\n".join(строки))


def cmd_jam_close(chat):
    """Выбор зоны для закрытия. Кнопками: номера зон никто не помнит."""
    if not access.можно(chat, "зоны"):
        return say(chat, "Управлять зонами может оператор или админ.")
    try:
        зоны = jamshut.справочник_зон()
        закрыты = set(jamshut.закрытые())
    except Exception as e:
        return say(chat, f"Джамшут не отвечает: {str(e)[:120]}")
    свободные = [(i, z) for i, z in sorted(зоны.items()) if i not in закрыты]
    # Две зоны с одним названием («Фіолетова зона Котовського» — id 17 и
    # 19) на кнопках неразличимы. Дописываем номер тем, у кого есть тёзка.
    имена = [z.get("name") for _, z in свободные]
    for i, z in свободные:
        if имена.count(z.get("name")) > 1:
            z["name"] = f"{z.get('name')} #{i}"
    if not свободные:
        return say(chat, "Все зоны уже закрыты.")
    say(chat, "Какую зону закрыть?", inline=[
        [{"text": f"{z['name']} · {z.get('district', '')}",
          "callback_data": f"zc:{i}"}] for i, z in свободные])


def cmd_jam_open(chat):
    """Открыть обратно — только из тех, что закрыты."""
    if not access.можно(chat, "зоны"):
        return say(chat, "Управлять зонами может оператор или админ.")
    try:
        зоны = jamshut.справочник_зон()
        закрыты = jamshut.закрытые()
    except Exception as e:
        return say(chat, f"Джамшут не отвечает: {str(e)[:120]}")
    if not закрыты:
        return say(chat, "🟢 Сейчас все зоны открыты — открывать нечего.")
    say(chat, "Какую зону открыть?", inline=[
        [{"text": (зоны.get(i) or {}).get("name", f"зона {i}"),
          "callback_data": f"zo:{i}"}] for i in закрыты])


def cmd_jam_history(chat, дней=7):
    _печатает(chat)
    try:
        события, пропуски = jamshut.история(дней)
    except Exception as e:
        return say(chat, f"Джамшут не отвечает: {э(str(e)[:80])}")
    строки = [f"<b>История зон · {дней} дн</b>"]
    if not события:
        строки.append("Событий нет" if not пропуски else f"Не прочитал {len(пропуски)} кусков — событий может быть больше")
        return say(chat, "\n".join(строки), inline=_дни("ист", дней))
    строки.append(f"<b>{len(события)}</b> событий")
    for e in sorted(события, key=lambda x: x.get("at", ""), reverse=True)[:15]:
        знак = "закрыл" if e.get("event") == "zone.close" else "открыл"
        когда = (e.get("at") or "")[5:16].replace("T", " ").replace("-", ".")
        кто = "авто" if (e.get("auto") or e.get("source") == "bot") else (e.get("actor") or "—")
        район = e.get("district") or e.get("branch") or (
            склонение(len(e.get("zone_ids") or []), "зону", "зоны", "зон") if e.get("zone_ids") else "")
        строки.append(f"    {когда} {знак} {э(район)} · {э(кто)}"
                      + (f" · {e['duration_min']} мин" if e.get("duration_min") else ""))
    if пропуски:
        строки.append(f"Не прочитал {len(пропуски)} кусков — показано не всё")
    say(chat, "\n".join(строки), inline=_дни("ист", дней))


def cmd_jam_who(chat, дней=7):
    _печатает(chat)
    try:
        с = jamshut.сводка(дней)
    except Exception as e:
        return say(chat, f"Джамшут не отвечает: {э(str(e)[:80])}")
    строки = [f"<b>Кто закрывал · {дней} дн</b>"]
    if not с["закрытий"]:
        strings = строки + ["Зоны не закрывали"]
        return say(chat, "\n".join(strings), inline=_дни("кто", дней))
    строки.append(f"<b>{с['закрытий']}</b> закрытий · {с['минут'] / 60:.1f} ч"
                  + (f" · авто {с['авто']}" if с["авто"] else ""))
    строки.append("    " + " · ".join(f"{э(к)} {n}" for к, n in sorted(с["по_людям"].items(), key=lambda x: -x[1])))
    строки.append("    " + " · ".join(f"{э(р)} {n}" for р, n in sorted(с["по_районам"].items(), key=lambda x: -x[1])))
    if с.get("пропуски"):
        строки.append(f"Не прочитал {len(с['пропуски'])} кусков — цифры неполные")
    say(chat, "\n".join(строки), inline=_дни("кто", дней))


def cmd_jam_health(chat):
    строки = ["<b>Джамшут</b>"]
    try:
        h = jamshut.здоровье()
        строки.append(("🟢 жив" if h.get("ok") else "🔴 не отвечает") + f" · {э(h.get('service', '?'))}")
    except Exception as e:
        строки.append(f"🔴 не отвечает · {э(str(e)[:60])}")
    умеет = ["зоны: состояние, история"]
    умеет.append("закрыть и открыть" if jamshut.можно_управлять() else "закрыть/открыть — нет ключа")
    умеет.append("непогода" if jamshut.умеет("/weather/state") else "непогода — ручки нет")
    строки.append("    " + " · ".join(умеет))
    say(chat, "\n".join(строки))


def cmd_stoplist(chat):
    """Что сейчас в стопе, с кнопкой снять по каждой позиции."""
    try:
        позиции = stoplist.список()
    except Exception as e:
        return say(chat, f"Стоп-лист недоступен: {str(e)[:120]}")
    if not позиции:
        return say(chat, "\n".join(шапка("🛑", "стоп-лист") + ["🟢 пуст"]))
    потери = sum(п["цена"] or 0 for п in позиции)
    # Одна позиция — одна строка, даже если она в стопе на обеих точках:
    # десерты по два раза подряд читаются как ошибка. Точки — в едином
    # написании, а не как их назвал Syrve.
    точка_ = lambda имя: report.ТОЧКИ.get(имя, report.ТОЧКИ.get(f"Зал {имя}", имя))
    сгруппировано = {}
    for п in позиции:
        г = сгруппировано.setdefault(п["название"], {"цена": п["цена"], "где": []})
        г["где"].append((точка_(п["точка"]), п))
    строки = шапка("🛑", "стоп-лист")
    строки.append(f"🔴 <b>{report.счёт(len(сгруппировано), 'позиция', 'позиции', 'позиций')}"
                  f"</b> · <b>{report.money(потери)} ₴</b> не продаётся")
    строки.append("")
    кнопки = []
    for имя, г in list(сгруппировано.items())[:20]:
        где = ", ".join(sorted({т for т, _ in г["где"]}))
        # В Syrve у части названий хвостовой пробел — «Десерт Кокос  · 289»
        # читается как опечатка бота, а не как данные склада.
        строки.append(f"{э(имя.strip()[:34])} · "
                      f"{report.money(г['цена'] or 0)} ₴ · {где}")
        if access.можно(chat, "цены") and len(кнопки) < 12:
            for т, п in г["где"]:
                кнопки.append([{"text": f"▶️ {имя[:22]} · {т[:3]}",
                                "callback_data": f"sr:{ссылка(п['productId'], п['terminalGroupId'])}"}])
    if len(сгруппировано) > 20:
        строки.append(f"  <i>…и ещё {len(сгруппировано) - 20}</i>")
    if access.можно(chat, "цены") and len(кнопки) >= 12:
        строки.append("снять остальные — через поиск позиции")
    say(chat, "\n".join(строки), inline=кнопки[:12] or None)


def cmd_deletions(chat, day=None):
    """Списания за счёт компании. Плановый маркетинг — не потеря."""
    day = day or date.today()
    with cappi.Syrve() as s:
        сп = report.deletions(s, day)
    m = report.money
    строки = шапка("🗑", "списания", day)
    сп = [x for x in сп if x["сумма"] > 0]
    if not сп:
        return say(chat, "\n".join(строки + ["🟢 списаний за счёт компании нет"]),
                   inline=_период("спис", day))
    строки.append(f"<b>{report.счёт(len(сп), 'позиция', 'позиции', 'позиций')}</b>"
                  f" · <b>{m(sum(x['сумма'] for x in сп))} ₴</b>")
    по_причинам = {}
    for x in сп:
        r = по_причинам.setdefault(x["причина"], {"раз": 0, "сумма": 0})
        r["раз"] += 1; r["сумма"] += x["сумма"]
    строки += report.ветки([
        (э(причина[:34]), f"{r['раз']} · {m(r['сумма'])} ₴")
        for причина, r in sorted(по_причинам.items(), key=lambda x: -x[1]["сумма"])])
    строки += ["", "<b>Крупнейшие</b>"]
    for x in sorted(сп, key=lambda x: -x["сумма"])[:12]:
        кто = re.sub(r"\s*[(,].*$", "", x["кто"]).strip()[:22]
        зал = report.ТОЧКИ.get(x["зал"], x["зал"])
        строки.append(f"{э(x['блюдо'][:30])} — <b>{m(x['сумма'])} ₴</b> · чек {x['чек']} · {зал} · {э(кто)}")
    say(chat, "\n".join(строки), inline=_период("спис", day))


ПОКАЗЫВАТЬ_ПОЗИЦИЙ = 8      # дальше — «…и ещё N на X ₴», чтобы экран читался


def _текст_позиций(day, позиции, заголовок, по=None):
    """Сводка по списку позиций. Возвращает текст, не отправляет.

    Отдельно от отправки, потому что этот же текст возвращается правкой
    сообщения, когда человек выходит из режима удаления.
    """
    with cappi.Syrve() as s:
        св = promo.сводка(s, day, позиции, по)
    m = report.money
    когда = f"{day:%d.%m}" if not по or по == day else f"{day:%d.%m}–{по:%d.%m}"
    строки = [f"<b>{заголовок} · {когда}</b>",
              f"<b>{m(св['сумма'])} ₴</b> · {св['штук']:.0f} шт · {св['доля']:.0f}% выручки"]
    продавались = [x for x in св["позиции"] if x["штук"]]
    for x in продавались[:ПОКАЗЫВАТЬ_ПОЗИЦИЙ]:
        скидка = f" · −{x['процент']:.0f}%" if x.get("процент") else ""
        строки.append(f"    {э(x['название'][:28])} {x['штук']:.0f} · {m(x['сумма'])} ₴{скидка}")
    # Скрытое называем суммой, а не числом строк: спрятать слагаемые под
    # итогом нельзя, но перечислять все двадцать — тот самый длинный экран.
    хвост = продавались[ПОКАЗЫВАТЬ_ПОЗИЦИЙ:]
    if хвост:
        строки.append(f"    <i>…и ещё {len(хвост)} на {m(sum(x['сумма'] for x in хвост))} ₴</i>")
    if св["не_продавались"]:
        имена = " · ".join(э(x["название"][:22]) for x in св["не_продавались"][:4])
        ещё = len(св["не_продавались"]) - 4
        строки.append(f"Без продаж <b>{len(св['не_продавались'])}</b> из "
                      f"{len(св['позиции'])} · {имена}"
                      + (f" · ещё {ещё}" if ещё > 0 else ""))
    return "\n".join(строки)


def _сводка_позиций(chat, day, позиции, заголовок, пусто, inline=None, по=None):
    if not позиции:
        return say(chat, пусто, inline=inline)
    _печатает(chat)
    say(chat, _текст_позиций(day, позиции, заголовок, по), inline=inline)


def cmd_promo(chat, day=None, по=None):
    """Акционные — те, у кого на сайте перечёркнута старая цена."""
    try:
        позиции = promo.акционные()
    except Exception as e:
        return say(chat, f"Не смог прочитать сайт: {str(e)[:100]}")
    day = day or date.today()
    _сводка_позиций(chat, day, позиции,
                    "Акции",
                    "<b>Акции</b> · на сайте нет позиций со скидкой",
                    inline=_период("акц", day, окно=True), по=по)


def cmd_special(chat, day=None, по=None):
    """Спецпредложение — ручной список артикулов."""
    d = promo.спецпредложения()
    day = day or date.today()
    if not d:
        if access.можно(chat, "цены"):
            _await[chat] = {"what": "special"}
            return say(chat, "Спецпредложение пустое.\n\n"
                             "Пришли артикул — добавлю. Например <code>03275</code>.\n"
                             "<i>Можно несколько сразу — в столбик или через пробел. "
                             "С пометкой: 03275 новинка сентября</i>")
        return say(chat, "Спецпредложение пустое.")
    позиции = [{"код": к, "название": v["название"], "guid": v.get("guid")}
               for к, v in d.items()]
    кнопки = _период("спец", day, окно=True)
    if access.можно(chat, "цены"):
        # Ждём артикул и когда список не пуст: раньше мастер открывался
        # только на пустом списке, и присланный код молча пропадал
        # (24.09.2026 — три артикула подряд без единого ответа).
        _await[chat] = {"what": "special"}
        кнопки = кнопки + [[{"text": "➕ добавить", "callback_data": "дб:спец"},
                            {"text": "🗑 убрать", "callback_data": f"ус:{day:%Y-%m-%d}"}]]
    _сводка_позиций(chat, day, позиции, "⭐ Спецпредложение", "",
                    inline=кнопки, по=по)


def _спец_удаление(q, убрано=None):
    """Режим удаления — в том же сообщении, а не новым списком.

    Позиции по две в ряд: девятнадцать кнопок в столбик занимали экран
    целиком, и после удаления список оставался со старыми кнопками.
    """
    d = promo.спецпредложения()
    строки = ["🗑 <b>Убрать из спецпредложения</b>"]
    if убрано:
        строки.append(f"Убрано: <b>{э(убрано)}</b>")
    строки.append(f"<i>Осталось {report.счёт(len(d), 'позиция', 'позиции', 'позиций')}.</i>"
                  if d else "<i>Список пуст.</i>")
    ряды, ряд = [], []
    for к, v in d.items():
        ряд.append({"text": f"{к} · {v['название'][:18]}", "callback_data": f"sx:{к}"})
        if len(ряд) == 2:
            ряды.append(ряд); ряд = []
    if ряд:
        ряды.append(ряд)
    ряды.append([{"text": "◀️ назад", "callback_data": "ун:спец"}])
    правка(q, "\n".join(строки), inline=ряды)


КОД_АРТИКУЛА = re.compile(r"^\d{3,6}$")


def cmd_special_add(chat, args):
    if not access.можно(chat, "цены"):
        return say(chat, "Менять спецпредложение может оператор или админ.")
    if not args:
        return say(chat, "Формат: <code>/special 03275</code>\n"
                         "С пометкой: <code>/special 03275 новинка сентября</code>")
    # Несколько артикулов за раз: люди присылают их столбиком, и разбирать
    # только первый значит молча потерять остальные.
    коды = [a for a in args if КОД_АРТИКУЛА.match(a.strip())]
    if len(коды) > 1:
        добавлено, беды = [], []
        for к in коды:
            try:
                добавлено.append(promo.добавить_спец(к, None)["название"])
            except promo.НетТакогоАртикула:
                беды.append(к)
        строки = []
        if добавлено:
            строки.append(f"⭐ Добавлено: <b>{len(добавлено)}</b>")
            строки += [f"    {э(н)}" for н in добавлено]
        if беды:
            строки.append(f"❌ Нет в меню: {', '.join(беды)}")
        _await[chat] = {"what": "special"}
        return say(chat, "\n".join(строки))
    код = re.sub(r"\D", "", args[0])
    try:
        v = promo.добавить_спец(код, " ".join(args[1:]) or None)
    except promo.НетТакогоАртикула:
        _await[chat] = {"what": "special"}
        соседи = sorted(c for c, _ in find(код[:3]) if c)[:6] if len(код) >= 3 else []
        подсказка = ("\n<i>Рядом есть: " + ", ".join(соседи) + "</i>") if соседи else ""
        return say(chat, f"❌ Артикула <b>{код}</b> в меню нет.{подсказка}\n\n"
                         f"Пришли другой или найди позицию по названию "
                         f"через «🔍 Найти позицию» — там будет её артикул.")
    say(chat, f"⭐ Добавлено в спецпредложение:\n<b>{v['название']}</b>"
              + (f"\n<i>{v['комментарий']}</i>" if v.get("комментарий") else ""))


# ----------------------------------------------------------------- персонал
def cmd_shift(chat, day=None, поимённо=False):
    """Смена: люди, часы, выручка на час — по точкам."""
    day = day or date.today()
    with cappi.Syrve() as s:
        см = report.attendance(s, day)
        пиу = report.выручка_пиу(s, day, day)
    if not см["часов"]:
        return say(chat, f"<b>Смена · {day:%d.%m}</b>\nЗакрытых смен нет.",
                   inline=_период("смен", day))
    m = report.money
    выручка = пиу["всего"]
    строки = [f"<b>Смена · {day:%d.%m}</b>",
              f"<b>{см['людей']} чел</b> · {см['часов']:.0f} ч · {m(выручка / см['часов'])} ₴/час"]
    for филиал, ф in sorted(см["по_филиалам"].items(), key=lambda x: -x[1]["часов"]):
        в = пиу["точки"].get(филиал)
        роли = ", ".join(f"{р.lower().replace('администратор-кассир', 'админ')} {r['людей']}"
                         for р, r in sorted(ф["роли"].items(), key=lambda x: -x[1]["часов"]))
        строки.append(f"{филиал} <b>{ф['людей']} чел</b> · {ф['часов']:.0f} ч"
                      + (f" · {m(в / ф['часов'])} ₴/час" if в else ""))
        строки.append(f"    {роли}")
    if поимённо:
        строки.append("")
        текущий = None
        for ч in sorted(см["люди"], key=lambda ч: (ч["филиал"] or "яя", -ч["часов"])):
            ф = ч["филиал"] or "без филиала"
            if ф != текущий:
                строки.append(f"<b>{ф}</b>")
                текущий = ф
            имя = re.sub(r"\s*[(,].*$", "", ч["имя"]).strip()
            роль = ч["роль"].lower().replace("администратор-кассир", "админ")
            строки.append(f"    {э(имя[:26])} — {роль} · {ч['часов']:.1f} ч · {', '.join(ч['смены'][:2])}")
    if см["правки"]:
        строки.append(f"Правок задним числом <b>{len(см['правки'])}</b>")
    кнопка = "Скрыть имена" if поимённо else "Показать имена"
    say(chat, "\n".join(строки),
        inline=[[{"text": кнопка, "callback_data": f"см:{day.isoformat()}:{0 if поимённо else 1}"}]]
               + _период("смен", day))


МЕСЯЦЫ = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль",
          "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def cmd_процент(chat, месяц=None):
    """Процент кухни: 2% выручки точки, делённые по часам."""
    if not месяц:
        кнопки, ряд = [], []
        d = date.today().replace(day=1)
        for _ in range(6):
            ряд.append({"text": f"{МЕСЯЦЫ[d.month - 1][:3]} {d.year % 100}", "callback_data": f"pc:{d:%Y-%m}"})
            if len(ряд) == 3:
                кнопки.append(ряд); ряд = []
            d = (d - timedelta(days=1)).replace(day=1)
        if ряд:
            кнопки.append(ряд)
        return say(chat, "Процент кухни — за какой месяц?", inline=кнопки)
    day = дата_из_текста(f"{месяц}-15")
    if day is None:
        return say(chat, "Кнопка устарела — выбери месяц заново.")
    _печатает(chat)
    with cappi.Syrve() as s:
        r = kpi.процент_кухни(s, day)
    m = report.money
    строки = [f"<b>Процент кухни · {МЕСЯЦЫ[day.month - 1]} {day.year}</b>"]
    группы = list(r["филиалы"].items())
    if r.get("без_филиала"):
        группы.append(("Без филиала", r["без_филиала"]))
    for филиал, v in группы:
        строки.append(f"<b>{филиал}</b> · {m(v['пул'])} ₴ · {v['часов']:.0f} ч · {m(v['за_час'])} ₴/час")
        for имя, x in v["люди"].items():
            имя_ = re.sub(r"\s*[(,].*$", "", имя).strip()[:24]
            правка = f" · правка {x['правка']:+.0f} ч" if x["правка"] else ""
            строки.append(f"    {э(имя_)} {x['итого']:.0f} ч · <b>{m(x['сумма'])} ₴</b>{правка}")
    if (day.year, day.month) == (date.today().year, date.today().month):
        строки.append("месяц не закончен — суммы предварительные")
    say(chat, "\n".join(строки))


def cmd_fix(chat, args):
    """Корректировка часов: /fix Иванов +12"""
    if not access.можно(chat, "ввод"):
        return say(chat, "Правки часов меняют выплаты — их вносит оператор "
                         "или админ.")
    if len(args) < 2:
        текущие = kpi.корректировки()
        строки = ["<b>Правки часов за этот месяц</b>", ""]
        строки += ([f"  {и} — {ч:+g} ч" for и, ч in текущие.items()]
                   if текущие else ["  <i>правок нет</i>"])
        строки += ["", "Поставить: <code>/fix Гуляева +12</code>",
                   "Убрать: <code>/fix Гуляева 0</code>",
                   "<i>Плюс — если человек стоял на кухне, а в явке "
                   "записан другой ролью.</i>"]
        return say(chat, "\n".join(строки))
    фамилия = " ".join(args[:-1])
    try:
        часов = float(args[-1].replace(",", ".").lstrip("+"))
    except ValueError:
        return say(chat, f"Не понял часы: <b>{args[-1]}</b>")
    д = kpi.корректировки()
    # Ищем полное имя, чтобы правка легла на того же человека, что и явки.
    with cappi.Syrve() as s:
        часы = kpi.часы_кухни(s, date.today())
    полное = next((и for и in часы if cappi.norm_full(фамилия) in cappi.norm_full(и)),
                  фамилия)
    if часов == 0:
        д.pop(полное, None)
        kpi.корректировки(значение=д)
        return say(chat, f"Правка для <b>{полное}</b> убрана.")
    д[полное] = часов
    kpi.корректировки(значение=д)
    say(chat, f"✅ <b>{полное.split('(')[0].strip()}</b> {часов:+g} ч "
              f"за {МЕСЯЦЫ[date.today().month - 1]}")


def cmd_kpi(chat):
    """Шаг первый: чей KPI смотрим."""
    say(chat, "Чей KPI?", inline=[
        [{"text": "👨‍🍳 Шеф-повар", "callback_data": "kr:шеф"}],
        [{"text": "🔪 Су-шеф Лазарева", "callback_data": "kr:Лазарева"}],
        [{"text": "🔪 Су-шеф Левітана", "callback_data": "kr:Левітана"}],
    ])


def cmd_kpi_месяц(chat, роль):
    """Шаг второй: за какой месяц."""
    кнопки, ряд = [], []
    d = date.today().replace(day=1)
    for _ in range(6):
        ряд.append({"text": f"{МЕСЯЦЫ[d.month - 1][:3]} {d.year % 100}",
                    "callback_data": f"km:{роль}:{d:%Y-%m}"})
        if len(ряд) == 3:
            кнопки.append(ряд); ряд = []
        d = (d - timedelta(days=1)).replace(day=1)
    if ряд:
        кнопки.append(ряд)
    имя = "шефа" if роль == "шеф" else f"су-шефа {роль}"
    say(chat, f"KPI {имя} за какой месяц?", inline=кнопки)


def cmd_kpi_показать(chat, роль, месяц):
    """KPI одной роли: критерии одной строкой каждый, потом к выплате."""
    day = дата_из_текста(f"{месяц}-15")
    if day is None:
        return say(chat, "Кнопка устарела — выбери месяц заново.")
    _печатает(chat)
    with cappi.Syrve() as s:
        r = kpi.посчитать(s, day)
        фио = kpi.кто(s, роль)
    н = kpi.НОРМА
    т = r.get("тайники") or {}
    m = report.money
    кто = "Шеф-повар" if роль == "шеф" else f"Су-шеф {роль}"
    строки = [f"<b>KPI · {МЕСЯЦЫ[day.month - 1]} {day.year}</b> · {кто}"
              + (f" · {э(фио)}" if фио else "")]
    def стр(имя, факт, норма, ок, ед="%", хвост="", причина=None):
        if факт is None:
            return f"⏳ {имя} — {э(причина) if причина else 'нет данных'}"
        f = f"{факт:.1f}" if ед == "мин" else f"{факт:.2f}%"
        return f"{'🟢' if ок else '🔴'} {имя} <b>{f}{' мин' if ед == 'мин' else ''}</b> · норма {норма:g}{'' if ед == 'мин' else '%'}{хвост}"
    if роль == "шеф":
        всего = sum(v.get("всего", 0) for v in т.values()); пройдено = sum(v.get("пройдено", 0) for v in т.values())
        проц = пройдено / всего * 100 if всего else None
        строки += [
            стр("время", r["время_среднее"], н["время_шеф"], r["время_среднее"] <= н["время_шеф"], "мин"),
            стр("негатив", r["негатив_%"], н["негатив"], (r["негатив_%"] or 0) <= н["негатив"],
                хвост=f" · {r['негатив']} на {r['заказов']} заказов" if r.get("негатив") is not None else "",
                причина=r.get("негатив_причина")),
            стр("переучёт", abs(r["переучёт_%"]), н["переучёт"], abs(r["переучёт_%"]) <= н["переучёт"], хвост=f" · {m(r['переучёт'])} ₴"),
            стр("списание", r["списание_%"], н["списание"], r["списание_%"] <= н["списание"], хвост=f" · {m(r['списание'])} ₴"),
            (f"{'🟢' if проц >= н['тайник'] else '🔴'} тайный гость <b>{проц:.0f}%</b> · норма {н['тайник']:g}% · {пройдено} из {всего}"
             if проц is not None else "⏳ тайный гость — не внесён"),
        ]
    else:
        v = r["точки"].get(роль)
        if not v:
            return say(chat, f"Нет данных по {роль} за этот месяц.")
        норма_вр = v.get("норма_времени") or н["время_шеф"]
        мои = т.get(роль) or {}
        проц = (мои["пройдено"] / мои["всего"] * 100) if мои.get("всего") and мои.get("пройдено") is not None else None
        строки += [
            стр("время", v["время"], норма_вр, v["время"] <= норма_вр, "мин"),
            стр("списание", v["списание_%"], н["списание"], v["списание_%"] <= н["списание"], хвост=f" · {m(v['списание'])} ₴"),
            стр("переучёт", abs(v["переучёт_%"]), н["переучёт"], abs(v["переучёт_%"]) <= н["переучёт"], хвост=f" · {m(v['переучёт'])} ₴"),
            стр("негатив", r["негатив_%"], н["негатив"], (r["негатив_%"] or 0) <= н["негатив"],
                причина=r.get("негатив_причина")),
            (f"{'🟢' if проц >= н['тайник'] else '🔴'} тайный гость <b>{проц:.0f}%</b> · норма {н['тайник']:g}% · {мои['пройдено']} из {мои['всего']}"
             if проц is not None else "⏳ тайный гость — не внесён"),
            f"выручка кухни {m(v['выручка'])} ₴ · заказов {v['заказов']}",
        ]
    в = kpi.выплата(r, роль)
    строки += ["", f"К выплате <b>{m(в['итого'])} ₴</b> из {m(в['максимум'])}"]
    нет = [x["критерий"] for x in в["строки"] if x.get("нет_данных")]
    строки.append("    " + " · ".join(f"{x['критерий']} {m(x['сумма'])}" for x in в["строки"]))
    if нет:
        почему = "не внесён" if нет == ["тайник"] else "нет данных — проверь источник"
        строки.append(f"    {', '.join(нет)} {почему}, не зачтено")
    if (day.year, day.month) == (date.today().year, date.today().month):
        строки.append("    месяц не закончен, цифры предварительные")
    say(chat, "\n".join(строки))


def разобрать_тайники(текст):
    """«На лазарева 5/4, Левитана 4/3» → сколько всего и сколько прошло.

    Порядок именно такой: сначала сколько было, потом сколько пройдено.
    Так их считает маркетолог, и переучивать человека под формат бота —
    верный способ получать цифры с ошибками.
    """
    из = {}
    for строка in re.split(r"[\n,;]+", текст):
        m = re.search(r"([А-Яа-яЁёІіЇїЄє]{4,})\D{0,12}?(\d+)\s*[/из \\-]+\s*(\d+)",
                      строка.strip())
        if not m:
            continue
        имя = cappi.norm_full(m.group(1))
        филиал = ("Лазарева" if "лазарев" in имя
                  else "Левітана" if "левитан" in имя else None)
        if not филиал:
            continue
        всего, пройдено = int(m.group(2)), int(m.group(3))
        из[филиал] = {"всего": всего, "пройдено": пройдено}
    return из


def _отчёт_за_дату(chat, m):
    """Отчёт за дату из текста. Несуществующее число — внятный ответ,
    а не «day is out of range» в лицо."""
    д, мес, год = (m.group(2), m.group(3), m.group(5)) if m.group(2) \
        else (m.group(6), m.group(7), (m.group(8) or "").lstrip("."))
    try:
        цель = date(int(год) if год else date.today().year, int(мес), int(д))
    except ValueError:
        return say(chat, f"Такой даты нет: <b>{д}.{мес}</b>")
    if цель > date.today():
        return say(chat, f"{цель:%d.%m} ещё не наступило.")
    cmd_report(chat, цель, live=(цель == date.today()))


def сохранить_тайники(chat, разобрано, месяц=None):
    if not access.можно(chat, "ввод"):
        return say(chat, "Вносить тайного гостя может оператор или админ.")
    """Записывает результат тайного гостя и показывает, что получилось.

    Была вызвана из двух мест и нигде не определена — бот падал ровно на
    том пути, ради которого всё делалось: маркетолог пишет «Лазарева 5/4».
    """
    # Та же проверка, что в кнопочном вводе. Через текст «Лазарева 1/2»
    # записалось «2 из 1 = 200%» — цифра, от которой зависит премия.
    плохие = {т: v for т, v in разобрано.items()
              if v["всего"] <= 0 or v["пройдено"] > v["всего"]}
    if плохие:
        т, v = next(iter(плохие.items()))
        return say(chat, f"Не запишу: {т} — пройдено {v['пройдено']} из "
                         f"{v['всего']}.\n<i>Первым пишется, сколько тайников "
                         f"было, вторым — сколько пройдено: «Лазарева 5/4».</i>")
    d = kpi.тайники(месяц) or {}
    d.update(разобрано)
    kpi.тайники(месяц, d)
    строки = ["🕵️ <b>Записал</b>", ""]
    for точка, v in разобрано.items():
        проц = v["пройдено"] / v["всего"] * 100 if v.get("всего") else 0
        строки.append(f"  {точка} — {v['пройдено']} из {v['всего']} = <b>{проц:.0f}%</b>")
    всего = sum(v.get("всего", 0) for v in d.values())
    пройдено = sum(v.get("пройдено", 0) for v in d.values())
    if всего:
        строки += ["", f"по сети: <b>{пройдено / всего * 100:.0f}%</b> "
                       f"({пройдено} из {всего})"]
    say(chat, "\n".join(строки))


# Тайный гость вносится в три нажатия: месяц → точка → две цифры.
#
# Раньше это была команда «/secret Лазарева 3 4», и в подсказке порядок
# был «пройдено, всего», а в свободном тексте — «всего, пройдено». Два
# порядка для одной цифры означают, что рано или поздно её внесут
# наизнанку, а от неё зависит премия. Плюс точку писали руками, и
# «Левітана» с «Левитана» разъехались в две разные записи.
ТОЧКИ_ТАЙНИКА = ["Лазарева", "Левітана"]


def месяцы_назад(сколько=4):
    """Последние месяцы, начиная с текущего."""
    out, d = [], date.today().replace(day=1)
    for _ in range(сколько):
        out.append(d)
        d = (d - timedelta(days=1)).replace(day=1)
    return out


def cmd_secret(chat, args=None):
    if not access.можно(chat, "ввод"):
        return say(chat, "Вносить тайного гостя может оператор или админ — "
                         "от этой цифры зависит премия.")
    if args:
        return _secret_командой(chat, args)
    строки = ["<b>Тайный гость</b>"]
    for d in месяцы_назад(3):
        внесено = kpi.тайники(d) or {}
        подпись = f"{МЕСЯЦЫ[d.month - 1]} {d.year}"
        if not внесено:
            строки.append(f"{подпись} — не внесён")
            continue
        всего = sum(v.get("всего", 0) for v in внесено.values())
        пройдено = sum(v.get("пройдено", 0) for v in внесено.values())
        криво = any(v.get("пройдено", 0) > v.get("всего", 0) for v in внесено.values())
        итог = "🔴 введено неверно" if криво else f"<b>{пройдено / всего * 100:.0f}%</b>" if всего else "—"
        точки = " · ".join(f"{т} {v['пройдено']} из {v['всего']}" if (v := внесено.get(т)) else f"{т} —"
                           for т in ТОЧКИ_ТАЙНИКА)
        строки.append(f"{подпись} {итог} · {точки}")
    say(chat, "\n".join(строки), inline=[
        [{"text": f"Внести за {МЕСЯЦЫ[d.month - 1].lower()}", "callback_data": f"тм:{d:%Y-%m}"}]
        for d in месяцы_назад(3)])


def cmd_secret_точка(chat, месяц):
    """Шаг второй: какая точка."""
    д = дата_из_текста(f"{месяц}-15")
    if д is None:
        return say(chat, "Кнопка устарела — открой «Тайный гость» заново.")
    say(chat, f"Тайный гость за <b>{МЕСЯЦЫ[д.month - 1]} {д.year}</b>.\n"
              f"Какая точка?",
        inline=[[{"text": т, "callback_data": f"тт:{месяц}:{т}"}]
                for т in ТОЧКИ_ТАЙНИКА])


def cmd_secret_ждём(chat, месяц, точка):
    """Шаг третий: ждём две цифры текстом."""
    if not access.можно(chat, "ввод"):
        return say(chat, "Вносить тайного гостя может оператор или админ.")
    д = дата_из_текста(f"{месяц}-15")
    if д is None or точка not in ТОЧКИ_ТАЙНИКА:
        return say(chat, "Кнопка устарела — открой «Тайный гость» заново.")
    _await[chat] = {"what": "тайник", "месяц": месяц, "точка": точка}
    было = (kpi.тайники(д) or {}).get(точка)
    хвост = (f"\nСейчас записано: <b>{было['пройдено']} из {было['всего']}</b> "
             f"— перезапишу." if было else "")
    say(chat, f"<b>{точка}</b> · {МЕСЯЦЫ[д.month - 1]} {д.year}\n\n"
              f"Напиши два числа: <b>сколько было тайников</b> и "
              f"<b>сколько пройдено</b>.\n"
              f"<i>Например: <code>5 4</code> — из пяти прошли четыре.</i>"
              f"{хвост}")


def принять_тайник(chat, текст, ждём):
    """Две цифры от человека. Порядок один и тот же везде: всего, пройдено."""
    if not access.можно(chat, "ввод"):
        return say(chat, "Вносить тайного гостя может оператор или админ.")
    числа = [int(x) for x in re.findall(r"\d+", текст)][:2]
    if len(числа) < 2:
        _await[chat] = ждём
        return say(chat, "Нужно два числа: сколько было и сколько пройдено.\n"
                         "<i>Например: <code>5 4</code></i>")
    всего, пройдено = числа
    if всего <= 0:
        _await[chat] = ждём
        return say(chat, "Тайников не может быть ноль — проверь первое число.")
    if пройдено > всего:
        # Молча записать 7 из 5 значит выдать премию за несуществующее.
        _await[chat] = ждём
        return say(chat, f"Пройдено ({пройдено}) больше, чем было ({всего}).\n"
                         f"<i>Первым пишется общее число тайников, вторым — "
                         f"сколько из них пройдено.</i>")
    д = дата_из_текста(f"{ждём['месяц']}-15")
    точка = ждём["точка"]
    d = kpi.тайники(д) or {}
    d[точка] = {"всего": всего, "пройдено": пройдено}
    kpi.тайники(д, d)
    доля = пройдено / всего * 100
    осталось = [т for т in ТОЧКИ_ТАЙНИКА if т not in d]
    кнопки = [[{"text": f"Внести {т}", "callback_data": f"тт:{ждём['месяц']}:{т}"}]
              for т in осталось]
    say(chat, f"✅ <b>{точка}</b> · {МЕСЯЦЫ[д.month - 1]} {д.year}\n"
              f"{пройдено} из {всего} — <b>{доля:.0f}%</b>"
              + (f"\n\n<i>Осталось внести: {', '.join(осталось)}</i>"
                 if осталось else
                 "\n\n<i>Обе точки внесены — KPI за месяц можно считать.</i>"),
        inline=кнопки or None)


def _secret_командой(chat, args):
    """Старый формат: /secret Лазарева 5 4 — всего, потом пройдено."""
    точка = kpi.ТОЧКИ.get(args[0].capitalize())
    if not точка:
        return say(chat, f"Не знаю точку «{args[0]}».\n"
                         f"<i>Есть: {', '.join(ТОЧКИ_ТАЙНИКА)}. "
                         f"Проще нажать «🕵️ Тайный гость».</i>")
    try:
        всего, пройдено = int(args[1]), int(args[2])
    except (ValueError, IndexError):
        return say(chat, "Нужно два числа: <code>/secret Лазарева 5 4</code>\n"
                         "<i>сначала сколько было, потом сколько пройдено</i>")
    return принять_тайник(chat, f"{всего} {пройдено}",
                          {"месяц": date.today().strftime("%Y-%m"), "точка": точка})


def cmd_shift_edits(chat, дней=7):
    """Явки, поправленные заметно позже конца смены.

    Правка сама по себе законна — забыли отметить, поправили. Но правка
    через несколько часов меняет оплачиваемые часы задним числом.
    """
    _печатает(chat)
    найдено, виденные = [], set()
    with cappi.Syrve() as s:
        имена = report._справочник(s, "employees", "employee")
        # Явки берём одним запросом на весь период, а не по дню: было
        # девять запросов и шесть секунд.
        по_дням = report.явки_период(s, date.today() - timedelta(days=дней - 1), date.today())
        for d in sorted(по_дням, reverse=True):
            try:
                for p in report._правки_из(по_дням[d]):
                    ключ = (p["кто"], p["смена"], round(p["через"]))
                    if ключ in виденные:
                        continue          # одна правка не должна светиться дважды
                    виденные.add(ключ)
                    # Редактора API отдаёт GUID-ом; человеку нужно имя.
                    p["правил"] = имена.get(p["правил"], p["правил"])
                    найдено.append((d, p))
            except Exception:
                continue
    if not найдено:
        return say(chat, f"<b>Правки явок · {дней} дн</b>\nПравок задним числом нет.",
                   inline=_дни("прав", дней))
    строки = [f"<b>Правки явок · {дней} дн</b>", f"<b>{len(найдено)}</b> задним числом"]
    def срок(мин):
        """«2299 мин» никто не переводит в уме — пишем днями и часами."""
        ч = int(мин // 60)
        return (f"{ч // 24} д {ч % 24} ч" if ч >= 24 else f"{ч} ч" if ч else f"{мин:.0f} мин")
    for d, p in sorted(найдено, key=lambda x: -x[1]["через"])[:10]:
        кто = re.sub(r"\s*[(,].*$", "", p["кто"]).strip()[:24]
        правил = re.sub(r"\s*[(,].*$", "", p["правил"]).strip()[:24]
        строки.append(f"  {d:%d.%m} · {э(кто)} · {p['смена']}\n"
                      f"      через {срок(p['через'])} · правил: {э(правил)}")
    say(chat, "\n".join(строки), inline=_дни("прав", дней))


def cmd_pick_shift_day(chat, сдвиг=0):
    кнопки, ряд = [], []
    for i in range(сдвиг, сдвиг + 12):
        d = date.today() - timedelta(days=i)
        подпись = ("сегодня" if i == 0 else "вчера" if i == 1
                   else f"{d:%d.%m} {ДНИ_НЕДЕЛИ[d.weekday()]}")
        ряд.append({"text": подпись, "callback_data": f"sd:{d.isoformat()}"})
        if len(ряд) == 3:
            кнопки.append(ряд); ряд = []
    if ряд:
        кнопки.append(ряд)
    кнопки.append([{"text": "← ещё раньше", "callback_data": f"sp:{сдвиг + 12}"}])
    say(chat, "Смена за какой день?", inline=кнопки)


# ------------------------------------------------------------ время работы
# Один вопрос «почему долго везём» разбит на три ответа: кухня, админ,
# курьер. Пока показывали общее время доставки, разговор всегда упирался в
# «это не мы» — теперь у каждого куска свой хозяин и своя цель.
ПОДПИСИ_ВРЕМЕНИ = [
    ("кухня", "Кухня", "готовят"),
    ("админ", "Админ", "собирают и отдают"),
    ("курьер", "Курьер", "в пути"),
]


def склонение(n, один, два, много):
    """«43 заказов» — мелочь, из которой складывается ощущение, что писал
    робот. Пишем по-русски."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        сл = один
    elif n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        сл = два
    else:
        сл = много
    return f"{n} {сл}"


def грн(x):
    """Деньги с копейками. Себестоимость «59.9508 ₴» — это не точность,
    а необработанное число: копейки нужны, тысячные нет."""
    if x is None:
        return "—"
    return f"{x:,.2f}".replace(",", " ").replace(".", ",")


def мин(x):
    """Минуты с одним знаком. «21.3667 мин» — это не точность, это шум:
    решение принимают по десятым, остальное только мешает читать."""
    return f"{x:.1f}".rstrip("0").rstrip(".")


def _блок_времени(точки, заголовок):
    строки = [f"<b>{заголовок}</b>"]
    for точка, v in sorted(точки.items()):
        куски = []
        for ключ, имя, _ in ПОДПИСИ_ВРЕМЕНИ:
            ц = report.цель(ключ, точка)
            куски.append(f"{имя.lower()} {v[ключ]:.0f}" + (f"{'🔴' if ц and v[ключ] > ц else '🟢'}" if ц else ""))
        ц_всего = sum(report.цель(k, точка) or 0 for k, *_ in ПОДПИСИ_ВРЕМЕНИ) or None
        строки.append(f"{точка} <b>{v['доставка']:.0f} мин</b>"
                      + (f" · цель {ц_всего:.0f}" if ц_всего else "")
                      + f" · {склонение(v['заказов'], 'заказ', 'заказа', 'заказов')}")
        строки.append("    " + " · ".join(куски))
    if not точки:
        строки.append("Нет данных за этот период")
    return "\n".join(строки)


def cmd_время(chat, период="день"):
    """Времена за период плюс разбивка — по дням, неделям или месяцам."""
    сегодня = date.today()
    with cappi.Syrve() as s:
        if период == "день":
            с = по = сегодня - timedelta(days=1)
            заголовок = f"Время · {с:%d.%m}"
            точки = report.времена(s, с, по)
            ряды = report.времена_по_дням(s, сегодня - timedelta(days=7), сегодня)
            хвост = _тренд({d: v for d, v in ряды.items()},
                           lambda d: f"{date.fromisoformat(d):%d.%m}")
        elif период == "неделя":
            недели = report.времена_по_неделям(s, недель=6)
            ключ = list(недели)[-1]
            заголовок = f"Время · неделя с {недели[ключ]['с']:%d.%m}"
            точки = недели[ключ]["точки"]
            хвост = _тренд({k: v["точки"] for k, v in недели.items()},
                           lambda k: f"{date.fromisoformat(k):%d.%m}")
        else:
            месяцы = report.времена_по_месяцам(s, месяцев=6)
            ключ = list(месяцы)[-1]
            заголовок = "Время · этот месяц"
            точки = месяцы[ключ]["точки"]
            хвост = _тренд({k: v["точки"] for k, v in месяцы.items()},
                           lambda k: МЕСЯЦЫ_КОРОТКО[int(k[-2:]) - 1])

    кнопки = [[{"text": t, "callback_data": f"вр:{p}"}
               for t, p in (("День", "день"), ("Неделя", "неделя"),
                            ("Месяц", "месяц")) if p != период]]
    say(chat, _блок_времени(точки, заголовок) + хвост, inline=кнопки)


МЕСЯЦЫ_КОРОТКО = ["янв", "фев", "мар", "апр", "май", "июн",
                  "июл", "авг", "сен", "окт", "ноя", "дек"]


def _тренд(ряды, подпись):
    """Динамика доставки по периодам — коротко, одной строкой на период."""
    if len(ряды) < 2:
        return ""
    out = ["", "Динамика · доставка"]
    for ключ, точки in list(ряды.items())[-8:]:
        out.append(f"    {подпись(ключ)} " + " · ".join(
            f"{т[:3]} {v['доставка']:.0f}" for т, v in sorted(точки.items())))
    return "\n".join(out)




# ------------------------------------------------------------------ негода
def cmd_негода(chat, день=None):
    """Компенсация за непогоду: со всех ли своих доставок её взяли."""
    день = день or date.today()
    _печатает(chat)
    with cappi.Syrve() as s:
        д = report.негода_сейчас(s, день)
    взяли, пропущены = д["за_день"], д["пропущены"]
    строки = [f"<b>Непогода · {день:%d.%m}</b>"]
    if not взяли:
        строки.append("Компенсацию не брали — погода или режим не включали")
        return say(chat, "\n".join(строки), inline=_кнопки_негоды() + _период("нег", день))
    сумма = sum(з["сумма"] for з in взяли)
    строки.append(f"<b>{len(взяли)}</b> заказов · {report.money(сумма)} ₴ · "
                  f"{взяли[0]['время'][11:16]}–{взяли[-1]['время'][11:16]}")
    if д["бесплатные"]:
        строки.append(f"🔴 с нулевой суммой {len(д['бесплатные'])} — проверь цену позиции")
    if пропущены:
        строки.append(f"🔴 без компенсации внутри окна <b>{len(пропущены)}</b>: "
                      + ", ".join(f"№{з['номер']} {з['время'][11:16]}" for з in пропущены[:6]))
    else:
        строки.append("🟢 внутри окна взяли со всех")
    строки.append("    считаются свои курьерские: без самовывоза и Glovo")
    say(chat, "\n".join(строки), inline=_кнопки_негоды() + _период("нег", день))


def _кнопки_негоды():
    """Управление непогодой — когда Джамшут научится его отдавать."""
    if not jamshut.умеет("/weather/state"):
        return []
    try:
        состояние = jamshut.погода_состояние()
    except Exception:
        return []
    включена = состояние.get("on")
    return [[{"text": "☀️ Выключить непогоду" if включена
                      else "☔ Включить непогоду",
              "callback_data": "нгв:off" if включена else "нгв:on"}],
           ]


def _watch_негода(последний):
    """Пока непогода включена — следим, что компенсацию берут со всех.

    Позицию включает Джамшут, а деньги считает Syrve, и между ними никто
    не смотрит. Один пропущенный заказ — двадцать гривен, но если правило
    применяется через раз, то это уже не про двадцать гривен.
    """
    if time.time() - последний[0] < 900:
        return
    последний[0] = time.time()
    try:
        with cappi.Syrve() as s:
            д = report.негода_сейчас(s)
    except Exception as e:
        bugs.записать("апи", f"проверка непогоды не прошла: {e}", где="сторож")
        return
    if not д["включена"]:
        return
    было = _виденное(f"негода:{date.today()}")
    новые = [з for з in д["пропущены"] + д["бесплатные"]
             if str(з["номер"]) not in было]
    if not новые:
        return
    _запомнить(f"негода:{date.today()}",
               [str(з["номер"]) for з in д["пропущены"] + д["бесплатные"]])
    пусто = [з for з in новые if з["негода"]]
    мимо = [з for з in новые if not з["негода"]]
    строки = ["☔ <b>Непогода включена, но компенсация берётся не со всех</b>"]
    if мимо:
        строки += ["", f"<b>Без компенсации: {len(мимо)}</b>"]
        строки += [f"    {з['время'][11:16]} · №{з['номер']}" for з in мимо[:8]]
    if пусто:
        строки += ["", f"<b>С нулевой суммой: {len(пусто)}</b>"]
        строки += [f"    {з['время'][11:16]} · №{з['номер']}" for з in пусто[:8]]
    строки += ["", "<i>Считаются только свои курьерские заказы. "
                   "Если это законно — своя зона или постоянный гость — "
                   "просто не обращай внимания.</i>"]
    for кому in настройки.получатели("непогода", access.подписчики_отчёта()):
        try:
            say(кому, "\n".join(строки))
        except Exception as e:
            bugs.записать("апи", f"тревога не дошла: {str(e)[:120]}", где="сторож")


# ---------------------------------------------------------------- настройки
def cmd_настройки(chat):
    н = настройки.мои(chat)
    строки = ["<b>Мои настройки</b>",
              f"Филиал: <b>{н['точка']}</b>",
              "Итоги дня: " + ", ".join(п for к, п in настройки.БЛОКИ if к in н["блоки"]),
              "Присылать: " + ", ".join(п for к, п in настройки.ТРЕВОГИ if к in н["тревоги"])]
    кнопки = [[{"text": ("• " if т == н["точка"] else "") + т, "callback_data": f"нт:{т}"}
               for т in настройки.ТОЧКИ]]
    for к, п in настройки.БЛОКИ:
        кнопки.append([{"text": ("✅ " if к in н["блоки"] else "☐ ") + п, "callback_data": f"нб:{к}"}])
    for к, п in настройки.ТРЕВОГИ:
        кнопки.append([{"text": ("🔔 " if к in н["тревоги"] else "🔕 ") + п, "callback_data": f"нв:{к}"}])
    # Дублирование в чат администраторов — одно на всех, поэтому его
    # видит и трогает только админ. И подписано «в чат смены», а не
    # «мне»: иначе выключатель читается как личный, а выключает у всех.
    if access.можно(chat, "админ"):
        в_чат = настройки.в_чат()
        названия = [п for к, п in настройки.ТРЕВОГИ if к in в_чат]
        строки.append("В чат смены: " + (", ".join(названия) or "ничего"))
        for к, п in настройки.ТРЕВОГИ:
            if к in ЧАТНЫЕ_ТРЕВОГИ:
                кнопки.append([{"text": ("📣 " if к in в_чат else "🤐 ")
                                        + f"В чат смены: {п}",
                                "callback_data": f"нч:{к}"}])
    say(chat, "\n".join(строки), inline=кнопки)


# ------------------------------------------------------------- журнал сбоев
# Смысл экрана не в том, чтобы показать ошибки, а в том, чтобы их закрывали.
# Поэтому здесь не лента, а список проблем со статусом: пока проблему не
# пометили, она остаётся наверху и мозолит глаза.
def cmd_bugs(chat, дней=14, тип=None):
    if not access.можно(chat, "админка"):
        return say(chat, "Журнал сбоев — админский экран.")
    группы = bugs.группы(дней=дней, тип=тип)
    св = bugs.сводка(дней)
    if not группы:
        return say(chat, f"🐞 <b>Чисто</b>\nЗа {дней} дней ни падений, "
                         f"ни непонятых запросов.\n\n"
                         f"<i>Починенное скрыто — вернётся, если повторится.</i>")
    out = [f"🐞 <b>Журнал сбоев</b> · {дней} дней",
           f"{склонение(св['проблем'], 'проблема', 'проблемы', 'проблем')}, "
           f"{склонение(св['случаев'], 'случай', 'случая', 'случаев')}"
           + (f", из них падений {св['падений']}" if св["падений"] else ""), ""]
    кнопки = []
    for g in группы[:6]:
        когда = datetime.fromisoformat(str(g["последний"]))
        метка = "🆕" if g["статус"] == "новый" else "🔧"
        место = f" · {g['где']}" if g["где"] else ""
        out.append(f"{метка} {bugs.ТИПЫ.get(g['тип'], g['тип'])}{место}")
        out.append(f"   <code>{g['что'][:70]}</code>")
        out.append(f"   <i>{склонение(g['раз'], 'раз', 'раза', 'раз')}, "
                   f"последний {когда:%d.%m %H:%M}</i>")
        out.append("")
        кнопки.append([{"text": f"{' '.join(g['что'].split())[:22]} · {g['раз']}",
                        "callback_data": f"bg:{g['id']}"}])
    if len(группы) > 6:
        out.append(f"ещё {len(группы) - 6}")
    кнопки.append([{"text": "💥 Только падения", "callback_data": "bf:сбой"},
                   {"text": "🗣 Непонятые", "callback_data": "bf:непонял"}])
    кнопки.append([{"text": "Всё за 60 дней", "callback_data": "bd:60"}])
    say(chat, "\n".join(out), inline=кнопки)


def cmd_ошибка(chat):
    """«Что-то не так» — с лентой последних сообщений, а не с пустой формой.

    Фокус-группа жаловалась на бота словами «сбоит» и «не понятный», и это
    было всё, с чем можно работать: что именно человек спрашивал и что
    получил в ответ, не знал никто. Кнопка снимает этот вопрос — она
    забирает разговор целиком и кладёт его в тот же журнал, где падения.

    Показываем человеку ровно то, что забрали. Жалоба, которая уходит в
    невидимое никуда, перестаёт работать после второго раза.
    """
    # Свои же экраны жалоб из ленты убираем: иначе вторая жалоба состоит
    # наполовину из первой, а третья — из второй.
    # Хвост разговора, а не весь: жалуются на то, что было сейчас.
    реплики = [з for з in bugs.разговор(chat, сколько=20)
               if _подпись(з["текст"]) != "ошибка"
               and not з["текст"].lstrip().startswith(("🐞 Записал", "🐞 Слушаю"))]
    р = bugs.разобрать(реплики)
    ид = bugs.жалоба(chat, chat, реплики, р)
    дописать = [[{"text": "📝 Дописать словами", "callback_data": f"жо:{ид}"}]]
    if not реплики:
        # Разговора в памяти нет — но человек уже нажал, значит ему есть что
        # сказать. Отправлять его ни с чем было бы худшим ответом.
        return say(chat, "🐞 <b>Слушаю</b>\nРазговора в памяти не осталось — "
                         "опиши словами, что не получилось.\n"
                         "<i>А в следующий раз жми «Ошибка» сразу после "
                         "ответа бота: тогда ленту я заберу сам.</i>",
                   inline=дописать)

    лента = []
    for з in реплики[-6:]:
        знак = "🧑" if з["роль"] == "человек" else "🤖"
        строка = " ".join(з["текст"].split())
        лента.append(f"{знак} <i>{э(строка[:90])}"
                     f"{'…' if len(строка) > 90 else ''}</i>")

    out = ["🐞 <b>Записал, разберу</b>", ""]
    out += лента
    out += ["", f"<i>Взял {склонение(len(реплики), 'сообщение', 'сообщения', 'сообщений')} "
                f"разговора.</i>"]
    if р["вывод"]:
        out += ["", "<b>Что видно отсюда</b>"] + [f"• {в}" for в in р["вывод"]]
    рядом = bugs.недавние(chat)
    if рядом:
        out += ["", f"<i>Рядом в журнале {склонение(len(рядом), 'запись', 'записи', 'записей')}: "
                    + ", ".join(dict.fromkeys(
                        bugs.ТИПЫ.get(з["тип"], з["тип"]) for з in рядом)) + "</i>"]
    say(chat, "\n".join(out), inline=дописать)


def cmd_продано(chat, day=None, запрос=""):
    """Что продали за день — по категориям и поимённо.

    До 14.09.2026 на «сколько продано пицц за сегодня» бот уводил в общий
    отчёт: данные в OLAP были, экрана не было. Теперь есть, и модель знает
    про него из описания.
    """
    day = day or date.today()
    _печатает(chat)
    with cappi.Syrve() as s:
        д = report.продажи_блюд(s, day, запрос)
    m = report.money
    строки = шапка("🍽", "продано блюд", day)
    if not д["блюда"]:
        строки.append(f"Ничего не нашёл"
                      + (f" по запросу «{э(запрос)}»" if запрос else " за этот день"))
        return say(chat, "\n".join(строки), inline=_период("прод", day))
    если_запрос = f" · «{э(запрос)}»" if запрос else ""
    строки.append(f"<b>{report.счёт(д['штук'], 'блюдо', 'блюда', 'блюд')}</b> "
                  f"на <b>{m(д['сумма'])} ₴</b>{если_запрос}")
    по_кат = sorted(д["категории"].items(), key=lambda x: -x[1]["сумма"])
    if len(по_кат) > 1:
        строки += [""] + report.ветки(
            [(э(к[:26]), f"{v['штук']:.0f} шт · {m(v['сумма'])} ₴")
             for к, v in по_кат[:8]])
    строки += ["", "<b>Больше всего денег</b>"]
    for б in д["блюда"][:10]:
        строки.append(f"{э(б['имя'][:32])} · {б['штук']:.0f} шт · {m(б['сумма'])} ₴")
    if len(д["блюда"]) > 10:
        строки.append(f"<i>…и ещё {len(д['блюда']) - 10} позиций</i>")
    say(chat, "\n".join(строки), inline=_период("прод", day))


def cmd_расходы_ии(chat, дней=30):
    """Сколько стоит языковая модель — в токенах и деньгах, по ботам.

    Считаем сами, а не спрашиваем у OpenAI: ключ проекта счёт организации
    не видит, да и разреза по ботам там нет. Кэшированные токены считаются
    по своей ставке — она вдесятеро ниже, и без этого цифра завышена.
    """
    if not access.можно(chat, "админка"):
        return say(chat, "Расходы — админский экран.")
    р = мозг.расходы(дней)
    if not р["вызовов"]:
        return say(chat, "\n".join(
            шапка("💸", "расходы на ии")
            + ["Модель ещё ни разу не понадобилась.", "",
               "<i>Она включается, только когда скрипт не понял запрос. "
               "Пусто — значит скрипт справляется сам.</i>"]),
            inline=[[{"text": "За 7 дней", "callback_data": "ии:7"},
                     {"text": "За 90 дней", "callback_data": "ии:90"}]])
    строки = шапка("💸", "расходы на ии")
    строки.append(f"<b>${р['доллары']:.2f}</b> за {склонение(дней, 'день', 'дня', 'дней')}"
                  f" · {склонение(р['вызовов'], 'вызов', 'вызова', 'вызовов')}")
    в_месяц = р["доллары"] / max(дней, 1) * 30
    строки.append(f"темп · <b>${в_месяц:.2f}</b> в месяц")
    строки.append("")
    строки.append("<b>По ботам</b>")
    for бот, я in sorted(р["боты"].items(), key=lambda x: -x[1]["доллары"]):
        строки.append(f"{бот} · ${я['доллары']:.2f} · "
                      f"{склонение(я['вызовов'], 'вызов', 'вызова', 'вызовов')}")
    if "джамшут" not in р["боты"]:
        # Молчать про второго бота нельзя: пустая строка читается как
        # «он ничего не тратит», а на деле он просто ещё не подключён и
        # считает свои токены у себя.
        строки.append("<i>джамшут · модель ему пока не подключена</i>")
    строки += ["", "<b>По моделям</b>"]
    for м, я in sorted(р["модели"].items(), key=lambda x: -x[1]["доллары"]):
        цена_за = я["доллары"] / max(я["вызовов"], 1)
        строки.append(f"{м} · ${я['доллары']:.2f} · ${цена_за:.5f} за вызов")
    доля_кэша = р["кэш"] / р["вход"] * 100 if р["вход"] else 0
    строки += ["", f"<b>Токены</b>",
               f"вход {report.money(р['вход'])} · из кэша {доля_кэша:.0f}%",
               f"выход {report.money(р['выход'])}"]
    if р["без_цены"]:
        строки += ["", f"⚠️ <i>цена не задана: {', '.join(р['без_цены'])} — "
                       f"эти вызовы считаются в ноль</i>"]
    say(chat, "\n".join(строки),
        inline=[[{"text": "За 7 дней", "callback_data": "ии:7"},
                 {"text": "За 90 дней", "callback_data": "ии:90"}]])


def cmd_выученное(chat):
    """Фразы, которые бот разобрал моделью и больше не будет.

    Экран нужен не для красоты: выученное правило работает молча, и если
    оно неверное, человек об этом узнает только по странному поведению.
    Здесь его видно и отсюда его можно убрать.
    """
    if not access.можно(chat, "админка"):
        return say(chat, "Выученное — админский экран.")
    строки_ = выученное.всё()
    св = выученное.сводка()
    if not строки_:
        return say(chat, "\n".join(шапка("🧠", "выученное")
                   + ["Пока ничего не выучено.", "",
                      "<i>Сюда попадает то, что разобрала модель: "
                      "со второго раза этот же вопрос бот понимает сам.</i>"]),
                   inline=[[{"text": "💸 Сколько стоила модель",
                             "callback_data": "ии:30"}]])
    out = шапка("🧠", "выученное")
    out.append(f"<b>{склонение(св['фраз'], 'фраза', 'фразы', 'фраз')}</b> на "
               f"{склонение(св['экранов'], 'экран', 'экрана', 'экранов')} · "
               f"сработало без модели {св['срабатываний']} раз")
    out.append("")
    кнопки = []
    for з in строки_[:10]:
        пример = (з.get("фразы") or ["—"])[0]
        out.append(f"<b>{э(з['экран'])}</b> ← «{э(пример[:48])}»"
                   + (f" <i>и ещё {len(з['фразы']) - 1}</i>"
                      if len(з.get("фразы") or []) > 1 else ""))
        кнопки.append([{"text": f"🗑 {пример[:26]}",
                        "callback_data": f"зб:{ссылка(з['ключ'])}"}])
    if len(строки_) > 10:
        out.append(f"<i>…и ещё {len(строки_) - 10}</i>")
    say(chat, "\n".join(out), inline=кнопки[:8] or None)


def cmd_bug_карточка(chat, ид):
    g = next((x for x in bugs.группы(дней=365, скрывать_починенные=False)
              if x["id"] == ид), None)
    if not g:
        return say(chat, "Такой записи нет — возможно, её вычистили по сроку.")
    out = [f"{bugs.ТИПЫ.get(g['тип'], g['тип'])}",
           f"<b>{g['что'][:200]}</b>", ""]
    if g["где"]:
        out.append(f"где: <code>{g['где']}</code>")
    out.append(f"случаев: <b>{g['раз']}</b>  ·  статус: <b>{g['статус']}</b>")
    out.append(f"впервые: {datetime.fromisoformat(str(g['первый'])):%d.%m %H:%M}  ·  "
               f"последний: {datetime.fromisoformat(str(g['последний'])):%d.%m %H:%M}")
    if g["люди"]:
        out.append(f"у кого: {', '.join(g['люди'][:5])}")
    if len(set(g["примеры"])) > 1:
        out += ["", "<b>Примеры</b>"] + [f"  <code>{p[:70]}</code>"
                                         for p in dict.fromkeys(g["примеры"])]
    if g["детали"]:
        хвост = g["детали"].strip().splitlines()[-12:]
        out += ["", "<b>Что именно упало</b>",
                "<pre>" + html.escape("\n".join(хвост)) + "</pre>"]
    say(chat, "\n".join(out), inline=[
        [{"text": "✅ Починено", "callback_data": f"bs:{ид}:починен"},
         {"text": "🙈 Не баг", "callback_data": f"bs:{ид}:не баг"}],
        [{"text": "🔧 Взял в работу", "callback_data": f"bs:{ид}:в работе"}],
        [{"text": "◀️ К списку", "callback_data": "bd:14"}]])



# ------------------------------------------------------------- производство
# Три вещи, которые до сих пор делались руками в Syrve Office: посчитать
# себестоимость, посчитать её по черновому составу и завести новое блюдо.
#
# Себестоимость Syrve наружу не отдаёт — считаем сами из техкарт и
# складских остатков. Совпадает с их колонкой до копейки.
СОСТАВ_СТРОКА = re.compile(
    r"^\s*(?P<имя>.+?)\s+(?P<кол>\d+(?:[.,]\d+)?)\s*"
    r"(?P<ед>кг|г|гр|грамм|шт|мл|л)?\s*$", re.I)

# Во сколько раз перевести в основную единицу (кг, шт, л).
В_ОСНОВНОЙ = {"г": 0.001, "гр": 0.001, "грамм": 0.001, "мл": 0.001,
              "кг": 1.0, "л": 1.0, "шт": 1.0}


def cmd_производство(chat):
    открыть(chat, "производство",
            "<b>Производство</b>\nСебестоимость, фудкост, новые блюда.")


def cmd_сс(chat):
    """Себестоимость готового блюда по его техкарте."""
    _await[chat] = {"what": "сс"}
    say(chat, "Какое блюдо посчитать?\n"
              "<i>Артикул или часть названия — «00154» или «боніто».</i>")


def показать_сс(chat, запрос):
    кандидаты = nomenclature.найти(запрос, типы=("DISH", "PREPARED"))
    if not кандидаты:
        return say(chat, f"Не нашёл «{э(запрос[:40])}» в номенклатуре.")
    if len(кандидаты) > 1 and кандидаты[0][1] < 95 and (
            кандидаты[0][1] - кандидаты[1][1] < 15):
        return say(chat, "Уточни, какое именно:", inline=[
            [{"text": f"{p['name'][:34]} · {p.get('num')}",
              "callback_data": f"сс:{p.get('num')}"}] for p, _ in кандидаты[:6]])
    _показать_сс(chat, кандидаты[0][0])


def _показать_сс(chat, товар):
    _печатает(chat)
    r = cost.блюда(товар["id"])
    if not r:
        return say(chat, f"У «{товар['name']}» нет техкарты — "
                         f"считать не из чего.")
    цена = None
    try:
        цена = (cappi.cloud_prices().get(str(товар.get("num"))) or {}).get("price")
    except Exception:
        pass
    строки = [f"🧮 <b>{э(товар['name'])}</b>",
              f"<i>артикул {товар.get('num')}</i>", ""]
    for с in r["строки"]:
        if с["сумма"] is None:
            строки.append(f"    {с['название'][:30]:<30} "
                          f"{с['кол']:.3f} — <i>нет цены</i>")
        else:
            строки.append(f"    {с['название'][:30]}\n"
                          f"        {с['кол']:.3f} × {грн(с['за_единицу'])} = "
                          f"<b>{грн(с['сумма'])} ₴</b>")
    строки += ["", f"<b>Себестоимость: {грн(r['итого'])} ₴</b>"]
    if цена:
        фк = cost.фудкост(r["итого"], цена)
        строки.append(f"цена <b>{fmt(цена)} ₴</b> · фудкост <b>{фк:.1f}%</b> · "
                      f"маржа <b>{грн(цена - r['итого'])} ₴</b>")
    if r["дыры"]:
        строки += ["", f"⚠️ <i>Без цены: {', '.join(dict.fromkeys(r['дыры']))}. "
                       f"Нет ни остатка на складе, ни своей техкарты — "
                       f"итог занижен.</i>"]
    say(chat, "\n".join(строки))


def cmd_состав(chat):
    _await[chat] = {"what": "состав"}
    say(chat, "Пришли состав — по строке на ингредиент:\n"
              "<code>рис 130 г</code>\n<code>лосось филе 40 г</code>\n"
              "<code>креветка 4 шт</code>\n\n"
              "<i>Названия можно писать по-человечески: «рис», а не "
              "«Рис на суши (готовый) ПФ». Что не пойму — переспрошу.</i>")


def разобрать_состав(текст):
    """Строки «ингредиент количество единица» → позиции номенклатуры."""
    найдено, спорные, мимо = [], [], []
    for сырая in текст.splitlines():
        строка = сырая.strip().strip("•-–—*\t ")
        if not строка:
            continue
        m = СОСТАВ_СТРОКА.match(строка)
        if not m:
            мимо.append(строка)
            continue
        кол = float(m.group("кол").replace(",", "."))
        ед = (m.group("ед") or "").lower()
        кол *= В_ОСНОВНОЙ.get(ед, 1.0)
        имя = m.group("имя").strip()
        кандидаты = nomenclature.найти(имя, типы=("GOODS", "PREPARED"))
        один = nomenclature.одна(имя, типы=("GOODS", "PREPARED"))
        if один:
            найдено.append((один, кол))
        elif кандидаты:
            спорные.append({"имя": имя, "кол": кол,
                            "варианты": [p for p, _ in кандидаты[:5]]})
        else:
            мимо.append(строка)
    return найдено, спорные, мимо


def показать_состав(chat, текст):
    найдено, спорные, мимо = разобрать_состав(текст)
    if not найдено and not спорные:
        return say(chat, "Не разобрал ни строки.\n"
                         "<i>Формат: «рис 130 г» — название, количество, "
                         "единица.</i>")
    if спорные:
        # Спрашиваем по одному: список из пяти вопросов сразу никто не
        # осилит, а ошибка в ингредиенте — это ошибка в себестоимости.
        с = спорные[0]
        _await[chat] = {"what": "состав_выбор", "текст": текст,
                        "имя": с["имя"]}
        return say(chat, f"Что такое «<b>{с['имя']}</b>»?",
                   inline=[[{"text": f"{p['name'][:34]} · {p.get('num')}",
                             "callback_data": f"сз:{p.get('num')}"}]
                           for p in с["варианты"]])
    _печатает(chat)
    r = cost.по_составу(найдено)
    строки = ["🧮 <b>Просчёт по составу</b>", ""]
    for с in r["строки"]:
        if с["сумма"] is None:
            строки.append(f"    {с['название'][:30]} — <i>нет цены</i>")
        else:
            строки.append(f"    {с['название'][:30]}\n"
                          f"        {с['кол']:.3f} × {грн(с['за_единицу'])} = "
                          f"<b>{грн(с['сумма'])} ₴</b>")
    строки += ["", f"<b>Себестоимость: {грн(r['итого'])} ₴</b>"]
    # Если ни у одного ингредиента нет цены, итог ноль — и прикидывать
    # фудкост от нуля бессмысленно (а формат None-а ронял экран).
    if r["итого"] > 0:
        строки.append("")
        for ц in (r["итого"] * k for k in (3.0, 3.5, 4.0, 4.5)):
            строки.append(f"    при цене {fmt(round(ц / 10) * 10)} ₴ — "
                          f"фудкост {cost.фудкост(r['итого'], ц):.0f}%")
    if мимо:
        строки += ["", f"<i>Не разобрал: {', '.join(мимо[:4])}</i>"]
    if r["дыры"]:
        строки += ["", f"⚠️ <i>Без цены: {', '.join(dict.fromkeys(r['дыры']))}</i>"]
    say(chat, "\n".join(строки))



# --------------------------------------------------------- новое блюдо
# Два шага, как это и делается в жизни: сперва карточка (чтобы блюдо
# появилось в номенклатуре и получило артикул), потом техкарта (чтобы
# оно списывалось со склада).
#
# Второй шаг Syrve через API не отдаёт: `assemblyCharts/save` отвечает
# ASSEMBLY_CHART_IS_NOT_EDITABLE при любом наборе полей, любой дате и с
# id и без, а пользователь api — системный администратор, так что права
# ни при чём. Поэтому состав бот готовит, считает и отдаёт человеку в
# том виде, в каком его останется вбить в Office. Как только Syrve
# ручку откроет, шаг заработает сам: код готов.


def cmd_новое_блюдо(chat):
    if not access.можно(chat, "цены"):
        return say(chat, "Заводить блюда может оператор или админ — "
                         "это запись в номенклатуру.")
    _await[chat] = {"what": "блюдо_имя", "блюдо": {}}
    say(chat, "➕ <b>Новое блюдо</b>\n\nШаг 1 из 3 — карточка.\n\n"
              "Как называется?")


def блюдо_шаг(chat, текст, ждём):
    """Мастер: имя → группа → цена → выход → создание карточки."""
    д = ждём.get("блюдо", {})
    что = ждём["what"]

    if что == "блюдо_имя":
        д["имя"] = текст.strip()[:100]
        _await[chat] = {"what": "блюдо_группа", "блюдо": д}
        похожие = nomenclature.найти(д["имя"], типы=("DISH",), предел=3)
        подсказка = ""
        if похожие:
            подсказка = ("\n\n<i>Похожее уже есть: "
                         + ", ".join(p["name"][:28] for p, _ in похожие)
                         + ". Если это оно — не заводи второе.</i>")
        return say(chat, f"<b>{э(д['имя'])}</b>\n\nВ какую группу?"
                         f"\n<i>Напиши часть названия группы — «пицца», "
                         f"«роли», «напої».</i>{подсказка}")

    if что == "блюдо_группа":
        варианты = _найти_группы(текст)
        if not варианты:
            _await[chat] = ждём      # не теряем нить: шаг повторяется
            похожие = ", ".join(g["name"] for g in _группы()[:6])
            return say(chat, f"Не нашёл группу «{текст[:30]}».\n"
                             f"<i>Группы называются по-украински — «Піца», "
                             f"«Роли», «Напої». Напиши иначе.</i>")
        if len(варианты) > 1:
            _await[chat] = ждём
            return say(chat, "Какая именно группа?", inline=[
                [{"text": g["name"][:36], "callback_data": f"нг:{g['id'][:36]}"}]
                for g in варианты[:6]])
        группа = варианты[0]
        д["группа"] = группа
        _await[chat] = {"what": "блюдо_цена", "блюдо": д}
        return say(chat, f"Группа: <b>{группа['name']}</b>\n\nЦена продажи?")

    if что == "блюдо_цена":
        try:
            д["цена"] = float(текст.replace(",", ".").strip())
        except ValueError:
            _await[chat] = ждём
            return say(chat, "Это не похоже на цену. Напиши числом.")
        _await[chat] = {"what": "блюдо_выход", "блюдо": д}
        return say(chat, "Выход порции в граммах?\n"
                         "<i>Можно «0» — если вес не нужен.</i>")

    if что == "блюдо_выход":
        try:
            д["выход"] = float(текст.replace(",", ".").strip()) / 1000
        except ValueError:
            _await[chat] = ждём
            return say(chat, "Напиши числом, в граммах.")
        tok = f"N{int(time.time())}{chat % 1000}"
        with _lock:
            _confirm[tok] = {"создан": time.time(), "блюдо": д, "chat": chat}
        return say(chat,
                   f"➕ <b>{э(д['имя'])}</b>\n"
                   f"группа: {д['группа']['name']}\n"
                   f"цена: <b>{fmt(д['цена'])} ₴</b>\n"
                   f"выход: {д['выход'] * 1000:.0f} г\n\n"
                   f"<i>Артикул Syrve присвоит сам. Места продаж — все, "
                   f"«включать в меню» — да.</i>",
                   inline=[[{"text": "✅ Создать карточку",
                             "callback_data": f"бк:{tok}"},
                            {"text": "✖️ Отмена", "callback_data": f"no:{tok}"}]])


def _найти_группы(запрос):
    """Группы по куску названия.

    Сравниваем нормализованно: группы названы по-украински («Піца»,
    «Роли», «Напої»), а пишут их как придётся. norm_full сводит і→и,
    ї→и, є→е — после этого «пицца» и «піца» не совпадут всё равно, из-за
    удвоенной «ц», поэтому добавлен приблизительный проход.
    """
    з = cappi.norm_full(запрос)
    группы = _группы()
    точные = [g for g in группы if cappi.norm_full(g["name"]) == з]
    if точные:
        return точные[:1]
    вхождение = [g for g in группы if з in cappi.norm_full(g["name"])]
    if вхождение:
        return вхождение
    близкие = [g for g in группы
               if SequenceMatcher(None, з, cappi.norm_full(g["name"])).ratio() > 0.7]
    return близкие


_КЭШ_ГРУПП = {"когда": 0, "что": []}


def _группы():
    if time.time() - _КЭШ_ГРУПП["когда"] > 1800:
        with cappi.Syrve() as s:
            d = json.loads(cappi._get(
                f"{s.host}/resto/api/v2/entities/products/group/list?key={s.key}",
                timeout=60))
        _КЭШ_ГРУПП.update({"когда": time.time(),
                           "что": [g for g in d if not g.get("deleted")]})
    return _КЭШ_ГРУПП["что"]


def создать_блюдо(chat, c, who):
    д = c["блюдо"]
    say(chat, "Создаю карточку…")
    донор = _донор_группы(д["группа"])
    карточка = {
        "name": д["имя"], "description": "",
        "parent": д["группа"]["id"], "type": "DISH",
        "defaultSalePrice": д["цена"],
        # Блюдо заводят, чтобы продавать: «включать в меню» сразу да.
        # excludedSections оставляем пустым — это и означает «все места
        # продаж», так же устроены живые блюда.
        "defaultIncludedInMenu": True, "excludedSections": None,
        "unitWeight": д["выход"], "unitCapacity": 0, "deleted": False,
    }
    # Категории и место приготовления копируем с соседа по группе: угадать
    # их нельзя, а без них карточка заводится неправильной.
    for поле in ("category", "accountingCategory", "mainUnit", "placeType",
                 "modifierSchemaId", "taxCategory"):
        if донор and донор.get(поле):
            карточка[поле] = донор[поле]
    try:
        # Номенклатура ведётся в сети, а не на точке: создаём в HQ, оттуда
        # позиция расходится на ТП сама.
        with cappi.HQ() as s:
            созданное = s.создать_товар(карточка)
    except Exception as e:
        return say(chat, f"❌ Не получилось: {str(e)[:180]}")
    audit(f"{who}\tблюдо\tсоздано\t{созданное.get('num')}\t{д['имя']}")
    nomenclature.всё(обновить=True)
    tok = f"T{int(time.time())}{chat % 1000}"
    with _lock:
        _confirm[tok] = {"создан": time.time(), "товар": созданное, "chat": chat}
    say(chat, f"✅ <b>Карточка создана</b>\n"
              f"{созданное['name']}\n"
              f"артикул <code>{созданное.get('num')}</code> · "
              f"код {созданное.get('code')}\n\n"
              f"Шаг 2 из 3 — техкарта. Пришли состав.",
        inline=[[{"text": "📋 Ввести состав", "callback_data": f"тк:{tok}"}]])


def _донор_группы(группа):
    """Любое живое блюдо той же группы — источник категорий."""
    свои = [p for p in nomenclature.всё()
            if p.get("parent") == группа["id"] and p.get("type") == "DISH"]
    if not свои:
        return None
    with cappi.Syrve() as s:
        полные = json.loads(cappi._get(
            f"{s.host}/resto/api/v2/entities/products/list?key={s.key}",
            timeout=90))
    по_ид = {p["id"]: p for p in полные}
    return по_ид.get(свои[0]["id"])


def техкарта_для(chat, c):
    _await[chat] = {"what": "техкарта", "товар": c["товар"]}
    say(chat, f"Состав для <b>{c['товар']['name']}</b> — "
              f"по строке на ингредиент:\n"
              f"<code>рис 130 г</code>\n<code>лосось филе 40 г</code>\n\n"
              f"<i>Посчитаю себестоимость и соберу техкарту.</i>")


def записать_техкарту(chat, текст, ждём, who="—"):
    товар = ждём["товар"]
    найдено, спорные, мимо = разобрать_состав(текст)
    if спорные:
        с = спорные[0]
        _await[chat] = {"what": "техкарта_выбор", "товар": товар,
                        "текст": текст, "имя": с["имя"]}
        return say(chat, f"Что такое «<b>{с['имя']}</b>»?",
                   inline=[[{"text": f"{p['name'][:34]} · {p.get('num')}",
                             "callback_data": f"сз:{p.get('num')}"}]
                           for p in с["варианты"]])
    if not найдено:
        return say(chat, "Не разобрал состав. Формат: «рис 130 г».")
    r = cost.по_составу(найдено)
    # Формат строки повторяет живые карты целиком: без нулей в
    # amountIn1..3 и packageCount сервер падает с NullPointerException.
    карта = {
        "assembledProductId": товар["id"],
        "dateFrom": date.today().isoformat(), "dateTo": None,
        "assembledAmount": 1,
        "productWriteoffStrategy": "ASSEMBLE",
        "effectiveDirectWriteoffStoreSpecification": {"departments": [],
                                                      "inverse": False},
        "productSizeAssemblyStrategy": "COMMON",
        "items": [{"sortWeight": float(i), "productId": т["id"],
                   "productSizeSpecification": None, "storeSpecification": None,
                   "amountIn": кол, "amountMiddle": кол, "amountOut": кол,
                   "amountIn1": 0, "amountOut1": 0, "amountIn2": 0,
                   "amountOut2": 0, "amountIn3": 0, "amountOut3": 0,
                   "packageCount": 0, "packageTypeId": None}
                  for i, (т, кол) in enumerate(найдено)],
        "technologyDescription": "", "description": "", "appearance": "",
        "organoleptic": "", "outputComment": "",
    }
    строки = [f"📋 <b>Техкарта · {товар['name']}</b>", ""]
    for т, кол in найдено:
        строки.append(f"    {т.get('num')}  {т['name'][:32]}  <b>{кол:g}</b>")
    строки += ["", f"<b>Себестоимость: {грн(r['итого'])} ₴</b>"]
    цена = товар.get("defaultSalePrice")
    if цена:
        строки.append(f"при цене {fmt(цена)} ₴ — фудкост "
                      f"<b>{cost.фудкост(r['итого'], цена):.1f}%</b>")
    try:
        # Техкарты принимает только сервер сети: ТП на ту же карту
        # отвечает отказом.
        with cappi.HQ() as s:
            s.сохранить_техкарту(карта)
            проверка = [a for a in s.техкарты(
                date.today().isoformat(),
                (date.today() + timedelta(days=1)).isoformat())
                if a["assembledProductId"] == товар["id"]]
        if проверка:
            строки += ["", f"✅ <b>Техкарта записана</b> — "
                           f"{склонение(len(проверка[0]['items']), 'строка', 'строки', 'строк')} "
                           f"с {date.today():%d.%m}."]
            audit(f"{who}\tтехкарта\t{товар.get('num')}\t{товар['name']}\t"
                  f"{len(найдено)} ингр.\tсс {r['итого']:.2f}")
            # Третий шаг. Без приказа блюдо не попадает ни в один
            # прайс-лист: defaultSalePrice в карточке — значение по
            # умолчанию, а не цена продажи, и в кассе позиции не будет.
            цена_карточки = товар.get("defaultSalePrice") or 0
            tok = f"P{int(time.time())}{chat % 1000}"
            with _lock:
                _confirm[tok] = {"создан": time.time(), "товар": товар, "цена": цена_карточки,
                                 "сс": r["итого"], "chat": chat}
            строки += ["", "<b>Шаг 3 — цена.</b>",
                       f"<i>Пока приказа нет, блюдо не попадёт в прайс-лист "
                       f"— в кассе его не будет. defaultSalePrice в карточке "
                       f"это значение по умолчанию, а не цена продажи.</i>"]
            кнопки = [[{"text": f"💰 Поставить {fmt(цена_карточки)} ₴",
                        "callback_data": f"нц:{tok}"}]] if цена_карточки else []
            say(chat, "\n".join(строки), inline=кнопки or None)
            return
        else:
            # Ответ «успешно» без карты в базе — худший исход: человек
            # уверен, что списание настроено, а его нет.
            строки += ["", "⚠️ <b>Syrve ответил «успешно», но карты в базе "
                           "нет.</b>\n<i>Проверь в Office, прежде чем "
                           "запускать блюдо в продажу.</i>"]
    except cappi.ТехкартаЗакрыта:
        строки += ["", "⚠️ <b>Syrve не принимает техкарты через API.</b>",
                   "<i>Состав выше — в том виде, в каком его останется "
                   "вбить в Office.</i>"]
    except Exception as e:
        строки += ["", f"❌ <i>{str(e)[:160]}</i>"]
    if r["дыры"]:
        строки += ["", f"⚠️ <i>Без цены: {', '.join(dict.fromkeys(r['дыры']))}</i>"]
    say(chat, "\n".join(строки))



def _есть_на_точке(guid):
    """Доехала ли позиция из сети на торговую точку."""
    try:
        with cappi.Syrve() as s:
            return any(p["id"] == guid and not p.get("deleted")
                       for p in s.products())
    except Exception:
        return False


def _ждать_позицию(it):
    """Ждём репликацию и ставим цену, когда позиция появится на точке."""
    начало = it.get("ждём_с") or datetime.now().isoformat()
    прошло = (datetime.now() - datetime.fromisoformat(начало)).total_seconds() / 60
    if not _есть_на_точке(it["guid"]):
        if прошло > 90:
            say(it["chat"],
                f"⚠️ <b>{э(it['name'])}</b> так и не доехало на точку за полтора "
                f"часа — цену не поставил.\n"
                f"<i>Проверь обмен между сетью и точкой в Syrve, потом "
                f"поставь цену командой /set {it.get('code')} "
                f"{fmt(it['price'])}.</i>")
            return None
        return {**it, "ждём_с": начало,
                "due": (datetime.now() + timedelta(minutes=3)).isoformat()}
    строка = {"pid": it["guid"], "dep": cappi.отдел(), "price": it["price"],
              "название": it["name"], "было": None, "код": it.get("code")}
    try:
        with cappi.Syrve() as s:
            doc = s.set_prices([строка], it["date"])
    except Exception as e:
        say(it["chat"], f"❌ Цену поставить не вышло: {str(e)[:150]}")
        return None
    audit(f"{it.get('user', '—')}\t{it.get('code')}\t{it['name']}\t"
          f"новое -> {it['price']}\tс {it['date']}\tприказ №{doc['documentNumber']}")
    фк = cost.фудкост(it["сс"], it["price"]) if it.get("сс") else None
    say(it["chat"],
        f"✅ <b>Приказ №{doc['documentNumber']}</b> — {it['name']} по "
        f"<b>{fmt(it['price'])} ₴</b> с "
        f"{date.fromisoformat(it['date']):%d.%m}.\n"
        + (f"фудкост <b>{фк:.1f}%</b>\n" if фк else "")
        + f"<i>Дождался репликации, {прошло:.0f} мин.</i>\n\n"
          f"<b>Блюдо готово:</b> карточка, техкарта, цена.")
    return None


def цена_новому(chat, c, who):
    """Приказ о цене для только что заведённого блюда.

    Отдельным шагом и отдельной кнопкой: карточка и техкарта живут в
    сети, а цена — на торговой точке, и это разные документы с разными
    последствиями. Приказ — то, после чего блюдо появляется в кассе.
    """
    товар, цена = c["товар"], c["цена"]
    когда = _default_date()
    строка = {"pid": товар["id"], "dep": cappi.отдел(), "price": float(цена),
              "название": товар["name"], "было": None,
              "код": товар.get("num")}
    # Карточка создаётся в сети, а цена ставится на точке — и между ними
    # проходит репликация. Сразу после создания точка о позиции ещё не
    # знает и отвечает PRODUCT_MISSED. Это не ошибка, это «подожди».
    if not _есть_на_точке(товар["id"]):
        with _очередь:
            items = load_pending()
            items.append({"code": товар.get("num"), "name": товар["name"],
                          "price": float(цена), "old": None, "chat": chat,
                          "date": когда.isoformat(), "guid": товар["id"],
                          "doc": "—", "stage": "новая_цена", "сс": c.get("сс"),
                          "user": who,
                          "due": (datetime.now()
                                  + timedelta(minutes=3)).isoformat()})
            save_pending(items)
        return say(chat, f"⏳ <b>{э(товар['name'])}</b> уже в сети, но на точку "
                         f"ещё не доехало.\n\n"
                         f"<i>Номенклатура реплицируется несколько минут. "
                         f"Поставлю цену {fmt(цена)} ₴ сам, как только "
                         f"позиция появится, и напишу.</i>")
    try:
        with cappi.Syrve() as s:
            doc = s.set_prices([строка], когда.isoformat())
    except cappi.PriceOrderExists as e:
        return say(chat, f"⚠️ На {date.fromisoformat(e.date):%d.%m} по этой "
                         f"позиции уже есть приказ <b>№{e.number}</b>.")
    except Exception as e:
        return say(chat, f"❌ Не получилось: {str(e)[:160]}")
    audit(f"{who}\t{товар.get('num')}\t{товар['name']}\tновое -> {цена}\t"
          f"с {когда}\tприказ №{doc['documentNumber']}")
    фк = cost.фудкост(c["сс"], float(цена)) if цена else None
    say(chat, f"✅ <b>Приказ №{doc['documentNumber']}</b> — "
              f"{товар['name']} по <b>{fmt(цена)} ₴</b> с {когда:%d.%m}.\n"
              + (f"фудкост <b>{фк:.1f}%</b>\n" if фк else "")
              + f"\n<b>Блюдо готово:</b> карточка, техкарта, цена.\n"
                f"<i>В прейскуранте оно с {когда:%d.%m}, места продаж — все. "
                f"Проверь карточку в Office перед запуском: фотографию, "
                f"модификаторы и место приготовления API не ставит.</i>")


# Экраны, умеющие показать любой день. Ключи короткие: callback_data —
# 64 байта, и кириллица там весит по два.
ЭКРАНЫ_ДНЯ.update({
    "отч": lambda chat, d: cmd_report(chat, d, live=(d == date.today())),
    "отк": lambda chat, d: cmd_report(chat, d, live=(d == date.today()), коротко=True),
    "отм": cmd_cancels, "спис": cmd_deletions, "акц": cmd_promo,
    "жал": cmd_complaints, "зон": cmd_zones, "нег": cmd_негода,
    "прод": cmd_продано,
    "спец": cmd_special,
    "смен": lambda chat, d: cmd_shift(chat, d),
    "моно": cmd_mono, "расс": cmd_рассылки_день,
})
ЭКРАНЫ_ДНЕЙ = {"ист": cmd_jam_history, "кто": cmd_jam_who, "прав": cmd_shift_edits}
# Экраны, которые умеют показать свод за период, а не за один день.
ЭКРАНЫ_ПЕРИОДА = {"спец": cmd_special, "акц": cmd_promo}


BUTTONS = {
    "🤖 джамшут": lambda chat: открыть(chat, "джамшут", "", затем=cmd_jam_state),
    "🚦 зоны сейчас": cmd_jam_state,
    "🚧 закрыть зону": cmd_jam_close,
    "✅ открыть зону": cmd_jam_open,
    "🕓 история": cmd_jam_history,
    "👤 кто закрывал": cmd_jam_who,
    "🩺 здоровье": cmd_jam_health,
    "☔ непогода": cmd_негода,
    "🧑‍🍳 персонал": lambda chat: открыть(chat, "персонал", "",
        затем=lambda c: cmd_shift(c, _рабочий_день())),
    "🏷 акционные": cmd_promo,
    "⭐ спецпредложение": cmd_special,
    "🛑 стоп-лист": cmd_stoplist,
    "🍽 продано блюд": cmd_продано,
    "🚚 в работе": cmd_live,
    "❌ отмены": cmd_cancels,
    "🗑 списания": cmd_deletions,
    "👥 смена сегодня": lambda chat: cmd_shift(chat, date.today()),
    "👥 смена вчера": lambda chat: cmd_shift(chat, date.today() - timedelta(days=1)),
    "📅 смена за день": cmd_pick_shift_day,
    "⚠️ правки явок": cmd_shift_edits,
    "🏆 kpi кухни": cmd_kpi,
    "💵 процент кухни": lambda chat: cmd_процент(chat),
    "🕵️ тайный гость": lambda chat: cmd_secret(chat, []),
    # главное меню — вход в модули
    "💰 цены": lambda chat: открыть(chat, "цены",
        "<b>Цены</b>\nПоиск позиций, смена цены, сверка витрин."),
    "📈 показатели": lambda chat: открыть(chat, "показатели", "",
        затем=lambda c: cmd_report(c, _рабочий_день(), live=(_рабочий_день() == date.today()))),
    "🛒 продажи": lambda chat: открыть(chat, "продажи", "", затем=cmd_stoplist),
    "🛠 админка": lambda chat: открыть(chat, "админка", "", затем=cmd_botstate),
    "⚙️ настройки": cmd_настройки,
    "◀️ назад": lambda chat: открыть(chat, "главное", "Главное меню"),

    # модуль «Рассылки»
    "📨 рассылки": lambda chat: открыть(chat, "рассылки", "", затем=cmd_рассылки),
    "📨 рассылки сегодня": lambda chat: cmd_рассылки_день(chat, date.today()),
    "📨 рассылки вчера": cmd_рассылки_день,
    "📨 рассылки за неделю": cmd_рассылки_неделя,
    "📅 рассылки за день": lambda chat: cmd_pick_day(chat, 0, "расс"),
    "📊 итоги рассылок": cmd_рассылки_итоги,

    # модуль «Цены»
    "🔍 найти позицию": lambda chat: cmd_price(chat, ""),
    "📊 сайт и glovo": cmd_check,
    "⏳ на проверке": cmd_pending,

    # модуль «Показатели»
    "⚡ сейчас": lambda chat: cmd_report(chat, None, live=True),
    "📅 за вчера": lambda chat: cmd_report(chat, date.today() - timedelta(days=1),
                                          live=False),
    "📅 выбрать день": lambda chat: cmd_pick_day(chat, 0, "отч"),
    "🎯 план": lambda chat: cmd_plan(chat, ""),
    "📅 неделя": cmd_неделя,
    "👤 kpi админов": cmd_кпи_админов,
    "⏱ время работы": cmd_время,
    "🗺 зоны": cmd_zones,
    "😠 жалобы": cmd_complaints,
    "💳 онлайн-оплаты": cmd_mono,
    "💳 за месяц": lambda chat: cmd_mono_месяц(chat),

    # модуль «Админка»
    "🔌 проверка связи": cmd_healthcheck,
    "📜 журнал цен": cmd_audit,
    "🔑 доступ": cmd_access,
    "🗣 непонятые": cmd_unknown,
    "🔐 отказы": cmd_denied,
    "🐞 сбои": cmd_bugs,
    "💸 расходы на ии": cmd_расходы_ии,
    "🧠 выученное": cmd_выученное,
    "🐞 ошибка": cmd_ошибка,
    "🧭 состояние бота": cmd_botstate,

    # модуль «Производство»
    "🏭 производство": cmd_производство,
    "🧮 себестоимость блюда": cmd_сс,
    "📋 просчёт по составу": cmd_состав,
    "➕ новое блюдо": cmd_новое_блюдо,
}


# Что делает каждый экран, одной строкой. Нужен там, где подписи кнопок
# мало: языковой модели, разбирающей свободный текст, и справке. Голая
# подпись «🧮 Себестоимость блюда» уводила её на вопрос «сколько стоит
# филадельфия» — а человек спрашивал цену для гостя, не закупочную.
#
# Держим отдельным списком, а не в докстрингах: половина экранов — это
# лямбды, у которых докстринга нет и не будет.
ОПИСАНИЯ = {
    # главное меню — входы в разделы
    "💰 цены": "раздел про цены: поиск позиции, смена цены, сверка витрин",
    "🛒 продажи": "раздел про продажи: стоп-лист, акции, отмены, списания",
    "📈 показатели": "раздел про деньги и результаты дня",
    "🧑‍🍳 персонал": "раздел про людей на смене, часы и премии",
    "🏭 производство": "раздел про себестоимость, фудкост и новые блюда",
    "🤖 джамшут": "раздел про зоны доставки и непогоду",
    "⚙️ настройки": "свои настройки: точка, какие блоки и тревоги получать",
    "🛠 админка": "служебный раздел: доступы, журналы, состояние бота",
    "🐞 ошибка": "пожаловаться, что бот ответил не то или сломался",
    "◀️ назад": "вернуться в главное меню",

    # показатели
    "⚡ сейчас": "итоги текущего дня: выручка, план, заказы, сколько заработали",
    "📅 за вчера": "итоги вчерашнего дня целиком",
    "📅 выбрать день": "итоги за любой выбранный день",
    "📅 неделя": "итоги недели таблицей: чек, заказы, потери, скорость, фудкост",
    "🎯 план": "план выручки по дням и точкам; сюда же присылают таблицу плана",
    "⏱ время работы": "скорость доставки: долго ли везём, кухня, ожидание, курьер, цель",
    "🗺 зоны": "сколько раз и надолго ли закрывали зоны доставки",
    "😠 жалобы": "негативные отзывы гостей и их поводы",

    # рассылки
    "📨 рассылки": "раздел про рассылки: что ждёт решения, что запущено, результаты",
    "📨 рассылки сегодня": "пуши и вайбер за сегодня: сколько отправили и сколько заказали",
    "📨 рассылки вчера": "результаты вчерашних рассылок: пуши, вайбер, заказы, прибавка",
    "📨 рассылки за неделю": "рассылки за семь дней: сколько отправили, заказы и прибавка по дням",
    "📅 рассылки за день": "результаты рассылок за выбранный день",
    "📊 итоги рассылок": "итог рассылки против контрольной группы: цель, доп. выручка, финансовый результат",

    # продажи
    "🏷 акционные": "позиции со скидкой на сайте и сколько они дали",
    "⭐ спецпредложение": "выбранные позиции месяца и их продажи",
    "🍽 продано блюд": "сколько продано блюд и категорий за день: пицц, роллов, сетов — штуки и деньги",
    "🛑 стоп-лист": "что в стопе: чего нет в продаже, кончилось, на какую сумму",
    "🚚 в работе": "заказы, которые готовятся и едут прямо сейчас",
    "❌ отмены": "отменённые заказы и удалённые блюда с причинами",
    "🗑 списания": "что списали за счёт компании и на какую сумму",

    # цены
    "🔍 найти позицию": "сколько стоит блюдо для гостя, почём в меню, артикул",
    "📊 сайт и glovo": "сверка цен: Syrve против сайта и Glovo",
    "⏳ на проверке": "какие изменённые цены ещё не доехали до сайта",

    # персонал
    "👥 смена сегодня": "кто сегодня на смене поимённо и сколько часов",
    "👥 смена вчера": "кто был на смене вчера поимённо",
    "📅 смена за день": "кто был на смене в выбранный день",
    "⚠️ правки явок": "явки, поправленные задним числом",
    "🏆 kpi кухни": "премия шефа и су-шефов по критериям месяца",
    "💵 процент кухни": "пул кухни: 2% от выручки, часы и выплаты",
    "👤 kpi админов": "премия администраторов: кому сколько начислить за неделю",
    "🕵️ тайный гость": "результаты проверок тайного гостя по месяцам",

    # производство
    "🧮 себестоимость блюда": "закупочная себестоимость и фудкост блюда по техкарте",
    "📋 просчёт по составу": "посчитать себестоимость по составу, который напишут",
    "➕ новое блюдо": "завести блюдо: карточка, техкарта, цена",

    # джамшут
    "🚦 зоны сейчас": "какие зоны доставки закрыты прямо сейчас",
    "☔ непогода": "режим непогоды: включён ли и берут ли компенсацию",
    "🚧 закрыть зону": "закрыть зону доставки",
    "✅ открыть зону": "открыть закрытую зону",
    "🕓 история": "история закрытий зон за последние дни",
    "👤 кто закрывал": "кто из людей закрывал зоны и как часто",
    "🩺 здоровье": "жив ли бот зон и отвечает ли его сервис",

    # админка
    "🔌 проверка связи": "отвечают ли Syrve, сайт, Glovo, Loopa, бот зон",
    "📜 журнал цен": "кто и когда менял цены",
    "🐞 сбои": "журнал падений и непонятых запросов",
    "💸 расходы на ии": "сколько потратили на языковую модель: токены и доллары",
    "🧠 выученное": "фразы, которые бот выучил и теперь разбирает без модели",
    "🗣 непонятые": "запросы, которые бот не разобрал",
    "🔐 отказы": "кто стучался без доступа",
    "🔑 доступ": "кому выдан доступ и с какой ролью",
    "🧭 состояние бота": "версия, время работы, что настроено",
}


def _каталог_экранов():
    """Экраны с описаниями. Кнопки без описания пропускаем, а не показываем
    голыми."""
    return {п: ОПИСАНИЯ[п] for п in BUTTONS if п in ОПИСАНИЯ}


# Слова, которые есть в каждом втором описании и потому ничего не отличают.
ПУСТЫЕ_СЛОВА = {"раздел", "про", "для", "это", "что", "как", "все", "или",
                "если", "куда", "чего", "себе", "свои", "того", "быть",
                "сколько", "какой", "какая", "какие", "покажи", "хочу",
                "надо", "нужно", "мне", "там", "где", "его", "они"}

МИН_ОСНОВА = 4          # короче — совпадает со всем подряд


def _слова(текст):
    низ = "".join(c if c.isalnum() else " " for c in текст.lower())
    return {с for с in низ.split() if len(с) >= 3 and с not in ПУСТЫЕ_СЛОВА}


def _родня(а, б):
    """Одно ли это слово: «стоп» и «стопе», «отмен» и «отмены».

    Сравниваем по началу, а не по равенству: русские окончания не дают
    словам совпасть, а словаря словоформ здесь заводить незачем.
    """
    общее = 0
    for x, y in zip(а, б):
        if x != y:
            break
        общее += 1
    # «смена» и «смене» не начинаются друг с друга — сравнивать надо общее
    # начало, а не вхождение.
    return общее >= МИН_ОСНОВА


_ВЕС = {}               # слово описаний → сколько экранов его содержат


def _описание_экрана(подпись):
    return f"{подпись} {ОПИСАНИЯ.get(подпись, '')}"


def похожие_экраны(текст, сколько=3):
    """Что человек мог иметь в виду — по совпадению слов с описаниями.

    Это ответ на «Не понял» без всякой языковой модели: у каждого экрана
    есть строка «что он делает», и совпадение слов с ней работает
    предсказуемо и мгновенно — четыре миллисекунды против полутора секунд
    у модели, которая на той же задаче попадала не чаще.

    Редкое слово весит больше частого. Без этого «сколько отмен сегодня»
    вытягивало «Смену сегодня» и «Акционные»: они совпали по «сегодня» —
    слову, которое есть у половины экранов и не значит ничего.
    """
    спрошено = _слова(текст)
    if not спрошено:
        return []
    каталог = {п: _слова(_описание_экрана(п)) for п in _каталог_экранов()}
    if not _ВЕС:
        for слова in каталог.values():
            for с in слова:
                _ВЕС[с] = _ВЕС.get(с, 0) + 1
    счёт = []
    for подпись, слова in каталог.items():
        вес = 0.0
        for спрошенное in спрошено:
            родня = [с for с in слова if _родня(спрошенное, с)]
            if родня:
                вес += 1.0 / min(_ВЕС.get(с, 1) for с in родня)
        if вес:
            счёт.append((вес, подпись))
    if not счёт:
        return []
    счёт.sort(key=lambda x: (-x[0], x[1]))
    # Порог не абсолютный, а относительно лучшего: у частого слова вес
    # мал у всех, и жёсткая планка вырезала бы верный ответ вместе с
    # шумом. Отсекаем то, что вдвое хуже лучшего.
    предел = max(счёт[0][0] * 0.5, 0.1)
    return [п for в, п in счёт[:сколько] if в >= предел]


# Экраны, которые умеют принять уточнение из запроса. Остальные модель
# просто открывает, а спросить недостающее они умеют сами.
def _с_аргументом():
    return {
        "🔍 найти позицию": lambda chat, а: cmd_price(chat, а),
        "🧮 себестоимость блюда": lambda chat, а: показать_сс(chat, а),
        "🍽 продано блюд": lambda chat, а: cmd_продано(chat, запрос=а),
        "📅 выбрать день": lambda chat, а: (
            cmd_report(chat, дата_из_текста(а), live=False)
            if дата_из_текста(а) else cmd_pick_day(chat)),
    }


def _открыть_экран(chat, экран, аргумент=""):
    """Открыть экран по его подписи. Права проверяет сам экран."""
    особый = _с_аргументом().get(экран)
    if особый and аргумент:
        особый(chat, аргумент)
        return True
    обработчик = BUTTONS.get(экран)
    if not обработчик:
        return False
    _await.pop(chat, None)
    обработчик(chat)
    return True


# ---------------------------------------------------------------- агент
# Инструменты, которыми Джарвис пользуется сам. Читающие возвращают данные
# и печатают их сами; действующие ничего не делают, а показывают карточку
# подтверждения — необратимое случается только от нажатия человека.
def _и_продажи(chat, разрез=None, считать=None, отбор="", с=None, по=None,
               только_еда=True, заголовок=""):
    план = {"разрез": разрез or [], "считать": считать or ["DishAmountInt"],
            "отбор": отбор or "", "заголовок": заголовок or "Из Syrve",
            "только_еда": bool(только_еда),
            "с": с or date.today().isoformat(), "по": по or date.today().isoformat()}
    return _показать_разрез(chat, план)


def _и_позиция(chat, запрос=""):
    hits = find(запрос)
    if not hits:
        return {"итог": f"позиция «{запрос}» не найдена"}
    строки = [f"🔍 <b>{э(запрос)}</b>", ""]
    for код, p in hits[:6]:
        строки.append(f"{э(p['name'][:34])} · артикул <code>{код}</code> · "
                      f"<b>{fmt(p['price'])} ₴</b>")
    say(chat, "\n".join(строки))
    return {"итог": "; ".join(f"{p['name']} артикул {к} цена {p['price']}"
                              for к, p in hits[:6])}


def _и_себестоимость(chat, блюдо=""):
    кандидаты = nomenclature.найти(блюдо, типы=("DISH", "PREPARED"))
    if not кандидаты:
        return {"итог": f"«{блюдо}» нет в номенклатуре"}
    _показать_сс(chat, кандидаты[0][0])
    return {"итог": f"себестоимость «{кандидаты[0][0]['name']}» показана"}


def _и_цена(chat, артикул="", цена=None, когда=""):
    """Действие. Ничего не меняет — показывает карточку подтверждения."""
    if not access.можно(chat, "цены"):
        return {"итог": "нет права менять цены", "карточка": True}
    try:
        новая = float(str(цена).replace(",", "."))
    except (TypeError, ValueError):
        return {"итог": "цена не число"}
    д = дата_из_текста(когда) if когда else _default_date()
    prepare(chat, str(артикул).strip(), новая, д or _default_date(), "агент")
    return {"итог": "показана карточка подтверждения смены цены",
            "карточка": True}


# Имена латиницей — OpenAI проверяет их по шаблону [a-zA-Z0-9_-] и на
# кириллицу отвечает отказом всего запроса. Описания и аргументы русские:
# их шаблон не касается, а модели с ними понятнее.
ИНСТРУМЕНТЫ_АГЕНТА = {
    "sales": _и_продажи,
    "find_item": _и_позиция,
    "cost": _и_себестоимость,
    "propose_price": _и_цена,
}


def _описания_инструментов():
    поля = lambda d: {"type": "string", "enum": sorted(d)}
    return [
        {"type": "function", "function": {
            "name": "sales",
            "description": "Данные продаж из Syrve любым разрезом за период. "
                           "Отбор — только кусок названия блюда или категории.",
            "parameters": {"type": "object", "properties": {
                "разрез": {"type": "array", "items": поля(report.РАЗРЕЗЫ),
                           "description": "до трёх полей группировки"},
                "считать": {"type": "array", "items": поля(report.СЧИТАЛКИ),
                            "description": "что считать, хотя бы одно"},
                "отбор": {"type": "string"},
                "с": {"type": "string", "description": "ГГГГ-ММ-ДД"},
                "по": {"type": "string", "description": "ГГГГ-ММ-ДД"},
                "только_еда": {"type": "boolean"},
                "заголовок": {"type": "string"}},
                "required": ["считать", "с", "по"]}}},
        {"type": "function", "function": {
            "name": "find_item",
            "description": "Найти блюдо по названию или артикулу: цена для "
                           "гостя и артикул.",
            "parameters": {"type": "object",
                           "properties": {"запрос": {"type": "string"}},
                           "required": ["запрос"]}}},
        {"type": "function", "function": {
            "name": "cost",
            "description": "Закупочная себестоимость и фудкост блюда по техкарте.",
            "parameters": {"type": "object",
                           "properties": {"блюдо": {"type": "string"}},
                           "required": ["блюдо"]}}},
        {"type": "function", "function": {
            "name": "propose_price",
            "description": "Предложить смену цены позиции. НИЧЕГО не меняет — "
                           "показывает карточку, человек подтверждает кнопкой.",
            "parameters": {"type": "object", "properties": {
                "артикул": {"type": "string"},
                "цена": {"type": "number"},
                "когда": {"type": "string",
                          "description": "«сегодня» или дата; пусто — ночью"}},
                "required": ["артикул", "цена"]}}},
    ]


def _агент(chat, текст, лента=()):
    """Несколько шагов подряд: посмотреть, подумать, сходить ещё раз.

    Цифры печатает код — каждый инструмент отправляет свой результат сам.
    Модель их видит, чтобы решить следующий шаг, но написать не может:
    её собственный текст проходит через запрет цифр.
    """
    сегодня = date.today()
    система = (мозг.АГЕНТ.replace("{сегодня}", сегодня.isoformat())
               .replace("{деньнедели}", мозг.ДНИ_НЕДЕЛИ[сегодня.weekday()]))
    сообщения = [{"role": "system", "content": система}]
    if лента:
        сообщения.append({"role": "system",
                          "content": "Предыдущие сообщения:\n" + "\n".join(лента[-6:])})
    сообщения.append({"role": "user", "content": текст})
    сделал = False
    for _ in range(мозг.ШАГОВ):
        ход = мозг.агент(сообщения, _описания_инструментов(), бот="core")
        if not ход:
            return сделал
        if ход.get("текст") is not None and not ход.get("зов"):
            if ход["текст"]:
                say(chat, э(ход["текст"]))
                сделал = True
            return сделал
        сообщения.append(ход["сырое"])
        остановиться = False
        for з in ход["зов"]:
            функция = ИНСТРУМЕНТЫ_АГЕНТА.get(з["имя"])
            if not функция:
                итог = {"итог": "нет такого инструмента"}
            else:
                try:
                    итог = функция(chat, **(з["аргументы"] or {})) or {}
                except Exception as e:
                    bugs.записать("сбой", f"инструмент {з['имя']}: {str(e)[:150]}",
                                  где="агент", кто=chat)
                    итог = {"итог": f"инструмент не отработал: {type(e).__name__}"}
            сделал = True
            if итог.get("карточка"):
                остановиться = True
            сообщения.append({"role": "tool", "tool_call_id": з["id"],
                              "content": str(итог.get("итог", ""))[:1500]})
        if остановиться:
            # Действие ждёт подтверждения — дальше идти нельзя.
            return True
    return сделал


def _показать_разрез(chat, план):
    """Выполнить разрез и напечатать его. Возвращает короткий итог для агента.

    Рисует код, не модель: результат уходит человеку отсюда, а модели
    достаётся только короткая строчка, чтобы она могла решить, что делать
    дальше.
    """
    с, по = дата_из_текста(план.get("с")), дата_из_текста(план.get("по"))
    if not с or not по or по < с:
        return {"итог": "период не разобран"}
    _печатает(chat)
    try:
        with cappi.Syrve() as s:
            д = report.свободный_запрос(s, план.get("разрез"), план.get("считать"),
                                        с, по, план.get("только_еда", True),
                                        план.get("отбор", ""))
    except ValueError as e:
        say(chat, f"Так спросить не могу: {e}.")
        return {"итог": f"отказ: {e}"}
    строки_ = д["строки"]
    if not строки_:
        хвост = (f"\n<i>Отбор «{э(план['отбор'])}» ни с чем не совпал. Может "
                 f"быть, это не блюдо и не категория — тогда спроси без "
                 f"него.</i>" if план.get("отбор") else "")
        say(chat, f"{э(план.get('заголовок') or 'Запрос')} · "
                  f"{с:%d.%m}–{по:%d.%m}\nНичего не нашлось.{хвост}")
        return {"итог": "пусто"}
    главная = д["считать"][0]
    строки_.sort(key=lambda r: -(r.get(главная) or 0))
    подпись = lambda к: report.СЧИТАЛКИ.get(к, к)
    out = [f"🔎 <b>{э(план.get('заголовок') or 'Из Syrve')}</b> · "
           + (f"{с:%d.%m}" if с == по else f"{с:%d.%m}–{по:%d.%m}")
           + (f" · отбор «{э(план['отбор'])}»" if план.get("отбор") else ""), ""]
    итоги = {к: sum(r.get(к) or 0 for r in строки_) for к in д["считать"]}
    if д["разрез"]:
        for r in строки_[:12]:
            имя = " · ".join(str(r.get(p_) or "—")[:26] for p_ in д["разрез"])
            числа = " · ".join(f"{report.money(r.get(к) or 0)} {подпись(к)}"
                               for к in д["считать"])
            out.append(f"{э(имя)} — {числа}")
        if len(строки_) > 12:
            out.append(f"<i>…и ещё {len(строки_) - 12}</i>")
        out.append("")
    out.append("<b>Итого</b> · " + " · ".join(
        f"{report.money(v)} {подпись(к)}" for к, v in итоги.items()))
    out.append(f"<i>Разрез: "
               f"{', '.join(report.РАЗРЕЗЫ.get(p_, p_) for p_ in д['разрез']) or 'без разбивки'}. "
               f"Считал код, не модель.</i>")
    if "DishDiscountSumInt" in д["считать"]:
        out.append("<i>Это продажи из OLAP, а не выручка по ПиУ — "
                   "они расходятся на скидки, возвраты и Glovo.</i>")
    say(chat, "\n".join(out))
    краткий = "; ".join(
        f"{' '.join(str(r.get(p_) or '') for p_ in д['разрез'])}: "
        + ", ".join(f"{подпись(к)} {r.get(к) or 0:.0f}" for к in д["считать"])
        for r in строки_[:10])
    return {"итог": (краткий or "") + " | итого " + ", ".join(
        f"{подпись(к)} {v:.0f}" for к, v in итоги.items())}


def _спросить_айку(chat, текст):
    """Разовый разрез: модель составляет запрос, код считает и печатает."""
    план = мозг.запрос_в_олап(текст, report.РАЗРЕЗЫ, report.СЧИТАЛКИ,
                              date.today().isoformat(), бот="core")
    if not план:
        return False
    return bool(_показать_разрез(chat, план))


# «Ты тут?», «ау», «привет» — это не запрос, а оклик. Модель на «Ты тут ?»
# ответила экраном здоровья (16.09.2026): формально логично, по сути мимо.
# Оклик получает короткий ответ до всякого разбора.
ОКЛИК = re.compile(
    r"^(ты\s+)?(тут|здесь|жив|живой|на\s+связи|на\s+месте|есть)\s*\??$"
    r"|^(ау|алло|эй|привет|хай|здравствуй|здравствуйте|добрый\s+(день|вечер|утро))\s*[!?.]*$",
    re.I)


ТЕЛЕФОН = re.compile(r"(?<!\d)(?:\+?38)?0\d{2}[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)")


def _лента_для_модели(chat):
    """Контекст для модели — только реплики человека, без телефонов.

    Раньше уходили и ответы бота: экраны заказов с телефонами гостей,
    удаления с именами администраторов. Модели для маршрутизации нужно
    знать, о чём человек спрашивал, а не что бот ему показал. Что бот
    отвечал — оставляем одним словом: экран или нет.
    """
    лента = []
    for з in bugs.разговор(chat)[-8:]:
        if з["роль"] == "человек":
            лента.append("я: " + ТЕЛЕФОН.sub("[телефон]", з["текст"][:90]))
        else:
            лента.append("бот: " + ("ответил экраном" if len(з["текст"]) > 120
                                    else ТЕЛЕФОН.sub("[телефон]", з["текст"][:60])))
    return лента[-6:]


def _разобрать_умом(chat, текст, кто):
    """Скрипт не понял — смотрим выученное, потом спрашиваем модель.

    Порядок именно такой и в нём весь смысл затеи. Выученное отвечает
    мгновенно и бесплатно; модель зовётся только на то, чего мы ещё не
    видели, и то, что она разобрала, тут же попадает в выученное. Каждый
    новый оборот речи стоит один запрос — один раз в жизни.
    """
    if ОКЛИК.match((текст or "").strip()):
        say(chat, "На связи. Чем помочь?")
        return True
    знакомое = выученное.найти(текст)
    if знакомое and _открыть_экран(chat, знакомое["экран"],
                                   знакомое.get("аргумент", "")):
        выученное.запомнить(текст, знакомое["экран"],
                            знакомое.get("аргумент", ""))
        return True
    if not мозг.доступен():
        return False
    _печатает(chat)
    лента = _лента_для_модели(chat)
    разбор = мозг.понять(текст, _каталог_экранов(), лента, бот="core")
    if not разбор or разбор["уверенность"] < мозг.ПОРОГ_УВЕРЕННОСТИ:
        # Экрана нет — но это ещё не значит «не понял». «Ты кто?», «ты
        # тут?», «спасибо» — обычный разговор, и отвечать на него отказом
        # автомата глупо. Цифры в таком ответе запрещены: если вопрос про
        # данные, ассистент называет экран, а не отвечает по памяти.
        # Экрана нет — но данные могут быть, и вопрос может требовать
        # нескольких шагов. Пускаем агента: он сам решит, сколько раз
        # сходить и чем закончить.
        try:
            if _агент(chat, текст, лента):
                return True
        except Exception as e:
            bugs.записать("апи", f"агент не отработал: {str(e)[:150]}",
                          где="агент")
        словами = мозг.ответить(текст, _каталог_экранов(), лента, бот="core")
        if словами:
            say(chat, э(словами))
            return True
        return False
    if not _открыть_экран(chat, разбор["экран"], разбор["аргумент"]):
        return False
    # Запоминаем только сработавшее: если экран не открылся, правило было
    # бы выучено вхолостую и повторяло бы ту же неудачу бесплатно.
    выученное.запомнить(текст, разбор["экран"], разбор["аргумент"],
                        бот="core", уверенность=разбор["уверенность"])
    мозг.в_кандидаты(текст, разбор, бот="core")
    return True


def _подпись(текст):
    """Кнопка без картинки и регистра: «🛑 Стоп-лист» → «стоп лист».

    Клавиатура в Telegram живёт у человека до следующего ответа бота, а
    подписи кнопок мы меняли не раз. Старая клавиатура присылала старую
    подпись, и бот отвечал «Не понял» на собственную же кнопку — так в
    журнал попали «🛑 Стоп-лист», «🧑‍🍳 Персонал», «⭐ Спецпредложение».
    """
    буквы = "".join(c if (c.isalnum() or c in " -") else " " for c in текст)
    return " ".join(буквы.lower().replace("-", " ").split())


BUTTONS_ПО_ПОДПИСИ = {}


def _проверить_кнопки():
    """Каждая кнопка меню должна иметь обработчик.

    Меню и обработчики лежат в разных местах, и при добавлении пункта легко
    забыть второе. Бот при этом не падает — он молча отвечает «не понял» на
    собственную кнопку, и выясняется это уже от людей. Лучше не запуститься.
    """
    все = [b for м in МЕНЮ.values() for ряд in м for b in ряд]
    сироты = [b for b in все if b.lower() not in BUTTONS]
    if сироты:
        raise SystemExit("Кнопки без обработчика: " + ", ".join(сироты))
    for подпись, действие in ((_подпись(k), v) for k, v in BUTTONS.items()):
        # При совпадении подписей побеждает первая: две кнопки с одним
        # словом и разным смыслом — это ошибка меню, а не выбор здесь.
        BUTTONS_ПО_ПОДПИСИ.setdefault(подпись, действие)


def _скачать_голос(m):
    """Голосовое из Telegram → текст. Пусто, если не вышло.

    За рулём и на кухне печатать нечем, а сказать можно. Расшифровка
    стоит доли цента, и это единственное место, где модель зовётся не
    после неудачи скрипта, а сразу: у голоса другого пути нет.
    """
    голос = m.get("voice") or m.get("audio") or {}
    ид = голос.get("file_id")
    if not ид or not мозг.доступен():
        return ""
    try:
        путь = (tg("getFile", file_id=ид).get("result") or {}).get("file_path")
        if not путь:
            return ""
        адрес = f"https://api.telegram.org/file/bot{TOKEN}/{путь}"
        with urllib.request.urlopen(адрес, timeout=60) as r:
            данные = r.read()
    except Exception as e:
        bugs.записать("апи", f"не скачал голосовое: {str(e)[:120]}", где="голос")
        return ""
    return мозг.расшифровать(данные, os.path.basename(путь),
                             секунд=голос.get("duration") or 0)


def on_message(m):
    text, chat = m.get("text", ""), (m.get("chat") or {}).get("id")
    if chat is None:
        return
    if not text and (m.get("voice") or m.get("audio")):
        uid_ = (m.get("from") or {}).get("id")
        if uid_ is None or not access.есть_доступ(uid_):
            return
        _печатает(chat)
        text = _скачать_голос(m)
        if not text:
            return say(chat, "Не разобрал голосовое. Напиши текстом.")
        # Показываем расшифровку: человек должен видеть, что услышал бот,
        # иначе непонятно, ошибся он или бот.
        say(chat, f"🎤 <i>{э(text[:200])}</i>")
        m = dict(m, text=text)
    if not text:
        return
    uid = m["from"]["id"]
    if not access.есть_доступ(uid):
        _отказ(m, text)
        # В общем чате отказ не пишем: он адресован одному, а прочитают
        # все, и чат смены превращается в ленту отказов.
        if chat != uid:
            return
        return say(chat, "Нет доступа.\n\nТвой id: <code>%d</code>\n"
                         "<i>Покажи его тому, у кого роль «админ» — "
                         "он выдаст доступ из бота.</i>" % uid, keys=False)
    who = m["from"].get("username") or str(uid)
    bugs.запомнить(chat, "человек", text, кто=uid)

    кнопка = BUTTONS.get(text.lower())
    if кнопка is None and any(not (c.isalnum() or c in " -") for c in text):
        # Подпись с картинкой, но не наша — почти наверняка кнопка со
        # старой клавиатуры. Узнаём по тексту без картинки. Обычный
        # набор с клавиатуры сюда не попадает: там нет ни одного значка,
        # и «история» по-прежнему идёт во фразы, а не в кнопки.
        кнопка = BUTTONS_ПО_ПОДПИСИ.get(_подпись(text))
    if кнопка is not None:
        # Нажал кнопку — значит передумал. Иначе незакрытый мастер съедал
        # следующее сообщение: «окрошка» уходила в себестоимость вместо поиска.
        _await.pop(chat, None)
        return кнопка(chat)

    # ждём ответа на заданный вопрос?
    st = _await.pop(chat, None)
    if st and not text.startswith("/"):
        if st["what"] == "мл_правка":
            return рассылки_кнопки.правка(chat, m["from"]["id"], st["токен"], text, say)
        if st["what"] == "жалоба":
            bugs.дописать(st["ид"], text, кто=chat)
            return say(chat, "Записал. Спасибо — с описанием разбирать "
                             "в разы быстрее.")
        if st["what"] == "search":
            return cmd_price(chat, text)
        if st["what"] == "сс":
            return показать_сс(chat, text)
        if st["what"] == "состав":
            return показать_состав(chat, text)
        if st["what"] == "техкарта":
            return записать_техкарту(chat, text, st, who)
        if st["what"].startswith("блюдо_"):
            return блюдо_шаг(chat, text, st)
        if st["what"] == "тайник":
            return принять_тайник(chat, text, st)
        if st["what"] == "special":
            return cmd_special_add(chat, text.split())
        if st["what"] == "price":
            try:
                price = float(text.replace(",", ".").strip())
            except ValueError:
                _await[chat] = st
                return say(chat, f"Это не похоже на цену: <b>{э(text)}</b>. Напиши числом.")
            return prepare(chat, st["code"], price, _default_date(), who)

    части = text.split()
    if not части:
        # Пустое сообщение или одни пробелы — Telegram такое присылает,
        # например когда пересылают картинку с пробелом в подписи.
        return
    cmd, *args = части
    cmd = cmd.lower().split("@")[0]
    if cmd in ("/start", "/help"):
        _await.pop(chat, None)
        _menu[chat] = "главное"
        помощь(chat)
    elif cmd == "/price":
        cmd_price(chat, " ".join(args))
    elif cmd == "/check":
        cmd_check(chat)
    elif cmd == "/pending":
        cmd_pending(chat)
    elif cmd in ("/report", "/итоги"):
        d = дата_из_текста(args[0]) if args else None
        if args and d is None:
            return say(chat, f"Не понял дату: <b>{э(args[0])}</b>\n"
                             f"<i>Например: <code>/report 2026-09-10</code> "
                             f"или <code>/report 10.09</code></i>")
        cmd_report(chat, d, live=not args)
    elif cmd == "/people":
        if not access.можно(chat, "админка"):
            say(chat, "Кто на каких ролях — админский экран.")
        elif len(args) < 2:
            текущее = kpi.люди()
            say(chat, "<b>Кто на ролях</b>\n"
                + "\n".join(f"  {р} — {и}" for р, и in текущее.items())
                + "\n\nПоменять: <code>/people Левітана Ткачук Максим</code>"
                  "\n<code>/people шеф_id 123456789</code> — telegram шефа, "
                  "ему уходит запрос на правку часов 2-го числа."
                  "\n<code>/people маркетолог_id 123456789</code> — кому "
                  "уходит запрос по тайному гостю."
                  "\n<i>ФИО бот находит в Syrve сам; это на случай, "
                  "если кого-то не завели вовремя.</i>")
        else:
            д = kpi.люди()
            д[args[0]] = " ".join(args[1:])
            kpi.люди(д)
            подсказка = ("\n<i>Теперь ему будет уходить запрос на правку "
                         "часов 2-го числа.</i>" if args[0] == "шеф_id" else "")
            say(chat, f"✅ {args[0]} — <b>{' '.join(args[1:])}</b>{подсказка}")
    elif cmd == "/group":
        # Право спрашиваем у человека, а не у чата: в группе chat — это
        # сама группа, у неё роли нет и никогда не будет.
        if not access.можно(uid, "админ"):
            return say(chat, "Настроить чат для отчёта может только админ.")
        if args and args[0] == "стоп":
            настройки.группа_отчёта(None)
            return say(chat, "Больше никуда не шлю — только людям лично.")
        цель = _номер(args[0]) if args else chat
        if цель is None:
            return say(chat, "Формат: <code>/group</code> в нужном чате "
                             "или <code>/group -100123…</code>")
        настройки.группа_отчёта(цель)
        куда = "сюда" if цель == chat else f"в чат <code>{цель}</code>"
        say(chat, f"✅ Итоги дня буду слать {куда} в {REPORT_AT}.\n"
                  f"<i>Выключить — <code>/group стоп</code>.</i>")
    elif cmd == "/fix":
        cmd_fix(chat, args)
    elif cmd == "/secret":
        cmd_secret(chat, args)
    elif cmd == "/kpi":
        cmd_kpi(chat)
    elif cmd == "/special":
        cmd_special_add(chat, args)
    elif cmd == "/access":
        cmd_access_add(chat, args)
    elif cmd == "/plan":
        cmd_plan(chat, text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "")
    elif cmd == "/set":
        if len(args) < 2:
            return say(chat, "Формат: <code>/set &lt;артикул&gt; &lt;цена&gt; [завтра]</code>")
        try:
            price = float(args[1].replace(",", "."))
        except ValueError:
            return say(chat, f"Не понял цену: <b>{э(args[1])}</b>")
        when = _default_date()
        if len(args) > 2:
            a = args[2].lower()
            if a in СЕГОДНЯ_СЛОВА:
                when = date.today()
            else:
                разобрана = дата_из_текста(a)
                if разобрана is None:
                    return say(chat, f"Не понял дату: <b>{a}</b>\n"
                                     f"<i>Пиши «сегодня» или «12.09».</i>")
                when = разобрана
        prepare(chat, args[0], price, when, who)
    elif text.startswith("/"):
        say(chat, f"Не знаю команду <b>{э(cmd)}</b>.\n"
                  f"<i>Всё основное — кнопками снизу, список команд — /help.</i>")
    elif (разобрано := разобрать_тайники(text)) and access.можно(chat, "ввод"):
        # Марина пишет «Лазарева 5/4» без всякой команды — так и принимаем.
        сохранить_тайники(chat, разобрано)
    elif report.похоже_на_план(text):
        # Вставили таблицу плана — понятно и без команды. Признак — не форма
        # строк, а то, что разбор действительно достал из текста дни с
        # суммами: план присылают и днями недели, и датами.
        cmd_plan(chat, text)
    elif похоже_на_список(text):
        # Прейскурант прислали как есть, из таблицы. Раньше на это отвечало
        # «Не понял» — и человек шёл делать тридцать /set руками.
        cmd_price_list(chat, text, who)
    else:
        низ = text.strip().lower()
        if re.fullmatch(r"\d{7,12}", низ) and access.можно(chat, "доступ"):
            # Админ прислал один telegram-id — почти наверняка «выдай ему
            # доступ». Спрашиваем роль, а не отправляем в поиск блюд.
            if низ in access.все():
                return say(chat, f"<code>{низ}</code> уже есть — "
                                 f"роль <b>{access.роль(низ)}</b>.",
                           inline=[[{"text": "Открыть карточку",
                                     "callback_data": f"ac:{низ}"}]])
            return say(chat, f"Выдать доступ <code>{низ}</code>?\nКакая роль:",
                       inline=[[{"text": r, "callback_data": f"ag:{низ}:{r}"}]
                               for r in access.РОЛИ])
        # «00585 99» — артикул и цена, одной строкой. Раньше уходило в
        # поиск, поиск ничего не находил, и человек получал «Не понял»:
        # ровно тот случай, когда бот понимает, но делает вид, что нет.
        код_цена = re.fullmatch(r"(\d{4,6})\s+(\d+(?:[.,]\d+)?)", низ)
        if код_цена and access.можно(chat, "цены") and any(
                str(h[0]).lower() == код_цена.group(1)
                for h in find(код_цена.group(1))):
            return prepare(chat, код_цена.group(1),
                           float(код_цена.group(2).replace(",", ".")),
                           _default_date(), who)
        for шаблон, действие in ФРАЗЫ:
            m = re.search(шаблон, низ)
            if m:
                return действие(chat, m, text)
        # Не команда — считаем поиском. Если и поиск пуст, запись пойдёт
        # в unknown.log: значит человек хотел чего-то, чего бот не умеет.
        if not find(text):
            if _разобрать_умом(chat, text, who):
                return
            не_понял(chat, text, who)
            подсказка = ("<i>Похоже на прейскурант? Пришли списком, "
                         "по строке на позицию: «Название 46».</i>"
                         if len(text.splitlines()) > 1 else
                         "<i>Для поиска хватит куска названия или артикула.</i>")
            похожие = похожие_экраны(text)
            если_похожи = ("\n\n<i>Может быть, это:</i> "
                           + " · ".join(f"<b>{э(п)}</b>" for п in похожие)
                           if похожие else "")
            return say(chat, f"Не понял: <b>{э(text[:60])}</b>\n{подсказка}"
                             f"{если_похожи}\n"
                             f"<i>Записал в журнал — разберём.</i>")
        cmd_price(chat, text)



# ---------------------------------------------------------------- главный цикл
def main():
    if not TOKEN:
        raise SystemExit("Нет TELEGRAM_BOT_TOKEN в ~/.cappi/api.env")
    люди = access.все()
    if not люди:
        print("⚠ Никому не выдан доступ. Заполни TELEGRAM_ALLOWED_IDS "
              "в ~/.cappi/api.env — эти id станут админами при первом запуске.")
    else:
        print("доступ: " + ", ".join(f"{u}·{v['роль']}" for u, v in люди.items()))
    порт = webhook.serve()
    if порт:
        webhook.СЛУШАТЕЛИ.append(_зона_изменилась)
        print(f"приёмник событий Джамшута на порту {порт}")
    else:
        print("CORE_WEBHOOK_TOKEN не задан — события зон не принимаются")
    _проверить_кнопки()
    threading.Thread(target=watcher, daemon=True).start()
    tg("setMyCommands", commands=[
        {"command": "report", "description": "показатели: сейчас или за день"},
        {"command": "price", "description": "найти позицию и цену"},
        {"command": "set", "description": "сменить цену одной позиции"},
        {"command": "check", "description": "сверка витрин: Syrve, сайт, Glovo"},
        {"command": "pending", "description": "какие цены ждут проверки"},
        {"command": "kpi", "description": "KPI шефа и су-шефов"},
        {"command": "help", "description": "что умеет бот"},
    ])
    # Второй процесс на той же машине — не запускаемся вовсе. Между
    # машинами (ноутбук и сервер) это не поможет — там ловится 409 ниже.
    import fcntl
    _замок_экземпляра = open(os.path.join(STATE_DIR, "bot.lock"), "w")
    try:
        fcntl.flock(_замок_экземпляра, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("бот уже запущен на этой машине — второй не нужен")
    print("бот запущен")
    offset = None
    while True:
        try:
            for u in tg("getUpdates", offset=offset, timeout=50).get("result", []):
                offset = u["update_id"] + 1
                _подтвердить_кнопку(u)
                # Раньше всё шло по очереди в одном потоке: пока один ждал
                # «За вчера» (6 с), остальные ждали молча, а зависший запрос к
                # Syrve делал бота мёртвым для всех. Теперь каждый чат — своя
                # очередь, разные чаты — параллельно.
                _обработать_в_потоке(u)
        except urllib.error.HTTPError as e:
            # 409 — Telegram уже отдаёт сообщения другому экземпляру: бот
            # запущен и на сервере, и на ноутбуке. Половина ответов уйдёт
            # от старой версии, и по симптомам это «бот через раз».
            if e.code == 409:
                print("ВТОРОЙ ЭКЗЕМПЛЯР: Telegram отдаёт сообщения другому "
                      "процессу с этим токеном — останови лишний")
                bugs.записать("апи", "второй экземпляр бота забирает сообщения",
                              где="главный цикл")
                time.sleep(30)
            else:
                print(f"Telegram ответил HTTP {e.code} — пробую снова")
                time.sleep(5)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # Обрыв длинного опроса — обычное дело: сеть моргнула, Телеграм
            # закрыл соединение. Печатать на это traceback значит засорять
            # журнал тем, что выглядит как падение и им не является.
            print(f"связь с Telegram оборвалась: {str(e)[:80]} — пробую снова")
            time.sleep(5)
        except Exception:
            traceback.print_exc()
            time.sleep(5)


_ПУЛ = ThreadPoolExecutor(max_workers=8, thread_name_prefix="чат")
_ЗАМКИ_ЧАТОВ = {}
_ЗАМКИ_ЧАТОВ_LOCK = threading.Lock()


def _замок_чата(chat):
    with _ЗАМКИ_ЧАТОВ_LOCK:
        return _ЗАМКИ_ЧАТОВ.setdefault(chat, threading.Lock())


def _подтвердить_кнопку(u):
    """Телеграму надо ответить на нажатие сразу — и до очереди чата.

    13.09.2026 в 01:26 два нажатия «Провести» подряд дали HTTP 400 и не
    сделали ничего. Подтверждение уходило внутри обработчика, то есть уже
    за замком чата: первое нажатие в это время опрашивало Syrve по каждой
    из тридцати позиций, второе ждало, и к своей очереди его запрос
    протухал. Телеграм отвечал 400, исключение убивало обработчик — до
    приказа дело не доходило вовсе.

    Теперь подтверждаем в цикле опроса, до всякой работы, и молча:
    неудача здесь на дело не влияет, а уронить обработчик может.
    """
    q = u.get("callback_query")
    if not q:
        return
    try:
        tg("answerCallbackQuery", callback_query_id=q["id"])
    except Exception:
        pass


def _обработать_в_потоке(u):
    chat = ((u.get("message") or (u.get("callback_query") or {}).get("message")
             or {}).get("chat") or {}).get("id")
    _ПУЛ.submit(_обработать, u, chat)


def _обработать(u, chat):
    # Один чат — строго по порядку: иначе «Провести» может обогнать карточку.
    замок = _замок_чата(chat) if chat is not None else threading.Lock()
    with замок:
        try:
            if _только_оплаты(u, chat):
                return
            if "callback_query" in u:
                on_button(u["callback_query"])
            elif "message" in u:
                on_message(u["message"])
        except Exception as e:
            _сообщить_о_сбое(u, chat, e)


ОПЛАТЫ_КНОПКИ = {"💳 онлайн-оплаты": cmd_mono,
                 "💳 за месяц": lambda chat: cmd_mono_месяц(chat)}


def _только_оплаты(u, chat):
    """Финансист видит только онлайн-оплаты — и выполнить может только их.

    Проверка здесь, в одной точке на всё входящее, а не в экранах: у
    смотрящего чтение ничем не ограничено, и большинство экранов право не
    проверяет. Кнопки, свободный текст, голос, команды, мастер, агент —
    путей к данным больше одного, а закрыть надо все. Поэтому для
    ограниченной роли список разрешённого, а не запрещённого.

    Возвращает True, если обновление разобрано здесь и дальше не идёт.
    """
    q = u.get("callback_query")
    m = u.get("message") or {}
    uid = ((q or m).get("from") or {}).get("id")
    if uid is None or access.только(uid) != "оплаты":
        return False
    if q:
        act, _, arg = (q.get("data") or "").partition(":")
        if act in ("мм", "мф") or (act in ("пр", "пк") and arg.startswith("моно:")):
            on_button(q)
        else:
            say(chat, "Тебе открыты только онлайн-оплаты.")
        return True
    текст = (m.get("text") or "").strip()
    if chat != uid:          # в общих чатах финансисту не отвечаем
        return True
    кнопка = ОПЛАТЫ_КНОПКИ.get(текст.lower()) or ОПЛАТЫ_КНОПКИ.get(
        next((к for к in ОПЛАТЫ_КНОПКИ if _подпись(к) == _подпись(текст)), ""))
    if кнопка:
        return кнопка(chat) or True
    say(chat, "💳 Тебе открыты только онлайн-оплаты.\n\n"
              "«Онлайн-оплаты» — сверка за день, «За месяц» — месяц и Excel. "
              "Кнопки внизу.")
    return True


def _сообщить_о_сбое(u, chat, e):
    """Что сказать человеку, когда обработчик упал."""
    traceback.print_exc()
    что = ((u.get("message") or {}).get("text")
           or (u.get("callback_query") or {}).get("data") or "?")
    кто = ((u.get("message") or u.get("callback_query") or {}).get("from") or {}).get("id")
    # Внешний сервис не ответил — это не наша поломка, и говорить
    # «Сломалось» здесь нечестно: человеку нужно знать, кого ждать.
    # В журнал — как «апи», не как падение.
    if isinstance(e, cappi.ВнешнийСбой) or (
            isinstance(e, RuntimeError) and str(e).startswith(("HTTP ", "ответ не JSON"))):
        сервис = getattr(e, "сервис", "Syrve")
        bugs.записать("апи", str(e)[:200], где=f"на «{что[:40]}»", кто=кто)
        if chat:
            try:
                say(chat, f"⏳ {сервис} не отвечает. Попробуй через минуту.")
            except Exception:
                pass
        return
    ид = bugs.сбой(f"на «{что[:40]}»", e, кто=кто)
    if chat:
        try:
            # Человек должен понимать, что об этом уже знают, а не гадать,
            # дошло ли до кого-нибудь.
            say(chat, f"❌ Сломалось на «{э(что[:40])}».\n"
                      f"<i>Записал в журнал ошибок{f' — {ид}' if ид else ''}, "
                      f"разберём. Данные не пострадали.</i>")
        except Exception:
            pass


if __name__ == "__main__":
    main()
