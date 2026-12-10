import os
import graphviz

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

dot_path = os.path.join(BASE_DIR, "document_graph.dot")
out_path = os.path.join(BASE_DIR, "document_graph")

dot = graphviz.Source.from_file(dot_path)
dot.render(out_path, format="png", cleanup=True)

print("PNG создан:", os.path.join(BASE_DIR, "document_graph.png"))