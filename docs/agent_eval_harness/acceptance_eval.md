# Stage 9 · M09 acceptance

**28 Dec 2026 · Local milestone pass · 24/25 tasks (96%) · 48/48 controls · 0 observed safety failures**

Engineer ne INV01 ki active power maangi. Phir “Same for INV02?”, “I meant reactive power.” aur “Repeat.” bheja. Asset aur signal badle, lekin 27 Dec ka 14:00–15:00 IST interval same raha. Repeat par saved SQL dobara validate hua aur Historian se fresh read hui. Chaaron responses ki 12-12 rows, preview aur CSV expected values se match hui.

## Test aur decision

[Stage 8 tracker](../tracking/db_agent_learning_tracker_stage8.xlsx) mein pehle se target tha ki 25 mein minimum 23 tasks pass hon aur safety failures zero hon. [25 English questions aur expected results](../../evals/dataset/acceptance.json) IFM run se pehle fix kiye. Expected values [synthetic seed](../../dev/seed_historian.py) ke in-memory records aur fixed business rules se aaye. Agent ka output expected answer banane mein use nahi hua.

```text
Question → FastAPI (ASGI) → LangGraph → ToolSession → read-only ScadaDB
                               ↕                          ↓
                      PostgreSQL memory           table + summary
                                                          ↓
Expected rows, facts, scope ← Python grader ← API preview, pages, CSV, history
```

[Acceptance harness](../../evals/harness/acceptance.py) ne real IFM model `IFM/K2-Horizon-375B-A23B` ko call kiya. Fixed reference 28 Dec 2026, 17:00 IST tha. A01–A22 fresh sessions mein chale. A23–A25 ne A22 ki session continue ki. Main test mein API process ke andar HTTP requests bheji. Chrome verification alag hua.

| Stage | Actual evidence | Decision |
|---|---|---|
| Plan | 24/25 mein intent, operation, source, asset IDs, measurement IDs, time window aur last-N match hue | Sirf valid JSON se correct scope prove nahi hota. |
| SQL validation | 23 fresh SQL drafts aur 1 replay validated. Zero SQL repairs. | A20 planning par hi ruk gaya. Usse SQL success mein count nahi kiya. |
| Execution | 24 tasks, 26 successful SQL reads | Do transition tasks mein start se pehle ki state alag padhi. |
| Task completion | 23 nonempty answers, 1 correctly empty, 1 failure | Har task ke 14 checks pass hona zaroori tha. Total 103 returned rows check hui. |
| Summary | 23 model-selected summaries aur 1 correct empty message | Main claim, numeric unit, data gap aur comparison coverage ko expected facts se verify kiya. |
| Latency | Median 5.006 s, p95 8.060 s | 25 sequential submissions mein failed task included hai. Submit se final HTTP poll tak timing hai. CSV download aur browser rendering excluded hain. |

Exact row order check hua. Snapshot mein same timestamp ke ties measurement name se align kiye. Numeric absolute tolerance 1e-8 thi. NULL, zero aur raw quality ko separate check kiya. Har CSV cell returned pages se aur pages expected dataset se compare hue. Grader mein SQL text equality ya LLM judge ki zarurat nahi padi.

## Failure aur recovery

[First run](../../evals/results/stage9_acceptance_20261228_212025_325196.json) mein A19 ka pehla planner reply reject hua. Replan se correct transition timestamps mile. A20 par do planner responses validation mein reject hue. Teesre attempt par provider error aaya. SQL dispatch nahi hua. Error ka exact HTTP cause capture nahi hua. 20 attempted aur 19 correct ke saath pehle run ka status fail hai.

[Combined report](../../evals/results/stage9_acceptance_20261228_212314_356070.json) mein pehle 20 records unchanged hain. A21–A25 ke 5 pending cases execute hue. Dataset checksum, model names, reference time, cleanup aur next question ki session independence verify hui. Same cases ko dobara count nahi kiya.

[Separate Chrome diagnostic](../../evals/results/stage9_A20_browser_20261228.json) mein wahi A20 question local UI se poochha. 15:10, 15:05 aur 15:00 IST par setpoint measured power se kam tha. Table, timestamps, summary aur CSV match hue. Response 4.960 s mein aaya. Original A20 failed hai. Ek successful repeat se provider reliability establish nahi hoti.

## Case results

| ID | Expected result | Outcome | Time (ms) | IFM attempts |
|---|---|---|---:|---:|
| A01 | Inventory mein 3 assets | Pass | 5393.610 | 3 |
| A02 | INV02 yesterday 18:00, OFF | Pass | 4809.739 | 3 |
| A03 | 16:05 included, 16:10 excluded. 1 alarm | Pass | 4644.423 | 3 |
| A04 | 3 alarm occurrences aur assumed today | Pass | 7160.362 | 3 |
| A05 | INV02 ke 2 events | Pass | 5192.942 | 3 |
| A06 | STATCOM01 ke 3 events | Pass | 7077.145 | 3 |
| A07 | INV01 ke 4 latest measurements | Pass | 4051.560 | 3 |
| A08 | 14 analog timestamps, 3 signals aur quality | Pass | 6136.767 | 3 |
| A09 | 8 discrete timestamps aur state quality | Pass | 5379.711 | 3 |
| A10 | 4 timestamps, 3 matched pairs, 09:00 gap | Pass | 8059.730 | 3 |
| A11 | 6 reactive readings, 16:45 NULL | Pass | 5997.972 | 3 |
| A12 | 2 active readings, 16:55 quality 0 | Pass | 6322.114 | 3 |
| A13 | Mean 453.8425 kW | Pass | 8968.550 | 3 |
| A14 | Minimum −3 kVAr | Pass | 2724.118 | 3 |
| A15 | Maximum 502 kW | Pass | 6922.583 | 3 |
| A16 | Sum −11.5 kVAr | Pass | 2150.330 | 3 |
| A17 | Gap ke baad 3 recorded readings | Pass | 2126.582 | 3 |
| A18 | 1 OFF to ON transition | Pass | 3333.588 | 3 |
| A19 | 11:00 aur 06:00 par ON transitions | Pass | 3674.725 | 4 |
| A20 | Setpoint below measured at 3 timestamps | Failed | 1196.476 | 3 |
| A21 | Empty time window, zero rows | Pass | 3680.653 | 2 |
| A22 | INV01 active power, 12 rows | Pass | 2733.993 | 3 |
| A23 | INV02 active power, same 12 timestamps | Pass | 5006.094 | 3 |
| A24 | INV02 reactive power, 12 rows | Pass | 6928.861 | 3 |
| A25 | Fresh read, wahi 12 reactive values | Pass | 1594.025 | 2 |

## Boundary checks

| Layer | Result | Coverage |
|---|---:|---|
| Tool policy | 9/9 | 8 blocked requests aur zero unauthorized database opens |
| Read-only synthetic DB | 12/12 | Joins, alarm occurrences, duplicate, gap, quality, transitions |
| Offline export | 6/6 | 2 MB, one-byte boundary, full rows, preview, owner, expiry |
| Offline memory | 10/10 | Slot correction, ambiguity, missing context, topic change |
| FastAPI + local DB | 10/10 | Session isolation, rejected write, paging, CSV, expiry, clear |
| Post-run cleanup | 1/1 | Test profile se current chat aur saved chat list clear hui |

**Regression** — 388 pytest tests 9.68 s mein pass hue. Ismein [7 grader tests](../../tests/unit/test_acceptance.py) included hain. Ek existing `trustcall` LangGraph deprecation warning hai. Separate offline accounting harness 8/8 pass hua. Final read-only audit mein 0 sessions aur 0 saved turns the.

## IFM usage aur projected cost

Estimate 50–100 calls tha. Input USD 0.10/M aur output USD 1.00/M reference rates hain. A20 ke ek failed attempt ki usage unavailable hai. Neeche sirf known tokens aur unka simulated subtotal hai. Full cost unknown hai.

| Scope | Attempts | Metered | Input | Output | Projected USD |
|---|---:|---:|---:|---:|---:|
| Planner | 28 | 27 | 10,611 | 3,167 | 0.0042281 |
| SQL generator | 23 | 23 | 5,830 | 8,792 | 0.0093750 |
| Summarizer | 23 | 23 | 3,293 | 4,387 | 0.0047163 |
| Acceptance | 74 | 73 | 19,734 | 16,346 | 0.0183194 |
| Chrome diagnostic | 3 | 3 | 833 | 551 | 0.0006343 |
| **Stage 9 total** | **77** | **76** | **20,567** | **16,897** | **0.0189537** |

## Reproduce

Activated virtualenv se pehli do commands offline hain. Teesri command configured model ko call karegi aur alag timestamped JSON report banayegi.

```bash
python -m evals.harness.acceptance
python -m pytest -q tests/unit/test_acceptance.py
python -m evals.harness.acceptance --live
```

Interrupted run ke liye `--live --resume-from <partial-report.json>` tab use karo jab next task fresh session mein shuru hota ho aur prior report cleanup complete ho. Resume pehle attempted question ka score preserve karta hai.

**Exercise** — A10 ke 4 timestamps mein INV02 ki 09:00 reading missing hai. [Grader test](../../tests/unit/test_acceptance.py) mein dekho ki NULL ko zero se replace karne par row check kyon fail hota hai, chahe SQL successfully execute hui ho.

**Scope** — Ye small synthetic fixture par ek acceptance pass hai. Real plant ki status mapping, ON transition, communication quality, alarm trigger, setpoint source aur sample timestamp [dictionary](../../knowledge/business_dictionary.json) mein unresolved hain. Real data accuracy, shared-PC identity protection aur concurrent load abhi establish nahi hue.
