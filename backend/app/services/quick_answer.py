"""값을 묻는 공고 질문은 LLM 없이 근거 문장에서 값을 바로 뽑아 답한다 (1초 이내).

문의 전화번호 · 총자산 · 자동차 가액 · 당첨자 발표일 · 접수 기간 · 계약 기간 · 제출서류처럼 답이 공고문의 값 하나(또는 서류 목록)인
질문이 대상이다. 질문 유형을 키워드로 정하고, 그 유형의 정규식이 근거 안에서 값을 찾았을 때만 답한다.
못 찾으면 None을 돌려주고 LLM이 이어서 답한다 (지어내지 않음: 근거에 없는 값은 만들지 않는다).

sLLM 학습 데이터(scripts/build_sllm_dataset.py)도 같은 정규식으로 정답을 만든다.
"""

import re

from app.services import graph_ontology as onto

_DATE = r"(20\d{2}\s*[.\-년]\s*\d{1,2}\s*[.\-월]\s*\d{1,2})"
_MONEY = r"([\d,]{3,}\s*(?:만\s*)?원)"

# 유형 → (근거에서 값을 찾는 정규식, 답 템플릿)
PATTERNS: dict[str, str] = {
    "문의번호": r"(?:콜센터|대표\s*전화|문의|상담|분양\s*문의)[^0-9\n]{0,25}?(1[5-8]\d{2}-\d{4}|0\d{1,2}-\d{3,4}-\d{4})",
    "총자산": r"총\s*자산\s*(?:가액)?(?:\s*합산\s*기준)?[^0-9\n]{0,20}?" + _MONEY + r"\s*이하",
    "자동차": r"자동차\s*(?:가액|가격|기준)?[^0-9\n]{0,15}?" + _MONEY + r"\s*이하",
    "발표일": r"당첨자\s*발표(?:일)?[^0-9\n]{0,20}?" + _DATE,
    "접수기간": r"(?:청약\s*)?(?:신청|접수)\s*(?:기간|일정|일시|시작일)[^0-9\n]{0,20}?" + _DATE,
    "계약기간": r"계약\s*(?:기간|일시|일정|체결\s*기간)[^0-9\n]{0,20}?" + _DATE,
}
TEMPLATES: dict[str, str] = {
    "문의번호": "문의 전화번호는 {v}예요 [{n}].",
    "총자산": "총자산 기준은 {v} 이하예요 [{n}].",
    "자동차": "자동차 가액 기준은 {v} 이하예요 [{n}].",
    "발표일": "당첨자 발표일은 {v}이에요 [{n}].",
    "접수기간": "신청 접수는 {v}부터예요 [{n}].",
    "계약기간": "계약은 {v}부터 진행해요 [{n}].",
}
DOCUMENTS = "제출서류"
DOCUMENTS_TEMPLATE = "제출서류는 {v} 등이에요 [{n}]. 전체 목록과 발급 기준은 공고문의 제출서류 항목에서 확인하세요."

# 질문 → 유형. 위에서부터 먼저 맞는 것 (자동차를 총자산보다 먼저 본다: "자동차 자산"은 자동차)
_QUESTION_TYPES: list[tuple[str, str]] = [
    ("문의번호", r"전화|연락처|콜센터|문의처|어디에?\s*문의|상담\s*번호"),
    ("자동차", r"자동차|차량|차\s*가액|차\s*가격|차가\s*있"),
    ("총자산", r"총\s*자산|자산\s*(?:기준|한도|가액)|재산"),
    ("발표일", r"발표"),
    ("계약기간", r"계약"),
    ("접수기간", r"(?:접수|신청|청약)\s*(?:기간|일정|날짜|일자|시작)|언제\s*(?:부터\s*)?(?:신청|접수)"),
    (DOCUMENTS, r"서류"),
]


def question_type(question: str) -> str | None:
    for kind, pattern in _QUESTION_TYPES:
        if re.search(pattern, question):
            return kind
    return None


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def extract(kind: str, chunks: list[str]) -> tuple[str, int] | None:
    """유형의 값과 그 값이 든 첫 근거의 순번(0부터)."""
    pattern = re.compile(PATTERNS[kind])
    for i, chunk in enumerate(chunks):
        match = pattern.search(chunk.replace("\n", " "))
        if match:
            return _clean(match.group(1)), i
    return None


def documents(chunks: list[str]) -> tuple[list[str], int] | None:
    """서류 이름이 2개 이상 나오는 제출서류 문단 중 가장 많이 나오는 것."""
    best = None
    for i, chunk in enumerate(chunks):
        if not re.search(r"구비\s*서류|제출\s*서류|첨부\s*서류", chunk):
            continue
        names = onto.documents_in(chunk)
        if len(names) >= 2 and (best is None or len(names) > len(best[0])):
            best = (names, i)
    return best


def try_answer(question: str, evidence: list[str]) -> str | None:
    """값 질문이고 근거에서 값을 찾으면 근거 번호를 붙인 답. 아니면 None."""
    kind = question_type(question)
    if kind is None or not evidence:
        return None
    if kind == DOCUMENTS:
        found = documents(evidence)
        if not found:
            return None
        names, i = found
        return DOCUMENTS_TEMPLATE.format(v=", ".join(names[:5]), n=i + 1)
    found = extract(kind, evidence)
    if not found:
        return None
    value, i = found
    return TEMPLATES[kind].format(v=value, n=i + 1)
