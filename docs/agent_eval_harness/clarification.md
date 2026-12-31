# Feature 10 · Conditional human clarification

31 Dec 2026 IST · Phase 4 · M12, M01 · [Measured evidence](../../evals/results/clarification_20261231.json) · [Tracker](../tracking/db_agent_learning_tracker_stage12.xlsx)

Engineer ne poochha “Show power readings of the inverter today from 06:00 to 06:15”. Fixture mein do inverters hain. Engineer ne **INV02** choose kiya. Ab agent ne usi asset ke mapped signals dikhaye. **Reactive power** choose karne par 06:00, 06:05 aur 06:10 ki teen readings mili. Asset aur time range dobara type nahi karne pade. Dono choices ke beech historian ki final data query nahi chali.

| Role | Implementation aur deliverable | Pass condition | Estimated real model calls for tests | Actual |
|---|---|---|---:|---:|
| Context, plan aur mapping ka ambiguity resolve karna | Typed prompt, session checkpoint, UI options, CLI/API reply aur guarded resume | 3/3 tasks mein expected rows. 4 pauses aur 4 rejected replies par zero `execute_sql`. Clear requests par zero extra human steps | 0 | 0 |

## Naya route

```text
New question → route → recall → retrieve → plan → ground → generate
                         │                   │       │         ↓
                 unclear reference       missing   ambiguous   validate_sql
                         │               field     mapping     ↓
                         └───────────────────┴───────┘         ToolSession.dispatch
                                             ↓                 ↓
                                  save pending turn           execute + verify_result
                                  return clarification        ↓
                                  worker free                 publish → summarize
                                             ↓
User reply → route → recall → same chat, prompt ID, revision, allowed answer
                               ├─ invalid → reject, no data query
                               ├─ recall / plan → retrieve → plan → ground
                               └─ ground → check_plan → retrieve → ground
```

Diagram session-enabled natural-language path dikhata hai. [Full graph](../architecture_and_issues.md#workflow) mein greeting, direct SQL, feature flags aur retries bhi hain. Har successful resume normal SQL checks se guzarta hai. Koi approval, review ya feedback step add nahi hua.

## Decisions

| Stage | Human ko kab poochhenge | Reply ke baad |
|---|---|---|
| `recall` | Same asset ya signal se multiple equally matching requests milen toh model selection se pehle options dikhte hain. Unresolved reference par bhi up to 3 edited options milte hain, jaise original request par “yesterday” laga kar. | Chuna hua effective question fresh plan se guzarta hai. Explicit order aur plain repeats ka existing path hai. Purani SQL options mein nahi aati. Usable history zero ho toh full question maangte hain. |
| `plan` | Asset ya signal missing hai, ya competing measurements / aggregates hain. “Power dikhao” bhi planning tak pahunchta hai. | Python ek field edit karta hai. Updated question se schema aur plan dobara check hote hain. Explicit signal planner ne miss kiya toh bounded replan hota hai. |
| `ground` | Asset, measurement, time window ya recent count clear nahi hai. | Checked plan ko corrected text ke against validate karke fresh schema aur mapping resolve karte hain. Selected ID badalne par stop. Original request clock se relative dates resolve hoti hain. Freshness current clock se check hoti hai. |

- **Pause** ke liye existing PostgreSQL turn aur checkpoint use kiye. [Pending](../../backend/util/clarification.py) mein stage, field, choices, revision aur original clock rehte hain. Open connection, running coroutine, result rows ya draft SQL save nahi karte. Existing turn JSON mein optional field hai. Schema migration nahi chahiye.
- **Resume** ek nayi request hai. [Graph](../../backend/agent/graph.py) aur [reply validation](../../backend/agent/clarification.py) sirf latest saved prompt ko accept karte hain. Har request par existing tool/model budgets apply hote hain. Invalid reply par user correct option retry kar sakta hai. Clear chat ya session expiry se pending state bhi chali jaati hai.
- **Technical stops** mein provider failure, malformed recall output, incomplete resolver metadata aur required schema ka missing hona shamil hain. User in checks ko override nahi kar sakta. Partial results aur evidence verification ka existing flow continue hota hai.

## Use

[Browser](../../ui/pages/chat.js) mein option choose karo ya short reply type karo. Independent question ke liye **Ask a new question** use karo. Reload par latest pending prompt wapas aata hai. [API](../../backend/api.py) mein same chat se `POST /api/queries` ka JSON body `{"question":"INV02","reply_to":"<clarification.id>"}` hai. History ka purana prompt reply ke liye valid nahi rehta.

[CLI](../../backend/agent/__main__.py) mein same private `--session-file` ke saath `--reply-to` ko response ka `clarification.id` do. Existing simple slot follow-ups jaise `INV02` bhi supported hain. Explicit ID se stale selection detect hoti hai. Memory ya follow-ups off hon toh next request mein complete question do. Unsupported scopes aur complex edits ke liye bhi full restatement lag sakta hai.

## Verification

Assistant-executed, offline fixtures. [PostgreSQL test](../../tests/integration/test_postgres.py) mein real session storage aur synthetic historian ke saath 11 HTTP requests chali. Planner aur recall scripted the. SQL generator aur summarizer off the.

| Check | Result |
|---|---|
| Task completion | 3/3 requests ke expected results. INV02 reactive power, INV01 active power aur previous INV02 request ka yesterday version. Har answer mein 3 rows. |
| Gating | 4 pauses aur 4 rejects par 0 `execute_sql`. Wrong session, unknown option, superseded prompt aur already answered prompt block hue. Resolver metadata reads alag hain. |
| Cost aur latency | 5 scripted model calls. Dono ground replies par 0 planner calls. 11 mixed requests ka `Agent.ask` median 57.762 ms. Human wait, polling aur network excluded. |
| [Chrome](../../evals/harness/clarification.py) | Scripted API ke saath 6/6 checks. Options, mobile reload, click, typed input, new question aur JS error check. |
| [Unit tests](../../tests/unit/test_clarification.py) aur regression | 612 passed, 0 failed, 0 skipped in 24.86 s. 192 focused tests included. Existing trustcall import warning. Separate asset smoke mein 512 combinations, 288 effective configs, 16 graph shapes in 9.77 s. |

Sandbox mein pehla worker run timeout hua. Us attempt ko counts mein include nahi kiya. Live IFM, local GGUF, plant traffic, human wait, model accuracy delta, provider tokens aur invoice measure nahi kiye. Historical scores unchanged hain.

### Reproduce

Activated environment, PostgreSQL 17 binaries aur unprivileged Linux user chahiye. Browser check ke liye Playwright aur Chrome use hue.

```bash
python -m pytest -qs tests/unit/test_clarification.py tests/unit/test_recall.py tests/unit/test_routing.py tests/unit/test_agent.py tests/integration/test_postgres.py::test_conditional_clarification_api
python -m pytest -q
python -m tests.feature_matrix
python -m evals.harness.clarification
```

**Practice** · PostgreSQL test mein pehle asset prompt ki ID ko signal select karte waqt reuse karo. Trace mein `route → recall` ke baad rejection aur zero data reads verify karo. Phir current ID se sahi teen readings check karo.
