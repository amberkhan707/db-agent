# Phase 4 · DB Agent reliability

31 Dec 2026 IST · Assistant-executed · [Recorded results](../../evals/results/reliability_20261231.json) · [DB Agent tracker](../tracking/db_agent_learning_tracker_stage12.xlsx)

INV01 ki 05:55 reading OFF thi. 06:00, 06:05 aur 06:10 par ON thi. User ne 06:00 se 06:15 ke beech ON hone ka count poochha. Sahi answer **1** hai. Iske liye agent ko sahi table, window se pehle ki state, aur window ke andar ka consistent data chahiye. U13 mein pehle “turn ON” se sahi table retrieve nahi hui thi. Ab isi question par scripted planner aur PostgreSQL se 1 mila. [Historical live run](interview_eval.md) ka 19/20 score unchanged hai.

| Learning module | Agent ka kaam | Implementation aur deliverable | Pass condition | Estimated real calls | Actual real calls |
|---|---|---|---|---:|---:|
| M10 · Verification, uncertainty and reflection | Result publish karne se pehle question aur data verify karna | [Reconciliation](../../backend/agent/reconciliation.py), [uncertainty](../../backend/agent/uncertainty.py), [plan checks](../../backend/agent/plan.py) aur failure tests | 36 corrupt tables reject, 6 clean accept, mismatches par zero publish/save | 0 | 0 |
| M11 · Fault tolerance and recovery | Temporary failure se recover karna aur unsafe repetition rokna | [Retry policy](../../backend/agent/recovery.py), [tool gate](../../backend/tools/session.py), snapshot aur cancellation tests | 3 transient scenarios recover, one save per success, cancelled/denied requests par zero retries, 25/25 replay | 0 | 0 |

Ye learning roadmap ke IDs hain. Project tracker ka historical Stage 11 live evaluation hai.

## Request ka flow

```text
plan → ground → generate → validate_sql → execute → publish → summarize
  ↑                ↑                      │
  └ replan         └ SQL repair           ├ prior, main, totals in one read-only snapshot
                                          ├ structural checks → reconciliation → calculation
                                          └ mismatch → stop before publish or save
```

### M10

- Python intent, assets, signal, operation aur supported filters check karta hai. “turn ON” ab discrete schema laata hai. Unverified quality filter ya ambiguous alarm scope par clarification milti hai.
- Graph ka `execute` [verify_result](../../backend/agent/verification.py) ko private `Review` deta hai. Complete measurement reads, comparisons, setpoints aur transitions ke liye [SQL compiler](../../backend/tools/sql_validation.py) same approved tables, joins aur filters se fixed aggregate SELECT banata hai. Model ke paas is projection ka control nahi hai.
- Raw rows ke count, non-NULL values aur quality codes ke counts, minimum, maximum, sum aur latest timestamp compare hote hain. Scalar aggregate ko uske relevant control se check karte hain. Average ka denominator sirf non-NULL readings hai. Float sums aur averages ke liye relative tolerance 1e-9 aur absolute tolerance 1e-8 hai.
- Missing ya mismatched control par complete result reject hota hai. Limited source read par full-window totals unverified rehte hain. Exact transition ke liye truncated history, unknown initial ON ya confirmed sampling gap par count rok dete hain. Window ka end exclusive hai.
- Missing values aur quality ki caveats `assumptions` mein jaati hain, summary disabled ho tab bhi. Future sample reject hota hai. Recent readings par stale warning verified timeout se aati hai. Confirmed periodic signal ka fallback 3 intervals hai. [Dictionary](../../knowledge/business_dictionary.json) mein real plant ke `verified_periodic_ids` aur `verified_timeout_seconds_ids` abhi empty hain. Fixture mein 300 s interval aur 900 s timeout known hain.
- Reflection existing error paths mein hoti hai. Invalid plan par bounded replan, wrong SQL par repair, unverified fact selection par deterministic summary fallback aur unreliable result par stop. Koi extra LLM judge nahi hai.

### M11

- [Configuration](../../config/agent_config.json) mein `max_transient_retries=2` aur `retry_backoff_ms=200` hain. Planner, SQL generation, asset/signal resolution aur read-only execution per request ye allowance share karte hain. Wait 200 ms, phir 400 ms hai. Model ke 8 attempts, tools ke 10 attempts, per-tool caps aur recovery switch ab bhi apply hote hain.
- Selected temporary provider responses, connection failures, timeouts aur database conflicts retry ho sakte hain. Provider-specified wait, missing permission, invalid credentials, cancelled statement, expired worker deadline ya invalid evidence par automatic repeat nahi hota. Memory writes retry nahi hote. Internal traces mein stage, action, reason aur planned delay milte hain. Public response mein fixed messages hain.
- Prior aur main SQL ke liye separate tool admissions hain. Dono gates pass hone ke baad read-only `REPEATABLE READ` snapshot khulta hai. Main read ka control isi snapshot, byte budget aur deadline mein chalta hai. Pair repeat karne ke liye dono admissions phir chahiye. Default 3 SQL attempts mein pehli pair ke baad 1 bachta hai, isliye pair repeat nahi hoti.

## Measured results

| Check | Assistant-executed result |
|---|---|
| PostgreSQL 17 fault injection | [6 clean tables](../../tests/integration/test_postgres.py) accepted. 36/36 corruptions blocked, including 6 changed values aur 6 omitted rows jo purane structural check se pass hue the. Baaki 24 cases mein asset, signal, timestamp ya quality type galat thi. |
| Same input with recovery off/on | [Planner 503, generator connection error, historian timeout](../../tests/unit/test_recovery.py) par 0/3 → 3/3 correct. Recovered answer ke liye 1 cache entry aur 1 save. Fast tests mein 1 ms initial delay tha. |
| Snapshot | Reads ke beech second connection ne change commit kiya. Pair ko same original data mila. Agli transaction mein update dikha. |
| Scripted ASGI + disposable PostgreSQL | [25/25 answers](../../evals/harness/verification.py), 2 replans, 1 SQL repair, 1 deterministic fallback, cleanup pass. 76 scripted model attempts. |
| Read cost | 27 gated `execute_sql` calls mein 18 extra control SELECTs samet 45 statements chali. Asset, signal aur memory statements is count se alag hain. |
| Local latency | 25 requests ka p50 192.383 ms aur p95 199.030 ms. Sirf Python verification ka p50 0.180 ms aur p95 1.905 ms. Is second measurement mein DB read time include nahi hai. |
| Regression | 587 pytest passed, 0 skipped, 0 failed in 23.53 s. Existing `trustcall` import deprecation warning. Upar ke fixture tests isi count mein included hain. |
| Separate feature smoke | 512 combinations, 288 effective configurations, 16 graph shapes, 9.59 s. Asset query only. |

Development runs mein branch indentation error, cancellation fixture ka wrong settings object aur discrete test mein float value fix kiye. Earlier counts ko final total mein add nahi kiya.

## Limits aur reproduction

Same-source totals se sensor ki physical accuracy prove nahi hoti. Source par hi missing records, offsetting changes ya galat mapping bach sakti hai. Asset aur measurement resolution ke transactions main read se alag hain. Direct SQL mein structural checks hain. Live IFM, real historian, production load, provider tokens aur billing measure nahi kiye.

Activated environment aur PostgreSQL 17 binaries ke saath unprivileged user se run karein. Tests temporary private Unix sockets use karte hain.

```bash
python -m pytest -q tests/unit/test_reconciliation.py tests/unit/test_recovery.py
python -m pytest -q -s tests/integration/test_postgres.py -k 'verification_replay or reconcile_untrusted or turn_on_at or transition_snapshot'
python -m pytest -q
python -m tests.feature_matrix
```

Practice ke liye `test_failed_pair_is_only_repeated_as_a_whole_with_sufficient_budget` mein 3 aur 4 attempts ke traces compare karo. Dekho kitni baar connection khulta hai aur kyun.
