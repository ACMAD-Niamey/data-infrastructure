"""Add the public ``data_https`` asset to STAC items ingested before it existed.

    manage.py backfill_https_assets                       # dry run, every collection
    manage.py backfill_https_assets --collection NAME     # dry run, one collection
    manage.py backfill_https_assets --apply               # write the changes
    manage.py backfill_https_assets --apply --quiet       # same, summary line only

Read-only unless ``--apply`` is given: the default prints what WOULD change, so an
operator can check the new hrefs against the live bucket before touching pgSTAC.
Items that already carry the alias, or have no ``s3://`` data asset, are skipped,
so the command is safe to re-run after an interruption.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, urlsplit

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


# Link relations the STAC API regenerates on every response. Anything else (``derived_from``,
# ``via``, ``license``, ...) is metadata somebody supplied and must survive a rewrite.
GENERATED_LINK_RELS = frozenset({"self", "root", "parent", "collection", "next", "prev", "previous", "items"})


def _next_query(page: dict[str, Any]) -> dict[str, str] | None:
    """The query string (paging token) of a page's ``next`` link, or None."""
    href = next((link.get("href") for link in page.get("links", []) if link.get("rel") == "next"), None)
    return dict(parse_qsl(urlsplit(href).query)) or None if href else None


def iter_items(base: str, collection_id: str) -> Iterator[dict[str, Any]]:
    """Every item of a collection, once each.

    Every request goes to the configured items endpoint. The ``next`` href is built from the
    API's public root (``/stac``), which the internal ``base`` may not serve, so only its
    query string (the paging token) is taken from it, never its host or path.

    The token is not always trustworthy: on some collections the API answers it with the very
    same page again, which would loop forever. A page that brings no unseen item therefore
    ends token paging, and the walk continues by date instead (``datetime=../<oldest seen>``,
    newest first), which does advance. A request that still brings nothing new ends the walk."""
    url = f"{base}/collections/{collection_id}/items"
    params: dict[str, Any] = {"limit": PAGE_SIZE}
    seen: set[str] = set()
    use_token = True
    while True:
        response = requests.get(url, params=params, timeout=TIMEOUT)
        response.raise_for_status()
        page = response.json()
        features = page.get("features", [])
        fresh = [item for item in features if item.get("id") not in seen]
        seen.update(item["id"] for item in fresh if "id" in item)
        yield from fresh

        token = _next_query(page) if use_token else None
        if token and fresh:
            params = token
            continue
        if not fresh and use_token and features:
            logger.warning("%s: paging token did not advance; continuing by date", collection_id)
        use_token = False
        datetimes = [i["properties"]["datetime"] for i in features if (i.get("properties") or {}).get("datetime")]
        if not datetimes or (not fresh and len(seen) > 0 and params.get("datetime") == f"../{min(datetimes)}"):
            return
        # ``../X`` is inclusive, so the oldest item is seen again; the ``seen`` set drops it.
        params = {"limit": PAGE_SIZE, "datetime": f"../{min(datetimes)}"}


def put_item(base: str, collection_id: str, item: dict[str, Any]) -> None:
    """Replace an item. Only the links the API regenerates are dropped (they point at its
    public ``/stac`` root, not at ``base``); user-supplied links are kept."""
    kept = [link for link in item.get("links", []) if link.get("rel") not in GENERATED_LINK_RELS]
    body = {**item, "links": kept}
    response = requests.put(f"{base}/collections/{collection_id}/items/{item['id']}", json=body, timeout=TIMEOUT)
    response.raise_for_status()


class Command(BaseCommand):
    help = "Add a public https `data_https` asset to existing STAC items (dry run unless --apply)."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--collection", help="Only this collection id (default: all).")
        parser.add_argument("--apply", action="store_true", help="Write the changes. Without it, only report.")
        parser.add_argument("--quiet", action="store_true", help="Skip the per-item lines; print only the summary.")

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
                if not options["quiet"]:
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
