import json
import re
from pathlib import Path

import kuzu
import ollama

from app.config.settings import settings
from app.db.models import Document


PROCESS_OUTPUT_DIR = Path("data/processed/process")

CHARS_PER_TOKEN = 2.2
PROMPT_RESERVE_TOKENS = 2000

SYSTEM_PROMPT = """
Ты — инженер по анализу технической документации.

Твоя задача — извлечь из текста документа этапы технологического или производственного процесса.

Правила:
1. Извлекай только информацию, которая прямо есть в тексте.
2. Не придумывай этапы.
3. Если этапов нет, верни пустой список.
4. Отвечай строго валидным JSON без markdown, без пояснений и без лишнего текста.
5. Каждый этап должен быть коротким и понятным.
6. Сохраняй порядок этапов.
7. Если в тексте есть номера операций, используй их в поле step_number.
8. Если номера нет, ставь пустую строку.

Формат ответа:
{
  "process_name": "Название процесса",
  "steps": [
    {
      "step_number": "1",
      "name": "Название этапа",
      "description": "Краткое описание этапа",
      "document_ref": "Ссылка на документ или пункт, если есть"
    }
  ]
}
"""

PROCESS_SCHEMA = {
    "type": "object",
    "properties": {
        "process_name": {"type": "string"},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "step_number": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "document_ref": {"type": "string"},
                },
                "required": ["step_number", "name", "description", "document_ref"],
            },
        },
    },
    "required": ["process_name", "steps"],
}

_llm_client = None


def get_llm_client():
    global _llm_client

    if _llm_client is None:
        _llm_client = ollama.Client(host=settings.OLLAMA_BASE_URL)

    return _llm_client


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
    try:
        return json.loads(clean_json(text))
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)

        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                return None

    return None


def max_context_chars() -> int:
    budget = max(settings.OLLAMA_NUM_CTX - PROMPT_RESERVE_TOKENS, 1000)
    return int(budget * CHARS_PER_TOKEN)


def build_context(document, max_chars: int | None = None) -> str:
    max_chars = max_chars or max_context_chars()
    text = document.markdown or document.raw_text or ""

    if len(text) > max_chars:
        print(
            f"Текст усечён до {max_chars} из {len(text)} символов: "
            f"{document.file_name}"
        )
        text = text[:max_chars]

    return text


def extract_process(document) -> dict | None:
    context = build_context(document)

    if not context.strip():
        print(f"Пропущен: {document.file_name} — нет текста")
        return None

    prompt = f"""
Документ:
{context}

Извлеки этапы процесса из этого документа.
"""

    response = get_llm_client().chat(
        model=settings.OLLAMA_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        format=PROCESS_SCHEMA,
        options={
            "temperature": settings.OLLAMA_TEMPERATURE,
            "num_ctx": settings.OLLAMA_NUM_CTX,
        },
    )

    content = response["message"]["content"]
    data = extract_json(content)

    if not isinstance(data, dict):
        print(f"Не удалось распарсить JSON для: {document.file_name}")
        print(content[:500])
        return None

    return data


def save_process_result(document, data: dict):
    PROCESS_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    safe_name = re.sub(r"[^\w\-]+", "_", document.file_name)
    output_path = PROCESS_OUTPUT_DIR / f"{safe_name}.json"

    with output_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return output_path


def create_schema(connection):
    connection.execute("""
        CREATE NODE TABLE IF NOT EXISTS Document (
            id INT64,
            file_name STRING,
            title STRING,
            code STRING,
            status STRING,
            effective_date STRING,
            PRIMARY KEY(id)
        )
    """)
    connection.execute("""
        CREATE NODE TABLE IF NOT EXISTS Process (
            name STRING,
            PRIMARY KEY(name)
        )
    """)
    connection.execute("""
        CREATE NODE TABLE IF NOT EXISTS ProcessStep (
            id STRING,
            step_number STRING,
            name STRING,
            description STRING,
            document_ref STRING,
            PRIMARY KEY(id)
        )
    """)
    connection.execute("CREATE REL TABLE IF NOT EXISTS HAS_STEP (FROM Process TO ProcessStep)")
    connection.execute("CREATE REL TABLE IF NOT EXISTS NEXT_STEP (FROM ProcessStep TO ProcessStep)")
    connection.execute("CREATE REL TABLE IF NOT EXISTS BASED_ON_DOCUMENT (FROM ProcessStep TO Document)")


def ensure_document_node(connection, document):
    connection.execute(
        """
        MERGE (d:Document {id: $id})
        SET d.file_name = $file_name,
            d.title = $title,
            d.code = $code,
            d.status = $status,
            d.effective_date = $effective_date
        """,
        parameters={
            "id": document.id,
            "file_name": document.file_name,
            "title": document.title or "",
            "code": document.code or "",
            "status": document.status or "действует",
            "effective_date": str(document.effective_date or ""),
        },
    )


def delete_old_steps(connection, document_id):
    connection.execute(
        """
        MATCH (s:ProcessStep)-[:BASED_ON_DOCUMENT]->(d:Document {id: $id})
        DETACH DELETE s
        """,
        parameters={"id": document_id},
    )


def text_value(value) -> str:
    return "" if value is None else str(value).strip()


def save_to_graph(connection, document, process_name, steps):
    ensure_document_node(connection, document)
    delete_old_steps(connection, document.id)

    connection.execute(
        "MERGE (p:Process {name: $process_name})",
        parameters={"process_name": process_name},
    )

    previous_step_id = None

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue

        step_id = f"{document.id}_{index}"

        connection.execute(
            """
            MERGE (s:ProcessStep {id: $step_id})
            SET s.step_number = $step_number,
                s.name = $name,
                s.description = $description,
                s.document_ref = $document_ref
            """,
            parameters={
                "step_id": step_id,
                "step_number": text_value(step.get("step_number")),
                "name": text_value(step.get("name")),
                "description": text_value(step.get("description")),
                "document_ref": text_value(step.get("document_ref")),
            },
        )

        connection.execute(
            """
            MATCH (p:Process {name: $process_name}), (s:ProcessStep {id: $step_id})
            MERGE (p)-[:HAS_STEP]->(s)
            """,
            parameters={"process_name": process_name, "step_id": step_id},
        )

        connection.execute(
            """
            MATCH (s:ProcessStep {id: $step_id}), (d:Document {id: $document_id})
            MERGE (s)-[:BASED_ON_DOCUMENT]->(d)
            """,
            parameters={"step_id": step_id, "document_id": document.id},
        )

        if previous_step_id:
            connection.execute(
                """
                MATCH (a:ProcessStep {id: $previous_step_id}), (b:ProcessStep {id: $step_id})
                MERGE (a)-[:NEXT_STEP]->(b)
                """,
                parameters={
                    "previous_step_id": previous_step_id,
                    "step_id": step_id,
                },
            )

        previous_step_id = step_id


def build_process_graph(app):
    db_path = settings.KUZU_DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)

    database = kuzu.Database(str(db_path))
    connection = kuzu.Connection(database)

    try:
        create_schema(connection)

        with app.app_context():
            for document in Document.query.all():
                print(f"Анализ: {document.file_name}")

                try:
                    data = extract_process(document)

                    if not data:
                        continue

                    process_name = (
                        text_value(data.get("process_name"))
                        or document.title
                        or document.file_name
                    )
                    steps = data.get("steps") or []

                    if not steps:
                        print(f"Этапы не найдены: {document.file_name}")
                        continue

                    save_process_result(document, data)
                    save_to_graph(connection, document, process_name, steps)

                    print(f"Обработано этапов: {len(steps)} — {document.file_name}")
                except Exception as exc:
                    print(f"Ошибка при обработке {document.file_name}: {exc}")
    finally:
        connection.close()
        database.close()

    print("Граф процессов построен")


if __name__ == "__main__":
    from app.web.app import create_app

    app = create_app()
    build_process_graph(app)