"""청약 제도 지식 그래프 (Neo4j) 조회.

GET /graph/status                 노드 · 관계 수 (그래프가 켜져 있는지 확인)
GET /graph/listings/{listing_id}  공고 1건의 그래프 이웃: 유형 · 자격 기준 · 특별공급 · 공고문 요건 · 서류 · 같은 지역 공고
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.models.listing import Listing
from app.services.graph_store import CYPHER, get_graph_store

router = APIRouter(prefix="/graph", tags=["graph"])


def _store():
    store = get_graph_store()
    if store is None:
        raise HTTPException(status_code=503, detail="그래프 DB(Neo4j)에 연결할 수 없습니다.")
    return store


def _plain(value):
    """neo4j 날짜 등을 JSON으로 보낼 수 있게 바꾼다."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value.iso_format() if hasattr(value, "iso_format") else value


@router.get("/status")
def graph_status():
    return _store().counts()


@router.get("/listings/{listing_id}")
def listing_graph(listing_id: int, db: Session = Depends(get_db)):
    listing = db.get(Listing, listing_id)
    if listing is None:
        raise HTTPException(status_code=404, detail="공고를 찾을 수 없습니다.")
    store = _store()
    key = f"{listing.source}:{listing.external_id}"
    rows = store.run("listing_context", key=key)
    if not rows:
        raise HTTPException(status_code=404, detail="그래프에 아직 없는 공고입니다. python -m scripts.build_graph 로 적재하세요.")
    return _plain({**rows[0], "similar": store.run("similar_listings", key=key, limit=5)})


__all__ = ["router", "CYPHER"]
