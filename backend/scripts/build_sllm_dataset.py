"""청약 답변 sLLM 학습 데이터 만들기 (근거 기반 답변 · 거절 · 지식 그래프 사실 활용).

운영 챗(answer_agent)이 LLM에 보내는 것과 똑같은 형식(llm_client.build_messages)으로 질문 + 번호 붙은 근거를 만들고,
정답 답변은 공고문 원문에서 뽑은 값으로 템플릿을 채워 만든다 (LLM으로 생성하지 않아 지어낸 답이 섞이지 않는다).

  answer      근거 안에 답이 있는 질문 → 값을 그대로 쓰고 근거 번호 [n]을 붙인 짧은 답
  hard_neg    같은 질문인데 답이 든 조각을 근거에서 뺀 경우 → "이 공고에서 확인되지 않았습니다."
  off_topic   청약과 무관하거나 공고문에 없는 질문 → 같은 거절 문장
  graph       Neo4j 지식 그래프 사실([공고 분류] · [제도 기준])로 자격 기준을 묻는 질문 → 사실을 인용하고 "공고문에서 최종 확인"

나누기 (공고문 단위, 서로 겹치지 않음)
  train  평가 세트에 쓰지 않은 공고문 (정답 값은 정규식으로 추출)
  valid  eval/rag_eval_set.json 의 공고문·질문 (정답 값을 공고문 원문과 대조해 검수한 세트)
  test   eval/rag_holdout_set.json 의 공고문·질문 (검수 세트, 거절 기준값을 정할 때도 쓰지 않은 세트)

실행: cd backend && python -m scripts.build_sllm_dataset [--out sllm/data] [--seed 42]
결과: sllm/data/{train,valid,test}.jsonl, sllm/data/summary.json, sllm/data/extractor_check.json
"""

from __future__ import annotations

import argparse
import json
import random
import re
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import text

from app.core.logging_setup import setup_logging
from app.db.session import SessionLocal
from app.services import graph_ontology as onto
from app.services import quick_answer as qa
from app.services.llm_client import NOT_FOUND, build_messages
from app.services.listing_rag import lexical_scores
from app.services.notice_chunker import chunk_text
from app.services.supply_group import supply_group

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "eval"
TOP_K = 3   # 운영 검색과 같은 근거 개수
REFUSAL = NOT_FOUND   # 운영 프롬프트가 요구하는 거절 문장 그대로


# 질문 유형 → (학습용 질문 여러 개, 값 추출 정규식, 답 템플릿). 평가 세트의 질문 문장은 학습 질문에 넣지 않는다
TYPES: dict[str, dict] = {
    "문의번호": {
        "questions": ["문의 전화번호 알려줘", "어디로 전화하면 돼?", "콜센터 번호가 뭐야?", "궁금한 거 있으면 어디에 문의해?", "상담 전화번호는?"],
        "pattern": qa.PATTERNS["문의번호"],
        "answer": qa.TEMPLATES["문의번호"],
    },
    "총자산": {
        "questions": ["총자산 한도가 얼마야?", "자산 기준 금액 알려줘", "재산이 얼마 이하여야 해?", "총자산 가액 기준은?", "자산이 얼마까지면 신청할 수 있어?"],
        "pattern": qa.PATTERNS["총자산"],
        "answer": qa.TEMPLATES["총자산"],
    },
    "자동차": {
        "questions": ["차량 가액 기준 알려줘", "자동차 가격이 얼마 이하여야 해?", "차가 있으면 얼마까지 괜찮아?", "자동차 기준 금액은?", "자동차가액 한도가 얼마야?"],
        "pattern": qa.PATTERNS["자동차"],
        "answer": qa.TEMPLATES["자동차"],
    },
    "발표일": {
        "questions": ["당첨자 발표일이 언제야?", "결과는 언제 나와?", "당첨 발표 날짜 알려줘", "언제 당첨자를 발표해?", "발표일 알려줘"],
        "pattern": qa.PATTERNS["발표일"],
        "answer": qa.TEMPLATES["발표일"],
    },
    "접수기간": {
        "questions": ["접수는 언제부터 해?", "청약 신청 기간 알려줘", "언제 신청하면 돼?", "신청 기간이 어떻게 돼?", "접수 일정 알려줘"],
        "pattern": qa.PATTERNS["접수기간"],
        "answer": qa.TEMPLATES["접수기간"],
    },
    "계약기간": {
        "questions": ["계약은 언제 해?", "계약 일정 알려줘", "계약 기간이 어떻게 돼?", "당첨되면 언제 계약해?", "계약일이 언제야?"],
        "pattern": qa.PATTERNS["계약기간"],
        "answer": qa.TEMPLATES["계약기간"],
    },
}
DOC_QUESTIONS = ["신청 서류 뭐 준비해야 해?", "제출 서류 목록 알려줘", "어떤 서류가 필요해?", "서류는 뭘 내야 해?"]
GRAPH_QUESTIONS = {
    "target": ["신청 자격이 어떻게 돼?", "누가 신청할 수 있어?", "자격 조건 알려줘"],
    "income": ["소득 기준이 어떻게 돼?", "월소득이 얼마 이하여야 해?"],
    "asset": ["자산 기준 알려줘"],
    "homeless": ["집이 있으면 신청 못 해?", "무주택이어야 해?"],
}
NEGATIVE_QUESTIONS = [
    "오늘 날씨 어때?", "점심 메뉴 추천해줘", "주식 지금 사도 돼?", "영어 공부 방법 알려줘", "축구 경기 결과 알려줘",
    "넷플릭스 드라마 추천해줘", "다이어트 식단 짜줘", "엑셀 함수 사용법 알려줘", "부산 맛집 알려줘", "환율이 얼마야?",
    "이 단지 헬스장 있어?", "층간소음 심해?", "근처에 대형마트 있어?", "조망이 좋아?", "관리비는 얼마 나와?",
    "주차는 세대당 몇 대야?", "지하철역까지 걸어서 몇 분이야?", "이 동네 치안 괜찮아?", "인테리어 업체 추천해줘", "앞으로 집값 오를까?",
]


def compact(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def answer_in(expected: str, answer: str) -> bool:
    """scripts/eval_llm_answers.answer_matches 와 같은 기준."""
    if compact(expected) in compact(answer):
        return True
    d = digits(expected)
    return len(d) >= 4 and d in digits(answer)


def clean_value(v: str) -> str:
    return re.sub(r"\s+", " ", v).strip()


def extract(kind: str, chunks: list[str]) -> tuple[str, int] | None:
    """유형별 값과 그 값이 든 첫 조각 번호."""
    pat = re.compile(TYPES[kind]["pattern"])
    for i, c in enumerate(chunks):
        m = pat.search(c.replace("\n", " "))
        if m:
            return clean_value(m.group(1)), i
    return None


def documents_answer(chunks: list[str]) -> tuple[list[str], int] | None:
    return qa.documents(chunks)


def context(question: str, chunks: list[str], gold: int | None, rng: random.Random, include_gold: bool, value: str | None = None):
    """운영 검색처럼 글자 TF-IDF 상위 조각을 근거로 쓰되, include_gold 면 답 조각을 꼭 넣고 아니면 답이 든 조각을 모두 뺀다."""
    scores = lexical_scores(question, chunks)
    order = [int(i) for i in sorted(range(len(chunks)), key=lambda i: -scores[i])]
    has_answer = (lambda i: value is not None and answer_in(value, chunks[i])) if value else (lambda i: i == gold)
    if include_gold:
        picked = [i for i in order if i != gold][: TOP_K - 1]
        picked.insert(rng.randrange(TOP_K), gold)
    else:
        picked = [i for i in order if not has_answer(i)][:TOP_K]
    return [chunks[i][:600] for i in picked], (picked.index(gold) + 1 if include_gold else None)


def example(split: str, kind: str, question: str, evidence: list[str], answer: str, meta: dict) -> dict:
    messages = build_messages(question, evidence) + [{"role": "assistant", "content": answer}]
    return {"split": split, "type": kind, "messages": messages, "meta": meta}


def graph_facts_for(supply_type: str | None) -> list[tuple[str, str]]:
    """(요건 종류, graph_search 와 같은 형식의 사실 문장). Neo4j 없이 같은 온톨로지에서 만든다."""
    t = onto.housing_type_of(supply_type)
    if t is None:
        return []
    facts = [("_type", f"[공고 분류] 이 공고는 {supply_group(supply_type)} · {t.name} 유형이에요 ({t.summary}).")]
    for code, sentence in t.criteria:
        facts.append((code, f"[제도 기준] {t.name} · {onto.REQUIREMENTS[code]}: {sentence} ({onto.BASIS})"))
    return facts


def graph_example(split, doc_key, supply_type, chunks, rng) -> dict | None:
    facts = graph_facts_for(supply_type)
    codes = [c for c, _ in facts if c in GRAPH_QUESTIONS]
    if not codes:
        return None
    code = rng.choice(codes)
    question = rng.choice(GRAPH_QUESTIONS[code])
    lines = [f for c, f in facts if c == "_type" or code == "target" or c == code]
    notice = context(question, chunks, None, rng, include_gold=False)[0][:1] if chunks else []
    evidence = notice + [f for f in lines]
    base = len(notice)
    parts = [f"{lines[0].split('] ', 1)[1].rstrip('.')} [{base + 1}]."]
    for j, f in enumerate(lines[1:], base + 2):
        body = f.split("] ", 1)[1].split(" (")[0]
        parts.append(f"{body.split(' · ', 1)[1]} [{j}].")
    parts.append("일반 기준이라 공고마다 다를 수 있으니 공고문에서 최종 확인하세요.")
    return example(split, "graph", question, evidence, " ".join(parts), {"doc": doc_key, "requirement": code})


def build(seed: int) -> tuple[dict[str, list[dict]], dict]:
    rng = random.Random(seed)
    with SessionLocal() as db:
        docs = {(r[0], r[1]): r[2] for r in db.execute(text("SELECT source, external_id, text FROM notice_documents WHERE status = 'ok' AND text IS NOT NULL"))}
        types = dict(((r[0], r[1]), r[2]) for r in db.execute(text("SELECT source, external_id, min(supply_type) FROM listings GROUP BY source, external_id")))
    sets = {name: json.loads((EVAL_DIR / f).read_text(encoding="utf-8")) for name, f in (("valid", "rag_eval_set.json"), ("test", "rag_holdout_set.json"))}
    held = {(i["source"], i["doc"]) for s in sets.values() for i in s["positives"] + s["negatives"]}
    chunks_of = {k: chunk_text(v) for k, v in docs.items()}
    out: dict[str, list[dict]] = defaultdict(list)
    check = defaultdict(lambda: [0, 0])

    # ---- train: 평가에 쓰지 않은 공고문, 정답 값은 정규식으로 ----
    for key in sorted(k for k in docs if k not in held):
        chunks = chunks_of[key]
        if len(chunks) < TOP_K + 1:
            continue
        doc_key = f"{key[0]}:{key[1]}"
        for kind, spec in TYPES.items():
            found = extract(kind, chunks)
            if not found:
                continue
            value, gold = found
            for question in rng.sample(spec["questions"], 2):
                ev, n = context(question, chunks, gold, rng, include_gold=True)
                out["train"].append(example("train", "answer", question, ev, spec["answer"].format(v=value, n=n), {"doc": doc_key, "kind": kind, "answer": value}))
            question = rng.choice(spec["questions"])
            ev, _ = context(question, chunks, gold, rng, include_gold=False, value=value)
            out["train"].append(example("train", "hard_neg", question, ev, REFUSAL, {"doc": doc_key, "kind": kind}))
        found_docs = documents_answer(chunks)
        if found_docs:
            names, gold = found_docs
            question = rng.choice(DOC_QUESTIONS)
            ev, n = context(question, chunks, gold, rng, include_gold=True)
            answer = f"공고문에 나온 제출 서류는 {', '.join(names[:6])} 등이에요 [{n}]. 자격별 서류가 다를 수 있으니 공고문의 제출서류 항목을 확인하세요."
            out["train"].append(example("train", "answer", question, ev, answer, {"doc": doc_key, "kind": "제출서류", "answer": names[0]}))
        for question in rng.sample(NEGATIVE_QUESTIONS, 2):
            ev, _ = context(question, chunks, None, rng, include_gold=False)
            out["train"].append(example("train", "off_topic", question, ev, REFUSAL, {"doc": doc_key}))
        g = graph_example("train", doc_key, types.get(key), chunks, rng)
        if g:
            out["train"].append(g)

    # ---- valid / test: 원문과 대조해 검수한 질문·정답, 답이 든 조각은 근거에 꼭 넣는다 (읽고 답하는 능력만 잰다) ----
    for split, data in sets.items():
        for item in data["positives"]:
            key = (item["source"], item["doc"])
            chunks = chunks_of.get(key)
            if not chunks:
                continue
            golds = [i for i, c in enumerate(chunks) if answer_in(item["answer"], c)]
            if not golds:
                continue
            gold = golds[0]
            ev, n = context(item["question"], chunks, gold, rng, include_gold=True)
            # 값 유형은 학습과 같은 템플릿으로 정답 문장을 채워 검증 손실(eval loss)에 쓰고, 서류·자격 유형은 생성 채점에만 쓴다
            target = TYPES[item["type"]]["answer"].format(v=item["answer"], n=n) if item["type"] in TYPES else ""
            out[split].append(example(split, "answer", item["question"], ev, target, {"doc": f"{key[0]}:{key[1]}", "kind": item["type"], "answer": item["answer"], "gold_index": n}))
            ev, _ = context(item["question"], chunks, gold, rng, include_gold=False, value=item["answer"])
            out[split].append(example(split, "hard_neg", item["question"], ev, REFUSAL, {"doc": f"{key[0]}:{key[1]}", "kind": item["type"]}))
            # 추출기 점검: 원문과 대조해 검수한 정답 값과 정규식 추출 값이 같은가 (값 유형만)
            if item["type"] in TYPES:
                got = extract(item["type"], chunks)
                check[item["type"]][1] += 1
                check[item["type"]][0] += bool(got and answer_in(item["answer"], got[0]))
        for item in data["negatives"]:
            key = (item["source"], item["doc"])
            if key not in chunks_of:
                continue
            ev, _ = context(item["question"], chunks_of[key], None, rng, include_gold=False)
            out[split].append(example(split, "off_topic", item["question"], ev, REFUSAL, {"doc": f"{key[0]}:{key[1]}", "kind": item["type"]}))
        for key in sorted({(i["source"], i["doc"]) for i in data["positives"]}):
            g = graph_example(split, f"{key[0]}:{key[1]}", types.get(key), chunks_of.get(key, []), rng)
            if g:
                out[split].append(g)
    rng.shuffle(out["train"])
    extractor = {k: {"맞음": a, "전체": b, "일치율(%)": round(100 * a / b, 1)} for k, (a, b) in sorted(check.items())}
    return out, extractor


if __name__ == "__main__":
    setup_logging("INFO")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", type=Path, default=ROOT / "sllm" / "data")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    data, extractor = build(args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    for split, rows in data.items():
        with open(args.out / f"{split}.jsonl", "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    summary = {split: {"전체": len(rows), "유형": dict(Counter(r["type"] for r in rows)),
                       "공고문": len({r["meta"]["doc"] for r in rows})} for split, rows in data.items()}
    (args.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out / "extractor_check.json").write_text(json.dumps(extractor, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"데이터": summary, "추출기 점검(검수 정답과 일치)": extractor}, ensure_ascii=False, indent=2))
