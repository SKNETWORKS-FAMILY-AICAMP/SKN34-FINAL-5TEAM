"""공고문 원문(notice_documents)을 조각내고 임베딩해서 벡터 DB에 넣는다 (색인).

두 곳에서 쓴다.
  - scripts/build_vector_index.py: 사람이 명령으로 처음 만들거나 전부 다시 만들 때
  - index_new_notices(): 매일 수집이 끝난 뒤 새로 들어온 공고문만 이어서 색인한다 (data_pipeline/save_listings.py)

이미 넣은 공고는 원문과 모델 이름이 같으면 건너뛴다. 그래서 매일 돌려도 새 공고(또는 정정된 공고)만 처리한다.
"""

import hashlib
import logging
import time
from pathlib import Path

from sqlalchemy import text

from app.core.config import settings
from app.db.session import SessionLocal
from app.services.embedder import get_embedder
from app.services.notice_chunker import chunk_text
from app.services.vector_store import DEFAULT_PATH, NoticeVectorStore

logger = logging.getLogger("app.notice_indexer")


def doc_hash(model: str, body: str) -> str:
    """원문과 모델 이름으로 만든 지문. 둘 중 하나라도 바뀌면 다시 색인한다."""
    return hashlib.sha256(f"{model}\n{body}".encode("utf-8")).hexdigest()[:16]


def vector_db_path() -> Path:
    return Path(settings.vector_db_path) if settings.vector_db_path else DEFAULT_PATH


def select_documents(only: str | None = None, active_only: bool = False, limit: int | None = None) -> list[tuple]:
    """색인할 공고문 (출처, 공고번호, 원문) 목록."""
    query = "SELECT source, external_id, text FROM notice_documents WHERE status = 'ok' AND text IS NOT NULL"
    params: dict = {}
    if only:
        source, external_id = only.split(":", 1)
        query += " AND source = :source AND external_id = :external_id"
        params = {"source": source, "external_id": external_id}
    if active_only:
        # 접수 마감일이 오늘 이후인 공고(listing_features)와 짝이 맞는 원문만
        query += (" AND EXISTS (SELECT 1 FROM listing_features f WHERE f.source = notice_documents.source"
                  " AND f.external_id = notice_documents.external_id AND f.receipt_end >= CURRENT_DATE)")
    query += " ORDER BY source, external_id"
    if limit:
        query += f" LIMIT {int(limit)}"
    with SessionLocal() as db:
        return list(db.execute(text(query), params).all())


def index_documents(docs: list[tuple], store, embedder, force: bool = False) -> dict:
    """공고문 목록을 색인한다. 원문이 바뀌지 않은 공고는 건너뛴다. 공고 하나가 실패해도 나머지는 계속한다."""
    done = skipped = failed = total_chunks = 0
    started = time.time()
    for n, (source, external_id, body) in enumerate(docs, 1):
        try:
            digest = doc_hash(embedder.model_name, body)
            if not force and store.notice_hash(source, external_id) == digest:
                skipped += 1
                continue
            chunks = chunk_text(body)
            store.replace_notice(source, external_id, digest, chunks, embedder.encode_passages(chunks))
            done += 1
            total_chunks += len(chunks)
            logger.info("[%d/%d] %s:%s 조각 %d개 (누적 %.0f초)", n, len(docs), source, external_id, len(chunks), time.time() - started)
        except Exception as exc:  # noqa: BLE001 — 공고 하나 때문에 전체 색인이 멈추지 않게 한다
            failed += 1
            logger.error("색인 실패 %s:%s: %s", source, external_id, exc.__class__.__name__)
    return {"문서": len(docs), "새로 색인": done, "건너뜀(변경 없음)": skipped, "실패": failed, "새 조각": total_chunks}


def build_index(force: bool = False, limit: int | None = None, only: str | None = None, active_only: bool = False) -> dict:
    """벡터 DB를 (없으면 만들어서) 색인한다."""
    path = vector_db_path()
    path.mkdir(parents=True, exist_ok=True)
    store = NoticeVectorStore(path)
    embedder = get_embedder()
    summary = index_documents(select_documents(only, active_only, limit), store, embedder, force)
    summary |= {"벡터 DB 전체 조각": store.count(), "모델": embedder.model_name, "저장 위치": str(path)}
    logger.info("완료: %s", summary)
    return summary


def index_new_notices() -> dict | None:
    """매일 수집이 끝난 뒤 새 공고문을 색인한다 (수집 파이프라인의 한 단계).

    아래 경우에는 건너뛴다. 수집 자체는 영향을 받지 않는다.
      - RAG_EMBEDDING_MODEL이 비어 있다 (벡터 검색을 끈 설정)
      - 벡터 DB를 한 번도 만들지 않았다. 처음 색인은 모델 내려받기(약 1GB)와 1시간쯤 걸리는 계산이 필요해서,
        사람이 먼저 python -m scripts.build_vector_index 로 만든 환경에서만 이어서 한다
    """
    if not settings.rag_embedding_model:
        logger.info("[색인] RAG_EMBEDDING_MODEL이 비어 있어 공고문 색인을 건너뜁니다.")
        return None
    if not vector_db_path().exists():
        logger.info("[색인] 벡터 DB를 아직 만들지 않아 건너뜁니다. 처음 한 번은 python -m scripts.build_vector_index --active-only")
        return None
    summary = build_index(active_only=True)
    if settings.vector_prune_days > 0:   # 기본은 끔(0). 켜면 매일 색인 뒤 마감 후 N일 지난 공고의 조각을 지운다
        summary |= {"정리": prune_index(settings.vector_prune_days, apply=True)}
    return summary


def stale_notices(store, days: int) -> list[tuple[str, str]]:
    """벡터 DB에 있지만 더 이상 검색할 일이 적은 공고: 접수 마감 후 days일이 지났거나, 원문이 없어진(취소·삭제) 공고."""
    stored = store.stored_notices()
    if not stored:
        return []
    with SessionLocal() as db:
        live = {tuple(r) for r in db.execute(text(
            "SELECT d.source, d.external_id FROM notice_documents d WHERE d.status = 'ok' AND d.text IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM listing_features f WHERE f.source = d.source AND f.external_id = d.external_id"
            "                 AND f.receipt_end < CURRENT_DATE - make_interval(days => :days))"
        ), {"days": int(days)}).all()}
    return sorted(stored - live)


def prune_index(days: int, apply: bool = False) -> dict:
    """마감·취소 공고의 조각을 정리한다. apply=False면 지울 목록만 센다 (기본값: 미리 보기).

    벡터 DB는 공고문 원문(notice_documents)에서 언제든 다시 만들 수 있는 파생 데이터다. 원문은 지우지 않는다.
    """
    path = vector_db_path()
    if not path.exists():
        return {"정리 대상": 0, "삭제": 0, "메모": "벡터 DB가 없습니다."}
    store = NoticeVectorStore(path)
    targets = stale_notices(store, days)
    if apply:
        for source, external_id in targets:
            store.delete_notice(source, external_id)
    summary = {"정리 대상": len(targets), "삭제": len(targets) if apply else 0, "기준(마감 후 일수)": days,
               "남은 조각": store.count(), "예시": [f"{s}:{e}" for s, e in targets[:5]]}
    logger.info("[정리] %s", summary)
    return summary
