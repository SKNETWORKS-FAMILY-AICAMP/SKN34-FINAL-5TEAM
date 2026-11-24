"""LLM 답변 평가. 운영 챗과 같은 검색(listing_rag)으로 근거를 찾고 LLM에 답을 받아 채점한다.

  정답 있는 질문: 정답 값(날짜·금액·전화번호 등)이 답에 들어 있는가 (정답률)
  답 없는 질문:   지어내지 않고 "확인되지 않았습니다"라고 하는가, 또는 검색 단계에서 이미 거절했는가 (지어내지 않은 비율)
  근거 번호:      근거를 받은 답에 [1] 같은 번호를 적었는가
  응답 시간:      답을 만든 질문의 평균 초 (단계별 평균도 함께)

답은 운영 챗과 같은 순서(answer_router)로 만든다: 값 질문 바로 추출 → LLM_FAST_MODEL(sLLM) → 거절하면 LLM_MODEL.
--no-quick 과 --fast-model "" 로 단계를 빼면 LLM 하나만 채점한다 (예전 방식).

질문 세트는 검색 평가와 같은 eval/rag_eval_set.json 을 쓴다. CPU 모델은 한 질문에 수십 초가 걸려서
--limit 로 정답 있는 질문과 답 없는 질문을 각각 N개씩 고르게 뽑아 돌린다.

실행: cd backend && python -m scripts.eval_llm_answers [--model exaone3.5:7.8b] [--fast-model cheongyak-sllm] [--no-quick]
      [--limit 10] [--set ...] [--out ...]
"""

import argparse
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

from app.core.config import settings
from app.core.logging_setup import setup_logging
from app.services import answer_router, listing_rag, llm_client

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
EVAL_SET = EVAL_DIR / "rag_eval_set.json"
CITATION = re.compile(r"\[\d+\]")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


_MONEY = re.compile(r"(?:(\d[\d,]*)\s*억\s*)?(?:(\d[\d,]*)\s*만\s*)?(\d[\d,]*)?\s*원")


def money_values(text: str) -> set[int]:
    """글 안의 금액을 원 단위 정수로 ("4,542만원" → 45,420,000, "3억 6,200만원" → 362,000,000)."""
    values = set()
    for eok, man, won in _MONEY.findall(text):
        num = lambda s: int(s.replace(",", "")) if s else 0  # noqa: E731
        value = num(eok) * 100_000_000 + num(man) * 10_000 + num(won)
        if value:
            values.add(value)
    return values


_DATE = re.compile(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})")


def date_values(text: str) -> set[tuple[int, int, int]]:
    """글 안의 날짜를 (년, 월, 일)로 ("2026.08.18" = "2026년 8월 18일" = "2026. 8. 18")."""
    return {(int(y), int(m), int(d)) for y, m, d in _DATE.findall(text)}


def answer_matches(expected: str, answer: str) -> bool:
    """정답 값이 답에 들어 있는가. 띄어쓰기를 무시하고, 숫자가 4자리 이상이면 숫자만 비교한다
    ("2026.10.13"과 "2026년 10월 13일"을 같게 본다. 날짜는 앞자리 0이 없어도 같게 본다). 금액은 원 단위로 바꿔 비교한다 ("4,542만원" = "45,420,000원")."""
    if _compact(expected) in _compact(answer):
        return True
    expected_money = money_values(expected)
    if expected_money and expected_money & money_values(answer):
        return True
    expected_dates = date_values(expected)
    if expected_dates and expected_dates & date_values(answer):
        return True
    digits = _digits(expected)
    return len(digits) >= 4 and digits in _digits(answer)


def is_refusal(answer: str) -> bool:
    return llm_client.is_refusal(answer)


def spread(items: list, n: int | None) -> list:
    """앞에서부터 자르면 한 공고에 몰리므로 세트 전체에서 고르게 n개를 뽑는다."""
    if not n or n >= len(items):
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def _ask(item: dict) -> dict:
    listing = SimpleNamespace(source=item["source"], external_id=item["doc"])
    found = listing_rag._search_notice(item["question"], listing)
    if found is None:
        return {"status": "색인 안 됨"}
    passages, _ = found
    if not passages:
        return {"status": "검색에서 거절", "answer": "", "seconds": 0.0}
    evidence = [p.text for p in passages]
    started = time.time()
    routed = answer_router.answer(item["question"], evidence)
    answer = routed.answer or ""
    return {"status": "LLM 답변" if answer else "LLM 실패", "answer": answer, "route": routed.route,
            "seconds": round(time.time() - started, 1), "cited": bool(CITATION.search(answer))}


def evaluate(eval_set: dict, limit: int | None) -> dict:
    rows = []
    for kind in ("positives", "negatives"):
        for item in spread(eval_set[kind], limit):
            out = _ask(item)
            if out["status"] == "색인 안 됨":
                continue
            answer = out.get("answer", "")
            if kind == "positives":
                ok = bool(answer) and answer_matches(item["answer"], answer)
            else:
                ok = out["status"] == "검색에서 거절" or is_refusal(answer)
            rows.append({"구분": "정답 있음" if kind == "positives" else "답 없음", "유형": item["type"],
                         "질문": item["question"], "정답": item.get("answer"), "맞음": ok} | out)
            print(f"[{len(rows)}] {'O' if ok else 'X'} {out['status']} {out.get('route', '-')} {out.get('seconds', 0)}초 | {item['question']}", flush=True)

    pos = [r for r in rows if r["구분"] == "정답 있음"]
    neg = [r for r in rows if r["구분"] == "답 없음"]
    called = [r for r in rows if r["status"] in ("LLM 답변", "LLM 실패")]
    answered_with_evidence = [r for r in rows if r["status"] == "LLM 답변" and not is_refusal(r["answer"])]
    pct = lambda part, whole: round(len(part) / len(whole) * 100, 1) if whole else None  # noqa: E731
    return {
        "모델": settings.llm_model,
        "답변 순서": " → ".join([*(["바로 추출"] if settings.quick_answer_enabled else []),
                              *([settings.llm_fast_model] if settings.llm_fast_model else []), settings.llm_model]),
        "정답 있는 질문": len(pos), "답 없는 질문": len(neg),
        "정답률(%)": pct([r for r in pos if r["맞음"]], pos),
        "지어내지 않은 비율(%)": pct([r for r in neg if r["맞음"]], neg),
        "근거 번호를 적은 비율(%)": pct([r for r in answered_with_evidence if r["cited"]], answered_with_evidence),
        "LLM 실패": len([r for r in rows if r["status"] == "LLM 실패"]),
        "검색에서 거절": {"정답 있음": len([r for r in pos if r["status"] == "검색에서 거절"]),
                       "답 없음": len([r for r in neg if r["status"] == "검색에서 거절"])},
        "평균 응답 시간(초)": round(sum(r["seconds"] for r in called) / len(called), 1) if called else None,
        "단계별": {route: {"질문 수": len(part), "평균 시간(초)": round(sum(r["seconds"] for r in part) / len(part), 1),
                         "정답 있는 질문 정답": f"{len([r for r in part if r['구분'] == '정답 있음' and r['맞음']])}/{len([r for r in part if r['구분'] == '정답 있음'])}"}
                 for route in ("quick", "sllm", "llm") if (part := [r for r in called if r.get("route") == route])},
        "문항": rows,
    }


if __name__ == "__main__":
    setup_logging(settings.log_level)
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", help="LLM_MODEL 대신 쓸 모델 (예: llama3)")
    parser.add_argument("--fast-model", help="LLM_FAST_MODEL 대신 쓸 sLLM (\"\"로 주면 sLLM 단계를 뺀다)")
    parser.add_argument("--no-quick", action="store_true", help="값 질문 바로 추출 단계를 빼고 LLM으로만 답한다")
    parser.add_argument("--limit", type=int, help="정답 있는 질문·답 없는 질문을 각각 N개씩")
    parser.add_argument("--set", type=Path, default=EVAL_SET, help="채점할 질문 세트")
    parser.add_argument("--out", type=Path, help="결과 저장 위치 (기본: eval/llm_answer_result_<모델>.json)")
    args = parser.parse_args()

    if args.model:
        settings.llm_model = args.model
    if args.fast_model is not None:
        settings.llm_fast_model = args.fast_model
    if args.no_quick:
        settings.quick_answer_enabled = False
    if not llm_client.llm_available():
        raise SystemExit("LLM을 쓸 수 없습니다. backend/.env의 LLM_BASE_URL·LLM_MODEL(OpenAI면 OPENAI_API_KEY)을 확인하세요.")

    from app.services.notice_indexer import build_index

    eval_set = json.loads(args.set.read_text(encoding="utf-8"))
    for doc in eval_set["docs"]:
        source = next(p["source"] for p in eval_set["positives"] if p["doc"] == doc)
        build_index(only=f"{source}:{doc}")  # 이미 색인한 공고는 건너뛴다

    result = evaluate(eval_set, args.limit) | {"질문 세트": args.set.name, "limit": args.limit}
    name = "_".join([*(["quick"] if settings.quick_answer_enabled else []),
                     *([settings.llm_fast_model] if settings.llm_fast_model else []), settings.llm_model])
    safe_model = re.sub(r"[^\w.-]", "_", name)
    out_path = args.out or EVAL_DIR / f"llm_answer_result_{safe_model}.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {k: v for k, v in result.items() if k != "문항"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
