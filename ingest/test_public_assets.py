from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from ingest.models import IngestionRun
from ingest.public_assets import ALIAS_ASSET_KEY, add_https_alias, https_href_for
from ingest.tasks import process_ingestion_run

BASE = "https://minio.acmad.org"
S3 = "s3://geodata/5-day-cumulative-rainfall/2026/12/file.tif"
COG = "image/tiff; application=geotiff; profile=cloud-optimized"


def _item(href=S3):
    return {"id": "i1", "assets": {"data": {"href": href, "type": COG, "roles": ["data"]}}}


class HttpsHrefForTests(SimpleTestCase):
    def test_path_style_url(self):
        self.assertEqual(
            https_href_for(S3, BASE),
            "https://minio.acmad.org/geodata/5-day-cumulative-rainfall/2026/12/file.tif",
        )

    def test_trailing_slash_on_base_is_ignored(self):
        self.assertEqual(https_href_for(S3, BASE + "/"), https_href_for(S3, BASE))

    def test_key_is_percent_encoded_per_segment(self):
        self.assertEqual(
            https_href_for("s3://geodata/a b/c#d.tif", BASE),
            "https://minio.acmad.org/geodata/a%20b/c%23d.tif",
        )

    def test_not_s3_or_malformed_gives_none(self):
        for href in ("", "https://x/y.tif", "s3://", "s3://bucket", "s3://bucket/", "s3:///key"):
            with self.subTest(href=href):
                self.assertIsNone(https_href_for(href, BASE))

    def test_unconfigured_base_gives_none(self):
        with patch.dict("os.environ", {"MINIO_PUBLIC_BASE_URL": ""}):
            self.assertIsNone(https_href_for(S3))


class AddHttpsAliasTests(SimpleTestCase):
    def test_adds_alias_and_leaves_data_asset_untouched(self):
        item = _item()
        out = add_https_alias(item, BASE)
        self.assertEqual(out["assets"]["data"], item["assets"]["data"])
        self.assertEqual(out["assets"]["data"]["href"], S3)
        alias = out["assets"][ALIAS_ASSET_KEY]
        self.assertTrue(alias["href"].startswith("https://minio.acmad.org/geodata/"))
        self.assertEqual(alias["type"], COG)
        self.assertEqual(alias["roles"], ["alternate"])

    def test_does_not_mutate_its_input(self):
        item = _item()
        add_https_alias(item, BASE)
        self.assertNotIn(ALIAS_ASSET_KEY, item["assets"])

    def test_idempotent(self):
        once = add_https_alias(_item(), BASE)
        self.assertIs(add_https_alias(once, BASE), once)

    def test_existing_alias_is_not_overwritten(self):
        item = _item()
        item["assets"][ALIAS_ASSET_KEY] = {"href": "https://custom/x.tif"}
        self.assertEqual(add_https_alias(item, BASE)["assets"][ALIAS_ASSET_KEY]["href"], "https://custom/x.tif")

    def test_noop_without_base_url(self):
        item = _item()
        with patch.dict("os.environ", {"MINIO_PUBLIC_BASE_URL": ""}):
            self.assertIs(add_https_alias(item), item)

    def test_noop_when_data_href_is_not_s3(self):
        item = _item("https://elsewhere/file.tif")
        self.assertIs(add_https_alias(item, BASE), item)

    def test_noop_without_data_asset_or_assets(self):
        for item in ({"id": "x"}, {"id": "x", "assets": {}}, {"id": "x", "assets": {"other": {"href": S3}}}):
            with self.subTest(item=item):
                self.assertIs(add_https_alias(item, BASE), item)

    def test_default_type_when_source_has_none(self):
        item = {"id": "x", "assets": {"data": {"href": S3}}}
        self.assertEqual(add_https_alias(item, BASE)["assets"][ALIAS_ASSET_KEY]["type"], COG)


class IngestionPostsAliasTests(TestCase):
    """The worker path posts the alias, and the stored payload keeps only the s3:// href."""

    def _run(self, base_url):
        run = IngestionRun.objects.create(
            dataset_id="spi",
            cadence="daily",
            status="accepted",
            payload={
                "asset": {"href": "s3://geodata/spi/2026/04/file.tif"},
                "datetime": "2026-04-15T00:00:00Z",
                "bbox": [-17.5, 4.4, 51.4, 37.3],
                "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [0, 1], [1, 1], [0, 0]]]},
            },
        )
        with patch.dict("os.environ", {"MINIO_PUBLIC_BASE_URL": base_url}), \
                patch("ingest.tasks.s3_client", return_value=MagicMock()), \
                patch("ingest.tasks.ensure_raster_is_cog", return_value={"ok": True}), \
                patch("ingest.tasks.ensure_collection"), \
                patch("ingest.tasks.post_item") as post:
            process_ingestion_run(run.id)
        run.refresh_from_db()
        return run, post

    def test_posted_item_has_alias_when_configured(self):
        run, post = self._run(BASE)
        self.assertEqual(run.status, "completed", run.error_message)
        assets = post.call_args.args[0]["assets"]
        self.assertEqual(assets["data"]["href"], "s3://geodata/spi/2026/04/file.tif")
        self.assertEqual(assets[ALIAS_ASSET_KEY]["href"], "https://minio.acmad.org/geodata/spi/2026/04/file.tif")
        self.assertNotIn(ALIAS_ASSET_KEY, str(run.payload))

    def test_posted_item_unchanged_when_not_configured(self):
        run, post = self._run("")
        self.assertEqual(run.status, "completed", run.error_message)
        self.assertEqual(list(post.call_args.args[0]["assets"]), ["data"])


class BackfillCommandTests(SimpleTestCase):
    def _run(self, *args, items=None):
        items = [_item(), {"id": "done", "assets": {"data": {"href": S3}, ALIAS_ASSET_KEY: {"href": "https://x/y"}}}] \
            if items is None else items
        out = StringIO()
        with patch.dict("os.environ", {"MINIO_PUBLIC_BASE_URL": BASE}), \
                patch("ingest.management.commands.backfill_https_assets.iter_items", return_value=iter(items)), \
                patch("ingest.management.commands.backfill_https_assets.put_item") as put:
            call_command("backfill_https_assets", *args, "--collection", "c", stdout=out)
        return out.getvalue(), put

    def test_dry_run_writes_nothing(self):
        out, put = self._run()
        put.assert_not_called()
        self.assertIn("would add c/i1", out)
        self.assertIn("would update 1, skipped 1, failed 0", out)

    def test_apply_puts_only_items_missing_the_alias(self):
        out, put = self._run("--apply")
        self.assertEqual(put.call_count, 1)
        self.assertEqual(put.call_args.args[1], "c")
        self.assertIn(ALIAS_ASSET_KEY, put.call_args.args[2]["assets"])
        self.assertIn("updated 1, skipped 1, failed 0", out)

    def test_quiet_applies_but_prints_only_the_summary(self):
        out, put = self._run("--apply", "--quiet")
        self.assertEqual(put.call_count, 1)
        self.assertNotIn("PUT", out)
        self.assertIn("updated 1, skipped 1, failed 0", out)

    def test_refuses_without_public_base_url(self):
        with patch.dict("os.environ", {"MINIO_PUBLIC_BASE_URL": ""}):
            with self.assertRaises(CommandError):
                call_command("backfill_https_assets", stdout=StringIO())


class BackfillPagingAndLinksTests(SimpleTestCase):
    def test_next_link_keeps_configured_endpoint_and_only_its_query(self):
        from ingest.management.commands.backfill_https_assets import iter_items

        pages = [
            {"features": [{"id": "a"}], "links": [
                {"rel": "next", "href": "https://public.example/stac/collections/c/items?token=next:c:a&limit=200"}]},
            {"features": [{"id": "b"}], "links": []},
        ]
        responses = [MagicMock(json=MagicMock(return_value=p)) for p in pages]
        with patch("ingest.management.commands.backfill_https_assets.requests.get", side_effect=responses) as get:
            ids = [i["id"] for i in iter_items("http://stac:8080", "c")]
        self.assertEqual(ids, ["a", "b"])
        self.assertEqual(get.call_args_list[1].args[0], "http://stac:8080/collections/c/items")
        self.assertEqual(get.call_args_list[1].kwargs["params"], {"token": "next:c:a", "limit": "200"})

    def test_put_keeps_custom_links_and_drops_generated_ones(self):
        from ingest.management.commands.backfill_https_assets import put_item

        item = {"id": "i", "links": [
            {"rel": "self", "href": "x"}, {"rel": "root", "href": "x"},
            {"rel": "derived_from", "href": "https://src"}, {"rel": "via", "href": "https://v"}]}
        with patch("ingest.management.commands.backfill_https_assets.requests.put") as put:
            put_item("http://stac:8080", "c", item)
        rels = [link["rel"] for link in put.call_args.kwargs["json"]["links"]]
        self.assertEqual(rels, ["derived_from", "via"])

    def test_stalled_token_falls_back_to_date_windows_and_ends(self):
        from ingest.management.commands.backfill_https_assets import iter_items

        def feat(i, day):
            return {"id": i, "properties": {"datetime": f"2026-01-{day:02d}T00:00:00Z"}}

        nxt = {"rel": "next", "href": "https://pub/stac/collections/c/items?token=same"}
        pages = [
            {"features": [feat("c", 3), feat("b", 2)], "links": [nxt]},   # first page
            {"features": [feat("c", 3), feat("b", 2)], "links": [nxt]},   # token replays it
            {"features": [feat("b", 2), feat("a", 1)], "links": [nxt]},   # date window ../2026-01-02
            {"features": [feat("a", 1)], "links": [nxt]},                 # window ../2026-01-01: nothing new
        ]
        responses = [MagicMock(json=MagicMock(return_value=p)) for p in pages]
        with patch("ingest.management.commands.backfill_https_assets.requests.get", side_effect=responses) as get:
            ids = [i["id"] for i in iter_items("http://stac:8080", "c")]
        self.assertEqual(ids, ["c", "b", "a"])
        self.assertEqual(get.call_args_list[2].kwargs["params"]["datetime"], "../2026-01-02T00:00:00Z")
