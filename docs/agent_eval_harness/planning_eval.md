# Stage 5 · LangGraph planning aur clarification

**28 Dec 2026 · Assistant-executed · Local ScadaDB + live IFM**

“STATCOM kitni baar ON hua?” mein 109 ON samples ka matlab 109 switches nahi hai. Pehle asset aur signal verify karna hai. Phir window se pehle ki state chahiye. Test mein 05:55 par state OFF thi aur 06:00 se 17:00 tak 2 OFF → ON changes mile.

## Flow

```text
English question
  ├─ greeting / out of scope → fixed reply
  ├─ supplied SQL → validation → runtime gate → read-only execution
  └─ catalog retrieval → planner → check plan → resolve assets and measurements
                            ↑          │               ├─ ambiguous → ask user
                            └─ replan ─┘               └─ verified → read contract
                                                                  ↓
                      repair ← validation ← SQL generation ←──────┘
                                    ↓
                             ToolSession → PostgreSQL → answer checks
```

[Graph](../../backend/agent/graph.py) har request ke liye fresh state aur ek ToolSession banata hai. Progress mein sirf step names aate hain. Koi memory checkpoint ya result persistence nahi hai. [Planner contract](../../backend/agent/plan.py) intent, asset mentions, signal aur operation accept karta hai. Dates, limits aur IDs Python ya database se aate hain.

| Decision | Kya evaluate kiya | Result aur reason |
|---|---|---|
| Explicit planning | 10 English questions, 1 IFM planner call per question | 10 plans execution tak pahuche. ReAct ka comparative benchmark nahi chalaya. Explicit steps se failing stage identify kar sakte hain. |
| Clarification | Ambiguous alias, unconfirmed status source, missing signal, opposite comparison, unclear date | Local controlled tests mein unresolved input par agent ruka. Clarification ek English question return karti hai. Follow-up memory Stage 7 mein aayegi. |
| Replanning | Malformed JSON, duplicate keys, invented asset aur wrong operation | Invalid plan correct ho sakta hai. 2 replans ke baad agent stop karta hai. |
| Runtime policy | Approved fields ke andar wrong date, ID aur operator | Changed meaning wali SQL database se pehle block hui. Same check dispatch par bhi hota hai. |
| Budgets | Per question 8 model calls, 10 tool attempts, 2 replans, 3 SQL repairs | Global budget pehle exhaust ho toh further calls stop. Preflight attempt charge nahi karta. SQL execution ka alag limit 3 hai. |
| Failure handling | Provider failure, truncated model reply, incomplete reads, missing prior state | Provider failure par model usage unknown rehta hai. Partial history se derived count ya comparison publish nahi hota. |

**Replan aur repair mein farak** — Replan intention ya structured plan ko correct karta hai. SQL repair mein verified plan fixed rehta hai. Database timeout par blind retry nahi hota. Real run mein replan aur repair ki zarurat 0 baar padi. Recovery tests ke model replies scripted the.

## Time aur business assumptions

- Missing date par current IST day assume aur disclose hota hai. Named dayparts dictionary se aate hain. Window start included aur end excluded hai. “Since morning” mein current instant include hota hai.
- Supported forms mein ISO date, today, yesterday, explicit clock ranges, dayparts aur recent minutes/hours hain. Multiple ranges ya unsupported time expressions par clarification aa sakti hai.
- Raw readings mein record timestamp use hota hai. Alarm count occurrence rows se nikalta hai. Last N analog samples ke liye distinct timestamps aur measurement columns use hote hain.
- `--fixture` local ScadaDB ke synthetic status, running aur active power setpoint conventions enable karta hai. CLI ka clock real hai. Sirf eval harness ka reference 28 Dec 2026, 17:00 IST fixed hai.
- Real plant ke 6 Stage 2 terms ka domain sign-off pending hai. Normal mode default equipment status ko silently resolve nahi karta. Agent arbitrary business filters, har time expression aur unrestricted SQL constructs cover nahi karta.

## Local run

Repository root mein activated Python 3.12 virtualenv se run karo. Natural-language examples configured IFM ko call karenge.

```bash
python -m backend.agent --fixture "How many times were alarms triggered between 4 and 5 PM on 2026-12-28?"
python -m backend.agent --fixture "Compare active power of Inverter1 and inverter 2 on 2026-12-28 in the morning"
python -m backend.agent --fixture "SELECT count(*) AS assets FROM lntds_assets"
python -m pytest -q tests/unit/test_agent.py
```

CLI maximum 10 preview rows dikhata hai. Generated SQL aur raw provider replies public output mein nahi aate. CSV, summary aur final result presentation Stage 6 ke scope mein hain.

**Exercise** — [Offline tests](../../tests/unit/test_agent.py) mein `test_repeated_sql_failure_and_global_budget` dekho. Pehle predict karo ki 1 planner call aur continually invalid SQL ke saath kitne model calls honge. Phir max_llm_calls 2 wala assertion compare karo.

[SQL generation, answer checks aur cost](sql_generation_eval.md)
