"""graph_store.py 의 Cypher 쿼리를 JSON으로 내보낸다. Neo4j 공식 문법 검사기(@neo4j-cypher/language-support)로 검사할 때 쓴다.

  python -m scripts.lint_cypher > cypher.json
  (Node가 있는 곳에서) npm i @neo4j-cypher/language-support && node lint.mjs cypher.json
"""

import json

from app.services.graph_store import CYPHER

if __name__ == "__main__":
    out = {}
    for name, query in CYPHER.items():
        parts = [q for q in query.split(";") if q.strip()] if name == "constraints" else [query]
        for i, q in enumerate(parts):
            out[f"{name}{i if len(parts) > 1 else ''}"] = q
    print(json.dumps(out, ensure_ascii=False, indent=2))
