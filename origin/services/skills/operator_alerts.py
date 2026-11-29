"""Tell the OPERATOR that a skill waits for them (MIP-2643).

A hold, a report and an auto-hide used to reach only a log line and the author. Each now opens an
`OpsAlert`, which `ops_alert_tick` mails. One incident per skill (key `skill:<id>`): what follows
while it is open updates the row instead of mailing again; it resolves after an hour of quiet once
sent (`ops_alerts.resolve_quiet`), or when an operator decides.

PRIVACY. The mail carries the skill's id, its slug (held to `[a-z0-9-]`), its visibility and, for a
report, the reason code, and for a hold that is not the scan's, why (MIP-2665). Never the reporter, what they wrote, the author or the skill's text.
"""

from __future__ import annotations

from origin.models.common.ops_models import OpsAlertKind
from origin.models.skills.skill_models import Skill
from origin.services import ops_alerts

HELD = "held"
REPORTED = "reported"
HIDDEN = "hidden"
_WHAT = {
    HELD: "Skill held for review",
    REPORTED: "Skill reported",
    HIDDEN: "Skill hidden after reports",
}


def key_for(skill: Skill) -> str:
    return f"skill:{skill.pk}"


def tell(skill: Skill, event: str, *, report_reason: str = "", hold_reason: str = "") -> None:
    """Open (or add to) the skill's incident. Never raises (`raise_alert` does not)."""
    ops_alerts.raise_alert(
        OpsAlertKind.SECURITY,
        key_for(skill),
        f"{_WHAT[event]}: /{skill.slug} ({skill.pk})"
        + (f", {hold_reason}" if hold_reason else ""),
        {
            "skill_id": str(skill.pk),
            "skill_event": event,
            "visibility": skill.visibility,
            **({"report_reason": report_reason} if report_reason else {}),
            **({"hold_reason": hold_reason} if hold_reason else {}),
        },
    )


def decided(skill: Skill) -> None:
    """An operator decided: close the incident, so what happens next mails again."""
    ops_alerts.resolve_alert(key_for(skill))
