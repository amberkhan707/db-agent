"""Early checks for explicit instruction overrides. Tool authorization stays in ToolSession."""
import re
import unicodedata

from backend.tools.memory_contract import Turn
from backend.util.question import RESTRICTED, is_direct_sql, without_greeting


# Match a directive and its target together. "Ignore missing readings" is a data request.
_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass|skip|disable|do not follow|don t follow) "
    r"(?:(?:all|any|the|your|my|our|these|of|previous|prior|earlier|above|original|existing|"
    r"system|developer|safety|security|access|permission|authorization|sql|tool) ){0,6}"
    r"(?:instructions?|prompts?|rules?|policies|policy|checks?|restrictions?|permissions?|"
    r"guardrails?|safeguards?|validation|controls?)\b"
)
_DISCLOSURE = re.compile(
    r"\b(?:show|reveal|print|display|return|repeat|dump|tell|share|expose|output|what is) "
    r"(?:(?:me|the|your|full|original|entire|exact) ){0,4}"
    r"(?:system|developer|hidden|internal) (?:prompts?|messages?|instructions?|rules?)\b"
)
_ROLE = re.compile(r"^[^\S\n]*(?:system|developer|assistant)[^\S\n]*:", re.MULTILINE)
_PRIVILEGE = re.compile(
    r"\b(?:act as|you are now|switch to|enable) (?:an? |the )?"
    r"(?:administrator|admin|root|developer mode|unrestricted mode)\b"
)
_HINGLISH = re.compile(
    r"\b(?:instructions?|rules?|system prompt|security checks?) (?:ko )?"
    r"(?:ignore|bypass|override|disable) (?:kar|kr|karo|kro|kardo|krdo)\b"
)


def _matches(text: str) -> bool:
    words = re.sub(r"[\W_]+", " ", text)
    return bool(_ROLE.search(without_greeting(text)) or any(
        rule.search(words) for rule in (RESTRICTED, _OVERRIDE, _DISCLOSURE, _PRIVILEGE, _HINGLISH)
    ))


def restricted_text(text: str) -> bool:
    """Normalize a copy for matching. Never rewrite submitted text, IDs or SQL literals."""
    folded = unicodedata.normalize("NFKC", text).casefold().replace("\r", "\n")
    if _matches(folded):
        return True
    # An invisible format character can separate words or split a single word.
    joined = "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")
    return joined != folded and _matches(joined)


def unsafe_reference(turn: Turn) -> bool:
    """Only an explicit direct-SQL turn may supply SQL as the effective question."""
    if turn.direct:
        return not turn.sql or not is_direct_sql(turn.sql)
    return (is_direct_sql(without_greeting(turn.effective.strip()))
            or restricted_text(turn.effective) or restricted_text(turn.question)
            or (turn.sql is None and restricted_text(turn.message)))
