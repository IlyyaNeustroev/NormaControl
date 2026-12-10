import json
from pathlib import Path

import kuzu

from app.config.settings import settings


def dot_string(value):
    """Экранирование текста для строкового значения DOT."""
    return json.dumps(
        "" if value is None else str(value),
        ensure_ascii=False,
    )


def export_graph_to_dot():
    db_path = Path(settings.KUZU_DB_PATH).resolve()

    print(f"База Kuzu: {db_path}")

    # Не создаём случайно новую пустую базу при ошибке в пути.
    if not db_path.exists():
        raise FileNotFoundError(
            f"База Kuzu не найдена: {db_path}\n"
            "Проверьте settings.KUZU_DB_PATH и выполните build_graph."
        )

    database = kuzu.Database(str(db_path))
    connection = kuzu.Connection(database)

    try:
        lines = [
            "digraph documents {",
            "  rankdir=LR;",
            '  graph [charset="UTF-8"];',
            '  node [shape=box, style="rounded,filled",'
            ' fillcolor="#eef4ff", fontname="Arial"];',
            '  edge [fontname="Arial"];',
        ]

        # 1. Все документы, включая документы без связей.
        nodes = connection.execute(
            """
            MATCH (d:Document)
            RETURN d.id, d.file_name, d.title
            ORDER BY d.id
            """
        )

        node_count = 0

        while nodes.has_next():
            document_id, file_name, title = nodes.get_next()

            label = (
                f"{document_id}\n"
                f"{file_name or title or 'Без названия'}"
            )

            lines.append(
                f"  {dot_string(document_id)} "
                f"[label={dot_string(label)}];"
            )

            node_count += 1

        # 2. Все типы связей между документами.
        edges = connection.execute(
            """
            MATCH (a:Document)-[r]->(b:Document)
            RETURN a.id, b.id, label(r)
            """
        )

        edge_count = 0

        while edges.has_next():
            source_id, target_id, relation_type = edges.get_next()

            lines.append(
                f"  {dot_string(source_id)} -> "
                f"{dot_string(target_id)} "
                f"[label={dot_string(relation_type)}];"
            )

            edge_count += 1

        lines.append("}")

        # Корень проекта, независимо от текущего каталога запуска.
        project_root = Path(__file__).resolve().parents[2]
        output = project_root / "document_graph.dot"

        output.write_text("\n".join(lines), encoding="utf-8")

        print(f"Документов: {node_count}")
        print(f"Связей: {edge_count}")
        print(f"DOT сохранён: {output}")

        if node_count == 0:
            print(
                "В этой базе Kuzu нет узлов Document. "
                "Проверьте путь к базе и запуск build_graph."
            )
        elif edge_count == 0:
            print(
                "Документы есть, но связей между ними нет. "
                "На рисунке будут отдельные узлы без стрелок."
            )

    finally:
        connection.close()
        database.close()


if __name__ == "__main__":
    export_graph_to_dot()