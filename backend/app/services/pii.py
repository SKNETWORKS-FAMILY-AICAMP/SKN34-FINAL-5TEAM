"""질문 속 개인정보를 가린다 (챗 가드레일).

질문은 외부 LLM(OpenAI)으로 보내질 수 있고 로그에도 남을 수 있어서, 주민등록번호·전화번호·이메일·카드번호처럼
식별이 가능한 값은 보내기 전에 [종류] 표시로 바꾼다. 청약 질문에는 이런 값이 필요하지 않다.

한계: 정규식으로 모양만 보므로 이름·주소·계좌번호 같은 것은 가리지 못한다 (오탐이 많아서 넣지 않았다).
"""

import re

# (종류, 정규식). 위에서부터 차례로 바꾸므로 더 구체적인 것(주민번호)을 앞에 둔다
_PATTERNS = [
    ("주민등록번호", re.compile(r"(?<!\d)\d{6}[-\s]?[1-4]\d{6}(?!\d)")),
    ("카드번호", re.compile(r"(?<!\d)\d{4}[-\s]\d{4}[-\s]\d{4}[-\s]\d{4}(?!\d)")),
    ("이메일", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")),
    ("전화번호", re.compile(r"(?<!\d)(?:01[016789]|0\d{1,2})[-.\s]?\d{3,4}[-.\s]?\d{4}(?!\d)")),
]


def mask_pii(text: str) -> tuple[str, list[str]]:
    """(가린 글, 발견한 개인정보 종류 목록)을 돌려준다. 없으면 원래 글과 빈 목록."""
    found: list[str] = []
    for kind, pattern in _PATTERNS:
        text, count = pattern.subn(f"[{kind}]", text)
        if count:
            found.append(kind)
    return text, found
