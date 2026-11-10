"""질문 분류 학습 문장 늘리기 (D2 딥러닝 분류기용).

손으로 쓴 문장(intent_data.py) 하나마다 말끝·높임말·띄어쓰기·앞말을 바꾼 변형을 만든다.
뜻은 그대로 두고 표현만 바꾸므로 라벨이 바뀌지 않는다. 예:
  "접수 기간이 언제야" → "혹시 접수 기간이 언제예요?", "접수기간이언제야", "그럼 접수 기간이 언제인가요"

규칙
- 같은 원문에서 나온 변형은 모두 같은 묶음(group)으로 표시한다. 검증용으로 나눌 때 묶음 단위로 나눠야
  원문이 학습과 검증 양쪽에 들어가 점수가 부풀려지는 일을 막을 수 있다 (train_intent_roberta.py).
- 시험지(eval/intent_test_set.json)와 글자만 같고 띄어쓰기·문장부호만 다른 문장도 만들지 않는다.
- 같은 시드면 항상 같은 결과가 나온다.
"""

import json
import random
import re
from pathlib import Path

from app.services.intent_data import TRAINING

TEST_SET = Path(__file__).resolve().parents[2] / "eval" / "intent_test_set.json"
TARGET_PER_LABEL = 180  # 종류별 목표 문장 수 (원문 포함). 기획서: 라벨당 150~200개

# 말끝 바꾸기: (끝말, 바꿀 수 있는 말들). 위에서부터 먼저 맞는 것 하나만 쓴다
ENDINGS: list[tuple[str, list[str]]] = [
    ("알려줘", ["알려 줘", "알려주세요", "알려줄래", "알려 주실래요", "알려줄 수 있어"]),
    ("만들어줘", ["만들어 줘", "만들어주세요", "만들어줄래", "만들어 줄 수 있어"]),
    ("정리해줘", ["정리해 줘", "정리해주세요", "정리해줄래", "정리 부탁해"]),
    ("보여줘", ["보여 줘", "보여주세요", "보여줄래", "보여줄 수 있어"]),
    ("분석해줘", ["분석해 줘", "분석해주세요", "분석해줄래", "분석 부탁해"]),
    ("계산해줘", ["계산해 줘", "계산해주세요", "계산해줄래", "계산 부탁해"]),
    ("추천해줘", ["추천해 줘", "추천해주세요", "추천해줄래", "추천 부탁해"]),
    ("비교해줘", ["비교해 줘", "비교해주세요", "비교해줄래"]),
    ("해줘", ["해 줘", "해주세요", "해줄래", "해 주실래요"]),
    ("줘", ["주세요", "줄래", "주실 수 있어요"]),
    ("뭐야", ["뭐예요", "뭔가요", "뭐지", "무엇인가요", "뭔지 궁금해"]),
    ("언제야", ["언제예요", "언제인가요", "언제지", "언제인지 궁금해"]),
    ("얼마야", ["얼마예요", "얼마인가요", "얼마지", "얼마인지 알려줘"]),
    ("어디야", ["어디예요", "어디인가요", "어디지"]),
    ("돼", ["되나요", "돼요", "될까요", "되는지 알려줘"]),
    ("있어", ["있나요", "있어요", "있을까", "있는지 궁금해"]),
    ("어때", ["어때요", "어떤가요", "어떻게 보여"]),
    ("야", ["예요", "인가요", "이지"]),
    ("해", ["해요", "하나요", "할까"]),
]

PREFIX = {
    "_all": ["", "", "", "혹시 ", "그럼 ", "근데 ", "궁금한데 ", "질문 있어요. "],
    "listing": ["이 공고에서 ", "공고문 보면 ", "여기 공고 "],
    "term": ["청약에서 ", "용어 질문인데 ", "처음 들어보는데 "],
    "api": ["제 조건으로 ", "나 기준으로 "],
    "market_report": ["통계로 보면 ", "데이터 기준으로 ", "요즘 "],
    "my_report": ["제 정보로 ", "로그인한 내 정보로 "],
    "other": ["청약 말고 ", "잠깐 딴 얘긴데 "],
}


def normalize(text: str) -> str:
    """겹침 검사용: 띄어쓰기·문장부호를 뺀 글자만 남긴다."""
    return re.sub(r"[\s?!.,~]", "", text)


def _endings(text: str) -> list[str]:
    for tail, options in ENDINGS:
        if text.endswith(tail):
            stem = text[: -len(tail)]
            return [stem + o for o in options]
    return []


def variants(text: str, label: str, rng: random.Random) -> list[str]:
    """문장 하나의 변형 후보를 만든다 (원문 제외, 중복 제거 전)."""
    bodies = [text] + _endings(text)
    prefixes = PREFIX["_all"] + PREFIX.get(label, [])
    out: list[str] = []
    for body in bodies:
        for prefix in prefixes:
            if prefix and prefix.strip() in body:
                continue
            cand = prefix + body
            out.append(cand)
            out.append(cand + "?")
    # 띄어쓰기를 빼거나(빠르게 치는 사람), 앞부분만 띄어 쓴 변형
    out.append(text.replace(" ", ""))
    words = text.split()
    if len(words) >= 3:
        out.append(" ".join(words[:2]) + "".join(words[2:]))
    rng.shuffle(out)
    return [o for o in out if o != text]


def _test_keys() -> set[str]:
    items = json.loads(TEST_SET.read_text(encoding="utf-8"))["items"]
    return {normalize(it["q"]) for it in items}


def build_augmented(target_per_label: int = TARGET_PER_LABEL, seed: int = 42) -> list[dict]:
    """[{"text", "label", "group", "original"}] 목록. 원문을 먼저 넣고, 종류별로 목표 수까지 원문을 돌아가며 변형을 채운다."""
    rng = random.Random(seed)
    blocked = _test_keys()
    seen: set[str] = set()
    rows: list[dict] = []
    by_label: dict[str, list[tuple[int, str]]] = {}
    for gid, (text, label) in enumerate(TRAINING):
        by_label.setdefault(label, []).append((gid, text))
        key = normalize(text)
        if key in blocked or key in seen:
            continue
        seen.add(key)
        rows.append({"text": text, "label": label, "group": gid, "original": True})

    for label, sources in by_label.items():
        pools = {gid: variants(text, label, rng) for gid, text in sources}
        count = sum(1 for r in rows if r["label"] == label)
        order = [gid for gid, _ in sources]
        while count < target_per_label and any(pools.values()):
            for gid in order:
                if count >= target_per_label:
                    break
                pool = pools[gid]
                while pool:
                    cand = pool.pop()
                    key = normalize(cand)
                    if key in blocked or key in seen:
                        continue
                    seen.add(key)
                    rows.append({"text": cand, "label": label, "group": gid, "original": False})
                    count += 1
                    break
    return rows
