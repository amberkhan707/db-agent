# Stage 7 · Persistent session memory

**28 Dec 2026 · Assistant-executed · LangGraph, LangMem, PostgreSQL 17 aur live IFM**

Engineer ne poochha “Show reactive power of INV01 between 10 and 11 PM on 2026-12-27”. Agla sawaal tha “What about INV02?” Naya agent instance bana kar bhi INV02 ke liye wahi 12 timestamps mile. “No, I meant INV01” se asset correct hua. “Run that again” par agent ne INV01 ki query dobara verify aur execute ki. Doosre session mein “What about INV02?” par agent ne full question maanga.

## Architecture

```text
Private session key → host binds thread to historian + fixture mode
                              ↓
             ToolSession → manage_memory(load)
                              ↓
            Last committed turn → English follow-up resolution
                              ↓
         Retrieve → plan → ground → SQL validation → ToolSession → fresh read
                              ↓
              Preview, CSV and summary in temporary memory
                              ↓
            ToolSession → manage_memory(save) → one transaction
                         ├─ LangMem / AsyncPostgresStore → typed turn
                         ├─ AsyncPostgresSaver → turn ID + revision
                         └─ db_agent_sessions → head, revision and expiry
```

[Graph](../../backend/agent/graph.py) mein recall routing se pehle hota hai. Answer ya useful clarification milne ke baad remember chalta hai. [Memory tool](../../backend/tools/memory.py) same [ToolSession](../../backend/tools/session.py) gate se dispatch hota hai. Permission `memory_only` hai. Per question maximum 2 memory calls hain, overall 10 tool attempts ke andar. Thread aur write content trusted host bind karta hai.

**Data boundary** — `ScadaDB` port 5432 par read-only hai. `db_agent_state` port 5435 par writable hai. LangMem mein question, resolved question, asset mentions, signal, IST date, status, fixed message, direct-SQL flag aur verified SQL store hote hain. Clarification ka SQL null hota hai. Result rows, CSV, computed summary, raw model replies aur session key persist nahi hote. Direct SQL history mein “SQL query” dikhta hai.

## Decisions

| Problem | Options | Decision aur reason |
|---|---|---|
| Context recall | Full transcript, embeddings, exact session lookup | Last committed turn ka exact lookup. Follow-up ka scope ek session hai. Embeddings ki zarurat in cases mein nahi padi. |
| Correction | LLM rewrite ya limited deterministic edits | [English slot edits](../../backend/agent/followup.py) ek baar mein asset, signal, date, period, last-N ya aggregation update karte hain. Ambiguous multi-asset replacement par clarification. Edited request normal planning aur validation se guzarti hai. |
| Repeat | Cached rows ya fresh query | Generated SQL ko current grounded read ke against check karte hain. Mismatch par bounded repair. Direct SQL repeat bhi read-only gate se guzarta hai. Fresh result ke liye har baar Historian read hota hai. |
| Persistence | Full graph snapshot ya compact turn pointer | Explicit turn-end checkpoint mein sirf turn ID aur revision ke channels hain. LangMem typed record aur checkpoint same transaction mein commit hote hain. Beech mein interrupted graph restart karna scope mein nahi hai. |
| Concurrency | Last write wins ya revision check | Revision mismatch par stale answer discard hota hai. PostgreSQL row lock sirf memory transaction tak rehta hai. Model wait ke dauran lock hold nahi hota. |
| Expiry | Periodic timer ya next-access cleanup | User choice ke mutabik next session access par expired data delete hota hai. Koi timer install nahi kiya. |

Ye design choices hain. Alternate approaches ka latency ya quality A/B experiment nahi chalaya.

## Acceptance aur observed metrics

Pass ke liye same-session asset aur time range correct rehne chahiye, repeat par fresh query chalni chahiye, doosre session mein zero context leak aur zero SQL execution hone chahiye. Checkpoints mein zero result rows aur clear ke baad zero private records hone chahiye.

**Live IFM + synthetic ScadaDB** · Reference 28 Dec 2026, 17:00 IST · `IFM/K2-Horizon-375B-A23B`. Memory evaluation mein summarizer disabled tha. Har answered turn ke liye timestamp, asset ID, measurement ID aur saari 12 expected values independently compare ki gayi.

| Case | Expected aur observed | SQL executions | End-to-end ms | Memory ms |
|---|---|---:|---:|---:|
| Initial | INV01, 12 readings | 1 | 2,637.211 | 81.746 |
| Other session | Clarification, 0 LLM calls | 0 | 41.750 | 34.581 |
| Fresh agent follow-up | INV02, same time window | 1 | 2,221.049 | 79.627 |
| Correction | INV01 restored | 1 | 1,923.105 | 75.473 |
| Repeat | INV01, SQL generator skipped | 1 | 610.575 | 74.647 |

**5/5 cases aur 7/7 lifecycle checks pass hue.** Chaar answered turns ki median latency 2,072.077 ms thi. Per-turn memory load aur save ka combined median 77.55 ms tha. Ismein connection checks bhi included hain. Ye single local run hai. Is sample se general production accuracy ya concurrency capacity establish nahi hoti.

| Evidence | Observed |
|---|---|
| Live memory audit | Clear se pehle 4 turns, 4 checkpoints, 1 session registry entry aur zero checkpoint blobs/writes. Verified field allowlist mein raw results aur bearer key absent the. |
| Explicit clear | Turns, checkpoints aur registry counts zero hue. Old key reject hui aur current agent ka cached download revoke hua. |
| Cross-process CLI | Naye process se repeat par 3 fixture assets mile. History mein SQL aur asset rows absent the. Key file mode `0600` verify hua. |
| Offline harness | 10/10 checks pass. Asset, signal, time, date, correction, missing asset, independent topic aur ambiguity cases included hain. |
| Disposable PostgreSQL 17 | Same revision ke do concurrent saves mein 1 commit aur 1 conflict. Forced checkpoint failure par LangMem insert rollback hua. |
| Idle aur retention | Disposable DB mein timestamps adjust kiye. 15 min par idle lock, explicit resume, 7-day expiry aur doosre session ke next access par targeted deletion verify ki. Real 7-day wait nahi hua. |
| Scripted graph | Changed rows repeat par fresh mili. Stale SQL revalidated hui. Ambiguous asset clarification resolve hui. Failed, restricted aur greeting turns ne context overwrite nahi kiya. |
| Regression | 359 pytest tests pass in 7.96 s. Accounting 8/8, tool safety 20/20, retrieval aur CSV harness pass. Ye separate checks hain. |

### Calls aur projected cost

Estimate 5–15 calls tha. Actual usage provider se li gayi. Simulated rate input USD 0.10/M aur output USD 1.00/M hai.

| Purpose | Calls | Input tokens | Output tokens | Projected USD |
|---|---:|---:|---:|---:|
| Planner | 4 | 1,592 | 396 | 0.0005552 |
| SQL generator | 3 | 786 | 1,445 | 0.0015236 |
| Memory rewrite / embedding | 0 | 0 | 0 | 0 |
| **Total** | **7** | **2,378** | **1,841** | **0.0020788** |

**Failures aur dependencies** — Initial LangMem import mein `orjson` missing tha. [pyproject.toml](../../pyproject.toml) mein dependency add ki aur import verify kiya. Initial focused suite mein 187 pass aur 1 failure tha. Purana test 5 enabled tools expect karta tha. Ab woh 6 tools ke saath memory permission aur attempts bhi check karta hai. Final suite mein `trustcall` ka deprecated LangGraph `Send` import warning hai. LangGraph 2 upgrade se pehle dependency compatibility dobara check karni hogi.

## Session lifecycle aur limitations

- Session creation ke 7 din baad access block hota hai. Agar koi request nahi aati toh expired records next session access tak disk par reh sakte hain. Idle lock 15 minutes ka hai. Resume original expiry extend nahi karta.
- History command latest 100 saved turns dikhata hai. Reasoning sirf latest saved turn use karti hai. Single-slot English follow-ups ke liye tested patterns hain. Multiple changes ke liye complete question do. Date missing ho toh successful calendar query ka IST day anchor hota hai. Relative duration repeat par current clock se resolve hoti hai.
- Plain CLI question stateless hai. Session ke liye private key file explicitly select karo. Jiske paas file hai woh session resume kar sakta hai. Shared Ubuntu account par same OS user ke beech file permissions personal identity verify nahi karti. Browser isolation aur authentication ka assessment pending hai.
- Memory load fail ho toh dependent request rukti hai. Save unavailable ho toh answer ke saath warning aati hai. Aise case mein agla sawaal complete likho. Session conflict par stale result discard hota hai.
- Clear permanent session history aur current agent ka temporary cache hataata hai. User ki already downloaded CSV disk par rehti hai. Old key file invalid ho jaati hai. Naye session ke liye naya filename lo.

## Local exercise

Activated virtualenv se project root mein run karo. Local memory schema setup complete hai. Naye environment mein pehle `python -m backend.agent --setup-memory` chala sakte ho. Natural-language commands real IFM calls karengi.

```bash
python -m backend.agent --fixture --new-session --session-file demo.session "Show reactive power of INV01 between 10 and 11 PM on 2026-12-27"
python -m backend.agent --fixture --session-file demo.session "What about INV02?"
python -m backend.agent --fixture --session-file demo.session "No, I meant INV01"
python -m backend.agent --fixture --session-file demo.session "Run that again"
python -m backend.agent --fixture --session-file demo.session --history
```

History mein last do resolved questions compare karo. Dono INV01 ke hone chahiye. Agar session idle ho toh `--resume` use karo. Exercise complete hone par sirf apna demo session clear karo.

```bash
python -m backend.agent --fixture --session-file demo.session --clear-session
python -m evals.harness.memory
```

Live re-evaluation ke liye `python -m evals.harness.memory --live` temporary sessions banata hai aur end par clear karta hai.

[Recorded metrics](../../evals/results/stage7_memory_20261228.json) · [Harness](../../evals/harness/memory.py) · [Memory tests](../../tests/unit/test_memory.py) · [Graph tests](../../tests/unit/test_agent.py) · [PostgreSQL integration](../../tests/integration/test_postgres.py)
