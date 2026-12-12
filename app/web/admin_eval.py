from datetime import datetime

from flask import Blueprint, current_app, jsonify, render_template, request

from app.db.models import db
from app.evaluation.models import EvalResult, EvalRun, ensure_tables
from app.evaluation.runner import is_running, load_benchmark, start_run
from app.web.admin import admin_required

eval_bp = Blueprint("admin_eval", __name__, url_prefix="/admin/eval")


def fmt(value):
    return value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else None


def run_to_dict(run: EvalRun) -> dict:
    if run.status == "running" and not is_running():
        run.status = "interrupted"
        db.session.commit()

    return {
        "id": run.id,
        "config_id": run.config_id,
        "collection": run.collection,
        "top_k": run.top_k,
        "use_judge": run.use_judge,
        "llm_model": run.llm_model,
        "judge_model": run.judge_model,
        "status": run.status,
        "progress": run.progress,
        "total": run.total,
        "started_at": fmt(run.started_at),
        "finished_at": fmt(run.finished_at),
        "summary": run.summary,
        "error": run.error,
    }


@eval_bp.get("/")
@admin_required
def eval_page():
    ensure_tables()
    return render_template("eval.html")


@eval_bp.post("/run")
@admin_required
def run():
    payload = request.get_json(silent=True) or {}
    config_id = (payload.get("config_id") or "").strip()

    if not config_id:
        return jsonify({"error": "Укажите метку конфигурации"}), 400

    try:
        top_k = max(1, min(int(payload.get("top_k") or 5), 20))
        run_id = start_run(
            current_app._get_current_object(),
            config_id,
            top_k,
            (payload.get("collection") or "").strip(),
            bool(payload.get("use_judge", True)),
        )
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    return jsonify({"ok": True, "run_id": run_id})


@eval_bp.get("/api/runs")
@admin_required
def runs():
    ensure_tables()
    items = EvalRun.query.order_by(EvalRun.id.desc()).limit(50).all()
    return jsonify([run_to_dict(r) for r in items])


@eval_bp.get("/api/run/<int:run_id>")
@admin_required
def run_detail(run_id: int):
    run = db.session.get(EvalRun, run_id)

    if run is None:
        return jsonify({"error": "Запуск не найден"}), 404

    questions = {q["id"]: q for q in load_benchmark()["questions"]}
    results = EvalResult.query.filter_by(run_id=run_id).order_by(EvalResult.question_id).all()

    return jsonify({
        "run": run_to_dict(run),
        "results": [
            {
                "question_id": r.question_id,
                "title": questions.get(r.question_id, {}).get("title"),
                "difficulty": questions.get(r.question_id, {}).get("difficulty"),
                "question": questions.get(r.question_id, {}).get("question"),
                "answer": r.answer,
                "contexts": r.contexts,
                "retrieval": r.retrieval,
                "judge": r.judge,
                "error": r.error,
                "seconds": r.seconds,
            }
            for r in results
        ],
    })
