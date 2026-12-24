"""The list of reports that wait for Genos support, and the answers to them (MIP-3629).

The same list and answers as `GET /api/v3/reports/?queue=support` and its two POST routes, for a
person at a shell; the queue of reported skills is `skills_moderate`.

    python manage.py reports_moderate                                        # the list (reads only)
    python manage.py reports_moderate --show <id> --operator <staff username>
    python manage.py reports_moderate --answer <id> --outcome kept|handled --operator <staff username>
    python manage.py reports_moderate --delete-item <id> --operator <staff username>
                                             [--do-not-tell-author]

The list has ids, kinds, reasons and times. `--show` also prints the copied item and the reporter's
note, which are private, so it needs `--operator` too: a staff account reads and answers by the rule
of the app (`content_reports.readable_reports`), so never a report about itself.

An answer is written only with `--apply`.
"""

from __future__ import annotations

import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportAudience,
    ReportStatus,
)
from origin.services import content_reports
from origin.services.report_and_block import Refused
from origin.views.utils.request_validators import as_uuid


class Command(BaseCommand):
    help = "List the reports that wait for Genos support; show or answer one."

    def add_arguments(self, parser):
        what = parser.add_mutually_exclusive_group()
        what.add_argument("--show", metavar="REPORT_ID", help="Print one report in full.")
        what.add_argument("--answer", metavar="REPORT_ID", help="Close a report (--outcome).")
        what.add_argument(
            "--delete-item", metavar="REPORT_ID", help="Delete the reported item and close it."
        )
        parser.add_argument("--outcome", choices=[str(o) for o in content_reports.ANSWERS])
        parser.add_argument("--operator", default="", help="Username of a staff account.")
        parser.add_argument(
            "--do-not-tell-author",
            action="store_true",
            help="With --delete-item: the author is not told, because it would put somebody at risk.",
        )
        parser.add_argument("--apply", action="store_true", help="Write the answer.")

    def handle(self, *args, **options):
        raw_id = options["show"] or options["answer"] or options["delete_item"]
        if not raw_id:
            return self._list()
        report_id = as_uuid(raw_id)
        operator = (
            get_user_model()
            .objects.filter(
                username=options["operator"], is_staff=True, is_active=True, is_deleted=False
            )
            .first()
        )
        if operator is None:
            raise CommandError("--operator must be the username of a staff account.")
        try:
            if report_id is None:
                raise CommandError("That is not the id of a report.")
            report = content_reports.get_report(operator, report_id)
            if options["show"]:
                return self._show(report)
            if options["answer"] and not options["outcome"]:
                raise CommandError("--answer needs --outcome.")
            if not options["apply"]:
                self.stdout.write("Dry run: nothing changed. Pass --apply to write it.")
                return
            if options["answer"]:
                report = content_reports.answer(operator, report_id, options["outcome"])
            else:
                report = content_reports.delete_item(
                    operator, report_id, tell_author=not options["do_not_tell_author"]
                )
        except Refused as refused:
            raise CommandError(str(refused)) from None
        self.stdout.write(f"{report.pk} is answered: {report.outcome}.")

    def _list(self):
        staff = get_user_model().objects.filter(is_staff=True, is_active=True, is_deleted=False)
        self.stdout.write(f"Staff accounts that can answer: {staff.count()}")
        if not settings.REPORT_AND_BLOCK_ENABLED:
            self.stdout.write("REPORT_AND_BLOCK_ENABLED is off here.")
        waiting = ContentReport.objects.filter(status=ReportStatus.OPEN).filter(
            Q(audience=ReportAudience.SUPPORT) | Q(escalated_at__isnull=False)
        )
        rows = list(waiting.order_by("created_at"))
        if not rows:
            self.stdout.write("No report waits for Genos support.")
        for r in rows:
            self.stdout.write(f"{r.pk}  {r.created_at:%Y-%m-%d %H:%M} UTC  {r.kind}  {r.reason}")

    def _show(self, report: ContentReport):
        self.stdout.write(
            f"{report.pk}  {report.created_at:%Y-%m-%d %H:%M} UTC  {report.kind}  "
            f"{report.reason}  {report.status} {report.outcome}".rstrip()
        )
        self.stdout.write(f"Item: {report.item_key}")
        words = ContentReportText.objects.filter(report=report).first()
        if words is None:
            self.stdout.write("The private words were removed.")
            return
        self.stdout.write(f"--- the reporter's note ---\n{words.note or '(none)'}")
        self.stdout.write("--- the item as it was ---")
        copy = json.loads(words.item_copy) if words.item_copy else {}
        self.stdout.write(json.dumps(copy, ensure_ascii=False, indent=2))
