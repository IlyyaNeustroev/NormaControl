import hmac
import json
import os
import platform
import subprocess
import sys
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path

import requests
from flask import Blueprint, Response, jsonify, render_template, request
from sqlalchemy import func, text

from app.config.settings import settings
from app.db.models import db, Document, ChecklistItem


admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

ROOT = Path(__file__).resolve().parents[2]
RAW_DIR = Path(getattr(settings, "RAW_DIR", ROOT / "data" / "raw"))
STATE_FILE = ROOT / "data" / "pipeline_state.json"
LOG_FILE = ROOT / "data" / "pipeline.log"

PIPELINE = [
    ("Парсинг документов", "app.ingestion.parse_documents"),
    ("Извлечение метаданных", "app.extraction.extract_metadata"),
    ("Построение индекса", "app.indexing.build_index"),
    ("Построение графа", "app.graph.build_graph"),
    ("Чек-лист и находки", "app.analysis.checklist"),
    ("Процессы, RACI, календарь", "app.process.build_process"),
]

_lock = threading.Lock()
_thread = None


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        password = os.environ.get("ADMIN_PASSWORD")

        if not password:
            if request.remote_addr not in ("127.0.0.1", "::1"):
                return Response(
                    "Админка доступна только с localhost. Задайте ADMIN_PASSWORD.",
                    403,
                )
            return view(*args, **kwargs)

        auth = request.authorization
        user = os.environ.get("ADMIN_USER", "admin")
        ok = (
            auth is not None
            and hmac.compare_digest((auth.username or "").encode(), user.encode())
            and hmac.compare_digest((auth.password or "").encode(), password.encode())
        )

        if not ok:
            return Response(
                "Требуется авторизация", 401,
                {"WWW-Authenticate": 'Basic realm="Admin"'},
            )

        return view(*args, **kwargs)

    return wrapper


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def read_state() -> dict:
    if not STATE_FILE.exists():
        return {"status": "idle", "steps": []}

    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"status": "idle", "steps": []}

    if state.get("status") == "running" and not (_thread and _thread.is_alive()):
        state["status"] = "interrupted"

    return state


def write_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def run_pipeline():
    state = {
        "status": "running",
        "started_at": now_str(),
        "finished_at": None,
        "current_step": None,
        "steps": [
            {"title": title, "module": module, "status": "pending",
             "returncode": None, "seconds": None}
            for title, module in PIPELINE
        ],
    }
    write_state(state)

    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    }

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

    with LOG_FILE.open("w", encoding="utf-8") as log:
        failed = False

        for step in state["steps"]:
            if failed:
                step["status"] = "skipped"
                continue

            step["status"] = "running"
            state["current_step"] = step["title"]
            write_state(state)

            log.write(f"\n=== {step['title']} (python -m {step['module']}) ===\n")
            log.flush()

            started = time.time()

            try:
                proc = subprocess.run(
                    [sys.executable, "-m", step["module"]],
                    cwd=ROOT,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                code = proc.returncode
            except Exception as exc:
                log.write(f"Не удалось запустить шаг: {exc}\n")
                code = -1

            step["returncode"] = code
            step["seconds"] = round(time.time() - started, 1)
            step["status"] = "success" if code == 0 else "failed"
            failed = code != 0
            write_state(state)

    state["status"] = "failed" if failed else "success"
    state["current_step"] = None
    state["finished_at"] = now_str()
    write_state(state)


def collect_documents():
    analyzed_ids = {
        row[0] for row in db.session.query(ChecklistItem.document_id).distinct()
    }
    documents = Document.query.order_by(Document.title).all()

    rows = [
        {
            "id": d.id,
            "code": d.code,
            "title": d.title or d.file_name,
            "file_name": d.file_name,
            "status": d.status,
            "updated_at": d.updated_at,
            "analyzed": d.id in analyzed_ids,
        }
        for d in documents
    ]

    known = {d.file_name for d in documents}
    new_files = []

    if RAW_DIR.exists():
        for path in sorted(RAW_DIR.rglob("*")):
            if not path.is_file() or path.name.startswith(("~$", ".")):
                continue

            relative = path.relative_to(RAW_DIR).as_posix()

            if path.name in known or relative in known:
                continue

            stat = path.stat()
            new_files.append({
                "name": relative,
                "size_kb": round(stat.st_size / 1024, 1),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })

    return rows, new_files


def system_info() -> dict:
    info = {
        "llm": getattr(settings, "OLLAMA_MODEL", "—"),
        "num_ctx": getattr(settings, "OLLAMA_NUM_CTX", "—"),
        "temperature": getattr(settings, "OLLAMA_TEMPERATURE", "—"),
        "python": platform.python_version(),
        "ollama": "недоступен",
        "postgres": "недоступен",
    }

    try:
        response = requests.get(f"{settings.OLLAMA_BASE_URL}/api/version", timeout=3)
        response.raise_for_status()
        info["ollama"] = response.json().get("version", "?")
    except Exception:
        pass

    try:
        info["postgres"] = db.session.execute(text("SHOW server_version")).scalar()
    except Exception:
        db.session.rollback()

    return info


@admin_bp.get("/")
@admin_required
def admin_page():
    documents, new_files = collect_documents()
    last_update = db.session.query(func.max(Document.updated_at)).scalar()

    return render_template(
        "admin.html",
        documents=documents,
        new_files=new_files,
        state=read_state(),
        info=system_info(),
        last_update=last_update,
        raw_dir=str(RAW_DIR),
    )


@admin_bp.post("/run")
@admin_required
def run():
    global _thread

    with _lock:
        if _thread and _thread.is_alive():
            return jsonify({"error": "Пайплайн уже запущен"}), 409

        _thread = threading.Thread(target=run_pipeline, daemon=True)
        _thread.start()

    return jsonify({"ok": True})


@admin_bp.get("/status")
@admin_required
def status():
    log = ""

    if LOG_FILE.exists():
        log = LOG_FILE.read_text(encoding="utf-8", errors="replace")[-8000:]

    return jsonify({"state": read_state(), "log": log})