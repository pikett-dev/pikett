"""The result an analysis must produce, and the check that a claim is backed by what the tools returned."""

import json
import logging
from collections.abc import Iterator, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

SUBMIT_TOOL_NAME = "submit_analysis"


MAX_EVIDENCE = 6
MIN_QUOTE = 12


class Evidence(BaseModel):
    quote: str = Field(min_length=MIN_QUOTE, max_length=400)  # copied verbatim from a tool result
    source: str = Field(min_length=1, max_length=100)  # the tool that returned it


class Analysis(BaseModel):
    summary: str = Field(min_length=1, max_length=300)
    cause: str = Field(min_length=1, max_length=1500)
    evidence: list[Evidence] = Field(max_length=MAX_EVIDENCE)
    confidence: Literal["low", "medium", "high"]
    affected: str = Field(max_length=600)
    immediate_action: str = Field(max_length=600)  # in words
    # A runbook that would fix it now, or empty. Only a proposal: a person has to approve it in Slack, and the service
    # checks it against the catalog before it offers a button.
    runbook: str = Field(default="", max_length=40)
    runbook_host: str = Field(default="", max_length=63)
    runbook_application: str = Field(
        default="", max_length=40
    )  # the Coolify application UUID, where a runbook takes one
    # A lasting fix as a diff for one repository, or empty. A person approves a pull request for it in Slack.
    fix_repo: str = Field(default="", max_length=100)
    fix_title: str = Field(default="", max_length=90)
    fix_diff: str = Field(default="", max_length=2000)
    fix_suggestion: str = Field(max_length=1500)
    risk: str = Field(max_length=600)


def _text(description: str, limit: int, minimum: int = 0) -> dict[str, Any]:
    """A string field. Strict tool use rejects `minLength` and `maxLength`, so the limits go into the description and
    `fit_submission` enforces them."""
    at_least = ""
    if minimum == 1:
        at_least = " Not empty."
    elif minimum:
        at_least = f" At least {minimum} characters."
    return {"type": "string", "description": f"{description} At most {limit} characters.{at_least}"}


# Written by hand instead of `Analysis.model_json_schema()`: that one uses $defs and $ref, which a tool input schema
# should avoid. A test keeps the two in sync. `strict` makes the API return every required field with the right type:
# a small model left out `evidence` again and again, and each rejected submission cost a model call.
SUBMIT_TOOL: dict[str, Any] = {
    "name": SUBMIT_TOOL_NAME,
    "strict": True,
    "description": (
        "Submit the final analysis. Call it exactly once, when you are done. Every claim in `cause` must be backed "
        "by an evidence item whose `quote` is copied verbatim from a tool result."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": _text("One or two sentences: what happened.", 300, 1),
            "cause": _text(
                "The root cause, or what is known and what is not. Only claims you can back with evidence.", 1500, 1
            ),
            "evidence": {
                "type": "array",
                "description": "Quotes from tool results that support the cause. Verbatim, not paraphrased. At most "
                f"{MAX_EVIDENCE} items.",
                "items": {
                    "type": "object",
                    "properties": {
                        "quote": _text(
                            "Verbatim text from a tool result (a log line, a metric value, a span).", 400, 12
                        ),
                        "source": _text("The tool the quote came from.", 100, 1),
                    },
                    "required": ["quote", "source"],
                    "additionalProperties": False,
                },
            },
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "affected": _text("Who or what is affected: services, endpoints, how many users if known.", 600),
            "immediate_action": _text("What the person on call should do first, in words.", 600),
            "runbook": _text(
                "The id of one runbook that would fix the problem now, or an empty string. Only when the evidence "
                "supports it; a person approves it in Slack before it runs.",
                40,
            ),
            "runbook_host": _text("The server the runbook is for (as listed under the runbooks), or empty.", 63),
            "runbook_application": _text(
                "The Coolify application UUID for runbooks that take an application, or empty.", 40
            ),
            "fix_repo": _text(
                "workspace/slug of the repository the fix is for (as listed in the prompt), or empty.", 100
            ),
            "fix_title": _text("A short title for the fix pull request, or empty.", 90),
            "fix_diff": _text(
                "The fix as a unified diff (--- a/path, +++ b/path, @@ hunks) that changes existing files only, with "
                "enough context lines, or empty. It is applied to the main branch with exact line numbers, so only "
                "when you know the code there. At most 2000 characters; no CI, build, test or shell files.",
                2000,
            ),
            "fix_suggestion": _text("The lasting fix, if the cause is known. Otherwise what to check next.", 1500),
            "risk": _text("What could go wrong with the immediate action or the fix.", 600),
        },
        "required": [
            "summary",
            "cause",
            "evidence",
            "confidence",
            "affected",
            "immediate_action",
            "runbook",
            "runbook_host",
            "runbook_application",
            "fix_repo",
            "fix_title",
            "fix_diff",
            "fix_suggestion",
            "risk",
        ],
        "additionalProperties": False,
    },
}


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def _searchable(result: str) -> list[str]:
    """What a quote may match: the text as returned and, for JSON, the decoded strings (no escapes like \\u00e4)."""
    texts = [_normalise(result)]
    try:
        texts += [_normalise(s) for s in _strings(json.loads(result))]
    except ValueError:
        pass
    return texts


def _pool(tool_results: Sequence[tuple[str, str]]) -> dict[str, list[str]]:
    pool: dict[str, list[str]] = {}
    for tool, text in tool_results:
        pool.setdefault(tool, []).extend(_searchable(text))
    return pool


def _backed(quote: str, source: str, pool: dict[str, list[str]]) -> bool:
    return any(_normalise(quote) in text for text in pool.get(source, []))


def verify_evidence(analysis: Analysis, tool_results: Sequence[tuple[str, str]]) -> tuple[Analysis, int]:
    """Keeps only evidence whose quote appears in a result of the tool named as its source.

    `tool_results` are (tool name, masked text) pairs of successful calls. Returns the analysis and the dropped count.
    With nothing left the cause is unsupported, so the confidence is forced to low. This covers the quotes only: the
    prose around them is not tied to a quote, which is why the UI must show the evidence next to the cause.
    """
    pool = _pool(tool_results)
    kept = [e for e in analysis.evidence if _backed(e.quote, e.source, pool)]
    dropped = len(analysis.evidence) - len(kept)
    update: dict[str, Any] = {"evidence": kept}
    if not kept:
        update["confidence"] = "low"
    return analysis.model_copy(update=update), dropped


_SCHEMA = Analysis.model_json_schema()
# Only prose is cut: a cut runbook id, host, repository or diff would name something else or not apply, so those are
# still rejected and the model writes them again.
_PROSE = ("summary", "cause", "affected", "immediate_action", "fix_suggestion", "risk")
_TEXT_LIMITS = {name: _SCHEMA["properties"][name]["maxLength"] for name in _PROSE}
_EVIDENCE_LIMITS = {
    name: spec["maxLength"] for name, spec in _SCHEMA["$defs"]["Evidence"]["properties"].items() if "maxLength" in spec
}


def _fit_evidence(item: dict[str, Any], pool: dict[str, list[str]]) -> dict[str, Any] | None:
    """One evidence item cut to its limits, or None for a quote that no result of its tool backs or that is too short
    to check. The whole quote is checked before the cut: a true start must not carry an invented rest. Anything that
    is not a quote and a source of text is left to pydantic."""
    if not (isinstance(item.get("quote"), str) and isinstance(item.get("source"), str)):
        return item
    if not _backed(item["quote"], item["source"], pool):
        return None
    fitted = {
        k: v[: _EVIDENCE_LIMITS[k]] if isinstance(v, str) and k in _EVIDENCE_LIMITS else v for k, v in item.items()
    }
    # Measured after the cut: blanks in front could leave next to nothing, and a few characters match anywhere.
    return fitted if len(_normalise(fitted["quote"])) >= MIN_QUOTE else None


def fit_submission(data: Any, tool_results: Sequence[tuple[str, str]]) -> tuple[Analysis, int]:
    """Validates a submission after fitting it into the limits; returns it and the number of quotes dropped.

    Strict tool use guarantees the fields and their types, not the lengths. A rejected submission costs a model call
    and a small model can overshoot again, so prose that is too long is cut (with an ellipsis) and the confidence is
    lower-cased (strict mode can return an enum value in another case). Evidence is checked against `tool_results`
    here, quote by quote, so the limit of six keeps the first six that are backed, and a quote is cut (without an
    ellipsis, so its start stays verbatim) only after its whole text was found. Anything else that is wrong still
    raises `ValidationError`; `verify_evidence` stays the final check.
    """
    if not isinstance(data, dict):
        return Analysis.model_validate(data), 0  # raises ValidationError, which goes back to the model
    fitted = {**data}
    cut = 0
    for name, limit in _TEXT_LIMITS.items():
        value = fitted.get(name)
        if isinstance(value, str) and len(value) > limit:
            fitted[name] = value[: limit - 1] + "…"
            cut += 1
    if isinstance(confidence := fitted.get("confidence"), str):
        fitted["confidence"] = confidence.lower()
    dropped = over = 0
    evidence = fitted.get("evidence")
    if isinstance(evidence, list) and all(isinstance(i, dict) for i in evidence):  # anything else: pydantic rejects it
        pool = _pool(tool_results)
        kept = [item for item in (_fit_evidence(i, pool) for i in evidence) if item is not None]
        dropped, over = len(evidence) - len(kept), max(len(kept) - MAX_EVIDENCE, 0)
        fitted["evidence"] = kept[:MAX_EVIDENCE]
    if cut or dropped or over:  # counts only: the texts can hold log content
        log.info(
            "submission fitted: %d texts cut, %d quotes dropped, %d evidence items over the limit", cut, dropped, over
        )
    return Analysis.model_validate(fitted), dropped
