"""The operator queue of Genos Skills, and the takedown (MIP-2044).

The Django admin is not installed in this project (`apis/settings.py`, `apis/urls.py`), so the queue
is this command, run where the other operator commands run. It lists what waits for an operator (held,
hidden or taken down, AND any skill with an open report, MIP-2643: one or two reports hide nothing
but are listed) and
makes the two decisions, through `services/skills/moderation.py` (the same functions as the staff API
`POST` / `DELETE /api/v2/skills/<id>/takedown/`):

    python manage.py skills_moderate                                 # the queue (reads only)
    python manage.py skills_moderate --show <skill-id>               # the text readers get, the scan, the reports
    python manage.py skills_moderate --show <skill-id> --version-no <n>   # one version's text, scanned now
    python manage.py skills_moderate --takedown <skill-id> --reason "..." --operator <staff username> [--harmful]
    python manage.py skills_moderate --restore  <skill-id> [--reason "..."] --operator <staff username>
    python manage.py skills_moderate --rescan [--apply]              # after the scan patterns change

FIRST PUBLIC VERSION (MIP-2665). A non-official skill made public for the first time is held even
with a clean scan (`GENOS_SKILLS_PUBLIC_REVIEW`); `--show` says so, and `--restore` lets it out.
`--rescan` is about scan findings only.

RESCAN (MIP-2647). A version is scanned when it is published, so a public skill listed before the
patterns were widened keeps its old result. `--rescan` scans every active public skill's published
version again and prints counts and the ids that would be held; `--apply` holds them exactly as a
publish would (author told, operator alert). It needs no staff account: it is the automatic check,
not a decision. A version an operator restored is skipped. Official skills are ours and are never
held. Only the newest version can hold a skill. An older public version that an install is still
pinned to and the scan flags is listed as `<skill-id> version <n>` and NOT held, with `--apply`
too (MIP-2654): the operator reads it and decides. No skill text, name or account is printed.

ONE VERSION (MIP-2664). `--show <skill-id> --version-no <n>` reads the older version the rescan
names: its title, description and text, and what today's scan says about them. It reads only. On a
public skill a version cut before the skill became public is refused: readers outside the team never
got it. (`--version` itself is Django's own flag.)

A DECISION NEEDS A STAFF ACCOUNT (`--operator <username>`, `is_staff`, active); the bare command prints how
many there are. With none, create one before an incident, not during it. A dry run says so too: with
`--operator` it refuses a username the real run would refuse.

Dry-run by default: a decision (or a rescan's holds) is written only with `--apply`. A takedown stops installs, team runs
and the picker at once (every reader and every run checks the status on each request). The reason is
shown to the author on their skill. Never prints an account's email.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Q

from origin.models.skills.skill_models import (
    REPORT_OPEN,
    STATUS_ACTIVE,
    STATUS_IN_REVIEW,
    STATUS_REPORTED_HIDDEN,
    STATUS_TAKEN_DOWN,
    VISIBILITY_PUBLIC,
    Skill,
    SkillInstall,
    SkillReport,
    SkillRunLog,
)
from origin.services.skills import guard, moderation, service

QUEUE_STATUSES = (STATUS_IN_REVIEW, STATUS_REPORTED_HIDDEN, STATUS_TAKEN_DOWN)


class Command(BaseCommand):
    help = "List the Genos Skills waiting for an operator; take a skill down or put it back."

    def add_arguments(self, parser):
        parser.add_argument("--show", metavar="SKILL_ID", help="Show one skill in full.")
        parser.add_argument(
            "--version-no",
            type=int,
            metavar="N",
            help="With --show: print version N instead of the published one, and scan it now.",
        )
        parser.add_argument("--takedown", metavar="SKILL_ID", help="Stop this skill for everybody.")
        parser.add_argument("--restore", metavar="SKILL_ID", help="Put a held skill back.")
        parser.add_argument(
            "--harmful",
            action="store_true",
            help="With --takedown: the skill is harmful. Copies made earlier show a warning and "
            "their owners must confirm them before they run.",
        )
        parser.add_argument("--reason", default="", help="The sentence the author is shown.")
        parser.add_argument(
            "--operator", default="", help="Username of the staff account taking the decision."
        )
        parser.add_argument(
            "--rescan",
            action="store_true",
            help="Scan every public skill again with today's patterns; --apply holds what it flags.",
        )
        parser.add_argument("--apply", action="store_true", help="Write the decision or the holds.")

    def handle(self, *args, **options):
        version_no = options["version_no"]
        if version_no is not None and (
            not options["show"] or options["takedown"] or options["restore"] or options["rescan"]
        ):
            raise CommandError("--version-no goes with --show only.")
        if options["rescan"]:
            if options["show"] or options["takedown"] or options["restore"]:
                raise CommandError("--rescan goes alone (with or without --apply).")
            return self._rescan(apply=options["apply"])
        if options["show"]:
            return self._show(options["show"], version_no=version_no)
        if options["takedown"] or options["restore"]:
            return self._decide(options)
        return self._queue()

    # -- reads -----------------------------------------------------------------------------

    def _queue(self):
        # A subquery, not a join: a skill with three reports is one row.
        reported = SkillReport.objects.filter(status=REPORT_OPEN).values("skill_id")
        rows = Skill.objects.filter(Q(status__in=QUEUE_STATUSES) | Q(pk__in=reported)).order_by(
            "-updated_at"
        )
        staff = get_user_model().objects.filter(is_staff=True, is_active=True).count()
        self.stdout.write(f"Staff accounts that can decide: {staff}")
        if not rows:
            self.stdout.write("Nothing waits for an operator.")
            return
        for skill in rows:
            reports = skill.reports.filter(status=REPORT_OPEN)
            reasons = ", ".join(sorted({r.reason for r in reports})) or "-"
            self.stdout.write(
                f"{skill.id}  /{skill.slug}  {skill.visibility}  {skill.status}  "
                f"open reports: {reports.count()} ({reasons})"
            )

    def _show(self, raw_id, *, version_no=None):
        skill = Skill.objects.filter(pk=moderation.pk_of(raw_id)).first()
        if skill is None:
            raise CommandError("No such skill.")
        self.stdout.write(f"/{skill.slug}  {skill.title}  [{skill.visibility}, {skill.status}]")
        if service.is_first_review_hold(skill):
            self.stdout.write("Held for: first public version review (the scan flagged nothing).")
            if service.held_audience(skill):
                self.stdout.write(
                    "The team or the chosen people who had it still read and run it (MIP-2676)."
                )
        elif skill.moderation_reason:
            self.stdout.write(f"Last decision: {skill.moderation_reason}")
        if skill.takedown_harmful:
            self.stdout.write("Taken down as HARMFUL: copies need their owner's confirmation.")
        if version_no is not None:
            return self._show_version(skill, version_no)
        # Counts only (MIP-2644): who is told of a harmful takedown, never who they are.
        self.stdout.write(f"Installs: {SkillInstall.objects.filter(skill=skill).count()}")
        by_surface = (
            SkillRunLog.objects.filter(skill=skill)
            .values("surface")
            .annotate(runs=Count("id"), accounts=Count("user_id", distinct=True))
            .order_by("surface")
        )
        shown = ", ".join(
            f"{row['surface']} {row['runs']} by {row['accounts']} account(s)" for row in by_surface
        )
        self.stdout.write(f"Runs logged (90 days, public skills): {shown or 'none'}")
        version = skill.versions.order_by("-version_no").first()
        if version is not None:
            self.stdout.write(f"Newest version {version.version_no}, scan: {version.scan_result}")
        published = skill.versions.filter(version_no=skill.published_version_no).first()
        self.stdout.write("--- the text readers get ---")
        self.stdout.write(published.body_markdown if published else "(none published)")
        self.stdout.write("--- open reports ---")
        for report in SkillReport.objects.filter(skill=skill, status=REPORT_OPEN):
            self.stdout.write(f"{report.created_at:%Y-%m-%d}  {report.reason}  {report.text}")

    def _show_version(self, skill, version_no):
        version = skill.versions.filter(version_no=version_no).first()
        if version is None:
            numbers = skill.versions.order_by("version_no").values_list("version_no", flat=True)
            known = ", ".join(str(n) for n in numbers) or "none"
            raise CommandError(f"No version {version_no} of this skill. Versions: {known}.")
        # The same line `_readable_versions` draws: team-only history is not for outside readers.
        if skill.visibility == VISIBILITY_PUBLIC and version_no < skill.public_from_version_no:
            raise CommandError(
                f"Version {version_no} was cut before the skill became public, so readers outside "
                f"the team never got it. Public from version {skill.public_from_version_no}."
            )
        pinned = SkillInstall.objects.filter(skill=skill, version_no=version_no).count()
        self.stdout.write(f"Version {version_no}, installs pinned to it: {pinned}")
        self.stdout.write(f"Scan stored: {version.scan_result}")
        now = guard.scan(version.body_markdown, extra=(version.title, version.description))
        self.stdout.write(f"Scan now: {now.as_json()}")
        self.stdout.write(f"Title: {version.title}")
        self.stdout.write(f"Description: {version.description}")
        self.stdout.write(f"--- the text of version {version_no} ---")
        self.stdout.write(version.body_markdown)

    # -- rescan ----------------------------------------------------------------------------

    def _rescan(self, *, apply):
        public = Skill.objects.filter(
            visibility=VISIBILITY_PUBLIC,
            status=STATUS_ACTIVE,
            is_official=False,
            published_version_no__gt=0,
        )
        ids = list(public.order_by("pk").values_list("pk", flat=True))
        flagged = []
        older = []  # (skill id, version number) an install is pinned to: listed, never held
        for pk in ids:
            # Read before the hold below, which changes the status the check looks at.
            skill = Skill.objects.filter(pk=pk).first()
            if skill is not None:
                older += [(pk, n) for n in service.flagged_pinned_versions(skill)]
            if apply:
                # One skill, one transaction, read again under the lock: its owner may publish or
                # an operator decide while this runs, and one failure keeps the holds made before.
                with transaction.atomic():
                    skill = Skill.objects.select_for_update().filter(pk=pk).first()
                    if skill is not None and service.hold_if_flagged(skill):
                        flagged.append(pk)
            else:
                if skill is not None and service.hold_finding(skill) is not None:
                    flagged.append(pk)
        self.stdout.write(f"Public skills scanned: {len(ids)}")
        self.stdout.write(f"{'Held' if apply else 'Would be held'}: {len(flagged)}")
        for pk in flagged:
            self.stdout.write(str(pk))
        self.stdout.write(f"Older pinned versions to read: {len(older)}")
        for pk, version_no in older:
            self.stdout.write(f"{pk} version {version_no}")
        if older:
            self.stdout.write(
                "These are not held by this command: read each with "
                "--show <skill-id> --version-no <n> and decide."
            )
        if flagged and not apply:
            self.stdout.write("Dry run: nothing changed. Pass --apply to hold these.")

    # -- decisions -------------------------------------------------------------------------

    def _decide(self, options):
        takedown = bool(options["takedown"])
        raw_id = options["takedown"] or options["restore"]
        if options["harmful"] and not takedown:
            raise CommandError("--harmful goes with --takedown.")
        verb = (
            ("take down (harmful)" if options["harmful"] else "take down")
            if takedown
            else "restore"
        )
        staff = get_user_model().objects.filter(is_staff=True, is_active=True)
        operator = staff.filter(username=options["operator"]).first()
        # Also on a dry run: found on the real run, it costs minutes of an incident.
        if operator is None and (options["apply"] or options["operator"]):
            raise CommandError(
                "--operator must be the username of a staff account. "
                f"Staff accounts that can decide: {staff.count()}."
            )
        if not options["apply"]:
            self.stdout.write(f"Dry run: would {verb} {raw_id}. Pass --apply and --operator.")
            if operator is not None:
                self.stdout.write("The --operator account can decide.")
            elif not staff.exists():
                self.stdout.write(
                    "No staff account exists, so --apply will be refused. Create one first."
                )
            return
        try:
            skill = (
                moderation.take_down(
                    operator, raw_id, options["reason"], harmful=options["harmful"]
                )
                if takedown
                else moderation.restore(operator, raw_id, options["reason"])
            )
        except service.SkillError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"{skill.id} is now {skill.status}.")
