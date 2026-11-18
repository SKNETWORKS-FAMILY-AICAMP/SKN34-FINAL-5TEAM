"""PostgreSQL → Neo4j 적재 (청약 제도 지식 그래프).

  1) 제도 지식 (graph_ontology.py): 공급 분류 · 주택 유형 · 특별공급 · 요건 · 자격 기준 · 서류
  2) 공고 (listing_features, 공고 단위로 묶음): 지역 · 시군구 · 주택 유형 · 특별공급 물량 · 커트라인(당첨가점)
  3) 공고문 (notice_documents): 공고문 분류 모델(notice_classifier)이 찾은 요건 문장 · 제출 서류

모든 쓰기는 MERGE라 여러 번 실행해도 중복이 생기지 않는다. 공고문 관계(STATES · ASKS_FOR)는 공고마다 지우고 다시 넣어서
정정 공고가 옛 문장을 남기지 않는다.

  전체 적재   python -m scripts.build_graph
  매일 갱신   sync_graph()  (수집 파이프라인 마지막 단계, 최근 공고만)
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import text

from app.core.config import settings
from app.db.session import SessionLocal
from app.services import graph_ontology as onto
from app.services.graph_store import GraphStore, get_graph_store
from app.services.supply_group import supply_group

logger = logging.getLogger("app.graph")

# 공고 단위로 한 줄 (주택형마다 여러 줄인 listing_features를 묶는다)
_LISTINGS_SQL = """
SELECT source, external_id,
       min(complex_name) AS title, min(supply_type) AS supply_type, min(region_code) AS region_code,
       min(region_name) AS region_name, min(sigungu) AS sigungu,
       min(receipt_start) AS receipt_start, max(receipt_end) AS receipt_end, min(recruit_date) AS recruit_date,
       sum(unit_count) AS unit_count,
       json_agg(special_supply_detail) FILTER (WHERE special_supply_detail IS NOT NULL) AS specials
FROM listing_features
WHERE (:since IS NULL OR coalesce(receipt_end, recruit_date) >= :since)
GROUP BY source, external_id
"""

_CUTOFF_SQL = """
SELECT external_id, min(cutoff_score) AS cutoff_min, round(avg(cutoff_score), 1) AS cutoff_avg
FROM historical_results
WHERE result_type = '당첨가점' AND cutoff_score IS NOT NULL AND category_label = '해당지역'
GROUP BY external_id
"""

_DOCS_SQL = """
SELECT source, external_id, text FROM notice_documents
WHERE status = 'ok' AND text IS NOT NULL
  AND (:since IS NULL OR fetched_at >= :since OR EXISTS (
       SELECT 1 FROM listing_features f WHERE f.source = notice_documents.source
       AND f.external_id = notice_documents.external_id AND f.receipt_end >= :since))
"""


def listing_key(source: str, external_id: str) -> str:
    return f"{source}:{external_id}"


# ---------------------------------------------------------------------------
# 1) 제도 지식
# ---------------------------------------------------------------------------

def ontology_rows() -> dict[str, list[dict]]:
    """온톨로지를 적재용 행으로 바꾼다 (테스트에서 Neo4j 없이 확인할 수 있게 분리)."""
    criteria_type, criteria_special, usual_docs = [], [], []
    for t in onto.HOUSING_TYPES:
        for i, (code, sentence) in enumerate(t.criteria):
            criteria_type.append({"key": f"type:{t.name}:{i}", "owner": t.name, "code": code, "text": sentence, "basis": onto.BASIS})
    for s in onto.SPECIAL_SUPPLIES:
        for i, (code, sentence) in enumerate(s.criteria):
            criteria_special.append({"key": f"special:{s.name}:{i}", "owner": s.name, "code": code, "text": sentence, "basis": onto.BASIS})
        usual_docs += [{"special": s.name, "document": d} for d in s.documents]
    return {
        "merge_categories": [{"name": n, "summary": d} for n, d in onto.SUPPLY_CATEGORIES.items()],
        "merge_requirements": [{"code": c, "name": n} for c, n in onto.REQUIREMENTS.items()],
        "merge_housing_types": [{"name": t.name, "category": t.category, "summary": t.summary, "aliases": list(t.aliases)}
                                for t in onto.HOUSING_TYPES],
        "merge_special_supplies": [{"name": s.name} for s in onto.SPECIAL_SUPPLIES],
        "merge_type_criteria": criteria_type,
        "merge_special_criteria": criteria_special,
        "merge_usual_documents": usual_docs,
    }


def load_ontology(store: GraphStore) -> dict:
    counts = {}
    for name, rows in ontology_rows().items():   # 순서가 중요하다: 분류·요건 노드가 먼저 있어야 관계를 이을 수 있다
        counts[name] = store.run_batched(name, rows)
    return counts


# ---------------------------------------------------------------------------
# 2) 공고
# ---------------------------------------------------------------------------

def _special_units(specials) -> dict[str, int]:
    """주택형별 특별공급 물량 JSON 목록 → {온톨로지 특별공급 이름: 합계}. '기타'처럼 대응이 없는 이름은 뺀다."""
    total: dict[str, int] = defaultdict(int)
    for detail in specials or []:
        if isinstance(detail, str):
            detail = json.loads(detail)
        for name, units in (detail or {}).items():
            item = onto.special_supply_of(name)
            if item is not None:
                total[item.name] += int(units or 0)
    return dict(total)


def listing_rows(rows: list[dict], cutoffs: dict[str, dict]) -> dict[str, list[dict]]:
    """공고 행 → 적재 행 (노드 · 유형 · 지역 · 특별공급)."""
    out: dict[str, list[dict]] = {"merge_listings": [], "link_listing_types": [], "link_listing_regions": [], "link_listing_specials": []}
    for r in rows:
        category = supply_group(r["supply_type"])
        if category not in onto.SUPPLY_CATEGORIES:   # 비주택(가정어린이집 등)·분류 불가는 그래프에 넣지 않는다
            continue
        key = listing_key(r["source"], r["external_id"])
        cut = cutoffs.get(r["external_id"], {}) if r["source"] == "applyhome" else {}
        props = {"source": r["source"], "external_id": r["external_id"], "title": r["title"], "supply_type": r["supply_type"],
                 "receipt_start": r["receipt_start"], "receipt_end": r["receipt_end"], "unit_count": r["unit_count"],
                 "cutoff_min": float(cut["cutoff_min"]) if cut.get("cutoff_min") is not None else None,
                 "cutoff_avg": float(cut["cutoff_avg"]) if cut.get("cutoff_avg") is not None else None}
        out["merge_listings"].append({"key": key, "category": category, "props": {k: v for k, v in props.items() if v is not None}})
        t = onto.housing_type_of(r["supply_type"])
        if t is not None:
            out["link_listing_types"].append({"key": key, "housing_type": t.name})
        if r["region_code"]:
            out["link_listing_regions"].append({"key": key, "region_code": r["region_code"], "region_name": r["region_name"], "sigungu": r["sigungu"]})
        for name, units in _special_units(r["specials"]).items():
            out["link_listing_specials"].append({"key": key, "special": name, "units": units})
    return out


# ---------------------------------------------------------------------------
# 3) 공고문 (분류 모델 결과)
# ---------------------------------------------------------------------------

def notice_rows(docs: list[tuple[str, str, str]], analyze=None) -> dict[str, list[dict]]:
    """공고문 → 요건 문장(STATES) · 서류(ASKS_FOR) · 공고문에만 나오는 특별공급(OFFERS)."""
    if analyze is None:
        from app.services.notice_classifier import analyze_text as analyze
    out: dict[str, list] = {"keys": [], "link_listing_requirements": [], "link_listing_documents": [], "link_listing_specials": []}
    for source, external_id, body in docs:
        key = listing_key(source, external_id)
        try:
            result = analyze(body)
        except Exception as exc:  # noqa: BLE001 — 공고문 하나 때문에 전체 적재가 멈추지 않게
            logger.error("공고문 분석 실패 %s: %s", key, exc.__class__.__name__)
            continue
        out["keys"].append(key)
        for tag in result.get("tags", []):
            if tag["key"] in onto.REQUIREMENTS:
                out["link_listing_requirements"].append({"key": key, "code": tag["key"], "sentences": tag["evidence"][:3], "count": tag["count"]})
        seen: set[str] = set()
        for sentence in result.get("_all", {}).get("documents", []):
            for name in onto.documents_in(sentence):
                if name not in seen:
                    seen.add(name)
                    out["link_listing_documents"].append({"key": key, "document": name, "sentence": sentence[:200]})
        for kind in result.get("special_kinds", []):
            item = onto.special_supply_of(kind)
            if item is not None:
                out["link_listing_specials"].append({"key": key, "special": item.name, "units": None})
    return out


# ---------------------------------------------------------------------------
# 적재 실행
# ---------------------------------------------------------------------------

def _fetch(since: date | None) -> tuple[list[dict], dict[str, dict], list[tuple]]:
    with SessionLocal() as db:
        rows = [dict(r._mapping) for r in db.execute(text(_LISTINGS_SQL), {"since": since})]
        cutoffs = {r.external_id: dict(r._mapping) for r in db.execute(text(_CUTOFF_SQL))}
        docs = [tuple(r) for r in db.execute(text(_DOCS_SQL), {"since": since})]
    return rows, cutoffs, docs


def build_graph(since: date | None = None, store: GraphStore | None = None) -> dict:
    """그래프를 적재한다. since가 없으면 전체, 있으면 그날 이후 접수 마감(또는 공고)된 공고만."""
    store = store or get_graph_store()
    if store is None:
        raise RuntimeError("Neo4j에 연결할 수 없습니다. docker compose up 으로 neo4j 서비스를 켜고 NEO4J_URI를 확인하세요.")
    started = time.time()
    store.ensure_schema()
    summary: dict = {"제도 지식": load_ontology(store)}
    rows, cutoffs, docs = _fetch(since)
    for name, items in listing_rows(rows, cutoffs).items():
        summary[name] = store.run_batched(name, items)
    notice = notice_rows(docs)
    store.run_batched("clear_listing_notice_links", notice["keys"], key="keys")
    for name in ("link_listing_requirements", "link_listing_documents", "link_listing_specials"):
        summary[f"공고문:{name}"] = store.run_batched(name, notice[name])
    summary |= {"공고": len(rows), "공고문": len(notice["keys"]), "걸린 시간(초)": round(time.time() - started, 1), "그래프": store.counts()}
    logger.info("[그래프] 적재 완료: %s", summary)
    return summary


def prune_graph(days: int, store: GraphStore | None = None, apply: bool = False) -> dict:
    """접수 마감 후 days일 지난 공고 노드를 지운다 (기본은 미리 보기). 제도 지식 노드는 지우지 않는다."""
    store = store or get_graph_store()
    if store is None:
        return {"정리 대상": 0, "메모": "Neo4j 연결 없음"}
    before = (date.today() - timedelta(days=days)).isoformat()
    keys = [r["key"] for r in store.run("listing_keys_closed_before", before=before)]
    if apply:
        store.run_batched("delete_listings", keys, key="keys")
    return {"정리 대상": len(keys), "삭제": len(keys) if apply else 0, "기준": f"{before} 이전 마감"}


def sync_graph() -> dict | None:
    """매일 수집 뒤: 최근 공고만 다시 적재한다. Neo4j가 꺼져 있으면 건너뛴다 (수집은 영향 없음)."""
    if not settings.neo4j_uri:
        return None
    store = get_graph_store()
    if store is None:
        logger.info("[그래프] Neo4j에 연결할 수 없어 갱신을 건너뜁니다.")
        return None
    summary = build_graph(since=date.today() - timedelta(days=settings.graph_sync_days), store=store)
    if settings.graph_prune_days > 0:
        summary["정리"] = prune_graph(settings.graph_prune_days, store, apply=True)
    return summary


def build_if_empty() -> None:
    """서버 시작 때 백그라운드에서: 그래프가 비어 있으면 한 번 전체 적재한다 (Docker만으로 바로 쓰게)."""
    try:
        store = get_graph_store()
        if store is None or store.counts()["listings"] > 0:
            return
        logger.info("[그래프] 비어 있어 처음 적재를 시작합니다 (수 분 걸릴 수 있음).")
        build_graph(store=store)
    except Exception as exc:  # noqa: BLE001 — 서버 시작을 막지 않는다
        logger.warning("[그래프] 처음 적재 실패: %s", exc)
