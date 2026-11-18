"""청약 제도 지식 그래프의 고정 지식 (온톨로지).

Neo4j에 넣는 노드는 두 종류다.
  - 제도 지식(이 파일): 공급 분류 → 주택 유형 → 자격 기준, 특별공급 → 자격 기준 → 흔히 내는 서류
  - 공고 데이터(graph_builder.py): 공고 → 지역·주택 유형·특별공급·공고문에서 찾은 요건·서류 (PostgreSQL에서 매일 적재)

자격 기준 값은 이 서비스의 판정 코드와 같은 출처를 쓴다.
  supply_fit.py      임대 유형별 소득·자산 기준 (2025년 도시근로자 월평균소득 · 기준 중위소득)
  first_priority.py  분양 1순위 (주택공급에 관한 규칙 제27·28조 단순화)
  notice_sentences.py 공고문 요건 11종 · 특별공급 7종
실제 자격은 공고마다 다르므로 답변에는 "일반 기준이며 공고문을 확인"한다는 문구를 함께 붙인다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services.notice_sentences import LABEL_NAME
from app.services.supply_fit import CAR_LIMIT, TOTAL_ASSET_LIMIT, YOUTH_ASSET_LIMIT

BASIS = "2025년 기준 일반 안내 (공고마다 다를 수 있음)"

# 요건 종류: 공고문 분류 11종(other 제외) + 그래프에서만 쓰는 2종
REQUIREMENTS: dict[str, str] = {code: name for code, name in LABEL_NAME.items() if code != "other"}
REQUIREMENTS |= {"target": "신청 대상 계층", "account": "청약통장·순위"}

SUPPLY_CATEGORIES = {
    "공공분양": "LH·SH 등 공공이 짓는 분양주택 (국민주택)",
    "민간분양": "민간 건설사가 짓는 분양주택 (민영주택)",
    "공공임대": "공공이 공급하는 임대주택",
    "민간임대": "민간이 공급하는 임대주택 (공공지원민간임대 등)",
}


def _won(n: int) -> str:
    return f"{n / 100_000_000:.2f}억 원".replace(".00억", "억") if n >= 100_000_000 else f"{n // 10_000:,}만 원"


ASSET_RULE = f"총자산 {_won(TOTAL_ASSET_LIMIT)} 이하 · 자동차 {_won(CAR_LIMIT)} 이하"
NO_HOUSE = ("homeless", "무주택 세대구성원")


@dataclass
class HousingType:
    name: str
    category: str
    pattern: str  # 공고의 공급 유형 이름(supply_type)에서 이 유형을 찾는 정규식
    summary: str
    criteria: list[tuple[str, str]] = field(default_factory=list)  # (요건 종류, 기준 문장)
    aliases: tuple[str, ...] = ()


# 구체적인 것부터 (예: '행복주택(신혼희망)'은 행복주택, '신혼희망타운 국민'은 신혼희망타운)
HOUSING_TYPES: list[HousingType] = [
    HousingType("영구임대", "공공임대", r"영구임대", "기초생활수급자 등 저소득층을 위한 가장 저렴한 장기 임대",
                [("target", "생계·의료급여 수급자, 차상위계층, 국가유공자, 장애인 등"), NO_HOUSE]),
    HousingType("행복주택", "공공임대", r"행복주택", "청년·신혼부부·고령자 등을 위한 역세권·직주근접 임대",
                [("target", "청년(만 19~39세) · 신혼부부 · 고령자(만 65세 이상) · 주거급여 수급자"), NO_HOUSE,
                 ("income", "도시근로자 월평균소득 100% 이하 (1인 +20%p, 2인 +10%p)"),
                 ("asset", f"청년 총자산 {_won(YOUTH_ASSET_LIMIT)} 이하, 그 밖 {_won(TOTAL_ASSET_LIMIT)} 이하 · 자동차 {_won(CAR_LIMIT)} 이하")]),
    HousingType("통합공공임대", "공공임대", r"통합공공임대", "영구·국민·행복주택을 하나로 합친 새 공공임대",
                [NO_HOUSE, ("income", "기준 중위소득 150% 이하"), ("asset", ASSET_RULE)]),
    HousingType("국민임대", "공공임대", r"국민임대", "최장 30년 거주 가능한 공공임대",
                [NO_HOUSE, ("income", "도시근로자 월평균소득 70% 이하 (1인 +20%p, 2인 +10%p)"), ("asset", ASSET_RULE)]),
    HousingType("장기전세", "공공임대", r"장기전세", "주변 전세 시세보다 낮은 보증금으로 최장 20년 거주",
                [NO_HOUSE, ("income", "도시근로자 월평균소득 100% 이하 (큰 면적은 120~150%)"), ("asset", ASSET_RULE)]),
    HousingType("매입임대", "공공임대", r"매입임대|집주인임대", "LH·SH가 사들인 기존 주택을 시세보다 싸게 임대",
                [NO_HOUSE, ("target", "수급자·차상위 1순위, 청년·신혼부부형 공고는 해당 계층")], ("집주인임대",)),
    HousingType("전세임대", "공공임대", r"전세임대", "입주자가 고른 전셋집을 LH가 계약해 다시 빌려주는 방식",
                [NO_HOUSE, ("target", "수급자·차상위 1순위, 청년·신혼부부형 공고는 해당 계층")]),
    HousingType("공공임대(분양전환)", "공공임대", r"공공임대", "5·10년(또는 6년) 임대 뒤 분양 전환할 수 있는 임대",
                [NO_HOUSE, ("income", "도시근로자 월평균소득 100% 이하"), ("asset", ASSET_RULE)], ("5년 공공임대", "10년 공공임대")),
    HousingType("공공지원민간임대", "민간임대", r"공공지원민간임대", "민간이 짓고 공공이 지원하는 최대 10년 임대",
                [("homeless", "일반공급은 무주택 세대구성원 우선"), ("income", "일반공급은 소득 무관, 특별공급(청년·신혼 등)은 소득 120% 이하")]),
    HousingType("민간임대", "민간임대", r"민간임대 민간임대|^민간임대", "민간 사업자가 공급하는 임대 (사업자마다 자격 다름)",
                [("target", "사업자마다 자격이 달라 공고 확인")]),
    HousingType("신혼희망타운", "공공분양", r"신혼희망", "신혼부부 전용 공공분양 (수익공유형 모기지 연계)",
                [("target", "신혼부부(혼인 7년 이내) · 예비신혼부부 · 한부모 가족"), NO_HOUSE,
                 ("income", "소득·자산 기준은 공고 확인")]),
    HousingType("국민주택(공공분양)", "공공분양", r"국민|분양주택|공공분양", "공공이 짓는 전용 85㎡ 이하 분양주택",
                [("account", "청약통장 가입기간 + 납입 인정 회차 (규제지역 2년·24회)"), NO_HOUSE,
                 ("residence", "공고 시·도 거주자 해당지역 우선, 수도권은 기타지역 1순위 가능")], ("국민주택", "공공분양")),
    HousingType("민영주택(민간분양)", "민간분양", r"민영|민간사전청약", "민간 건설사가 공급하는 분양주택 (가점제·추첨제)",
                [("account", "청약통장 가입기간 + 지역·면적별 예치금 (서울·부산 85㎡ 이하 300만 원)"),
                 ("selection", "가점제(무주택기간 32 + 부양가족 35 + 통장 17 = 84점)와 추첨제"),
                 ("restriction", "규제지역은 세대주만, 과거 5년 당첨 이력 없음, 2주택 이상 제외")], ("민영주택", "민간분양")),
    HousingType("오피스텔·도시형", "민간분양", r"오피스텔|도시형|생활숙박", "청약통장 없이 신청하는 주거용 오피스텔·도시형생활주택",
                [("account", "청약통장 없이 신청 (주택 수 산정은 공고 확인)")]),
    HousingType("무순위·잔여세대", "민간분양", r"무순위|임의공급|재공급", "미계약·부적격으로 남은 세대를 다시 공급",
                [("account", "청약통장 없이 신청, 순위 없음"), ("residence", "거주 지역 조건은 공고마다 다름")], ("줍줍", "무순위")),
]


@dataclass
class SpecialSupply:
    name: str
    pattern: str
    criteria: list[tuple[str, str]]
    documents: list[str]  # 흔히 요구되는 서류 (실제 목록은 공고문 기준)


SPECIAL_SUPPLIES: list[SpecialSupply] = [
    SpecialSupply("신혼부부", r"신혼\s*부부", [("target", "혼인 7년 이내 무주택 세대구성원 (예비신혼부부·한부모 포함 공고 있음)"),
                                           ("income", "도시근로자 월평균소득 기준 (맞벌이 가산, 공고 확인)")],
                  ["혼인관계증명서", "가족관계증명서", "소득 증빙서류"]),
    SpecialSupply("생애최초", r"생애\s*최초", [("target", "세대원 모두 주택을 소유한 적이 없는 무주택 세대"),
                                           ("income", "소득 기준과 5년 이상 소득세 납부 이력 (공고 확인)")],
                  ["소득세 납부 입증서류", "가족관계증명서"]),
    SpecialSupply("다자녀", r"다자녀", [("target", "미성년 자녀 2명 이상 무주택 세대구성원")], ["가족관계증명서"]),
    SpecialSupply("노부모 부양", r"노부모", [("target", "만 65세 이상 직계존속을 3년 이상 계속 부양한 무주택 세대주")],
                  ["가족관계증명서", "주민등록표초본(부양 기간 확인)"]),
    SpecialSupply("신생아", r"신생아", [("target", "입주자모집공고일 기준 2년 이내 출생(임신·입양 포함) 자녀가 있는 무주택 세대구성원")],
                  ["가족관계증명서", "임신진단서 또는 출생 증빙"]),
    SpecialSupply("청년", r"청년", [("target", "만 19~39세 미혼 무주택자 (국민주택 청년 특별공급 등)")], ["주민등록표등본"]),
    SpecialSupply("기관추천", r"기관\s*추천", [("target", "국가유공자·장애인·중소기업 근로자 등 관련 기관의 추천을 받은 사람")],
                  ["기관 추천서"]),
]

# 공고문 '제출 서류' 문장에서 찾는 서류 이름 (공고 → 서류 관계를 만든다)
DOCUMENTS: list[tuple[str, str]] = [
    ("주민등록표등본", r"주민등록\s*표?\s*등본"),
    ("주민등록표초본", r"주민등록\s*표?\s*초본"),
    ("가족관계증명서", r"가족\s*관계\s*증명서"),
    ("혼인관계증명서", r"혼인\s*관계\s*증명서"),
    ("기본증명서", r"기본\s*증명서"),
    ("소득 증빙서류", r"소득\s*금액\s*증명|원천\s*징수\s*영수증|소득\s*증빙"),
    ("소득세 납부 입증서류", r"소득세\s*납부"),
    ("건강보험 자격득실확인서", r"자격\s*득실"),
    ("신분증", r"신분증"),
    ("인감증명서", r"인감\s*증명서|본인\s*서명\s*사실\s*확인서"),
    ("임신진단서", r"임신\s*진단서|임신\s*확인"),
    ("기관 추천서", r"추천서"),
    ("청약통장 순위확인서", r"순위\s*확인서"),
]

_DOC_PATTERNS = [(name, re.compile(pat)) for name, pat in DOCUMENTS]


def housing_type_of(supply_type: str | None) -> HousingType | None:
    """공고의 공급 유형 이름 → 온톨로지의 주택 유형. 가정어린이집 같은 비주택은 None."""
    text = supply_type or ""
    if not text or "어린이집" in text:
        return None
    return next((t for t in HOUSING_TYPES if re.search(t.pattern, text)), None)


def documents_in(sentence: str) -> list[str]:
    return [name for name, pat in _DOC_PATTERNS if pat.search(sentence)]


def special_supply_of(name: str) -> SpecialSupply | None:
    """공고 데이터의 특별공급 이름(예: '노부모부양', '신혼부부') → 온톨로지 항목."""
    return next((s for s in SPECIAL_SUPPLIES if re.search(s.pattern, name or "")), None)


def concept_names() -> dict[str, tuple[str, str]]:
    """질문에서 찾을 개념 이름 → (노드 종류, 정식 이름). 긴 이름부터 맞춰 보도록 길이순으로 쓴다."""
    names: dict[str, tuple[str, str]] = {}
    for t in HOUSING_TYPES:
        for n in (t.name, *t.aliases, re.sub(r"\(.*\)", "", t.name)):
            names[n] = ("HousingType", t.name)
    for s in SPECIAL_SUPPLIES:
        names[s.name] = ("SpecialSupply", s.name)
        names[s.name.replace(" ", "")] = ("SpecialSupply", s.name)
        names[s.name.replace(" ", "") + "특공"] = ("SpecialSupply", s.name)
    for c in SUPPLY_CATEGORIES:
        names[c] = ("SupplyCategory", c)
    return names
