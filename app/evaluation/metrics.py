import math
import re

MATCH_THRESHOLD = 0.7


def _norm(value) -> str:
    return re.sub(r"[\W_]+", " ", str(value or "").lower().replace("ё", "е")).strip()


def stems(text: str) -> set:
    words = re.findall(r"[0-9a-zа-я]+", _norm(text))
    return {w[:5] for w in words if len(w) >= 3 or w.isdigit()}


def numbers(text: str) -> set:
    return set(re.findall(r"\d+", _norm(text)))


def overlap(fragment: str, chunk_text: str) -> float:
    frag = stems(fragment)
    if not frag or not numbers(fragment) <= numbers(chunk_text):
        return 0.0
    return len(frag & stems(chunk_text)) / len(frag)


def source_matches(evidence: dict, source: str) -> bool:
    if not source:
        return True
    doc, src = _norm(evidence["document_name"]), _norm(source)
    if evidence["extraction"] == "file_metadata":
        return doc == src or doc == _norm(re.sub(r"\.pdf$", "", source, flags=re.I))
    return doc in src or src in doc


def chunk_matches(evidence: dict, chunk: dict, threshold: float = MATCH_THRESHOLD) -> bool:
    if not source_matches(evidence, chunk.get("source", "")):
        return False
    if evidence["extraction"] == "file_metadata":
        return bool(chunk.get("source"))
    return overlap(evidence["fragment"], chunk.get("text", "")) >= threshold


def retrieval_metrics(evidence: list, chunks: list, k: int = 5, threshold: float = MATCH_THRESHOLD) -> dict:
    chunks = chunks[:k]
    found = set()
    grades = []
    flags = []

    for chunk in chunks:
        matched = [e for e in evidence if chunk_matches(e, chunk, threshold)]
        grade = max((e["grade"] for e in matched), default=0)
        grades.append(grade)
        flags.append({"grade": grade, "evidence": [e["id"] for e in matched]})
        found.update(e["id"] for e in matched)

    relevant = [g for g in grades if g > 0]
    first = next((i for i, g in enumerate(grades, start=1) if g > 0), None)
    dcg = sum((2 ** g - 1) / math.log2(i + 1) for i, g in enumerate(grades, start=1))
    ideal = sorted((e["grade"] for e in evidence), reverse=True)[:k]
    idcg = sum((2 ** g - 1) / math.log2(i + 1) for i, g in enumerate(ideal, start=1))

    return {
        "recall": len(found) / len(evidence) if evidence else 0.0,
        "precision": len(relevant) / k,
        "mrr": 1 / first if first else 0.0,
        "ndcg": dcg / idcg if idcg else 0.0,
        "hit": 1.0 if relevant else 0.0,
        "found_evidence": sorted(found),
        "chunk_flags": flags,
    }


def fact_coverage(question: dict, fact_results: list) -> float:
    weights = {"present": 1.0, "partial": 0.5}
    status = {r.get("fact_id"): str(r.get("status", "")).lower() for r in fact_results if isinstance(r, dict)}
    facts = question["required_facts"]
    if not facts:
        return 0.0
    return sum(weights.get(status.get(f["id"], "missing"), 0.0) for f in facts) / len(facts)


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def summarize(rows: list) -> dict:
    keys = ["recall", "precision", "mrr", "ndcg", "hit"]
    summary = {f"{k}_at_5": mean([r["retrieval"].get(k) for r in rows if r.get("retrieval")]) for k in keys}
    judged = [r["judge"] for r in rows if r.get("judge")]

    for key in ("correctness", "completeness", "faithfulness", "relevance"):
        summary[key] = mean([j.get(key) for j in judged])

    summary["fact_coverage"] = mean([j.get("fact_coverage") for j in judged])
    summary["unsupported_claims_total"] = sum(len(j.get("unsupported_claims") or []) for j in judged) if judged else None
    summary["unsupported_claims_avg"] = mean([len(j.get("unsupported_claims") or []) for j in judged])
    summary["abstention_accuracy"] = mean([j.get("abstention_accuracy") for j in judged])
    summary["questions"] = len(rows)
    summary["errors"] = sum(1 for r in rows if r.get("error"))
    return summary
