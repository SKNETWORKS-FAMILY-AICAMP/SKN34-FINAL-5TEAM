"""Graph 검색 모듈: 챗봇 질문에 필요한 청약 제도 지식을 Neo4j에서 찾아 근거 문장으로 만든다.

벡터 검색(listing_rag.py)은 "공고문의 어느 문단에 답이 있나"를 찾고, 그래프 검색은 "이 공고가 어떤 제도에 속하고,
그 제도의 자격 기준·특별공급·서류는 무엇인가"처럼 관계를 따라가야 답할 수 있는 질문을 맡는다.

  공고 질문 (listing_facts)
    공고 → 주택 유형 → 자격 기준        "이 공고 소득 기준이 뭐야?" → 국민임대 · 도시근로자 월평균소득 70% 이하
    공고 → 특별공급 → 자격 · 흔한 서류   "신혼부부 특공 있어? 뭐 준비해?" → 신혼부부 12세대 · 혼인관계증명서 …
    공고 → 공고문 요건 문장 · 제출 서류   분류 모델이 찾은 문장 (벡터 검색과 겹치지 않게 요건당 1문장)
    공고 → 같은 시군구 · 같은 유형 공고   "비슷한 공고 커트라인은?" → 과거 공고 해당지역 최저 당첨가점
  용어·제도 질문 (concept_facts, 공고 없이)
    "행복주택 자격이 뭐야?" → 주택 유형 → 기준 · 공급 분류 · 지금 접수 중인 공고 수

Neo4j가 없거나 오류가 나면 빈 목록을 돌려준다 (챗봇은 벡터 검색만으로 예전처럼 답한다).
"""

from __future__ import annotations

import logging
import re

from app.services.graph_ontology import concept_names
from app.services.graph_store import get_graph_store

logger = logging.getLogger("app.graph")

MAX_FACTS = 8

# 질문이 묻는 요건 종류 (그래프 근거를 붙일지 정한다). 접수 일정·금액처럼 공고문 문단이 답인 질문에는 붙이지 않는다
_FOCUS = [
    ("income", r"소득|월급|연봉|벌이"),
    ("asset", r"자산|재산|자동차|차량|부동산"),
    ("homeless", r"무주택|집이?\s*있|주택\s*소유|유주택|집\s*가지"),
    ("residence", r"거주|해당\s*지역|지역\s*(?:조건|요건|제한)|사는\s*곳|주소지"),
    ("special", r"특별\s*공급|특공"),
    ("documents", r"서류|준비물|제출|증명서|뭘?\s*(?:챙|준비)"),
    ("account", r"통장|순위|예치금|납입"),
    ("restriction", r"전매|재당첨|거주\s*의무|되팔"),
    ("selection", r"가점|추첨|선정\s*방법"),
    ("target", r"자격|대상|조건|요건|누가|신청\s*(?:할\s*수|가능)|넣을\s*수"),
]
_FOCUS_RE = [(code, re.compile(pat)) for code, pat in _FOCUS]
_SIMILAR = re.compile(r"비슷한|다른\s*공고|주변|근처|커트라인|과거|작년|예전|당첨\s*(?:점수|가점)")
_GENERAL = {"target"}   # '자격이 뭐야'처럼 일반적으로 물으면 유형 기준 전체를 보여 준다


def question_focus(question: str) -> set[str]:
    return {code for code, pat in _FOCUS_RE if pat.search(question or "")}


def concepts_in(question: str) -> list[tuple[str, str]]:
    """질문에 나온 제도 개념 [(노드 종류, 이름)]. 긴 이름부터 찾고, 이미 찾은 글자와 겹치는 짧은 이름은 건너뛴다."""
    text = re.sub(r"\s+", "", question or "")
    found: list[tuple[int, tuple[str, str]]] = []
    used = [False] * len(text)
    for name, (label, canonical) in sorted(concept_names().items(), key=lambda kv: -len(kv[0])):
        key = re.sub(r"\s+", "", name)
        start = text.find(key)
        if start < 0 or any(used[start:start + len(key)]):
            continue
        for i in range(start, start + len(key)):
            used[i] = True
        if all(item != (label, canonical) for _, item in found):
            found.append((start, (label, canonical)))
    return [item for _, item in sorted(found)]   # 질문에 나온 순서대로


def _criteria_lines(owner: str, criteria: list[dict], focus: set[str]) -> list[str]:
    specific = focus - _GENERAL   # '소득 기준'처럼 콕 집어 물으면 그 종류만, '자격이 뭐야'면 전부
    rows = [c for c in criteria if c["code"] in specific] if specific else criteria
    return [f"[제도 기준] {owner} · {c['kind']}: {c['text']} ({c['basis']})" for c in rows]


def _fmt_date(value) -> str:
    if value is None:
        return "-"
    return value.iso_format() if hasattr(value, "iso_format") else str(value)


def listing_facts(question: str, listing) -> list[str]:
    """공고 질문에 붙일 그래프 근거. 질문이 자격·특별공급·서류·비슷한 공고를 묻지 않으면 빈 목록."""
    focus = question_focus(question)
    similar = bool(_SIMILAR.search(question or ""))
    concepts = concepts_in(question)
    if not focus and not similar and not concepts:
        return []
    source, external_id = getattr(listing, "source", None), getattr(listing, "external_id", None)
    store = get_graph_store()
    if store is None or not source or not external_id:
        return []
    key = f"{source}:{external_id}"
    try:
        rows = store.run("listing_context", key=key)
        if not rows:
            return []
        ctx = rows[0]
        facts: list[str] = []
        if ctx["housing_type"]:
            facts.append(f"[공고 분류] 이 공고는 {ctx['category']} · {ctx['housing_type']} 유형이에요 ({ctx['type_summary']}).")
        if focus:
            facts += _criteria_lines(ctx["housing_type"] or "이 유형", ctx["type_criteria"], focus)
        asked_specials = [name for label, name in concepts if label == "SpecialSupply"]
        if "special" in focus or asked_specials:
            offered = ctx["specials"]
            if offered:
                units = ", ".join(f"{s['name']} {s['units']}세대" if s.get("units") else s["name"] for s in offered)
                facts.append(f"[이 공고 특별공급] {units}")
            names = asked_specials or [s["name"] for s in offered]
            for detail in store.run("special_supply_detail", names=names):
                offered_names = {s["name"] for s in offered}
                if asked_specials and detail["name"] not in offered_names and offered:
                    facts.append(f"[이 공고 특별공급] {detail['name']} 특별공급은 이 공고 데이터에서 확인되지 않아요.")
                facts += _criteria_lines(f"{detail['name']} 특별공급", detail["criteria"], focus - {"special", "documents"})
                if "documents" in focus and detail["documents"]:
                    facts.append(f"[흔한 서류] {detail['name']} 특별공급: {', '.join(detail['documents'])} (실제 목록은 공고문 기준)")
        if "documents" in focus and ctx["documents"]:
            facts.append(f"[이 공고 제출 서류] {', '.join(d['name'] for d in ctx['documents'])}")
        stated = {s["code"]: s for s in ctx["stated"]}
        for code in focus:
            if code in stated and stated[code]["sentences"]:
                facts.append(f"[공고문 {stated[code]['kind']}] {stated[code]['sentences'][0]}")
        if similar:
            for o in store.run("similar_listings", key=key, limit=3):
                cut = f", 해당지역 최저 당첨가점 {o['cutoff_min']:g}점" if o.get("cutoff_min") is not None else ""
                facts.append(f"[같은 지역·유형 공고] {o['title']} (접수 마감 {_fmt_date(o['receipt_end'])}{cut})")
        return _dedupe(facts)[:MAX_FACTS]
    except Exception as exc:  # noqa: BLE001 — 그래프 오류로 답변이 막히지 않게
        logger.warning("그래프 검색 실패 (%s): %s", key, exc.__class__.__name__)
        return []


def concept_facts(question: str) -> list[str]:
    """공고 없이 묻는 제도·용어 질문에 붙일 그래프 근거."""
    concepts = concepts_in(question)
    if not concepts:
        return []
    store = get_graph_store()
    if store is None:
        return []
    focus = question_focus(question)
    by_label: dict[str, list[str]] = {}
    for label, name in concepts:
        by_label.setdefault(label, []).append(name)

    def run(query: str, **params) -> list:
        """조회 하나가 실패해도 나머지 근거는 살린다 (예전에는 하나만 실패해도 근거가 0개가 됐다)."""
        try:
            return store.run(query, **params)
        except Exception as exc:  # noqa: BLE001
            logger.warning("그래프 개념 검색 실패 (%s): %s", query, exc.__class__.__name__)
            return []

    facts: list[str] = []
    for t in run("housing_type_detail", names=by_label.get("HousingType", [])):
        facts.append(f"[제도] {t['name']}: {t['category']} · {t['summary']} (지금 접수 중인 공고 {t['open_listings']}건)")
        facts += _criteria_lines(t["name"], t["criteria"], focus)
    for s in run("special_supply_detail", names=by_label.get("SpecialSupply", [])):
        facts += _criteria_lines(f"{s['name']} 특별공급", s["criteria"], focus - {"special", "documents"})
        if s["documents"]:
            facts.append(f"[흔한 서류] {s['name']} 특별공급: {', '.join(s['documents'])} (실제 목록은 공고문 기준)")
        open_now = run("open_listings_for_special", name=s["name"], limit=3)
        if open_now:
            facts.append(f"[접수 중 공고] {s['name']} 특별공급: " + ", ".join(f"{o['title']}({o['region'] or '-'})" for o in open_now))
    for c in run("category_detail", names=by_label.get("SupplyCategory", [])):
        facts.append(f"[제도] {c['name']}: {c['summary']} — 주택 유형 {', '.join(c['housing_types'])}")
    return _dedupe(facts)[:MAX_FACTS]


def _dedupe(lines: list[str]) -> list[str]:
    seen, out = set(), []
    for line in lines:
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out

