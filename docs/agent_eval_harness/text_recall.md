# Ek chat mein purana sawaal kaise milta hai?

Maan lo pehle tumne `Show active power of INV01 on 2026-12-28` poochha. Phir 25 aur sawaal poochhe. Ab tum kehte ho `Please revisit inverter 1 active power from earlier`. Agent isi chat mein `inverter 1` aur `INV01` ko match karta hai. Ek clear match ho toh original date ke saath question dobara chalta hai. Agar tum `for yesterday` bhi likho, toh nayi date use hoti hai.

```text
Raw question → route → greeting / unrelated → direct reply
                 ↓
Database request or follow-up + active session
    ↓
recall → manage_memory(load) → PostgreSQL mein isi chat ke saved turns
    ↓
TextRecall → maximum 3 questions, purane se naye order mein
    ↓
clear reference → Python                unclear reference → local Llama / IFM
    ↓                                                       ↓
    └─────────── selected question + current edits ← validated turn ID
                        ↓
           effective question + previous topics
                        ↓
           normal validation → fresh read → verified answer
```

## Kaunsa model chalega?

[llm_provider.json](../../config/llm_provider.json) mein `recall.mode` badlo. Backend config startup par load karta hai. Change ke baad backend restart karo.

| Mode | Kya chalega |
|---|---|
| `local` | Default. Ollama par `llama3.2:3b` at `http://127.0.0.1:11434/v1`. Local model ko IFM key nahi milti. |
| `ifm` | Existing planner ka IFM client, model, endpoint aur planner key reuse hote hain. `PLANNER_API_KEY` ki jagah shared `LLM_API_KEY` bhi chalti hai. |
| `rules` | Reference resolution ke liye model call band. Plain repeat, supported slot edits, explicit positions aur clear matches Python handle karta hai. |

Is field se sirf recall ka model switch hota hai. [Raw question routing](question_routing.md) ka alag switch `route.mode` hai. Planning, SQL generation aur summary apni existing settings use karte hain. Local mode mein bhi effective question IFM planner tak ja sakta hai. Recall ka local server fail ho toh prior questions automatically IFM par retry nahi hote.

Apna GGUF directly chalane ke liye installed `llama-server` ka example hai. File path apne model ka rakho.

```bash
bin="$HOME/Documents/llama.cpp/build/bin"
LD_LIBRARY_PATH="$bin" "$bin/llama-server" -m /path/to/model.gguf \
  --alias llama3.2:3b --host 127.0.0.1 --port 8080 --ctx-size 8192 --no-webui
```

Phir `recall.local.base_url` ko `http://127.0.0.1:8080/v1` karo. Agar alias badla hai toh `recall.local.model` mein wahi naam rakho. Server ko OpenAI-compatible chat aur JSON schema support chahiye. Backend model file khud load nahi karta.

```bash
python -m backend.main --features
python -m backend.main --check-llm recall
```

Pehla command active mode dikhata hai. Doosra selected model ko ek fixed connectivity prompt bhejta hai. `ifm` mode mein isse ek live API call lagegi. [features.json](../../config/features.json) mein `followups=false` karne par transcript save hota hai aur lookup band hota hai. `memory=false` karne par recall node bhi hat jaata hai.

## Code kis order mein padhein?

1. [graph.py](../../backend/agent/graph.py) mein `_Run.route` pehle raw question check karta hai. Session ho toh `_Run.recall` database request ya follow-up leta hai aur `ToolSession` se `manage_memory` call karta hai. Session backend bind karta hai.
2. [memory.py](../../backend/tools/memory.py) mein `_turns` saved revision tak isi thread aur namespace ke records 32 ke batches mein padhta hai. UI mein 100 latest messages dikhte hain. Search retained history mein hoti hai. Delete se session, checkpoints aur stored turns clear hote hain. Search ka separate index nahi hai.
3. [util/recall.py](../../backend/util/recall.py) mein `TextRecall` original aur effective questions ke words, dates, asset IDs aur signal phrases match karta hai. Asset ID aur power phrase ke 4 points, baaki matching token ka 1 point. Tie mein newer turn jeetta hai. 1–3 eligible turns hon toh sab milte hain. Lambi chat mein positive matches ko preference milti hai. Koi match na ho toh recent context milta hai. Greetings aur direct SQL model prompt se bahar hain.
4. [agent/followup.py](../../backend/agent/followup.py) mein `resolve_context` explicit order, unique asset plus measurement aur simple changes resolve karta hai. `Run it again` latest relevant turn ko use karta hai. Other references ke liye model ko current question aur maximum 3 prior effective questions milte hain. `0` means new question, `-1` means clarification, `1..3` candidate IDs hain. [Feature 10](clarification.md) mein equally matching asset ya signal requests par graph pehle human selection leta hai. Invalid model output ya timeout par technical failure aata hai.
5. [util/followup.py](../../backend/util/followup.py) mein Python selected question par user ke supported asset, signal, date, time, limit aur aggregation edits lagata hai. `Compare both` ke liye do compatible readings chahiye jahan sirf asset alag ho. Arbitrary teen queries ka join supported nahi hai.
6. Successful summary ke saath `assumptions` mein prior assets, signals aur dates ka short note aa sakta hai. Current facts fresh verified result se aate hain. Plain repeat ka saved SQL bhi validation aur execution gate se guzarta hai.

## Evidence · 31 Dec 2026 · Routing change se pehle

[Detailed results](../../evals/results/recall_20261231.json) mein early failures bhi hain. Initial Ollama trial mein 1/6 correct tha. Free-form changes se wrong date aur wrong reference aaye. Direct llama.cpp ke first trial mein 4/6 correct the. Invalid JSON aur unavailable ID reject hue. Longer test mein dono servers ne 28 turns waale example par wrong reference diya. Guard ne query rok di. Unique asset aur measurement ka match Python mein resolve karne ke baad wahi example pass hua.

| Check | Assistant-executed result |
|---|---|
| PostgreSQL 17, two chats | 104 saved turns mein UI ke bahar ke 3 expected matches, 2 available hon toh dono, clear ke baad access blocked |
| Scripted clients | Local aur IFM mode, bad JSON, timeout, model budget, fresh verified read aur isolation |
| Local Llama 3.2 3B, synthetic questions | Ollama 8/8 aur direct llama.cpp 8/8. Dono par same examples. Har run mein 6 Python paths aur 2 model calls |
| Full regression | 508 pytest pass, 1 existing trustcall warning. 512 switch combinations aur 20 Chrome checks pass |
| Scripted 50-question replay | 49/50 correct. U13 “turn ON” ab bhi clarification deta hai. Baseline se 50/50 row, CSV aur saved history digests match hue |

IFM live calls 0. Local model ki quality ke liye ye chhota development sample hai. Text match synonyms miss kar sakta hai. Keyword search ka time chat ki length ke saath badhta hai. App English historian questions ke liye configured hai.

**Khud try karo.** Ek chat mein same time range ke liye `Show active power of INV01` aur `Show active power of INV02` poochho. Phir `Compare both` chalao. Fresh chat mein sirf `Compare both` likhne par clarification milni chahiye.
