def run_rag(question: str, top_k: int = 5, collection: str | None = None) -> dict:
    from app.retrieval.rag_service import answer_question

    result = answer_question(question, top_k=top_k, collection=collection)

    contexts = [
        {
            "text": chunk.get("text") or "",
            "source": chunk.get("file_name") or "",
            "score": chunk.get("score"),
        }
        for chunk in result.get("sources", [])
    ]

    return {"answer": result.get("answer", ""), "contexts": contexts}