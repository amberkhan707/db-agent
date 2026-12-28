# Stage 8 · Local browser aur API integration

**28 Dec 2026 · Assistant-executed · Chrome, Python, FastAPI, synthetic PostgreSQL aur IFM**

Engineer ne browser mein INV01 ka reactive power poochha. Phir “What about INV02?” likha. Dono requests mein pehli 10 readings dikhi. Next se 2 aur mili. CSV mein poori 12 readings sahi asset aur time range se match hui.

[Workspace](http://127.0.0.1:8888/) aur [API health](http://127.0.0.1:8889/api/health) Ubuntu VM par local hain. [Ports aur fixture mode](../../config/services.env) configurable hain.

## Stage 8 update · New chat aur Recents

Engineer ne INV01 ki readings dekhi, phir New chat kholkar “Hello!” bheja. Doosri chat mein “Run it again” par agent ne poora sawaal maanga. Pehli chat select karke wahi follow-up bheja toh INV01 ki readings dobara mili. Ye check Chrome aur API dono restart karne ke baad bhi pass hua.

| Decision | Reason aur limit |
|---|---|
| PostgreSQL mein browser ke hisaab se chat list | Pehle New chat se purani cookie replace ho jaati thi. Ab ek private browser credential aur alag active chat ID hai. Sirf ID se doosre browser ki chat open nahi hoti. |
| Pehla saved message title hai | Whitespace normalize karke maximum 96 characters. Direct SQL ka title “SQL query” hai. Title ke liye LLM call ki zarurat nahi padi. |
| Latest saved message ke hisaab se order | New chat par session turant create hota hai. Blank session list mein nahi dikhta. Sirf chat kholne se order change nahi hota. |
| Transcript aur follow-up context alag | Browser mein greeting save hoti hai. Uske checkpoint mein pichhle relevant turn ka reference rehta hai. Failed, stopped aur restricted requests save nahi hoti. Latest 100 saved turns khulte hain. |
| Clear chat sirf selected session par | Uske checkpoints, turns aur cached results delete hote hain. Baaki chats Recents mein rehti hain. |

**Shared computer** par same browser profile use karne waale log Resume se purani chats dekh sakte hain. Ye login-based privacy provide nahi karta. Alag browser profiles use karo ya sensitive chat ko Clear chat se delete karo. Cookie clear hone par access chala jaata hai. Chat creation se 7 din baad access expire hota hai. Physical cleanup next session access par hota hai. Result rows aur CSV temporary hain. API restart ya 30 minutes ke baad fresh result ke liye query dobara chalao.

### Browser evaluation · 28 Dec 2026

| Assistant-executed check | Observed |
|---|---|
| [Chat history harness](../../evals/harness/chat_history.py) · [raw results](../../evals/results/stage8_chat_history_20261228.json) | 20/20 pass. Real Chrome, temporary profile, synthetic ScadaDB, separate API processes aur actual PostgreSQL memory. |
| Restore latency | Sidebar click se 10-row preview tak 298.478 ms. Ek local cached result ka observation hai. |
| Isolation aur idle | Doosre browser credential se list khaali aur select par 404. Browser clock 901 seconds advance karne par titles aur messages hide hue. Disposable PG17 mein server idle aur expiry timestamps alag se verify hue. |
| Regression | 381 pytest tests in 10.00 s, ek trustcall deprecation warning. Existing 22/22 service checks dobara pass hue. |
| Running app | 8888 aur 8889 par Chrome se do chats banayi, reload kiya aur dono ko alag select aur clear kiya. Test ke baad zero sessions bache. |

Pehle harness run mein independent API client ko browser context ki tarah call karne par AttributeError aaya. Client call correct karke test dobara chalaya. Is update ke liye direct SQL, greeting aur repeat use hue. Neeche diye IFM metrics pehle ke live runs ke hain.

Local setup mein memory schema update ek baar apply kiya hai. Fresh setup mein activated virtualenv se ye commands use hoti hain.

```bash
python -m backend.agent --setup-memory
python -m evals.harness.chat_history
```

[Sidebar](../../ui/components/sidebar.js) · [Session API](../../backend/api.py) · [Memory tool](../../backend/tools/memory.py)

## Initial Stage 8 integration

```text
Chrome ── port 8888 ── Python static UI, logos, browser config
   └───── port 8889 ── FastAPI → LangGraph → ToolSession
                                               ├─ ScadaDB, 5432, read-only
                                               └─ db_agent_state, 5435, session memory
```

| Decision | Options | Reason |
|---|---|---|
| Independent UI | Same backend se page serve karna ya separate lightweight Python process | API stop hone par welcome screen aur Reconnect available chahiye. Existing virtualenv se dono processes chale. |
| Browser requests | Reverse proxy ya direct API call | User preference ke according proxy remove kiya. Browser configured local API origin par direct call karta hai. |
| Sessions | Explicit browser credential ya URL mein key | HttpOnly, SameSite Strict cookie. Cookie aur verified session se result ownership check hota hai. Same browser profile ke tabs cookie share karte hain. |
| Results | Markdown parsing ya typed JSON | Table mein original columns aur rows milte hain. Preview 10 rows ka hai. Sorting, column filter aur pagination sirf retrieved dataset par lagte hain. CSV mein original retained records milte hain. |
| Query feedback | Har query pe confirmation ya sirf ambiguity par clarification | Simple query seedha execute hoti hai. Clarification same composer se bhejte hain. Progress mein stage ka naam dikhta hai. SQL internal rehti hai. |

## Actual measurements

[Browser harness](../../evals/harness/services.py) ke independent local test mein **22/22 checks pass** hue. Is count mein browser page errors ka check bhi included hai. In checks mein IFM calls zero thi. Desktop aur 390 px mobile viewport inspect kiye.

| Check | Observed |
|---|---|
| Backend offline | Dono logos aur welcome load hue. Composer disabled aur Reconnect visible tha. Backend start hone ke baad Reconnect successful tha. |
| Filter, sort aur pages | 2,958 rows ki CSV. INV01 substring se 1,479 matches. Descending page 2 ki 10 visible rows independently sorted CSV se match hui. Previous aur Reset pass hue. |
| Isolation | Doosre Chrome context se CSV 404 mili. Chat history empty thi. |
| Restart | Backend stop par static UI available rahi. Restart ke baad saved question mila aur old CSV expired thi. |
| New chat aur Clear chat | Nayi session ki cookie alag thi. Confirmation cancel par history rahi. Confirm karne par session remove hui. |
| Stop aur lock | Stop control scripted slow response ke saath check kiya. Browser clock 901 seconds advance karne par conversation hide hui. Resume se chat khuli. Server-side idle lock disposable PG17 par alag test hua. |
| Regression | 378 pytest tests pass in 8.78 s. Dependency `trustcall` ke LangGraph import par ek deprecation warning hai. |

[Browser checks](../../evals/results/stage8_browser_20261228.json) aur [live UI measurements](../../evals/results/stage8_browser_live_20261228.json) alag runs hain. Live run mein actual Send, Next aur Download CSV controls use hue.

| Browser request | Preview + page 2 | CSV verification | Send se final response |
|---|---:|---|---:|
| INV01 reactive power, 27 Dec 22:00–23:00 IST | 10 + 2 | 12/12 matched | 5,476.166 ms |
| INV02 follow-up | 10 + 2 | 12/12 matched | 3,897.611 ms |

| Evidence | IFM calls | Input tokens | Output tokens | Projected USD |
|---|---:|---:|---:|---:|
| [Initial API evaluation](api_eval.md) | 6 | 1,658 | 1,323 | 0.0014888 |
| Live Chrome run | 6 | 1,658 | 1,665 | 0.0018308 |
| **Stage 8 total** | **12** | **3,316** | **2,988** | **0.0033196** |

Initial estimate 5–10 calls tha. API check ke baad final browser flow par wahi 2 questions dobara run hue. Isliye 12 actual calls hue. Ye 2 unique questions hain. Input USD 0.10/M aur output USD 1.00/M par simulated cost hai.

**Limits** — Shared PC par browser profile se personal identity verify nahi hoti. Computer chhodne se pehle Clear chat use karo. New chat fresh context kholti hai. Pichhli session ko backend ki retention policy clear karti hai. 15 min idle lock aur 7 din expiry hain. Physical cleanup next session access par hota hai. Retrieved CSV ka maximum 2 MB aur RAM cache ka maximum 30 min hai. Commit start hone par Stop unavailable hota hai. Already dispatched IFM request provider par complete ho sakti hai. Production load aur real plant mappings pending hain.

## Local run

Dono units current login ke liye runtime-linked hain. Boot par auto-start enable nahi kiya. Repository root se next login par in commands se dono start kar sakte ho.

```bash
systemctl --user --runtime link "$PWD/deployment/systemd/db-agent-ui.service" "$PWD/deployment/systemd/db-agent-api.service"
systemctl --user daemon-reload
systemctl --user start db-agent-ui.service db-agent-api.service
systemctl --user is-active db-agent-ui.service db-agent-api.service
```

**Exercise** — Browser kholkar sirf API stop karo. Workspace reload karne par Reconnect dikhega. API start karke Reconnect click karo. Pehle download ki gayi local CSV disk par rahegi.

```bash
systemctl --user stop db-agent-api.service
systemctl --user start db-agent-api.service
```

Activated virtualenv mein installed Chrome aur Playwright ke saath pehli command temporary ports use karti hai. Doosri command running fixture par real IFM ko call karti hai.

```bash
python -m evals.harness.services
python -m evals.harness.services --live
```

**Historical evidence** — 8080 aur 8000 occupied the. Previous Nginx test mein unsupported `-e` option hatane ke baad [10 service checks](../../evals/results/stage8_services_20261228.json) pass hue the. User ke preference par project se uski configuration aur test binary remove ki. Current runtime Python-only hai.

[UI server](../../backend/web.py) · [Chat](../../ui/pages/chat.js) · [Table](../../ui/tables/data-table.js) · [UI unit](../../deployment/systemd/db-agent-ui.service) · [API unit](../../deployment/systemd/db-agent-api.service)
