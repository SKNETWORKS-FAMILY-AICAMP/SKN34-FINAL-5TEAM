"""공고문 문장 분류 (딥러닝 D2-b: 공고문 자동 분석)의 문장·라벨·규칙.

공고문 PDF에서 뽑은 글(notice_documents.text)은 줄이 문장 중간에서 끊기고, ■ - ※ ① 가. 같은 머리표로 항목이 나뉜다.
split_sentences()가 이것을 문장(항목) 단위로 다시 묶고, 각 문장을 아래 10종 중 하나로 분류한다.

  homeless     무주택 요건 (무주택세대구성원, 주택 소유 판정)
  residence    거주·지역 요건 (해당지역, 거주기간, 주민등록)
  income       소득 기준 (도시근로자 월평균소득 %, 소득 산정)
  asset        자산 기준 (총자산, 부동산·자동차 가액)
  special      특별공급 (신혼부부·생애최초·다자녀·노부모·신생아·청년·기관추천)
  selection    당첨자 선정·순위·가점·추첨·예비입주자
  restriction  전매 제한·재당첨 제한·거주 의무
  money        공급 금액·계약금·중도금·잔금·임대보증금
  schedule     접수·발표·계약 일정과 신청 방법
  documents    제출 서류
  other        그 밖 (유의사항, 단지 소개 등)

정답(라벨) 만들기: 손으로 수천 문장에 라벨을 붙일 수 없어서, 학습용 라벨은 rule_label()의 키워드 규칙으로 붙인다
(약한 지도 학습, weak supervision). 시험지(eval/notice_test_set.json)는 학습에 쓰지 않은 공고문에서 뽑아 문장마다
따로 라벨을 붙였고, 규칙 자체도 그 시험지로 함께 채점한다. 모델이 규칙보다 나은지가 딥러닝을 쓰는 이유다.
"""

from __future__ import annotations

import re

from app.services.notice_chunker import clean_text

LABELS = ["homeless", "residence", "income", "asset", "special", "selection", "restriction", "money", "schedule", "documents", "other"]
LABEL_NAME = {
    "homeless": "무주택 요건", "residence": "거주·지역 요건", "income": "소득 기준", "asset": "자산 기준", "special": "특별공급",
    "selection": "당첨자 선정·순위", "restriction": "전매·재당첨 제한", "money": "공급 금액·납부", "schedule": "접수·일정",
    "documents": "제출 서류", "other": "기타",
}

MIN_LEN, MAX_LEN = 15, 260

# 새 항목이 시작되는 줄머리: ■ □ ● ○ ◎ ※ - · ① 1. 1) 가. (1) 등
_BULLET = re.compile(r"^\s*(?:[■□●○◎◆◇▶▷※\-·•]|[①-⑳]|\(?\d{1,2}[.)]|\(?[가-하][.)]|\[[^\]]{1,20}\])\s*")
_SENT_END = re.compile(r"(?<=[다음함됨요]\.)\s+|(?<=니다)\s+(?=[가-힣])|(?<=바랍니다)\s*")
_PAGE = re.compile(r"^\s*(?:-\s*\d+\s*-|〔\d{1,4}쪽〕)\s*$")   # 쪽 번호 줄 · 수집할 때 넣은 쪽 표시
_HANGUL = re.compile(r"[가-힣]")


def split_sentences(text: str) -> list[str]:
    """공고문 글 → 문장 목록. 줄바꿈으로 끊긴 문장은 다시 잇고, 머리표가 있는 줄에서 새 문장을 시작한다."""
    lines = [l.strip() for l in clean_text(text or "").split("\n")]
    blocks: list[str] = []
    for line in lines:
        if not line or _PAGE.match(line):
            continue
        if not blocks or _BULLET.match(line) or blocks[-1].endswith(("다.", "니다.", "함.", "음.", "됨.")):
            blocks.append(line)
        else:
            blocks[-1] += ("" if blocks[-1].endswith(("·", "(", "/")) else " ") + line
    out: list[str] = []
    for block in blocks:
        for piece in _SENT_END.split(block):
            piece = _BULLET.sub("", piece).strip(" -")
            if len(piece) > MAX_LEN:   # 아주 긴 항목은 쉼표·공백에서 자른다
                while len(piece) > MAX_LEN:
                    cut = max(piece.rfind(", ", 0, MAX_LEN), piece.rfind(" ", 0, MAX_LEN))
                    cut = cut if cut > MAX_LEN // 2 else MAX_LEN
                    out.append(piece[:cut].strip())
                    piece = piece[cut:].strip(" ,")
            if len(piece) >= MIN_LEN and len(_HANGUL.findall(piece)) >= 8:
                out.append(piece)
    return out


def normalize(text: str) -> str:
    """중복 판단용: 숫자·공백·문장부호를 지운 글."""
    return re.sub(r"[\s\d.,·()\[\]\-~:%/'\"“”‘’「」『』]+", "", text)


# ── 키워드 규칙 (학습 라벨용 · 비교 기준) ───────────────────────────────────
# 위에서부터 먼저 맞는 것을 고른다 (더 구체적인 것을 앞에)
RULES: list[tuple[str, re.Pattern]] = [
    ("documents", re.compile(r"구비\s*서류|제출\s*서류|서류\s*제출|증명서|등본|초본|가족관계|인감|신분증|위임장|서약서|확인서\s*(?:발급|제출)")),
    ("restriction", re.compile(r"전매|재당첨|거주\s*의무|의무\s*거주|실거주\s*의무|입주자\s*자격\s*제한|당첨\s*제한")),
    ("income", re.compile(r"월평균\s*소득|소득\s*기준|소득\s*산정|소득\s*금액|근로\s*소득|사업\s*소득|소득\s*요건|가구당\s*월평균")),
    ("asset", re.compile(r"총자산|자산\s*기준|자산\s*보유|자동차\s*가액|부동산\s*가액|자산\s*가액|자산\s*요건|자산\s*산정")),
    ("special", re.compile(r"특별\s*공급|신혼\s*부부|생애\s*최초|다자녀|노부모|신생아|기관\s*추천|청년\s*특|신혼희망")),
    ("residence", re.compile(r"해당\s*(?:주택건설\s*)?지역|기타\s*지역|거주\s*기간|계속\s*(?:하여\s*)?거주|거주\s*지역|거주하는\s*(?:자|분|사람)|지역\s*우선|지역\s*거주|(?:시|도|군|구)에\s*거주")),
    ("homeless", re.compile(r"무주택|주택\s*소유|주택을\s*소유|분양권|유주택|소형[·\s]*저가")),
    ("selection", re.compile(r"가점|추첨|당첨자\s*선정|입주자\s*선정|순위|예비\s*입주자|동[·\s]*호수|경쟁|선정\s*방법")),
    ("money", re.compile(r"분양\s*가|공급\s*금액|계약금|중도금|잔금|임대\s*보증금|보증금|임대료|납부|대출|이자")),
    ("schedule", re.compile(r"접수|신청\s*(?:일|기간|방법|일정)|당첨자\s*발표|발표\s*일|계약\s*(?:체결\s*)?(?:기간|일정|일시)|인터넷\s*청약|청약\s*홈|방문\s*신청|입주\s*(?:예정|시기|지정\s*기간)")),
]


def rule_label(sentence: str) -> str:
    for label, pattern in RULES:
        if pattern.search(sentence):
            return label
    return "other"


def rule_hits(sentence: str) -> list[str]:
    """규칙에 걸리는 라벨 전부 (여러 개면 학습 라벨이 애매한 문장)."""
    return [label for label, pattern in RULES if pattern.search(sentence)]


# 특별공급 문장의 세부 종류 (화면 태그용)
SPECIAL_KINDS = [("신혼부부", r"신혼\s*부부|신혼희망"), ("생애최초", r"생애\s*최초"), ("다자녀", r"다자녀"), ("노부모 부양", r"노부모"),
                 ("신생아", r"신생아"), ("청년", r"청년"), ("기관추천", r"기관\s*추천")]


def special_kinds(sentences: list[str]) -> list[str]:
    found = []
    for name, pat in SPECIAL_KINDS:
        if any(re.search(pat, s) for s in sentences):
            found.append(name)
    return found
