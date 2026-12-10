import uuid

from sentence_transformers import SentenceTransformer
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)

from app.db.models import db, Document, DocumentChunk
from app.config.settings import settings


client = None
model = None


def chunk_text(text, size=None, overlap=None):
    size = size or settings.CHUNK_SIZE
    overlap = settings.CHUNK_OVERLAP if overlap is None else overlap

    if not text:
        return []

    chunks = []
    start = 0
    step = max(size - overlap, 1)

    while start < len(text):
        chunks.append(text[start:start + size])
        start += step

    return chunks


def delete_document_points(document_id):
    client.delete(
        collection_name=settings.QDRANT_COLLECTION,
        points_selector=Filter(
            must=[
                FieldCondition(
                    key="document_id",
                    match=MatchValue(value=document_id),
                )
            ]
        ),
    )


def build_index(app):
    global client, model

    settings.QDRANT_LOCAL_PATH.mkdir(parents=True, exist_ok=True)

    client = QdrantClient(path=str(settings.QDRANT_LOCAL_PATH))
    model = SentenceTransformer(settings.EMBEDDING_MODEL)

    try:
        with app.app_context():
            if not client.collection_exists(settings.QDRANT_COLLECTION):
                client.create_collection(
                    collection_name=settings.QDRANT_COLLECTION,
                    vectors_config=VectorParams(
                        size=model.get_sentence_embedding_dimension(),
                        distance=Distance.COSINE,
                    ),
                )

            for document in Document.query.all():
                chunks = chunk_text(document.markdown or "")

                if not chunks:
                    print(f"Пустой текст, пропущен: {document.file_name}")
                    continue

                delete_document_points(document.id)
                DocumentChunk.query.filter_by(document_id=document.id).delete()

                vectors = model.encode(
                    [f"{settings.EMBEDDING_PASSAGE_PREFIX}{c}" for c in chunks],
                    normalize_embeddings=True,
                    batch_size=16,
                    show_progress_bar=False,
                ).tolist()

                points = []

                for i, (chunk, vector) in enumerate(zip(chunks, vectors)):
                    points.append(
                        PointStruct(
                            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{document.id}:{i}")),
                            vector=vector,
                            payload={
                                "document_id": document.id,
                                "file_name": document.file_name,
                                "chunk_id": i,
                                "text": chunk,
                            },
                        )
                    )

                    db.session.add(
                        DocumentChunk(
                            document_id=document.id,
                            chunk_id=i,
                            text=chunk,
                        )
                    )

                client.upsert(
                    collection_name=settings.QDRANT_COLLECTION,
                    points=points,
                )

                db.session.commit()
                print(f"Индексирован: {document.file_name} ({len(chunks)} чанков)")

    finally:
        client.close()
        print("Qdrant client закрыт")


if __name__ == "__main__":
    from app.web.app import create_app

    app = create_app()
    build_index(app)