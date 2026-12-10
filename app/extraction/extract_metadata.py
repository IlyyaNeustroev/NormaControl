import json
import re
from datetime import datetime
from datetime import date

import dateparser
import requests

from app.db.models import db, Document, DocumentRelation
from app.config.settings import settings

TITLE_MARKERS = [
    "карта процесса",
    "приказ", "распоряжение", "инструкция", "регламент",
    "положение", "стандарт", "политика", "методика", "чертеж",
]

DOC_TYPES = [
    "приказ", "распоряжение", "инструкция", "регламент",
    "положение", "стандарт", "политика", "методика","чертеж", "карта процесса"
]

# Длинные фразы проверяем первыми
DOC_TYPES = sorted(DOC_TYPES, key=len, reverse=True)

NUMBER_RE = re.compile(
    r"(?:приказ|распоряжение|инструкция|регламент|положение|стандарт|политика|методика|чертеж|карта процесса)\s*№\s*([A-Za-zА-Яа-я0-9\-\/]+)",
    re.IGNORECASE
)

CODE_PATTERNS = [
    re.compile(r'\b(КП\s*\d+-\d+)\b'),
    re.compile(r'\b(СТО\s*\d+-\d+)\b'),
    re.compile(r'\b(НД\s*\d+-\d+)\b'),
    # формат классических приказов — на случай, если такие документы тоже есть
    re.compile(r'(?:приказ|распоряжение|положение)\s*№\s*([A-Za-zА-Яа-я0-9\-\/]+)', re.IGNORECASE),
]

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}

DOC_CODE_RE = re.compile(
    r"\b(?:КП|СТО|НД)\s*[-–]?\s*(\d+(?:[-–]\d+)?)\b",
    re.IGNORECASE
)

DATE_PATTERNS = [
    # «08» 11 2021 г. / 08 11 2021 г. / 08.11.2021 г.
    re.compile(
        r"""[«"]?\s*(?P<day>\d{1,2})\s*»?\s*
            [.\s]+
            (?P<month>\d{1,2}|[а-яё]+)
            [.\s]+
            (?P<year>\d{4})\s*г""",
        re.IGNORECASE | re.VERBOSE
    ),
    # 08 ноября 2021 г.
    re.compile(
        r"""(?P<day>\d{1,2})\s+
            (?P<month>[а-яё]+)\s+
            (?P<year>\d{4})\s*г""",
        re.IGNORECASE | re.VERBOSE
    ),
]

INTRODUCED_RE = re.compile(
    r"""(?:ВВЕД[ЁЕ]Н|ВНЕДР[ЁЕ]Н|ВВЕД[ЁЕ]Н\s+В\s+ДЕЙСТВИЕ|ВНЕДРЯЕТСЯ)
        [^\n]{0,300}?
        (?:от|с)\s*
        (?P<date>[«"]?\s*\d{1,2}\s*[»"]?\s*[.\s]+[а-яё\d]+\s*[.\s]+\d{4}\s*г?)""",
    re.IGNORECASE | re.VERBOSE
)

APPROVAL_DATE_RE = re.compile(
    r"""УТВЕРЖДАЮ[\s\S]{0,800}?
        [«"]?\s*(?P<day>\d{1,2})\s*[»"]?\s*
        [.\s]+
        (?P<month>\d{1,2}|[а-яё]+)
        [.\s]+
        (?P<year>\d{4})\s*г""",
    re.IGNORECASE | re.VERBOSE
)

REPLACES_RE = re.compile(
    r"""(?:ВВЕД[ЁЕ]Н|ВНЕДР[ЁЕ]Н|ВВЕД[ЁЕ]Н\s+В\s+ДЕЙСТВИЕ|ВНЕДРЯЕТСЯ)
        [^\n]{0,300}?
        взамен\s+
        (?P<target>[^\n.;]+)""",
    re.IGNORECASE | re.VERBOSE
)

DATE_RE = re.compile(
    r"от\s*(\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4}|\d{1,2}\s+[а-яё]+\s+\d{4})",
    re.IGNORECASE
)


CANCELLED_RE = re.compile(
    r"(считать\s+утративш\w+\s+силу|утрачивает\s+силу|отмен\w+)",
    re.IGNORECASE
)

def extract_title(text):
    for line in text.splitlines()[:40]:
        clean = line.strip().lstrip("#").strip()
        lowered = clean.lower()
        if len(clean) > 10 and any(lowered.startswith(t) for t in TITLE_MARKERS):
            return clean
    return None

def extract_document_type(text):
    for line in text.splitlines()[:25]:          # только первые строки
        clean = line.strip().lower()
        if not clean:
            continue
        for dt in DOC_TYPES:
            if clean == dt or clean.startswith(dt + " "):
                return dt
    return None


def normalize_date(day, month, year):
    try:
        day = int(day)
        year = int(year)

        if month.isdigit():
            month = int(month)
        else:
            month = MONTHS.get(month.lower().strip(" ."))

        if not month:
            return None

        return date(year, month, day)
    except (ValueError, TypeError):
        return None


def parse_date_string(value):
    value = value.strip()

    for pattern in DATE_PATTERNS:
        match = pattern.search(value)
        if not match:
            continue

        parsed = normalize_date(
            match.group("day"),
            match.group("month"),
            match.group("year"),
        )

        if parsed:
            return parsed

    return None


def extract_code(text):
    match = DOC_CODE_RE.search(text[:8000])
    if not match:
        return None

    prefix = match.group(0).split()[0].upper()
    return f"{prefix} {match.group(1)}"


def extract_date(text):
    # 1. Наиболее надёжный источник: строка введения в предисловии
    introduced = INTRODUCED_RE.search(text[:15000])
    if introduced:
        parsed = parse_date_string(introduced.group("date"))
        if parsed:
            return parsed

    # 2. Резервный источник: блок УТВЕРЖДАЮ
    approval = APPROVAL_DATE_RE.search(text[:5000])
    if approval:
        parsed = normalize_date(
            approval.group("day"),
            approval.group("month"),
            approval.group("year"),
        )
        if parsed:
            return parsed

    return None


def extract_replaces(text):
    results = []

    for match in REPLACES_RE.finditer(text[:15000]):
        target = match.group("target").strip()
        code_match = DOC_CODE_RE.search(target)

        if code_match:
            prefix = code_match.group(0).split()[0].upper()
            code = f"{prefix} {code_match.group(1)}"
        else:
            code = target

        results.append(code)

    return results

def mark_replaced_documents(app):
    with app.app_context():
        documents = Document.query.all()

        code_to_document = {
            document.code: document
            for document in documents
            if document.code
        }

        relations = DocumentRelation.query.filter_by(
            relation_type="REPLACES"
        ).all()

        for relation in relations:
            source = Document.query.get(relation.source_document_id)
            target = code_to_document.get(relation.evidence)

            if not source or not target:
                continue

            if source.id == target.id:
                continue

            target.status = "утратил силу"
            relation.target_document_id = target.id

        db.session.commit()

def extract_status(text):
    # Статус текущего документа по его собственному тексту
    # определить нельзя: он становится "утратил силу",
    # только если другой документ ссылается на него как на заменённый.
    return "действует"


def llm_metadata(text):
    prompt = f"""
Извлеки паспорт корпоративного документа. Верни только JSON:
{{
  "code": null,
  "title": null,
  "document_type": null,
  "version": null,
  "effective_date": null,
  "owner": null,
  "approving_order": null,
  "approving_order_date": null,
  "review_period_months": null,
  "status": null,
  "replaces": [],
  "references": []
}}

Текст:
{text[:6000]}
"""

    response = requests.post(
        f"{settings.OLLAMA_BASE_URL}/api/generate",
        json={
            "model": settings.OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": settings.OLLAMA_TEMPERATURE, "num_ctx": settings.OLLAMA_NUM_CTX,}
        },
        timeout=300
    )
    response.raise_for_status()

    raw = response.json()["response"]
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    return json.loads(match.group()) if match else {}

def enrich_document(document, text):
    try:
        data = llm_metadata(text)
    except Exception as exc:
        print(f"LLM fallback не сработал: {exc}")
        return

    fields = [
        "code", "title", "document_type", "version", "owner",
        "approving_order", "status"
    ]

    for field in fields:
        if not getattr(document, field, None) and data.get(field):
            setattr(document, field, data[field])

    if not document.effective_date and data.get("effective_date"):
        parsed = dateparser.parse(
            str(data["effective_date"]),
            languages=["ru"],
            settings={"DATE_ORDER": "DMY"}
        )
        if parsed:
            document.effective_date = parsed.date()

    if not document.approving_order_date and data.get("approving_order_date"):
        parsed = dateparser.parse(
            str(data["approving_order_date"]),
            languages=["ru"],
            settings={"DATE_ORDER": "DMY"}
        )
        if parsed:
            document.approving_order_date = parsed.date()

def extract_all(app):
    with app.app_context():
        documents = Document.query.all()

        for document in documents:
            text = document.markdown or ""

            document.title = document.title or extract_title(text)
            document.document_type = (
                document.document_type or extract_document_type(text)
            )
            document.code = document.code or extract_code(text)
            document.effective_date = (
                document.effective_date or extract_date(text)
            )

            for replaced_code in extract_replaces(text):
                relation = DocumentRelation(
                    source_document_id=document.id,
                    relation_type="REPLACES",
                    evidence=replaced_code,
                    confidence=0.9
                )
                db.session.add(relation)

            db.session.commit()
            print(f"Метаданные: {document.file_name}")

        mark_replaced_documents(app)

if __name__ == "__main__":
    from app.web.app import create_app
    app = create_app()
    extract_all(app)