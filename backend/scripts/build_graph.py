"""청약 제도 지식 그래프(Neo4j)를 PostgreSQL 데이터로 적재한다.

  전체 적재       docker compose exec backend python -m scripts.build_graph
  최근 N일만      docker compose exec backend python -m scripts.build_graph --since-days 30
  상태 보기       docker compose exec backend python -m scripts.build_graph --status
  마감 공고 정리   docker compose exec backend python -m scripts.build_graph --prune-days 365 [--apply]

여러 번 실행해도 중복이 생기지 않는다 (MERGE). 그래프는 PostgreSQL에서 언제든 다시 만들 수 있는 파생 데이터다.
Neo4j Browser(http://localhost:7474, 계정 neo4j / NEO4J_PASSWORD)에서 MATCH (n) RETURN n LIMIT 100 으로 볼 수 있다.
"""

import argparse
import json
from datetime import date, timedelta

from app.core.config import settings
from app.core.logging_setup import setup_logging
from app.services.graph_builder import build_graph, prune_graph
from app.services import graph_store
from app.services.graph_store import get_graph_store


def _default(o):
    return o.isoformat() if hasattr(o, "isoformat") else str(o)


if __name__ == "__main__":
    setup_logging(settings.log_level)
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--since-days", type=int, help="최근 N일 안에 마감(또는 공고)된 공고만 적재")
    parser.add_argument("--status", action="store_true", help="노드·관계 수만 보여 준다")
    parser.add_argument("--prune-days", type=int, help="마감 후 N일 지난 공고 노드 정리 (미리 보기, --apply로 실제 삭제)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    store = get_graph_store()
    if store is None:
        if not settings.neo4j_uri:
            raise SystemExit("NEO4J_URI가 비어 있습니다. 백엔드 컨테이너가 예전 설정으로 떠 있는 경우가 많습니다.\n"
                             "  docker compose up -d --build   (새 docker-compose.yml 의 neo4j 서비스·환경 변수를 반영)")
        raise SystemExit(f"Neo4j({settings.neo4j_uri})에 연결하지 못했습니다: {graph_store.last_error}\n"
                         "  docker compose ps neo4j  로 상태가 healthy 인지 확인하세요 (처음 켤 때 30초~1분 걸림).\n"
                         "  ModuleNotFoundError 면 이미지에 neo4j 패키지가 없는 것이라 docker compose up -d --build 가 필요합니다.")
    if args.status:
        result = store.counts()
    elif args.prune_days:
        result = prune_graph(args.prune_days, store, apply=args.apply)
    else:
        since = date.today() - timedelta(days=args.since_days) if args.since_days else None
        result = build_graph(since=since, store=store)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=_default))
