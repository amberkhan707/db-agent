# DB Agent · Architecture, problems aur root causes

**31 Dec 2026 IST** · Local Ubuntu project · M01–M12 · [Question routing](agent_eval_harness/question_routing.md) · [Text recall](agent_eval_harness/text_recall.md) · [Feature 10 · Human clarification](agent_eval_harness/clarification.md) · [M14-A1 · Prompt injection](agent_eval_harness/prompt_injection.md)

[Workflow](#workflow) · [6 tools](#tools) · [10 nodes](#nodes) · [Problems aur root causes](#problems) · [Open gaps](#gaps) · [Code map aur tests](#code)

## Interview mein kahan se shuru karun?

Engineer ne poochha “How many times did INV01 turn ON today from 06:00 to 06:15?” Seed mein 05:55 par OFF tha. Phir 06:00, 06:05 aur 06:10 par ON tha. Teen ON samples mein sirf **ek OFF → ON change** hua.

M11 mein planner ne `transitions` sahi pehchana. Retrieval ne sirf `lntds_assets` di. Required `lntds_discrete_data` missing thi, isliye grounding par clarification aayi. SQL chali hi nahi. Is example se samajh aata hai ki **45/45 intent matches**, **44/44 dispatched tasks mein successful SQL** aur **44/45 completed tasks** ek saath kaise possible hain.

**31 Dec ka update** · [Phase 4 reliability checks](agent_eval_harness/reliability.md) mein isi U13 phrasing par scripted planner aur PostgreSQL se 1 transition mila. Same snapshot ke control totals ke saath 36/36 injected corruptions reject hui. [Original M11 live IFM score](agent_eval_harness/interview_eval.md) preserved hai. Real plant ke business meanings ab bhi confirm karne hain.

<a id="workflow"></a>
## Workflow

Neeche default settings ka flow hai. [M12 switches](../config/features.json) se active nodes, tools aur dependencies change hote hain. Effective list ke liye `python -m backend.main --features` chalao.

```text
Browser → UI :8888 → FastAPI :8889 → Jobs ─┐
CLI ────────────────────────────────────────┴→ Agent.ask(question)
                                                  ↓
                                    Shared workflow + fresh _Run

START → route (raw question)
          ├─ greeting / unrelated / restricted → fixed reply → END
          ├─ reply_to → recall → verify latest prompt + apply one edit
          │                        ├─ invalid → reject
          │                        ├─ reference or plan edit → retrieve → plan → ground
          │                        └─ checked ground edit → retrieve → ground
          └─ database / follow-up → [recall if session]
                                       ├─ direct SQL → validate_sql
                                       └─ retrieve → plan ↺ → ground
                                                               ├─ saved SQL → validate_sql
                                                               └─ generate → validate_sql

recall / plan / ground → actionable ambiguity → remember pending turn → wait for next request

validate_sql ─┬─ repairable draft → generate (bounded)
              ├─ rejected → END
              └─ approved → execute (read + verify_result) → publish → [summarize] → END

After graph → [remember eligible session turn] → Answer → public response
```

`verify_result()` execute ke andar hai. Publish par empty ya partial result milne se summary skip ho sakti hai. Scope ambiguous ho toh clarification, invalid evidence ho toh stop. Save ke waqt session badal gayi ho toh stale result discard hota hai.

[M14-A1](agent_eval_harness/prompt_injection.md) mein existing nodes par Python checks lage hain. Natural-language input router model se pehle check hota hai. Follow-up candidates, clarification replies, effective question aur selected metadata par bhi checks hain. Direct SQL apne AST validator aur runtime gate se guzarti hai. Event descriptions table cells rehti hain. Summarizer ko calculated facts milte hain.

Feature 10 mein [session checkpoint](../backend/tools/memory_contract.py) par ek pending question save hota hai. Waiting ke dauran worker free hai. Agli request par [reply validation](../backend/agent/clarification.py) se original scope restore hota hai. Session aur follow-ups enabled hone chahiye. Agar history mein usable reference hi nahi hai toh full question chahiye. Human approval, uncertainty review aur feedback nodes add nahi hue.

- **Shared** — Ek `Agent` par config, approved knowledge, model clients, compiled graph aur temporary result store rehte hain.
- **Per question** — `State` mein effective question, prior topics, schema context, plan, grounded read, SQL candidate aur error code hain. `_Run` mein owner, current time, session binding, private evidence, tool aur model budgets hain. LangGraph runtime har invocation ko uska apna `_Run` deta hai.
- **Data** — Historian `ScadaDB` par read-only access. Alag `db_agent_state` mein session metadata, verified SQL aur checkpoints. Rows, CSV aur summary session history mein persist nahi hote. Preview aur download current API process ki memory mein owner se bound hain.

<a id="tools"></a>
## Agent ke 6 tools

[Fixed registry](../backend/tools/registry.py) aur [current tool config](../config/tools_config.json) mein **6 registered, 6 enabled** hain. Current workflow inmein se **5** ko call kar sakta hai. Ek request par total **10 dispatch attempts** ki limit hai. Individual limits ka sum total budget nahi hai.

| # | Tool | Kaam | Permission | Max attempts | Kahan use hota hai |
|---:|---|---|---|---:|---|
| 1 | `search_schema` | Approved catalog se top 4 relevant tables, fields aur join hints | `catalog_read` | 2 | `retrieve` |
| 2 | `resolve_asset` | Mention ko exact asset ID, alias aur type se match karna | `historian_read` | 2 | `ground` |
| 3 | `resolve_measurement` | Usi asset ka signal ID, type, unit aur discrete state mapping verify karna | `historian_read` | 2 | `ground` |
| 4 | `lookup_values` | Approved column ki maximum 25 distinct, ordered, non-NULL values | `historian_read` | 2 | Registered helper. Current graph mein direct caller nahi hai. |
| 5 | `execute_sql` | Approved query se bounded rows aur applicable measurement totals | `historian_read` | 3 | Previous state aur main read ke gates alag hain. Ek snapshot mein main read ke saath fixed control SELECT bhi chal sakta hai. |
| 6 | `manage_memory` | Session open, check, load, save, history, recent, resume, clear | `memory_only` | 2 | `recall`, browser greeting ka revision check, post-graph save aur alag session commands |

`ToolSession.preflight()` free validation hai. Har actual call `ToolSession.dispatch()` par permissions, budget, arguments aur applicable SQL contract dobara check karti hai. Session management ke alag API commands apna memory-only gate use karte hain. Planner, SQL generator aur summarizer ke saath `route` aur `recall` independently local GGUF ya IFM planner client use kar sakte hain. LangMem ka internal writer `manage_memory` ke andar use hota hai.

<a id="nodes"></a>
## Graph ke 10 registered nodes

[GRAPH_NODES aur _build_workflow](../backend/agent/graph.py) actual node registration dikhate hain. Normal nonempty natural-language query bina session 9 nodes aur session ke saath 10 nodes visit karti hai. Retry par same node dobara visit hota hai.

| # | Node | Input se kya banta hai | Failure ya branch |
|---:|---|---|---|
| 1 | `route` | Raw question ka intent. Model ko previous history nahi milti | Greeting aur unrelated topic ka direct reply. Restricted requests block hote hain |
| 2 | `recall` | Session revision, maximum 3 matching questions aur pending reply check | Ambiguous reference par edited options. Stale reply reject |
| 3 | `retrieve` | Question se approved schema context | No match par unsupported |
| 4 | `plan` | LLM ka typed `Plan` aur explicit intent checks | Invalid plan par max 2 replans |
| 5 | `ground` | Time window, asset IDs, signals aur exact `Read` contract | Human selection par fresh resolution. Conflicting metadata ya missing required source par stop. |
| 6 | `generate` | Read contract se SQL draft | Invalid reply par same grounded read se repair |
| 7 | `validate_sql` | Free preflight, SQL structure aur generated query ka contract match | Direct invalid SQL reject. Recoverable model mistake par max 3 SQL repairs. |
| 8 | `execute` | Runtime gate, optional prior read, main read, result verification aur calculation | Evidence reject hone par publication aur save dono rukte hain |
| 9 | `publish` | Bounded table, 10-row preview aur CSV handle | Empty, partial, ya complete row fit na hone par failure |
| 10 | `summarize` | Python facts se model-selected ya deterministic summary | Invalid selection ya model failure par local fallback |

**Counting rule** — `START` aur `END` LangGraph markers hain. `remember` post-graph action hai, isliye [progress labels](../backend/jobs.py) 11 hain. `retry()`, `verify_result()` aur `resolve_signals()` helpers hain. Separate reflection node nahi hai. Ek question mein 8 model attempts ka shared budget hai. Temporary failures par [RetryPolicy](../backend/agent/recovery.py) existing budgets ke andar maximum 2 extra attempts schedule karti hai. Pehle 200 ms aur phir 400 ms wait hota hai.

<a id="problems"></a>
## Problems aur root causes

[Tracker ke Run history](tracking/db_agent_learning_tracker_stage11.xlsx) mein E01–E23 entries hain. Kuch entries successful follow-ups hain. Neeche unke original IDs preserve kiye hain. Tables mein **observed failure**, **controlled test** aur **open limitation** ko alag rakha hai. Jahan underlying cause record nahi hua, wahan guess nahi kiya.

### M01–M03 · Setup, data aur tool safety

| Evidence | Problem kahan dikhi | Root cause ya available evidence | Kya hua aur current status |
|---|---|---|---|
| E01 · [Install](agent_eval_harness/foundation_eval.md) | Package installation blocked | Sandbox mein package registry resolve nahi hui | Approved install ke baad `pip check` pass |
| E02 · [Factory](agent_eval_harness/llm_eval.md) | Optional sibling adapter import fail | `pydantic-settings` missing tha | Dev dependency add hui. Offline construction pass. |
| E03 · [PG17](agent_eval_harness/database_eval.md) | Temporary database start nahi hua | Sandbox ne private Unix socket bind deny kiya | Allowed private sockets par dono disposable servers pass |
| E04 · [SDK test](agent_eval_harness/llm_eval.md) | Test ne fixture hostname resolve karna chaha | Mock installed SDK ke actual HTTP client par nahi laga tha | Correct interception par request aur reply tests pass. Zero IFM calls. |
| E05–E06 · [DB setup](agent_eval_harness/database_eval.md) | Initial DB check preflight par ruka. Memory port select karna pada. | `HISTORIAN_DB_USER` missing tha. 5433/5434 existing clusters ke ports the. | Restricted roles aur local config ke baad historian 5432, memory 5435 aur planner probe pass |
| M02 · [Catalog](agent_eval_harness/database_metadata_eval.md) | Full schema model ko dene par sensitive fields bhi aa sakte the | 246 tables, 2,535 columns. Asset master mein credentials bhi the. | 17 tables ke 114 approved columns. Four sensitive probes denied. Real data exposure observe nahi hua. |
| M02 · [Schema drift](agent_eval_harness/database_metadata_eval.md) | Reference schema aur DB ke types, lengths aur export fields alag the | Full inventory mein 49 representation/precision aur 4 length differences. Export ke 2 event fields live schema mein absent. Drift ka origin unknown. | Approved fields par material differences 0. Extra fields exclude kiye. |
| E07 · [Joins](agent_eval_harness/database_metadata_eval.md) | Event → asset relationship check reject hua | Event asset ID varchar(255), master ID varchar(64). Validator same width maang raha tha. | Exact varchar equality allowed, truncation disabled. Business relationship abhi candidate hai. |
| M02 · [Actual source](../evals/results/stage2_metadata_20261228.json) | Actual readings par answer validate nahi hua | Snapshot par 17/17 tables empty, history hypertables mein zero chunks. Data absent kyon tha, unknown. | Synthetic fixture local testing ke liye hai. Plant validation open. |
| M02 · [User export](agent_eval_harness/database_metadata_eval.md) | Master aur history joins fail hue | 20 readings ke 19 distinct measurement IDs ka 0/20 match. Sirf 1/20 asset match. File mein linked sample absent tha. | Database integrity failure conclude nahi kar sakte. Matching anonymized extract chahiye. |
| E08 · [Seed](agent_eval_harness/synthetic_data_eval.md) | First dry run insert se pehle ruk gaya | Address `127.0.0.1/32` ko bare loopback string se compare kiya | PostgreSQL `host()` se exact address check. Rollback verify hua, phir approved insert hua. |
| M03 · [Synthetic data](agent_eval_harness/synthetic_data_eval.md) | Latest-500 metadata sample mein earlier duplicate nahi dikha | Bounded observation window ke bahar deliberately conflicting sample tha | Dedicated fixture check ne conflict pakda. 09:00 gap, 16:45 NULL aur quality 0 bhi separate fixtures hain. |
| M03 · [Runtime test](agent_eval_harness/tool_eval.md) | 8 concurrent preflights pass hue, SQL budget 3 tha | Preflight call reserve ya charge nahi karta | Runtime lock aur recheck par 3 reads, 5 denials. 10 malformed attempts ke baad session exhausted. |
| M03 · [SQL tests](agent_eval_harness/sql_validation_eval.md) | Valid-looking SELECT forbidden column filter ya unapproved join use kar sakti hai | Syntax aur field permission independent hain | PostgreSQL AST, allowlist aur bound parameters. 8/8 denial cases blocked, zero unauthorized opens. |

### M04–M06 · Retrieval, planning, SQL aur answers

| Evidence | Problem kahan dikhi | Root cause ya available evidence | Kya hua aur current status |
|---|---|---|---|
| M04 · [Search](agent_eval_harness/schema_retrieval_eval.md) | Keyword baseline ko sirf 25/58 required references mile | Business vocabulary aur literal field/table names ka overlap kam tha | Reviewed phrases aur ranking use hui. K=3 par 54/58, K=4 par 58/58. Ye development set hai. |
| M04 · [Ranking](../evals/results/stage4_schema_initial_20261228.json) | Initial suggestions mein 21/79 extra references the | Generic asset mention type table bhi le aata tha. Specific unit/history phrases ko priority chahiye thi. | Refinement ke baad 7/65 extra rahe. Real status source pending. |
| M04 · [Asset](agent_eval_harness/asset_resolution_eval.md) | Alias ambiguity aur INV1 vs INV10 ka risk | Spelling aur number variations par substring unsafe ho sakta hai | Exact and normalized lookup, collision par no selection. Fixture 13/13. Scan >2,000 rows par incomplete. |
| M04 · [Signal](agent_eval_harness/measurement_resolution_eval.md) | Same `running` naam, INV02 aur STATCOM par alag signal IDs | Global name asset-specific type, mapping aur unit prove nahi karta | Asset-specific lookup, contradictory mapping par abstain. Fixture 15/15, max 500 rows per query. |
| E09 · [Graph smoke](agent_eval_harness/sql_generation_eval.md) | Offline smoke test wait par atka | Sandbox mein asyncio worker completion nahi mili. Lower-level cause unknown. | Interrupted attempt exclude kiya. Worker support wale run mein pass. |
| M05 · [Planning tests](agent_eval_harness/planning_eval.md) | Invalid JSON, repeated keys, invented assets aur wrong operation | Typed reply bhi explicit scope miss kar sakta hai | Strict decode, mention/scope checks, limited replans. Ambiguity par clarification. |
| M05 · [SQL repair test](agent_eval_harness/sql_generation_eval.md) | Draft mein grounded ID 44 ki jagah ID 45 thi | Scripted generator ki deliberate mistake. Field allowed tha, filter wrong tha. | Contract mismatch se DB se pehle block. Ek repair, ek read, 501 expected rows. |
| M05 · [Transitions](agent_eval_harness/sql_validation_eval.md) | 109 ON readings ko switch count maana ja sakta tha | ON state multiple timestamps par repeat hoti hai. Window se pehle ki state bhi chahiye. | Fixture mein previous OFF se 2 changes. Unknown prior aur first ON par unsupported count publish nahi hota. |
| M05–06 · [Result shape](agent_eval_harness/results_eval.md) | Last 50 rows aur 50 timestamps alag. Oldest timestamp cut ho sakta hai. | Ek timestamp par multiple signals hain. Read cap group ke beech aa sakta hai. | Exact pivot, uncertain oldest group drop, insufficient history par partial ya stop |
| E10 · [PG export](agent_eval_harness/results_eval.md) | Export test setup mein insert fail hua | Mandatory `event_type` fixture se missing tha | Fixture mein 533 add kiya. 6,000 events ka capped export pass. |
| E11 · [CLI filter](agent_eval_harness/results_eval.md) | CLI aur expected page mismatch | Test ne exact `INV01` assume kiya. Synthetic ID `SYN_INV01` thi. | Case-insensitive substring se 1,479 matches. Page 2 independently CSV se verify hua. |
| M06 · [CSV](agent_eval_harness/results_eval.md) | JSON payload size se exported file size predict nahi hoti | Quoting aur UTF-8 se encoded bytes badalte hain | Actual CSV bytes count. 2,000,000-byte cap par sirf complete rows. Too-wide first row par clear failure. |
| M06 · [Summary](agent_eval_harness/summary_eval.md) | 72 timestamps ko 72 matched pairs batane ka risk | INV02 par missing observation se sirf 71 complete pairs the | Python facts aur mandatory missing/coverage caveats. Invalid selection par deterministic fallback. |
| M06–11 · [Empty vs zero](agent_eval_harness/interview_eval.md) | Zero count, NULL aur empty result ka meaning alag hai | U03 numeric count 0, U15 zero rows, U12 mein 4 timestamps par 3 complete pairs | Frozen grader shape, scalar type, values aur caveats check karta hai. NULL ko 0 karne wala offline test reject hua. |

### M07–M08 · Memory, API aur browser

| Evidence | Problem kahan dikhi | Root cause ya available evidence | Kya hua aur current status |
|---|---|---|---|
| E12 · [LangMem](agent_eval_harness/memory_eval.md) | `pip check` pass, actual import fail | Runtime import mein `orjson` missing tha | [pyproject.toml](../pyproject.toml) mein dependency add karke import verify kiya |
| E13 · [Memory policy](agent_eval_harness/memory_eval.md) | Initial suite 187 pass aur 1 failure | Test 5 enabled tools expect kar raha tha. `manage_memory` sixth tool ban chuka tha. | Test ne 6 tools, `memory_only` aur 2 attempts check kiye |
| M07 · [Concurrent save test](agent_eval_harness/memory_eval.md) | Do stale saves overwrite kar sakte the. Partial checkpoint ka bhi risk tha. | Same revision par concurrent requests aur forced checkpoint failure | One commit, one conflict. Failed checkpoint par turn rollback. Stale preview discard. |
| M07 · [Follow-up test](agent_eval_harness/memory_eval.md) | Repeat stale rows dikha sakta tha ya context doosri chat se aa sakta tha | Prior SQL aur prior result ka lifecycle alag hai. Follow-up ke liye session scope chahiye. | Latest relevant turn, date anchor, SQL revalidation, fresh read. Fresh session mein clarification. |
| M07–11 · [Dependency](agent_eval_harness/memory_eval.md) | Test suite mein deprecation warning | `trustcall` deprecated `langgraph.constants.Send` import karta hai | Open compatibility issue. Upgrade se pehle dependency retest chahiye. |
| E14 · [Web startup](agent_eval_harness/services_eval.md) | Nginx first check fail | Installed Nginx 1.18 ne `-e` option accept nahi kiya | Flag hatakar historical service checks 10/10. Current UI Python se serve hoti hai. |
| E15–E16 · [Ports](agent_eval_harness/services_eval.md) | UI 8080 aur API 8000 available nahi the | Existing services ports use kar rahi thi | Isolated ports par checks hue. Current [defaults](../config/services.env) 8888 aur 8889 hain. |
| E17 · [Browser recheck](agent_eval_harness/services_eval.md) | 5–10 API calls ka estimate cross hua | Same 2 questions API aur Chrome se independently run kiye | 6 + 6 = 12 model calls. Unique prompts 2 hi the. |
| M08 · [Recents](agent_eval_harness/services_eval.md) | New chat ke baad purani chat select nahi hoti thi | Single active cookie replace hoti thi | Browser credential aur chat selector alag hue. Recents, select, clear aur restart restore test hue. |
| E18 · [History harness](agent_eval_harness/services_eval.md) | First browser harness par `AttributeError` | `APIRequestContext` ko browser context ki tarah call kiya | Client call correct ki. 20/20 checks pass. |
| M08 · [Reconnect](agent_eval_harness/api_eval.md) | Restart ke baad transcript tha, old CSV expire thi | Chat PostgreSQL mein hai. Result handle aur CSV process RAM mein hain. | UI expiry clearly dikhati hai. Same data ke liye fresh request chahiye. |
| M08 · [Stop](agent_eval_harness/api_eval.md) | Cancel ke baad bhi model call finish ho sakti hai | Already dispatched sync provider call worker thread mein chal rahi hoti hai | Task cancel aur temporary preview discard tested. Save shuru hone ke baad Stop unavailable. Provider billing unknown. |

### M09–M11 · Live failures aur verification

| Evidence | Problem kahan dikhi | Root cause ya available evidence | Kya hua aur current status |
|---|---|---|---|
| M09 A19 · [Live trace](../evals/results/stage9_acceptance_20261228_212025_325196.json) | First planner reply reject hua | `invalid_json` recorded hai. Exact invalid field ya syntax saved nahi hai. | Replan se correct 11:00 aur 06:00 transitions mile. Task pass. |
| E19 · [M09 A20](agent_eval_harness/acceptance_eval.md) | Setpoint question par provider error. First run 19/20 par ruka. | First 2 planning attempts `invalid_json`, third `provider_error`. HTTP cause aur failed attempt usage unknown. SQL dispatch 0. | A21–A25 resume hue. Original **24/25**. Chrome recheck pass alag hai. Full cost unknown. |
| E20 · [M10 test setup](agent_eval_harness/verification_eval.md) | Focused asyncio test wait par atka | Sandbox worker support ke bina wait finish nahi hui | Interrupted run count nahi kiya. Worker support par 115/115 initial focused tests pass. |
| E21 · [Graph design](agent_eval_harness/verification_eval.md) | Separate verify aur reflect nodes se flow lamba tha | Evidence publishing se pehle hi available tha. Plan aur SQL ke apne retry paths the. | Verification execute mein aur retries existing nodes par. 25/25 scripted cases dono versions mein same. |
| M10 · [Fault injection](../evals/harness/verification.py) | A19 wrong event intent, A20 wrong readings intent, A10 unrelated SQL, A11 unsupported fact | Scripted mistakes se recovery paths test kiye. M09 ke exact provider error ko recreate karne ka evidence nahi hai. | 2 replans, 1 SQL repair, 1 summary fallback. 4/4 expected recoveries. |
| M10 · [Wrong rows](../tests/unit/test_agent.py) | Successful SQL tool ne test mein wrong asset, window, timestamp format ya cell type return kiya | Deliberately corrupt input. Successful read khud result semantics prove nahi karta. | 4/4 block. Preview, CSV, memory save zero. |
| E22 · [M11 U13](../evals/results/stage11_schema_diagnostic_20261230.json) | “turn ON” par answer ki jagah clarification | Planner `transitions` tha. [Dictionary](../knowledge/business_dictionary.json) ke transition phrases mein “turn on” missing hai. Offline retrieval ko sirf asset table mili. “switch ON” aur “turned ON” par discrete table mili. | **Open**. 38/39 primary-table Hit@4 offline. Live 19/20 new questions. Exact live clarification text unavailable. |
| E23 · [M11 A20](../evals/results/stage11_interview_20261230_002231_487929.json) | Query sahi chali par summarizer ne incomplete reply diya | 1,024 output tokens aur `incomplete_reply` recorded. Exact finish reason unavailable. | Local fallback ne 3 timestamps ka correct answer diya. M11 regression 25/25. M09 original failure preserved. |
| M11 · [Verifier test](../tests/unit/test_interview.py) | **12/36** deliberately corrupt tables runtime verification se pass hui | 6 plausible numeric changes aur 6 dropped rows available schema aur scope se consistent the. Independent expected values aur completeness evidence runtime par nahi the. | **Open**. 24/36 rejected. Golden grader ne 36/36 pakde. Live verified results mein 0/44 observed mismatches. Artificial fault rate ko live error rate mat samjho. |
| M11 · [Targets](agent_eval_harness/interview_eval.md) | Draft key mein U04 summary count aur U05 scalar type incorrect the | Seed mein 4 rows thi aur PostgreSQL float return karta tha | Scoring se pehle targets correct karke hash freeze hua. Scored run change nahi hua. |

### Refactor ke dauran · 30 Dec 2026

| Problem | Root cause | Resolution aur evidence |
|---|---|---|
| Temporary comparison helper ke first setups fail hue | Snapshot import se wrong config path, standalone helper mein missing imports aur seed utility ka path missing tha | Snapshot mein required config, knowledge aur seed utility include ki. Dono complete runs ke liye same driver aur explicit import paths use kiye. Setup failures score mein nahi hain. |
| Early-route pytest run atka | Sandbox mein worker wait complete nahi hui | Interrupted run omit kiya. Worker-enabled focused smoke mein 9 pass. |
| Summary fallback test mein `AttributeError` | `facts_for` ka call summary module mein shift hua, test old graph import patch kar raha tha | Correct module patch kiya. Verified facts ek baar compute hone ka assertion retained. |
| Invalid Unicode par HTTP response encode fail hua | Refactor mein Pydantic string length constraints hatne se unpaired surrogate job label tak pahunch gaya | Bounded string validation restore ki. Invalid input par HTTP 422. Initial focused 196 pass, 2 fail. Corrected targeted 10/10 pass. |

### M12 · Modular architecture aur feature settings

| Problem | Root cause | Resolution aur evidence |
|---|---|---|
| History ke liye bhi historian pool khul raha tha | Har memory dispatch dono pools wala helper use karta tha | Startup par historian identity capture hoti hai. Har subsequent memory pool us identity se check hota hai. Separate server guard retained hai. |
| Memory DB hataane par browser chat nahi chal sakti thi | Query ownership, session cookies aur history routes ek saath required the | Session-only result owner aur conditional routes. [Chrome evidence](../evals/results/stage12_features_20261230.json) mein memory off, cache on/off par 18 checks pass. |
| E24 · Direct SQL integration test fail hua | Naya constructor check injected SQL-only agent se bhi generator client maang raha tha | Generator requirement ko planner aur model SQL enabled hone tak limit kiya. Focused test aur full suite pass. |
| CSV disable karne par bhi export processing hoti | Cache publish ke liye CSV encode karna required tha | CSV independent hai. Cache off par one-time preview aur clear partial status milte hain. |
| E25 · Purana sawaal miss ho raha tha | Storage ka load aur graph dono sirf latest turn padhte the | Same chat ke retained turns par lexical ranking. 104-turn PostgreSQL test mein UI history ke bahar ke teen matches mile. |
| E26 · Llama kabhi galat turn, kabhi invalid JSON deta tha | Model ko reference chunne aur rewrite ke fields tay karne ki joint responsibility thi. Asset aliases ke saath bhi galat ID mili. | [Recall checks](agent_eval_harness/text_recall.md) mein Python exact references aur edits handle karta hai. Model ka output sirf validated turn ID hai. |
| E27 · Test collection fail | Purana `dev/seed_historian.py` delete hua tha, do tests ab bhi usse import karte the | [Test fixture](../tests/fixtures/historian.py) mein original rows aur guards rakhe. Runtime mein seed command add nahi ki. |
| E28 · Unrelated topics par bhi history load hoti thi | Session workflow ka entry point `recall` tha | Ab `route` pehle aata hai. [Routing evaluation](agent_eval_harness/question_routing.md) mein greeting, unrelated topic aur mixed request cover kiye. |
| E29 · Full asset comparison ko follow-up maana | Llama ne “compare” dekhkar implicit context assume kiya | Do explicit asset IDs aur signal ho toh prior reference ke bina comparison fresh query hai. |
| E30 · Hinglish follow-up clarification de raha tha | Recall ke English keyword check ne router ka validated follow-up reject kiya | Confirmed follow-ups ke liye repeated text check hataaya. ID, asset, time aur SQL validation retained. |

<a id="gaps"></a>
## Abhi kya open hai?

| Area | Kya evidence chahiye |
|---|---|
| U13 | Phrase aur ambiguous alarm regressions offline pass hain. Live planner aur real asset ki state mapping alag verify karni hai. |
| Verifier | Same-source totals omitted rows aur kuch value changes pakadte hain. Source par hi missing data, compensating value changes aur sensor accuracy ke liye independent evidence chahiye. Direct SQL par sirf structural verification hoti hai. |
| Plant meaning | [M02 findings](agent_eval_harness/database_metadata_eval.md) ke hisaab se status ka authoritative source, OFF/ON labels, quality polarity, alarm event vs notification, inverter setpoint source aur record vs transmit time confirm karne hain. |
| Query boundaries | Text ranking synonyms miss kar sakti hai. SQL contract equivalent alternative SQL reject kar sakta hai. Prior state, main result aur totals ek snapshot mein hain. Pehle hue asset aur signal lookups alag transactions mein hote hain. |
| Sessions | Browser profile ya private CLI file se scope milta hai. Shared OS account par individual identity prove nahi hoti. 15 min idle lock, 7-day expiry, physical cleanup next access par. Downloaded CSV local disk par rehti hai. |
| Scale aur cost | Single API worker, 12 active jobs total, 1 per chat, 128 job records, 32 cached results aur max 30 min TTL. Production load, repeated model reliability, actual invoice aur infrastructure cost unmeasured hain. |
| UI scope | [Chart](../ui/charts/chart.js) aur [PDF actions](../ui/reports/report-actions.js) files present hain. Current chat entry point inhe import nahi karta aur FastAPI mein chart/PDF routes nahi hain. Inhe delete nahi kiya. Supported export CSV hai. |

<a id="code"></a>
## Code ko kis order mein padhein?

| Sawaal | Starting point | Refactor mein kya simple hua |
|---|---|---|
| Browser kya bhejta hai? | [chat.js](../ui/pages/chat.js) → [client.js](../ui/api/client.js) | Chat endpoints, query paths aur encoding ek jagah hain. Page interactions aur polling sambhalta hai. |
| Request ka lifecycle kya hai? | [api.py](../backend/api.py) → [jobs.py](../backend/jobs.py) | Routes aur cookies API mein. Job limits, progress, owner check, cancellation aur expiry Jobs mein. |
| Agla step kaise select hota hai? | [Agent.ask](../backend/agent/service.py) → [_Run.invoke aur _build_workflow](../backend/agent/graph.py) | Graph ek baar per Agent compile hota hai. Har request ke fresh context mein progress aur evidence track hote hain. |
| Kya user ne SQL diya ya follow-up? | [plan.py](../backend/agent/plan.py) → [followup.py](../backend/agent/followup.py) | SQL routing aur private label same rule use karte hain. Common rules, ranking, date anchoring aur edits [util](../backend/util/) mein hain. |
| Model error aur spend kahan dikhenge? | [ModelSession](../backend/llm/client.py) → [provider.py](../backend/llm/provider.py) | Teenon profiles ka budget, timeout, strict parsing aur per-attempt usage ek jagah hain. Existing `complete(system, user)` contract preserved hai. |
| Data kahan se aata hai? | [ToolSession](../backend/tools/session.py) → [retrieval](../backend/tools/retrieval.py), [resolution](../backend/tools/resolution.py), [SQL validator](../backend/tools/sql_validation.py) aur [historian](../backend/tools/historian.py) | Grounding mein window, asset aur measurement resolution alag helpers hain. Preflight aur runtime validation dono retained hain. |
| Answer kaise banta hai? | [queries](../backend/agent/queries.py) → [verification](../backend/agent/verification.py) → [results](../backend/agent/results.py) → [summary](../backend/agent/summary.py) | State transitions aur timestamp pivot alag functions hain. Verified facts, model selection aur fallback summary module mein hain. |
| Kya persist hota hai? | [MemoryAccess](../backend/tools/memory.py) | Session/transaction checks dispatch mein. Checkpoint save aur turn reading alag functions mein. |
| Eval kaise reproduce hota hai? | [scoring_client](../evals/harness/api.py) → [M09](../evals/harness/acceptance.py), [M10](../evals/harness/verification.py), [M11](../evals/harness/interview.py) | Shared test client, trace capture, session reset aur revision count. Har evaluation ke scoring rules separate hain. |

### M11 ke baad wale refactor ka historical proof

[Refactor evidence](../evals/results/refactor_20261230.json) · Assistant-executed · Real model calls estimated 0, actual 0

| Check | Result | Interpretation |
|---|---|---|
| Same 50 scripted inputs, before vs after | **50/50 behavior matches** | Public response, table, CSV, history, revision, steps, tool evidence, model outcomes aur recovery actions compare kiye. Timing, random IDs aur TTL countdown exclude kiye. Dono baar **49/50** expected responses, U13 retained. |
| Private PG17 replay | 25/25 cases, 4 deliberate mistakes recovered | Existing M10 integration test full pytest count mein included hai. Synthetic readings aur scripted model replies use hue. |
| Chrome | 22/22 service checks, 20/20 chat-history checks | Temporary ports, isolated profiles, local synthetic DB. Mobile view, filters, sort, CSV, stop, reconnect, isolation aur restart included. Stop ka slow-response case scripted tha. |
| Full regression | **447 passed**, 1 dependency warning, 18.97 s | Focused aur historical counts dobara add nahi kiye. Is refactor mein live IFM rerun nahi hua. |

**Repeatable checks** — Repo root se activated `.venv` mein pehle teen commands chala sakte ho. Pehli do frozen datasets validate karti hain. `pytest` ko PostgreSQL 17 binaries aur private sockets ki permissions chahiye. 50-case before/after comparison temporary driver se hua tha, dataset validation us replay ko execute nahi karti.

```bash
python -m evals.harness.acceptance
python -m evals.harness.interview
python -m pytest -q --tb=short
```

Browser checks ko installed Chrome, Playwright, configured synthetic ScadaDB aur memory DB chahiye. Ye commands temporary services chalati hain.

```bash
python -m evals.harness.services
python -m evals.harness.chat_history
```

**Debug exercise** — [U13 ke offline probes](../evals/results/stage11_schema_diagnostic_20261230.json) mein “turn ON” aur “switch ON” ke retrieved tables compare karo. Phir [contract](../backend/agent/queries.py) mein required tables ka check dekho. Identify karo ki SQL repair is failure ko kyon resolve nahi kar sakta.
