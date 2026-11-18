"""Colab 노트북(train_sllm_colab.ipynb)을 만든다. 노트북 셀을 파이썬 코드로 관리해서 리뷰·수정이 쉽게 한다.

실행: python backend/sllm/make_notebook.py  →  backend/sllm/train_sllm_colab.ipynb
"""

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

cells: list[tuple[str, str]] = []


def md(text: str) -> None:
    cells.append(("markdown", text.strip()))


def code(text: str) -> None:
    cells.append(("code", text.strip()))


md("""
# 청약 답변 sLLM — 무료 Colab(T4)에서 QLoRA 파인튜닝

**목표**: 운영 챗봇의 답변 단계(answer_agent)를 맡는 작은 모델(1.5B)을 청약 공고 근거 답변에 맞게 학습한다.
지금 쓰는 EXAONE 3.5 7.8B는 CPU에서 한 답에 평균 111초, 홀드아웃 정답률 50%였다 (eval/llm_answer_result_exaone3.5_7.8b.json).

- 근거(공고문 조각 · 지식 그래프 사실) 안의 값만 쓰고 근거 번호 `[n]`을 붙인다
- 근거에 답이 없으면 `이 공고에서 확인되지 않았습니다.` 로 거절한다 (지어내지 않기)
- `[제도 기준]` 사실은 인용하되 "공고문에서 최종 확인"을 덧붙인다

**비용 0원**: Colab 무료 GPU(T4 16GB) + 4비트 QLoRA. 전체 약 60~90분 (학습 전·후 채점 각 10~20분, 학습 20~40분, 변환 10분).

**순서**: 런타임 → 런타임 유형 변경 → **T4 GPU** 선택 → 위에서부터 차례로 실행.
학습 데이터 `sllm_dataset.zip` 은 PC의 `backend/sllm/` 에 있다 (`python -m scripts.build_sllm_dataset` 로 다시 만들 수 있음).
""")

code("""
!nvidia-smi --query-gpu=name,memory.total --format=csv
""")

md("## 1. 설치")
code("""
# Colab에 이미 있는 PyTorch는 그대로 쓰고, 학습 라이브러리만 설치한다 (버전 범위를 고정해 API 변경을 피한다)
!pip install -q -U "transformers>=4.46,<4.57" "peft>=0.13,<0.18" "bitsandbytes>=0.44" "accelerate>=1.0" matplotlib
import torch, transformers, peft
print(torch.__version__, transformers.__version__, peft.__version__, torch.cuda.get_device_name(0))
""")

md("## 2. 학습 데이터 올리기\n`sllm_dataset.zip` (train · valid · test .jsonl) 을 선택한다.")
code("""
import zipfile, os
from google.colab import files
up = files.upload()
name = next(iter(up))
zipfile.ZipFile(name).extractall('data')
print(sorted(os.listdir('data')))
""")

md("""
## 3. 설정
- 기본 모델: **Qwen/Qwen2.5-1.5B-Instruct** (Apache-2.0, 다국어·한국어 지원)
  - 고른 이유: 4비트 QLoRA가 T4에서 넉넉하고, transformers 기본 지원 · llama.cpp GGUF 변환 · Ollama(ChatML) 실행이 모두 공식 지원된다.
    PC CPU에서 7.8B보다 몇 배 빠르다.
  - 검토 후 뺀 후보: Kanana 1.5 2.1B(llama.cpp 변환기가 토크나이저를 인식하지 못함), EXAONE 3.5 2.4B(원격 코드 필요·라이선스 비상업)
- 더 큰 모델을 시험하려면 `MODEL_CANDIDATES` 맨 앞에 `Qwen/Qwen2.5-3B-Instruct` 를 넣는다 (Qwen 연구용 라이선스)
""")
code("""
MODEL_CANDIDATES = ["Qwen/Qwen2.5-1.5B-Instruct"]
MAX_LEN = 2048          # 근거 3개(조각당 최대 600자) + 질문 + 답이 들어가는 길이
LORA_R, LORA_ALPHA, LORA_DROPOUT = 16, 32, 0.05
LR, EPOCHS, BATCH, GRAD_ACC = 2e-4, 2, 1, 8
SEED = 42
REFUSAL = "이 공고에서 확인되지 않았습니다."
OUT = "cheongyak-sllm"
""")

md("## 4. 모델 불러오기 (4비트)")
code("""
from transformers import AutoTokenizer, AutoModelForCausalLM, BitsAndBytesConfig
bnb = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True,
                         bnb_4bit_compute_dtype=torch.float16)   # T4는 bf16을 지원하지 않는다
MODEL_ID, last_error = None, None
for candidate in MODEL_CANDIDATES:
    try:
        tok = AutoTokenizer.from_pretrained(candidate)
        model = AutoModelForCausalLM.from_pretrained(candidate, quantization_config=bnb, device_map={"": 0}, torch_dtype=torch.float16)
        MODEL_ID = candidate
        break
    except Exception as e:
        last_error = e
        print("불러오기 실패:", candidate, type(e).__name__, str(e)[:200])
assert MODEL_ID, last_error
if tok.pad_token is None:
    tok.pad_token = tok.eos_token
tok.padding_side = "right"
sample = tok.apply_chat_template([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}], tokenize=False, add_generation_prompt=True)
print(MODEL_ID); print(repr(sample))
""")

md("## 5. 데이터 → 토큰 (답 부분만 학습)")
code("""
import json, random
random.seed(SEED)
def load(split):
    return [json.loads(l) for l in open(f"data/{split}.jsonl", encoding="utf-8")]
train_rows, valid_rows, test_rows = load("train"), load("valid"), load("test")

def encode(row):
    prompt_ids = tok.apply_chat_template(row["messages"][:-1], add_generation_prompt=True)
    answer_ids = tok(row["messages"][-1]["content"], add_special_tokens=False)["input_ids"] + [tok.eos_token_id]
    ids = prompt_ids + answer_ids
    if len(ids) > MAX_LEN:
        return None
    return {"input_ids": ids, "labels": [-100] * len(prompt_ids) + answer_ids}   # 질문·근거는 손실에서 뺀다

train_ds = [e for e in map(encode, train_rows) if e]
valid_ds = [e for e in map(encode, [r for r in valid_rows if r["messages"][-1]["content"]]) if e]
lens = [len(e["input_ids"]) for e in train_ds]
print(f"train {len(train_ds)}/{len(train_rows)}  valid {len(valid_ds)}  토큰 평균 {sum(lens)/len(lens):.0f} 최대 {max(lens)}")

def collate(batch):
    n = max(len(b["input_ids"]) for b in batch)
    pad = lambda xs, v: xs + [v] * (n - len(xs))
    return {"input_ids": torch.tensor([pad(b["input_ids"], tok.pad_token_id) for b in batch]),
            "labels": torch.tensor([pad(b["labels"], -100) for b in batch]),
            "attention_mask": torch.tensor([pad([1] * len(b["input_ids"]), 0) for b in batch])}
""")

md("## 6. 학습 전 채점 함수 (같은 시험지로 학습 전·후 비교)")
code("""
import re, time
def compact(s): return re.sub(r"\\s+", "", s or "")
def digits(s): return re.sub(r"\\D", "", s or "")
def answer_in(expected, answer):   # scripts/eval_llm_answers.py 와 같은 기준
    if compact(expected) in compact(answer): return True
    d = digits(expected); return len(d) >= 4 and d in digits(answer)
def refused(a): return compact(REFUSAL.rstrip(".")) in compact(a)

@torch.no_grad()
def generate(messages, max_new_tokens=160):
    ids = tok.apply_chat_template(messages, add_generation_prompt=True, return_tensors="pt").to(model.device)
    t = time.time()
    out = model.generate(ids, max_new_tokens=max_new_tokens, do_sample=False, pad_token_id=tok.pad_token_id, repetition_penalty=1.05)
    return tok.decode(out[0, ids.shape[1]:], skip_special_tokens=True).strip(), time.time() - t, out.shape[1] - ids.shape[1]

def score(rows, label):
    res = []
    for r in rows:
        text, sec, ntok = generate(r["messages"][:-1])
        cites = [int(x) for x in re.findall(r"\\[(\\d+)\\]", text)]
        item = {"type": r["type"], "kind": r["meta"].get("kind"), "q": r["messages"][1]["content"].split("질문: ")[-1], "answer": text, "sec": sec, "tokens": int(ntok)}
        if r["type"] == "answer":
            item |= {"ok": answer_in(r["meta"]["answer"], text) and not refused(text), "cited": bool(cites),
                     "right_cite": r["meta"].get("gold_index") in cites}
        elif r["type"] in ("hard_neg", "off_topic"):
            item |= {"ok": refused(text)}
        else:   # graph: 사실을 인용하고 공고문 확인을 안내했는가
            item |= {"ok": bool(cites) and "공고문" in text and not refused(text)}
        res.append(item)
    pct = lambda xs: round(100 * sum(xs) / len(xs), 1) if xs else None
    by = lambda t: [x for x in res if x["type"] == t]
    ans = by("answer")
    summary = {"모델": label, "정답률(%)": pct([x["ok"] for x in ans]),
               "근거 번호 정확(%)": pct([x["right_cite"] for x in ans]),
               "잘못 거절(%)": pct([refused(x["answer"]) for x in ans]),
               "답 없는 질문 거절(%)": pct([x["ok"] for x in by("hard_neg")]),
               "무관한 질문 거절(%)": pct([x["ok"] for x in by("off_topic")]),
               "그래프 사실 활용(%)": pct([x["ok"] for x in by("graph")]),
               "평균 생성 시간(초)": round(sum(x["sec"] for x in res) / len(res), 2),
               "평균 답 길이(토큰)": round(sum(x["tokens"] for x in res) / len(res), 1), "문항 수": len(res)}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return summary, res

model.eval()
base_summary, base_rows = score(test_rows, f"{MODEL_ID} (학습 전)")
""")

md("## 7. QLoRA 학습")
code("""
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
from transformers import Trainer, TrainingArguments
model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
targets = sorted({n.split(".")[-1] for n, m in model.named_modules() if isinstance(m, torch.nn.Linear) and "lm_head" not in n} &
                 {"q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"})
model = get_peft_model(model, LoraConfig(r=LORA_R, lora_alpha=LORA_ALPHA, lora_dropout=LORA_DROPOUT, target_modules=targets, task_type="CAUSAL_LM"))
model.print_trainable_parameters()

args = TrainingArguments(output_dir=f"{OUT}-ckpt", per_device_train_batch_size=BATCH, per_device_eval_batch_size=1,
                         gradient_accumulation_steps=GRAD_ACC, num_train_epochs=EPOCHS, learning_rate=LR, lr_scheduler_type="cosine",
                         warmup_ratio=0.05, weight_decay=0.0, fp16=True, logging_steps=10, eval_strategy="steps", eval_steps=40,
                         save_strategy="steps", save_steps=40, save_total_limit=2, load_best_model_at_end=True,
                         metric_for_best_model="eval_loss", greater_is_better=False, optim="paged_adamw_8bit",
                         gradient_checkpointing=True, report_to="none", seed=SEED, remove_unused_columns=False)
trainer = Trainer(model=model, args=args, train_dataset=train_ds, eval_dataset=valid_ds, data_collator=collate)
t0 = time.time(); trainer.train(); train_minutes = round((time.time() - t0) / 60, 1)
print("학습 시간(분):", train_minutes, "가장 좋은 검증 손실:", trainer.state.best_metric)
""")

md("## 8. 학습 곡선")
code("""
import matplotlib.pyplot as plt
hist = trainer.state.log_history
tr = [(h["step"], h["loss"]) for h in hist if "loss" in h]
ev = [(h["step"], h["eval_loss"]) for h in hist if "eval_loss" in h]
plt.figure(figsize=(7, 4)); plt.plot(*zip(*tr), color="#9aa0a6", label="train loss"); plt.plot(*zip(*ev), "o-", color="#248a3d", label="valid loss")
plt.xlabel("step"); plt.ylabel("loss"); plt.title(f"QLoRA · {MODEL_ID.split('/')[-1]}"); plt.legend(); plt.grid(alpha=.3)
plt.savefig("sllm_curve.png", dpi=150, bbox_inches="tight"); plt.show()
json.dump(hist, open("sllm_history.json", "w"), ensure_ascii=False, indent=1)
""")

md("## 9. 학습 후 채점 (같은 시험지)")
code("""
model.eval()
tuned_summary, tuned_rows = score(test_rows, f"{MODEL_ID} + QLoRA (학습 후)")
result = {"base_model": MODEL_ID, "설정": {"max_len": MAX_LEN, "lora_r": LORA_R, "lora_alpha": LORA_ALPHA, "lr": LR, "epochs": EPOCHS,
          "batch": BATCH * GRAD_ACC, "train": len(train_ds), "valid": len(valid_ds), "test": len(test_rows), "학습 시간(분)": train_minutes,
          "best_eval_loss": trainer.state.best_metric}, "학습 전": base_summary, "학습 후": tuned_summary,
          "문항": [{"학습 전": b, "학습 후": t} for b, t in zip(base_rows, tuned_rows)]}
json.dump(result, open("sllm_eval_result.json", "w"), ensure_ascii=False, indent=1)
import pandas as pd
pd.DataFrame([base_summary, tuned_summary]).set_index("모델").T
""")

md("## 10. 병합 → GGUF(q8_0) → Ollama Modelfile")
code("""
trainer.model.save_pretrained(f"{OUT}-adapter"); tok.save_pretrained(f"{OUT}-adapter")
del model, trainer; import gc; gc.collect(); torch.cuda.empty_cache()
from peft import PeftModel
base = AutoModelForCausalLM.from_pretrained(MODEL_ID, torch_dtype=torch.float16, device_map={"": "cpu"})
merged = PeftModel.from_pretrained(base, f"{OUT}-adapter").merge_and_unload()
merged.save_pretrained(f"{OUT}-merged", safe_serialization=True); tok.save_pretrained(f"{OUT}-merged")
print("병합 완료")
""")
code("""
!git clone -q --depth 1 https://github.com/ggml-org/llama.cpp
!pip install -q ./llama.cpp/gguf-py sentencepiece protobuf
!python llama.cpp/convert_hf_to_gguf.py {OUT}-merged --outfile {OUT}-q8_0.gguf --outtype q8_0
!ls -lh {OUT}-q8_0.gguf
""")
code("""
# 채팅 형식은 모델마다 다르다: ChatML(Qwen) 또는 Llama-3 형식
if "<|start_header_id|>" in sample:
    template = '''{{- range .Messages }}<|start_header_id|>{{ .Role }}<|end_header_id|>

{{ .Content }}<|eot_id|>{{ end }}<|start_header_id|>assistant<|end_header_id|>

'''
    stops = ["<|eot_id|>", "<|end_of_text|>"]
else:
    template = '''{{- range .Messages }}<|im_start|>{{ .Role }}
{{ .Content }}<|im_end|>
{{ end }}<|im_start|>assistant
'''
    stops = ["<|im_end|>"]
Q = '"' * 3   # Modelfile 의 여러 줄 문자열 표시
modelfile = f'FROM ./{OUT}-q8_0.gguf\\nTEMPLATE {Q}{template}{Q}\\n' + "".join(f'PARAMETER stop "{s}"\\n' for s in stops) + \\
            "PARAMETER temperature 0\\nPARAMETER num_ctx 4096\\nPARAMETER repeat_penalty 1.05\\n"
open("Modelfile", "w").write(modelfile); print(modelfile)
""")

md("""
## 11. 결과 내려받기
- `cheongyak-sllm-q8_0.gguf` (약 1.7GB) · `Modelfile` → PC의 `backend/sllm/ollama/` 에 넣는다
- `sllm_eval_result.json` · `sllm_history.json` · `sllm_curve.png` → PC의 `backend/sllm/results/` 에 넣는다 (문서·발표 수치)

용량이 커서 Google Drive에 복사한 뒤 PC에서 내려받는 것이 안정적이다.
""")
code("""
from google.colab import drive
drive.mount('/content/drive')
import shutil, os
dst = "/content/drive/MyDrive/cheongyak-sllm"; os.makedirs(dst, exist_ok=True)
for f in [f"{OUT}-q8_0.gguf", "Modelfile", "sllm_eval_result.json", "sllm_history.json", "sllm_curve.png"]:
    shutil.copy(f, dst); print("복사:", f)
shutil.make_archive(f"{dst}/{OUT}-adapter", "zip", f"{OUT}-adapter")   # 어댑터만(수십 MB): 버전 관리용
""")

md("""
## 12. PC에서 Ollama로 실행 (Docker)
```bash
# backend/sllm/ollama/ 에 cheongyak-sllm-q8_0.gguf 와 Modelfile 을 넣은 뒤
docker compose --profile llm up -d ollama
docker compose exec ollama ollama create cheongyak-sllm -f /sllm/Modelfile
# backend/.env : LLM_BASE_URL=http://ollama:11434/v1  LLM_MODEL=cheongyak-sllm
docker compose exec backend python -m scripts.eval_llm_answers --model cheongyak-sllm --set eval/rag_holdout_set.json --limit 20
```
운영 검색까지 포함한 채점 결과는 `backend/eval/llm_answer_result_cheongyak-sllm.json` 에 저장된다 (EXAONE 7.8B 결과와 비교).
""")


def build() -> dict:
    nb_cells = []
    for kind, src in cells:
        cell = {"cell_type": kind, "metadata": {}, "source": src.splitlines(keepends=True)}
        if kind == "code":
            cell |= {"execution_count": None, "outputs": []}
        nb_cells.append(cell)
    return {"cells": nb_cells, "nbformat": 4, "nbformat_minor": 5,
            "metadata": {"accelerator": "GPU", "colab": {"gpuType": "T4", "provenance": []},
                         "kernelspec": {"display_name": "Python 3", "name": "python3"}, "language_info": {"name": "python"}}}


if __name__ == "__main__":
    out = HERE / "train_sllm_colab.ipynb"
    out.write_text(json.dumps(build(), ensure_ascii=False, indent=1), encoding="utf-8")
    print(out)
