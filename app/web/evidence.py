"""Where a piece of evidence of an analysis can be opened.

The analysis stores a quote and a source name, not the log lines around it, so there is nothing to link to yet. Phase 3
(#33, keep the agent's tool log) adds the stored query result; this is the single place that will return its URL. The
incident page already carries the anchors (`evidence-<analysis>-<n>`) and shows the link when this returns one.
"""

from typing import Any

from app.models import IncidentAnalysis


def evidence_link(run: IncidentAnalysis, evidence: dict[str, Any]) -> str:
    """The URL that opens the evidence, or "" while the tool log is not stored."""
    return ""
