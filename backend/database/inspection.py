"""Read-only catalog checks. Only base tables in the configured schema enter the audit."""
from __future__ import annotations

from dataclasses import dataclass

from psycopg import AsyncConnection

from backend.database.catalog import Knowledge
from backend.database.connection import DatabaseError
from backend.settings import Historian


@dataclass(frozen=True)
class Inventory:
    columns: dict[str, tuple[str, bool]]
    primary_keys: dict[str, list[str]]
    foreign_keys: set[tuple[str, str]]
    readable: set[str]
    writable: set[str]
    whole_tables: set[str]


async def read_inventory(conn: AsyncConnection, schema: str) -> Inventory:
    await conn.execute("SET LOCAL search_path = pg_catalog")
    rows = await conn.execute("""
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), NOT a.attnotnull,
               has_column_privilege(c.oid, a.attnum, 'SELECT'),
               has_column_privilege(c.oid, a.attnum, 'INSERT,UPDATE')
                 OR has_table_privilege(c.oid, 'DELETE,TRUNCATE'),
               has_table_privilege(c.oid, 'SELECT')
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE c.relnamespace = to_regnamespace(%s) AND c.relkind IN ('r','p')
          AND NOT c.relispartition AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY c.relname, a.attnum
    """, (schema,))
    columns, readable, writable, whole = {}, set(), set(), set()
    async for name, field, data_type, nullable, can_read, can_write, all_fields in rows:
        key = f"{name}.{field}"
        columns[key] = (data_type, nullable)
        if can_read:
            readable.add(key)
        if can_write:
            writable.add(key)
        if all_fields:
            whole.add(name)

    keys = await conn.execute("""
        SELECT t.relname, k.contype,
               ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY p(i,s)
                     JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=p.i ORDER BY s),
               f.relname, target.attname
        FROM pg_constraint k JOIN pg_class t ON k.conrelid=t.oid
        LEFT JOIN pg_class f ON k.confrelid=f.oid AND f.relnamespace=t.relnamespace
        LEFT JOIN pg_attribute target ON target.attrelid=f.oid AND target.attnum=k.confkey[1]
        WHERE t.relnamespace=to_regnamespace(%s) AND k.contype IN ('p','f')
          AND NOT t.relispartition AND k.convalidated
    """, (schema,))
    primary, foreign = {}, set()
    async for table, kind, fields, target, column in keys:
        if kind == "p":
            primary[table] = fields
        elif target and len(fields) == 1:
            foreign.add((f"{table}.{fields[0]}", f"{target}.{column}"))
    return Inventory(columns, primary, foreign, readable, writable, whole)


def check_inventory(live: Inventory, knowledge: Knowledge, config: Historian) -> None:
    """The reviewed projection must exist exactly. Ignore unrelated ungranted columns."""
    schema = knowledge.checked(config).catalog
    expected = schema.fields()
    if live.writable or live.whole_tables or live.readable - expected.keys():
        raise DatabaseError("Historian role has broader permissions than the reviewed projection")
    for ref, col in expected.items():
        if live.columns.get(ref) != (col.type, col.nullable):
            raise DatabaseError(f"Historian column drift at {ref}")
        if ref not in live.readable:
            raise DatabaseError(f"Missing SELECT grant for {ref}")
    for name, table in schema.tables.items():
        if live.primary_keys.get(name) != table.primary_key:
            raise DatabaseError(f"Primary key drift at {name}")
    projected = {(s, t) for s, t in live.foreign_keys if s in expected and t in expected}
    if projected != {(k.source, k.target) for k in schema.foreign_keys}:
        raise DatabaseError("Historian foreign keys differ from the reviewed projection")
