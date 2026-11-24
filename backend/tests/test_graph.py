"""청약 제도 지식 그래프 (Neo4j) — 온톨로지 · 적재 행 · Graph 검색 모듈.

Neo4j 서버 없이 시험한다. 적재는 '어떤 행을 넣는가'를, 검색은 가짜 저장소가 돌려준 결과를 '어떤 근거 문장으로 만드는가'를 본다.
Cypher 문법은 scripts/lint_cypher.py (Neo4j 공식 문법 검사기)로, 실제 동작은 docker compose 의 neo4j 서비스에서 확인한다.
"""

from datetime import date
from types import SimpleNamespace

import pytest

from app.services import graph_builder, graph_ontology as onto, graph_search
from app.services.graph_store import CYPHER


# ---- 온톨로지 ----

@pytest.mark.parametrize("supply_type, name, category", [
    ("국민임대", "국민임대", "공공임대"),
    ("행복주택(신혼희망)", "행복주택", "공공임대"),
    ("통합공공임대(신혼희망)", "통합공공임대", "공공임대"),
    ("공공분양(신혼희망)", "신혼희망타운", "공공분양"),
    ("신혼희망타운 국민", "신혼희망타운", "공공분양"),
    ("APT 국민", "국민주택(공공분양)", "공공분양"),
    ("APT 민영", "민영주택(민간분양)", "민간분양"),
    ("도시형/오피스텔/생활숙박시설/민간임대 오피스텔", "오피스텔·도시형", "민간분양"),
    ("도시형/오피스텔/생활숙박시설/민간임대 민간임대", "민간임대", "민간임대"),
    ("공공지원민간임대", "공공지원민간임대", "민간임대"),
    ("신축다세대매입임대", "매입임대", "공공임대"),
    ("6년 공공임대주택", "공공임대(분양전환)", "공공임대"),
    ("불법행위 재공급", "무순위·잔여세대", "민간분양"),
])
def test_housing_type_matches_supply_group(supply_type, name, category):
    from app.services.supply_group import supply_group

    t = onto.housing_type_of(supply_type)
    assert t.name == name and t.category == category == supply_group(supply_type)


def test_non_housing_is_not_mapped():
    assert onto.housing_type_of("가정어린이집") is None and onto.housing_type_of(None) is None


def test_special_supply_names_from_data_map_to_ontology():
    assert onto.special_supply_of("노부모부양").name == "노부모 부양"
    assert onto.special_supply_of("신혼부부").name == "신혼부부"
    assert onto.special_supply_of("기타") is None


def test_documents_found_in_notice_sentence():
    s = "주민등록표등본 및 가족관계증명서, 혼인관계증명서(상세)를 제출하여야 합니다."
    assert onto.documents_in(s) == ["주민등록표등본", "가족관계증명서", "혼인관계증명서"]


def test_criteria_use_same_limits_as_eligibility_code():
    from app.services.supply_fit import TOTAL_ASSET_LIMIT

    national = next(t for t in onto.HOUSING_TYPES if t.name == "국민임대")
    texts = dict(national.criteria)
    assert "70%" in texts["income"] and f"{TOTAL_ASSET_LIMIT / 100_000_000:.2f}억" in texts["asset"]


def test_every_criterion_kind_is_a_known_requirement():
    for owner in [*onto.HOUSING_TYPES, *onto.SPECIAL_SUPPLIES]:
        for code, _ in owner.criteria:
            assert code in onto.REQUIREMENTS, (owner.name, code)


# ---- 적재 행 ----

def test_ontology_rows_link_every_owner():
    rows = graph_builder.ontology_rows()
    owners = {r["owner"] for r in rows["merge_type_criteria"]}
    assert owners == {t.name for t in onto.HOUSING_TYPES}
    assert len({r["key"] for r in rows["merge_type_criteria"] + rows["merge_special_criteria"]}) == \
        len(rows["merge_type_criteria"]) + len(rows["merge_special_criteria"])   # 기준 노드 키가 겹치지 않는다
    assert {"special": "신혼부부", "document": "혼인관계증명서"} in rows["merge_usual_documents"]


def _listing_row(**kw):
    base = dict(source="applyhome", external_id="2026000001", title="가나다 아파트", supply_type="APT 민영", region_code="100",
                region_name="서울", sigungu="강남구", receipt_start=date(2026, 11, 1), receipt_end=date(2026, 11, 3), recruit_date=None,
                unit_count=300, specials=[{"신혼부부": 10, "다자녀": 3, "기타": 5}, {"신혼부부": 2, "노부모부양": 1}])
    return base | kw


def test_listing_rows_build_nodes_links_and_special_units():
    rows = graph_builder.listing_rows([_listing_row()], {"2026000001": {"cutoff_min": 52, "cutoff_avg": 58.3}})
    node = rows["merge_listings"][0]
    assert node["key"] == "applyhome:2026000001" and node["category"] == "민간분양"
    assert node["props"]["cutoff_min"] == 52.0 and "recruit_date" not in node["props"]   # 빈 값은 넣지 않는다
    assert rows["link_listing_types"] == [{"key": "applyhome:2026000001", "housing_type": "민영주택(민간분양)"}]
    assert rows["link_listing_regions"][0]["sigungu"] == "강남구"
    units = {r["special"]: r["units"] for r in rows["link_listing_specials"]}
    assert units == {"신혼부부": 12, "다자녀": 3, "노부모 부양": 1}   # '기타'는 빠지고 주택형 물량은 합친다


def test_listing_rows_skip_non_housing_and_cutoff_only_for_applyhome():
    rows = graph_builder.listing_rows(
        [_listing_row(supply_type="가정어린이집"), _listing_row(source="lh", external_id="2026000001", supply_type="국민임대", specials=None)],
        {"2026000001": {"cutoff_min": 40, "cutoff_avg": 45}})
    assert len(rows["merge_listings"]) == 1
    assert "cutoff_min" not in rows["merge_listings"][0]["props"]


def test_notice_rows_from_classifier_result():
    def fake_analyze(body):
        return {"tags": [{"key": "income", "evidence": ["월평균소득 70% 이하인 분"], "count": 4},
                         {"key": "other", "evidence": ["x"], "count": 1}],
                "_all": {"documents": ["주민등록표등본 1통", "주민등록표등본과 가족관계증명서"]},
                "special_kinds": ["신혼부부", "청년"]}

    rows = graph_builder.notice_rows([("lh", "N1", "본문")], analyze=fake_analyze)
    assert rows["keys"] == ["lh:N1"]
    assert rows["link_listing_requirements"] == [{"key": "lh:N1", "code": "income", "sentences": ["월평균소득 70% 이하인 분"], "count": 4}]
    assert [r["document"] for r in rows["link_listing_documents"]] == ["주민등록표등본", "가족관계증명서"]   # 같은 서류는 한 번
    assert {r["special"] for r in rows["link_listing_specials"]} == {"신혼부부", "청년"}


def test_notice_rows_skip_a_broken_document():
    def boom(body):
        raise ValueError("깨진 공고문")

    assert graph_builder.notice_rows([("lh", "N1", "x")], analyze=boom)["keys"] == []


def test_all_cypher_parameters_are_named():
    """적재 쿼리가 쓰는 파라미터 이름이 builder가 만드는 행과 맞는지 (오타로 조용히 0건 적재되는 것을 막는다)."""
    import re

    rows = graph_builder.ontology_rows() | graph_builder.listing_rows([_listing_row()], {})
    for name, items in rows.items():
        if not items:
            continue
        used = set(re.findall(r"\br\.(\w+)", CYPHER[name]))
        assert used <= set(items[0]), (name, used - set(items[0]))


# ---- Graph 검색 모듈 ----

class FakeGraph:
    """쿼리 이름별로 정해 둔 결과를 돌려주는 가짜 Neo4j 저장소."""

    def __init__(self, results):
        self.results, self.calls = results, []

    def run(self, name, **params):
        self.calls.append((name, params))
        value = self.results.get(name, [])
        return value(params) if callable(value) else value


CTX = {
    "listing": {"key": "lh:N1"}, "category": "공공임대", "housing_type": "국민임대", "type_summary": "최장 30년 거주 가능한 공공임대",
    "sigungu": "강남구", "region": "서울",
    "type_criteria": [{"code": "homeless", "kind": "무주택 요건", "text": "무주택 세대구성원", "basis": "2025"},
                      {"code": "income", "kind": "소득 기준", "text": "도시근로자 월평균소득 70% 이하", "basis": "2025"},
                      {"code": "asset", "kind": "자산 기준", "text": "총자산 3.45억 원 이하", "basis": "2025"}],
    "specials": [{"name": "신혼부부", "units": 12}],
    "stated": [{"code": "income", "kind": "소득 기준", "sentences": ["가구당 월평균소득 70% 이하인 분"], "count": 3}],
    "documents": [{"name": "주민등록표등본", "sentence": "…"}],
}
SPECIAL = [{"name": "신혼부부", "criteria": [{"code": "target", "kind": "신청 대상 계층", "text": "혼인 7년 이내", "basis": "2025"}],
            "documents": ["혼인관계증명서"]}]


@pytest.fixture
def graph(monkeypatch):
    fake = FakeGraph({"listing_context": [CTX], "special_supply_detail": SPECIAL,
                      "similar_listings": [{"title": "옆 단지", "receipt_end": "2025-05-01", "cutoff_min": 48.0, "cutoff_avg": 55, "key": "x"}]})
    monkeypatch.setattr(graph_search, "get_graph_store", lambda: fake)
    return fake


LISTING = SimpleNamespace(source="lh", external_id="N1")


def test_question_focus_and_concepts():
    assert graph_search.question_focus("소득 기준이랑 서류 뭐 내?") == {"income", "documents"}
    assert graph_search.concepts_in("행복주택 신혼부부 특공 자격") == [("HousingType", "행복주택"), ("SpecialSupply", "신혼부부")]
    assert graph_search.concepts_in("통합공공임대가 뭐야") == [("HousingType", "통합공공임대")]   # '공공임대'로 잘못 잡지 않는다


def test_schedule_question_gets_no_graph_facts(graph):
    assert graph_search.listing_facts("접수 기간이 언제야?", LISTING) == []
    assert graph.calls == []   # 그래프를 부르지도 않는다


def test_specific_criterion_question_returns_only_that_kind(graph):
    facts = graph_search.listing_facts("소득 기준이 어떻게 돼?", LISTING)
    assert facts[0].startswith("[공고 분류] 이 공고는 공공임대 · 국민임대")
    assert any("70% 이하" in f and "[제도 기준]" in f for f in facts)
    assert not any("자산" in f for f in facts)
    assert "[공고문 소득 기준] 가구당 월평균소득 70% 이하인 분" in facts


def test_general_eligibility_question_returns_all_type_criteria(graph):
    facts = graph_search.listing_facts("신청 자격이 뭐야?", LISTING)
    assert sum(f.startswith("[제도 기준] 국민임대") for f in facts) == 3


def test_special_supply_question_follows_listing_to_special_and_documents(graph):
    facts = graph_search.listing_facts("신혼부부 특공 서류 뭐 준비해?", LISTING)
    assert "[이 공고 특별공급] 신혼부부 12세대" in facts
    assert any("혼인 7년 이내" in f for f in facts)
    assert any(f.startswith("[흔한 서류] 신혼부부") for f in facts)
    assert "[이 공고 제출 서류] 주민등록표등본" in facts


def test_similar_listing_question_returns_past_cutoffs(graph):
    facts = graph_search.listing_facts("비슷한 공고 커트라인은 몇 점이었어?", LISTING)
    assert any("옆 단지" in f and "48점" in f for f in facts)


def test_graph_errors_never_break_the_answer(monkeypatch):
    class Broken:
        def run(self, *a, **k):
            raise RuntimeError("Neo4j 꺼짐")

    monkeypatch.setattr(graph_search, "get_graph_store", lambda: Broken())
    assert graph_search.listing_facts("소득 기준?", LISTING) == []
    assert graph_search.concept_facts("행복주택 자격") == []


def test_no_neo4j_means_no_facts(monkeypatch):
    monkeypatch.setattr(graph_search, "get_graph_store", lambda: None)
    assert graph_search.listing_facts("소득 기준?", LISTING) == [] and graph_search.concept_facts("행복주택") == []


def test_concept_question_without_listing(monkeypatch):
    fake = FakeGraph({
        "housing_type_detail": [{"name": "행복주택", "category": "공공임대", "summary": "청년·신혼부부 임대", "open_listings": 4,
                                 "criteria": [{"code": "target", "kind": "신청 대상 계층", "text": "청년(만 19~39세)", "basis": "2025"},
                                              {"code": "income", "kind": "소득 기준", "text": "100% 이하", "basis": "2025"}]}],
    })
    monkeypatch.setattr(graph_search, "get_graph_store", lambda: fake)
    facts = graph_search.concept_facts("행복주택 소득 기준이 뭐야?")
    assert facts[0].startswith("[제도] 행복주택: 공공임대") and "접수 중인 공고 4건" in facts[0]
    assert any("100% 이하" in f for f in facts) and not any("청년(만" in f for f in facts)
    assert fake.calls[0] == ("housing_type_detail", {"names": ["행복주택"]})
