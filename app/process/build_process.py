import json
import re
import sys
from pathlib import Path

import requests

from app.config.settings import settings
from app.db.models import db, Document, ProcessStep, RaciAssignment, CalendarActivity
from app.utils.chunking import max_context_chars, split_text


RACI_VALUES = {"R", "A", "C", "I"}
CACHE_DIR = Path("data/processed/process_model")

PLACEHOLDERS = {
    "пустая строка", "не указано", "не указан", "не указана",
    "null", "none", "n/a", "-", "—",
}

MODEL_SCHEMA = {
    "type": "object",
    "properties": {
        "process_name": {"type": "string"},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "performer": {"type": "string"},
                    "input_data": {"type": "string"},
                    "output_data": {"type": "string"},
                    "system": {"type": "string"},
                },
                "required": ["name", "performer", "input_data", "output_data", "system"],
            },
        },
        "raci": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "activity": {"type": "string"},
                    "role": {"type": "string"},
                    "raci": {"type": "string", "enum": ["R", "A", "C", "I"]},
                },
                "required": ["activity", "role", "raci"],
            },
        },
        "calendar": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "activity": {"type": "string"},
                    "owner": {"type": "string"},
                    "frequency": {"type": "string"},
                },
                "required": ["activity", "owner", "frequency"],
            },
        },
    },
    "required": ["process_name", "steps", "raci", "calendar"],
}

PROMPT_TEMPLATE = """Извлеки из документа модель бизнес-процесса.

Правила:
1. Используй только информацию, которая прямо есть в тексте.
2. Не придумывай шаги, роли, сроки и периодичность.
3. Если поле не указано в тексте, оставь его пустым. Не пиши слова «не указано» или «пустая строка».
4. Шаги перечисляй в порядке выполнения.
5. В поле raci допустимы только R, A, C, I.
6. Если в документе нет процесса, верни пустые списки.
7. Не включай в процесс сведения из раздела «Предисловие»: кто разработал документ, когда и каким приказом он введён, периодическую проверку, изменения и согласование.
{note}
Документ:
{text}
"""


def to_text(value) -> str:
    if value is None:
        return ""

    if isinstance(value, (list, tuple)):
        return ", ".join(t for t in (to_text(v) for v in value) if t)

    text_value = str(value).strip()
    return "" if text_value.lower() in PLACEHOLDERS else text_value


def norm(value) -> str:
    return re.sub(r"[\W_]+", " ", to_text(value).lower()).strip()


def fit(model, column_name, value):
    value = to_text(value)
    length = getattr(model.__table__.columns[column_name].type, "length", None)
    return value[:length] if length else value


def ask_llm(prompt: str) -> dict:
    response = requests.post(
        f"{settings.OLLAMA_BASE_URL}/api/generate",
        json={
            "model": settings.OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": MODEL_SCHEMA,
            "options": {
                "temperature": settings.OLLAMA_TEMPERATURE,
                "num_ctx": settings.OLLAMA_NUM_CTX,
            },
        },
        timeout=300,
    )
    response.raise_for_status()

    raw = response.json().get("response", "")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return {}
        try:
            data = json.loads(match.group())
        except json.JSONDecodeError:
            return {}

    return data if isinstance(data, dict) else {}


def merge_results(document, results):
    process_name = ""
    steps, raci, calendar = [], [], []
    seen_steps, seen_raci, seen_cal = set(), set(), set()

    for data in results:
        if not process_name:
            process_name = to_text(data.get("process_name"))

        for step in data.get("steps") or []:
            if not isinstance(step, dict) or not to_text(step.get("name")):
                continue
            key = norm(step.get("name"))
            if key in seen_steps:
                continue
            seen_steps.add(key)
            steps.append(step)

        for item in data.get("raci") or []:
            if not isinstance(item, dict):
                continue
            value = to_text(item.get("raci")).upper()
            activity, role = to_text(item.get("activity")), to_text(item.get("role"))
            if value not in RACI_VALUES or not activity or not role:
                continue
            key = (norm(activity), norm(role), value)
            if key in seen_raci:
                continue
            seen_raci.add(key)
            raci.append({"activity": activity, "role": role, "raci": value})

        for item in data.get("calendar") or []:
            if not isinstance(item, dict) or not to_text(item.get("activity")):
                continue
            key = (norm(item.get("activity")), norm(item.get("owner")), norm(item.get("frequency")))
            if key in seen_cal:
                continue
            seen_cal.add(key)
            calendar.append(item)

    return {
        "process_name": process_name or document.title or "Неизвестный процесс",
        "steps": steps,
        "raci": raci,
        "calendar": calendar,
    }


def build_process_model(document):
    text = document.markdown or ""

    if not text.strip():
        print(f"Пропущен: {document.file_name} — нет текста")
        return None

    parts = split_text(text, max_context_chars(reserve_tokens=3500))
    total = len(parts)

    if total > 1:
        print(f"Документ разбит на {total} частей: {document.file_name}")

    results = []

    for index, part in enumerate(parts, start=1):
        note = ""
        if total > 1:
            note = (
                f"\nЭто часть {index} из {total} документа. "
                "Извлекай данные только из этой части.\n"
            )

        try:
            data = ask_llm(PROMPT_TEMPLATE.format(note=note, text=part))
        except Exception as exc:
            print(f"Ошибка LLM в части {index}/{total} ({document.file_name}): {exc}")
            continue

        if data:
            results.append(data)

    if not results:
        return None

    merged = merge_results(document, results)

    if not (merged["steps"] or merged["raci"] or merged["calendar"]):
        return None

    return merged


def cache_path(document) -> Path:
    return CACHE_DIR / f"{document.id}.json"


def save_cache(document, result):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path(document).write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_cache(document):
    path = cache_path(document)

    if not path.exists():
        return None

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def save_process(document, model_result):
    process_name = model_result["process_name"]

    for order, step in enumerate(model_result["steps"], start=1):
        db.session.add(ProcessStep(
            process_name=fit(ProcessStep, "process_name", process_name),
            step_order=order,
            name=fit(ProcessStep, "name", step.get("name")),
            performer=fit(ProcessStep, "performer", step.get("performer")),
            input_data=fit(ProcessStep, "input_data", step.get("input_data")),
            output_data=fit(ProcessStep, "output_data", step.get("output_data")),
            system=fit(ProcessStep, "system", step.get("system")),
            document_id=document.id,
        ))

    for item in model_result["raci"]:
        db.session.add(RaciAssignment(
            process_name=fit(RaciAssignment, "process_name", process_name),
            activity=fit(RaciAssignment, "activity", item["activity"]),
            role=fit(RaciAssignment, "role", item["role"]),
            raci=fit(RaciAssignment, "raci", item["raci"]),
        ))

    for item in model_result["calendar"]:
        db.session.add(CalendarActivity(
            process_name=fit(CalendarActivity, "process_name", process_name),
            activity=fit(CalendarActivity, "activity", item.get("activity")),
            owner=fit(CalendarActivity, "owner", item.get("owner")),
            frequency=fit(CalendarActivity, "frequency", item.get("frequency")),
            document_id=document.id,
        ))


def build_all(app, use_cache=False):
    with app.app_context():
        collected = []

        for document in Document.query.all():
            print(f"Процесс: {document.file_name}")

            result = load_cache(document) if use_cache else None

            if result:
                print("  результат взят из кэша")
            else:
                try:
                    result = build_process_model(document)
                except Exception as exc:
                    print(f"Ошибка при анализе {document.file_name}: {exc}")
                    continue

                if result:
                    save_cache(document, result)

            if not result:
                print(f"Процесс не найден: {document.file_name}")
                continue

            collected.append((document, result))

        if not collected:
            print("Данных нет, существующие таблицы не тронуты")
            return

        try:
            ProcessStep.query.delete()
            RaciAssignment.query.delete()
            CalendarActivity.query.delete()

            for document, result in collected:
                save_process(document, result)

            db.session.commit()
            print(f"Сохранено документов: {len(collected)}")
        except Exception:
            db.session.rollback()
            raise


if __name__ == "__main__":
    from app.web.app import create_app

    app = create_app()
    build_all(app, use_cache="--use-cache" in sys.argv)