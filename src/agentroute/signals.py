from __future__ import annotations

import re
from collections.abc import Iterable

from .model_selection import MODEL_FAMILIES, DirectModelError
from .models import ReasonCode, RouteContext, ScoreContribution

MECHANICAL = re.compile(
    r"\b(rename|typo|format|lint|update (?:the )?import|change (?:the )?(?:label|text)|"
    r"add (?:a )?field|simple crud|bump (?:the )?version)\b",
    re.IGNORECASE,
)
READ_ONLY_RETRIEVAL = re.compile(
    r"(?:\b(?:fetch|get|pull|read|open|show|list|look\s+up|check|inspect)\b"
    r"[^\n]{0,100}\b(?:comment|issue|pr|pull request|status|thread|page|url|link)\b)"
    r"|(?:\b(?:fetch|get|pull|read|open|show|check|inspect)\b[^\n]{0,140}https?://)",
    re.IGNORECASE,
)
SIMPLE_CONTEXT_QUESTION = re.compile(
    r"^\s*(?:did(?:n't| not)?\s+we|did\s+we|have\s+we|had\s+we|"
    r"was(?:n't| not)?\s+(?:that|this)|what\s+did\s+(?:he|she|they|we))\b"
    r"[^\n]{0,180}[?]?\s*$",
    re.IGNORECASE,
)
READ_ONLY_STATUS = re.compile(
    r"(?:\bany\s+outstanding\s+(?:commits?|changes?|issues?|tasks?|prs?|pull requests?)\b)"
    r"|(?:^\s*(?:is|are|was|were|has|have)\b[^\n]{0,120}"
    r"\b(?:fixed|solved|resolved|working|healthy|up|done|merged|deployed|pushed)\b[?]?\s*$)"
    r"|(?:\b(?:status|state)\s+of\b)",
    re.IGNORECASE,
)
BOUNDED_COMMUNICATION = re.compile(
    r"^\s*(?:please\s+)?(?:reply|respond|send|post)\b[^\n]{0,160}"
    r"\b(?:slack|thread|message|comment|email)\b[^\n]{0,80}$",
    re.IGNORECASE,
)
CREDENTIAL_EXPOSURE = re.compile(
    r"(?:\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|"
    r"password|secret)\b\s*(?:is\s+|[:=]\s*)[\"']?"
    r"(?!\[?(?:redacted|hidden|masked)\]?\b)[A-Za-z0-9_./+=-]{12,})"
    r"|(?:\bapikey_[0-9a-f]{32}_[0-9a-f]{64}\b)"
    r"|(?:-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)",
    re.IGNORECASE,
)
OPERATIONAL_INCIDENT = re.compile(
    r"\b(?:production|prod|outage|incident|critical alert|service unavailable|flapping)\b",
    re.IGNORECASE,
)
DEBUGGING = re.compile(r"\b(debug|root cause|why (?:does|is|did)|still (?:fails|broken))\b", re.I)
ARCHITECTURE = re.compile(
    r"\b(architecture|redesign|rearchitect|system design|cross[- ]cutting)\b", re.I
)
SECURITY = re.compile(
    r"\b(security|vulnerab\w*|oauth|authentication|authorization|permission\w*)\b", re.I
)
CONCURRENCY = re.compile(
    r"\b(race condition|deadlock|concurren|distributed lock|cross[- ]process)\b", re.I
)
MIGRATION = re.compile(r"\b(migration|zero[- ]downtime|schema change|backfill)\b", re.I)
PERFORMANCE = re.compile(r"\b(performance|latency|throughput|memory leak|profil(?:e|ing))\b", re.I)
APPROVAL = r"(?:yes|yep|yeah|ok(?:ay)?|sounds good)"
CONTINUATION = (
    r"(?:do it|go ahead|continue|keep going|resume|implement (?:it|that)|"
    r"finish (?:it|that)|proceed)"
)
APPROVAL_SEPARATOR = r"(?:\s*[,;:\u2014-]\s*|\s+)"
CONFIRMATION_BODY = (
    rf"(?:please\s+)?(?:{APPROVAL}(?:{APPROVAL_SEPARATOR}(?:please\s+)?"
    rf"{CONTINUATION})?|{CONTINUATION})(?:[,\s]+please)?"
)
CONFIRMATION = re.compile(rf"^\s*(?:{CONFIRMATION_BODY}|approve model upgrade)[.!]?\s*$", re.I)
CONTEXT_FOLLOWUP = re.compile(
    r"^\s*(?:check|try|run|look|test)\s+(?:it\s+)?again[.!?]?\s*$"
    r"|^\s*so\s+how\s+(?:do\s+we\s+|to\s+)?fix(?:\s+(?:it|that|this))?[?]?\s*$"
    r"|^\s*what\s+about\s+(?:it|that|this)[?]?\s*$"
    r"|^\s*i\s+(?:meant|wanted)\s+(?:you\s+)?to\b",
    re.IGNORECASE,
)
MANUAL = re.compile(r"^\s*@(?P<tier>fast|normal|smart|max|yolo|auto)\b[: ]*", re.I)
# A missing space before "is it/this/that" still leaves a recognizable question.
# Keep ordinary handles, backend names, and YOLO opt-in on the strict grammar.
JOINED_TIER_QUESTION = re.compile(
    r"^\s*@(?P<tier>fast|normal|smart|max)(?=is[ \t]+(?:it|this|that)(?:\s|[?.!,]|$))", re.I
)
REASONING_EFFORT = re.compile(
    r"^\s*@(?P<effort>none|minimal|low|medium|high|xhigh|ultra|persistent)\b[: ]*",
    re.I,
)
CLAUDE_PROFILE = re.compile(
    r"^\s*@claude:(?P<profile>[a-z][a-z0-9-]{0,31})(?=\s|$)\s*",
    re.I,
)


def _add(
    output: list[ScoreContribution],
    condition: bool,
    code: ReasonCode,
    weight: float,
    detail: str,
) -> None:
    if condition:
        output.append(ScoreContribution(code=code, weight=weight, detail=detail))


def extract_signals(context: RouteContext) -> list[ScoreContribution]:
    prompt = context.latest_prompt.strip()
    output: list[ScoreContribution] = []
    _add(
        output,
        bool(MECHANICAL.search(prompt)),
        ReasonCode.MECHANICAL_TASK,
        -2,
        "mechanical wording",
    )
    _add(
        output,
        bool(READ_ONLY_RETRIEVAL.search(prompt)),
        ReasonCode.READ_ONLY_RETRIEVAL,
        -1.5,
        "read-only retrieval wording",
    )
    _add(
        output,
        bool(SIMPLE_CONTEXT_QUESTION.search(prompt)),
        ReasonCode.SIMPLE_CONTEXT_QUESTION,
        -1,
        "simple question about existing context",
    )
    _add(
        output,
        bool(READ_ONLY_STATUS.search(prompt)),
        ReasonCode.READ_ONLY_STATUS,
        -1.5,
        "read-only status question",
    )
    _add(
        output,
        bool(BOUNDED_COMMUNICATION.search(prompt)),
        ReasonCode.BOUNDED_COMMUNICATION,
        -0.25,
        "bounded communication action",
    )
    _add(
        output,
        bool(CREDENTIAL_EXPOSURE.search(prompt)),
        ReasonCode.CREDENTIAL_EXPOSURE,
        4,
        "credential-shaped value in prompt",
    )
    _add(
        output,
        bool(OPERATIONAL_INCIDENT.search(prompt)),
        ReasonCode.OPERATIONAL_INCIDENT,
        3.5,
        "production or operational incident wording",
    )
    _add(
        output,
        len(prompt) < 120 and prompt.count("\n") < 3,
        ReasonCode.SMALL_SCOPE,
        -0.5,
        "short prompt",
    )
    _add(
        output,
        bool(DEBUGGING.search(prompt)),
        ReasonCode.DEBUGGING,
        2,
        "debugging/root-cause wording",
    )
    _add(
        output,
        bool(ARCHITECTURE.search(prompt)),
        ReasonCode.ARCHITECTURE,
        3,
        "architecture wording",
    )
    _add(output, bool(SECURITY.search(prompt)), ReasonCode.SECURITY, 3, "security/auth wording")
    _add(output, bool(CONCURRENCY.search(prompt)), ReasonCode.CONCURRENCY, 3, "concurrency wording")
    _add(output, bool(MIGRATION.search(prompt)), ReasonCode.MIGRATION, 3, "migration wording")
    _add(output, bool(PERFORMANCE.search(prompt)), ReasonCode.PERFORMANCE, 2, "performance wording")
    _add(
        output,
        len(prompt) > 800 or context.touched_files >= 8 or context.changed_lines >= 500,
        ReasonCode.HIGH_SCOPE,
        1.5,
        "large prompt or repository scope",
    )
    failures = context.repeated_errors + context.failed_tests
    _add(
        output,
        failures >= 2 or context.tool_errors >= 3,
        ReasonCode.REPEATED_FAILURE,
        2.5,
        "repeated tool/test failures",
    )
    return output


def prompt_override(prompt: str) -> tuple[str | None, str]:
    match = MANUAL.match(prompt) or JOINED_TIER_QUESTION.match(prompt)
    if not match:
        return None, prompt
    return match.group("tier").lower(), prompt[match.end() :].lstrip()


def claude_profile_override(prompt: str) -> tuple[str | None, str]:
    """Parse a leading explicit Claude subscription profile selector."""
    match = CLAUDE_PROFILE.match(prompt)
    if not match:
        return None, prompt
    return match.group("profile").lower(), prompt[match.end() :].lstrip()


def _backend_manual(backends: Iterable[str] | None) -> re.Pattern[str] | None:
    """Build a prefix matcher from configured backend names."""
    if backends is None:
        names = ("gpt", "azure", "deepseek")
    else:
        names = tuple(str(name) for name in backends)
    if not names:
        return None
    choices = "|".join(sorted((re.escape(name) for name in names), key=len, reverse=True))
    return re.compile(rf"^\s*@(?P<backend>{choices})\b", re.IGNORECASE)


def route_overrides(
    prompt: str, backends: Iterable[str] | None = None
) -> tuple[str | None, str | None, str | None, str]:
    """Compatibility view of the complete leading-prefix parser."""
    tier, backend, effort, _model, _profile, remaining = model_route_overrides(prompt, backends)
    return tier, backend, effort, remaining


def model_route_overrides(
    prompt: str, backends: Iterable[str] | None = None
) -> tuple[str | None, str | None, str | None, str | None, str | None, str]:
    """Parse source, model, tier, effort and Claude profile in any order."""
    tier: str | None = None
    backend: str | None = None
    reasoning_effort: str | None = None
    model: str | None = None
    profile: str | None = None
    remaining = prompt
    backend_manual = _backend_manual(backends)
    for _ in range(8):
        token = re.match(r"^\s*@(?P<value>[^\s]+)(?:\s+|$)", remaining)
        if not token:
            break
        value = token.group("value")
        profile_match = CLAUDE_PROFILE.match(remaining)
        explicit_model = re.fullmatch(r"model:([A-Za-z0-9][A-Za-z0-9._/-]{0,127})", value)
        family_model = value.lower() in MODEL_FAMILIES and not (
            backend_manual and backend_manual.match(remaining)
        )
        tier_match = MANUAL.match(remaining)
        backend_match = backend_manual.match(remaining) if backend_manual else None
        if not tier_match and not backend_match:
            tier_match = JOINED_TIER_QUESTION.match(remaining)
        effort_match = REASONING_EFFORT.match(remaining)
        if profile_match:
            if profile is not None or backend not in (None, "claude"):
                raise DirectModelError("Conflicting Claude profile/source selectors.")
            profile = profile_match.group("profile").lower()
            backend = "claude"
            remaining = remaining[profile_match.end() :].lstrip()
            continue
        if explicit_model or family_model:
            if model is not None:
                raise DirectModelError("Use only one model selector per turn.")
            model = explicit_model.group(1) if explicit_model else value.lower()
            remaining = remaining[token.end() :].lstrip()
            continue
        if value.lower().startswith("model:"):
            raise DirectModelError("Invalid model selector; use @model:EXACT_ID.")
        if tier_match:
            if tier is not None:
                raise DirectModelError("Use only one tier selector per turn.")
            tier = tier_match.group("tier").lower()
            remaining = remaining[tier_match.end() :].lstrip()
            continue
        if backend_match:
            if backend is not None:
                raise DirectModelError("Use only one source selector per turn.")
            backend = backend_match.group("backend").lower()
            remaining = remaining[backend_match.end() :].lstrip()
            continue
        if effort_match:
            if reasoning_effort is not None:
                raise DirectModelError("Use only one reasoning selector per turn.")
            reasoning_effort = effort_match.group("effort").lower()
            remaining = remaining[effort_match.end() :].lstrip()
            continue
        break
    if model and tier == "auto":
        raise DirectModelError("@auto cannot be combined with an explicit model; choose one mode.")
    return tier, backend, reasoning_effort, model, profile, remaining


def is_confirmation(prompt: str) -> bool:
    return bool(CONFIRMATION.match(prompt))


def contains_credential(text: str | None) -> bool:
    return bool(text and CREDENTIAL_EXPOSURE.search(text))


def continues_previous_task(prompt: str) -> bool:
    """Recognize approvals that also append a follow-up question or constraint."""
    if is_confirmation(prompt) or is_context_followup(prompt):
        return True
    return bool(
        re.match(
            rf"^\s*(?:please\s+)?(?:{APPROVAL}{APPROVAL_SEPARATOR})?"
            rf"(?:please\s+)?{CONTINUATION}(?:[,\s]+please)?[.!,:;\u2014-]+\s+\S"
            rf"|^\s*{APPROVAL}[.!,:;\u2014-]+\s+"
            r"(?:but\b|with\b|without\b|should it\b|can it\b|make sure it\b)",
            prompt,
            re.IGNORECASE,
        )
    )


def is_context_followup(prompt: str) -> bool:
    return bool(CONTEXT_FOLLOWUP.match(prompt))


def reason_codes(contributions: Iterable[ScoreContribution]) -> list[ReasonCode]:
    return list(dict.fromkeys(item.code for item in contributions))
