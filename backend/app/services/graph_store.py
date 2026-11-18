"""Neo4j 그래프 DB 연결 · 적재 · 조회 (청약 제도 지식 그래프).

노드
  SupplyCategory {name}                  공급 분류 4종 (공공분양 · 민간분양 · 공공임대 · 민간임대)
  HousingType {name, summary}            주택 유형 (국민임대 · 행복주택 · 민영주택 …)
  SpecialSupply {name}                   특별공급 7종
  Requirement {code, name}               요건 종류 (무주택 · 소득 · 자산 … · 대상 계층 · 청약통장)
  Criterion {key, text, basis}           자격 기준 문장 (예: 도시근로자 월평균소득 70% 이하)
  Document {name}                        서류
  Region {code, name} · Sigungu {key, name}
  Listing {key, source, external_id, title, supply_type, receipt_start, receipt_end, cutoff_min, cutoff_avg, has_notice}

관계
  (HousingType)-[:IN_CATEGORY]->(SupplyCategory)      (HousingType|SpecialSupply)-[:REQUIRES]->(Criterion)-[:OF_KIND]->(Requirement)
  (SpecialSupply)-[:USUALLY_NEEDS]->(Document)
  (Listing)-[:IN_CATEGORY]->(SupplyCategory)          (Listing)-[:OF_TYPE]->(HousingType)
  (Listing)-[:IN_SIGUNGU]->(Sigungu)-[:PART_OF]->(Region)   (Listing)-[:IN_REGION]->(Region)
  (Listing)-[:OFFERS {units}]->(SpecialSupply)
  (Listing)-[:STATES {sentences, count}]->(Requirement)     공고문 분류 모델이 찾은 요건 문장
  (Listing)-[:ASKS_FOR {sentence}]->(Document)               공고문 '제출 서류' 문장에서 찾은 서류

NEO4J_URI가 비어 있거나 서버에 연결할 수 없으면 get_graph_store()가 None을 돌려주고, 챗봇은 그래프 없이 예전처럼 답한다.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable

from app.core.config import settings

logger = logging.getLogger("app.graph")

BATCH = 2000

# 모든 Cypher를 한곳에 둔다 (scripts/lint_cypher.py 가 문법을 검사한다)
CYPHER: dict[str, str] = {
    "constraints": """
CREATE CONSTRAINT listing_key IF NOT EXISTS FOR (n:Listing) REQUIRE n.key IS UNIQUE;
CREATE CONSTRAINT housing_type IF NOT EXISTS FOR (n:HousingType) REQUIRE n.name IS UNIQUE;
CREATE CONSTRAINT supply_category IF NOT EXISTS FOR (n:SupplyCategory) REQUIRE n.name IS UNIQUE;
CREATE CONSTRAINT special_supply IF NOT EXISTS FOR (n:SpecialSupply) REQUIRE n.name IS UNIQUE;
CREATE CONSTRAINT requirement IF NOT EXISTS FOR (n:Requirement) REQUIRE n.code IS UNIQUE;
CREATE CONSTRAINT criterion IF NOT EXISTS FOR (n:Criterion) REQUIRE n.key IS UNIQUE;
CREATE CONSTRAINT document IF NOT EXISTS FOR (n:Document) REQUIRE n.name IS UNIQUE;
CREATE CONSTRAINT region IF NOT EXISTS FOR (n:Region) REQUIRE n.code IS UNIQUE;
CREATE CONSTRAINT sigungu IF NOT EXISTS FOR (n:Sigungu) REQUIRE n.key IS UNIQUE;
CREATE INDEX listing_receipt_end IF NOT EXISTS FOR (n:Listing) ON (n.receipt_end)
""",
    # ---- 제도 지식 ----
    "merge_categories": """
UNWIND $rows AS r
MERGE (c:SupplyCategory {name: r.name}) SET c.summary = r.summary
""",
    "merge_requirements": """
UNWIND $rows AS r
MERGE (q:Requirement {code: r.code}) SET q.name = r.name
""",
    "merge_housing_types": """
UNWIND $rows AS r
MERGE (t:HousingType {name: r.name})
SET t.summary = r.summary, t.aliases = r.aliases
WITH t, r
MATCH (c:SupplyCategory {name: r.category})
MERGE (t)-[:IN_CATEGORY]->(c)
""",
    "merge_special_supplies": """
UNWIND $rows AS r
MERGE (s:SpecialSupply {name: r.name})
""",
    "merge_type_criteria": """
UNWIND $rows AS r
MATCH (t:HousingType {name: r.owner})
MATCH (q:Requirement {code: r.code})
MERGE (k:Criterion {key: r.key})
SET k.text = r.text, k.basis = r.basis
MERGE (k)-[:OF_KIND]->(q)
MERGE (t)-[:REQUIRES]->(k)
""",
    "merge_special_criteria": """
UNWIND $rows AS r
MATCH (s:SpecialSupply {name: r.owner})
MATCH (q:Requirement {code: r.code})
MERGE (k:Criterion {key: r.key})
SET k.text = r.text, k.basis = r.basis
MERGE (k)-[:OF_KIND]->(q)
MERGE (s)-[:REQUIRES]->(k)
""",
    "merge_usual_documents": """
UNWIND $rows AS r
MATCH (s:SpecialSupply {name: r.special})
MERGE (d:Document {name: r.document})
MERGE (s)-[:USUALLY_NEEDS]->(d)
""",
    # ---- 공고 데이터 ----
    "merge_listings": """
UNWIND $rows AS r
MERGE (l:Listing {key: r.key})
SET l += r.props
WITH l, r
MATCH (c:SupplyCategory {name: r.category})
MERGE (l)-[:IN_CATEGORY]->(c)
""",
    "link_listing_types": """
UNWIND $rows AS r
MATCH (l:Listing {key: r.key})
MATCH (t:HousingType {name: r.housing_type})
MERGE (l)-[:OF_TYPE]->(t)
""",
    "link_listing_regions": """
UNWIND $rows AS r
MATCH (l:Listing {key: r.key})
MERGE (g:Region {code: r.region_code}) SET g.name = coalesce(r.region_name, g.name)
MERGE (l)-[:IN_REGION]->(g)
WITH l, g, r WHERE r.sigungu IS NOT NULL
MERGE (s:Sigungu {key: r.region_code + ':' + r.sigungu}) SET s.name = r.sigungu
MERGE (s)-[:PART_OF]->(g)
MERGE (l)-[:IN_SIGUNGU]->(s)
""",
    "link_listing_specials": """
UNWIND $rows AS r
MATCH (l:Listing {key: r.key})
MATCH (s:SpecialSupply {name: r.special})
MERGE (l)-[o:OFFERS]->(s) SET o.units = r.units
""",
    "clear_listing_notice_links": """
UNWIND $keys AS key
MATCH (l:Listing {key: key})-[x:STATES|ASKS_FOR]->()
DELETE x
""",
    "link_listing_requirements": """
UNWIND $rows AS r
MATCH (l:Listing {key: r.key})
MATCH (q:Requirement {code: r.code})
MERGE (l)-[s:STATES]->(q) SET s.sentences = r.sentences, s.count = r.count
""",
    "link_listing_documents": """
UNWIND $rows AS r
MATCH (l:Listing {key: r.key})
MERGE (d:Document {name: r.document})
MERGE (l)-[a:ASKS_FOR]->(d) SET a.sentence = r.sentence
""",
    "delete_listings": """
UNWIND $keys AS key
MATCH (l:Listing {key: key})
DETACH DELETE l
""",
    "listing_keys_closed_before": """
MATCH (l:Listing) WHERE l.receipt_end IS NOT NULL AND l.receipt_end < date($before)
RETURN l.key AS key
""",
    "counts": """
RETURN COUNT { MATCH (n) } AS nodes, COUNT { MATCH ()-[r]->() } AS relationships, COUNT { MATCH (l:Listing) } AS listings
""",
    "label_counts": """
MATCH (n) UNWIND labels(n) AS label
RETURN label, count(*) AS n ORDER BY n DESC
""",
    # ---- 조회 (챗봇 Graph 검색 모듈) ----
    "listing_context": """
MATCH (l:Listing {key: $key})
OPTIONAL MATCH (l)-[:IN_CATEGORY]->(c:SupplyCategory)
OPTIONAL MATCH (l)-[:OF_TYPE]->(t:HousingType)
OPTIONAL MATCH (l)-[:IN_SIGUNGU]->(sg:Sigungu)
OPTIONAL MATCH (l)-[:IN_REGION]->(g:Region)
RETURN l {.*} AS listing, c.name AS category, t.name AS housing_type, t.summary AS type_summary,
       sg.name AS sigungu, g.name AS region,
       COLLECT { MATCH (t)-[:REQUIRES]->(k:Criterion)-[:OF_KIND]->(q:Requirement)
                 RETURN {code: q.code, kind: q.name, text: k.text, basis: k.basis} } AS type_criteria,
       COLLECT { MATCH (l)-[o:OFFERS]->(s:SpecialSupply) RETURN {name: s.name, units: o.units} } AS specials,
       COLLECT { MATCH (l)-[st:STATES]->(q:Requirement)
                 RETURN {code: q.code, kind: q.name, sentences: st.sentences, count: st.count} } AS stated,
       COLLECT { MATCH (l)-[a:ASKS_FOR]->(d:Document) RETURN {name: d.name, sentence: a.sentence} } AS documents
""",
    "special_supply_detail": """
MATCH (s:SpecialSupply) WHERE s.name IN $names
RETURN s.name AS name,
       COLLECT { MATCH (s)-[:REQUIRES]->(k:Criterion)-[:OF_KIND]->(q:Requirement)
                 RETURN {code: q.code, kind: q.name, text: k.text, basis: k.basis} } AS criteria,
       COLLECT { MATCH (s)-[:USUALLY_NEEDS]->(d:Document) RETURN d.name } AS documents
""",
    "housing_type_detail": """
MATCH (t:HousingType)-[:IN_CATEGORY]->(c:SupplyCategory) WHERE t.name IN $names
RETURN t.name AS name, c.name AS category, t.summary AS summary,
       COLLECT { MATCH (t)-[:REQUIRES]->(k:Criterion)-[:OF_KIND]->(q:Requirement)
                 RETURN {code: q.code, kind: q.name, text: k.text, basis: k.basis} } AS criteria,
       COUNT { MATCH (l:Listing)-[:OF_TYPE]->(t) WHERE l.receipt_end >= date() } AS open_listings
""",
    "category_detail": """
MATCH (c:SupplyCategory) WHERE c.name IN $names
RETURN c.name AS name, c.summary AS summary,
       COLLECT { MATCH (t:HousingType)-[:IN_CATEGORY]->(c) RETURN t.name } AS housing_types
""",
    "similar_listings": """
MATCH (l:Listing {key: $key})-[:OF_TYPE]->(t:HousingType)<-[:OF_TYPE]-(o:Listing)
WHERE o <> l AND (EXISTS { (l)-[:IN_SIGUNGU]->(:Sigungu)<-[:IN_SIGUNGU]-(o) }
                  OR (NOT EXISTS { (l)-[:IN_SIGUNGU]->() } AND EXISTS { (l)-[:IN_REGION]->(:Region)<-[:IN_REGION]-(o) }))
RETURN o.title AS title, o.receipt_end AS receipt_end, o.cutoff_min AS cutoff_min, o.cutoff_avg AS cutoff_avg, o.key AS key
ORDER BY o.receipt_end DESC
LIMIT $limit
""",
    "open_listings_for_special": """
MATCH (l:Listing)-[:OFFERS]->(s:SpecialSupply {name: $name})
WHERE l.receipt_end >= date()
OPTIONAL MATCH (l)-[:IN_REGION]->(g:Region)
RETURN l.title AS title, g.name AS region, l.receipt_end AS receipt_end
ORDER BY l.receipt_end
LIMIT $limit
""",
}


class GraphStore:
    def __init__(self, uri: str, user: str, password: str, database: str | None = None):
        from neo4j import GraphDatabase  # 설치되어 있지 않으면 ImportError → 그래프 없이 동작

        self._driver = GraphDatabase.driver(uri, auth=(user, password), connection_timeout=5)
        self._db = database or None
        self._driver.verify_connectivity()

    def close(self) -> None:
        self._driver.close()

    def run(self, name: str, **params) -> list[dict[str, Any]]:
        records, _, _ = self._driver.execute_query(CYPHER[name], params, database_=self._db)
        return [r.data() for r in records]

    def run_batched(self, name: str, rows: list[dict], key: str = "rows") -> int:
        for i in range(0, len(rows), BATCH):
            self._driver.execute_query(CYPHER[name], {key: rows[i:i + BATCH]}, database_=self._db)
        return len(rows)

    def ensure_schema(self) -> None:
        for statement in CYPHER["constraints"].split(";"):
            if statement.strip():
                self._driver.execute_query(statement, database_=self._db)

    def counts(self) -> dict:
        row = self.run("counts")[0]
        return {**row, "labels": {r["label"]: r["n"] for r in self.run("label_counts")}}


_store: GraphStore | None = None
_failed_at = 0.0
last_error: str = ""   # 마지막 연결 실패 이유 (scripts/build_graph.py 가 안내에 쓴다)
RETRY_SECONDS = 60   # 연결에 실패하면 이 시간 동안은 다시 시도하지 않는다 (질문마다 5초씩 기다리지 않게)


def graph_enabled() -> bool:
    return bool(settings.neo4j_uri)


def get_graph_store() -> GraphStore | None:
    """Neo4j에 연결된 저장소. 설정이 없거나 연결할 수 없으면 None (→ 그래프 없이 동작)."""
    global _store, _failed_at, last_error
    if _store is not None or not graph_enabled():
        return _store
    if time.monotonic() - _failed_at < RETRY_SECONDS and _failed_at:
        return None
    try:
        _store = GraphStore(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password, settings.neo4j_database)
    except Exception as exc:  # noqa: BLE001 — 패키지 미설치, 서버 미기동, 인증 실패 등
        _failed_at = time.monotonic()
        last_error = f"{exc.__class__.__name__}: {str(exc)[:200]}"
        logger.warning("Neo4j에 연결하지 못해 그래프 검색 없이 동작합니다: %s", exc.__class__.__name__)
    return _store


def reset_graph_store() -> None:
    global _store, _failed_at
    if _store is not None:
        try:
            _store.close()
        except Exception:  # noqa: BLE001
            pass
    _store, _failed_at = None, 0.0


def chunked(items: Iterable, size: int) -> Iterable[list]:
    batch: list = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch
