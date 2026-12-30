# M10 · Verification aur bounded retries

**30 Dec 2026 IST · Assistant-executed · Offline fixtures aur disposable PostgreSQL 17**

Engineer ne poochha “List the times STATCOM01 switched ON yesterday.” Ek valid plan general events bhi laa sakta tha. Database un events ko sahi padh leta, par engineer ko har OFF → ON change ka time chahiye tha. A19 ke scripted test mein pehli proposal mein yahi galti daali. Scope check ne `transitions_scope_mismatch` diya. Doosri proposal ke baad agent ne pehle window se purani state aur phir window ki readings padhi. Verified answer mein 27 Dec ke 11:00 aur 06:00 IST aaye.

```text
route → retrieve → plan → ground → generate → validate_sql → execute → publish → summarize
                    ↺                 ↑___________|             |                    |
                  replan                 repair_sql       verify_result()       local fallback
```

Har retry isi request ke budget se aati hai. `execute` ke andar `verify_result()` pass hone par hi `publish` chalta hai. Direct SQL ko pehle validation aur phir runtime gate se guzarna hota hai. Successful verification ke baad bhi CSV cap par `partial` aur zero rows par `empty` aa sakta hai.

## Kaam aur pass conditions

| Role | Implementation aur deliverable | Pass condition | Real API calls est. | Actual |
|---|---|---|---:|---:|
| Verifier | [Plan](../../backend/agent/plan.py) ki explicit scope aur [result](../../backend/agent/verification.py) ki rows check karna | Wrong asset, signal, time, shape ya conflicting sample publish na ho | 0 | 0 |
| Recovery | [Graph](../../backend/agent/graph.py) mein `retry()` budgets check karta hai. Summary fallback existing facts use karta hai. | 2 replans, 3 repairs aur 8 model attempts ki limits ke andar recovery ya stop | 0 | 0 |
| Evaluation | [Scripted test](../../evals/harness/verification.py), [fixed targets](../../evals/dataset/acceptance.json) aur [tracker](../tracking/db_agent_learning_tracker_stage10.xlsx) | 25/25 cases, 4/4 expected recoveries, no leaked traces, cleanup aur regression pass | 0 | 0 |

## Decision kaise hota hai

| Evidence | Decision | Boundary |
|---|---|---|
| Invalid plan JSON ya explicit intent mismatch | `replan` | Planner ko fixed error code milta hai. Wrong proposal se historian lookup nahi hota. |
| Invalid generated SQL ya contract mismatch | `repair_sql` | Grounding fixed rehti hai. Replacement SQL ko preflight aur runtime `ToolSession.dispatch` dono pass karne hote hain. |
| Returned evidence mein mismatch | `stop` | Koi extra read, preview, CSV, summary ya memory save nahi hota. |
| Invalid summary selection, timeout ya exhausted summary budget | `fallback` | Verified table se Python facts render karta hai. Missing cells aur comparison coverage preserve hote hain. |
| Ambiguity, restricted direct SQL, tool denial ya planner/provider failure | Existing clarification, rejection ya failure | Requests automatically repeat nahi hoti. |

`execute_sql` tool ka success sirf read complete hona dikhata hai. `verify_result()` raw batches ko [schema](../../knowledge/schema.json) aur grounded read se match karta hai. Timestamp start included aur end excluded hai. Previous state strictly start se pehle chahiye. Last-N pivot se pehle asset ID, tag label aur unit consistency check hoti hai. `finish` phir comparison, transitions aur setpoint rules apply karta hai. Raw rows `execute` mein local rehti hain. `Answer.verification` aur `Answer.recoveries` internal hain. Browser response aur saved turns mein ye traces nahi jaate.

## 30 Dec 2026 · Simplified graph

Pehle graph alag `verify` aur `reflect` nodes chalata tha. Ab bina session ke normal path mein 9 steps hain. Invalid plan par `plan` aur rejected SQL draft par `generate` seedha dobara chalta hai, jab tak budget bacha ho. Audit ke liye `Recovery` sirf stage, action aur error code record karta hai. Budget khatam hone ki wajah `Answer.reason` mein milti hai.

[Naye replay](../../evals/results/stage10_verification_20261230.json) mein 25/25 cases aur 4/4 injected recoveries pass hue. Timing fields ko chhodkar dono JSON reports ke sabhi values match hue. 76 scripted replies, 27 SQL reads aur 0 real provider calls hue. Verification median 0.125 ms aur p95 2.418 ms tha. Ye ek local run ki timings hain.

**Regression** — 434 pytest tests 19.39 s mein pass hue. Ismein 25 cases ka replay included hai. Existing `trustcall` warning aayi. Tests ne confirm kiya ki model budget khatam hone par extra replan schedule nahi hota, summary fallback facts ek hi baar calculate karta hai aur rejected evidence par `publish` aur `remember` skip hote hain.

## 29 Dec 2026 · Original M10 evidence

[Run JSON](../../evals/results/stage10_verification_20261229.json) mein har case ka timing, calls, failed checks aur recovery decision hai. Script ko target intent aur operation, curated asset/signal mentions aur read contract diye gaye. SQL draft banane ke liye script trusted reference compiler use karti hai. PostgreSQL 17 ke do disposable servers par synthetic readings aur actual session storage use hue. FastAPI requests in-process ASGI se chali. Har case mein M09 ke 14 checks ke saath verification order, exact recovery aur trace privacy bhi check hui.

| Case | Deliberate fault | Expected aur observed recovery |
|---|---|---|
| A10 | Comparison ke liye asset inventory SQL | Ek repair aur ek execution. 4 timestamps mein 3 matched pairs. |
| A11 | Unknown summary fact | Local fallback ne 16:45 ki missing value ka caveat preserve kiya. |
| A19 | Switching ke liye events plan | Ek replan. Prior aur current reads se 2 ON transitions. |
| A20 | Setpoint comparison ke liye raw readings plan | Ek replan. 15:10, 15:05 aur 15:00 IST par setpoint measured power se neeche tha. |

**Regression** — Final run mein 433 pytest tests 19.41 s mein pass hue. Existing `trustcall` deprecation warning aayi. Is total mein [25 cases wala integration test](../../tests/integration/test_postgres.py) ek baar included hai. Pehla focused run sandbox mein asyncio par atka tha. Worker support wale run mein 115/115 pass hue. Separate offline accounting harness mein 8/8 checks pass hue.

Linked JSON pehle full run ka hai. Uske baad “How many times did the alarm for INV01 switch ON today?” ka test add kiya. Agent alarm aur equipment transition ke beech clarification maangta hai, bina historian read ke. Final run mein sabhi 25 cases ke outcomes, actions aur call counts same rahe.

**Scripted replay** — 25/25 cases pass, 4/4 faults recovered, 27 successful `execute_sql` reads aur 76 scripted replies. Test sessions, saved turns aur checkpoints cleanup ke baad zero the. Verification ka median 0.142 ms aur nearest-rank p95 2.184 ms tha, jismein result transformation included hai. Submit se HTTP poll tak median 219.839 ms aur p95 229.81 ms tha. Poll interval 150 ms tha. Real provider requests, billable model tokens aur provider cost zero the. Scripted replies ke token counts estimate nahi kiye.

[Graph tests](../../tests/unit/test_agent.py) mein chaar deliberately wrong status results par SQL tool successful tha. Chaaron par verification ne publication roki. CSV cache aur session history mein zero entries thi. Ek combined case mein 2 replans, 3 repairs aur summary fallback ke baad 8 scripted calls, 1 SQL read aur 1 saved turn tha. [Verifier tests](../../tests/unit/test_verification.py) wrong signal, timestamps, duplicates, invalid aggregate, prior state aur Pydantic bypass cases cover karte hain.

**Limits** — Direct SELECT par `structure_only` ka matlab validated table shape hai. SQL aggregate ke liye contract, cardinality aur scalar type check hote hain. Underlying readings dobara fetch karke arithmetic verify nahi hota. Scope rules kuch explicit English phrases cover karte hain. Ye run plant mappings, source truth, live model quality ya production latency establish nahi karta. [M09 live result](acceptance_eval.md) 24/25 hi hai. Original A20 provider failure unchanged hai.

## Reproduce

Activated virtualenv aur local PostgreSQL 17 binaries ke saath repository root se run karo. In commands mein live provider call zero hain.

```bash
python -m pytest -q tests/unit/test_verification.py tests/unit/test_agent.py
python -m pytest -q -s tests/integration/test_postgres.py::test_verification_replay
python -m pytest -q
```

**Exercise** — [Prior-state test](../../tests/unit/test_verification.py) mein 09:59:59 ko 10:00:00 karo. Run se pehle predict karo ki `prior_window_mismatch` kyon aana chahiye aur usi timestamp ko main read mein accept kyon karna chahiye.
