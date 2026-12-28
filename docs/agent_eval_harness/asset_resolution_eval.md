# Stage 4 · Asset resolution

**Problem** — “invertor1”, “INV01” aur “Inverter 1” ek device ko refer kar sakte hain. “INV10” ko “INV1” ke saath match karne se galat equipment ka data aa sakta hai.

| Field | Evidence |
|---|---|
| Options | Exact spelling, unrestricted substring, normalized lookup against actual master records |
| Selected | Case-insensitive ID, name aur alias matching. Inverter aur STATCOM ke spelling variants, separators aur numeric padding normalize hote hain. |
| Dataset | 13 manually labelled mentions, local ScadaDB ke 3 synthetic assets |
| Target | ≥95% exact ID ya expected non-selection outcome. Incorrect selections 0. |
| Result | 13/13 pass. 9 correct IDs, 1 ambiguous, 3 not found. Incorrect selections 0. |
| Dispatch time | Median 24.093 ms, p95 26.573 ms. Fresh reader setup included. |
| Cost | 0 provider calls, 0 model tokens, projected model cost USD 0 |

**Decision** — Master row ka actual ID use karo. Normalization matching ke liye hai. Unique family match mein STATCOM resolve hua. “Inverter” par do candidates mile. Alias collision par exact-looking name bhi automatically select nahi hota. Substring aur exact-only alternatives independently benchmark nahi hue.

## Execution

`resolve_asset` ko `{"query":"invertor1"}` dene par fixture mein `SYN_INV01` resolve hota hai. [Resolver](../../backend/tools/resolution.py) approved asset master se ID, name, alias aur type fetch karta hai. [Policy](../../config/tools_config.json) mein 2 attempts per question, 2,000 rows maximum aur 5 displayed candidates hain. Results incomplete ya ambiguous hon toh `selected` empty rehta hai. Trace mein raw asset names aur IDs store nahi hote.

**Limitation** — Entire bounded master read hota hai. Limit cross hone par first match accept nahi hota. Bade inventory ke liye targeted lookup aur collision coverage dobara evaluate karni hogi. Ye test local synthetic IDs par hua. User question mein se asset mention automatically extract karna is metric ka part nahi hai.

[Labelled cases](../../evals/dataset/retrieval.json) · [Assistant-executed result, 28 Dec 2026](../../evals/results/stage4_retrieval_20261228.json) · [Reproduction commands](schema_retrieval_eval.md)
