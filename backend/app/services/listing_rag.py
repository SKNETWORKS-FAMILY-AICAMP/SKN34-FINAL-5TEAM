"""공고 질문 검색. 열어 둔 공고 1건 안에서만 찾고, 근거가 없으면 빈 목록을 돌려준다 (답을 지어내지 않는다).

검색 순서
  1) 공고문 원문 검색: 벡터 DB에 원문 조각이 색인된 공고. 의미 검색(임베딩)과 글자 단위 TF-IDF의 순위를
     합쳐(RRF) 위로 올리고, 거절 여부는 두 점수의 기준값으로 정한다 (기준값은 평가 세트로 정했다: eval_rag.py).
  2) 공고 필드 검색: 원문이 없는 공고. 단지명·분양가·접수일 같은 필드 문장에서 단어 기반(TF-IDF)으로 찾는다.
     접수 중·예정 공고의 99%가 원문을 갖고 있어서, 이쪽은 주로 지난 공고에 쓰인다.
"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.models.listing import Listing
from app.services.embedder import EmbedderUnavailable, get_embedder
from app.services.vector_store import get_store

logger = logging.getLogger("app.rag")

TOP_K = 3

# 공고 필드 검색(대체 경로)의 거절 기준
FIELD_SIMILARITY_THRESHOLD = 0.08

# 공고문 원문 검색의 거절 기준. 의미 유사도(코사인)와 글자 TF-IDF 유사도 중 하나라도 넘으면 근거가 있다고 본다.
# 값은 평가 세트(정답 질문 98개 / 답 없는 질문 87개)로 정했다 (mpnet 기준. 문서 단위 교차검증 정확도 90.8%:
# 답 있는 질문 94% 통과, 답 없는 질문 87% 거절). 모델이나 조각 크기를 바꾸면 eval_rag.py로 다시 정해야 한다
DENSE_ACCEPT = 0.47
LEXICAL_ACCEPT = 0.08
RRF_K = 60  # 순위 합치기 상수. 클수록 순위 차이의 영향이 작아진다

# 연락처 질문: "문의할 수 있는 전화번호가 뭐야?"는 의미 · 글자 유사도가 낮아 거절되기 쉽다.
# 질문이 연락처를 묻고 공고문 조각에 전화번호가 있으면 그 조각을 근거로 쓴다
CONTACT_QUESTION = re.compile(r"전화|연락처|문의\s*(?:처|번호|할|하려|는)|콜\s*센터|상담\s*(?:센터|번호)")
PHONE_NUMBER = re.compile(r"(?<!\d)(?:1[5-9]\d{2}-\d{4}|0\d{1,2}[-)]\s?\d{3,4}-\d{4})(?!\d)")


@dataclass
class Passage:
    text: str
    score: float


# ---------------------------------------------------------------------------
# 1) 공고문 원문 검색
# ---------------------------------------------------------------------------

def lexical_scores(question: str, chunks: list[str]) -> np.ndarray:
    """글자 2~4개 묶음(n-gram) TF-IDF 유사도. "분양가가"와 "분양가"처럼 조사가 붙은 한국어도 겹쳐 잡힌다."""
    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), sublinear_tf=True)
    matrix = vectorizer.fit_transform([*chunks, question])
    return (matrix[:-1] @ matrix[-1].T).toarray().ravel()


def fuse_ranks(*score_lists: np.ndarray, k: int = RRF_K) -> np.ndarray:
    """여러 점수 목록의 순위를 합친다 (Reciprocal Rank Fusion). 점수 크기가 서로 달라도 순위만 보므로 섞기 쉽다."""
    fused = np.zeros(len(score_lists[0]))
    for scores in score_lists:
        order = np.argsort(-scores)
        ranks = np.empty(len(order))
        ranks[order] = np.arange(1, len(order) + 1)
        fused += 1.0 / (k + ranks)
    return fused


@dataclass
class NoticeScores:
    """한 공고의 모든 조각에 대한 점수. 같은 순서의 배열 3개."""

    chunks: list[str]
    dense: np.ndarray  # 질문과의 의미 유사도 (코사인)
    lexical: np.ndarray  # 질문과의 글자 TF-IDF 유사도


# 공고 조각·벡터 캐시. 같은 공고에 질문이 이어지는 경우가 많아서, 몇 분 동안은 벡터 DB를 다시 읽지 않는다.
# 매일 색인으로 공고문이 바뀌어도 길어야 CACHE_SECONDS 뒤에는 새 내용을 읽는다.
CACHE_SIZE = 32
CACHE_SECONDS = 600
_vector_cache: "OrderedDict[tuple[str, str], tuple[float, tuple[list[str], np.ndarray] | None]]" = OrderedDict()


def _cached_vectors(store, source: str, external_id: str):
    key, now = (source, external_id), time.monotonic()
    hit = _vector_cache.get(key)
    if hit is not None and now - hit[0] < CACHE_SECONDS:
        _vector_cache.move_to_end(key)
        return hit[1]
    value = store.notice_vectors(source, external_id)
    _vector_cache[key] = (now, value)
    _vector_cache.move_to_end(key)
    while len(_vector_cache) > CACHE_SIZE:
        _vector_cache.popitem(last=False)
    return value


def clear_cache() -> None:
    _vector_cache.clear()


def notice_scores(question: str, source: str | None, external_id: str | None) -> NoticeScores | None:
    """이 공고의 조각별 점수. 원문이 색인되지 않았거나 벡터 검색을 쓸 수 없으면 None (→ 대체 검색).

    운영 검색(_search_notice)과 평가(scripts/eval_rag.py)가 같은 계산을 쓰도록 따로 뺐다.
    """
    store = get_store()
    if store is None or not source or not external_id:
        return None
    try:
        stored = _cached_vectors(store, source, external_id)
        if stored is None:
            return None
        chunks, vectors = stored
        if not chunks:
            return None
        # 이 공고의 모든 조각과 질문의 의미 유사도 (벡터 길이가 1이라 내적 = 코사인). 순위를 합치려면 전체 점수가 필요하다
        dense = vectors @ get_embedder().encode_query(question)
    except EmbedderUnavailable as exc:
        logger.warning("임베딩 모델을 쓸 수 없어 공고 필드 검색으로 대체합니다: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 — 벡터 DB 파일 손상 등. 질문 하나 때문에 500을 내지 않고 대체 검색으로 간다
        logger.error("벡터 DB 검색 실패로 공고 필드 검색으로 대체합니다 (%s:%s): %s", source, external_id, exc.__class__.__name__)
        return None
    return NoticeScores(chunks=chunks, dense=dense, lexical=lexical_scores(question, chunks))


def has_evidence(scores: NoticeScores) -> bool:
    """의미 유사도와 글자 유사도 중 하나라도 기준을 넘으면 근거가 있다고 본다."""
    return bool(scores.dense.max() >= DENSE_ACCEPT or scores.lexical.max() >= LEXICAL_ACCEPT)


def _search_notice(question: str, listing: Listing) -> tuple[list[Passage], str] | None:
    """공고문 원문 검색. 원문이 색인되지 않았거나 벡터 검색을 쓸 수 없으면 None (→ 대체 검색)."""
    scores = notice_scores(question, getattr(listing, "source", None), getattr(listing, "external_id", None))
    if scores is None:
        return None
    fused = fuse_ranks(scores.dense, scores.lexical)
    contact = [i for i, chunk in enumerate(scores.chunks) if PHONE_NUMBER.search(chunk)] if CONTACT_QUESTION.search(question) else []
    if contact:   # 전화번호가 든 조각을 순위 맨 앞으로 (그 안에서는 원래 순위대로)
        fused = fused.copy()
        fused[contact] += fused.max() + 1
    elif not has_evidence(scores):
        return [], "notice-hybrid"  # 근거가 없다
    order = np.argsort(-fused)[:TOP_K]
    return [Passage(text=scores.chunks[i], score=float(scores.dense[i])) for i in order], "notice-hybrid"


# ---------------------------------------------------------------------------
# 2) 공고 필드 검색 (공고문 원문이 없는 공고)
# ---------------------------------------------------------------------------

def listing_passages(listing: Listing) -> list[str]:
    rows = [
        f"단지명 {listing.complex_name}",
        f"공급유형 {listing.supply_type}",
        f"지역코드 {listing.region_code}",
        f"주소 {listing.address or '없음'}",
        f"분양가 {listing.sale_price}",
        f"접수 시작 {listing.receipt_start}",
        f"접수 종료 {listing.receipt_end}",
        f"당첨자 발표일 {listing.announce_date}",
        f"입주 예정 {listing.move_in_date}",
        f"공급 세대수 {listing.unit_count}",
        f"전용면적 {listing.exclusive_area_sqm} 공급면적 {listing.unit_size_sqm}",
        f"공고 원문 {listing.notice_url or '없음'}",
    ]
    return [row for row in rows if row and "None" not in row]


def _search_fields(question: str, listing: Listing) -> tuple[list[Passage], str]:
    passages = listing_passages(listing)
    if not passages:
        return [], "empty"
    matrix = TfidfVectorizer().fit_transform([*passages, question])
    scores = cosine_similarity(matrix[-1], matrix[:-1]).ravel()
    ranked = sorted(zip(passages, scores, strict=True), key=lambda item: item[1], reverse=True)[:TOP_K]
    hits = [Passage(text=text, score=float(score)) for text, score in ranked if score >= FIELD_SIMILARITY_THRESHOLD]
    return hits, "tfidf"


def search_listing(question: str, listing: Listing) -> tuple[list[Passage], str]:
    """(근거 조각 목록, 검색 방식 이름). 근거가 없으면 조각 목록이 비어 있다."""
    return _search_notice(question, listing) or _search_fields(question, listing)
