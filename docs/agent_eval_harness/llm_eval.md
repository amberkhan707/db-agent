# Stage 1 · LLM integration aur token accounting

28 Dec 2026 · Assistant-executed · Offline fixtures · **8/8 cases pass** · Offline run mein live IFM calls **0**

## Decision

Planner, SQL generator aur summarizer ke liye separate profiles rakhe hain. Teeno abhi OpenAI-compatible IFM model `IFM/K2-Horizon-375B-A23B` use karte hain. Isse purpose-wise model ya pricing badal sakte hain. Model quality comparison pending hai.

| Parameter | Configured value | Evidence |
|---|---|---|
| Input / output reference rates | $0.10 / $1.00 per million tokens | User-defined simulation |
| Context window | 512,000 tokens | User-reported. Provider se independently verify nahi hua. |
| Input budget | 16,384 tokens per profile | Initial configuration. Stage 1 mein budget consistency check hota hai. |
| Output caps | Planner 2,048 · SQL 4,096 · Summary 1,024 | Initial configuration |
| SDK retries / timeout | 0 / 30 seconds | Explicit settings |
| Initial live tokens, spend, latency, answer accuracy | Unmeasured | Initial run mein live provider test pending tha |

## Harness ka flow

[Dataset](../../evals/dataset/foundation.json) → fixed reply → [measured_call](../../backend/llm/client.py) → actual vs expected → pass/fail. Expected values pehle se dataset mein fixed hain. Ek bhi mismatch hua toh process exit code 1 aayega.

`Projected USD = (input_tokens × input_rate + output_tokens × output_rate) / 1,000,000`

| Fixture | Input | Output | Expected USD or state | Observed | Verdict |
|---|---:|---:|---:|---:|---|
| Planner | 1,500 | 250 | 0.000400 | 0.0004 | Pass |
| SQL generator | 3,000 | 800 | 0.001100 | 0.0011 | Pass |
| Summarizer | 1,024 | 64 | 0.0001664 | 0.0001664 | Pass |
| Zero usage | 0 | 0 | 0 | 0 | Pass |`
| Input missing | unknown | 5 | unknown | unknown | Pass |
| Output missing | 500 | unknown | unknown | unknown | Pass |
| Negative usage | -1 | 100 | invalid_usage | invalid_usage | Pass |
| Boolean usage | true | 0 | invalid_usage | invalid_usage | Pass |

Fixture numbers accounting verify karte hain. Missing usage par projected cost unknown rahegi. Actual paid expenditure ka evidence yahan available nahi hai.

## Integration

- Local client `LLMClient.complete(system, user)` aur `LLMReply` contract follow karta hai. Provider factory ka standalone version [provider.py](../../backend/llm/provider.py) mein hai. Sibling repository ka original factory sirf optional [dev adapter](../../dev/market_adapter.py) mein import hota hai.
- Initial HTTP mock wrong client par laga tha. SDK ne reserved `fixture.invalid` host resolve karne ki koshish ki aur test fail hua. Installed SDK ke actual HTTP client par intercept karne ke baad request path, messages, model, response aur usage parsing pass hue. IFM service se traffic exchange nahi hua.
- Config aur CLI tests ne blank key, malformed usage, incomplete reply aur SDK exceptions cover kiye.

```bash
python -m evals.harness
python -m pytest -q tests/unit/test_llm.py tests/integration/test_provider.py
PYTHONPATH=../market-agent/src python -m dev.market_adapter
```

Last command ke liye sibling repository available honi chahiye. Ye original factory ka offline construction check hai.

## Live planner probe · 28 Dec 2026

**Pass** · 1 real IFM request · `IFM/K2-Horizon-375B-A23B` · Fixed connectivity prompt · Response `OK` · Finish reason `stop`

| Input tokens | Output tokens | Client latency | Projected USD |
|---:|---:|---:|---:|
| 22 | 30 | 982.285 ms | 0.0000322 |

Ye provider-reported token counts aur measured single-call latency hain. Cost user-defined rates se estimate hui. Paid spend, p95 latency aur SQL accuracy measure nahi ki gayi. SQL generator aur summarizer ke separate live probes nahi chalaye.

Project `.env` mein existing IFM key preserve hui. Ye command dobara chalane par ek aur real request jayegi.

```bash
python -m backend.main --check-llm planner
```

Expected response `OK` hai. CLI raw reply print nahi karta. Probe business data use nahi karta. Iska pass connectivity aur response contract establish karega. SQL correctness aur semantic verification separate evaluations hain.
