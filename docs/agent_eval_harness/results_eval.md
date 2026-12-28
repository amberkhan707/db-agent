# Stage 6 · Table preview aur CSV

**28 Dec 2026 · Assistant-executed · Local synthetic ScadaDB, offline fixtures aur disposable PostgreSQL 17**

“Last 50 Analog data of a invertor2?” mein user ko latest 50 timestamps chahiye. Ek timestamp ki measurements alag columns mein aati hain. Live run mein pehle page par 10 timestamps dikhe, 5 pages mila kar 50 mile aur CSV mein bhi wahi 50 mile. Summary ne missing cell bhi report kiya.

```text
ToolSession → read-only SQL → result checks → complete timestamps
                                            ↓
                           UTF-8 CSV mein fit hone wali rows
                              ├─ preview, sort, filter, page
                              ├─ original retrieved CSV
                              └─ verified facts → summary
```

## Decision aur measurement

| Field | Details |
|---|---|
| Problem | Preview aur download ke records match karein. CSV 2,000,000 bytes ke andar rahe. |
| Options | Fixed row count, JSON ka byte count, ya actual encoded CSV ka byte count. |
| Selected | Header, quotes, commas aur CRLF ke saath har UTF-8 record encode karke size check karna. Unicode aur escaping se byte count badalta hai. |
| Parameters | 10 rows/page, 30 minutes expiry, 32 cached results. SQL read par 10,000 rows aur 4,000,000 intermediate JSON bytes ki alag ceilings hain. |
| Pass condition | Zero CSV size violations, zero split records, har page aur CSV ki har cell expected retained data se match kare. Doosre owner aur expired result ko access na mile. |
| Result | 6/6 offline boundary checks aur 4/4 local DB cases pass. Alternate approaches ke performance numbers measure nahi kiye. |

## Evidence

| Test | Observed result |
|---|---|
| 8,000 Unicode rows, offline | 6,356 complete rows, 1,999,937 bytes. Agli row fit nahi hui. |
| Exact boundary, offline | 2,000,000 bytes accept hue. Wahi input 1,999,999 ki limit par dene se poori last row hati. |
| Owner aur expiry, offline | Doosre owner ka access deny hua. Controlled clock 1,800 seconds aage karne par same owner ko bhi access nahi mila. Page access se expiry extend nahi hui. |
| 6,000 events, disposable PG17 | CSV 1,999,500 bytes se badi aur 2,000,000 ke andar rahi. Latest event ID 6000 tha. Oldest skipped row filter se bhi nahi mili. |
| Local CLI, read-only | 2,958 rows ki 126,028-byte CSV. `inv01` substring par 1,479 matches. Descending page 2 ki 10 rows independently sorted CSV se match hui. File mode `0600` aur existing file overwrite denial verify kiya. |

**Initial failures** — Disposable insert mein required `event_type` missing tha. Fixture mein 533 add karke test pass hua. CLI check ne pehle exact ID `INV01` assume ki thi. Actual synthetic ID `SYN_INV01` thi. Corrected check ne case-insensitive substring aur poora second page CSV se compare kiya.

## Ek hi result par kaam kaise hota hai

- [ResultStore](../../backend/agent/results.py) ek random handle aur trusted host ka owner key check karta hai. Public answer mein preview, summary aur handle milta hai. Owner, SQL aur tool traces internal hain.
- Generated time-series mein latest rows pehle aati hain. Direct SQL ka order preserve hota hai. Latest data chahiye toh explicit `ORDER BY record_timestamp DESC` do. Bina order ke latest hone ki guarantee nahi hai.
- [Result checks](../../backend/agent/queries.py) mein read limit pivot ke beech aaye toh oldest uncertain timestamp drop hota hai. Required N complete groups mil gaye toh request complete hai. Incomplete transition history se count publish nahi hota.
- CSV limit ya read limit par partial result ka reason dikhta hai. Header ya pehli complete row fit na ho toh narrower query ka message milta hai. Empty result ki CSV mein header hota hai.
- Filters case-insensitive substring match karte hain. Multiple filters AND se combine hote hain. Sort mein NULL last hai. Pagination aur filtering sirf retained rows par hoti hain. Download mein original retained rows rehti hain.
- Formula jaise text ke aage CSV mein apostrophe add hota hai. Numeric negative readings preserve hoti hain. NULL unquoted blank aur empty string quoted blank hai. Kuch CSV readers dono ko blank dikhate hain.
- Cache ek process ki RAM mein hai. 30 minutes upper limit hai. Restart, explicit clear ya 32 entries ke baad oldest eviction se result jaldi hat sakta hai. CLI exit par cache chala jaata hai. User ki saved CSV disk par rehti hai. Browser session binding aur UI Stage 8 mein verify honge.

## Khud verify karo

Activated virtualenv se pehli command offline chalegi. Doosri local synthetic ScadaDB ko read karegi. CSV ke liye naya filename do.

```bash
python -m evals.harness.results
python -m backend.agent --fixture --no-summary --csv readings.csv --page 2 --sort measurement_value --descending --filter asset_id=inv01 "SELECT asset_id, record_timestamp, measurement_value FROM lntds_analog_data ORDER BY record_timestamp DESC"
```

**Exercise** — Preview mein `matched_rows` aur `returned_rows` compare karo. CSV ka row count kis field se match karega? Filter sirf view par lagta hai, isliye CSV mein `returned_rows` data records aur ek header milega.

[Measured run](../../evals/results/stage6_results_20261228.json) · [Boundary tests](../../tests/unit/test_results.py) · [PostgreSQL test](../../tests/integration/test_postgres.py) · [Summary evaluation](summary_eval.md)
