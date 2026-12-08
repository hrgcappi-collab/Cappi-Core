"""Вычислитель формул книги закрытия — без Excel и LibreOffice.

Зачем. openpyxl пишет формулы строками без значений, а LibreOffice на Маке
нет (см. закрытие/README.md). Заморозить прошлый месяц числами — значит
знать значения его формул, а их в файле нет: книга целиком собрана
openpyxl. Поэтому считаем сами.

Книга пользуется семью функциями — IF, IFERROR, OR, SUM, N, ROUND, COUNT —
и арифметикой со ссылками, в том числе на другие листы. Этого и хватает:
незнакомая функция — отказ (`Непонятно`), а не тихий ноль.

    кн = Книга(openpyxl.load_workbook(путь))
    кн.значение("Метрики", "AH3")      # число, строка, None или Ошибка

Семантика как в Excel там, где книга на неё опирается: пустая ячейка в
арифметике — ноль, а пустая строка "" — #VALUE!, и IFERROR её ловит;
COUNT и SUM по диапазону видят только числа; ROUND — от нуля.
"""
import re
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.worksheet.formula import ArrayFormula


class Ошибка(Exception):
    """Значение-ошибка Excel: #VALUE!, #DIV/0!, #REF!."""

    def __init__(self, код):
        super().__init__(код)
        self.код = код

    def __repr__(self):
        return self.код


class Непонятно(Exception):
    """Формула, которую этот вычислитель не умеет: лучше отказ, чем ноль."""


ТОКЕНЫ = re.compile(r"""
    (?P<пробел>\s+)
  | (?P<строка>"(?:[^"]|"")*")
  | (?P<ссылка>(?:'(?:[^']|'')+'!|[^\W\d][\w.]*!)?\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)
  | (?P<функция>[A-Z][A-Z0-9._]*(?=\())
  | (?P<число>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<оп><>|<=|>=|[-+*/&=<>(),:%^])
""", re.X)


def токены(текст):
    out, i = [], 0
    while i < len(текст):
        m = ТОКЕНЫ.match(текст, i)
        if not m:
            raise Непонятно(f"не разобрал «{текст[i:i + 20]}» в {текст}")
        i = m.end()
        if m.lastgroup != "пробел":
            out.append((m.lastgroup, m.group()))
    return out


def разобрать_ссылку(текст, лист_по_умолчанию):
    """'ПИУ Лента год'!$T$174 → ('ПИУ Лента год', (174, 20), (174, 20))."""
    лист = лист_по_умолчанию
    if "!" in текст:
        лист, текст = текст.rsplit("!", 1)
        if лист.startswith("'"):
            лист = лист[1:-1].replace("''", "'")
    части = текст.replace("$", "").split(":")
    углы = []
    for ч in части:
        m = re.fullmatch(r"([A-Z]+)(\d+)", ч)
        углы.append((int(m.group(2)), column_index_from_string(m.group(1))))
    return лист, углы[0], углы[-1]


class Разбор:
    """Рекурсивный спуск: сравнение < & < +- < */ < ^ < унарный < атом."""

    def __init__(self, текст, лист):
        self.т = токены(текст)
        self.i = 0
        self.лист = лист

    def смотреть(self):
        return self.т[self.i] if self.i < len(self.т) else (None, None)

    def взять(self, ожидаю=None):
        вид, з = self.смотреть()
        if ожидаю is not None and з != ожидаю:
            raise Непонятно(f"ждал «{ожидаю}», а там «{з}»")
        self.i += 1
        return вид, з

    def всё(self):
        узел = self.сравнение()
        if self.i != len(self.т):
            raise Непонятно(f"лишнее в конце: {self.т[self.i:]}")
        return узел

    def сравнение(self):
        л = self.склейка()
        while self.смотреть()[1] in ("=", "<>", "<", ">", "<=", ">="):
            оп = self.взять()[1]
            л = ("сравн", оп, л, self.склейка())
        return л

    def склейка(self):
        л = self.сложение()
        while self.смотреть()[1] == "&":
            self.взять()
            л = ("&", л, self.сложение())
        return л

    def сложение(self):
        л = self.умножение()
        while self.смотреть()[1] in ("+", "-"):
            оп = self.взять()[1]
            л = ("ар", оп, л, self.умножение())
        return л

    def умножение(self):
        л = self.степень()
        while self.смотреть()[1] in ("*", "/"):
            оп = self.взять()[1]
            л = ("ар", оп, л, self.степень())
        return л

    def степень(self):
        л = self.унарный()
        while self.смотреть()[1] == "^":
            self.взять()
            л = ("ар", "^", л, self.унарный())
        return л

    def унарный(self):
        if self.смотреть()[1] in ("-", "+"):
            оп = self.взять()[1]
            узел = self.унарный()
            return ("ар", "*", ("число", -1.0), узел) if оп == "-" else узел
        узел = self.атом()
        if self.смотреть()[1] == "%":
            self.взять()
            узел = ("ар", "/", узел, ("число", 100.0))
        return узел

    def атом(self):
        вид, з = self.взять()
        if вид == "число":
            return ("число", float(з))
        if вид == "строка":
            return ("строка", з[1:-1].replace('""', '"'))
        if вид == "ссылка":
            return ("ссылка", *разобрать_ссылку(з, self.лист))
        if вид == "функция":
            self.взять("(")
            арг = []
            if self.смотреть()[1] != ")":
                while True:
                    арг.append(self.сравнение())
                    if self.смотреть()[1] == ",":
                        self.взять()
                        continue
                    break
            self.взять(")")
            return ("функция", з.upper(), арг)
        if з == "(":
            узел = self.сравнение()
            self.взять(")")
            return узел
        if вид == "оп" and з in ("TRUE", "FALSE"):
            return ("число", 1.0 if з == "TRUE" else 0.0)
        raise Непонятно(f"не ждал «{з}»")


def число(v):
    """Значение в арифметике: пусто → 0, "" и текст → #VALUE!."""
    if isinstance(v, Ошибка):
        raise v
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip().replace(",", "."))
        except ValueError:
            raise Ошибка("#VALUE!") from None
    raise Ошибка("#VALUE!")


def истина(v):
    if isinstance(v, Ошибка):
        raise v
    if v is None:
        return False
    if isinstance(v, str):
        if v.upper() in ("TRUE", "FALSE"):
            return v.upper() == "TRUE"
        raise Ошибка("#VALUE!")
    return bool(v)


def excel_round(x, n):
    k = 10 ** int(n)
    y = abs(x) * k
    r = int(y + 0.5 + 1e-9)
    return (r / k) * (1 if x >= 0 else -1)


class Книга:
    def __init__(self, wb):
        self.wb = wb
        self.кэш = {}
        self.в_работе = set()

    def значение(self, лист, адрес):
        m = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", адрес)
        return self.ячейка(лист, int(m.group(2)), column_index_from_string(m.group(1)))

    def ячейка(self, лист, строка, столбец):
        ключ = (лист, строка, столбец)
        if ключ in self.кэш:
            return self.кэш[ключ]
        if лист not in self.wb.sheetnames:
            return Ошибка("#REF!")
        v = self.wb[лист].cell(строка, столбец).value
        if isinstance(v, ArrayFormula):
            v = v.text
        if isinstance(v, str) and v.startswith("="):
            if ключ in self.в_работе:
                raise Непонятно(f"круговая ссылка: {лист}!{get_column_letter(столбец)}{строка}")
            self.в_работе.add(ключ)
            try:
                узел = Разбор(v[1:], лист).всё()
                try:
                    v = self.вычислить(узел)
                    if isinstance(v, list):          # =A1:A3 в одной ячейке
                        v = v[0] if v else None
                    if v is None:                    # =A1, где A1 пусто → 0
                        v = 0.0
                except Ошибка as e:
                    v = e
            finally:
                self.в_работе.discard(ключ)
        self.кэш[ключ] = v
        return v

    def диапазон(self, лист, верх, низ):
        return [self.ячейка(лист, r, c)
                for r in range(верх[0], низ[0] + 1)
                for c in range(верх[1], низ[1] + 1)]

    def вычислить(self, у):
        вид = у[0]
        if вид == "число" or вид == "строка":
            return у[1]
        if вид == "ссылка":
            _, лист, верх, низ = у
            if верх == низ:
                v = self.ячейка(лист, *верх)
                if isinstance(v, Ошибка):
                    raise v
                return v
            return self.диапазон(лист, верх, низ)
        if вид == "ар":
            _, оп, л, п = у
            a, b = число(self.скаляр(л)), число(self.скаляр(п))
            if оп == "+":
                return a + b
            if оп == "-":
                return a - b
            if оп == "*":
                return a * b
            if оп == "^":
                return a ** b
            if b == 0:
                raise Ошибка("#DIV/0!")
            return a / b
        if вид == "&":
            return "".join("" if x is None else (str(int(x)) if isinstance(x, float) and x.is_integer() else str(x))
                           for x in (self.скаляр(у[1]), self.скаляр(у[2])))
        if вид == "сравн":
            return self.сравнить(у[1], self.скаляр(у[2]), self.скаляр(у[3]))
        if вид == "функция":
            return self.функция(у[1], у[2])
        raise Непонятно(вид)

    def скаляр(self, у):
        v = self.вычислить(у)
        if isinstance(v, list):
            raise Ошибка("#VALUE!")
        if isinstance(v, Ошибка):
            raise v
        return v

    @staticmethod
    def сравнить(оп, a, b):
        for x in (a, b):
            if isinstance(x, Ошибка):
                raise x
        if a is None:
            a = "" if isinstance(b, str) else 0.0
        if b is None:
            b = "" if isinstance(a, str) else 0.0
        if isinstance(a, str) != isinstance(b, str):
            # Excel: любой текст «больше» любого числа; равенства нет.
            равно = False
            меньше = not isinstance(a, str)
        else:
            if isinstance(a, str):
                a, b = a.lower(), b.lower()
            равно, меньше = a == b, a < b
        return {"=": равно, "<>": not равно, "<": меньше, ">": not меньше and not равно,
                "<=": меньше or равно, ">=": not меньше}[оп]

    def плоско(self, аргументы):
        """Аргументы SUM/COUNT/OR: (значение, из_диапазона)."""
        for у in аргументы:
            v = self.вычислить(у)
            if isinstance(v, list):
                for x in v:
                    yield x, True
            else:
                yield v, False

    def функция(self, имя, арг):
        if имя == "IF":
            if истина(self.скаляр(арг[0])):
                return self.вычислить(арг[1]) if len(арг) > 1 else True
            return self.вычислить(арг[2]) if len(арг) > 2 else False
        if имя == "IFERROR":
            try:
                v = self.вычислить(арг[0])
                if isinstance(v, Ошибка):
                    raise v
                return v
            except Ошибка:
                return self.вычислить(арг[1])
        if имя == "SUM":
            s = 0.0
            for v, из_диап in self.плоско(арг):
                if isinstance(v, Ошибка):
                    raise v
                if из_диап:
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        s += v
                else:
                    s += число(v)
            return s
        if имя == "COUNT":
            n = 0
            for v, _ in self.плоско(арг):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    n += 1
            return float(n)
        if имя == "OR":
            итог, было = False, False
            for v, из_диап in self.плоско(арг):
                if isinstance(v, Ошибка):
                    raise v
                if из_диап and (v is None or isinstance(v, str)):
                    continue
                было = True
                итог = итог or истина(v)
            if not было:
                raise Ошибка("#VALUE!")
            return итог
        if имя == "N":
            v = self.вычислить(арг[0])
            if isinstance(v, list):
                v = v[0] if v else None
            if isinstance(v, Ошибка):
                raise v
            if isinstance(v, bool):
                return float(v)
            return float(v) if isinstance(v, (int, float)) else 0.0
        if имя == "ROUND":
            return excel_round(число(self.скаляр(арг[0])), число(self.скаляр(арг[1])))
        raise Непонятно(f"функция {имя}")


def ошибки(wb, листы=None):
    """Все ячейки с формулами, которые дают ошибку: [(лист, адрес, код)]."""
    кн, out = Книга(wb), []
    for ws in wb.worksheets:
        if листы and ws.title not in листы:
            continue
        for row in ws.iter_rows():
            for c in row:
                v = c.value
                if isinstance(v, ArrayFormula) or (isinstance(v, str) and v.startswith("=")):
                    try:
                        r = кн.ячейка(ws.title, c.row, c.column)
                    except Непонятно as e:
                        out.append((ws.title, c.coordinate, f"не понял: {e}"))
                        continue
                    if isinstance(r, Ошибка):
                        out.append((ws.title, c.coordinate, r.код))
    return out
