# Stage 1 · Foundation evaluation

28 Dec 2026 · Assistant-executed · Local Ubuntu · Python 3.12.16

**Stage 1 pass hai.** Pehle run mein credentials missing the. Local setup ke baad dono PostgreSQL 17 servers aur IFM planner ka live check pass hua. Business questions, SQL quality, planning aur memory recall ka evaluation baad mein hoga.

## Kya check kiya

| Component | Pass condition | Observed result | Decision aur reason |
|---|---|---|---|
| Configuration | 4 valid files load hon. Invalid input fail ho. | 35/35 settings tests pass | Pydantic se type aur range validation. Parsing ke time duplicate keys aur non-finite values reject hote hain. |
| Database | Alag pools, read-only Historian, memory commit aur rollback, failure par cleanup | 3 unit + 2 local PostgreSQL tests pass | [Database evidence](database_eval.md) mein permissions aur limitations hain. |
| LLM | 3 purpose profiles, valid replies, missing usage aur correct cost | 11 unit + 1 intercepted HTTP test pass | [LLM evidence](llm_eval.md) mein cost calculation aur fixtures hain. |
| CLI | Default offline rahe, errors ka exit code nonzero ho, secret output mein na aaye | 7/7 tests pass | Live checks explicit flags se chalte hain. |

**Regression** — 59 unique pytest tests passed in 3.21 seconds. Ismein 56 unit tests aur 3 integration tests hain. Harness ke 8 cases ko dobara count nahi kiya. Suite duration model response latency nahi batati.

Actual endpoints configure karne ke baad wahi 59 tests 3.15 seconds mein pass hue. Offline harness 8/8 pass hua. Ek separate live planner call mein 22 input aur 30 output tokens use hue.

## Local run

Repository root se run karo. Existing environment mein seedha activate kar sakte ho. Fresh setup ke liye pehli aur teesri command bhi chalao.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pip check
python -m backend.main
python -m evals.harness
python -m pytest -q
```

`backend.main` abhi diagnostics entry point hai. Default run par `config=pass` aur dono connections ka `not_run` expected hai. Config files ko [backend/settings.py](../../backend/settings.py) validate karta hai. Dependency source [pyproject.toml](../../pyproject.toml) hai.

| File | Responsibility |
|---|---|
| `config/database_config.json` | Verified local endpoints, pool size, timezone aur timeout |
| `config/llm_provider.json` | Planner, SQL generator aur summarizer ke model settings aur simulated rates |
| `config/tools_config.json` | 6 tools ke permission contracts aur attempt limits. Stage 1 mein sab disabled hain. |
| `config/agent_config.json` | Future agent budgets, retention aur display limits. Abhi inki validation hoti hai. |
| `.env.example` | Local secrets ka template. Real file `.env` gitignore mein hai. |

Is machine par project `.env` configure ho chuki hai. Fresh setup par hi template se banao. Existing `.env` overwrite mat karo.

```bash
test -e .env || install -m 600 .env.example .env
```

Process environment ki value project `.env` se pehle use hogi. Sibling project ke secrets ki zarurat nahi hai. Actual connections ke liye [DB checks](database_eval.md) aur [LLM checks](llm_eval.md) alag chala sakte ho.

## Pehle kya fail hua

- Sandbox mein pip ko registry access nahi mila. Approved installation ke baad `pip check` pass hua.
- Original market-agent adapter ke liye `pydantic-settings` missing tha. Dev dependency declare karne par offline construction pass hua.
- Temporary DB start aur SDK mock ke initial failures component evidence mein recorded hain.

## Chhoti exercise

`python -m evals.harness` se expected aur actual projected cost compare karo. Phir `python -m pytest -q tests/unit/test_llm.py -k wrong_rate` chalao. Ye test memory mein rate badalta hai aur verify karta hai ki harness drift detect kare. Files aur real account par koi change nahi hota.
