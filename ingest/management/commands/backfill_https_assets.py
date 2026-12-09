"""Add the public ``data_https`` asset to STAC items ingested before it existed.

    manage.py backfill_https_assets                       # dry run, every collection
    manage.py backfill_https_assets --collection NAME     # dry run, one collection
    manage.py backfill_https_assets --apply               # write the changes

Read-only unless ``--apply`` is given: the default prints what WOULD change, so an
operator can check the new hrefs against the live bucket before touching pgSTAC.
Items that already carry the alias, or have no ``s3://`` data asset, are skipped,
so the command is safe to re-run after an interruption.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import requests
from django.core.management.base import BaseCommand, CommandError

from ingest.public_assets import ALIAS_ASSET_KEY, add_https_alias, public_base_url
from ingest.stac_ops import stac_base

logger = logging.getLogger(__name__)

PAGE_SIZE = 200
TIMEOUT = 30


def iter_collection_ids(base: str) -> Iterator[str]:
    """Every collection id the STAC API lists."""
    response = requests.get(f"{base}/collections", timeout=TIMEOUT)
    response.raise_for_status()
    for collection in response.json().get("collections", []):
        yield collection["id"]


def iter_items(base: str, collection_id: str) -> Iterator[dict[str, Any]]:
    """Every item of a collection, following ``next`` links page by page."""
    url: str | None = f"{base}/collections/{collection_id}/items"
    params: dict[str, Any] | None = {"limit": PAGE_SIZE}
    while url:
        response = requests.get(url, params=params, timeout=TIMEOUT)
        response.raise_for_status()
        page = response.json()
        yield from page.get("features", [])
        # Only the first request takes ``params``; a ``next`` link already carries its own query.
        params = None
        url = next((link["href"] for link in page.get("links", []) if link.get("rel") == "next"), None)


def put_item(base: str, collection_id: str, item: dict[str, Any]) -> None:
    """Replace an item. ``links`` are dropped because the API regenerates them, and
    the ones it served point at its public ``/stac`` root, not at ``base``."""
    body = {**item, "links": []}
    response = requests.put(f"{base}/collections/{collection_id}/items/{item['id']}", json=body, timeout=TIMEOUT)
    response.raise_for_status()


class Command(BaseCommand):
    help = "Add a public https `data_https` asset to existing STAC items (dry run unless --apply)."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--collection", help="Only this collection id (default: all).")
        parser.add_argument("--apply", action="store_true", help="Write the changes. Without it, only report.")

    def handle(self, *args, **options) -> None:
        if not public_base_url():
            raise CommandError("MINIO_PUBLIC_BASE_URL is not set; there is no https address to add.")

        base = stac_base()
        apply = options["apply"]
        collections = [options["collection"]] if options["collection"] else list(iter_collection_ids(base))

        changed = skipped = failed = 0
        for collection_id in collections:
            for item in iter_items(base, collection_id):
                updated = add_https_alias(item)
                if updated is item:
                    skipped += 1
                    continue
                href = updated["assets"][ALIAS_ASSET_KEY]["href"]
                self.stdout.write(f"{'PUT' if apply else 'would add'} {collection_id}/{item['id']} -> {href}")
                if not apply:
                    changed += 1
                    continue
                try:
                    put_item(base, collection_id, updated)
                    changed += 1
                except requests.RequestException:
                    # One bad item must not abandon the rest; the run reports the count and is re-runnable.
                    logger.exception("Could not update %s/%s", collection_id, item["id"])
                    failed += 1

        verb = "updated" if apply else "would update"
        self.stdout.write(self.style.SUCCESS(f"{verb} {changed}, skipped {skipped}, failed {failed}"))
        if failed:
            raise CommandError(f"{failed} item(s) failed; see the log and re-run.")
