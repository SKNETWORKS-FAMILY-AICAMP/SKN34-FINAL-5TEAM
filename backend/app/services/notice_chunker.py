"""공고문 원문(PDF에서 뽑은 긴 글)을 검색하기 좋은 작은 조각(청크)으로 나눈다.

왜 나누나: 임베딩은 글 한 덩어리를 숫자 한 줄로 요약한다. 3만 자짜리 공고문을 통째로 요약하면 "접수 기간"
같은 세부 내용이 묻힌다. 한 조각이 한두 가지 내용만 담도록 500자 안팎으로 자른다.
조각 사이를 조금 겹치게(overlap) 해서, 문장이 경계에서 잘려도 앞뒤 조각 중 하나에는 온전히 남게 한다.
"""

import re

CHUNK_SIZE = 500  # 조각 하나의 목표 글자 수
CHUNK_OVERLAP = 100  # 다음 조각이 앞 조각 끝에서 가져오는 글자 수
MIN_USEFUL_CHARS = 20  # 한글·영문·숫자가 이보다 적은 조각(쪽 번호, 장식선 등)은 버린다

_USEFUL = re.compile(r"[0-9A-Za-z가-힣]")
_SENTENCE_END = re.compile(r"(?<=[.다요함음])\s+")


def clean_text(text: str) -> str:
    """PDF 추출 글의 잡음을 줄인다: 널 문자, 연속 공백, 과한 빈 줄."""
    text = text.replace("\x00", "").replace("\r", "")
    text = re.sub(r"[ \t 　]+", " ", text)  # 연속 공백·탭·전각 공백을 한 칸으로
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _split_long_line(line: str, size: int) -> list[str]:
    """한 줄이 size보다 길면 문장 끝, 그것도 없으면 공백 기준으로 자른다."""
    if len(line) <= size:
        return [line]
    pieces, current = [], ""
    for sentence in _SENTENCE_END.split(line):
        while len(sentence) > size:  # 문장 하나가 너무 길면 공백에서 강제로 자른다
            cut = sentence.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if current:
                pieces.append(current)
                current = ""
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > size:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        pieces.append(current)
    return pieces


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """줄 단위로 모아 size 글자 안팎의 조각을 만든다. 표의 행처럼 줄 단위 내용이 한 조각 안에 같이 남는다."""
    lines: list[str] = []
    for raw in clean_text(text).split("\n"):
        line = raw.strip()
        if line:
            lines.extend(_split_long_line(line, size))

    chunks: list[str] = []
    current: list[str] = []
    length = 0
    for line in lines:
        if current and length + len(line) + 1 > size:
            chunks.append("\n".join(current))
            # 다음 조각은 앞 조각의 마지막 줄들(합쳐서 overlap 글자 이하)로 시작한다.
            # 마지막 줄 하나가 overlap보다 길면 아무것도 가져오지 않는다 (가져오면 다음 조각이 size를 훌쩍 넘는다)
            carry: list[str] = []
            carried = 0
            for prev in reversed(current):
                if carried + len(prev) + 1 > overlap:
                    break
                carry.insert(0, prev)
                carried += len(prev) + 1
            current, length = carry, carried
        current.append(line)
        length += len(line) + 1
    if current:
        chunks.append("\n".join(current))

    return [c for c in chunks if len(_USEFUL.findall(c)) >= MIN_USEFUL_CHARS]
