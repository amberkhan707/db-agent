"""Build only the dependencies selected by the local configuration."""
from functools import partial

from backend.agent.routing import RouteDecision
from backend.agent.service import Agent
from backend.database.catalog import load_knowledge
from backend.database.connection import inspect_historian, server_identity
from backend.database.inspection import check_inventory, read_inventory
from backend.llm.provider import build_llm_client
from backend.settings import ConfigurationError, Settings, load_secrets, load_settings


async def local_agent(*, fixture=False, summarize=True, settings: Settings | None = None) -> Agent:
    cfg = load_settings() if settings is None else Settings.model_validate(settings)
    cfg.check_runtime()
    features = cfg.active
    db = cfg.databases.historian
    if fixture and (db.host, db.database, db.port) != ("127.0.0.1", "ScadaDB", 5432):
        raise ValueError("Fixture mode requires local ScadaDB")
    secrets = load_secrets()
    source = partial(inspect_historian, db, secrets)
    memory = None
    async with source() as conn:
        check_inventory(await read_inventory(conn, db.schema_name), load_knowledge(db), db)
        if features.memory:
            from backend.tools.memory import PostgresMemory
            memory = PostgresMemory(cfg, secrets, historian_identity=await server_identity(conn))

    def client(purpose):
        return build_llm_client(cfg.llm.select(purpose), secrets.api_key(purpose))

    planner = client("planner")
    router = None
    if cfg.llm.route.mode == "local":
        router = build_llm_client(cfg.llm.select("route"), schema=RouteDecision)
    rewriter = None
    if features.followups and cfg.llm.recall.mode == "local":
        rewriter = build_llm_client(cfg.llm.select("recall"))
    generator = client("sql_generator") if features.sql_generator else None
    summarizer = None
    if features.summarizer and summarize:
        try:
            summarizer = client("summarizer")
        except ConfigurationError:
            pass  # Local verified facts remain available without a summary key.
    return Agent(cfg, source, planner, generator, fixture=fixture, summarizer=summarizer,
                 memory=memory, router=router, rewriter=rewriter)
