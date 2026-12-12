from datetime import datetime

from app.db.models import db


class EvalRun(db.Model):
    __tablename__ = "eval_runs"

    id = db.Column(db.Integer, primary_key=True)
    config_id = db.Column(db.String(64), index=True)
    collection = db.Column(db.String(128))
    top_k = db.Column(db.Integer, default=5)
    use_judge = db.Column(db.Boolean, default=True)
    llm_model = db.Column(db.String(128))
    judge_model = db.Column(db.String(128))
    status = db.Column(db.String(32), default="running")
    progress = db.Column(db.Integer, default=0)
    total = db.Column(db.Integer, default=0)
    started_at = db.Column(db.DateTime, default=datetime.now)
    finished_at = db.Column(db.DateTime)
    summary = db.Column(db.JSON)
    error = db.Column(db.Text)


class EvalResult(db.Model):
    __tablename__ = "eval_results"

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey("eval_runs.id"), index=True)
    question_id = db.Column(db.String(16))
    answer = db.Column(db.Text)
    contexts = db.Column(db.JSON)
    retrieval = db.Column(db.JSON)
    judge = db.Column(db.JSON)
    error = db.Column(db.Text)
    seconds = db.Column(db.Float)


def ensure_tables():
    for model in (EvalRun, EvalResult):
        model.__table__.create(bind=db.engine, checkfirst=True)
