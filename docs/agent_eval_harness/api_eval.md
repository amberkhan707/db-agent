# Stage 8 · FastAPI aur session checks

**28 Dec 2026 · Assistant-executed · FastAPI ASGI, synthetic ScadaDB aur live IFM**

Engineer ne INV01 ka reactive power poochha. Uske baad “What about INV02?” aaya. Dono requests mein API ne pehle 10 rows dikhayi, phir page 2 par 2 aur mili. Download ke 12 records ke timestamp, asset, measurement aur value independently check kiye. Doosre session mein pehle user ka result handle dene par access reject hua.

```text
Allowed local UI → session + strict input check → 202 + job ID
                                           ↓
                     Agent.ask → LangGraph → ToolSession → Historian
                                           ↓
          Status poll ← progress or public answer → result ID
                                           ↓
             Session check → owner-bound page or CSV
```

## Contract aur decisions

| Problem | Options | Decision aur reason |
|---|---|---|
| Long query | Blocking response, polling, streaming | Short submit request aur status polling choose kiya. Existing UI ka request pattern similar hai. Stop aur reconnect independent requests se handle kar sakte hain. Streaming latency compare nahi ki. |
| Session | Browser storage ya HttpOnly cookie | Random key ko HttpOnly, SameSite Strict cookie mein rakha. Model aur JSON body session decide nahi karte. Local HTTP loopback ke liye configured hai. |
| Result ownership | Sirf result ID ya result ID plus verified session | Har status, page aur download se pehle session check. Missing aur wrong-owner results dono 404 return karte hain. |
| Idle lock | Har poll par activity update ya passive check | Poll aur history refresh idle clock extend nahi karte. 15 minutes inactivity par 423. Expired session par 401. 7-day cleanup Stage 7 ki tarah next session access par hota hai. |
| Stop | Client request disconnect ya explicit backend cancellation | Agent task cancel hota hai. Published temporary CSV discard hoti hai. Memory commit shuru hone ke baad Stop reject hota hai. Already dispatched synchronous model call worker thread mein finish ho sakti hai aur cost aa sakti hai. |
| Limits | Single process, bounded jobs | Ek active job per session, 12 active jobs total, maximum 128 job records. Single Uvicorn worker temporary cache own karta hai. 12-user load test pending hai. |

### HTTP interface

[FastAPI implementation](../../backend/api.py) mein health aur CORS preflight ke alawa requests par `X-DB-Agent: 1` header chahiye. Browser port 8888 se same local host ke API port 8889 par credentials ke saath directly request karta hai. CORS mein configured UI origin allow hai. Query aur page ke POST JSON strict hain. Session commands aur Stop empty body lete hain.

| Method aur route | Kaam |
|---|---|
| `GET /api/health` | Agent initialized hai ya nahi, fixture flag aur idle limit |
| `POST /api/session` | Naya session aur public current chat ID. Purani chats isi browser profile ke saath linked hain. |
| `GET /api/sessions` | Isi profile ke unexpired chat IDs aur titles, latest saved message pehle |
| `POST /api/sessions/{chat_id}/select` | Browser scope verify karke existing chat resume karo. Doosre profile ya missing chat ke liye 404. |
| `GET /api/conversation` | Latest 100 saved turns, available job references aur active job |
| `POST /api/session/resume` | Existing key se idle chat resume |
| `DELETE /api/session` | Current session, checkpoints aur local result handles clear |
| `POST /api/queries` | English question ya allowed SQL, 2,048 character limit |
| `GET /api/queries/{id}` | Progress ya final answer with preview |
| `POST /api/queries/{id}/cancel` | Running request stop |
| `POST /api/results/{handle}/page` | Retained rows par filter, sort aur paging |
| `GET /api/results/{handle}/csv` | Original retrieved CSV within 2,000,000 bytes |

### Recents update

`db_agent_browser` private HttpOnly cookie hai. `db_agent_session` current chat ka selector hai. Memory binding mein historian, fixture mode aur browser credential ka scope use hota hai. UI `X-DB-Chat` header mein expected selection bhejti hai. Agar doosre tab ne active chat badal di toh mismatched request ko 409 milta hai. [Recents evaluation aur shared PC limitations](services_eval.md) mein current flow documented hai.

## Measured evidence

**Pass conditions** — Correct asset aur values, preview aur full CSV consistent, cross-session access zero, rejected write, expired result unavailable aur saved history intact.

[Live harness](../../evals/harness/api.py) ne FastAPI ko process ke andar ASGI se call kiya. Fixture reference 28 Dec 2026, 17:00 IST tha. Model `IFM/K2-Horizon-375B-A23B` tha.

| Case | Observed result | End-to-end ms |
|---|---|---:|
| INV01, 27 Dec 22:00–23:00 IST | 12/12 rows matched, 5 progress states observed | 5,684.578 |
| Same window, INV02 follow-up | 12/12 rows matched, 5 progress states observed | 6,149.776 |
| Direct SQL | 2,958 rows. Preview 10. Filtered 1,479 rows mein page 2 ke 10 records CSV se match hue. | 232.230 |

**2/2 natural-language cases aur 10/10 HTTP checks pass.** Result expiry ko harness ki controlled clock se 1,800 seconds advance karke verify kiya. Actual 30-minute wait nahi hua. Browser ke through service integration ka [separate evidence](services_eval.md) hai.

Estimate 5–10 IFM calls tha. Provider tokens par reference rates USD 0.10/M input aur USD 1.00/M output apply kiye.

| Purpose | Calls | Input | Output | Projected USD |
|---|---:|---:|---:|---:|
| Planner | 2 | 796 | 188 | 0.0002676 |
| SQL generator | 2 | 524 | 611 | 0.0006634 |
| Summarizer | 2 | 338 | 524 | 0.0005578 |
| **Total** | **6** | **1,658** | **1,323** | **0.0014888** |

Simulated cost hai. Actual invoice evaluate nahi kiya. Initial API regression mein **376 pytest tests pass in 8.16 s**. Independent UI aur CORS tests ke baad latest count [service evaluation](services_eval.md) mein hai. LangMem dependency `trustcall` ka LangGraph deprecation warning abhi hai. Scripted agent aur [mid-summary cancellation test](../../tests/unit/test_agent.py) actual IFM cancellation measure nahi karte.

```bash
python -m pytest -q tests/unit/test_api.py
python -m evals.harness.api
python -m evals.harness.api --live
```

Harness ki dono commands local configured DBs se connect karti hain. Sirf `--live` IFM questions run karta hai. [Recorded metrics](../../evals/results/stage8_api_20261228.json) · [API tests](../../tests/unit/test_api.py)
