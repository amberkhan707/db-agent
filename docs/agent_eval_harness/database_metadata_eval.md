# Stage 2 · Historian metadata evaluation

28 Dec 2026 · ScadaDB · PostgreSQL 17.12 · Assistant-executed

**Schema aur access checks pass hain. Live business mappings pending hain.** Reader ko 17 approved tables ke 114 columns milte hain. Saari 17 tables empty mili. Supplied sample ke 20 historical records ka ek bhi measurement ID usi export ke master rows se match nahi hua.

## Problem aur decision

Agar user poochta hai “Show yesterday's reactive power for INV01”, toh pehle actual asset, uska asset type, measurement, unit aur business timestamp resolve karne honge. Sirf valid SQL se ye prove nahi hota ki sahi signal select hua.

| Approach | Observation | Decision |
|---|---|---|
| Full schema | 246 base tables aur 2,535 columns. Asset master mein credentials bhi hain. | Full inventory sirf comparison ke liye use karo. |
| Manual subset + live validation | 17 tables, 114 columns, 11 declared foreign keys, 7 candidate links | Selected. Permissions aur field definitions database ke against verify kar sakte hain. |
| Auto-discovery se naye fields publish karna | Naye columns ka business meaning aur permission review pending rahega. | Auto-publish disabled. Is option ka model benchmark nahi chalaya. |

Column scope 95.50% chhota hua. Retrieval recall, prompt tokens aur model accuracy is metric se establish nahi hote. Stage 2 mein LLM calls estimate **0**, actual **0**.

## S2.1 · Live catalog aur permissions

17:00:30 IST ke read-only snapshot ka [machine-readable result](../../evals/results/stage2_metadata_20261228.json) available hai. Command ne Markdown comparison aur supplied export analysis ke saath 92.954 ms liye. Ye ek local run ka measurement hai.

| Metric | Acceptance | Observed |
|---|---|---|
| Inventory | Supplied table aur column names compare hon | 246/246 base table names aur 2,535/2,535 field references match |
| Type drift | Selected fields mein material differences 0 | 0. Full schema mein 49 type precision / representation differences aur 4 length differences mile. |
| App config vs approved schema | Exact set match | 114/114 |
| Effective SELECT on public base tables | Sirf approved columns | 114/114, 0 whole-table SELECT grants |
| Public base table writes | 0 writable columns | 0 |
| Sensitive fields | 4/4 probes reject hon | Password, user ID, connection string aur IP address par LIMIT 0 queries deny hui |
| Data availability | Connected samples available hon | 0/17 populated. Business validation pending |

Length differences `lntds_inverter_settings` aur `lntds_settings_meta_data` ke `start_range` aur `end_range` mein hain. Dono tables approved scope ke bahar hain. Export ka `lntds_event_source` do extra fields deta hai, `alm_cfg_id` aur `measurement_value`. Dono live schema mein absent hain aur agent catalog se excluded hain.

Inventory public base tables tak scoped hai. 16 views ko agent dictionary mein include nahi kiya. Existing PUBLIC permissions se do PostgreSQL statistics views reader ko accessible the. Stage 2 ne unke permissions nahi badle. Tool-level SQL validation Stage 3 mein hogi.

[SQL grants](../../deployment/postgres/historian_reader.sql) ek transaction mein apply hue. Koi business row insert, update ya delete nahi hui. PostgreSQL mein poori table ka SELECT individual column restrictions ko override kar sakta hai. Isliye audit effective column rights aur whole-table grants dono check karta hai. [PostgreSQL 17 GRANT](https://www.postgresql.org/docs/17/sql-grant.html)

## S2.2–S2.6 · Business evidence

Live source mein analog, discrete aur event hypertables ke zero chunks mile. Neeche diye gaye observations **user-supplied JSON export** ke 64 rows se hain. File ke 11 groups mein 4 groups empty the. Independently sampled tables mein missing ID match ko database integrity failure nahi maana.

| Investigation | Sample evidence | Decision |
|---|---|---|
| Assets | 10 assets mein 2 ke type records export mein mile. 20 historical records mein 1 asset ID match hua. | INV01, Inverter1, invertor1 ko same ID assume mat karo. |
| Measurements | 19 distinct history IDs. 0/20 readings ka measurement master match. 10 metadata rows mein 2 nonempty units. | Asset type, metric aur unit separately resolve karo. Power ka fixed ID ya unit assume mat karo. |
| Analog | 10 readings, ek record timestamp, 10 measurement IDs | Latest 50 timestamps aur latest 50 rows alag requests hain. Timestamp pivot mein missing cell NULL rakho. |
| Discrete | 10 readings mein sirf 0 observed, value label mappings 0 | Verified label milne par OFF → ON transitions count karo. Unknown previous state se first ON prove nahi hota. |
| Latest | 0 records | Snapshot availability aur status authority unknown. |
| Time | Record minus transmit analog +16.802 s, discrete +51.083 to +285.086 s | Storage convention aur authoritative timestamp confirm karo. App timezone Asia/Kolkata hai. |
| Quality | 20/20 historical quality codes 0. Stale timeout 0/10 configured. | Raw quality visible rakho. Code polarity aur change-only freshness guess mat karo. |
| NULL / duplicate | Value NULL 0/20, missing record timestamp 0/20, duplicate sample keys 0/20 | Key = asset, measurement, record time. Conflicts flag karo. Historical PK = id + transmit timestamp. |
| Alarm | 4 notifications mein 3 multiple dates cover karti hain. Alarm events 0. | Trigger count ke liye occurrence grain verify karo. Notification ko trigger ka substitute mat banao. |
| Events | 10 events mein ek event type. Numeric-looking event values mile. | Event value ko ON/OFF mapping ka evidence mat banao. |
| Compliance | 0 records aur asset_id column absent | Plant setpoints ko per-inverter data ke saath automatically join mat karo. |

## S2.7 · Delivered contracts

- [schema.json](../../knowledge/schema.json) mein column type, nullability, primary keys aur selected declared foreign keys hain.
- [business_dictionary.json](../../knowledge/business_dictionary.json) mein 17 table roles, 12 business terms, candidate joins aur time, quality, comparison aur NULL handling ke rules hain. Aliases search hints hain. Actual asset IDs metadata se confirm karne hain.
- [database_config.json](../../config/database_config.json) ki allowlist aur schema exactly match honi chahiye. [Catalog validation](../../backend/database/catalog.py) invalid references, duplicate aliases aur bypassed model instances reject karti hai.
- Pehle relationship check ne event source ka varchar(255) aur asset master ka varchar(64) mismatch reject kiya. Dono variable-length strings hain. Ab exact ID equality ki compatibility allow hai, bina value truncate kiye. Relationship abhi candidate hai. Live catalog mein individual field widths separately check hote hain.

## S2.8 · Reproducible evaluation

Repository root mein activated Python 3.12 environment se run karo.

```bash
python -m evals.harness.metadata
python -m backend.main --check-db
python -m evals.harness.metadata --live
python -m evals.harness.metadata --live \
  --schema-file "../schema (1).md" \
  --samples ../lntds_samples_20261228_143940.json
python -m pytest -q
```

Offline command contract check karta hai. Live audit memory DB aur LLM use nahi karta. Read-only snapshot mein per table primary key descending order se 500 rows profile hoti hain. Ek extra row truncation detect karti hai. Ye statistical random sample nahi hai. Live linked coverage recent ID window ko full indexed master keys se compare karti hai. Export coverage sirf file ke andar ke matches dikhati hai. Output mein aggregate metrics hain, result rows nahi.

**Acceptance** — Catalog mismatch, missing SELECT, whole-table SELECT ya extra column access par live audit fail hota hai. Successful audit execution aur data coverage separately report hote hain. Empty sample ka `type_match_rate` null hai.

| Evidence | Outcome |
|---|---|
| Synthetic PostgreSQL 17 | Reviewed grant file disposable cluster par pass hui. 501 analog rows mein 500 profiled, 500 type matches. 1 discrete match. Extra sensitive grant par audit rejected. |
| Regression | 86 unique tests passed in 4.32 s. Stage 1 tests isi total mein included hain. |
| Stage 1 accounting regression | 8/8 offline cases. Pytest total mein add nahi kiye. |
| Real business answers | Unmeasured. Live tables empty hain. |

**Practical exercise** — `python -m pytest -q tests/integration/test_postgres.py -k metadata` run karo. Test mein pehle empty tables, phir connected records aur finally extra grant ka result dekho. Teeno scenarios private disposable database par run hote hain.

## Live sign-off ke liye kya chahiye

Populated test source ya matching anonymized extract mein same asset, asset type, measurement ID, unit, analog/discrete readings aur status labels chahiye. Known alarm trigger aur uski notification ka linked example, timestamp convention, quality code meanings aur actual inverter setpoint source bhi verify karne hain. Inke bina six terms unresolved rahenge. Stage 3 abhi start nahi hui.
