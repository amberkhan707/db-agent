"""Local agent. Preview up to ten rows and optionally save the bounded CSV."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import stat
import sys

from psycopg import Error

from backend.agent import PageRequest, SessionKey, local_agent
from backend.database.connection import open_databases
from backend.settings import load_secrets, load_settings
from backend.tools import ToolError


def _save(path: Path, content: bytes):
    # User-requested copy only. Never overwrite an existing file or follow an existing symlink.
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(content)


def _read_key(path: Path) -> SessionKey:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Session key must be private")
        return SessionKey(token=stream.read(44).decode("ascii"))


async def run(args):
    settings = load_settings()
    features = settings.active
    if not features.memory and (args.setup_memory or args.session_file):
        print("Session memory is disabled.", file=sys.stderr)
        return 1
    if args.csv and not features.csv_export:
        print("CSV export is disabled.", file=sys.stderr)
        return 1
    if not features.result_cache and (args.page != 1 or args.filter or args.sort or args.descending):
        print("Paging, filtering and sorting require the result cache.", file=sys.stderr)
        return 1
    if args.setup_memory:
        from backend.tools.memory import setup_memory
        async with open_databases(settings.databases, load_secrets()) as db:
            await setup_memory(db)
            print("Memory schema ready.")
        return 0
    agent = await local_agent(fixture=args.fixture, summarize=not args.no_summary, settings=settings)
    key = None
    if args.session_file:
        if args.new_session:
            key = await agent.start_session()
            try:
                _save(args.session_file, key.token.encode("ascii"))
            except OSError:
                await agent.clear_session(key)
                raise
            if not args.question:
                print("Session created.")
                return 0
        else:
            key = _read_key(args.session_file)
        if args.clear_session:
            await agent.clear_session(key)
            print("Session cleared. The key file can no longer open this session.")
            return 0
        if args.resume:
            await agent.resume_session(key)
            if not args.question:
                print("Session resumed.")
                return 0
        if args.history:
            print(json.dumps(await agent.history(key), indent=2, ensure_ascii=False))
            return 0
    answer = await agent.ask(args.question, session=key, reply_to=getattr(args, "reply_to", None),
                             progress=lambda stage: print(stage, file=sys.stderr, flush=True))
    output = answer.public()
    if answer.preview and answer.preview.result_id:
        key = answer.preview.result_id
        filters = {}
        for item in args.filter:
            column, sep, text = item.partition("=")
            if not sep or not column or column in filters:
                raise ValueError("Invalid filter")
            filters[column] = text
        options = PageRequest(page=args.page, sort_by=args.sort, descending=args.descending, filters=filters)
        page = agent.results.page(key, owner=answer.owner, options=options)
        output.update(page.model_dump(mode="json"))
        # No token for a cache that disappears as soon as this one-shot command exits.
        output.pop("result_id")
        if args.csv:
            _save(args.csv, agent.results.download(key, owner=answer.owner))
            output["saved_csv"] = str(args.csv)
    output.pop("expires_in_seconds", None)
    print(json.dumps(output, indent=2, allow_nan=False, ensure_ascii=False))
    return int(answer.status in {"failed", "rejected"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", nargs="?")
    parser.add_argument("--session-file", type=Path, help="Private session key file, never printed")
    parser.add_argument("--reply-to", help="Answer the current clarification by its ID in the same session")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--new-session", action="store_true", help="Create a session in a new private key file")
    action.add_argument("--history", action="store_true", help="Show up to 100 recent saved turns without SQL or rows")
    action.add_argument("--resume", action="store_true", help="Explicitly unlock an idle session with its private key")
    action.add_argument("--clear-session", action="store_true", help="Erase this session and revoke its key")
    action.add_argument("--setup-memory", action="store_true", help="Install or migrate the memory schema")
    parser.add_argument("--fixture", action="store_true", help="Use local synthetic status and signal meanings")
    parser.add_argument("--csv", type=Path, help="Save the full retrieved CSV to a new file")
    parser.add_argument("--page", type=int, default=1, help="Preview page (starts at 1)")
    parser.add_argument("--sort", help="Sort the preview by a result column")
    parser.add_argument("--descending", action="store_true")
    parser.add_argument("--filter", action="append", default=[], metavar="COLUMN=TEXT",
                        help="Case-insensitive substring filter on the preview, repeat for other columns")
    parser.add_argument("--no-summary", action="store_true", help="Skip the model and use local facts only")
    logging.getLogger("psycopg.pool").setLevel(logging.ERROR)
    args = parser.parse_args()
    if args.reply_to is not None and (not args.session_file or not args.question or args.new_session):
        parser.error("Use --reply-to with an existing --session-file and a reply.")
    if (args.new_session or args.resume or args.history or args.clear_session) and not args.session_file:
        parser.error("Specify --session-file for session commands.")
    maintenance = args.setup_memory
    if (maintenance and args.session_file) or ((maintenance or args.history or args.clear_session) and args.question):
        parser.error("Use session administration commands separately.")
    if not any((args.question, args.new_session, args.history, args.resume, args.clear_session, maintenance)):
        parser.error("Supply an English question, SQL or session command.")
    try:
        status = asyncio.run(run(args))
    except FileExistsError:
        print("File already exists. Choose a new path.", file=sys.stderr)
        status = 1
    except ToolError as exc:
        print("Session locked. Use --resume with its private key file." if str(exc) == "session_idle"
              else "Session unavailable. Check the key, expiry and memory server.", file=sys.stderr)
        status = 1
    except (ValueError, RuntimeError, OSError, LookupError, Error):
        print("Check the question, view options, private file permissions and local configuration.", file=sys.stderr)
        status = 1
    raise SystemExit(status)
