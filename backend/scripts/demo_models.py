"""학습된 모델 3종을 DB 없이 불러와 예시 입력으로 추론해 본다 (모델 파일이 제대로 열리는지 확인용).

실행: docker compose exec backend python -m scripts.demo_models
      또는 backend 폴더에서 python -m scripts.demo_models
"""
import joblib

from app.services import cutoff_model as cm, cutoff_quantile as cq, intent_classifier, notice_classifier

# ① 당첨 가능성 — 공고 1건의 특징 16개 → 커트라인 분위수 5개 → 내 가점의 당첨 가능성
bundle = joblib.load(cq.MODEL_PATH)
listing = {   # 경기(410) 84㎡ 민영 분양 예시
    "region_code": "410", "exclusive_area_sqm": 84.9, "sale_price": 650_000_000, "price_per_exclusive_sqm": 7_656_000,   # 원 단위
    "general_supply_count": 120, "unit_count": 300, "is_private": 1, "is_speculative_area": 0, "is_adjusted_area": 0,
    "is_price_capped": 1, "is_public_housing_district": 1, "hist_region": 52.0, "hist_region_area": 55.0,
    "hist_sigungu": 56.0, "hist_n_region_area": 12, "year": 2025,
}
q = bundle["model"].predict_quantiles(cm.to_matrix([listing], bundle["regions"]))[0].clip(0, cq.MAX_SCORE)
print("① 당첨 가능성 모델:", bundle["name"])
print("   커트라인 분위수 [10·25·50·75·90%]:", [round(float(v), 1) for v in q])
print("   가점 55점의 당첨 가능성:", f"{cq.win_probability(55, q):.0%}")

# ② 공고문 문장 분류 — 문장 목록 → (요건 종류, 확신도)
sentences = [
    "총 자산가액 합산기준 34,500만원 이하인 세대만 신청할 수 있습니다.",
    "입주자모집공고일 현재 해당 지역에 1년 이상 계속하여 거주하여야 합니다.",
    "당첨자는 계약 시 주민등록표등본과 가족관계증명서를 제출해야 합니다.",
]
print("\n② 공고문 분류 모델:", notice_classifier.active_model())
for s, (label, conf) in zip(sentences, notice_classifier.classify(sentences)):
    print(f"   {label:<10} {conf:.2f}  {s}")

# ③ 질문 의도 분류 — 질문 1문장 → 의도 6종 중 하나
print("\n③ 질문 의도 모델:", intent_classifier.active_model())
for question in ["행복주택 자격이 뭐야?", "이 공고 전매 제한 몇 년이야?", "내 가점으로 서울 당첨 가능해?"]:
    print("  ", question, "→", intent_classifier.classify_intent_detail(question))
