# Stage 1 · PostgreSQL connection evaluation

28 Dec 2026 · Assistant-executed · Pehla run 2 disposable PostgreSQL 17.12 servers par hua, 0 business DB connections. Baad mein actual local setup separately verify hua.

## Decision

Historian ke liye restricted reader aur agent state ke liye writer alag servers par rahenge. [Connection manager](../../backend/database/connection.py) dono ke independent async pools banata hai. Agar second server fail ho jaaye toh pehla pool bhi close hota hai.

| Check | Expected | Observed |
|---|---|---|
| Historian fixture | Read chale, write reject ho | SELECT se 41 mila. INSERT par ReadOnlySqlTransaction mila. Role ke paas INSERT grant bhi nahi tha. |
| Memory fixture | Commit persist ho, failed transaction rollback ho | Initial 41 + committed 42 = 83. Aborted 43 include nahi hua. |
| Isolation | Memory write se source unchanged rahe | Historian sum 41 raha. |
| Role guard | Administrative account reject ho | Memory admin reject hua aur dono pools close hue. |
| Invalid copied config | Pool create hone se pehle reject ho | Dono roles par pass |
| Simulated timeout | Redacted error aur cleanup | Dono pools close hue. Sensitive exception text output mein nahi aaya. |

Initial sandbox run Unix socket bind restriction ki wajah se setup mein fail hua. Approved rerun private Unix sockets par pass hua. TCP disabled tha. Tests ke baad temporary clusters remove ho gaye.

## Repeatable integration test

```bash
python -m pytest -q tests/integration/test_postgres.py
```

Test ke liye normal non-root Ubuntu user aur PostgreSQL 17 server binaries chahiye. Default path `/usr/lib/postgresql/17/bin` hai. Custom path ke liye `PG17_BIN` set kar sakte ho. Missing binaries par test skip hota hai. Skip ka matlab pass nahi hai.

## Actual servers

**Initial status — Pending.** Initial `--check-db` run ne `Missing HISTORIAN_DB_USER` report kiya. Koi business database connection nahi bana.

**Follow-up — Pass.** Same Ubuntu machine par do alag PostgreSQL 17.12 instances configure kiye. Ports 5433 aur 5434 purane clusters ke liye configured the, isliye memory ko 5435 diya. App roles ke separate passwords sirf local `.env` mein hain. Historian admin password ko project config mein store nahi kiya.

| Target | Endpoint | App role | Verified |
|---|---|---|---|
| `ScadaDB` | `127.0.0.1:5432` | `db_agent_reader` | Direct login aur app pool dono mein read-only mode on. Timezone Asia/Kolkata. |
| `db_agent_state` | `127.0.0.1:5435` | `db_agent_memory` | Read-write pool pass. Separate transaction mein CREATE, INSERT aur SELECT pass hue. Rollback ke baad test table absent thi. |

Historian role ko CONNECT aur schema USAGE diya. `public` schema mein CREATE permission aur writable relations zero mile. Existing PUBLIC grants se sirf `pg_stat_statements` aur `pg_stat_statements_info` views readable hain. Business rows nahi padhi gayi. Stage 2 ke approved column grants aur application allowlist pending hain.

## Local service

[User service](../../deployment/systemd/db-agent-memory.service) enabled aur active hai. Local data `~/.local/share/db-agent/pg17-memory` mein hai. Service user login par start hoti hai. Linger disabled hai, isliye logout ke baad service availability guaranteed nahi hai. TCP listener sirf loopback par hai.

```bash
systemctl --user status db-agent-memory.service
python -m backend.main --check-db
```

Probe version, database name, transaction mode aur elevated role flags check karta hai. Configured endpoints aur server port plus start time se obvious collisions detect karta hai. Ye physical server identity ka guarantee nahi hai. Live probe business tables nahi padhta aur memory par test write nahi karta.

**Limit** — Memory DB ready hai. LangGraph checkpoints aur LangMem tables Stage 7 mein banenge.
