# Stage 5 · SQL generation, validation aur repair

**Result** — Live IFM aur local synthetic PostgreSQL par 10/10 first drafts validated, 10/10 tasks executed aur 10/10 defined answer checks pass hue. SQL validity target ≥95% tha. Ye 10 development cases hain. Stage 9 ka 25-question acceptance run baaki hai.

## Kya test kiya

[Harness](../../evals/harness/planning.py) ne 8 user examples aur 2 extra questions use kiye. Q05 mein explicitly 27 Dec diya kyunki fixture 28 Dec 17:00 par end hota hai. [Pilot Q01–Q02](../../evals/results/stage5_pilot_20261228.json) aur [Q03–Q10](../../evals/results/stage5_remaining_20261228.json) disjoint batches the. [Combined evidence](../../evals/results/stage5_planning_20261228.json) mein inhi 10 cases ko ek baar count kiya.

| ID | Check | Observed |
|---|---|---|
| Q01 | Inverter 1 status | SYN_ON at 06:00 |
| Q02 | 16:00–17:00 alarm occurrences | 3 |
| Q03 | Asset inventory | 3 expected IDs |
| Q04 | Inverter 2 latest analog data | 50 distinct times, 3 signals, 1 NULL |
| Q05 | INV01 reactive power 22:00–23:00 | 12 five-minute values match |
| Q06 | Morning comparison | 72 timestamps, 71 complete pairs, 09:00 gap preserved |
| Q07 | STATCOM ON transitions | 2 |
| Q08 | Setpoint below measured active power | 33 expected timestamps |
| Q09 | Average reactive power | 12 reference readings ka mean match |
| Q10 | Previous day's general events | 8 |

Tests har answer ki listed properties check karte hain. Q04 aur Q06 mein shape, time aur gaps check hue. Har numerical cell independently verify nahi hua.

## Architecture decision

[Read contract](../../backend/agent/queries.py) business plan se exact source, projections, joins, filters, order aur limit define karta hai. SQL generator ko structured contract milta hai. Model SQL text likhta hai. [ToolSession](../../backend/tools/session.py) candidate aur deterministic reference dono ko PostgreSQL parser se compile karta hai. Canonical statement, bound parameters aur scalar types match hone chahiye. Model ko result rows ya database credentials nahi milte.

- **Tradeoff** — Valid alternative SQL bhi reject ho sakti hai agar projection ya filter order contract se alag hai. Current approach approved query families tak limited hai. Free-form text-to-SQL, ReAct aur deterministic-only rendering ka head-to-head benchmark nahi hua.
- **Recovery** — [Disposable PG17 test](../../tests/integration/test_postgres.py) mein scripted generator ne pehle ID 45 propose ki jab grounded ID 44 thi. Wrong draft block hui. Ek repair ke baad sahi query ek baar execute hui aur 501 expected rows mili. Live IFM repair success rate unmeasured hai.
- **Boundaries** — Timestamp pivot, exact-time comparison, transitions aur setpoint filtering Python mein bounded reads par hote hain. Required input truncate hone par derivation fail hoti hai. Transition predecessor aur window alag read-only tool calls hain. Actively changing data par dono ek shared snapshot guarantee nahi karte.

## Actual usage aur simulated cost

Model `IFM/K2-Horizon-375B-A23B`, temperature 0. Estimated 10–20 model calls, actual 20. Simulated input rate USD 0.10 per million aur output rate USD 1.00 per million tha.

| Purpose | Calls | Input tokens | Output tokens | Projected USD |
|---|---:|---:|---:|---:|
| Planner | 10 | 3,851 | 1,221 | 0.0016061 |
| SQL generator | 10 | 2,523 | 3,401 | 0.0036533 |
| **Total** | **20** | **6,374** | **4,622** | **0.0052594** |

Median per-question latency **2,077.653 ms** thi, agent initialization excluded. Cost reference rates se calculate hua hai. Provider billing aur infrastructure cost measure nahi kiye.

## Verification

Live batches ke baad additional time, direction aur partial-result guards add hue. In guards ko offline regression mein verify kiya. Saare 10 reference intents, real PostgreSQL repair aur direct CLI SELECT pass hue. IFM batches repeat nahi kiye. Full suite mein **276 unique pytest tests in 6.45 s** pass hue. Accounting 8/8, Stage 3 harness 20/20 aur Stage 4 retrieval separately pass hue.

Pehla offline smoke test sandbox mein asyncio worker wait par hang hua. Same test sandbox ke bahar pass hua. Final tests bhi worker aur local PostgreSQL socket access ke saath run hue.

```bash
python -m pytest -q
python -m evals.harness.planning --live --cases Q02 Q07
python -m evals.harness.planning --live
```

Dono live commands real provider calls karte hain. Sirf required subset ya full run choose karo. Harness results stdout par JSON mein deta hai. Stored reports automatically overwrite nahi hote.
