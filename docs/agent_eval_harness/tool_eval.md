# Stage 3 · Tool registry aur runtime policy

**28 Dec 2026 · Assistant-executed · Real LLM calls estimated 0, actual 0**

Ek plan mein 8 SQL calls pehle hi valid dikh sakti hain. Per-question SQL budget 3 hai. Agar execution ke waqt count dobara check nahi hua, toh baaki 5 calls bhi database tak ja sakti hain.

```text
ToolCall / strict JSON
        ↓
ToolSession.dispatch → total budget → named registry → ToolPolicy
        ↓                                 ↓
typed arguments + SQL validation      deny → reason code
        ↓
read-only historian cursor → bounded TableResult → ToolTrace
```

[Runtime gate](../../backend/tools/session.py) har question ke liye alag session use karta hai. Trusted caller permissions deta hai. Call payload apne permissions change nahi kar sakta. Preflight optional aur free hai. Dispatch arguments ko dobara validate karta hai. Lock same question ki concurrent calls ko serialize karta hai.

## Decisions

| Problem | Options | Evidence aur decision |
|---|---|---|
| Tool authorization | Sirf preflight / runtime recheck | 8 concurrent preflights pass hue. Execution par 3 reads allow aur 5 block hui. Runtime gate select kiya. |
| Untrusted input | Text se callable resolve karna / fixed registry | Unknown tool, forged arguments aur duplicate keys reject hue. Fixed mapping rakhi. |
| Retry accounting | Success count / attempt count | 10 malformed calls ke baad valid call bhi deny hui. Failed attempts budget consume karti hain. |
| Execution limits | Full fetch / server cursor | Disposable PG17 par 501 rows mein 100-row test cap enforce hua aur truncation flag true tha. UTF-8 aur escaped text ka byte boundary test pass hua. |
| Evidence | Raw rows / metadata | Trace mein attempt, known tool, outcome, elapsed ms, tables, columns, returned row count aur truncation hain. Results, credentials aur filter values trace mein store nahi hote. |

Alternative designs ka comparative benchmark nahi chalaya. Ye choices tested behavior aur known failure modes par based hain.

## Registry

[Config](../../config/tools_config.json) mein per-question total **10 attempts** hain. Unknown aur malformed input total budget consume karte hain. Known tool ki invalid request uske local attempts bhi consume karti hai.

| Tool | Permission | Attempts | Stage 3 |
|---|---|---:|---|
| lookup_values | historian_read | 2 | Enabled, ordered distinct non-NULL values, maximum 25 |
| execute_sql | historian_read | 3 | Enabled, same SQL checks for every caller |
| search_schema | catalog_read | 2 | Disabled, Stage 4 |
| resolve_asset | historian_read | 2 | Disabled, Stage 4 |
| resolve_measurement | historian_read | 2 | Disabled, Stage 4 |
| manage_memory | memory_only | 2 | Disabled, Stage 7 |

Unimplemented tool ko config se enable karne par bhi dispatch unavailable rahega. Dono active [historian tools](../../backend/tools/historian.py) same validation aur read path use karte hain.

## Reproduce

```bash
python -m pytest -q tests/unit/test_tool_session.py
python -m evals.harness.tool_safety
python -m evals.harness.tool_safety --live
python -m pytest -q
```

[Harness result](../../evals/results/stage3_tools_20261228.json) mein 8/8 offline denials, **0 unauthorized database opens** aur 12/12 local synthetic checks pass hue. 12 successful preflights ko extra cases count nahi kiya. Full regression **167 passed in 4.61 s**. Separate Stage 1 accounting fixtures 8/8 pass. Configured historian read-only aur separate memory server read-write checks pass hue.

**Exercise** — `python -m pytest -q tests/unit/test_tool_session.py -k 'concurrent or mutated'` run karo. Pehle predict karo ki preflight ke baad SQL change karne aur budget exhaust karne se reader kitni baar open hoga. Phir test assertions se compare karo.
