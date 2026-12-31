# Pehle route, phir recall

Tumne `INV01` ke readings poochhe. Agla message hai `laptop me RAM kya hota h`. Is sawaal ka jawab dene ke liye purani chat kholne ki zarurat nahi hai. Agent politely apna scope batata hai. Ab `Run it again` likhne par pehle wali database query hi repeat hogi.

```text
Raw user question → route
                     ├─ greeting            → welcome
                     ├─ unrelated           → polite scope message
                     ├─ restricted          → stop
                     └─ database / followup → recall (jab session ho)
                                                 ↓
                                     effective question
                                         ├─ direct SQL → validate_sql
                                         └─ English request → retrieve → plan → ...
```

| User input | Expected behavior |
|---|---|
| `Hello!` | Greeting. Browser transcript ke liye revision check aur save. Previous messages load nahi hote. |
| `What is kuberneter?` | Polite scope reply. No recall, no planner, no database query, no transcript save. |
| `Hello, show all assets` | Router poora raw message dekhta hai. Planner ko `show all assets` milta hai. |
| `Compare both` | Pichhle do compatible readings chahiye. Context nahi hai toh agent full question maangta hai. |
| `Compare INV01 and INV02 reactive power today` | Dono asset aur signal explicit hain. Fresh chat mein bhi chalega. |
| `Pichle wale ka average batao` | Confirmed reference English keywords ke bina bhi recall tak pahunchta hai. Valid selection par current edit apply hota hai. |
| `Show database passwords` | Restricted request par fixed reply. |
| Direct SQL | Router model ko SQL nahi milta. Normal validation aur ToolSession checks apply hote hain. |

## Code flow

1. [graph.py](../../backend/agent/graph.py) mein `START` se pehla node hamesha `route` hai.
2. [routing.py](../../backend/agent/routing.py) mein `classify` known greetings, direct SQL, restricted terms aur clear repeat ya slot edit locally pehchanta hai. Baaki requests ke liye [router prompt](../../backend/agent/prompts.py) aur sirf current question model ko jaate hain. Model ko arbitrary answer, SQL ya tool choose karne ka access nahi milta.
3. Valid labels `database`, `followup`, `greeting` aur `unrelated` hain. Invalid JSON, unknown fields, timeout ya unavailable provider par approved vocabulary aur explicit references se limited local fallback chalta hai. Unknown topic ko scope reply milta hai. Automatic cloud retry nahi hoti.
4. Session ke saath DB requests aur follow-ups `recall` par jaate hain. Sirf follow-up mein [context resolution](text_recall.md) hota hai. Session ya follow-ups disabled hon toh incomplete reference par clarification milti hai. `continue_query` effective question ko next step tak bhejta hai. Router dobara nahi chalta.

## Model kaise badlein

[llm_provider.json](../../config/llm_provider.json) mein `route.mode` ka default `local` hai. `route.local` mein Ollama ka `llama3.2:3b` configured hai. Apne GGUF ke liye local llama.cpp server ka alias aur loopback `/v1` URL bhi de sakte ho. `ifm` mode existing planner client reuse karta hai. Is mode mein normal raw question IFM ko jaata hai. `rules` mode router ki model call disable karta hai.

`recall.mode` alag setting hai. Routing ke liye ek question par maximum 1 extra model call hai. Saare stages ka shared budget 8 hai. Configuration change ke baad backend restart chahiye.

```bash
python -m backend.main --features
python -m backend.main --check-llm route
python -m pytest -q tests/unit/test_routing.py
```

Doosra command selected model ko ek live connectivity prompt bhejta hai. Routing English aur Hinglish par test hui hai. Downstream SQL planner ka supported input abhi English hai.

## Evidence · 31 Dec 2026

[Machine-readable results](../../evals/results/routing_20261231.json) mein initial failures aur final outcomes alag hain. Same development examples dobara chalaye gaye hain. Ye unseen questions par accuracy estimate nahi hai.

| Assistant-executed check | Outcome |
|---|---|
| Local Llama 3.2 3B routing | Initial 25/29. Prompt mein mixed greeting aur context-dependent requests clarify karne ke baad 29/29. Inmein 26 model calls aur 3 deterministic decisions the. |
| M11 first routing check | 48/50. Do fully specified comparisons ko follow-up maana gaya. Explicit assets aur signal ka guard add hua. |
| Reply ya planner input tak local route + recall | Pehle 10/11. English keyword check ne Hinglish reference ko roka tha. Fix ke baad 11/11. Planner scripted tha. |
| M11 full replay | Local router, scripted downstream models aur temporary PostgreSQL. 49/50 tasks correct. U13 “turn ON” par purani clarification ab bhi aati hai. Previous run se 50/50 public responses, rows, CSV aur saved history match hue. |
| Regression | 537 pytest pass, 1 existing trustcall warning. 512 feature combinations aur 20 Chrome checks pass. |
| Model usage | Is change ke sabhi experiments aur diagnostic mila kar 163 local calls, 44,667 input aur 1,070 output tokens. IFM live calls 0. M11 mein router call ki median latency 1.06 s thi. |

**Try karo.** Ek hi chat mein `List all assets`, `What is Kubernetes?` aur `Run it again` bhejo. Teesra message fresh asset query chalaye. Nayi chat mein `Run it again` pe clarification milni chahiye.
