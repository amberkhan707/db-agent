# Local ScadaDB · Synthetic data evaluation

**28 Dec 2026 IST · Assistant-executed · Option C**  
ScadaDB par ek fixed test dataset commit hua. Aage ki query evaluation ke liye reference time **28 Dec 2026, 17:00 IST** hai. Readings 27 Dec 00:00 se start hoti hain. Ye static dataset hai. Ismein live readings add karne wala koi process nahi hai.

## Kya badla

| Scope | Actual | Check |
|---|---:|---|
| Approved business tables | 17/17 populated | 5,013 rows |
| Asset catalog aur mappings | 34 rows | 3 assets, 2 types, 5 measurements, 9 asset mappings, 9 units, 4 state labels, 2 status codes |
| Analog / discrete history | 2,958 / 1,479 | 5-minute cadence, 493 time slots |
| Latest / status / general events | 9 / 16 / 13 | Events disabled synthetic identity se linked |
| Alarm configuration / occurrences / notifications / history | 1 / 6 / 2 / 2 | Configuration disabled, notifications cleared, display aur audio off |
| Plant compliance | 493 | Inverter-specific comparisons mein exclude kiya |
| Supporting tables | 3 additional rows | Synthetic vendor, inactive alarm condition, disabled event identity |
| Reader audit | 114 readable, 0 writable columns | 0 whole-table SELECT grants on audited public base tables |

[Seed utility](../../dev/seed_historian.py) sirf local maintenance ke liye hai. Agent ke paas seed ka tool ya admin credential nahi hai. Negative numeric keys aur `SYN_` asset IDs synthetic records ko identify karte hain. `SYNTHETIC_EVENT_SOURCE` application table ka inactive, disabled, deleted-flag wala record hai. Password, token, API key aur user type NULL hain. Koi PostgreSQL login ya role grant create nahi hua.

Pehla dry run host guard par ruka. PostgreSQL ne address mein /32 diya tha. Exact host verify karne ke baad corrected dry run ne counts, event linkage aur transitions check kiye aur rollback hua. Phir same checks ke saath ek transaction commit hua. Koi existing row replace nahi hui. Utility koi bhi approved table populated milne par insert se pehle rukti hai.

## Mappings aur test cases

| Signal | Fixture rule |
|---|---|
| Assets | INV01 → SYN_INV01, INV02 → SYN_INV02, STATCOM01 → SYN_STATCOM01 |
| Time | record_timestamp naive IST, transmit_timestamp usually 2 seconds later. Interval start included, end excluded. |
| Default status | Fixture mein latest asset_status row. Discrete running tag mein 0 = OFF aur 1 = ON. |
| Quality | 0 aur 1 raw rakhe. Quality 0 ke saath bhi INV01 reading available hai. |
| Alarm | Har alarm_events row ek synthetic trigger hai. Ek notification ke andar 3 triggers hain. |
| Power | Measured active_power aur active_power_setpoint separate kW tags hain. Reactive power kVAr mein hai. |
| Missing / duplicate | INV02 active power 28 Dec 09:00 absent. Reactive power 16:45 NULL. 27 Dec 12:00 par conflicting reactive readings hain. |

[Post-seed live audit](../../evals/results/stage3_synthetic_metadata_20261228.json) mein latest 500 analog aur 500 discrete rows ke asset, measurement, asset type aur units sab match hue. Earlier duplicate us bounded sample ke bahar hai. [Dedicated check](../../evals/results/stage3_tools_20261228.json) ne same key par do different values confirm ki.

**Decision** — Local testing ke liye repeatable fixture use karo. Real plant ke 6 business terms abhi unresolved hain. [Original Stage 2 evidence](database_metadata_eval.md) aur shared business dictionary unchanged hain. ScadaDB ko dekhne wale doosre local clients ko bhi synthetic data dikh sakta hai.

## Read-only verification

```bash
python -m evals.harness.metadata --live
python -m evals.harness.tool_safety --live
```

Seed dobara chalane ki zarurat nahi hai. Eval harness fixed dates use karta hai. Agar history retention se data expire ho jaata hai toh reference counts fail honge. Harness missing data ko automatically recreate nahi karta.
