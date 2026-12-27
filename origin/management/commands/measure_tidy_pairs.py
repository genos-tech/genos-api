"""How many pairs of tasks in one project look like the same work, by words and by each limit of the
stored meaning values (MIP-4097). Reads only: no AI call, nothing is written.

    manage.py measure_tidy_pairs --project 12            counts only
    manage.py measure_tidy_pairs --project 12 --show 10  and the titles of 10 pairs per limit

Use it to choose `TIDY_MEANING_MIN_SCORE`: read the pairs of a limit and count the real ones.
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster
from origin.services import project_tidy

LIMITS = (0.97, 0.95, 0.93, 0.91, 0.89)


class Command(BaseCommand):
    help = "Count the pairs of tasks in a project that look like the same work. Reads only."

    def add_arguments(self, parser):
        parser.add_argument("--project", type=int, required=True)
        parser.add_argument("--show", type=int, default=0, help="titles of this many pairs a limit")

    def handle(self, *args, **options):
        project = ProjectMaster.objects.filter(pk=options["project"], is_deleted=False).first()
        if project is None:
            raise CommandError("No such project.")
        now = timezone.now()
        seen: set[tuple[int, int]] = set()
        for limit in (0.0, *LIMITS):
            found = project_tidy.check(
                [project.pk], str(project.team_id), today=now.date(), now=now, meaning=limit
            ).findings
            pairs = [f for f in found if f.rule == project_tidy.SAME]
            new = [f for f in pairs if (f.task.task_id, f.other.task_id) not in seen]
            seen |= {(f.task.task_id, f.other.task_id) for f in new}
            name = f"meaning >= {limit}" if limit else "words only"
            self.stdout.write(f"{name}: {len(pairs)} pairs, {len(new)} not seen above")
            for f in new[: options["show"]]:
                self.stdout.write(f"    {f.task.title}  |  {f.other.title}")
