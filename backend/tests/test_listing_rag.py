from types import SimpleNamespace

import numpy as np
import pytest

from app.services import listing_rag
from app.services.embedder import EmbedderUnavailable
from app.services.listing_rag import fuse_ranks, lexical_scores, search_listing
from app.services.vector_store import VectorHit

CHUNKS = [
    "1. 신청 접수 기간은 2026.10.13부터 2026.10.15까지입니다.",
    "2. 임대보증금과 월임대료는 주택형별로 다르게 적용됩니다.",
    "3. 문의는 LH콜센터 1600-1004로 하시기 바랍니다.",
    "4. 총자산 기준은 34,500만원 이하이며 자동차 가액은 4,542만원 이하입니다.",
]


def _listing(source="lh", external_id="N1"):
    return SimpleNamespace(
        source=source, external_id=external_id, complex_name="가나다 단지", supply_type="국민임대", region_code="11",
        address="서울 어딘가", sale_price=None, receipt_start=None, receipt_end=None, announce_date=None,
        move_in_date=None, unit_count=100, exclusive_area_sqm=39.5, unit_size_sqm=None, notice_url=None,
    )


class _FakeStore:
    def __init__(self, chunks=CHUNKS, indexed=True, dense=None):
        self.chunks, self.indexed = chunks, indexed
        self.dense = dense if dense is not None else [0.1] * len(chunks)

    def has_notice(self, source, external_id):
        return self.indexed

    def notice_chunks(self, source, external_id):
        return self.chunks

    def query(self, source, external_id, vector, k):
        ranked = sorted(range(len(self.chunks)), key=lambda i: -self.dense[i])[:k]
        return [VectorHit(index=i, text=self.chunks[i], score=self.dense[i]) for i in ranked]

    def notice_vectors(self, source, external_id):
        """조각 i의 벡터를 [d/4]*4 로 두면 가짜 질문 벡터(1,1,1,1)와의 내적이 정확히 d가 된다."""
        if not self.indexed:
            return None
        return list(self.chunks), np.array([[d / 4] * 4 for d in self.dense], dtype=np.float32)


class _FakeEmbedder:
    def encode_query(self, text):
        return np.ones(4, dtype=np.float32)


@pytest.fixture(autouse=True)
def _fresh_cache():
    listing_rag.clear_cache()
    yield
    listing_rag.clear_cache()


@pytest.fixture
def notice_search(monkeypatch):
    """공고문 원문 검색이 켜진 상태(가짜 벡터 DB + 가짜 임베딩)를 만든다."""

    def setup(store, dense_accept=0.5, lexical_accept=0.2):
        monkeypatch.setattr(listing_rag, "get_store", lambda: store)
        monkeypatch.setattr(listing_rag, "get_embedder", lambda: _FakeEmbedder())
        monkeypatch.setattr(listing_rag, "DENSE_ACCEPT", dense_accept)
        monkeypatch.setattr(listing_rag, "LEXICAL_ACCEPT", lexical_accept)

    return setup


# ---- 글자 단위 TF-IDF: 한국어 조사 문제 ----

def test_lexical_matches_korean_words_with_particles():
    """단어 단위 TF-IDF는 "접수 기간이"와 "접수 기간은"을 다른 단어로 봐서 못 찾는다. 글자 단위는 찾는다."""
    scores = lexical_scores("접수 기간이 언제야?", CHUNKS)
    assert int(np.argmax(scores)) == 0


def test_fuse_ranks_prefers_chunks_ranked_high_by_both():
    a = np.array([0.9, 0.5, 0.1])
    b = np.array([0.8, 0.1, 0.5])
    assert int(np.argmax(fuse_ranks(a, b))) == 0
    assert fuse_ranks(a, b)[0] > fuse_ranks(a, b)[2]  # 양쪽에서 1등인 조각이 한쪽에서만 3등인 조각보다 높다


# ---- 공고문 원문 검색 ----

def test_notice_search_returns_top_chunks_with_dense_scores(notice_search):
    notice_search(_FakeStore(dense=[0.9, 0.2, 0.3, 0.1]))
    hits, retriever = search_listing("접수 기간이 언제야?", _listing())
    assert retriever == "notice-hybrid"
    assert hits[0].text == CHUNKS[0] and hits[0].score == pytest.approx(0.9)
    assert len(hits) == 3


def test_notice_search_rejects_when_nothing_is_close(notice_search):
    """질문과 가까운 조각이 없으면(의미·글자 모두 기준 미만) 근거 없음으로 빈 목록을 돌려준다."""
    notice_search(_FakeStore(dense=[0.1, 0.1, 0.1, 0.1]), dense_accept=0.5, lexical_accept=0.9)
    hits, retriever = search_listing("비트코인 가격이 얼마야?", _listing())
    assert hits == [] and retriever == "notice-hybrid"


def test_notice_search_accepts_on_lexical_match_alone(notice_search):
    notice_search(_FakeStore(dense=[0.1, 0.1, 0.1, 0.1]), dense_accept=0.9, lexical_accept=0.1)
    hits, _ = search_listing("접수 기간이 언제야?", _listing())
    assert hits and hits[0].text == CHUNKS[0]


def test_contact_question_uses_the_chunk_with_a_phone_number(notice_search):
    """"문의할 전화번호"는 유사도가 낮아 거절되던 질문 — 전화번호가 든 조각을 근거로 맨 앞에 둔다."""
    chunks = ["신청 접수 기간은 10월 13일부터입니다.", "기타 문의: LH 콜센터 1600-1004", "제출서류는 등본입니다."]
    notice_search(_FakeStore(chunks=chunks, dense=[0.1, 0.1, 0.1]), dense_accept=0.9, lexical_accept=0.9)
    hits, _ = search_listing("문의할 수 있는 전화번호가 뭐야?", _listing())
    assert hits and "1600-1004" in hits[0].text


def test_non_contact_question_is_still_rejected_even_if_a_phone_number_exists(notice_search):
    chunks = ["기타 문의: LH 콜센터 1600-1004", "제출서류는 등본입니다."]
    notice_search(_FakeStore(chunks=chunks, dense=[0.1, 0.1]), dense_accept=0.9, lexical_accept=0.9)
    hits, _ = search_listing("반려동물 키워도 돼?", _listing())
    assert hits == []


# ---- 대체 검색 ----

def test_falls_back_to_field_search_when_notice_not_indexed(notice_search):
    notice_search(_FakeStore(indexed=False))
    hits, retriever = search_listing("단지명이 뭐야", _listing())
    assert retriever == "tfidf"


def test_falls_back_when_vector_db_is_missing(monkeypatch):
    monkeypatch.setattr(listing_rag, "get_store", lambda: None)
    assert search_listing("단지명이 뭐야", _listing())[1] == "tfidf"


def test_falls_back_when_embedding_model_is_unavailable(monkeypatch):
    def broken():
        raise EmbedderUnavailable("모델 없음")

    monkeypatch.setattr(listing_rag, "get_store", lambda: _FakeStore())
    monkeypatch.setattr(listing_rag, "get_embedder", broken)
    assert search_listing("단지명이 뭐야", _listing())[1] == "tfidf"  # 오류 없이 대체 검색으로 간다


def test_listing_without_source_uses_field_search(monkeypatch):
    monkeypatch.setattr(listing_rag, "get_store", lambda: _FakeStore())
    listing = _listing(source=None, external_id=None)
    assert search_listing("단지명이 뭐야", listing)[1] == "tfidf"


def test_field_search_finds_the_matching_field():
    hits, _ = search_listing("공급 세대수는", _listing(source=None))
    assert hits and "공급 세대수" in hits[0].text


def test_warm_up_never_raises_even_if_the_model_is_unavailable(monkeypatch):
    """서버 시작 때 부르는 함수라, 모델을 못 올려도 예외를 밖으로 내면 안 된다."""
    from app.services import embedder

    def broken():
        raise EmbedderUnavailable("모델 없음")

    monkeypatch.setattr(embedder, "get_embedder", broken)
    embedder.warm_up()  # 예외 없이 끝나면 통과

    def crash():
        raise RuntimeError("예상 밖 오류")

    monkeypatch.setattr(embedder, "get_embedder", crash)
    embedder.warm_up()


def test_broken_vector_db_falls_back_instead_of_500(monkeypatch, caplog):
    """벡터 DB 파일이 망가져 검색이 예외를 던져도(실제로 겪은 일: 구글 드라이브 폴더) 챗이 500이 되면 안 된다."""

    class _BrokenStore(_FakeStore):
        def notice_vectors(self, *a, **k):
            raise RuntimeError("Error loading hnsw index")

    monkeypatch.setattr(listing_rag, "get_store", lambda: _BrokenStore())
    monkeypatch.setattr(listing_rag, "get_embedder", lambda: _FakeEmbedder())
    with caplog.at_level("ERROR", logger="app.rag"):
        hits, retriever = search_listing("단지명이 뭐야", _listing())
    assert retriever == "tfidf"  # 공고 필드 검색으로 대체
    assert "벡터 DB 검색 실패" in caplog.text


def test_notice_vectors_are_cached_between_questions(notice_search):
    """같은 공고에 질문이 이어지면 벡터 DB를 다시 읽지 않는다 (PC 측정: 조회 1.8초 → 캐시 0초)."""

    class _CountingStore(_FakeStore):
        calls = 0

        def notice_vectors(self, source, external_id):
            type(self).calls += 1
            return super().notice_vectors(source, external_id)

    store = _CountingStore(dense=[0.9, 0.1, 0.1, 0.1])
    notice_search(store)
    for _ in range(3):
        search_listing("접수 기간이 언제야", _listing())
    assert _CountingStore.calls == 1


def test_direct_dot_product_matches_vector_query_order(notice_search):
    """직접 내적으로 바꿔도 의미 점수 순서는 예전 query() 결과와 같다."""
    store = _FakeStore(dense=[0.2, 0.9, 0.4, 0.6])
    notice_search(store, dense_accept=0.5, lexical_accept=9.9)
    scores = listing_rag.notice_scores("아무 질문", "lh", "N1")
    old = [h.index for h in store.query("lh", "N1", None, k=4)]
    assert list(np.argsort(-scores.dense)) == old
