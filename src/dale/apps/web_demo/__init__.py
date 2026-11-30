"""Demo wiring for the web host (DD26, W14, O4, O5): `policy` (the attempt gate, the step-6 and
step-8 policy and the counters it asks), `startup` (the checks before anything is built) and
`wiring` (visitor backends, transcripts, `registry` and its `scheduler`). The names
`dale.apps.web` and the tests import are re-exported here."""

from dale.apps.web_demo.policy import ADMIT_SECONDS, Counters, Gate, Policy
from dale.apps.web_demo.startup import model_url_error, settings_error, template
from dale.apps.web_demo.wiring import (
    Transcripts,
    cost_of,
    registry,
    scheduler,
    transcripts,
    visitor_backends,
)

__all__ = [
    "ADMIT_SECONDS",
    "Counters",
    "Gate",
    "Policy",
    "Transcripts",
    "cost_of",
    "model_url_error",
    "registry",
    "scheduler",
    "settings_error",
    "template",
    "transcripts",
    "visitor_backends",
]
