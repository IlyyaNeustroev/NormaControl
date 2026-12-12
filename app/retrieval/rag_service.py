import re

import kuzu
import requests
from qdrant_client import QdrantClient
from sentence_transformers import SentenceTransformer

from app.config.settings import settings


_qdrant_client = None
_embedder = None

HISTORY_RE = re.compile(
    r"истори|предыдущ|прежн|ранее|взамен|замен|утрат|отмен|верси",
    re.IGNORECASE,
)


def get_qdrant():
    global _qdrant_client

    if _qdrant_client is None:
        _qdrant_client = QdrantClient(path=str(settings.QDRANT_LOCAL_PATH))

    return _qdrant_client


def get_embedder():
    global _embedder

    if _embedder is None:
        _embedder = SentenceTransformer(settings.EMBEDDING_MODEL)

    return _embedder


def vector_search(question, limit=10, collection=None):
    vector = get_embedder().encode(
        f"{settings.EMBEDDING_QUERY_PREFIX}{question}",
        normalize_embeddings=True,
    ).tolist()

    response = get_qdrant().query_points(
        collection_name=collection or settings.QDRANT_COLLECTION,
        query=vector,
        limit=limit,
    )

    return [
        {
            "document_id": p.payload.get("document_id"),
            "file_name": p.payload.get("file_name"),
            "chunk_id": p.payload.get("chunk_id"),
            "score": p.score,
            "text": p.payload.get("text") or "",
        }
        for p in response.points
    ]


def graph_context(document_ids):
    if not document_ids:
        return {}

    database = kuzu.Database(str(settings.KUZU_DB_PATH), read_only=True)
    graph = kuzu.Connection(database)
    context = {}

    try:
        for doc_id in document_ids:
            info = graph.execute(
                """
                MATCH (d:Document {id: $id})
                RETURN d.title, d.code, d.status, d.effective_date
                """,
                parameters={"id": doc_id},
            )
            row = next(iter(info), None)

            if not row:
                continue

            replaces = graph.execute(
                """
                MATCH (d:Document {id: $id})-[:REPLACES]->(o:Document)
                RETURN o.code, o.title
                """,
                parameters={"id": doc_id},
            )
            replaced_by = graph.execute(
                """
                MATCH (n:Document)-[:REPLACES]->(d:Document {id: $id})
                RETURN n.code, n.title
                """,
                parameters={"id": doc_id},
            )

            context[doc_id] = {
                "title": row[0],
                "code": row[1],
                "status": row[2],
                "effective_date": row[3],
                "replaces": [f"{r[0]} {r[1]}".strip() for r in replaces],
                "replaced_by": [f"{r[0]} {r[1]}".strip() for r in replaced_by],
            }
    finally:
        graph.close()
        database.close()

    return context


def select_chunks(question, chunks, graph, max_chunks=5):
    if HISTORY_RE.search(question):
        return chunks[:max_chunks], False

    active = [
        c for c in chunks
        if graph.get(c["document_id"], {}).get("status") != "утратил силу"
    ]

    if active:
        return active[:max_chunks], len(active) < len(chunks)

    return chunks[:max_chunks], True


def format_fragments(chunks):
    return "\n\n".join(
        f"[{c['file_name']}, чанк {c['chunk_id']}]\n{c['text']}"
        for c in chunks
    )


def format_graph(graph):
    lines = []

    for g in graph.values():
        lines.append(
            f"{g['code'] or 'без кода'} {g['title'] or ''}: "
            f"статус {g['status'] or 'не указан'}, "
            f"введён {g['effective_date'] or 'дата не указана'}, "
            f"заменяет: {', '.join(g['replaces']) or '-'}, "
            f"заменён: {', '.join(g['replaced_by']) or '-'}"
        )

    return "\n".join(lines) or "Данных графа нет."


def answer_question(question, top_k=5, collection=None):
    chunks = vector_search(question, limit=max(10, top_k * 2), collection=collection)

    if not chunks:
        return {
            "answer": "В базе нет релевантных документов.",
            "sources": [],
            "graph": {},
        }

    document_ids = list(dict.fromkeys(
        c["document_id"] for c in chunks if c["document_id"] is not None
    ))
    graph = graph_context(document_ids)

    chunks_for_prompt, obsolete_filtered = select_chunks(question, chunks, graph, max_chunks=top_k)

    note = (
        "Фрагменты документов, утративших силу, исключены из выборки или "
        "отмечены в данных графа."
        if obsolete_filtered else ""
    )

    prompt = f"""Ты анализируешь корпоративные документы предприятия.

Вопрос:
{question}

Фрагменты документов:
{format_fragments(chunks_for_prompt)}

Данные графа знаний:
{format_graph(graph)}

{note}

Правила:
1. Отвечай только на основе предоставленных данных.
2. Не придумывай документы, версии, даты или связи.
3. Если данных недостаточно, прямо скажи об этом.
4. Укажи, какие документы использованы.
5. Если документ утратил силу или заменён другим, прямо скажи об этом.
6. Если есть связи замены, объясни их.

Ответь на русском.
"""

    response = requests.post(
        f"{settings.OLLAMA_BASE_URL}/api/generate",
        json={
            "model": settings.OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": settings.OLLAMA_TEMPERATURE,
                "num_ctx": settings.OLLAMA_NUM_CTX,
            },
        },
        timeout=300,
    )
    response.raise_for_status()
    data = response.json()

    prompt_tokens = data.get("prompt_eval_count", 0)

    if prompt_tokens >= settings.OLLAMA_NUM_CTX * 0.9:
        print(
            f"Предупреждение: промпт {prompt_tokens} токенов "
            f"при окне {settings.OLLAMA_NUM_CTX}, возможна обрезка"
        )

    return {
        "answer": data.get("response", ""),
        "sources": chunks_for_prompt,
        "graph": graph,
        "prompt_tokens": prompt_tokens,
    }