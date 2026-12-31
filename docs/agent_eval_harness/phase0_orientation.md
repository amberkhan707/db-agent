# M00 · Agent design aur vocabulary

Ek engineer ne poochha, “How many times was INV01 switched ON today from 06:00 to 07:00?” Phir usne usi chat mein likha, “Same for INV02?” Is case mein teen decisions samajhne hain. “Same” se kya carry forward hoga, kaun sa data dobara padhna hoga, aur kis evidence par count dena safe hoga?

## Is case se kya seekhna hai

| Role | Kya investigate karna hai | Deliverable | Pass condition | Estimated real model calls |
|---|---|---|---|---:|
| Designer | Pehle sawaal ke baad kisne agla step chuna? | Decision map | Planner, tool permission aur stop decision ka owner sahi batao. 3/3 |
| Memory reviewer | INV02 waale sawaal mein kya reuse hua? | Memory map | Chaar memory types ka ek-ek example do aur prior reading ka source batao. 5/5 |
| Reviewer | Same readings se alag answer kaise aaya? | Dono transition counts aur missing evidence ka decision | Dono counts sahi hon aur unknown prior ke saath first ON ko count na karo. 3/3 |

## 1. Pehle answer khud nikalo

Synthetic example mein reference date 28 Dec 2026 IST hai. Window mein 06:00 included hai, 07:00 excluded hai. `running` ke liye OFF aur ON ki mapping fixture mein defined hai.

| Time | INV01 | INV02 |
|---|---|---|
| 05:55 · window se pehle | OFF | ON |
| 06:00 | ON | ON |
| 06:15 | ON | ON |
| 06:30 | OFF | OFF |
| 06:45 | ON | ON |

<details>
<summary>Dono answers aur calculation dekho</summary>

Dono ke 3 ON samples hain. INV01 ke liye 06:00 aur 06:45 par OFF → ON hua, isliye **2**. INV02 pehle se ON tha, isliye sirf 06:45 count hua, yaani **1**. Ye recorded states se dikhne wale changes hain. Samples ke beech ki unseen activity ka proof in rows se nahi milta.

Agar 05:55 ka evidence hata dein aur koi earlier state bhi na mile, toh 06:00 ka ON ambiguous hai. Current implementation exact count rok kar `unknown_previous_state` return karti hai. Baad mein ek transition clear hone se poore interval ka exact count establish nahi hota.

</details>

## 2. Decision kaun leta hai?

```text
User ka goal        Count OFF → ON for the requested asset and time
       ↓
Model proposal      transitions + count + INV01
       ↓
Python control      Validate plan → resolve asset, signal, time → prepare read
       ↓
ToolSession         Check permission, budget and permitted query
       ↓
Observation         Previous state + rows inside the window
       ↓
Python verification Check scope and evidence → count changes or stop
       ↓
User outcome        Verified answer, clarification or explicit failure
```

Ek fixed SQL report mein inputs aur procedure pehle se defined hote hain. LLM workflow mein model language interpret kar sakta hai aur code allowed paths control karta hai. Zyada autonomous agent ko goal milta hai aur woh observations ke basis par next investigation ya tool choose kar sakta hai. Ye [workflow aur agent ki ek practical distinction](https://www.anthropic.com/research/building-effective-agents) hai.

DB Agent ko **code-controlled workflow with bounded model decisions** kehna precise hai. Model ne `transitions` propose kiya. Python ke rules ne decide kiya ki prior reading chahiye. Tool ka naam aur dispatch host code handle karta hai. Language interpretation ke liye flexibility useful hai. Scope checks aur arithmetic ko repeatable rakhna hai.

| Term | Is case mein matlab |
|---|---|
| Goal | Sahi asset aur interval ke recorded OFF → ON changes ginne hain. |
| Environment | User aur external historian jinse system interact karta hai. |
| Observation | Follow-up text, resolved signal, tool result ya error jo decision ko inform kare. |
| State | Current request mein ab tak known question, plan, read, candidate aur errors. |
| Action | Context load karna, historian read karna, clarification poochhna ya answer dena. |
| Policy | Kin conditions mein kaunsa step select, allow ya reject hoga. |
| Stop condition | Answer ready, evidence insufficient, request out of scope ya retry budget exhausted. |

## 3. Memory ko uske kaam se pehchano

[CoALA, sections 4.1–4.6](https://arxiv.org/pdf/2309.02427) memory, actions aur decision-making ko alag samajhne ka conceptual framework hai. Neeche DB Agent ki mapping hai.

| Memory | Sawaal | DB Agent ka example |
|---|---|---|
| Working | Abhi kya chal raha hai? | `State` aur request-local `_Run` mein current question, Plan aur verified result. Har LLM prompt ko iska selected subset milta hai. |
| Episodic | Pichhli interaction mein kya hua tha? | Saved session `Turn` mein previous effective question, date, SQL aur status. |
| Semantic | Domain mein cheezon ka kya matlab hai? | Approved schema aur business dictionary mein tables, terms, aliases aur field mappings. |
| Procedural | Kaam kaise karte hain? | Python mein validation aur transition-counting rules. CoALA mein model weights bhi procedural knowledge ka hissa hain. |

**Do alag histories** — `recall` chat se sawaal recover karta hai. `grounded.prior` historian ki earlier reading laane ka read specification hai. Dono ka source aur purpose alag hai. INV02 ka previous equipment state INV01 ki chat se infer nahi kar sakte.

## 4. Action space aur permission

CoALA ki vocabulary mein retrieval, reasoning aur learning internal actions hain. External interaction ko grounding kehte hain. Yahan agent ki boundary mein session memory aur approved catalog ko rakha hai. Historian external environment hai.

| Type | Example |
|---|---|
| Retrieval | Saved turn ya schema terms padhna |
| Reasoning | Current question ko use karke structured plan propose karna |
| Learning | Eligible turn ko episodic memory mein save karna. Model weights unchanged rehte hain. |
| Grounding | Historian read karna ya user ko response dena |

Graph ka `ground` node plan ke references resolve karta hai. CoALA ka grounding term broader hai. `execute` ka external read bhi is category mein aata hai.

Registry mein 6 tools hain. Current workflow 5 tool names call karta hai. `lookup_values` registered hai aur graph mein uska caller nahi hai. Ek request mein in tools ka allowed subset permissions aur budgets par depend karta hai. Human clarification bhi ek action hai. Uske liye dedicated tool hona zaroori nahi.

## 5. Ek trace ko chaar alag checks se padho

| Check | Kaise decide karoge? |
|---|---|
| Workflow mechanics | Kya expected branch chali aur allowed stop hua? |
| Plan validity | Kya intent, asset aur operation request ke scope se match karte hain? |
| Execution success | Kya allowed reads successfully complete hui? |
| Task completion | Kya final result independently expected answer se match hua, sahi asset aur time range ke saath? |

Missing prior case mein workflow expected tareeke se rukta hai. Plan valid aur reads successful ho sakti hain. Exact count abhi bhi unknown hai. Safe stop aur requested answer milna do alag outcomes hain.

## 6. Practice

Nayi chat mein user ka pehla message hai “Same for INV02?” Kya system ko last hour assume karna chahiye? Kaunsi memory missing hai? Kaunsa external read avoid hoga?

<details>
<summary>Answer key</summary>

Follow-up reference ke liye usable episodic context missing hai. Full question maango. Signal, operation aur time assume mat karo. Session memory check ho sakta hai. Historian par `execute_sql` calls zero honi chahiye.

</details>

## 7. Code mein trace karna ho toh

1. [Graph](../../backend/agent/graph.py) mein `State`, `_Run.recall`, `plan`, `execute` aur `save_if_needed` dekho.
2. [Grounder](../../backend/agent/grounding.py) aur [read contract](../../backend/agent/queries.py) mein `running` aur `prior` ka source dekho. Isi file mein `_transitions` previous value aur current value compare karta hai.
3. [ToolSession](../../backend/tools/session.py) mein preflight aur runtime dispatch alag dekho. [Verification](../../backend/agent/verification.py) mein raw evidence checks dekho.

## Offline evidence · 31 Dec 2026

Assistant-executed walkthrough, [existing fake model, cursor and memory fixtures](../../tests/unit/test_agent.py). Dono turns same session mein run hue. Har turn mein planner aur SQL generator scripted the. Router ne local rules aur summary ne deterministic rendering use ki. Reference date fixture se fix thi.

| Observation | Actual result |
|---|---|
| INV01 then “Same for INV02?” | 2 then 1. Dono `ok`, verification `grounded`. |
| Follow-up | INV02 ke liye 2026-12-28 aur 06:00–07:00 preserved. |
| Fresh chat mein “Same for INV02?” | `route → recall`, phir `clarification`. Sirf `manage_memory` chala. Zero model calls aur zero historian reads. |
| Per turn | 2 `execute_sql` calls, one prior read and one main read. 7 total tool dispatches including memory load and save. |
| Focused pytest | 5/5 passed. Existing trustcall deprecation warning. |
| Model usage | Estimated real calls 0. Actual real calls 0. Live provider aur live plant data evaluate nahi hue. |

Pehla sandbox attempt asyncio worker ke saath atka aur interrupt hua. Successful run worker support ke saath hua. Ye checks implementation ke behavior ke liye hain. Learner ke independent answers score nahi kiye gaye.

```bash
python -m pytest -q tests/unit/test_agent.py -k 'real_graph_steps_and_accounting or ambiguous_asset_abstains_before_sql or first_on_without_previous_state_does_not_invent_transition or replayed_sql_executes_fresh_query_and_never_stores_rows or runtime_tool_rejection_after_preflight_never_enters_repair_loop'
```

Ye command paanch existing tests chalati hai. Do-inverter example separate in-memory walkthrough tha.
