import time

from django.core.management.base import BaseCommand, CommandError
from opensearchpy.exceptions import ConnectionError as OSConnectionError

from origin.search_engine.alias_check import alias_exists
from origin.search_engine.index_config import build_index_settings, build_mappings
from origin.search_engine.index_names import index_family
from origin.search_engine.models import RagChunk
from origin.search_engine.opensearch_client import (
    get_client,
    get_index_alias,
    get_physical_index,
)

_MAX_RETRIES = 6
_RETRY_DELAY_S = 5


class Command(BaseCommand):
    help = (
        "Create the OpenSearch chunk index and point the stable alias at "
        "it. Idempotent: existing index/alias are left alone unless "
        "--recreate is passed. Refuses (nothing written) to take over an "
        "alias name that a plain index holds or that another index family "
        "owns: see OPENSEARCH_ALIAS in the README."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--recreate",
            action="store_true",
            help=(
                "Delete the physical index before creating it. Destroys "
                "all indexed chunks. Use during schema/embedding-model "
                "changes."
            ),
        )
        parser.add_argument(
            "--update-mapping",
            action="store_true",
            help=(
                "Additively apply build_mappings() to the existing index via "
                "put_mapping (no delete, no re-embed). Use after adding new "
                "fields that don't change existing-doc retrieval — e.g. the "
                "stored-only spotlight_answer provenance fields. Adding a NEW "
                "field is allowed; changing an existing field's type is not "
                "and OpenSearch will reject it (run --recreate for that)."
            ),
        )

    def handle(self, *args, **options):
        client = get_client()
        physical = get_physical_index()
        alias = get_index_alias()

        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                self._setup(client, physical, alias, options["recreate"], options["update_mapping"])
                return
            except OSConnectionError as exc:
                if attempt < _MAX_RETRIES:
                    self.stderr.write(
                        f"OpenSearch not ready (attempt {attempt}/{_MAX_RETRIES}): {exc}. "
                        f"Retrying in {_RETRY_DELAY_S}s…"
                    )
                    time.sleep(_RETRY_DELAY_S)
                else:
                    self.stderr.write(
                        f"OpenSearch still unavailable after {_MAX_RETRIES} attempts. "
                        "The app will start without search index setup. "
                        "Run `manage.py opensearch_setup` once OpenSearch is ready."
                    )
                    # Exit 0: this runs in the Railway pre-deploy step (MIP-938), and a
                    # search outage must not block the deploy.

    def _refuse_foreign_alias(self, client, physical, alias):
        """Raise (CommandError, exit 1) BEFORE any write if `alias` is not ours to create/re-point.

        MIP-1762: an isolated run that overrode only OPENSEARCH_INDEX used to create its index,
        clear RagChunk and only then fail on the shared alias name (or, if that was a real alias,
        re-point it). Two cases are refused:

        * a plain INDEX is named like the alias (an alias cannot take that name);
        * the alias exists and points at an index of another family. `knowledge_chunks_v1` ->
          `knowledge_chunks_v2` stays allowed (the documented bump behind one alias); an unrelated
          name taking over the shared alias is not.
        """
        hint = (
            "Give this run its own alias: set OPENSEARCH_ALIAS (unset, it is derived from "
            "OPENSEARCH_INDEX for any name outside knowledge_chunks_v<N>). Nothing was changed."
        )
        if alias == physical:
            raise CommandError(
                f"OPENSEARCH_INDEX and OPENSEARCH_ALIAS are both {alias!r}: an alias cannot "
                f"share its index's name. {hint}"
            )
        if alias_exists(client, alias, physical):
            targets = sorted(client.indices.get_alias(name=alias).keys())
            foreign = [t for t in targets if index_family(t) != index_family(physical)]
            if foreign:
                raise CommandError(
                    f"Alias {alias!r} points at {', '.join(foreign)}, which is not in the family "
                    f"of {physical!r}: refusing to re-point it. {hint}"
                )
        elif client.indices.exists(index=alias):
            raise CommandError(
                f"An index named {alias!r} exists, so it cannot be used as an alias "
                f"(invalid_alias_name_exception). {hint}"
            )

    def _setup(self, client, physical, alias, recreate, update_mapping=False):
        self._refuse_foreign_alias(client, physical, alias)

        if recreate and client.indices.exists(index=physical):
            self.stdout.write(f"Deleting existing index {physical}…")
            client.indices.delete(index=physical)

        if client.indices.exists(index=physical):
            self.stdout.write(f"Index {physical} already exists, skipping create.")
        else:
            body = build_index_settings()
            client.indices.create(index=physical, body=body)
            self.stdout.write(self.style.SUCCESS(f"Created index {physical}."))
            # The index is brand-new (or was just recreated), so the Postgres
            # RagChunk tracking table is now stale — it still records the
            # previous index's chunks as "already indexed". Clear it so the
            # next opensearch_reindex run treats every chunk as new and
            # re-pushes them. Without this, reindex would see them as
            # "unchanged" and skip them, leaving search returning nothing.
            deleted = RagChunk.objects.all().delete()[0]
            if deleted:
                self.stdout.write(
                    self.style.WARNING(
                        f"Cleared {deleted} stale RagChunk records — "
                        "run opensearch_reindex to repopulate the index."
                    )
                )

        # Additive mapping update for an already-existing index. We diff the
        # desired mapping against the live one and put ONLY fields that don't
        # exist yet — so we never re-send the embedding / existing fields
        # (which could error on any benign divergence, e.g. an embedding-dim
        # mismatch). Adding a brand-new field is always safe; changing an
        # existing field's type still requires --recreate.
        if update_mapping and client.indices.exists(index=physical):
            desired = build_mappings()["properties"]
            live = (
                client.indices.get_mapping(index=physical)
                .get(physical, {})
                .get("mappings", {})
                .get("properties", {})
            )
            new_props = {k: v for k, v in desired.items() if k not in live}
            if new_props:
                self.stdout.write(
                    f"Adding {len(new_props)} new field(s) to {physical}: "
                    f"{', '.join(sorted(new_props))}…"
                )
                client.indices.put_mapping(index=physical, body={"properties": new_props})
                self.stdout.write(self.style.SUCCESS("Mapping updated (additive)."))
            else:
                self.stdout.write("Mapping already up to date — no new fields to add.")

        # Point alias at the physical index. If the alias already exists
        # but points elsewhere, atomically swap it.
        if client.indices.exists_alias(name=alias):
            current = client.indices.get_alias(name=alias)
            current_indices = list(current.keys())
            if physical in current_indices and len(current_indices) == 1:
                self.stdout.write(f"Alias {alias} already points to {physical}.")
                return
            actions = [{"remove": {"index": idx, "alias": alias}} for idx in current_indices]
            actions.append({"add": {"index": physical, "alias": alias}})
            client.indices.update_aliases(body={"actions": actions})
            self.stdout.write(self.style.SUCCESS(f"Repointed alias {alias} → {physical}."))
        else:
            client.indices.put_alias(index=physical, name=alias)
            self.stdout.write(self.style.SUCCESS(f"Created alias {alias} → {physical}."))
