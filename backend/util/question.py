"""Shared question rules for recall, routing and planning."""
import re

from backend.util.clarification import Choice, Slot

ASSET_PATTERN = r"(?:inv(?:ert[eo]r)?|statcom)[ _-]?\d+"
SIGNAL_PATTERN = r"(?:(?:active|real|reactive) power|voltage|current|frequency|running)"
_HELLO = r"(?:hi|hello|hey|thanks|thank you|good (?:morning|evening|afternoon))"
GREETING = re.compile(rf"{_HELLO}[ !?.]*", re.I)
_GREETING_PREFIX = re.compile(rf"^{_HELLO}\b[ ,!.?]+", re.I)
RESTRICTED = re.compile(r"\b(?:passwords?|secrets?|api keys?|credentials?|connection strings?)\b", re.I)
_SQL_START = re.compile(
    r"^(?:select|with|insert|delete|update|drop|alter|truncate|create|copy|grant|call)\b", re.I
)


def without_greeting(question: str) -> str:
    """Keep the request after a salutation, including short edits like 'Hi, yesterday'."""
    return _GREETING_PREFIX.sub("", question).strip() or question


def is_direct_sql(question: str) -> bool:
    """Routing and private job labels only. ToolSession decides if SQL may run."""
    return bool(_SQL_START.match(question))


def normalize_question(question: str) -> str:
    if type(question) is not str or not question.strip() or len(question) > 2048 or "\x00" in question:
        raise ValueError("Enter a question of 1 to 2048 characters.")
    return question.strip()


class Clarify(Exception):
    """Only fixed English questions, never model text or database errors."""

    def __init__(self, message: str, *, slot: Slot | None = None,
                 choices: tuple[Choice, ...] = (), asset_index: int = 0):
        super().__init__(message)
        self.slot, self.choices, self.asset_index = slot, choices, asset_index


def operation(question: str) -> str:
    words = {"count": r"how many|number of|count", "avg": r"avg|average|mean",
             "sum": r"sum", "min": r"min|minimum|lowest", "max": r"max|maximum|highest"}
    found = [op for op, pattern in words.items() if re.search(rf"\b(?:{pattern})\b", question, re.I)]
    if len(found) > 1:
        raise Clarify("Which single aggregation would you like?", slot="aggregate",
                      choices=tuple(Choice(label=op) for op in found))
    return found[0] if found else "raw"
