# Stage 4 · Measurement resolution

**Problem** — INV02 aur STATCOM ka signal name “running” hai. Dono ke measurement IDs alag hain. Global name lookup se wrong ID mil sakti hai.

| Field | Evidence |
|---|---|
| Options | Global tag lookup, asset-type-only lookup, asset mapping + type + unit verification |
| Selected | Exact asset ID se mapped tags aur state labels read karo. Master type verify karke asset-level unit se reconcile karo. |
| Dataset | 15 labelled cases, 3 synthetic assets, 5 master measurements |
| Target | ≥95% correct outcomes. Wrong automatic selections 0. |
| Result | 15/15 pass. 8 exact resolutions, 5 not found, 1 ambiguous, 2 clarification required. Incorrect selections 0. |
| Dispatch time | Median 30.902 ms, p95 35.179 ms including fresh reader setup |
| Cost | 0 provider calls, 0 model tokens, projected model cost USD 0 |

Correct resolution ke liye exact asset, measurement ID, signal type aur case-sensitive unit match karne the. Discrete cases mein code-label pairs bhi match karne the. INV02 ka running ID -919997 aur STATCOM ka -919996 mila. Ye fixture-specific IDs hain. Global aur type-only lookup ke comparative numbers measure nahi kiye.

## Execution aur failure cases

`resolve_measurement` ko `{"asset_id":"SYN_INV01","query":"reactive power"}` dene par fixture se kVAr signal resolve hua. [Implementation](../../backend/tools/resolution.py) fixed, validated SQL aur bound ID use karti hai. Mapped measurements aur unit overrides ki do reads ek hi read-only transaction mein same snapshot, timeout aur byte budget share karti hain. [Config](../../config/tools_config.json) mein 2 attempts per question, 500 rows per query aur 5 candidates hain.

| Situation | Result |
|---|---|
| One verified match | `resolved` with actual ID and unit |
| Multiple power signals | `ambiguous`, candidate list only |
| Unspecified status or setpoint | `clarification_required`, signal specify karna hoga |
| Absent asset or unsupported signal | `not_found` |
| Wrong type, conflicting labels or units, missing metadata, truncated scan | `incomplete`, no selected ID |

[Offline tests](../../tests/unit/test_retrieval.py) mein reversed ON/OFF mapping, duplicate aliases, missing tags, conflicting units, partial reads aur changed preflight inputs cover hue. Real plant ka default status source, quality polarity, setpoint authority aur time semantics abhi confirm karne hain.

**Regression** — 212 unique pytest tests in 5.13 s. Stage 3 harness 20/20, accounting harness 8/8 separately pass hue. Local synthetic chain mein schema → asset → measurement teen dispatches mein pass hua. Older totals ko add nahi kiya.

[Labelled cases](../../evals/dataset/retrieval.json) · [Assistant-executed result, 28 Dec 2026](../../evals/results/stage4_retrieval_20261228.json) · [Reproduction commands](schema_retrieval_eval.md)
