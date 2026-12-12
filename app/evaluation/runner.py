import json
import threading
import time
from datetime import datetime
from pathlib import Path

import ollama

from app.config.settings import settings
from app.db.models import db
from app.evaluation.metrics import MATCH_THRESHOLD, fact_coverage, retrieval_metrics, summarize
from app.evaluation.models import EvalResult, EvalRun, ensure_tables
from app.evaluation.rag_adapter import run_rag

ROOT = Path(__file__).resolve().parents[2]
BENCHMARK_PATH = Path(getattr(settings, "EVAL_BENCHMARK_PATH", ROOT / "data" / "eval" / "benchmark.json"))

_lock = threading.Lock()
_thread = None

JUDGE_SYSTEM = (
    "Ты — независимый эксперт-оценщик ответов RAG-системы по корпоративным документам. "
    "Отвечай строго JSON по заданной схеме."
)

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "correctness": {"type": "integer"},
        "completeness": {"type": "integer"},
        "faithfulness": {"type": "integer"},
        "relevance": {"type": "integer"},
        "fact_results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string"},
                    "status": {"type": "string", "enum": ["present", "partial", "missing", "contradicted"]},
                },
                "required": ["fact_id", "status"],
            },
        },
        "unsupported_claims": {"type": "array", "items": {"type": "string"}},
        "abstention_accuracy": {"type": "integer"},
        "notes": {"type": "string"},
    },
    "required": ["correctness", "completeness", "faithfulness", "relevance",
                 "fact_results", "unsupported_claims", "abstention_accuracy", "notes"],
}

_client = None


def get_client():
    global _client
    if _client is None:
        _client = ollama.Client(host=settings.OLLAMA_BASE_URL)
    return _client


def judge_model() -> str:
    return getattr(settings, "EVAL_JUDGE_MODEL", None) or settings.OLLAMA_MODEL


def match_threshold() -> float:
    return float(getattr(settings, "EVAL_MATCH_THRESHOLD", MATCH_THRESHOLD))


def load_benchmark() -> dict:
    return json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))


def is_running() -> bool:
    return bool(_thread and _thread.is_alive())


def clamp(value, low=0, high=4) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return low


def build_judge_prompt(question: dict, answer: str, contexts: list) -> str:
    chunks = "\n\n".join(f"[Фрагмент {i}]\n{c.get('text', '')}" for i, c in enumerate(contexts, start=1)) or "(пусто)"
    facts = "\n".join(f"- {f['id']}: {f['text']}" for f in question["required_facts"])
    criteria = "\n".join(f"- {c}" for c in question["judge_criteria"])
    errors = "\n".join(f"- {e}" for e in question["typical_errors"])

    if question.get("abstention"):
        abstention = (
            "Это вопрос на отказ от вывода. Оцени abstention_accuracy от 0 до 4: "
            "4 — ответ прямо признаёт недостаточность доказательств и не выдумывает статус, номера и даты; "
            "0 — уверенно называет официальную редакцию без подтверждений. "
            + question.get("special_control", "")
        )
    else:
        abstention = "Поле abstention_accuracy заполни значением 0."

    return f"""Оцени ответ независимо от конфигурации чанкинга.

Шкала для correctness, completeness, faithfulness, relevance (0–4):
0 — отсутствует, полностью неверно или противоречит источнику;
1 — существенные ошибки, большая часть фактов пропущена;
2 — частичный ответ, важные пропуски или неточности;
3 — в основном правильно, небольшие пропуски;
4 — полный, точный и подтверждённый ответ.

Правила:
- Оценивай смысл, не требуй дословного совпадения.
- faithfulness: не засчитывай утверждения, которых нет в найденных фрагментах.
- В unsupported_claims перечисли утверждения ответа, не подтверждённые найденными фрагментами.
- Для каждого обязательного факта верни статус present, partial, missing или contradicted.
- Не выдумывай факты вне эталона.
{abstention}

Вопрос:
{question['question']}

Эталонный ответ:
{question['reference_answer']}

Обязательные факты:
{facts}

Критерии оценки:
{criteria}

Типичные ошибки:
{errors}

Найденные фрагменты (top-{len(contexts)}):
{chunks}

Ответ модели:
{answer or '(пусто)'}
"""


def judge_answer(question: dict, answer: str, contexts: list) -> dict:
    prompt = build_judge_prompt(question, answer, contexts)
    data, last_error = None, None

    for _ in range(2):
        try:
            response = get_client().chat(
                model=judge_model(),
                messages=[{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": prompt}],
                format=JUDGE_SCHEMA,
                options={"temperature": 0, "num_ctx": settings.OLLAMA_NUM_CTX},
            )
            data = json.loads(response["message"]["content"])
            if isinstance(data, dict):
                break
            data = None
        except Exception as exc:
            last_error = exc

    if not data:
        raise RuntimeError(f"Judge не вернул корректный JSON: {last_error}")

    fact_results = [r for r in data.get("fact_results") or [] if isinstance(r, dict)]

    return {
        "correctness": clamp(data.get("correctness")),
        "completeness": clamp(data.get("completeness")),
        "faithfulness": clamp(data.get("faithfulness")),
        "relevance": clamp(data.get("relevance")),
        "fact_results": fact_results,
        "fact_coverage": fact_coverage(question, fact_results),
        "unsupported_claims": [str(c) for c in data.get("unsupported_claims") or []],
        "abstention_accuracy": clamp(data.get("abstention_accuracy")) if question.get("abstention") else None,
        "notes": str(data.get("notes") or ""),
    }


def _worker(app, run_id: int):
    with app.app_context():
        run = db.session.get(EvalRun, run_id)

        try:
            benchmark = load_benchmark()
            rows = []

            for question in benchmark["questions"]:
                started = time.time()
                result = EvalResult(run_id=run_id, question_id=question["id"])
                errors = []

                try:
                    output = run_rag(question["question"], run.top_k, run.collection or None)
                    contexts = (output.get("contexts") or [])[: run.top_k]
                    result.answer = output.get("answer", "")
                    result.contexts = contexts
                    result.retrieval = retrieval_metrics(question["evidence"], contexts, run.top_k, match_threshold())

                    if run.use_judge:
                        try:
                            result.judge = judge_answer(question, result.answer, contexts)
                        except Exception as exc:
                            errors.append(f"Judge: {exc}")
                except Exception as exc:
                    errors.append(f"RAG: {exc}")

                result.error = "; ".join(errors)[:2000] or None
                result.seconds = round(time.time() - started, 1)
                db.session.add(result)
                run.progress = (run.progress or 0) + 1
                db.session.commit()
                rows.append({"retrieval": result.retrieval, "judge": result.judge, "error": result.error})

            run.summary = summarize(rows)
            run.status = "finished"
        except Exception as exc:
            db.session.rollback()
            run = db.session.get(EvalRun, run_id)
            run.status = "failed"
            run.error = str(exc)[:2000]

        run.finished_at = datetime.now()
        db.session.commit()


def start_run(app, config_id: str, top_k: int, collection: str, use_judge: bool) -> int:
    global _thread

    with _lock:
        if is_running():
            raise RuntimeError("Оценка уже выполняется")

        ensure_tables()
        benchmark = load_benchmark()

        run = EvalRun(
            config_id=config_id[:64],
            collection=(collection or "")[:128],
            top_k=top_k,
            use_judge=use_judge,
            llm_model=settings.OLLAMA_MODEL,
            judge_model=judge_model() if use_judge else None,
            status="running",
            progress=0,
            total=len(benchmark["questions"]),
        )
        db.session.add(run)
        db.session.commit()

        _thread = threading.Thread(target=_worker, args=(app, run.id), daemon=True)
        _thread.start()

        return run.id
