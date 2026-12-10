import os
import tempfile
import logging
import requests
import botocore
from celery import shared_task
from typing import Optional

from .cog import ensure_raster_is_cog, is_tiff_key
from .models import DeletionRun, IngestionRun
from .public_assets import add_https_alias
from .stac_ops import (
    data_asset_href,
    delete_minio_object,
    delete_stac_item,
    get_stac_item,
    stac_base,
)
from .storage import s3_client, set_bucket_public


log = logging.getLogger(__name__)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


def ensure_collection(collection_id: str, title: Optional[str] = None):
    base = stac_base()
    r = requests.get(f"{base}/collections/{collection_id}", timeout=15)
    if r.status_code == 200:
        return
    if r.status_code != 404:
        r.raise_for_status()

    # Minimal STAC Collection (expand later)
    payload = {
        "id": collection_id,
        "type": "Collection",
        "stac_version": "1.0.0",
        "title": title or collection_id,
        "description": title or collection_id,
        "links": [],
        "license": "CC-BY-4.0",
        "extent": {
            "spatial": {"bbox": [[-180.0, -90.0, 180.0, 90.0]]},
            "temporal": {"interval": [[None, None]]},
        },
    }
    rc = requests.post(f"{base}/collections", json=payload, timeout=20)
    if rc.status_code == 409:
        return
    rc.raise_for_status()

def build_item(dataset_id: str, payload: dict):
    # prefer full stac_item if provided
    if isinstance(payload.get("stac_item"), dict):
        return payload["stac_item"]

    # otherwise build a minimal Feature
    asset = payload.get("asset") or {}
    href = asset.get("href")

    bbox = payload.get("bbox")
    geometry = payload.get("geometry")
    if not bbox or not geometry:
        raise ValueError("Provide bbox and geometry, or provide stac_item")

    # datetime handling: for dekadal/seasonal use start/end
    dt = payload.get("datetime")
    start_dt = payload.get("start_datetime")
    end_dt = payload.get("end_datetime")

    props = {}
    if dt:
        props["datetime"] = dt
    else:
        props["start_datetime"] = start_dt
        props["end_datetime"] = end_dt
        props["datetime"] = start_dt  # some clients expect datetime; ok as start

    item_id = payload.get("item_id") or f"{dataset_id}_{props.get('datetime','')}".replace(":", "").replace("+", "")

    return {
        "stac_version": "1.0.0",
        "id": item_id,
        "type": "Feature",
        "collection": dataset_id,
        "bbox": bbox,
        "geometry": geometry,
        "properties": props,
        "links": [],
        "assets": {
            "data": {
                "href": href,
                "roles": ["data"],
                "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            }
        },
    }


def extract_raster_bbox_geometry(file_path: str):
    try:
        from osgeo import gdal, osr
    except Exception as e:
        raise RuntimeError(f"GDAL import failed: {e}")

    dataset = gdal.Open(file_path)
    if dataset is None:
        raise RuntimeError("GDAL could not open raster")

    try:
        geotransform = dataset.GetGeoTransform()
        if not geotransform:
            raise RuntimeError("Missing geotransform")

        x_min = geotransform[0]
        y_max = geotransform[3]
        x_res = geotransform[1]
        y_res = geotransform[5]

        x_max = x_min + (dataset.RasterXSize * x_res)
        y_min = y_max + (dataset.RasterYSize * y_res)

        source_srs = osr.SpatialReference()
        source_wkt = dataset.GetProjection()
        if source_wkt:
            source_srs.ImportFromWkt(source_wkt)
        else:
            source_srs.ImportFromEPSG(4326)

        target_srs = osr.SpatialReference()
        target_srs.ImportFromEPSG(4326)

        if source_srs.IsSame(target_srs):
            bbox = [x_min, y_min, x_max, y_max]
            geometry = {
                "type": "Polygon",
                "coordinates": [[
                    [x_min, y_min],
                    [x_min, y_max],
                    [x_max, y_max],
                    [x_max, y_min],
                    [x_min, y_min],
                ]],
            }
            return bbox, geometry

        transform = osr.CoordinateTransformation(source_srs, target_srs)
        corners = [
            (x_min, y_min),
            (x_min, y_max),
            (x_max, y_max),
            (x_max, y_min),
        ]
        transformed = [transform.TransformPoint(x, y) for x, y in corners]
        xs = [pt[0] for pt in transformed]
        ys = [pt[1] for pt in transformed]

        bbox = [min(xs), min(ys), max(xs), max(ys)]
        geometry = {
            "type": "Polygon",
            "coordinates": [[
                [xs[0], ys[0]],
                [xs[1], ys[1]],
                [xs[2], ys[2]],
                [xs[3], ys[3]],
                [xs[0], ys[0]],
            ]],
        }
        return bbox, geometry
    finally:
        # Explicitly release GDAL dataset resources
        dataset = None
def extract_bbox_geometry_from_s3_object(client, bucket: str, key: str):
    suffix = os.path.splitext(key)[1] or ".tif"
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            temp_path = temp_file.name
        client.download_file(bucket, key, temp_path)
        return extract_raster_bbox_geometry(temp_path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

def post_item(item: dict):
    base = stac_base()
    cid = item["collection"]
    url = f"{base}/collections/{cid}/items"

    r = requests.post(url, json=item, timeout=25)
    if r.status_code >= 400:
        raise RuntimeError(f"STAC item POST failed {r.status_code}: {r.text}")
    return r.json() if r.content else None


@shared_task
def process_ingestion_run(run_id: int):
    run = IngestionRun.objects.get(id=run_id)
    run.status = "processing"
    run.save(update_fields=["status", "updated_at"])

    try:
        payload = run.payload or {}
        asset = payload.get("asset") or {}
        href = asset.get("href", "")

        # For step 5 we validate only s3://bucket/key format
        if not href.startswith("s3://"):
            raise ValueError("asset.href must be an s3://bucket/key URI for MinIO validation in Step 5")

        _, _, rest = href.partition("s3://")
        bucket, _, key = rest.partition("/")
        if not bucket or not key:
            raise ValueError("asset.href must look like s3://bucket/path/to/file.tif")

        client = s3_client()

        # create bucket if missing (dev-friendly)
        try:
            client.head_bucket(Bucket=bucket)
        except botocore.exceptions.ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchBucket", "NotFound"):
                client.create_bucket(Bucket=bucket)
                # Set bucket to public read access
                set_bucket_public(client, bucket)
            else:
                raise

        client.head_object(Bucket=bucket, Key=key)

        if is_tiff_key(key):
            cog_result = ensure_raster_is_cog(client, bucket, key)
            log.info("COG step for run %s: %s", run_id, cog_result)

        if not isinstance(payload.get("stac_item"), dict):
            if not payload.get("bbox") or not payload.get("geometry"):
                bbox, geometry = extract_bbox_geometry_from_s3_object(client, bucket, key)
                log.info(f"Extracted bbox {bbox} and geometry from raster for run {run_id}")
                payload["bbox"] = bbox
                payload["geometry"] = geometry
                run.payload = payload
                run.save(update_fields=["payload", "updated_at"])

        # ensure collection exists
        ensure_collection(run.dataset_id, title=run.dataset_id)

        # build and post item
        item = build_item(run.dataset_id, payload)
        # Add the public https alias beside the s3:// data asset (no-op unless
        # MINIO_PUBLIC_BASE_URL is set). Done here, after build_item, so every
        # ingestion path (API, uploads, THREDDS) gets it from one place and the
        # stored payload stays exactly what the caller sent.
        item = add_https_alias(item)
        post_item(item)


        # If we got here, object exists
        run.status = "completed"
        run.save(update_fields=["status", "updated_at"])
        return {"ok": True, "bucket": bucket, "key": key}

    except Exception as e:
        run.status = "failed"
        run.error_message = str(e)
        run.save(update_fields=["status", "error_message", "updated_at"])
        return {"ok": False, "error": str(e)}


@shared_task
def process_deletion_run(run_id: int):
    run = DeletionRun.objects.get(id=run_id)
    run.status = "processing"
    run.save(update_fields=["status", "updated_at"])

    try:
        payload = run.payload or {}
        item_id = payload.get("item_id")
        if not item_id:
            raise ValueError("Deletion payload must include item_id")

        collection_id = run.dataset_id
        item = get_stac_item(collection_id, item_id)

        if run.delete_object:
            href = data_asset_href(item)
            if href:
                delete_minio_object(href)
            else:
                log.warning("No assets.data.href on item %s; skipping MinIO delete", item_id)

        delete_stac_item(collection_id, item_id)

        run.status = "completed"
        run.save(update_fields=["status", "updated_at"])
        return {"ok": True, "item_id": item_id, "delete_object": run.delete_object}

    except Exception as e:
        run.status = "failed"
        run.error_message = str(e)
        run.save(update_fields=["status", "error_message", "updated_at"])
        return {"ok": False, "error": str(e)}

@shared_task
def process_station_timeseries_run(run_id: int):
    """Load every uploaded logger CSV of a run. A bad file fails on its own and
    is reported in payload['results'] without discarding the files that loaded."""
    from catalog.models import DatasetPage
    from ingest.station_timeseries.service import StationTimeseriesIngestService

    run = IngestionRun.objects.get(id=run_id)
    run.status = "processing"
    run.save(update_fields=["status", "updated_at"])

    payload = run.payload or {}
    results: list[dict] = []
    try:
        dataset = DatasetPage.objects.get(dataset_id=run.dataset_id)
        service = StationTimeseriesIngestService()
        context = {k: payload.get(k, "") for k in ("group", "commune")}
        for file_path in payload.get("files", []):
            try:
                summary = service.ingest_file(
                    file_path,
                    dataset_id=dataset.dataset_id,
                    dataset_title=dataset.title,
                    context=context,
                )
                results.append({
                    "file": os.path.basename(file_path),
                    "station_code": summary.station_code,
                    "observations_written": summary.observations_written,
                    "rows_before_deployment": summary.rows_before_deployment,
                    "rows_skipped": summary.rows_skipped,
                })
            except Exception as exc:  # noqa: BLE001 - isolate per file
                log.exception("Station timeseries file failed: %s", file_path)
                results.append({"file": os.path.basename(file_path), "error": str(exc)})

        failed = [r for r in results if "error" in r]
        run.status = "failed" if failed and len(failed) == len(results) else "completed"
        if failed:
            run.error_message = "; ".join(f"{r['file']}: {r['error']}" for r in failed)
    except Exception as exc:  # noqa: BLE001
        run.status = "failed"
        run.error_message = str(exc)
    finally:
        run.payload = {**payload, "results": results}
        run.save(update_fields=["status", "error_message", "payload", "updated_at"])
    return {"status": run.status, "results": results}
