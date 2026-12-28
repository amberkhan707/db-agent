# Stage 6 · Factual summary

**28 Dec 2026 · Assistant-executed · IFM/K2-Horizon-375B-A23B aur local synthetic ScadaDB**

Morning comparison mein 72 timestamps mile. Sirf 71 par dono inverters ki readings thi. Agar summary mein “72 pairs” aa jaata, toh query successful hone ke baad bhi answer galat hota. Isliye pair count aur missing cells Python se calculate kiye aur in facts ko summary mein mandatory rakha.

## Decision

| Field | Details |
|---|---|
| Options | Free-form LLM summary, deterministic templates, ya Python ke verified facts mein se LLM selection. |
| Selected | Python values aur sentences banata hai. IFM useful fact keys select karta hai. Invalid selection par local summary milti hai. |
| Input | Summarizer ko sirf calculated facts milte hain. Raw table, SQL, user question aur arbitrary text cells exclude hain. Planner aur SQL generator ke inputs alag hain. |
| Parameters | 1–3 distinct keys, pehli key `answer`. `coverage` aur `missing` available hon toh final answer mein compulsory hain. Overall 8 LLM calls per question ka existing budget hai. |
| Target | Evaluated summaries mein unsupported numbers zero. Missing-data warnings preserve hon. Large result par summarizer calls zero. |
| Outcome | 3/3 live selections verified, 0 unsupported numerical claims. Large direct SQL par 0 calls. Free-form quality aur template preference ka A/B test pending hai. |

```text
Complete table → facts_for → IFM selects keys → strict JSON + key checks → render
                              └─ timeout / invalid selection / budget → local render
Empty / partial / over budget → status message, no summarizer call
```

[Summary code](../../backend/agent/summary.py) ke paas pehle se final sentences hain. Model ka valid reply `{"facts":["answer","coverage"]}` ho sakta hai. Unknown keys, repeated keys, extra fields ya model ka khud likha number reject hota hai. [Graph](../../backend/agent/graph.py) summary failure ke baad bhi preview aur CSV available rakhta hai.

## Actual live results

[Harness](../../evals/harness/results.py) ka fixed reference 28 Dec 2026, 17:00 IST tha. Har case mein expected answer, saare pages, CSV cells, size, claims, model calls aur private fields check hue. Expected claims synthetic data se independently define kiye the.

| Case | Rows / preview | CSV bytes | Verified outcome | Total ms | Checks |
|---|---:|---:|---|---:|---:|
| Q02 · 4–5 PM alarms | 1 / 1 | 14 | 3 alarm occurrences | 4,299.588 | 7/7 |
| Q04 · INV02 last 50 | 50 / 10 | 3,195 | 50 timestamps, 1 missing cell | 7,051.615 | 7/7 |
| Q06 · Morning comparison | 72 / 10 | 3,562 | 71 paired readings, 2 missing cells | 4,010.914 | 7/7 |
| Direct SQL · Analog | 2,958 / 10 | 102,363 | Summary skipped, CSV available | 102.517 | 7/7 |

**Summary size rule** — Complete table ke compact JSON bytes + 64 ko configured 16,384 input-token budget ke conservative upper bound se compare karte hain. Ye exact tokenization nahi hai. Isliye CSV fit hone par bhi summary skip ho sakti hai. Actual facts prompt par alag budget check hai. Large case ka message tha “The data is too large to summarize.”

## Calls aur projected cost

| Purpose | Real calls | Input tokens | Output tokens | Projected USD |
|---|---:|---:|---:|---:|
| Planner | 3 | 1,148 | 416 | 0.0005308 |
| SQL generator | 3 | 792 | 1,047 | 0.0011262 |
| Summarizer | 3 | 456 | 365 | 0.0004106 |
| **Total** | **9** | **2,396** | **1,828** | **0.0020676** |

Estimate 5–10 calls tha. Actual 9 calls hue. Provider-reported tokens par assumed input USD 0.10/M aur output USD 1.00/M apply kiya. Ye simulated cost hai. Actual invoice measure nahi kiya. Teen natural-language questions ki median end-to-end latency 4,299.588 ms thi.

**Evidence ki limit** — Ye 3 known development questions aur ek direct SQL case hain. General accuracy, business mapping aur production latency ke liye further evaluation chahiye. Timeout, malformed replies aur budget exhaustion ke [tests](../../tests/unit/test_agent.py) scripted hain. Live run ke baad incomplete timestamp handling aur numeric rendering ke changes offline verify hue. Final regression mein 322 tests pass hue. Accounting 8/8, tool checks 20/20 aur retrieval regression bhi pass hue. Inhe pytest count mein add nahi kiya.

## Run

Pehli command local tests chalati hai. Baaki commands configured IFM ko real calls bhejti hain. `--fixture` local synthetic meanings enable karta hai. CLI ka reference actual clock hai.

```bash
python -m pytest -q tests/unit/test_results.py tests/unit/test_agent.py
python -m backend.agent --fixture --csv inv02.csv "Last 50 analog readings of Inverter 2 on 2026-12-28"
python -m evals.harness.results --live
```

[Recorded metrics](../../evals/results/stage6_results_20261228.json) · [Preview aur CSV evaluation](results_eval.md)
