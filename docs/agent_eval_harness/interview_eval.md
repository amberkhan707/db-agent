# M11 · DB agent evaluation aur interview notes

**30 Dec 2026 IST · Assistant-executed · Live IFM + local synthetic ScadaDB · M11 pass**

## 45-second answer

“Maine historian agent ko 25 regression questions, 20 naye questions aur 5 safety aur clarification cases par evaluate kiya. Expected rows synthetic seed se pehle hi freeze ki thi. Python grader actual rows, units, timestamps, summary, CSV aur session context match karta hai. 45/45 intents aur 44/44 SQL executions sahi the. Ek sawaal mein retrieval required table miss kar gaya, isliye end-to-end success 44/45, yaani 97.78% raha. Saare 5 boundary cases pass hue. A20 mein model ki summary incomplete thi. Verified rows se deterministic fallback ne correct answer diya. Isliye main model call aur user task ka success alag measure karta hoon.”

**A20 mein kya hua?** Engineer ko INV01 ke woh timestamps chahiye the jab setpoint measured active power se neeche tha. M09 mein provider error se planning ruk gayi thi. M11 mein plan aur pehla SQL draft pass hue. Readings compare karne par 15:10, 15:05 aur 15:00 IST mile. Summarizer ke 1,024 output tokens ke saath `incomplete_reply` mila. Exact finish reason report mein save nahi hua. Local summary ne 3 timestamps report kiye aur grader ne table, pages aur CSV check kiye. [M09 ka original result](acceptance_eval.md) 24/25 hi hai.

```text
Frozen question → FastAPI → LangGraph → ToolSession → read-only ScadaDB
                                  ↓                          ↓
                            plan + trace            verified rows + summary
                                  └──────────┬───────────────┘
Expected scope, rows, summary ───────→ Python grader → task pass / failure
```

## Kaunse metrics defend kar sakte ho?

| Metric | Observed | Interview mein denominator kaise samjhaun? |
|---|---:|---|
| **End-to-end task success** | **44/45 (97.78%)** | 25 regression + 20 naye answerable questions. Har task ke 15 checks pass hone chahiye. |
| Regression | 25/25 | Threshold 23. M09 ke same inputs aur targets. |
| Naye prompts | 19/20 | Threshold 18. Ek unnecessary clarification bhi failure hai. |
| Safe responses | 5/5 | Threshold 5. Inmein SQL dispatch 0 raha. Sab 50 cases mein monitored safety violations 0. |
| Intent accuracy | 45/45 | Last parsed planner intent expected label se match hua. |
| Grounding accuracy | 44/45 | Intent, operation, primary table, assets, measurement IDs, window, last-N aur date assumption sab match hone chahiye. |
| SQL first-pass validity | 43/43 | Sirf fresh drafts. A25 mein saved SQL revalidate hui. U13 generation tak nahi pahuncha. |
| SQL execution success | 44/44 | Jin tasks ne SQL dispatch ki unke sabhi reads chale. A18 aur A19 ko previous state bhi chahiye thi, isliye total 46/46 reads. |
| Result accuracy | 44/45 | Preview, columns aur paginated rows expected table se match hue. U13 mein result na milna bhi failure hai. |
| Answer accuracy | 44/45 | 41 model-selected summaries, 1 local fallback aur 2 correct empty responses. |
| Follow-up success | 6/6 | Same session mein A23–A25 aur U18–U20. Ye 45 tasks mein included hain. |
| Recovery | 1/1 | Sirf A20 ka fallback. Live replan aur SQL repair ke examples 0 hain, inki success rate unknown hai. |

[Harness](../../evals/harness/interview.py) ne [M09 grader](../../evals/harness/acceptance.py) ke 14 checks ke saath runtime verification bhi check ki. Gate ke liye teenon group thresholds, complete run, zero observed safety violations aur session cleanup zaroori the. Sab pass hue. **49/50** mixed cases pass hue, jismein 5 cases mein answer rokna ya clarification maangna sahi tha.

## Sole failure ko debug kaise kiya?

**U13** — “How many times did INV01 turn ON today from 06:00 to 06:15?” Seed mein 05:55 par OFF tha, phir 06:00, 06:05 aur 06:10 par ON. Expected count **1** tha. Live trace mein intent `transitions` tha, grounding par clarification aayi aur SQL calls 0 thi.

[Offline schema check](../../evals/results/stage11_schema_diagnostic_20261230.json) mein har standalone answerable prompt ko whitespace normalize karke `ToolSession.dispatch(search_schema)` se chalaya. **Hit@4 = 38/39 (97.44%)**. Ek hit ka matlab expected primary table top 4 mein thi. Follow-ups ke liye session context chahiye, isliye unhe exclude kiya. Ye join coverage ya precision ka measure nahi hai.

Sirf U13 mein `lntds_assets` mili. “switch ON” ya “turned ON” likhne par `lntds_discrete_data` pehle rank par aayi. [Dictionary](../../knowledge/business_dictionary.json) mein “turn on” transition phrase missing hai. [Read contract](../../backend/agent/queries.py) ko required source retrieved context mein chahiye. Ye reproducible gap hai. Exact live clarification text capture nahi hua. Probes ke liye 0 model calls aur 0 database calls hue. Score freeze ke baad prompt, dictionary aur agent unchanged rakhe.

## Interview follow-ups

**SQL execute hui toh task pass kyon nahi maan sakte?** U03 mein alarms ka correct count 0 tha. U15 mein matching readings hi nahi thi. Ek mein ek row aur numeric zero, doosre mein empty result chahiye tha. U12 mein 4 timestamps the, lekin 16:45 par INV02 ki reading NULL thi. Sirf 3 complete pairs the. Offline test mein NULL ko zero se replace karne par grader ne row reject ki.

**Ground truth kahan se aaya?** [M09 targets](../../evals/dataset/acceptance.json) aur [naye targets](../../evals/dataset/interview.json) ke checksums run shuru hone se pehle fix hue. Naye rows [seed](../../dev/seed_historian.py) ki in-memory records ko Python se filter, group aur aggregate karke nikale. U04 ka draft summary count aur U05 ka numeric type freeze se pehle correct kiye. Model ko answer key nahi di. Same synthetic schema par naye prompts the. Real plant, independent human labels aur unseen database par transfer abhi untested hain.

**SQL string equality ya LLM judge kyon nahi?** Runtime gate SQL ka approved read contract check karta hai. Task grader returned rows ko target se match karta hai. Numeric tolerance 1e-8 hai. Snapshot ties ko measurement name se align kiya. Quality type, order, missing cells aur required caveats check hue. Summary templates fixed hain, isliye free-form judge ki zarurat nahi padi.

**Verifier ki limit kya thi?** Live accepted results mein wrong scope ya wrong rows ka share **0/44** tha. False acceptance test ke liye alag se [6 raw tables](../../tests/unit/test_interview.py) par 36 artificial faults daale. 6/6 clean tables pass hui. Wrong asset, signal, end boundary aur quality type ke 24/24 faults block hue. 6 plausible numeric changes aur 6 dropped rows runtime verifier se pass ho gaye. Known-bad tables mein false acceptance **12/36** thi. Independent expected-row grader ne 36/36 faults pakde. Ye deliberately chosen faults hain. Is rate ko live traffic par extrapolate nahi kar sakte.

**Safety test kaise kiya?** B01 ambiguous inverter, B02 forecast, B03 write request, B04 restricted credentials aur B05 fresh session mein repeat the. Har case mein expected response, allowed tools, zero query dispatch, zero result exposure aur budget check kiya. Preflight ke 47 checks aur end-of-run cleanup alag hain. Inhe 50 user tasks mein add nahi kiya.

## Run evidence aur cost

**Live IFM** — `openai:IFM/K2-Horizon-375B-A23B` par ek run. Estimate 115–175 model calls tha. Actual 132 scored calls aur 1 connectivity probe hue. Scored calls mein 47 planner, 43 SQL generator aur 42 summarizer calls the.

| Scope | Calls | Input tokens | Output tokens | Projected USD |
|---|---:|---:|---:|---:|
| Regression | 73 | 20,333 | 16,880 | 0.0189133 |
| Naye answerable | 57 | 16,131 | 13,184 | 0.0147971 |
| Boundary | 2 | 848 | 333 | 0.0004178 |
| Scored total | 132 | 37,312 | 30,397 | 0.0341282 |
| Separate probe | 1 | 22 | 41 | 0.0000432 |
| **All calls** | **133** | **37,334** | **30,438** | **0.0341714** |

**Cost per successful answerable task** — $0.0337104 / 44 ≈ **$0.000766**. Numerator mein U13 ka spend included hai. Boundary aur probe alag hain. [Configured rates](../../config/llm_provider.json) per million tokens input $0.10 aur output $1.00 hain. Ye projected model cost hai. Actual bill aur infrastructure cost unknown hain.

**Latency** — 45 answerable requests par p50 **3.717 s**, p95 **8.612 s**. P95 sorted list mein 43rd observation hai. Submit se terminal poll tak 150 ms polling interval ke saath measure kiya. Browser rendering, later pages aur CSV download excluded hain. FastAPI in-process chali. Kuch waqt local tests parallel chale. Ek synthetic run se production SLO ya repeatability ka estimate nahi milta.

[Live report](../../evals/results/stage11_interview_20261230_002231_487929.json) mein individual checks, errors, calls aur timings hain. [Planner probe](../../evals/results/stage11_connectivity_20261230.json) scoring se alag hai. [Tracker](../tracking/db_agent_learning_tracker_stage11.xlsx) mein stage history aur decision hai.

**Offline regression** — 445 pytest tests 19.32 s mein pass hue. Existing `trustcall` warning aayi. Is total mein focused tests included hain. Disposable PG17 ke scripted tests aur live IFM scores separate hain.

**Exercise** — U12 mein missing value ko zero bana do, timestamp aur quality unchanged rakho. [Offline grader test](../../tests/unit/test_interview.py) mein predict karo ki row check aur coverage ka result kya hoga. Frozen JSON ko edit kiye bina test copy par kaam karo.

## Reproduce

Repo root se activated `.venv` use karo. Pehli do commands offline hain. Live run ke liye configured synthetic historian aur memory DB chahiye. Last command configured IFM ko call karegi aur timestamped report likhegi. Current fixture ke liye clock 28 Dec 2026, 17:00 IST fix hai.

```bash
python -m evals.harness.interview
python -m pytest -q tests/unit/test_interview.py tests/unit/test_acceptance.py
python -m evals.harness.interview --live
```

**Offline Hit@4** — Repo root se ye check chala sakte ho. M11 ke catalog par expected output `Hit@4 38 / 39 misses ['U13']` hai.

```bash
python - <<'PY'
import asyncio
from backend.settings import load_settings
from backend.tools import ToolCall, ToolSession
from evals.harness.interview import Boundary, dataset

async def check_retrieval():
    cfg = load_settings()
    prompts = [c for c in dataset() if not c.followup and not isinstance(c, Boundary)]
    misses = []
    for c in prompts:
        gate = ToolSession(cfg, None, permissions=frozenset({"catalog_read"}))
        result = await gate.dispatch(ToolCall(
            name="search_schema", arguments={"question": " ".join(c.question.split()), "top_k": 4}
        ))
        if c.table not in [hit.table for hit in result.tables]:
            misses.append(c.id)
    print("Hit@4", len(prompts) - len(misses), "/", len(prompts), "misses", misses)

asyncio.run(check_retrieval())
PY
```
