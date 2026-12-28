"""Многофакторный технический анализ PDF-чеков банков на признаки подделки.

Модуль не зависит от Telegram и может использоваться как библиотека:
    from analyzer import analyze_pdf, format_report
    result = analyze_pdf("receipt.pdf")
    print(format_report(result))

Каждая проверка — отдельная функция, возвращающая список кортежей
(имя находки, severity: "info" | "warn" | "fail", пояснение).
Итоговый вердикт: "Оригинал" / "Требует проверки" / "Признаки подделки".
"""

from __future__ import annotations

import datetime as _dt
import io
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Iterable, NamedTuple

import fitz  # PyMuPDF
import numpy as np
from PIL import Image

try:  # pikepdf используется для разбора структуры контейнера, но не обязателен
    import pikepdf
except Exception:  # pragma: no cover - зависит от окружения
    pikepdf = None  # type: ignore[assignment]

VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# Веса, пороги и константы
# ---------------------------------------------------------------------------

SEVERITY_WEIGHTS = {"info": 0, "warn": 6, "fail": 32}
# Слабые признаки не должны суммироваться до вердикта «подделка»:
# их вклад в риск-скор ограничен сверху.
WARN_POINTS_CAP = 24
SEVERITY_ORDER = {"fail": 0, "warn": 1, "info": 2}
_MSK_TZ = _dt.timezone(_dt.timedelta(hours=3))
SEVERITY_LABELS = {"fail": "критично", "warn": "внимание", "info": "инфо"}
SEVERITY_ICONS = {"fail": "❌", "warn": "⚠️", "info": "ℹ️"}

VERDICT_ORIGINAL = "Оригинал"
VERDICT_CHECK = "Требует проверки"
VERDICT_FAKE = "Признаки подделки"
# Порог «Признаки подделки» дополнительно требует хотя бы одной находки fail.
SCORE_THRESHOLD_CHECK = 1
SCORE_THRESHOLD_FAKE = 50
# «Серая зона»: вероятность подделки близка к середине — вердикт неочевиден
GRAY_ZONE_LOW = 40
GRAY_ZONE_HIGH = 60
GRAY_ZONE_WARNING = (
    "Оценка в «серой» зоне ({fake}% подделки / {orig}% оригинала): чек «серый» — "
    "явных технических признаков подделки может не быть, но и надёжно подтвердить оригинал "
    "автоматически нельзя. Проверьте чек через банк, обслуживающий счёт, или на receipt.nalog.ru."
)

MAX_FILE_SIZE = 20 * 1024 * 1024  # лимит Telegram Bot API на скачивание файла
MIN_SANE_FILE_SIZE = 2048
MAX_SANE_PAGES = 3
MAX_RECEIPT_AGE_DAYS = 3 * 365
RENDER_DPI = 110
QR_DPI = 220
QR_HTTP_TIMEOUT = 5.0

DISCLAIMER = (
    "Технический анализ не является юридическим заключением. "
    "Окончательную проверку чека проводите через банк, обслуживающий счёт, "
    "или через ФНС (receipt.nalog.ru / приложение «Проверка чека»)."
)

CHECK_SUMMARY = [
    "структура файла и контейнера (размер, страницы, версия PDF, шифрование, инкрементальные обновления, вложения, JS, аннотации, скрытые слои)",
    "метаданные (Producer, Creator, CreationDate/ModDate, XMP, редакторы, даты)",
    "шрифты (встроенность, subset, Type3, белый список банковских шрифтов)",
    "текстовый слой и рендер (невидимый/белый/внестраничный текст, наложения, подмена изображением)",
    "содержимое (сумма, дата, время, номер операции, получатель, арифметика, форматы)",
    "QR-код (декодирование, тип, домен по белому списку, опционально GET-запрос)",
]

# Редакторы и сервисы, не используемые банковскими генераторами чеков.
EDITOR_SIGNATURES = {
    "canva": "Canva",
    "photoshop": "Adobe Photoshop",
    "adobe photoshop": "Adobe Photoshop",
    "illustrator": "Adobe Illustrator",
    "adobe illustrator": "Adobe Illustrator",
    "gimp": "GIMP",
    "coreldraw": "CorelDRAW",
    "corel": "CorelDRAW",
    "inkscape": "Inkscape",
    "microsoft word": "Microsoft Word",
    "ms word": "Microsoft Word",
    "msword": "Microsoft Word",
    "libreoffice": "LibreOffice",
    "openoffice": "OpenOffice",
    "ilovepdf": "iLovePDF",
    "smallpdf": "Smallpdf",
    "pdf24": "PDF24",
    "sejda": "Sejda",
    "scribus": "Scribus",
    "figma": "Figma",
    "affinity": "Affinity",
    "pixelmator": "Pixelmator",
    "paint.net": "Paint.NET",
    "pdf-xchange": "PDF-XChange",
}

# Следы браузера/системной печати: сами по себе НЕ признак подделки — банк может
# отдавать квитанцию как веб-страницу, а клиент сохраняет её в PDF через печать.
PRINT_SIGNATURES = {
    "skia": "Chrome/Skia (печать из браузера)",
    "google chrome": "Google Chrome (печать)",
    "chromium": "Chromium (печать)",
    "wkhtmltopdf": "wkhtmltopdf (печать веб-страницы)",
    "microsoft print to pdf": "Microsoft Print to PDF",
    "microsoft: print to pdf": "Microsoft Print to PDF",
    "mac os x": "macOS Quartz (печать)",
}

# Библиотеки-генераторы PDF: сами по себе не признак подделки, но нетипичны
# для банковского генератора чека.
GENERATOR_SIGNATURES = {
    "reportlab": "ReportLab",
    "fpdf": "FPDF/FPDF2",
    "pymupdf": "PyMuPDF",
    "mupdf": "MuPDF",
    "qpdf": "QPDF",
    "itext": "iText",
    "pdfkit": "pdfkit",
    "tcpdf": "TCPDF",
    "ghostscript": "Ghostscript",
    "matplotlib": "matplotlib",
    "pdf-lib": "pdf-lib",
    "cairo": "Cairo",
    "weasyprint": "WeasyPrint",
    "pdfsharp": "PDFsharp",
    "dompdf": "Dompdf",
}

# Признаки банковского/официального генератора в метаданных.
BANK_SIGNATURES = (
    "sber", "сбер", "tbank", "tinkoff", "тинькофф", "т-банк", "vtb", "втб",
    "alfa", "альфа", "gazprom", "газпром", "raiffeisen", "райффайзен",
    "otkritie", "открытие", "sovcombank", "совкомбанк", "psb", "псб",
    "rosbank", "росбанк", "mts bank", "мтс банк", "home credit", "хоум кредит",
    "bank", "банк", "receipt", "чек", "квитанц", "nalog", "налог", "fns", "фнс",
    "ofd", "офд", "taxcom", "таксом", "platforma", "платформа", "kontur", "контур",
    "diadoc", "диадок", "sbis", "сбис", "1c", "1с", "квикс", "qiwu",
)

# Белый список шрифтов типичных банковских/офисных генераторов.
# Сравнение идёт по нормализованному имени (без subset-префикса, в нижнем
# регистре, без пробелов и знаков пунктуации) по префиксу.
FONT_WHITELIST = {
    "arial", "arialmt", "arialnarrow", "arialblack", "arialrounded",
    "times", "timesnewroman", "timesnewromanpsmt", "timesnewromanps",
    "helvetica", "helveticaneue", "courier", "couriernew", "couriernewpsmt",
    "dejavusans", "dejavuserif", "dejavusansmono", "dejavusanscondensed",
    "roboto", "robotocondensed", "robotomono",
    "ptsans", "ptserif", "ptmono", "ptsansnarrow", "ptrootui",
    "notosans", "notoserif", "notomono",
    "opensans", "firasans", "inter", "golos", "golostext", "halvar", "onest",
    "manrope", "montserrat", "formular", "circe", "geometria",
    "sber", "sbersans", "sberbank", "sbertext", "sberdisplay",
    "tinkoff", "tinkoffsans", "tbank", "tbanksans",
    "vtb", "vtbsans", "alfa", "alfasans", "alfabank", "gazprom", "gazpromsans",
    "raiffeisen", "sovcombank", "otkritie", "psb", "rosbank", "mtssans", "mtstext",
    "beeline", "megafon", "yandex", "ynd", "kaspersky",
    "liberationsans", "liberationserif", "liberationmono", "freesans", "freeserif",
    "verdana", "tahoma", "calibri", "cambria", "segoeui", "sfpro", "sfprotext",
    "nimbus", "nimbussans", "urwgothic", "urwbookman", "century", "georgia",
    "trebuchet", "geneva", "monaco", "consolas", "candara", "corbel",
}

# Белый список доменов для QR-кодов банковских чеков и чеков ФНС/СБП.
QR_DOMAIN_WHITELIST = {
    "nalog.ru", "receipt.nalog.ru", "lkfl.nalog.ru", "fns.gov.ru",
    "sberbank.ru", "sber.ru", "online.sberbank.ru", "sberbank.com",
    "tbank.ru", "tinkoff.ru", "vtb.ru", "alfabank.ru", "alfabank.com",
    "gazprombank.ru", "raiffeisen.ru", "open.ru", "sovcombank.ru",
    "psbank.ru", "rosbank.ru", "mtsbank.ru", "homecredit.ru", "otpbank.ru",
    "pochtabank.ru", "rncb.ru", "uralsib.ru", "akbars.ru", "bspb.ru",
    "mkb.ru", "prombank.ru", "nspk.ru", "qr.nspk.ru", "sbp.nspk.ru",
    "ofd.ru", "platformaofd.ru", "taxcom.ru", "kontur.ru", "check.ofd.ru",
    "1-ofd.ru", "yandex.ru", "yoomoney.ru", "qiwi.com",
}

MONTHS_RU = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_MONTH_WORDS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
_MONTH_WORD_TO_NUM = {w: i + 1 for i, w in enumerate(_MONTH_WORDS)}


# ---------------------------------------------------------------------------
# Вспомогательные структуры
# ---------------------------------------------------------------------------

class Finding(NamedTuple):
    name: str
    severity: str  # info | warn | fail
    detail: str
    weight: int | None = None  # индивидуальный вес (для сильных/слабых признаков)


def F(name: str, severity: str, detail: str = "", weight: int | None = None) -> Finding:
    """Короткий конструктор находки (имя, severity, пояснение, вес)."""
    if severity not in SEVERITY_WEIGHTS:
        raise ValueError(f"неизвестный severity: {severity}")
    return Finding(name, severity, detail, weight)


def _finding_dict(f: Finding) -> dict:
    return {"name": f.name, "severity": f.severity, "detail": f.detail}


@dataclass
class ReceiptFields:
    amounts: dict = field(default_factory=dict)
    total: float | None = None
    goods: float | None = None
    commission: float | None = None
    total_candidates: list = field(default_factory=list)
    dates: list = field(default_factory=list)
    date_formats: list = field(default_factory=list)
    invalid_dates: list = field(default_factory=list)
    primary_date: _dt.date | None = None
    times: list = field(default_factory=list)
    invalid_times: list = field(default_factory=list)
    operation: str | None = None
    parties: dict = field(default_factory=dict)


@dataclass
class PDFContext:
    filename: str
    data: bytes
    doc: Any = None
    pdf: Any = None
    error: str | None = None
    pages: int = 0
    text_by_page: list = field(default_factory=list)
    all_text: str = ""
    raw: bytes = b""
    fields: ReceiptFields | None = None
    metadata_cache: dict | None = None


@dataclass
class AnalysisResult:
    filename: str
    score: int
    verdict: str
    findings: list
    checks_performed: list
    meta: dict
    duration_s: float = 0.0
    # вычисляются из score в __post_init__
    original_probability: int = 0
    fake_probability: int = 0
    gray_zone: bool = False
    top_findings: list = field(default_factory=list)

    def __post_init__(self) -> None:
        # Вероятность подделки Y = риск-скор (0..100), вероятность оригинала X = 100 − Y
        self.fake_probability = max(0, min(100, int(self.score)))
        self.original_probability = 100 - self.fake_probability
        self.gray_zone = GRAY_ZONE_LOW <= self.fake_probability <= GRAY_ZONE_HIGH
        self.top_findings = select_top_findings(self.findings)

    def to_dict(self) -> dict:
        return {
            "filename": self.filename,
            "score": self.score,
            "verdict": self.verdict,
            "original_probability": self.original_probability,
            "fake_probability": self.fake_probability,
            "gray_zone": self.gray_zone,
            "gray_zone_warning": (GRAY_ZONE_WARNING.format(
                fake=self.fake_probability, orig=self.original_probability)
                if self.gray_zone else ""),
            "top_findings": [_finding_dict(f) for f in self.top_findings],
            "findings": [_finding_dict(f) for f in self.findings],
            "checks_performed": list(self.checks_performed),
            "meta": dict(self.meta),
            "duration_s": round(self.duration_s, 2),
            "disclaimer": DISCLAIMER,
        }

    def __str__(self) -> str:  # pragma: no cover - удобство отладки
        return format_report(self)


def select_top_findings(findings: list, limit: int = 3) -> list:
    """2–3 находки, сильнее всего повлиявшие на оценку (по весу severity).

    Если значимых находок (warn/fail) нет — возвращаем до двух информационных
    фактов как ключевые наблюдения.
    """
    weighted = []
    for idx, f in enumerate(findings):
        weight = f.weight if f.weight is not None else SEVERITY_WEIGHTS.get(f.severity, 0)
        if weight > 0:
            weighted.append((weight, idx, f))
    weighted.sort(key=lambda item: (-item[0], item[1]))
    if weighted:
        return [f for _, _, f in weighted[:limit]]
    return [f for f in findings if f.severity == "info"][:2]


# ---------------------------------------------------------------------------
# Общие утилиты
# ---------------------------------------------------------------------------

def _norm_font_name(name: str) -> str:
    base = name.split("+", 1)[1] if "+" in name else name
    return re.sub(r"[^a-z0-9]", "", base.lower())


def _font_whitelisted(name: str) -> bool:
    norm = _norm_font_name(name)
    if not norm:
        return False
    for allowed in FONT_WHITELIST:
        if len(allowed) < 3:
            continue
        if norm == allowed or norm.startswith(allowed):
            return True
        if len(norm) >= 4 and allowed.startswith(norm):
            return True
    return False


def _parse_pdf_date(value: str | None) -> _dt.datetime | None:
    """Разбор PDF-даты вида D:20241118143500+03'00' с учётом часового пояса.

    Возвращает «наивное» время в МСК: так даты метаданных и даты из текста чека
    сравниваются в одном поясе и не возникает ложных срабатываний у полуночи.
    """
    if not value:
        return None
    s = str(value).strip()
    m = re.search(r"(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?", s)
    if not m:
        return None
    parts = [m.group(i) for i in range(1, 7)]
    year = int(parts[0])
    month = int(parts[1] or 1)
    day = int(parts[2] or 1)
    hour = int(parts[3] or 0)
    minute = int(parts[4] or 0)
    second = int(parts[5] or 0)
    try:
        dt = _dt.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None
    tz_match = re.search(r"([+-])(\d{2})(?:'?(\d{2}))?'?\s*$", s)
    if tz_match:
        offset = _dt.timedelta(hours=int(tz_match.group(2)), minutes=int(tz_match.group(3) or 0))
        if tz_match.group(1) == "-":
            offset = -offset
        return (dt.replace(tzinfo=_dt.timezone(offset))
                .astimezone(_MSK_TZ).replace(tzinfo=None))
    if s.endswith("Z") or s.endswith("z"):
        return dt.replace(tzinfo=_dt.timezone.utc).astimezone(_MSK_TZ).replace(tzinfo=None)
    # Без явного смещения считаем время местным (МСК) — так делает большинство банков.
    return dt


def _fmt_date(d: _dt.datetime | _dt.date | None) -> str:
    if d is None:
        return "—"
    if isinstance(d, _dt.datetime):
        return d.strftime("%d.%m.%Y %H:%M:%S")
    return d.strftime("%d.%m.%Y")


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} байт"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} КБ"
    return f"{n / (1024 * 1024):.2f} МБ"


def _fmt_money(v: float | None) -> str:
    if v is None:
        return "—"
    s = f"{v:,.2f}".replace(",", " ").replace(".", ",")
    return f"{s} ₽"


def _parse_amount(text: str) -> float | None:
    cleaned = text.replace("\u00a0", "").replace("\u202f", "").replace(" ", "")
    cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


NUM_PATTERN = r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d{1,2})?"


def _host_in_whitelist(host: str) -> bool:
    host = (host or "").lower().strip(".")
    if not host:
        return False
    for allowed in QR_DOMAIN_WHITELIST:
        if host == allowed or host.endswith("." + allowed):
            return True
    return False


def _open_context(data: bytes, filename: str) -> PDFContext:
    ctx = PDFContext(filename=filename, data=data, raw=data)
    try:
        ctx.doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # повреждённый/не-PDF файл
        ctx.error = f"не удалось открыть PDF: {exc}"
        return ctx
    if getattr(ctx.doc, "is_encrypted", False):
        # без пароля PyMuPDF может не отдать текст; попробуем пустой пароль
        try:
            if ctx.doc.needs_pass:
                ctx.doc.authenticate("")
        except Exception:
            pass
    try:
        ctx.pages = ctx.doc.page_count
    except Exception:
        ctx.pages = 0
    if pikepdf is not None:
        try:
            ctx.pdf = pikepdf.open(io.BytesIO(data))
        except Exception:
            ctx.pdf = None
    for i in range(ctx.pages):
        try:
            ctx.text_by_page.append(ctx.doc.load_page(i).get_text("text") or "")
        except Exception:
            ctx.text_by_page.append("")
    ctx.all_text = "\n".join(ctx.text_by_page)
    return ctx


def _ensure_fields(ctx: PDFContext) -> ReceiptFields:
    if ctx.fields is None:
        ctx.fields = extract_receipt_fields(ctx.all_text)
    return ctx.fields


# ---------------------------------------------------------------------------
# Проверка 1. Файл и контейнер
# ---------------------------------------------------------------------------

def _scan_suspicious_keys(ctx: PDFContext) -> tuple[set, bool]:
    """Поиск подозрительных ключей в объектах PDF. Возвращает (ключи, достоверность)."""
    keys: set[str] = set()
    trusted = False
    if ctx.pdf is not None:
        try:
            for obj in ctx.pdf.objects:
                try:
                    if isinstance(obj, pikepdf.Dictionary) or isinstance(obj, pikepdf.Stream):
                        for k in obj.keys():
                            keys.add(str(k))
                except Exception:
                    continue
            trusted = True
        except Exception:
            trusted = False
    if not trusted:
        # грубый резервный скан по сырым байтам (может ловить содержимое потоков)
        for token in (b"/JavaScript", b"/JS", b"/Launch", b"/EmbeddedFile", b"/OpenAction",
                      b"/AA", b"/RichMedia", b"/XFA", b"/AcroForm"):
            if token in ctx.raw:
                keys.add(token.decode("ascii"))
    return keys, trusted


def _collect_annotations(ctx: PDFContext) -> list[str]:
    """Типы аннотаций по всем страницам (строки /Subtype)."""
    subtypes: list[str] = []
    if ctx.pdf is not None:
        try:
            for page in ctx.pdf.pages:
                annots = page.get("/Annots")
                if annots is None:
                    continue
                for a in annots:
                    try:
                        st = a.get("/Subtype")
                        subtypes.append(str(st) if st is not None else "Unknown")
                    except Exception:
                        subtypes.append("Unknown")
            return subtypes
        except Exception:
            pass
    if ctx.doc is not None:
        for i in range(ctx.pages):
            try:
                page = ctx.doc.load_page(i)
                for a in page.annots() or []:
                    subtypes.append("/" + a.type[1].capitalize() if a.type else "Unknown")
            except Exception:
                continue
    return subtypes


def _collect_layers(ctx: PDFContext) -> dict:
    """Информация о слоях (Optional Content Groups): всего и выключено по умолчанию."""
    info = {"total": 0, "off": 0, "available": False}
    if ctx.pdf is None:
        return info
    try:
        root = ctx.pdf.Root
        ocp = root.get("/OCProperties")
        if ocp is None:
            info["available"] = True
            return info
        info["available"] = True
        ocgs = ocp.get("/OCGs")
        ocg_list = list(ocgs) if ocgs is not None else []
        info["total"] = len(ocg_list)
        off_refs = set()
        d = ocp.get("/D")
        if d is not None and d.get("/OFF") is not None:
            for ref in d.get("/OFF"):
                off_refs.add(str(ref.objgen))
        for ref in ocg_list:
            try:
                obj = ref
                usage = obj.get("/Usage")
                hidden = str(ref.objgen) in off_refs
                if usage is not None:
                    view = usage.get("/View")
                    if view is not None and view.get("/ViewState") is not None:
                        if str(view.get("/ViewState")) in ("/OFF", "/Off"):
                            hidden = True
                    if view is not None and str(view.get("/ViewState")) in ("/OFF", "/Off"):
                        hidden = True
                    prn = usage.get("/Print")
                    if prn is not None and str(prn.get("/PrintState")) in ("/OFF", "/Off"):
                        hidden = True
                if hidden:
                    info["off"] += 1
            except Exception:
                continue
    except Exception:
        pass
    return info


def check_container(ctx: PDFContext) -> list:
    """Проверка 1: файл и контейнер PDF."""
    out: list = []
    size = len(ctx.data)
    doc = ctx.doc
    raw = ctx.raw

    header_match = re.search(rb"%PDF-(\d\.\d)", raw[:2048])
    header_offset = raw.find(b"%PDF-")
    if header_match:
        version = header_match.group(1).decode("ascii")
    else:
        version = "—"
    if header_offset > 0:
        out.append(F("Заголовок PDF", "warn",
                     f"Перед заголовком %PDF- обнаружено {header_offset} байт посторонних данных — "
                     "документ мог быть пересобран или обрезан."))
    elif header_offset < 0:
        out.append(F("Заголовок PDF", "warn", "В файле не найден заголовок %PDF-."))

    enc = bool(getattr(doc, "is_encrypted", False)) if doc is not None else False
    pages = ctx.pages
    out.append(F("Файл и контейнер", "info",
                 f"размер {_fmt_size(size)}, страниц: {pages}, версия PDF: {version}, "
                 f"шифрование: {'да' if enc else 'нет'}"))

    # размер
    if size < MIN_SANE_FILE_SIZE:
        out.append(F("Размер файла", "warn",
                     f"Файл подозрительно маленький ({size} байт) — возможно, это не полноценный чек."))
    if size > MAX_FILE_SIZE:
        out.append(F("Размер файла", "warn",
                     f"Файл крупный ({_fmt_size(size)}) — для банковского чека нетипично."))

    # число страниц
    if pages == 0:
        out.append(F("Страницы", "fail", "В документе нет страниц."))
    elif pages > MAX_SANE_PAGES:
        out.append(F("Страницы", "warn",
                     f"Страниц: {pages} — типичный чек занимает 1 страницу."))
    elif pages > 1:
        out.append(F("Страницы", "info", f"Страниц: {pages}."))

    # версия и шифрование
    if version != "—":
        try:
            major, minor = version.split(".")
            if (int(major), int(minor)) >= (2, 0):
                out.append(F("Версия PDF", "info", f"PDF {version} (PDF 2.0 — редкий формат для чеков)."))
        except ValueError:
            pass
    if enc:
        out.append(F("Шифрование", "warn",
                     "PDF зашифрован: часть структуры и метаданных может быть недоступна для анализа."))

    # инкрементальные обновления
    eof_count = raw.count(b"%%EOF")
    startxref_count = raw.count(b"startxref")
    if eof_count > 1 or startxref_count > 1:
        out.append(F("Инкрементальные обновления", "fail",
                     f"Найдено повторных %%EOF: {eof_count}, startxref: {startxref_count}. "
                     "Документ дописывался после первоначальной генерации (инкрементальное обновление) — "
                     "типичный признак правки суммы/реквизитов после подписания.", weight=45))
    elif eof_count == 0:
        out.append(F("Структура PDF", "warn", "В файле отсутствует маркер %%EOF — структура повреждена."))
    else:
        out.append(F("Инкрементальные обновления", "info",
                     "Инкрементальных обновлений нет (один %%EOF)."))

    # данные после последнего %%EOF
    last_eof = raw.rfind(b"%%EOF")
    if last_eof >= 0:
        trailing = raw[last_eof + 5:].strip(b"\r\n\t \x00")
        if len(trailing) > 16:
            out.append(F("Данные после %%EOF", "warn",
                         f"После последнего %%EOF обнаружено {len(trailing)} байт данных — "
                         "файл мог быть дописан вручную."))

    # линейность
    linearized = False
    if ctx.pdf is not None:
        try:
            linearized = bool(ctx.pdf.is_linearized)
        except Exception:
            linearized = False
    if b"/Linearized" in raw[:4096]:
        linearized = True
    out.append(F("Линеаризация", "info",
                 "PDF линеаризован (оптимизирован для веб-просмотра)." if linearized
                 else "PDF не линеаризован (обычный вид для генератора чека)."))

    # подозрительные объекты
    keys, trusted = _scan_suspicious_keys(ctx)
    source_note = "" if trusted else " (грубое сканирование по байтам)"
    if "/JavaScript" in keys or "/JS" in keys:
        out.append(F("Встроенный JavaScript", "fail",
                     f"В документе найден исполняемый код JavaScript (/JavaScript//JS){source_note}. "
                     "Банковские чеки не содержат скриптов.", weight=45))
    if "/OpenAction" in keys or "/AA" in keys:
        out.append(F("Автозапуск действий", "warn",
                     f"Найдены /OpenAction или /AA — действия, выполняемые при открытии/событиях{source_note}."))
    if "/RichMedia" in keys or "/Launch" in keys:
        out.append(F("Активное содержимое", "fail",
                     f"Найдены /RichMedia или /Launch — активные объекты{source_note}.", weight=45))
    if "/XFA" in keys or "/AcroForm" in keys:
        out.append(F("Интерактивная форма", "warn",
                     f"Найдена форма /AcroForm или /XFA — банковский чек обычно не является заполняемой формой{source_note}."))

    # вложения
    attachments: list[str] = []
    if ctx.pdf is not None:
        try:
            names = ctx.pdf.Root.get("/Names")
            if names is not None:
                ef = names.get("/EmbeddedFiles")
                if ef is not None:
                    attachments.append("EmbeddedFiles")
        except Exception:
            pass
    if doc is not None:
        try:
            emb = doc.embfile_names()
            if emb:
                attachments.extend(emb)
        except Exception:
            pass
    if "/EmbeddedFile" in keys and not attachments:
        attachments.append("/EmbeddedFile")
    if attachments:
        uniq = sorted({str(a) for a in attachments})
        out.append(F("Вложения", "fail",
                     f"В PDF встроены вложения: {', '.join(uniq[:5])} — крайне нетипично для чека.",
                     weight=40))
    else:
        out.append(F("Вложения", "info", "Встроенных вложений нет."))

    # аннотации
    annots = _collect_annotations(ctx)
    if annots:
        link_like = {"/Link", "/Widget", "Link"}
        non_link = [a for a in annots if str(a) not in link_like]
        if non_link:
            out.append(F("Аннотации", "warn",
                         f"Аннотаций: {len(annots)}, в т.ч. не-ссылки: {', '.join(sorted(set(non_link))[:5])} — "
                         "посторонние объекты поверх содержимого чека."))
        else:
            out.append(F("Аннотации", "info",
                         f"Аннотаций: {len(annots)} (только ссылки /Link)."))
    else:
        out.append(F("Аннотации", "info", "Аннотаций нет."))

    # скрытые слои
    layers = _collect_layers(ctx)
    if layers["total"] > 0:
        if layers["off"] > 0:
            out.append(F("Скрытые слои", "warn",
                         f"В документе {layers['total']} слоёв (Optional Content Groups), "
                         f"из них скрыто по умолчанию: {layers['off']} — часть содержимого может быть не видна при печати."))
        else:
            out.append(F("Слои (OCG)", "info",
                         f"В документе {layers['total']} слоёв, все видимы по умолчанию."))
    else:
        out.append(F("Слои (OCG)", "info", "Слоёв (Optional Content Groups) нет."))
    return out


# ---------------------------------------------------------------------------
# Проверка 2. Метаданные
# ---------------------------------------------------------------------------

def _collect_metadata(ctx: PDFContext) -> dict:
    if ctx.metadata_cache is not None:
        return ctx.metadata_cache
    meta = {
        "producer": "", "creator": "", "creation_date": None, "mod_date": None,
        "creation_raw": "", "mod_raw": "", "title": "", "author": "",
        "xmp": "", "has_docinfo": False, "format": "",
    }
    doc = ctx.doc
    if doc is not None:
        try:
            md = doc.metadata or {}
            meta["producer"] = (md.get("producer") or "").strip()
            meta["creator"] = (md.get("creator") or "").strip()
            meta["creation_raw"] = (md.get("creationDate") or "").strip()
            meta["mod_raw"] = (md.get("modDate") or "").strip()
            meta["title"] = (md.get("title") or "").strip()
            meta["author"] = (md.get("author") or "").strip()
            meta["format"] = (md.get("format") or "").strip()
            meta["creation_date"] = _parse_pdf_date(meta["creation_raw"])
            meta["mod_date"] = _parse_pdf_date(meta["mod_raw"])
        except Exception:
            pass
        try:
            meta["xmp"] = doc.get_xml_metadata() or ""
        except Exception:
            meta["xmp"] = ""
    if not any([meta["producer"], meta["creator"], meta["creation_raw"], meta["mod_raw"]]) and ctx.pdf is not None:
        try:
            di = ctx.pdf.docinfo
            meta["producer"] = str(di.get("/Producer", "") or "").strip()
            meta["creator"] = str(di.get("/Creator", "") or "").strip()
            meta["creation_raw"] = str(di.get("/CreationDate", "") or "").strip()
            meta["mod_raw"] = str(di.get("/ModDate", "") or "").strip()
            meta["creation_date"] = _parse_pdf_date(meta["creation_raw"])
            meta["mod_date"] = _parse_pdf_date(meta["mod_raw"])
        except Exception:
            pass
    meta["xmp_meaningful"] = _xmp_is_meaningful(meta["xmp"])
    if cdate_missing := (meta["creation_date"] is None):
        for tag in ("xmp:CreateDate", "pdf:CreationDate"):
            dt = _extract_xmp_date(meta["xmp"], tag)
            if dt is not None:
                meta["creation_date"] = dt
                meta["creation_raw"] = meta["creation_raw"] or dt.strftime("XMP:%Y%m%d%H%M%S")
                break
    if meta["mod_date"] is None:
        for tag in ("xmp:ModifyDate", "pdf:ModDate"):
            dt = _extract_xmp_date(meta["xmp"], tag)
            if dt is not None:
                meta["mod_date"] = dt
                meta["mod_raw"] = meta["mod_raw"] or dt.strftime("XMP:%Y%m%d%H%M%S")
                break
    meta["has_docinfo"] = any([
        meta["producer"], meta["creator"], meta["creation_raw"], meta["mod_raw"],
        meta["creation_date"] is not None, meta["mod_date"] is not None,
    ])
    ctx.metadata_cache = meta
    return meta


def _xmp_is_meaningful(xmp: str | None) -> bool:
    """Есть ли в XMP реальные данные, а не пустая заготовка <rdf:RDF/>."""
    if not xmp or not xmp.strip():
        return False
    text = re.sub(r"<\?xpacket[^>]*\?>", "", xmp)
    text = re.sub(r"<[^>]+>", "", text).strip()
    if text:
        return True
    for m in re.finditer(r"<rdf:Description\b([^>]*)>", xmp):
        attrs = re.findall(r"([\w:.-]+)\s*=\s*[\"'][^\"']*[\"']", m.group(1))
        if any(not a.lower().startswith("xmlns") and a.lower() != "rdf:about" for a in attrs):
            return True
    return False


def _extract_xmp_date(xmp: str, tag: str) -> _dt.datetime | None:
    if not xmp:
        return None
    for pattern in (rf"<{re.escape(tag)}>([^<]+)</{re.escape(tag)}>",
                    rf"{re.escape(tag)}\s*=\s*\"([^\"]+)\""):
        m = re.search(pattern, xmp)
        if m:
            dt = _parse_iso_date(m.group(1))
            if dt is not None:
                return dt
    return None


def _parse_iso_date(value: str | None) -> _dt.datetime | None:
    if not value:
        return None
    s = value.strip()
    m = re.match(
        r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?)?"
        r"(Z|[+-]\d{2}:?\d{2})?",
        s,
    )
    if not m:
        return None
    try:
        dt = _dt.datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
        )
    except ValueError:
        return None
    tz = m.group(7)
    if tz:
        if tz == "Z":
            offset = _dt.timedelta(0)
        else:
            sign = -1 if tz.startswith("-") else 1
            digits = tz[1:].replace(":", "")
            offset = sign * _dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
        return (dt.replace(tzinfo=_dt.timezone(offset))
                .astimezone(_MSK_TZ).replace(tzinfo=None))
    return dt


def _find_signature(text: str, signatures: dict) -> list[str]:
    low = text.lower()
    found = []
    for key, label in signatures.items():
        if key in low and label not in found:
            found.append(label)
    return found


def check_metadata(ctx: PDFContext) -> list:
    """Проверка 2: метаданные документа (Producer, Creator, даты, XMP)."""
    out: list = []
    meta = _collect_metadata(ctx)
    fields = _ensure_fields(ctx)
    has_xmp = bool(meta.get("xmp_meaningful"))
    combined = " ".join([meta["producer"], meta["creator"], meta["xmp"] if has_xmp else ""])

    if not meta["has_docinfo"] and not has_xmp:
        out.append(F("Метаданные", "warn",
                     "Метаданные (Producer, Creator, CreationDate/ModDate, XMP) полностью отсутствуют — "
                     "у банковского чека обычно они есть."))
        return out

    out.append(F("Метаданные", "info",
                 f"Producer: {meta['producer'] or '—'}; Creator: {meta['creator'] or '—'}; "
                 f"CreationDate: {meta['creation_raw'] or '—'}; ModDate: {meta['mod_raw'] or '—'}; "
                 f"XMP: {'присутствует' if has_xmp else 'отсутствует'}"))

    # редакторы и сервисы обработки
    editors = _find_signature(combined, EDITOR_SIGNATURES)
    if editors:
        out.append(F("Создано в редакторе", "fail",
                     f"Метаданные указывают на редактор/сервис: {', '.join(editors)}. "
                     "Банковские генераторы чеков не используют Canva/Photoshop/Word/офисные редакторы.",
                     weight=45))

    # следы браузера/системной печати — допустимы для легально сохранённой квитанции
    printed = _find_signature(combined, PRINT_SIGNATURES)
    if printed and not editors:
        out.append(F("Печать/браузер", "info",
                     f"Метаданные указывают на сохранение через печать/браузер ({', '.join(printed)}). "
                     "Само по себе не является признаком подделки."))

    # библиотеки-генераторы
    gens = _find_signature(combined, GENERATOR_SIGNATURES)
    if gens:
        out.append(F("PDF-генератор общего назначения", "warn",
                     f"Метаданные указывают на библиотеку генерации PDF: {', '.join(gens)}. "
                     "Для банковского чека нетипично (чек обычно печатает биллинг банка)."))

    # банковский генератор
    if not editors and not gens:
        bank_hits = [s for s in BANK_SIGNATURES if s in combined.lower()]
        if bank_hits:
            out.append(F("Генератор банка", "info",
                         f"Producer/Creator похожи на банковский генератор ({', '.join(bank_hits[:3])})."))

    # XMP
    if has_xmp:
        editors_xmp = _find_signature(meta["xmp"], EDITOR_SIGNATURES)
        if editors_xmp and not editors:
            out.append(F("XMP-метаданные", "fail",
                         f"В XMP-метаданных найден редактор: {', '.join(editors_xmp)}.", weight=40))
        else:
            out.append(F("XMP-метаданные", "info", "XMP-метаданные присутствуют."))
    else:
        out.append(F("XMP-метаданные", "info", "XMP-метаданные отсутствуют."))

    now = _dt.datetime.now(_MSK_TZ).replace(tzinfo=None)
    receipt_date: _dt.date | None = fields.primary_date

    # даты создания/изменения
    if meta["creation_date"] is None and meta["mod_date"] is None:
        out.append(F("Даты метаданных", "warn",
                     "В метаданных отсутствуют CreationDate и ModDate — невозможно проверить давность создания PDF."))
    else:
        if meta["creation_date"] is None:
            out.append(F("CreationDate", "warn", "CreationDate отсутствует, есть только ModDate."))
        if meta["mod_date"] is None:
            out.append(F("ModDate", "info", "ModDate отсутствует."))

    cdate = meta["creation_date"]
    mdate = meta["mod_date"]

    if cdate is not None:
        if cdate > now + _dt.timedelta(days=1):
            out.append(F("Дата создания в будущем", "warn",
                         f"CreationDate ({_fmt_date(cdate)}) позже текущей даты — метаданные недостоверны."))
        if receipt_date is not None:
            days_after = (cdate.date() - receipt_date).days
            if days_after >= 2:
                out.append(F("Дата создания позже даты чека", "fail",
                             f"PDF создан {_fmt_date(cdate)}, а дата в чеке — {_fmt_date(receipt_date)}. "
                             "Документ создан после заявленной даты операции — признак подделки.",
                             weight=40))
            elif days_after == 1:
                out.append(F("Дата создания позже даты чека", "warn",
                             f"PDF создан {_fmt_date(cdate)} — на следующий день после даты чека "
                             f"({_fmt_date(receipt_date)}). Возможна разница часовых поясов или "
                             "сохранение чека на следующий день.", weight=4))
            elif (receipt_date - cdate.date()).days > 30:
                out.append(F("Дата создания PDF", "warn",
                             f"PDF создан {_fmt_date(cdate)} — за {(receipt_date - cdate.date()).days} дн. "
                             f"до даты чека ({_fmt_date(receipt_date)}). Обычно чек генерируется в день операции."))
            else:
                out.append(F("Соответствие дат", "info",
                             f"CreationDate ({_fmt_date(cdate)}) согласуется с датой чека ({_fmt_date(receipt_date)})."))
        if mdate is not None and mdate > cdate + _dt.timedelta(seconds=60):
            out.append(F("ModDate позже CreationDate", "warn",
                         f"Документ изменялся после создания: CreationDate {_fmt_date(cdate)}, "
                         f"ModDate {_fmt_date(mdate)}."))
    return out


# ---------------------------------------------------------------------------
# Проверка 3. Шрифты
# ---------------------------------------------------------------------------

def _collect_fonts(ctx: PDFContext) -> list[dict]:
    """Список шрифтов документа с признаками встроенности/subset/Type3."""
    doc = ctx.doc
    result: list[dict] = []
    seen: set = set()
    if doc is None:
        return result
    for pno in range(ctx.pages):
        try:
            page = doc.load_page(pno)
            fonts = page.get_fonts(full=True) or []
        except Exception:
            continue
        for entry in fonts:
            try:
                xref, ext, ftype, basefont = entry[0], entry[1], entry[2], entry[3]
            except Exception:
                continue
            key = (xref, basefont)
            if key in seen:
                continue
            seen.add(key)
            embedded = False
            if xref:
                try:
                    extracted = doc.extract_font(xref)
                    content = extracted[3] if extracted and len(extracted) > 3 else b""
                    embedded = bool(content)
                    if not embedded and ext not in ("", "n/a", None):
                        # для некоторых типов (Type3) содержимого может не быть,
                        # но шрифт всё равно описан в документе
                        embedded = ftype == "Type3"
                except Exception:
                    embedded = False
            subset = "+" in (basefont or "")
            is_type3 = str(ftype).lower() in ("type3", "type 3")
            result.append({
                "xref": xref, "ext": ext, "type": ftype, "basefont": basefont or "?",
                "name": entry[4] if len(entry) > 4 else "", "encoding": entry[5] if len(entry) > 5 else "",
                "embedded": embedded, "subset": subset, "type3": is_type3,
                "whitelisted": _font_whitelisted(basefont or ""),
                "page": pno + 1,
            })
    return result


def check_fonts(ctx: PDFContext) -> list:
    """Проверка 3: шрифты документа."""
    out: list = []
    has_text = bool(ctx.all_text.strip())
    fonts = _collect_fonts(ctx)
    if not fonts:
        if has_text:
            out.append(F("Шрифты", "warn",
                         "Текстовый слой есть, но описания шрифтов не найдены — структура документа нетипична."))
        else:
            out.append(F("Шрифты", "warn",
                         "Шрифты не обнаружены: документ не содержит текстового слоя (скан/картинка). "
                         "Проверка шрифтов и текста невозможна."))
        return out

    out.append(F("Шрифты", "info",
                 f"Шрифтов в документе: {len(fonts)}: "
                 + ", ".join(sorted({f['basefont'] for f in fonts}))[:300]))

    if not has_text:
        out.append(F("Текстовый слой", "warn",
                     "Текст в документе не извлекается: вероятно, это изображение (скан). "
                     "Проверка шрифтов и текстовых признаков ограничена."))

    not_embedded = sorted({f["basefont"] for f in fonts if not f["embedded"]})
    unknown = sorted({f["basefont"] for f in fonts if not f["whitelisted"]})
    type3 = sorted({f["basefont"] for f in fonts if f["type3"]})
    subsets = sorted({f["basefont"] for f in fonts if f["subset"]})
    standard = sorted({f["basefont"] for f in fonts if f["type"] in ("Type1", "TrueType")})

    if not_embedded:
        out.append(F("Не встроенные шрифты", "warn",
                     f"Шрифты без встроенного файла: {', '.join(not_embedded[:8])}. "
                     "В сгенерированном банком чеке шрифты обычно встроены (embedding)."))
    if type3:
        out.append(F("Шрифты Type3", "warn",
                     f"Обнаружены шрифты Type3: {', '.join(type3[:8])}. Type3 — самодельные векторные "
                     "шрифты (построены из графических операторов), часто используются для подмены текста.",
                     weight=12))
    if unknown:
        # Незнакомый шрифт — не признак подделки: банки используют собственные шрифты.
        out.append(F("Шрифты вне белого списка", "info",
                     f"Шрифты, не входящие в белый список типичных банковских генераторов: "
                     f"{', '.join(unknown[:10])}. Само по себе не является признаком подделки."))
    if subsets:
        out.append(F("Subset-шрифты", "info",
                     f"Шрифты с subset-префиксом (встроена только используемая часть глифов): {len(subsets)} шт. — "
                     "это нормально для банковских чеков."))
    if not not_embedded and not type3:
        out.append(F("Шрифты в порядке", "info",
                     "Все шрифты встроены и входят в белый список типичных банковских шрифтов"
                     + f" (типы: {', '.join(sorted({str(f['type']) for f in fonts}))})"))
    return out


# ---------------------------------------------------------------------------
# Проверка 4. Текст и рендер
# ---------------------------------------------------------------------------

def _is_white_color(color: Iterable | None) -> bool:
    if not color:
        return False
    vals = list(color)
    if not vals:
        return False
    if len(vals) == 4:  # CMYK: 0 чернил = белый
        return all(float(c) <= 0.06 for c in vals)
    try:
        floats = [float(c) for c in vals]
    except (TypeError, ValueError):
        return False
    if max(floats) <= 1.0:
        return min(floats) >= 0.92
    return min(floats) >= 235


def _span_text(span: dict) -> str:
    chars = span.get("chars") or []
    parts = []
    for ch in chars:
        try:
            parts.append(chr(ch[0]))
        except Exception:
            continue
    return "".join(parts)


def _span_bbox(span: dict) -> fitz.Rect:
    b = span.get("bbox")
    if b is None:
        return fitz.Rect()
    try:
        return fitz.Rect(b)
    except Exception:
        return fitz.Rect()


def _collect_text_spans(ctx: PDFContext) -> list[dict]:
    """Все текстовые спаны документа с render mode, цветом, bbox и текстом."""
    spans: list[dict] = []
    doc = ctx.doc
    if doc is None:
        return spans
    for pno in range(ctx.pages):
        try:
            page = doc.load_page(pno)
            trace = page.get_texttrace() or []
        except Exception:
            continue
        page_rect = page.rect
        for span in trace:
            text = _span_text(span)
            if not text.strip():
                continue
            bbox = _span_bbox(span)
            rmode = int(span.get("type", 0) or 0)
            color = span.get("color")
            opacity = span.get("opacity", 1.0)
            if opacity is None:
                opacity = 1.0
            try:
                opacity = float(opacity)
            except (TypeError, ValueError):
                opacity = 1.0
            outside = (bbox.width <= 0 or bbox.height <= 0 or
                       bbox.x1 < page_rect.x0 - 1 or bbox.x0 > page_rect.x1 + 1 or
                       bbox.y1 < page_rect.y0 - 1 or bbox.y0 > page_rect.y1 + 1)
            spans.append({
                "page": pno, "text": text, "bbox": bbox, "render_mode": rmode,
                "color": color, "opacity": opacity, "white": _is_white_color(color),
                "invisible": rmode == 3, "outside": outside,
                "font": span.get("font"), "size": span.get("size", 0),
                "page_rect": page_rect,
            })
    return spans


def _collect_images(ctx: PDFContext) -> list[dict]:
    """Растровые изображения страниц с долей покрытия площади страницы."""
    images: list[dict] = []
    doc = ctx.doc
    if doc is None:
        return images
    for pno in range(ctx.pages):
        try:
            page = doc.load_page(pno)
            infos = page.get_image_info(xrefs=True) or []
        except Exception:
            continue
        page_rect = page.rect
        page_area = max(page_rect.width * page_rect.height, 1.0)
        for info in infos:
            try:
                rect = fitz.Rect(info.get("bbox", (0, 0, 0, 0)))
            except Exception:
                continue
            clipped = rect & page_rect
            area = max(clipped.width, 0) * max(clipped.height, 0)
            images.append({
                "page": pno, "xref": info.get("xref", 0), "bbox": rect,
                "width": info.get("width", 0), "height": info.get("height", 0),
                "coverage": area / page_area, "colorspace": info.get("cs-name", ""),
            })
    return images


def _render_gray(page, dpi: int) -> np.ndarray:
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8)
    arr = arr.reshape(pix.height, pix.stride)[:, :pix.width]
    return arr.copy()


def _image_only_render(ctx: PDFContext, pno: int, dpi: int) -> np.ndarray | None:
    """Рендер страницы только из её растровых изображений (без текста/векторов)."""
    doc = ctx.doc
    try:
        src_page = doc.load_page(pno)
        rect = src_page.rect
        tmp = fitz.open()
        new_page = tmp.new_page(width=rect.width, height=rect.height)
        infos = src_page.get_image_info(xrefs=True) or []
        inserted = 0
        for info in infos:
            xref = info.get("xref", 0)
            if not xref:
                continue
            try:
                extracted = doc.extract_image(xref)
                stream = extracted.get("image")
                if not stream:
                    continue
                bbox = fitz.Rect(info.get("bbox", (0, 0, 0, 0)))
                if bbox.is_empty or bbox.is_infinite:
                    continue
                new_page.insert_image(bbox, stream=stream)
                inserted += 1
            except Exception:
                continue
        if inserted == 0:
            tmp.close()
            return None
        arr = _render_gray(new_page, dpi)
        tmp.close()
        return arr
    except Exception:
        return None


def check_text_and_render(ctx: PDFContext) -> list:
    """Проверка 4: текстовый слой, растровые подмены, невидимый текст, наложения."""
    out: list = []
    doc = ctx.doc
    if doc is None:
        return [F("Текст и рендер", "fail", "PDF не открылся, анализ текста и рендера невозможен.")]

    has_text = bool(ctx.all_text.strip())
    if not has_text:
        out.append(F("Текстовый слой", "warn",
                     "Текстовый слой отсутствует: страница — растровое изображение (скан/картинка). "
                     "Извлечь реквизиты и проверить шрифты невозможно, изображение можно проверить только визуально."))
    else:
        out.append(F("Текстовый слой", "info",
                     f"Текстовый слой присутствует: {len(ctx.all_text.strip())} символов."))

    images = _collect_images(ctx)
    spans = _collect_text_spans(ctx)

    for pno in range(ctx.pages):
        page_imgs = [im for im in images if im["page"] == pno]
        page_spans = [s for s in spans if s["page"] == pno]
        page_full = [im for im in page_imgs if im["coverage"] >= 0.5]

        if page_imgs:
            out.append(F("Изображения", "info",
                         f"Стр. {pno + 1}: растровых изображений {len(page_imgs)}, "
                         f"максимальное покрытие страницы {max(im['coverage'] for im in page_imgs) * 100:.0f}%"
                         + (" (есть полноформатное изображение на всю страницу)." if page_full else ".")))

        if not page_spans:
            continue

        invisible = [s for s in page_spans if s["invisible"]]
        white = [s for s in page_spans if s["white"] and not s["invisible"]]
        outside = [s for s in page_spans if s["outside"]]
        transparent = [s for s in page_spans if s["opacity"] < 0.15 and not s["invisible"]]

        if invisible:
            chars = sum(len(s["text"]) for s in invisible)
            sample = invisible[0]["text"].strip().replace("\n", " ")[:80]
            out.append(F("Невидимый текст (render mode 3)", "fail",
                         f"Стр. {pno + 1}: {len(invisible)} фрагм. ({chars} симв.) нарисованы в режиме "
                         f"невидимого текста (render mode 3). Пример: «{sample}». "
                         "Скрытый слой поверх изображения — классический способ подмены реквизитов.",
                         weight=45))
        if white:
            chars = sum(len(s["text"]) for s in white)
            sample = white[0]["text"].strip().replace("\n", " ")[:80]
            out.append(F("Белый/почти белый текст", "fail",
                         f"Стр. {pno + 1}: {len(white)} фрагм. ({chars} симв.) белым цветом на светлом фоне. "
                         f"Пример: «{sample}». Такой текст не виден при чтении, но извлекается программами.",
                         weight=45))
        if transparent:
            chars = sum(len(s["text"]) for s in transparent)
            out.append(F("Полупрозрачный текст", "warn",
                         f"Стр. {pno + 1}: {len(transparent)} фрагм. ({chars} симв.) с прозрачностью менее 15%."))
        if outside:
            chars = sum(len(s["text"]) for s in outside)
            out.append(F("Текст за пределами страницы", "warn",
                         f"Стр. {pno + 1}: {len(outside)} фрагм. ({chars} симв.) расположены за границей страницы "
                         "(не видны на печати, но присутствуют в файле)."))

        # наложения текста
        visible = [s for s in page_spans if not s["outside"] and s["bbox"].width > 0]
        overlaps = 0
        checked = visible[:150]
        for i in range(len(checked)):
            a = checked[i]
            for j in range(i + 1, len(checked)):
                b = checked[j]
                inter = a["bbox"] & b["bbox"]
                if inter.is_empty:
                    continue
                inter_area = inter.width * inter.height
                min_area = min(a["bbox"].width * a["bbox"].height, b["bbox"].width * b["bbox"].height)
                if min_area <= 0:
                    continue
                if inter_area / min_area > 0.4 and a["text"].strip() != b["text"].strip():
                    overlaps += 1
        if overlaps:
            out.append(F("Наложения текста", "warn",
                         f"Стр. {pno + 1}: найдено {overlaps} пар пересекающихся текстовых фрагментов "
                         "с разным содержимым — один текст может перекрывать другой (подмена поверх оригинала)."))

        # полноформатное изображение + текстовый слой: совпадает ли текст с видимым
        if page_full:
            page_obj = doc.load_page(pno)
            dpi = RENDER_DPI
            full_render = _render_gray(page_obj, dpi)
            img_only = _image_only_render(ctx, pno, dpi)
            if img_only is not None and img_only.shape == full_render.shape:
                scale = full_render.shape[1] / max(page_obj.rect.width, 1.0)
                not_visible = []
                for s in page_spans:
                    bbox = s["bbox"]
                    x0 = int(max(0, bbox.x0 * scale))
                    y0 = int(max(0, bbox.y0 * scale))
                    x1 = int(min(full_render.shape[1], bbox.x1 * scale))
                    y1 = int(min(full_render.shape[0], bbox.y1 * scale))
                    if x1 <= x0 or y1 <= y0:
                        continue
                    region_full = full_render[y0:y1, x0:x1].astype(np.int16)
                    region_img = img_only[y0:y1, x0:x1].astype(np.int16)
                    diff = np.abs(region_full - region_img)
                    changed_ratio = float(np.mean(diff > 30))
                    if changed_ratio < 0.002:
                        not_visible.append(s)
                if not_visible:
                    chars = sum(len(s["text"]) for s in not_visible)
                    sample = not_visible[0]["text"].strip().replace("\n", " ")[:80]
                    out.append(F("Текст не совпадает с видимым изображением", "fail",
                                 f"Стр. {pno + 1}: полноформатное изображение + текстовый слой. "
                                 f"{len(not_visible)} фрагм. ({chars} симв.) не отображаются на итоговом рендере "
                                 f"(текст скрыт под изображением или невидим). Пример: «{sample}». "
                                 "Видимое содержимое чека — картинка, а извлекаемый текст — другой.",
                                 weight=50))
                else:
                    out.append(F("Текст поверх изображения", "info",
                                 f"Стр. {pno + 1}: полноформатное изображение и текстовый слой; "
                                 "текст реально отображается на рендере (сопоставление областей выполнено)."))
            else:
                out.append(F("Сопоставление текста и рендера", "warn",
                             f"Стр. {pno + 1}: не удалось сопоставить текстовый слой с полноформатным изображением."))
    return out


# ---------------------------------------------------------------------------
# Проверка 5. Содержимое и согласованность
# ---------------------------------------------------------------------------

_DATE_PATTERNS = [
    (re.compile(r"(?<!\d)(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})(?!\d)"), "dd.mm.yyyy"),
    (re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)"), "yyyy-mm-dd"),
]
_MONTH_WORD_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s+(" + "|".join(_MONTH_WORDS) + r")\s+(\d{4})(?!\d)", re.IGNORECASE)

_LABEL_FIELDS = [
    ("goods", [r"сумма товаров(?: и услуг)?", r"стоимость товаров(?: и услуг)?", r"сумма покупки",
               r"итого по товарам"]),
    ("commission", [r"комиссия(?: банка)?", r"комиссия за (?:перевод|операцию|плат[её]ж)", r"вознаграждение"]),
    ("total", [r"итого(?: к оплате| к переводу| к списанию)?", r"всего(?: к оплате| к списанию)?",
               r"итоговая сумма", r"к оплате", r"сумма операции", r"сумма платежа", r"сумма перевода",
               r"сумма чека", r"сумма"]),
]


def _match_labeled_amounts(text: str) -> dict:
    """Поиск сумм по меткам (Сумма/Комиссия/Итого и т.п.)."""
    found: dict[str, list[tuple[str, float]]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        for field_name, labels in _LABEL_FIELDS:
            matched = False
            for label in labels:
                m = re.match(r"^" + label + r"\b\s*(?:[:–—\-]|\u20bd|rub|руб\.?|$)\s*", low)
                if not m:
                    continue
                if label == r"сумма":
                    rest = low[m.end():].strip()
                    nxt = rest.split(" ", 1)[0] if rest else ""
                    if nxt.startswith(("товар", "без", "ндс", "скидк", "прописью", "комисси", "возврат", "к выдаче")):
                        continue
                num_match = re.search(NUM_PATTERN, low[m.end():])
                if not num_match:
                    continue
                value = _parse_amount(num_match.group(0).strip())
                if value is None:
                    continue
                label_text = line[:m.end()].strip(" :–—-\t")
                found.setdefault(field_name, []).append((label_text, value))
                matched = True
                break
            if matched:
                break
    return found


def _extract_dates(text: str) -> tuple[list, list, list, _dt.date | None]:
    dates: list = []
    formats: list = []
    invalid: list = []
    labeled_dates: list = []
    priority_dates: list = []

    def _try_date(day: int, month: int, year: int, raw: str, fmt: str,
                  collect_invalid: bool = False):
        if year < 100:
            year += 2000
        try:
            d = _dt.date(year, month, day)
        except ValueError:
            if collect_invalid and raw not in invalid:
                invalid.append(raw)
            return None
        dates.append(d)
        if fmt not in formats:
            formats.append(fmt)
        return d

    priority_label_re = re.compile(
        r"дата\s*(?:и\s+время\s*)?(?:операции|платежа|перевода|покупки|чека|документа|квитанции|списания)?\b"
    )
    # даты рядом со словом «дата» (только здесь фиксируем невалидные даты —
    # чтобы случайные числа вроде номеров/адресов не давали ложный «fail»)
    for line in text.splitlines():
        low = line.lower()
        if "дата" not in low and "date" not in low:
            continue
        if "рожд" in low:
            continue
        is_priority = bool(priority_label_re.search(low))
        for pat, fmt in _DATE_PATTERNS:
            for m in pat.finditer(line):
                g = m.groups()
                if fmt == "dd.mm.yyyy":
                    d = _try_date(int(g[0]), int(g[1]), int(g[2]), m.group(0), fmt, collect_invalid=True)
                else:
                    d = _try_date(int(g[2]), int(g[1]), int(g[0]), m.group(0), fmt, collect_invalid=True)
                if d:
                    labeled_dates.append(d)
                    if is_priority:
                        priority_dates.append(d)
        for m in _MONTH_WORD_RE.finditer(line):
            month = _MONTH_WORD_TO_NUM.get(m.group(2).lower())
            if month:
                d = _try_date(int(m.group(1)), month, int(m.group(3)), m.group(0),
                              "dd месяц yyyy", collect_invalid=True)
                if d:
                    labeled_dates.append(d)
                    if is_priority:
                        priority_dates.append(d)

    # все валидные даты в тексте (без фиксации «невалидных» из произвольных чисел)
    all_dates: list = []
    for pat, fmt in _DATE_PATTERNS:
        for m in pat.finditer(text):
            g = m.groups()
            if fmt == "dd.mm.yyyy":
                d = _try_date(int(g[0]), int(g[1]), int(g[2]), m.group(0), fmt)
            else:
                d = _try_date(int(g[2]), int(g[1]), int(g[0]), m.group(0), fmt)
            if d:
                all_dates.append(d)
    for m in _MONTH_WORD_RE.finditer(text):
        month = _MONTH_WORD_TO_NUM.get(m.group(2).lower())
        if month:
            d = _try_date(int(m.group(1)), month, int(m.group(3)), m.group(0), "dd месяц yyyy")
            if d:
                all_dates.append(d)

    primary = (priority_dates[0] if priority_dates else
               (labeled_dates[0] if labeled_dates else (all_dates[0] if all_dates else None)))
    return dates, formats, invalid, primary


def extract_receipt_fields(text: str) -> ReceiptFields:
    """Извлечение реквизитов чека из текста: суммы, даты, время, номер, стороны."""
    fields = ReceiptFields()
    if not text.strip():
        return fields
    norm = text.replace("\u00a0", " ").replace("\u202f", " ")

    # суммы
    amounts = _match_labeled_amounts(norm)
    fields.amounts = amounts
    for field_name, priority in (("goods", 0), ("commission", 1), ("total", 2)):
        vals = amounts.get(field_name) or []
        if vals:
            setattr(fields, field_name, vals[0][1])
    # приоритетные итоговые метки
    total_lines = []
    for line in norm.splitlines():
        low = line.strip().lower()
        if re.match(r"^(итого|всего|итоговая сумма|к оплате)\b", low):
            m = re.search(NUM_PATTERN, low)
            if m:
                v = _parse_amount(m.group(0))
                if v is not None:
                    total_lines.append(v)
    if total_lines:
        fields.total = total_lines[0]
    fields.total_candidates = [v for _, v in (amounts.get("total") or [])]

    # даты
    dates, formats, invalid, primary = _extract_dates(norm)
    fields.dates = dates
    fields.date_formats = formats
    fields.invalid_dates = invalid
    fields.primary_date = primary

    # время: валидное ищем по всему тексту, невалидное — только в строках со словом «время»
    for line in norm.splitlines():
        low = line.lower()
        time_context = ("время" in low or "time" in low)
        for m in re.finditer(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)", line):
            hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
            raw = m.group(0)
            if hh <= 23 and mm <= 59 and ss <= 59:
                if raw not in fields.times:
                    fields.times.append(raw)
            elif time_context and raw not in fields.invalid_times:
                fields.invalid_times.append(raw)

    # номер операции / документа
    op_patterns = [
        r"(?:№|N(?=\s*[:.\-]?\s*\d)|No\.?(?=\s*[:.\-]?\s*\d)|номер)\s*(?:операции|документа|чека|квитанции|транзакции|платежа)?\s*[:.\-]?\s*([A-Za-z0-9][A-Za-z0-9\-_/]{3,})",
        r"(?:операция|документ)\s*(?:№|N|номер)?\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9\-_/]{3,})",
    ]
    for pat in op_patterns:
        m = re.search(pat, norm, re.IGNORECASE)
        if m:
            fields.operation = m.group(1)
            break

    # получатель / отправитель / плательщик / банк
    party_labels = [
        ("получатель", r"получател[ья]"),
        ("отправитель", r"отправител[ья]"),
        ("плательщик", r"плательщик"),
        ("банк получателя", r"банк\s+получателя"),
        ("банк отправителя", r"банк\s+отправителя"),
        ("счёт получателя", r"сч[её]т\s+получателя"),
        ("назначение платежа", r"назначение\s+платежа"),
    ]
    for key, pat in party_labels:
        m = re.search(pat + r"\s*[:\-]?\s*([^\n]{2,80})", norm, re.IGNORECASE)
        if m:
            value = m.group(1).strip().strip(".,;")
            if value:
                fields.parties[key] = value
    return fields


def check_content(ctx: PDFContext) -> list:
    """Проверка 5: реквизиты, арифметика, валидность и форматы даты/времени."""
    out: list = []
    fields = _ensure_fields(ctx)
    if not ctx.all_text.strip():
        out.append(F("Содержимое", "warn",
                     "Текста нет — реквизиты чека (сумма, дата, номер) автоматически не извлекаются. "
                     "Проверка содержимого возможна только визуально или через QR."))
        return out

    parts = []
    if fields.total is not None:
        parts.append(f"итого: {_fmt_money(fields.total)}")
    if fields.goods is not None:
        parts.append(f"сумма товаров: {_fmt_money(fields.goods)}")
    if fields.commission is not None:
        parts.append(f"комиссия: {_fmt_money(fields.commission)}")
    if fields.primary_date:
        parts.append(f"дата: {_fmt_date(fields.primary_date)}")
    if fields.times:
        parts.append(f"время: {fields.times[0]}")
    if fields.operation:
        parts.append(f"№ операции: {fields.operation}")
    if fields.parties:
        parts.append("стороны: " + ", ".join(f"{k}: {v}" for k, v in list(fields.parties.items())[:3]))
    if parts:
        out.append(F("Извлечённые реквизиты", "info", "; ".join(parts)))
    else:
        out.append(F("Извлечённые реквизиты", "warn",
                     "Не удалось извлечь сумму/дату из текста — возможно, текст нечитаем или это не чек."))

    # арифметика: проверяем все найденные варианты сумм, чтобы выбрать
    # корректную пару и не штрафовать за лишнее совпадение в тексте
    goods_vals = [v for _, v in (fields.amounts.get("goods") or [])]
    comm_vals = [v for _, v in (fields.amounts.get("commission") or [])]
    total_vals = []
    if fields.total is not None:
        total_vals.append(fields.total)
    for v in fields.total_candidates:
        if v not in total_vals:
            total_vals.append(v)

    matched = None
    if goods_vals and total_vals:
        for g in goods_vals:
            for t in total_vals:
                if abs(t - g) <= 0.05 and matched is None:
                    matched = (g, None, t)
                for c in comm_vals:
                    if abs(t - (g + c)) <= 0.05 and matched is None:
                        matched = (g, c, t)
    if matched is not None:
        g, c, t = matched
        if c is not None:
            out.append(F("Арифметика", "info",
                         f"Арифметика сходится: {_fmt_money(g)} + {_fmt_money(c)} = {_fmt_money(t)}."))
        else:
            out.append(F("Арифметика", "info",
                         f"Итог совпадает с суммой: {_fmt_money(t)}."))
    elif fields.total is not None and fields.goods is not None:
        commission = fields.commission if fields.commission is not None else 0.0
        expected = fields.goods + commission
        diff = fields.total - expected
        detail = (f"сумма товаров {_fmt_money(fields.goods)} + комиссия {_fmt_money(commission)} = "
                  f"{_fmt_money(expected)}, а в чеке итого {_fmt_money(fields.total)} "
                  f"(расхождение {_fmt_money(abs(diff))}).")
        if fields.commission is None:
            out.append(F("Арифметика", "warn",
                         detail + " Комиссия в чеке не указана — проверьте, входит ли она в итог."))
        else:
            out.append(F("Арифметика", "fail",
                         detail + " Суммы в чеке не сходятся — признак правки суммы.", weight=35))
    elif fields.total is not None and fields.commission is not None:
        out.append(F("Арифметика", "info",
                     f"Есть итог ({_fmt_money(fields.total)}) и комиссия ({_fmt_money(fields.commission)}), "
                     "но не найдена сумма товаров — арифметика не проверялась."))
    else:
        out.append(F("Арифметика", "info",
                     "Арифметическая проверка не выполнена: не найдены составные части суммы "
                     "(сумма товаров/комиссия/итого)."))

    totals_distinct = []
    for v in total_vals:
        if v not in totals_distinct:
            totals_distinct.append(v)
    if len(totals_distinct) > 1:
        out.append(F("Несколько значений итога", "warn",
                     "В чеке найдено несколько разных значений итоговой суммы: "
                     + ", ".join(_fmt_money(v) for v in totals_distinct[:5]) + "."))

    # даты
    today = _dt.datetime.now(_MSK_TZ).date()
    if fields.invalid_dates:
        out.append(F("Некорректная дата", "fail",
                     f"В тексте найдены невалидные даты: {', '.join(fields.invalid_dates[:3])}.",
                     weight=30))
    if fields.primary_date is not None:
        d = fields.primary_date
        if d > today + _dt.timedelta(days=1):
            out.append(F("Дата чека в будущем", "fail",
                         f"Дата в чеке ({_fmt_date(d)}) позже текущей даты — чек не мог быть получен.",
                         weight=40))
        elif (today - d).days > MAX_RECEIPT_AGE_DAYS:
            out.append(F("Дата чека", "warn",
                         f"Дате чека {_fmt_date(d)} более {MAX_RECEIPT_AGE_DAYS // 365} лет — "
                         "проверьте актуальность документа."))
        else:
            out.append(F("Дата чека", "info", f"Дата {_fmt_date(d)} корректна (не в будущем)."))
    elif not fields.invalid_dates:
        out.append(F("Дата чека", "warn", "Дата платежа в тексте не найдена."))

    if len(fields.date_formats) > 1:
        out.append(F("Форматы даты", "warn",
                     f"В документе используются разные форматы записи даты: {', '.join(fields.date_formats)}.",
                     weight=4))
    elif fields.date_formats:
        out.append(F("Формат даты", "info", f"Единый формат даты: {fields.date_formats[0]}."))

    # время
    if fields.invalid_times:
        out.append(F("Некорректное время", "fail",
                     f"Найдено недопустимое время: {', '.join(fields.invalid_times[:3])}.",
                     weight=30))
    if fields.times:
        out.append(F("Время", "info", f"Время операции: {fields.times[0]}."))

    # номер операции
    if fields.operation:
        out.append(F("Номер операции", "info", f"Номер: {fields.operation}."))
    else:
        out.append(F("Номер операции", "info", "Номер операции/документа в тексте не найден."))
    return out


# ---------------------------------------------------------------------------
# Проверка 6. QR-код
# ---------------------------------------------------------------------------

class QRDecodeResult:
    def __init__(self, texts: list[str], decoder: str):
        self.texts = texts
        self.decoder = decoder


def _render_for_qr(ctx: PDFContext, max_pages: int = 3, dpi: int = QR_DPI) -> list:
    images = []
    doc = ctx.doc
    if doc is None:
        return images
    for pno in range(min(ctx.pages, max_pages)):
        try:
            page = doc.load_page(pno)
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            images.append(img)
        except Exception:
            continue
    return images


def decode_qr_from_images(images: list) -> QRDecodeResult:
    """Декодирование QR: zxing-cpp -> pyzbar -> OpenCV (что доступно)."""
    texts: list[str] = []
    errors: list[str] = []

    # 1) zxing-cpp
    try:
        import zxingcpp  # type: ignore
        for img in images:
            try:
                results = zxingcpp.read_barcodes(img)
            except Exception as exc:
                errors.append(f"zxing-cpp: {exc}")
                continue
            for r in results:
                t = getattr(r, "text", "") or ""
                if t and t not in texts:
                    texts.append(t)
        return QRDecodeResult(texts, "zxing-cpp")
    except ImportError:
        pass
    except Exception as exc:
        errors.append(f"zxing-cpp: {exc}")

    # 2) pyzbar
    try:
        from pyzbar import pyzbar  # type: ignore
        for img in images:
            try:
                results = pyzbar.decode(img)
            except Exception as exc:
                errors.append(f"pyzbar: {exc}")
                continue
            for r in results:
                t = r.data.decode("utf-8", errors="replace")
                if t and t not in texts:
                    texts.append(t)
        return QRDecodeResult(texts, "pyzbar")
    except ImportError:
        pass
    except Exception as exc:
        errors.append(f"pyzbar: {exc}")

    # 3) OpenCV
    try:
        import cv2  # type: ignore
        detector = cv2.QRCodeDetector()
        for img in images:
            try:
                arr = np.array(img)[:, :, ::-1]
                ok, decoded, _, _ = detector.detectAndDecodeMulti(arr)
                if ok:
                    for t in decoded:
                        if t and t not in texts:
                            texts.append(t)
                else:
                    t, _, _ = detector.detectAndDecode(arr)
                    if t and t not in texts:
                        texts.append(t)
            except Exception as exc:
                errors.append(f"opencv: {exc}")
        return QRDecodeResult(texts, "opencv")
    except ImportError:
        pass
    except Exception as exc:
        errors.append(f"opencv: {exc}")

    return QRDecodeResult(texts, "нет доступного QR-декодера (установите zxing-cpp/pyzbar/opencv)")


def _classify_qr(text: str) -> tuple[str, str | None]:
    """Возвращает (тип QR, host) для декодированной строки."""
    raw = text.strip()
    url = raw
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url):
        # QR ФНС иногда содержит параметры без схемы
        if re.search(r"(^|&)(fn|i|fp|s|t)=", raw):
            return "данные чека ФНС (параметры смены/ФН/ФП)", None
        if raw.lower().startswith("sbp:"):
            return "СБП (платёжная ссылка)", None
        url = ""
    host = None
    if url:
        try:
            parsed = urllib.parse.urlparse(url)
            host = (parsed.hostname or "").lower()
        except Exception:
            host = None
    low = raw.lower()
    if host:
        if host == "receipt.nalog.ru" or host.endswith(".nalog.ru") or host == "nalog.ru":
            return "чек ФНС (receipt.nalog.ru)", host
        if "nspk" in host or host.endswith("sbp.nspk.ru") or host.endswith("qr.nspk.ru"):
            return "СБП (nspk.ru)", host
        if _host_in_whitelist(host):
            return "внутренняя ссылка банка", host
        return "ссылка на сторонний сайт", host
    if low.startswith("https://") or low.startswith("http://"):
        return "ссылка без домена", None
    return "неопознанный QR (не ссылка)", None


def _http_get_status(url: str, timeout: float = QR_HTTP_TIMEOUT) -> tuple[int | None, str]:
    req = urllib.request.Request(
        url, method="GET",
        headers={"User-Agent": "Mozilla/5.0 (compatible; ReceiptCheckBot/1.0)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", None), ""
    except urllib.error.HTTPError as exc:
        return exc.code, f"HTTP {exc.code}"
    except Exception as exc:
        return None, str(exc)


def _parse_fns_qr(raw: str):
    """Разбор параметров QR чека ФНС (fn, fp, t, s) для сверки с текстом чека."""
    try:
        query = raw.split("?", 1)[1] if "?" in raw else raw
        params = urllib.parse.parse_qs(query)
    except Exception:
        return None
    fn = (params.get("fn") or [""])[0]
    fp = (params.get("fp") or [""])[0]
    t = (params.get("t") or [""])[0]
    s = (params.get("s") or [""])[0]
    if not (fn and fp and t):
        return None
    qr_date = None
    m = re.match(r"(\d{4})(\d{2})(\d{2})[T]?(\d{2})(\d{2})(\d{2})?", t)
    if m:
        try:
            qr_date = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            qr_date = None
    return {"date": qr_date, "sum": _parse_amount(s) if s else None, "fn": fn, "fp": fp}


def _qr_consistency_findings(ctx: PDFContext, raw: str) -> list:
    """Сверка суммы/даты из QR чека ФНС с текстом чека."""
    parsed = _parse_fns_qr(raw)
    if not parsed:
        return []
    fields = _ensure_fields(ctx)
    problems = []
    if parsed["sum"] is not None and fields.total is not None:
        if abs(parsed["sum"] - fields.total) > 0.05:
            problems.append(f"сумма в QR {_fmt_money(parsed['sum'])}, а в тексте {_fmt_money(fields.total)}")
    if parsed["date"] is not None and fields.primary_date is not None:
        if parsed["date"] != fields.primary_date:
            problems.append(f"дата в QR {_fmt_date(parsed['date'])}, а в тексте {_fmt_date(fields.primary_date)}")
    if problems:
        return [F("QR-код: не совпадает с чеком", "fail",
                  "; ".join(problems) + " — данные QR расходятся с видимым текстом чека.",
                  weight=45)]
    matches = []
    if parsed["sum"] is not None and fields.total is not None:
        matches.append("сумма")
    if parsed["date"] is not None and fields.primary_date is not None:
        matches.append("дата")
    if matches:
        return [F("QR-код: совпадает с чеком", "info",
                  "Данные QR (" + ", ".join(matches) + ") совпадают с текстом чека.")]
    return []


def check_qr(ctx: PDFContext, verify_url: bool = True) -> list:
    """Проверка 6: QR-код на рендере страницы, тип, домен, опционально GET-запрос."""
    out: list = []
    images = _render_for_qr(ctx)
    if not images:
        return [F("QR-код", "warn", "Не удалось отрендерить страницы для поиска QR-кода.")]
    decoded = decode_qr_from_images(images)
    texts = decoded.texts
    decoder = decoded.decoder
    if not texts and not decoder.startswith("нет доступного"):
        # часть чеков содержит мелкий QR: пробуем другие разрешения рендера
        for alt_dpi in (150, 300):
            alt_images = _render_for_qr(ctx, dpi=alt_dpi)
            if not alt_images:
                continue
            alt_decoded = decode_qr_from_images(alt_images)
            if alt_decoded.texts:
                texts = alt_decoded.texts
                decoder = alt_decoded.decoder
                break

    if not texts:
        if decoder.startswith("нет доступного"):
            out.append(F("QR-код", "warn",
                         f"QR-код не проверен: {decoder}. Установите zxing-cpp или pyzbar/opencv."))
        else:
            out.append(F("QR-код", "warn",
                         f"QR-код не найден на рендере страницы (декодер: {decoder}). "
                         "Для банковских чеков и чеков ФНС QR обычно присутствует — его отсутствие повод для доп. проверки."))
        return out

    out.append(F("QR-код", "info", f"QR-код распознан (декодер: {decoder}), найдено: {len(texts)}."))
    for raw in texts[:5]:
        qr_type, host = _classify_qr(raw)
        shown = raw if len(raw) <= 120 else raw[:117] + "..."
        out.append(F("QR-код: содержимое", "info", f"тип: {qr_type}; данные: {shown}"))
        out.extend(_qr_consistency_findings(ctx, raw))
        if host:
            if _host_in_whitelist(host):
                out.append(F("QR-код: домен", "info",
                             f"домен {host} входит в белый список банков/ФНС/СБП."))
            else:
                out.append(F("QR-код: домен", "warn",
                             f"домен {host} НЕ входит в белый список (nalog.ru, sberbank.ru, tbank.ru, vtb.ru, "
                             "alfabank.ru, nspk.ru и др.) — ссылка ведёт на сторонний ресурс."))
            if verify_url and re.match(r"^https?://", raw, re.IGNORECASE):
                if _host_in_whitelist(host):
                    status, err = _http_get_status(raw)
                    if status is not None:
                        out.append(F("QR-код: проверка ссылки", "info",
                                     f"GET {host} вернул HTTP {status} (ссылка отвечает)."))
                    else:
                        out.append(F("QR-код: проверка ссылки", "info",
                                     f"Не удалось выполнить GET-запрос к {host}: {err}. "
                                     "Банковские сайты часто блокируют автоматические запросы — это не считается ошибкой."))
                else:
                    out.append(F("QR-код: проверка ссылки", "info",
                                 "GET-запрос не выполнялся: домен вне белого списка."))
        else:
            out.append(F("QR-код: домен", "info", "QR не содержит URL (например, данные чека ФНС/СБП)."))
    return out


# ---------------------------------------------------------------------------
# Проверка 7. Скоринг, вердикт и отчёт
# ---------------------------------------------------------------------------

CHECKS = (
    ("контейнер", check_container),
    ("метаданные", check_metadata),
    ("шрифты", check_fonts),
    ("текст и рендер", check_text_and_render),
    ("содержимое", check_content),
)


def _dedupe(findings: list) -> list:
    seen = set()
    result = []
    for f in findings:
        key = (f.name, f.severity, f.detail)
        if key in seen:
            continue
        seen.add(key)
        result.append(f)
    return result


def compute_score(findings: list) -> tuple[int, str]:
    """Взвешенная оценка риска и вердикт.

    Сильные признаки (fail) дают основной вклад (по умолчанию 32 балла, у
    высоконадёжных — до 50). Слабые (warn) в сумме дают не более WARN_POINTS_CAP,
    поэтому набор мелких замечаний сам по себе никогда не превращает чек в
    «подделку». Вердикт «Признаки подделки» требует хотя бы одной сильной
    находки и итоговой оценки не ниже порога.
    """
    fail_points = 0
    warn_points = 0
    fails = 0
    warns = 0
    for f in findings:
        if f.severity == "fail":
            fails += 1
            fail_points += int(f.weight if f.weight is not None else SEVERITY_WEIGHTS["fail"])
        elif f.severity == "warn":
            warns += 1
            warn_points += int(f.weight if f.weight is not None else SEVERITY_WEIGHTS["warn"])
    score = min(100, max(0, fail_points + min(warn_points, WARN_POINTS_CAP)))
    if fails > 0 and score >= SCORE_THRESHOLD_FAKE:
        verdict = VERDICT_FAKE
    elif score >= SCORE_THRESHOLD_CHECK and (warns > 0 or fails > 0):
        verdict = VERDICT_CHECK
    else:
        verdict = VERDICT_ORIGINAL
    return score, verdict


def analyze_pdf(source, filename: str | None = None, verify_qr_url: bool = True) -> AnalysisResult:
    """Полный анализ PDF-чека. source — путь к файлу или bytes."""
    started = time.time()
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        name = filename or "receipt.pdf"
    else:
        path = str(source)
        name = filename or os.path.basename(path)
        with open(path, "rb") as fh:
            data = fh.read()

    ctx = _open_context(data, name)
    all_findings: list = []
    meta: dict = {"size": len(data)}
    checks_done: list[str] = []

    if ctx.error is not None or ctx.doc is None:
        all_findings.append(F("Открытие PDF", "fail", f"Не удалось открыть документ: {ctx.error or 'неизвестная ошибка'}"))
        all_findings.append(F("Анализ", "info", "Технические проверки не выполнялись: файл не является корректным PDF."))
        # Нечитаемый/не-PDF файл не может быть оригиналом чека: 100% подделки
        return AnalysisResult(name, 100, VERDICT_FAKE, _sort_findings(all_findings),
                              checks_done, meta, time.time() - started)

    meta.update({
        "pages": ctx.pages,
        "format": (_collect_metadata(ctx).get("format") or ""),
        "producer": _collect_metadata(ctx).get("producer") or "",
        "creator": _collect_metadata(ctx).get("creator") or "",
        "creation_date": _fmt_date(_collect_metadata(ctx).get("creation_date")),
        "mod_date": _fmt_date(_collect_metadata(ctx).get("mod_date")),
        "text_chars": len(ctx.all_text.strip()),
    })

    for check_name, func in CHECKS:
        try:
            all_findings.extend(func(ctx))
            checks_done.append(check_name)
        except Exception as exc:  # защита от падения на нестандартном PDF
            all_findings.append(F(f"Проверка «{check_name}»", "warn",
                                  f"Не выполнена из-за внутренней ошибки: {type(exc).__name__}: {exc}"))
    try:
        all_findings.extend(check_qr(ctx, verify_url=verify_qr_url))
        checks_done.append("QR-код")
    except Exception as exc:
        all_findings.append(F("Проверка «QR-код»", "warn",
                              f"Не выполнена из-за внутренней ошибки: {type(exc).__name__}: {exc}"))

    all_findings = _dedupe(all_findings)
    all_findings = _sort_findings(all_findings)
    score, verdict = compute_score(all_findings)

    try:
        ctx.doc.close()
    except Exception:
        pass
    if ctx.pdf is not None:
        try:
            ctx.pdf.close()
        except Exception:
            pass
    return AnalysisResult(name, score, verdict, all_findings, checks_done, meta, time.time() - started)


def _sort_findings(findings: list) -> list:
    return sorted(findings, key=lambda f: SEVERITY_ORDER.get(f.severity, 3))


def _shorten(text: str, limit: int = 180) -> str:
    text = (text or "").strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def format_report(result: AnalysisResult) -> str:
    """Текстовый отчёт на русском для Telegram/консоли."""
    icons = {"info": "ℹ️", "warn": "⚠️", "fail": "❌"}
    verdict_icons = {VERDICT_ORIGINAL: "✅", VERDICT_CHECK: "⚠️", VERDICT_FAKE: "🚫"}
    lines = []
    lines.append(f"Проверка чека: {result.filename}")
    lines.append(f"Вердикт: {verdict_icons.get(result.verdict, '')} {result.verdict}")
    lines.append(f"Оценка риска: {result.score}/100")
    lines.append(f"Вероятность оригинала: {result.original_probability}%")
    lines.append(f"Вероятность подделки: {result.fake_probability}%")
    if result.gray_zone:
        lines.append("⚠️ " + GRAY_ZONE_WARNING.format(
            fake=result.fake_probability, orig=result.original_probability))
    lines.append("")
    lines.append("Находки, сильнее всего повлиявшие на оценку:")
    if result.top_findings:
        if not any(f.severity != "info" for f in result.top_findings):
            lines.append("• Существенных негативных находок нет — ниже ключевые факты:")
        for f in result.top_findings:
            label = SEVERITY_LABELS.get(f.severity, f.severity)
            icon = icons.get(f.severity, "•")
            if f.detail:
                lines.append(f"{icon} [{label}] {f.name}: {_shorten(f.detail)}")
            else:
                lines.append(f"{icon} [{label}] {f.name}")
    else:
        lines.append("• Существенных находок нет — все проверки пройдены без замечаний.")
    lines.append("")
    counts = {"fail": 0, "warn": 0, "info": 0}
    for f in result.findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    lines.append(f"Находки ({len(result.findings)}): критичных — {counts['fail']}, предупреждений — {counts['warn']}, инфо — {counts['info']}")
    for f in result.findings:
        label = SEVERITY_LABELS.get(f.severity, f.severity)
        icon = icons.get(f.severity, "•")
        if f.detail:
            lines.append(f"{icon} [{label}] {f.name}: {f.detail}")
        else:
            lines.append(f"{icon} [{label}] {f.name}")
    lines.append("")
    lines.append("Что проверили:")
    for item in CHECK_SUMMARY:
        lines.append(f"• {item}")
    lines.append("")
    lines.append(f"Дисклеймер: {DISCLAIMER}")
    return "\n".join(lines)


def format_short_report(result: AnalysisResult, limit: int = 3) -> str:
    """Минимальный ответ для Telegram: вердикт, проценты и 2–3 пункта внимания."""
    verdict_icons = {VERDICT_ORIGINAL: "✅", VERDICT_CHECK: "⚠️", VERDICT_FAKE: "🚫"}
    lines = [
        f"{verdict_icons.get(result.verdict, '')} {result.verdict}".strip(),
        f"Оригинальность: {result.original_probability}% · Подделка: {result.fake_probability}%",
    ]
    if result.gray_zone:
        lines.append("⚠️ Серая зона 40–60%: проверьте чек через банк или на receipt.nalog.ru.")
    attention = [f for f in result.findings if f.severity in ("fail", "warn")][:limit]
    lines.append("")
    if attention:
        lines.append("На что обратить внимание:")
        for f in attention:
            detail = _shorten(re.sub(r"\s+", " ", f.detail or ""), 110)
            lines.append("• " + f.name + (": " + detail if detail else ""))
    else:
        lines.append("Существенных замечаний нет.")
    if result.verdict != VERDICT_ORIGINAL and not result.gray_zone:
        lines.extend(["", "Точная проверка — через банк или receipt.nalog.ru."])
    return "\n".join(lines)


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Разбивка длинного отчёта на сообщения Telegram (<= limit символов)."""
    if len(text) <= limit:
        return [text]
    chunks = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            if current:
                chunks.append(current)
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


