import kuzu

from app.db.models import Document, DocumentRelation
from app.config.settings import settings

REL_QUERIES = {
    "REPLACES": """
        MATCH (a:Document {id: $source}), (b:Document {id: $target})
        MERGE (a)-[:REPLACES]->(b)
    """,
    "REFERENCES": """
        MATCH (a:Document {id: $source}), (b:Document {id: $target})
        MERGE (a)-[:REFERENCES]->(b)
    """,
}


def build_graph(app):
    settings.KUZU_DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    database = kuzu.Database(str(settings.KUZU_DB_PATH))
    connection = kuzu.Connection(database)

    try:
        connection.execute(
            "CREATE NODE TABLE IF NOT EXISTS Document ("
            "id INT64, file_name STRING, title STRING, code STRING, "
            "status STRING, effective_date STRING, PRIMARY KEY(id))"
        )
        connection.execute("CREATE REL TABLE IF NOT EXISTS REPLACES (FROM Document TO Document)")
        connection.execute("CREATE REL TABLE IF NOT EXISTS REFERENCES (FROM Document TO Document)")

        connection.execute("MATCH ()-[r:REPLACES]->() DELETE r")
        connection.execute("MATCH ()-[r:REFERENCES]->() DELETE r")

        with app.app_context():
            for document in Document.query.all():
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

            skipped = 0
            for relation in DocumentRelation.query.all():
                query = REL_QUERIES.get(relation.relation_type)

                if not query or relation.target_document_id is None:
                    skipped += 1
                    continue

                connection.execute(
                    query,
                    parameters={
                        "source": relation.source_document_id,
                        "target": relation.target_document_id,
                    },
                )

        print(f"Граф Kuzu построен, пропущено связей без цели: {skipped}")
    finally:
        connection.close()
        database.close()

if __name__ == "__main__":
    from app.web.app import create_app

    app = create_app()
    build_graph(app)