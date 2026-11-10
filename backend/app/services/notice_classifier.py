"""공고문 자동 분석 (딥러닝 D2-b). 사용자가 아무것도 입력하지 않아도, 공고문을 문장 단위로 읽어 항목별로 정리한다.

  1. 공고문 글(notice_documents.text) → 문장 나누기 (notice_sentences.split_sentences)
  2. 문장마다 10종 항목 분류: klue/roberta-base 파인튜닝 모델 (없으면 TF-IDF + 로지스틱 회귀, 그것도 없으면 키워드 규칙)
  3. 항목별로 모아 태그·근거 문장·요약을 만든다 → 공고 상세 'AI 공고문 분석', 비교 리포트

  학습   python -m scripts.train_notice_roberta     (Docker에서, CPU 약 30~40분)
  기준   python -m scripts.eval_notice --retrain     (TF-IDF 학습 + 규칙·TF-IDF·RoBERTa 채점)
  미리   python -m scripts.analyze_notices           (접수 중 공고를 미리 분석해 캐시에 저장)

학습 데이터: 키워드 규칙이 '하나만' 걸리는 문장(애매하지 않은 문장)은 그 항목, 하나도 안 걸리는 문장은 other (약한 지도 라벨).
여기에 LLM(Claude)이 라벨을 붙인 문장(eval/notice_train_labeled.json, 대부분 규칙이 여러 개 걸리는 애매한 문장)을 더한다.
규칙 라벨만으로 학습하면 모델이 '규칙 흉내'만 배워 시험지에서 규칙보다 낮았다 (2026-11-02, RoBERTa 70.8%).
RoBERTa의 검증 문장은 LLM 라벨 문장으로만 만든다 (가장 좋은 에폭을 LLM 라벨 기준으로 고르게). 시험지 공고문·문장은 학습에서 뺀다.
"""

from __future__ import annotations

import json
import logging
import random
import re
from collections import defaultdict
from itertools import groupby
from pathlib import Path

from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from app.services import intent_roberta
from app.services.notice_sentences import LABEL_NAME, LABELS, normalize, rule_hits, rule_label, special_kinds, split_sentences

logger = logging.getLogger("app.notice")

ROOT = Path(__file__).resolve().parents[2]
MODELS_DIR = ROOT / "models"
MODEL_DIR = MODELS_DIR / "notice_roberta"            # 약 440MB, Git에 올리지 않는다
META_NAME = "notice_meta.json"
HISTORY_PATH = MODELS_DIR / "notice_roberta_history.json"
TFIDF_PATH = MODELS_DIR / "notice_clf.joblib"
TEST_SET = ROOT / "eval" / "notice_test_set.json"
HUMAN_SET = ROOT / "eval" / "notice_train_labeled.json"   # 학습용 LLM 라벨 (약한 지도 라벨 보완)
CACHE_DIR = ROOT / "data" / "notice_analysis"        # 공고별 분석 결과 캐시 (Git 제외)

ROBERTA_DEFAULTS = {"max_len": 96, "batch_size": 16, "lr": 3e-5, "epochs": 4, "patience": 1, "val_ratio": 0.3}
HUMAN_REPEAT = 3             # LLM 라벨 문장을 학습에서 몇 번 반복할지 (약한 라벨 2,000여 문장에 묻히지 않게)
CAP_PER_LABEL = 220          # 항목마다 학습 문장 수 상한 (CPU 학습 시간을 맞추려고)
NOTICE_MARKERS = re.compile(r"신청\s*자격|입주\s*자격|공급\s*대상|무주택\s*세대|입주자\s*선정|당첨자\s*(?:선정|발표)|청약\s*통장|입주자\s*저축|특별\s*공급|일반\s*공급|소득\s*기준|자산\s*기준|재당첨|전매\s*제한")
MIN_NOTICE_MARKERS = 4   # 서로 다른 낱말이 이만큼 나와야 모집공고 본문으로 본다 (단지 안내 책자에도 '공급대상' 정도는 한 번 나온다)


def has_notice_body(text: str | None) -> bool:
    return len({re.sub(r"\s+", "", m.group(0))[:4] for m in NOTICE_MARKERS.finditer(text or "")}) >= MIN_NOTICE_MARKERS
MIN_CONFIDENCE = 0.55        # 이 확률보다 낮은 문장은 태그 근거로 쓰지 않는다
MAX_SENTENCES = 900          # 공고문 하나에서 분류할 문장 수 상한
MAX_MARKS = 40              # 공고문 미리보기에서 항목마다 형광펜을 칠할 문장 수
ANALYSIS_VERSION = 5         # 분석 방식(문장 나누기·요약 규칙)을 바꾸면 올린다 → 캐시를 다시 만든다 (2: 확신 낮은 문장은 키워드 규칙으로 보완, 3: 본문 없는 공고문 경고, 4: 본문 판단을 낱말 4종 이상으로, 5: 항목별 문장 전체를 _all에 저장 — 공고문 미리보기 표시용)


# ── 데이터 ─────────────────────────────────────────────────────────────

def load_test_set() -> dict:
    return json.loads(TEST_SET.read_text(encoding="utf-8"))


def load_documents(db: Session) -> list[tuple[str, str, str]]:
    return [tuple(r) for r in db.execute(sql(
        "SELECT source, external_id, text FROM notice_documents WHERE status = 'ok' AND text IS NOT NULL ORDER BY source, external_id"))]


def load_human_set() -> list[dict]:
    return json.loads(HUMAN_SET.read_text(encoding="utf-8"))["items"] if HUMAN_SET.exists() else []


def build_training(docs: list[tuple[str, str, str]], test: dict | None = None, cap: int = CAP_PER_LABEL, seed: int = 42,
                   human: list[dict] | None = None, human_repeat: int = HUMAN_REPEAT) -> list[dict]:
    """학습 문장 [{text, label, group, human}]. group = 공고문 (검증은 공고문 단위로 뗀다).

    human: LLM 라벨 문장 (None이면 eval/notice_train_labeled.json, []면 약한 라벨만). human_repeat번 반복해 넣는다.
    """
    test = test or load_test_set()
    human = load_human_set() if human is None else human
    test_docs = {(s, e) for s, e in test["docs"]}
    blocked = {normalize(i["text"]) for i in test["items"]}
    human = [h for h in human if tuple(h["group"].split(":", 1)) not in test_docs and normalize(h["text"]) not in blocked]
    blocked |= {normalize(h["text"]) for h in human}   # LLM 라벨 문장은 약한 라벨로 또 넣지 않는다
    seen: set[str] = set()
    by_label: dict[str, list[dict]] = defaultdict(list)
    for source, external_id, body in docs:
        if (source, external_id) in test_docs:
            continue
        for sentence in split_sentences(body):
            key = normalize(sentence)
            if key in seen or key in blocked:
                continue
            seen.add(key)
            hits = rule_hits(sentence)
            if len(hits) > 1:
                continue   # 애매한 문장은 학습 라벨로 쓰지 않는다
            by_label[hits[0] if hits else "other"].append({"text": sentence, "label": hits[0] if hits else "other",
                                                          "group": f"{source}:{external_id}", "human": False})
    rng = random.Random(seed)
    rows: list[dict] = []
    for label in LABELS:
        pool = by_label.get(label, [])
        rng.shuffle(pool)
        rows += pool[: cap * (2 if label == "other" else 1)]
    for h in human:
        rows += [{"text": h["text"], "label": h["label"], "group": h["group"], "human": True}] * max(1, human_repeat)
    rng.shuffle(rows)
    return rows


def split_human_val(rows: list[dict], val_ratio: float, seed: int) -> tuple[list[dict], list[dict]]:
    """검증 = LLM 라벨 문장이 있는 공고문 중 val_ratio만큼의 'LLM 라벨 문장'(반복 없이). 그 공고문의 문장은 학습에서 모두 뺀다.

    LLM 라벨이 없으면 예전처럼 공고문 단위로 나눈다.
    """
    groups = sorted({r["group"] for r in rows if r.get("human")})
    if not groups:
        return split_by_document(rows, val_ratio, seed)
    random.Random(seed).shuffle(groups)
    val_groups = set(groups[: max(1, round(len(groups) * val_ratio))])
    seen: set[str] = set()
    val = []
    for r in rows:
        if r["group"] in val_groups and r.get("human") and r["text"] not in seen:
            seen.add(r["text"])
            val.append(r)
    return [r for r in rows if r["group"] not in val_groups], val


def split_by_document(rows: list[dict], val_ratio: float, seed: int) -> tuple[list[dict], list[dict]]:
    """공고문 단위로 검증용을 뗀다 (같은 공고문의 문장이 학습·검증에 나뉘지 않게)."""
    groups = sorted({r["group"] for r in rows})
    random.Random(seed).shuffle(groups)
    val = set(groups[: max(1, round(len(groups) * val_ratio))])
    return [r for r in rows if r["group"] not in val], [r for r in rows if r["group"] in val]


# ── TF-IDF 기준 모델 ──────────────────────────────────────────────────

def train_tfidf(rows: list[dict], path: Path = TFIDF_PATH) -> dict:
    import joblib
    import sklearn
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    pipe = Pipeline([("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), sublinear_tf=True, min_df=2, max_features=60000)),
                     ("clf", LogisticRegression(max_iter=3000, class_weight="balanced", C=5))])
    pipe.fit([r["text"] for r in rows], [r["label"] for r in rows])
    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump({"pipeline": pipe, "labels": LABELS, "n_samples": len(rows), "sklearn": sklearn.__version__}, path)
    global _tfidf
    _tfidf = None
    return {"n_samples": len(rows), "path": str(path)}


_tfidf = None


def _load_tfidf():
    global _tfidf
    if _tfidf is None and TFIDF_PATH.exists():
        import joblib
        import sklearn
        try:
            payload = joblib.load(TFIDF_PATH)
            if payload.get("sklearn") == sklearn.__version__ and payload.get("labels") == LABELS:
                _tfidf = payload["pipeline"]
            else:
                logger.warning("공고문 TF-IDF 모델이 이 환경(scikit-learn %s)과 맞지 않아 쓰지 않습니다. python -m scripts.eval_notice --retrain", sklearn.__version__)
        except Exception:
            logger.warning("공고문 TF-IDF 모델을 읽지 못했습니다.", exc_info=True)
    return _tfidf


# ── 분류 ──────────────────────────────────────────────────────────────

def roberta_ready() -> bool:
    return intent_roberta.deps_available() and intent_roberta.model_ready(MODEL_DIR, META_NAME)


EVAL_RESULT = ROOT / "eval" / "notice_eval_result.json"


def _test_scores() -> dict[str, float]:
    """시험지 채점 결과 {모델: macro-F1}. 없으면 빈 dict."""
    try:
        data = json.loads(EVAL_RESULT.read_text(encoding="utf-8"))
        return {k: float(v["macro-F1(%)"]) for k, v in data.items() if isinstance(v, dict) and "macro-F1(%)" in v}
    except (OSError, ValueError, KeyError):
        return {}


def active_model() -> str:
    """화면에 쓸 모델. NOTICE_MODEL(roberta|tfidf|rules)로 고정할 수 있고, 아니면 시험지 점수가 가장 높은 모델.

    RoBERTa가 있어도 시험지에서 TF-IDF보다 낮으면 TF-IDF를 쓴다 (규칙 라벨만으로 학습한 RoBERTa가 그랬다).
    """
    import os
    forced = os.getenv("NOTICE_MODEL", "").strip().lower()
    available = [m for m, ok in (("roberta", roberta_ready()), ("tfidf", _load_tfidf() is not None), ("rules", True)) if ok]
    if forced in available:
        return forced
    scores = _test_scores()
    return max(available, key=lambda m: (scores.get(m, -1.0), -available.index(m))) if scores else available[0]


def classify(sentences: list[str], model: str | None = None) -> list[tuple[str, float]]:
    """[(항목, 확률)]. model: roberta | tfidf | rules (없으면 쓸 수 있는 가장 좋은 것)."""
    model = model or active_model()
    if not sentences:
        return []
    if model == "roberta":
        try:
            return intent_roberta.predict(sentences, MODEL_DIR, META_NAME)
        except Exception:
            logger.exception("공고문 RoBERTa 분류 실패 — TF-IDF로 바꿉니다.")
            model = "tfidf"
    if model == "tfidf" and (pipe := _load_tfidf()) is not None:
        probs = pipe.predict_proba(sentences)
        classes = list(pipe.classes_)
        return [(classes[int(p.argmax())], round(float(p.max()), 4)) for p in probs]
    return [(rule_label(s), 1.0 if rule_label(s) != "other" else 0.5) for s in sentences]


# ── 공고 하나 분석 ─────────────────────────────────────────────────────

# 요건이 '없다'고 쓴 문장 (예: 잔여세대 일반매각 "주택소유 여부, 소득 및 자산요건 … 불문") → 태그를 '해당 없음'으로 바꾼다
FREE_PATTERNS = {
    "homeless": re.compile(r"유주택자[^.]{0,20}(?:신청|계약)\s*가능|주택\s*소유\s*여부[^.]{0,60}(?:불문|관계\s*없이|무관)"),
    "income": re.compile(r"소득[^.]{0,20}(?:요건|기준)?[^.]{0,30}(?:불문|관계\s*없이|적용하지\s*않|무관)"),
    "restriction": re.compile(r"재당첨\s*제한[^.]{0,40}(?:적용되지|해당하지|해당되지)\s*않|전매\s*제한[^.]{0,10}(?:없|미적용|적용되지\s*않)"),
}


TAG_ORDER = ["special", "homeless", "residence", "income", "asset", "restriction", "selection", "money", "schedule", "documents"]


def _summary(tags: dict, kinds: list[str], free: set[str]) -> list[str]:
    """이 공고는 이런 사람 대상: 찾은 항목으로 만든 3줄 (5주차에 LLM 요약으로 바꿀 자리)."""
    lines = []
    if "homeless" in free:
        lines.append("주택 소유·소득·청약통장 같은 자격을 따지지 않는 공고예요 (선착순·잔여세대 등)." if "income" in free
                     else "주택이 있어도 신청할 수 있는 공고예요.")
    who = []
    if "homeless" in tags and "homeless" not in free:
        who.append("무주택 세대구성원")
    if "residence" in tags:
        who.append("거주 지역 요건이 있는")
    if who:
        lines.append(" · ".join(who) + " 대상이에요.")
    if kinds:
        lines.append(f"특별공급: {', '.join(kinds)} 대상 물량이 있어요.")
    elif "special" in tags:
        lines.append("특별공급 관련 내용이 있어요.")
    limits = [LABEL_NAME[k] for k in ("income", "asset") if k in tags and k not in free]
    if limits:
        lines.append(f"{'·'.join(limits)}을 넘으면 신청할 수 없어요. 공고문의 기준표를 확인하세요.")
    if "restriction" in free:
        lines.append("재당첨 제한 등이 적용되지 않는다고 나와요.")
    elif "restriction" in tags:
        lines.append("전매·재당첨 제한이나 거주 의무가 있어요.")
    return lines[:4]


def analyze_text(body: str, model: str | None = None) -> dict:
    sentences = split_sentences(body)
    seen, unique = set(), []
    for s in sentences:
        k = normalize(s)
        if k not in seen:
            seen.add(k)
            unique.append(s)
    unique = unique[:MAX_SENTENCES]
    used = model or active_model()
    preds = classify(unique, used)
    grouped: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for sentence, (label, prob) in zip(unique, preds):
        if label == "other" or prob < MIN_CONFIDENCE:
            # 모델이 확신하지 못한 문장은 키워드 규칙이 '하나만' 걸리면 그 항목으로 본다 (시험지: TF-IDF 79.2% → 80.7%).
            # 예전에는 이런 문장(약 1/3)을 버려서, 어떤 공고문은 찾은 항목이 하나도 없었다.
            hits = rule_hits(sentence)
            if len(hits) != 1:
                continue
            label, prob = hits[0], MIN_CONFIDENCE
        if label != "other":
            # 근거 문장 순서: 확률 + 키워드 규칙도 같은 항목이라고 하면 앞으로 (화면에 보여 줄 근거가 더 분명하게)
            digits = sum(c.isdigit() for c in sentence) / max(1, len(sentence))
            rank = prob + (0.3 if label in rule_hits(sentence) else 0.0) - (0.3 if digits > 0.12 or len(sentence) < 25 else 0.0)
            grouped[label].append((rank, prob, sentence))
    tags = {}
    for label in TAG_ORDER:
        if label not in grouped:
            continue
        items = sorted(grouped[label], key=lambda x: (-x[0], len(x[2])))
        tags[label] = {"key": label, "label": LABEL_NAME[label], "count": len(items), "confidence": round(max(p for _, p, _ in items), 3),
                       "evidence": [s for _, _, s in items[:3]]}
    free = {k for k, pat in FREE_PATTERNS.items() if any(pat.search(s) for s in unique)}
    for k in free:
        if k in tags:
            tags[k]["free"] = True   # 공고문이 이 요건을 '따지지 않는다'고 쓴 경우
    kinds = special_kinds([s for _, _, s in grouped.get("special", [])])
    out = {"available": True, "model": used, "sentences": len(unique), "tags": [tags[k] for k in TAG_ORDER if k in tags],
           "special_kinds": kinds, "free": sorted(free), "summary": _summary(tags, kinds, free),
           # 공고문 미리보기에서 항목별로 모든 문장에 형광펜을 칠하려고 (화면 응답에는 빼고 notice_view에서만 쓴다)
           "_all": {k: [s for _, _, s in sorted(grouped[k], key=lambda x: -x[0])[:MAX_MARKS]] for k in tags}}
    if not has_notice_body(body):   # 모집공고 본문(신청자격·공급대상 등)이 없는 글: 단지 안내·평면도만 읽힌 경우
        out["warning"] = "받아 온 파일에 신청 자격·공급 대상 같은 모집공고 본문이 없어요 (단지 안내·평면도 위주). 공고문 원문에서 자격을 확인해 주세요."
    return out


def _document(db: Session, listing) -> tuple | None:
    row = db.execute(sql("SELECT text, fetched_at, url, file_name FROM notice_documents WHERE source = :s AND external_id = :e AND status = 'ok' AND text IS NOT NULL"),
                     {"s": listing.source, "e": listing.external_id}).first()
    return tuple(row) if row else None


_memory: dict[str, dict] = {}


def _model_stamp(model: str) -> str:
    """모델 파일이 바뀌었는지 알아보는 표시 (TF-IDF·RoBERTa 파일 수정 시각)."""
    path = TFIDF_PATH if model == "tfidf" else MODEL_DIR / META_NAME if model == "roberta" else None
    try:
        return f"@{int(path.stat().st_mtime)}" if path else ""
    except OSError:
        return ""


def analyze_listing(db: Session, listing, use_cache: bool = True, with_all: bool = False) -> dict:
    """공고 하나의 분석 결과. 공고문이 없으면 available=False. 결과는 (모델, 공고문 수집 시각)이 같으면 캐시에서 돌려준다."""
    doc = _document(db, listing) if listing is not None else None
    if doc is None:
        return {"available": False, "reason": "이 공고는 분석할 공고문 원문(PDF)이 아직 없어요.", "tags": [], "summary": [], "special_kinds": []}
    body, fetched_at, doc_url, doc_name = doc
    link = {"document_url": doc_url, "document_name": doc_name}   # 화면에서 공고문 PDF를 직접 받아 볼 수 있게 (캐시와 별개로 붙인다)
    model = active_model()
    # 모델 파일이 바뀌면(다시 학습) 저장된 분석도 다시 만든다
    key = f"v{ANALYSIS_VERSION}_{listing.source}_{listing.external_id}_{model}{_model_stamp(model)}_{fetched_at.isoformat() if fetched_at else ''}"
    def done(result: dict) -> dict:
        out = {**result, **link}
        return out if with_all else {k: v for k, v in out.items() if k != "_all"}

    if use_cache and key in _memory:
        return done(_memory[key])
    path = CACHE_DIR / f"{listing.source}_{listing.external_id}.json"
    if use_cache and path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("_key") == key:
                _memory[key] = cached["result"]
                return done(cached["result"])
        except Exception:
            pass
    result = analyze_text(body, model)
    _memory[key] = result
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"_key": key, "result": result}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.warning("공고문 분석 캐시를 저장하지 못했습니다: %s", path)
    return done(result)


_PAGE_MARK = re.compile(r"^〔(\d{1,4})쪽〕$", re.M)
_WS = re.compile(r"\s+")


def _undouble(line: str) -> str:
    """굵은 글씨를 겹쳐 찍은 PDF에서 '인인인인천천천천'처럼 글자가 반복돼 읽힌 줄을 '인천'으로 되돌린다 (미리보기 표시용)."""
    chars = [c for c in line if not c.isspace()]
    if len(chars) < 12:
        return line
    runs = [(c, len(list(g))) for c, g in groupby(line)]
    repeated = sum(n for c, n in runs if n >= 3 and not c.isspace())
    if repeated / len(chars) < 0.6:
        return line
    return "".join(c if n >= 3 else c * n for c, n in runs)


def _pages(body: str) -> list[dict]:
    """공고문 글 → [{page, text}] (쪽 표시가 없는 예전 수집본은 한 덩어리, page=None)."""
    body = "\n".join(_undouble(l) for l in body.replace("\x00", "").replace("\r", "").split("\n"))
    parts = _PAGE_MARK.split(body)
    if len(parts) == 1:
        return [{"page": None, "text": body.strip()}]
    out = [{"page": None, "text": parts[0].strip()}] if parts[0].strip() else []
    for i in range(1, len(parts), 2):
        out.append({"page": int(parts[i]), "text": parts[i + 1].strip("\n")})
    return out


def _pack(text: str) -> tuple[list[int], str]:
    index = [i for i, c in enumerate(text) if not c.isspace()]
    return index, "".join(text[i] for i in index)


def _locate(packed: tuple[list[int], str], sentence: str) -> tuple[int, int] | None:
    """띄어쓰기·줄바꿈을 무시하고 문장이 쪽 글의 어디에 있는지 (시작, 끝) — 문장 나누기에서 줄을 이어 붙였기 때문."""
    index, compact = packed
    target = _WS.sub("", sentence)
    if len(target) < 6:
        return None
    at = compact.find(target)
    if at < 0:
        return None
    return index[at], index[at + len(target) - 1] + 1


_HANGUL_CH = re.compile(r"[가-힣]")
_TABLE_VALUE = re.compile(r"[%원억㎡]|\d{1,3}(?:,\d{3})+")


def _noise_line(line: str) -> int:
    """미리보기에서 접을 줄인지: 2 = 도면·배치도 글자(동·호수 번호, 기호만), 1 = 짧은 줄(묶음 안에서만 허용), 0 = 내용."""
    t = line.strip()
    if not t:
        return 1
    hangul = len(_HANGUL_CH.findall(t))
    if _TABLE_VALUE.search(t):   # 금액·비율·면적이 있는 표는 접지 않는다 (공급 금액표, 소득 기준표)
        return 0
    if hangul <= 1:
        return 2
    return 1 if hangul <= 3 or (len(t) <= 12 and hangul <= 6) else 0


def _folds(text: str, marks: list[tuple[int, int]]) -> list[dict]:
    """도면·배치도처럼 PDF 글로 읽으면 번호·기호만 남는 줄 묶음(6줄 이상, 80% 이상이 번호·기호)을 [{start, end, lines}]로.
    배점표·금액표처럼 한글 단위가 섞인 표는 접지 않고, 형광펜이 있는 묶음도 접지 않는다."""
    out, run, pos = [], [], 0
    def close():
        nonlocal run
        while run and _noise_line(run[-1][2]) != 2:
            run.pop()
        strong = sum(_noise_line(r[2]) == 2 for r in run)
        if len(run) >= 6 and strong >= 0.8 * len(run):
            start, end = run[0][0], run[-1][1]
            if not any(a < end and b > start for a, b in marks):
                out.append({"start": start, "end": end, "lines": len(run)})
        run = []
    for line in text.split("\n"):
        kind = _noise_line(line)
        span = (pos, pos + len(line), line)
        pos += len(line) + 1
        if kind == 0 or (kind == 1 and not run):
            close()
            continue
        run.append(span)
    close()
    return out


def notice_view(db: Session, listing) -> dict:
    """공고문 미리보기: 쪽별 글 + 항목별 형광펜 위치 [{tag, label, page_index, start, end}]."""
    doc = _document(db, listing) if listing is not None else None
    if doc is None:
        return {"available": False, "reason": "이 공고는 공고문 원문(PDF)이 아직 없어요.", "pages": [], "marks": []}
    body, _, doc_url, doc_name = doc
    analysis = analyze_listing(db, listing, with_all=True)
    pages = _pages(body)
    packed = [_pack(p["text"]) for p in pages]
    marks, seen = [], set()
    for tag in analysis.get("tags", []):
        sentences = (analysis.get("_all") or {}).get(tag["key"]) or tag.get("evidence", [])
        for sentence in sentences:
            for pi in range(len(pages)):
                hit = _locate(packed[pi], sentence)
                if hit and (pi, hit[0]) not in seen:
                    seen.add((pi, hit[0]))
                    marks.append({"tag": tag["key"], "label": tag["label"], "page_index": pi, "start": hit[0], "end": hit[1]})
                    break
    marks.sort(key=lambda m: (m["page_index"], m["start"]))
    # 겹치는 형광펜은 앞의 것만 (화면에서 <mark>가 겹치지 않게)
    clean, last = [], (-1, -1)
    for m in marks:
        if m["page_index"] == last[0] and m["start"] < last[1]:
            continue
        clean.append(m)
        last = (m["page_index"], m["end"])
    for pi, p in enumerate(pages):   # 도면·배치도 글자 묶음은 화면에서 접어 둔다
        p["folds"] = _folds(p["text"], [(m["start"], m["end"]) for m in clean if m["page_index"] == pi])
    return {"available": True, "document_url": doc_url, "document_name": doc_name, "has_pages": any(p["page"] for p in pages),
            "pages": pages, "marks": clean, "tags": [{"key": t["key"], "label": t["label"]} for t in analysis.get("tags", [])],
            "warning": analysis.get("warning")}
