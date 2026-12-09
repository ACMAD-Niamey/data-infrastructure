"""Public ``https`` alias for a STAC item's ``s3://`` data asset.

WHY this exists
---------------
Every STAC item stores its raster as ``assets.data.href = s3://bucket/key``.
That form is a contract many consumers depend on and must NOT change:

* notebooks build ``/vsis3/<bucket>/<key>`` from it with ``AWS_S3_ENDPOINT`` set,
* ``catalog.utils.DatasetVisualization.s3_to_http_url`` strips the ``s3://``,
* ingest validation and the delete API require ``s3://bucket/key``,
* the MCP tools read ``assets.data``.

But ``s3://`` is meaningless to a client that has no MinIO configuration. A
generic reader, such as GeoRiva's harvester, resolves ``s3://bucket`` to
*Amazon's* ``bucket.s3.<region>.amazonaws.com`` and gets 403, because it cannot
know the bucket lives on our own MinIO.

So we ADD a second asset, ``data_https``, holding the same object at its public
``https`` address, and leave ``data`` untouched. Consumers that read ``data``
see no change; consumers that only speak ``https`` can use the alias.

The alias is opt-in: with ``MINIO_PUBLIC_BASE_URL`` unset nothing is added, so
deploying this code changes no stored item until the operator configures it.
"""

from __future__ import annotations

import copy
import logging
import os
from typing import Any
from urllib.parse import quote

log = logging.getLogger(__name__)

#: Key of the alias asset. Distinct from ``data`` on purpose: code that looks up
#: ``assets["data"]`` (TiTiler ``assets=data``, delete, MCP) must keep finding the
#: ``s3://`` asset, and a key that merely *starts with* ``data`` could not be told
#: apart by a careless prefix match, so the suffix is explicit.
ALIAS_ASSET_KEY = "data_https"

#: The asset the alias is derived from.
SOURCE_ASSET_KEY = "data"

_S3_PREFIX = "s3://"


def public_base_url() -> str:
    """Public ``https`` root of the object store, or ``""`` when not configured.

    Read at call time, not import time, so a changed environment (and tests that
    patch it) takes effect without a restart.
    """
    return os.getenv("MINIO_PUBLIC_BASE_URL", "").strip().rstrip("/")


def https_href_for(s3_href: str, base_url: str | None = None) -> str | None:
    """Public ``https`` address of an ``s3://bucket/key`` object, else ``None``.

    Path-style (``<base>/<bucket>/<key>``) because that is how our MinIO serves
    objects (``AWS_VIRTUAL_HOSTING=FALSE`` in the notebooks). Each path segment is
    percent-encoded so a key with spaces or ``#`` still names the same object.
    """
    base = public_base_url() if base_url is None else base_url.rstrip("/")
    if not base or not s3_href or not s3_href.startswith(_S3_PREFIX):
        return None
    bucket, _, key = s3_href[len(_S3_PREFIX):].partition("/")
    if not bucket or not key:
        return None
    # ``/`` stays a separator; everything else unsafe is encoded per segment.
    return f"{base}/{quote(bucket, safe='')}/{quote(key, safe='/')}"


def add_https_alias(item: dict[str, Any], base_url: str | None = None) -> dict[str, Any]:
    """Return ``item`` with a ``data_https`` asset beside its ``data`` asset.

    Idempotent and non-destructive: an item that already has the alias, has no
    ``s3://`` data asset, or is built while no base URL is configured comes back
    unchanged, and the ``data`` asset is never modified. The input is not mutated,
    so a caller holding the original (e.g. a stored ingestion payload) is safe.
    """
    assets = item.get("assets") or {}
    if ALIAS_ASSET_KEY in assets:
        return item

    source = assets.get(SOURCE_ASSET_KEY) or {}
    https_href = https_href_for(source.get("href", ""), base_url)
    if https_href is None:
        return item

    aliased = copy.deepcopy(item)
    alias = {
        "href": https_href,
        # Same bytes, same media type. ``alternate`` role instead of ``data`` so a
        # client picking "the data asset by role" is not offered two of them.
        "type": source.get("type", "image/tiff; application=geotiff; profile=cloud-optimized"),
        "roles": ["alternate"],
        "title": "Public https address of the data asset",
    }
    aliased["assets"][ALIAS_ASSET_KEY] = alias
    log.debug("Added %s alias for item %s", ALIAS_ASSET_KEY, item.get("id"))
    return aliased
