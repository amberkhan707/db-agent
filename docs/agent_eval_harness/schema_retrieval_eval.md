# Stage 4 · Schema retrieval

**Decision** — Reviewed business phrases aur approved catalog se maximum 4 tables retrieve karenge. 25 development questions par 3 tables ke saath 4 required references miss hue. 4 tables ke saath saare 58 mile.

## Ek example

“Show reactive power for invertor1” mein ID aur unit guess karne se galat signal select ho sakta hai. Pehle relevant schema, phir actual asset aur us asset ki measurement mapping verify karte hain.

```text
Question                  → search_schema         → tables, columns, join evidence, business rules
Mention “invertor1”        → resolve_asset         → SYN_INV01
ID + “reactive power”     → resolve_measurement   → measurement -919999, Analog, kVAr
```

Teenon calls ek hi [ToolSession](../../backend/tools/session.py) se pass hui. Example mein mentions manually diye gaye. Natural-language se mentions extract karna, plan banana aur SQL generate karna Stage 5 ka kaam hai.

## Experiment

28 Dec 2026 · Assistant-executed · Offline schema search · LLM calls estimated 0, actual 0

- [Dataset](../../evals/dataset/retrieval.json) mein 8 user examples aur 17 additional English questions hain. Har question ke minimum required tables pehle label kiye. Four no-match probes separately score hue.
- Baseline mein approved table aur column names ke tokens ka overlap rank kiya. Reviewed approach mein [business dictionary](../../knowledge/business_dictionary.json) ke phrases aur scope rules bhi use hue. Dono ki maximum limit 4 thi.
- Micro recall = retrieved required references / 58. Ek table do questions mein chahiye toh do references count hote hain. Macro recall har question ke recall ka average hai. Precision = required matches / saare selected references.
- Target dono recalls ≥95% aur 4/4 no-match cases tha. K comparison mein same final ranking ke first K results score kiye.

| Approach | Required hits | Micro recall | Macro recall | Precision | Complete questions | Avg. columns |
|---|---:|---:|---:|---:|---:|---:|
| Keyword overlap, K=4 | 25/58 | 43.10% | 50.67% | 40.98% | 6/25 | 18.72 |
| Reviewed, K=1 | 24/58 | 41.38% | 55.00% | 96.00% | 8/25 | 7.08 |
| Reviewed, K=2 | 41/58 | 70.69% | 79.33% | 91.11% | 12/25 | 13.64 |
| Reviewed, K=3 | 54/58 | 93.10% | 95.67% | 91.53% | 21/25 | 18.16 |
| **Reviewed, K=4** | **58/58** | **100%** | **100%** | **89.23%** | **25/25** | **19.84** |

[Initial run](../../evals/results/stage4_schema_initial_20261228.json) mein 79 suggestions mein se 21 extra the. Generic asset mention se type table automatically add karna band kiya. Notification history aur units jaise specific phrases ko preference di. [Final run](../../evals/results/stage4_retrieval_20261228.json) mein 65 suggestions mein se 7 extra rahe. Q01 mein discrete data alternative bhi mila kyunki default status ka real source unresolved hai. No-match **4/4**. Dispatch median **0.421 ms**, p95 **0.678 ms**. Session initialization timing mein included nahi hai.

## Implementation aur limitations

[search_schema](../../backend/tools/retrieval.py) database connection ke bina approved 17 tables aur 114 columns ke catalog par kaam karta hai. Pehle exact table aur column identifiers, phir phrases aur domain rules rank hote hain. Equal scores table name se break hote hain. Result mein selected tables ke approved fields, types, primary keys, matched rules aur joins hain. Declared foreign keys aur candidate links alag hain. Unverified business terms ko unresolved rakha hai.

**Evidence limit** — Isi development set par ranking refine hui. Ye held-out accuracy ya real-plant benchmark nahi hai. Extra cases mein unfamiliar phrasing aur permission boundaries test ki. Embeddings aur LLM reranker ka benchmark nahi chalaya. Full catalog mein 114 approved fields hain. Selected field count se actual prompt token savings establish nahi hoti. Stage 4 mein provider calls, model tokens aur projected model cost zero the.

## Reproduce

```bash
python -m evals.harness.retrieval
python -m evals.harness.retrieval --live
python -m pytest -q tests/unit/test_retrieval.py
```

Pehla command offline hai. Dusra configured read-only historian par fixture IDs, units aur combined flow bhi verify karta hai. `live_synthetic: null` ka matlab entity checks run nahi hue. [Harness](../../evals/harness/retrieval.py) target miss hone par non-zero exit deta hai.

**Exercise** — Final report mein Q07 ke returned tables dekho. First 3 tak stop karne se kaunsa evidence miss hoga? Phir `by_k` mein K=3 aur K=4 ke complete-question counts compare karo.

[Asset evaluation](asset_resolution_eval.md) · [Measurement evaluation](measurement_resolution_eval.md)
