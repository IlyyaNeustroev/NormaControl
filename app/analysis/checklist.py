import json
import re

import ollama

from app.config.settings import settings
from app.db.models import db, Document, ChecklistItem, Finding
from app.utils.chunking import max_context_chars, split_text


CRITERIA = [
    "цель документа",
    "роли и ответственность",
    "входы процесса",
    "выходы процесса",
    "измеримые показатели",
    "сроки выполнения",
    "порядок эскалации",
    "актуальность ссылок",
    "корректность оформления"
]

STATUS_RANK = {"red": 0, "yellow": 1, "green": 2}
FINDING_TYPES = {
    "version_conflict",
    "cross_document_conflict",
    "internal_inconsistency",
    "methodological_gap",
    "formatting_defect",
}
SEVERITIES = {"low", "medium", "high", "critical"}

PLACEHOLDERS = {
    "пустая строка", "не указано", "не указан", "не указана",
    "null", "none", "n/a", "-", "—",
}
MAX_ATTEMPTS = 2

SYSTEM_PROMPT = (
    "Ты — инженер по анализу корпоративной документации. "
    "Анализируй только предоставленный текст. "
    "Не придумывай требования и факты. "
    "Отвечай строго JSON по заданной схеме."
)

CHECKLIST_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "criterion": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["green", "yellow", "red"]
                    },
                    "score": {"type": "number"},
                    "evidence": {"type": "string"},
                    "recommendation": {"type": "string"}
                },
                "required": [
                    "criterion",
                    "status",
                    "score",
                    "evidence",
                    "recommendation"
                ]
            }
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "finding_type": {
                        "type": "string",
                        "enum": [
                            "version_conflict",
                            "cross_document_conflict",
                            "internal_inconsistency",
                            "methodological_gap",
                            "formatting_defect"
                        ]
                    },
                    "severity": {
                        "type": "string",
                        "enum": ["low", "medium", "high", "critical"]
                    },
                    "priority": {"type": "integer"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "evidence": {"type": "string"},
                    "recommendation": {"type": "string"}
                },
                "required": [
                    "finding_type",
                    "severity",
                    "priority",
                    "title",
                    "description",
                    "evidence",
                    "recommendation"
                ]
            }
        }
    },
    "required": ["items", "findings"]
}

_llm_client = None


def get_llm_client():
    global _llm_client

    if _llm_client is None:
        _llm_client = ollama.Client(host=settings.OLLAMA_BASE_URL)

    return _llm_client


def norm(value) -> str:
    return re.sub(r"[\W_]+", " ", str(value or "").lower()).strip()


def to_text(value) -> str:
    if value is None:
        return ""

    text_value = str(value).strip()
    return "" if text_value.lower() in PLACEHOLDERS else text_value


def to_float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def to_int(value, default=3) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_score(value) -> float:
    score = to_float(value)

    if score > 1:
        score = score / 100 if score <= 100 else 1.0

    return min(max(score, 0.0), 1.0)


def fit(model, column_name, value):
    value = to_text(value)
    length = getattr(model.__table__.columns[column_name].type, "length", None)
    return value[:length] if length else value


def clean_json(text: str) -> str:
    text = text.strip()

    if text.startswith("```json"):
        text = text.replace("```json", "", 1)

    if text.startswith("```"):
        text = text.replace("```", "", 1)

    if text.endswith("```"):
        text = text.replace("```", "", 1)

    return text.strip()


def extract_json(text: str):
    text = clean_json(text)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", text, re.DOTALL)

    if not match:
        return None

    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def ask_llm(prompt: str) -> dict:
    response = get_llm_client().chat(
        model=settings.OLLAMA_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt}
        ],
        format=CHECKLIST_SCHEMA,
        options={
            "temperature": settings.OLLAMA_TEMPERATURE,
            "num_ctx": settings.OLLAMA_NUM_CTX
        }
    )

    content = response["message"]["content"]

    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        data = extract_json(content)

        if not data:
            print("LLM вернул некорректный JSON:")
            print(content[:1000])
            return {}

    return data if isinstance(data, dict) else {}


def default_item(criterion):
    return {
        "criterion": criterion,
        "status": "red",
        "score": 0.0,
        "evidence": "",
        "recommendation": "Критерий не найден в документе",
    }


def merge_checklists(results):
    canonical = {norm(c): c for c in CRITERIA}
    best = {}
    findings = []
    seen = set()

    for result in results:
        for item in result.get("items") or []:
            if not isinstance(item, dict):
                continue

            key = norm(item.get("criterion"))

            if key not in canonical:
                continue

            status = to_text(item.get("status")).lower()
            if status not in STATUS_RANK:
                status = "red"

            candidate = {
                "criterion": canonical[key],
                "status": status,
                "score": normalize_score(item.get("score")),
                "evidence": to_text(item.get("evidence")),
                "recommendation": to_text(item.get("recommendation")),
            }

            rank = (
                STATUS_RANK[status],
                candidate["score"],
                bool(candidate["evidence"]),
            )

            if key not in best or rank > best[key][0]:
                best[key] = (rank, candidate)

        for finding in result.get("findings") or []:
            if not isinstance(finding, dict):
                continue

            title = to_text(finding.get("title"))
            ftype = to_text(finding.get("finding_type"))
            severity = to_text(finding.get("severity"))

            if not title or ftype not in FINDING_TYPES:
                continue

            fkey = (ftype, norm(title))

            if fkey in seen:
                continue

            seen.add(fkey)
            findings.append({
                "finding_type": ftype,
                "severity": severity if severity in SEVERITIES else "medium",
                "priority": to_int(finding.get("priority")),
                "title": title,
                "description": to_text(finding.get("description")),
                "evidence": to_text(finding.get("evidence")),
                "recommendation": to_text(finding.get("recommendation")),
            })

    items = []

    for criterion in CRITERIA:
        key = norm(criterion)
        items.append(best[key][1] if key in best else default_item(criterion))

    return {"items": items, "findings": findings}


def build_prompt(part, index, total):
    note = ""

    if total > 1:
        note = (
            f"\nЭто часть {index} из {total} документа. "
            "Критерии, которых нет в этой части, помечай как red: "
            "результаты частей будут объединены. "
            "В findings добавляй только дефекты, которые видны в тексте этой части. "
            "Не добавляй находки о том, что в документе чего-то не хватает: "
            "ты видишь только часть документа.\n"
        )

    return f"""
Проанализируй корпоративный документ по чек-листу.

Критерии:
{json.dumps(CRITERIA, ensure_ascii=False)}

Для каждого критерия заполни items.
Оценка score: число от 0.0 до 1.0 (green: от 0.8, yellow: от 0.4 до 0.79, red: ниже 0.4).
{note}
Если критерий не найден в документе, ставь:
- status: "red"
- score: 0.0
- evidence: ""
- recommendation: "Критерий не найден в документе"

Если найдены проблемы, добавь findings. Тип cross_document_conflict не используй: других документов у тебя нет. Тип version_conflict используй только если конфликт версий виден в самом тексте.

Документ:
{part}
"""


def analyze_part(document, part, index, total):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = ask_llm(build_prompt(part, index, total))
        except Exception as exc:
            print(f"Ошибка LLM в части {index}/{total}, попытка {attempt}: {exc}")
            continue

        if result and isinstance(result.get("items"), list):
            return result

        print(f"Пустой ответ в части {index}/{total}, попытка {attempt}")

    return None


def analyze_document(document):
    text = document.markdown or ""

    if not text.strip():
        print(f"Пропущен: {document.file_name} — нет текста")
        return

    parts = split_text(text, max_context_chars(reserve_tokens=3500))
    total = len(parts)

    if total > 1:
        print(f"Документ разбит на {total} частей: {document.file_name}")

    results = []

    for index, part in enumerate(parts, start=1):
        result = analyze_part(document, part, index, total)

        if result is None:
            print(
                f"Часть {index}/{total} не обработана, документ пропущен, "
                f"старые данные сохранены: {document.file_name}"
            )
            return

        results.append(result)

    merged = merge_checklists(results)

    ChecklistItem.query.filter_by(document_id=document.id).delete()
    Finding.query.filter_by(document_id=document.id).delete()

    for item in merged["items"]:
        db.session.add(
            ChecklistItem(
                document_id=document.id,
                criterion=fit(ChecklistItem, "criterion", item["criterion"]),
                status=fit(ChecklistItem, "status", item["status"]),
                score=item["score"],
                evidence=item["evidence"],
                recommendation=item["recommendation"],
            )
        )

    for finding in merged["findings"]:
        db.session.add(
            Finding(
                document_id=document.id,
                finding_type=fit(Finding, "finding_type", finding["finding_type"]),
                severity=fit(Finding, "severity", finding["severity"]),
                priority=finding["priority"],
                title=fit(Finding, "title", finding["title"]),
                description=finding["description"],
                evidence=finding["evidence"],
                recommendation=finding["recommendation"],
            )
        )

    print(f"Чек-лист сохранён: {document.file_name}")


def analyze_all(app):
    with app.app_context():
        for document in Document.query.all():
            print(f"Анализ: {document.file_name}")

            try:
                analyze_document(document)
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                print(f"Ошибка при анализе {document.file_name}: {e}")


if __name__ == "__main__":
    from app.web.app import create_app

    app = create_app()
    analyze_all(app)