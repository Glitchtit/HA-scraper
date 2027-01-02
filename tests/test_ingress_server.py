"""Tests for the add-on ingress web server (addon/ingress_server.py)."""

from __future__ import annotations

import json
import logging
import threading
import time
from io import BytesIO, StringIO
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Fixture: the ingress_server module, as the add-on image imports it
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ingress_mod() -> ModuleType:
    import ingress_server

    return ingress_server


@pytest.fixture(autouse=True)
def _reset_storage_cache(ingress_mod: ModuleType) -> None:
    """Clear the cached storage URL between tests."""
    ingress_mod._cached_storage_url = None
    yield
    ingress_mod._cached_storage_url = None


# ---------------------------------------------------------------------------
# _resolve_storage_url
# ---------------------------------------------------------------------------


class TestResolveStorageUrl:
    def test_explicit_storage_url_with_trailing_slash_is_trimmed(self, ingress_mod: ModuleType) -> None:
        assert (
            ingress_mod._resolve_storage_url({"storage_url": "http://storage:8099/"})
            == "http://storage:8099"
        )

    @pytest.mark.parametrize(
        "hostname",
        [
            "0a9ed235-ha-storage",
            "0a9ed235-ha-storage:8099",
            "http://0a9ed235-ha-storage:8099/",
        ],
    )
    def test_storage_hostname_with_port_or_scheme(
        self, ingress_mod: ModuleType, hostname: str
    ) -> None:
        """A storage_hostname typed with a port or scheme still resolves once."""
        assert (
            ingress_mod._resolve_storage_url({"storage_hostname": hostname})
            == "http://0a9ed235-ha-storage:8099"
        )


# ---------------------------------------------------------------------------
# _read_options
# ---------------------------------------------------------------------------


class TestReadOptions:
    def test_returns_empty_dict_when_file_missing(self, ingress_mod: ModuleType) -> None:
        with mock.patch("builtins.open", side_effect=FileNotFoundError):
            assert ingress_mod._read_options() == {}

    def test_returns_empty_dict_on_invalid_json(self, ingress_mod: ModuleType, tmp_path: Path) -> None:
        bad = tmp_path / "options.json"
        bad.write_text("not json")
        with mock.patch.object(ingress_mod, "_OPTIONS_PATH", str(bad)):
            assert ingress_mod._read_options() == {}

    def test_returns_parsed_options(self, ingress_mod: ModuleType, tmp_path: Path) -> None:
        opts_file = tmp_path / "options.json"
        opts_file.write_text(json.dumps({"storage_url": "http://storage", "store_id": "N110"}))
        with mock.patch.object(ingress_mod, "_OPTIONS_PATH", str(opts_file)):
            result = ingress_mod._read_options()
        assert result["storage_url"] == "http://storage"
        assert result["store_id"] == "N110"


# ---------------------------------------------------------------------------
# _build_args
# ---------------------------------------------------------------------------


class TestBuildArgs:
    def test_basic_fields(self, ingress_mod: ModuleType) -> None:
        opts = {
            "store_id": "N110",
            "storage_url": "http://storage:9283",
        }
        ns = ingress_mod._build_args(opts)
        assert ns.store == "N110"
        assert ns.storage_url == "http://storage:9283"

    def test_defaults(self, ingress_mod: ModuleType) -> None:
        ns = ingress_mod._build_args({})
        assert ns.store == ""
        assert ns.upload_images is True
        assert ns.searxng_url == ""


# ---------------------------------------------------------------------------
# _capture_logs
# ---------------------------------------------------------------------------


class TestCaptureLogs:
    def test_captures_info(self, ingress_mod: ModuleType) -> None:
        with ingress_mod._capture_logs() as logs:
            logging.getLogger("scraper").info("hello world")
        assert len(logs) >= 1
        assert logs[0]["level"] == "INFO"
        assert "hello world" in logs[0]["message"]

    def test_captures_debug(self, ingress_mod: ModuleType) -> None:
        with ingress_mod._capture_logs() as logs:
            logging.getLogger("main").debug("debug msg")
        assert any(r["level"] == "DEBUG" for r in logs)

    def test_handler_removed_after_context(self, ingress_mod: ModuleType) -> None:
        lgr = logging.getLogger("scraper")
        before = len(lgr.handlers)
        with ingress_mod._capture_logs():
            during = len(lgr.handlers)
        after = len(lgr.handlers)
        assert during == before + 1
        assert after == before


# ---------------------------------------------------------------------------
# _handle_config
# ---------------------------------------------------------------------------


class TestHandleConfig:
    def test_no_options_file(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_read_options", return_value={}):
            cfg = ingress_mod._handle_config()
        assert cfg["configured"] is False

    def test_fully_configured(self, ingress_mod: ModuleType) -> None:
        opts = {
            "storage_url": "http://storage",
            "store_id": "N110",
        }
        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            cfg = ingress_mod._handle_config()
        assert cfg == {"configured": True, "store_id": "N110"}


# ---------------------------------------------------------------------------
# _handle_search
# ---------------------------------------------------------------------------


class TestHandleSearch:
    def test_empty_query(self, ingress_mod: ModuleType) -> None:
        result = ingress_mod._handle_search({})
        assert result["success"] is False
        assert "required" in result["error"].lower()

    def test_blank_query(self, ingress_mod: ModuleType) -> None:
        result = ingress_mod._handle_search({"query": "   "})
        assert result["success"] is False

    def test_successful_search(self, ingress_mod: ModuleType) -> None:
        from scraper.scraper import Product

        fake_products = [
            Product(name="Maito 1L", ean="6411234000001", description="Kevytmaito"),
        ]
        mock_scraper = mock.MagicMock()
        mock_scraper.search.return_value = iter(fake_products)

        with mock.patch.object(ingress_mod, "_read_options", return_value={"store_id": "N110"}):
            with mock.patch("scraper.scraper.KRuokaScraper", return_value=mock_scraper):
                result = ingress_mod._handle_search({"query": "maito", "max_products": 10})

        assert result["success"] is True
        assert len(result["products"]) == 1
        assert result["products"][0]["name"] == "Maito 1L"
        assert result["products"][0]["ean"] == "6411234000001"

    def test_search_falls_through_to_second_store(self, ingress_mod: ModuleType) -> None:
        """With several stores configured, hits from a later store are
        returned when the first store has none."""
        asked: list[str] = []

        def post(url, json=None, timeout=None):
            store_id = json["variables"]["storeId"]
            asked.append(store_id)
            results = [] if store_id == "K532" else [{
                "__typename": "Product",
                "ean": "6410405082657",
                "localizedName": {"finnish": "Pirkka kevytmaito 1l"},
            }]
            resp = mock.MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"data": {"productAndAssortmentSearchV2": {
                "results": results, "totalHits": len(results),
            }}}
            return resp

        session = mock.MagicMock()
        session.post.side_effect = post

        with mock.patch.object(ingress_mod, "_read_options", return_value={"store_id": "K532,N110"}):
            with mock.patch("scraper.scraper._make_graphql_session", return_value=session):
                result = ingress_mod._handle_search({"query": "kevytmaito"})

        assert asked == ["K532", "N110"]
        assert result["success"] is True
        assert [p["ean"] for p in result["products"]] == ["6410405082657"]

    def test_search_during_kruoka_outage_is_not_success(
        self, ingress_mod: ModuleType, world
    ) -> None:
        """An outage is not "No products found": the search reports an error."""
        world.kruoka.catalogue = {"K532": {"6410405060457": "Sprite 0,33 l"}}
        world.kruoka.down = True
        with mock.patch.object(
            ingress_mod, "_read_options", return_value={"store_id": "K532"}
        ):
            result = ingress_mod._handle_search({"query": "sprite"})
        assert result["success"] is False
        assert result["error"] == "K-Ruoka did not answer (store K532); check the store ID or try again"

    def test_search_names_an_unanswered_store(
        self, ingress_mod: ModuleType, world
    ) -> None:
        """A wrong store id is recognisable: the error names the store."""
        world.kruoka.broken_stores = {"K9999"}
        with mock.patch.object(
            ingress_mod, "_read_options", return_value={"store_id": "K9999"}
        ):
            result = ingress_mod._handle_search({"query": "sprite"})
        assert result["success"] is False
        assert "K9999" in result["error"]

    def test_search_names_only_the_unanswered_store(
        self, ingress_mod: ModuleType, world
    ) -> None:
        """A store that answers with nothing is not blamed for the failure."""
        world.kruoka.catalogue = {"K532": {"6410405060457": "Sprite 0,33 l"}}
        world.kruoka.broken_stores = {"K9999"}
        with mock.patch.object(
            ingress_mod, "_read_options", return_value={"store_id": "K532,K9999"}
        ):
            result = ingress_mod._handle_search({"query": "kaffekanna"})
        assert result["success"] is False
        assert "K9999" in result["error"]
        assert "K532" not in result["error"]

    def test_search_without_hits_is_still_success(
        self, ingress_mod: ModuleType, world
    ) -> None:
        """K-Ruoka answers and has no match: that really is no products."""
        world.kruoka.catalogue = {"K532": {"6410405060457": "Sprite 0,33 l"}}
        with mock.patch.object(
            ingress_mod, "_read_options", return_value={"store_id": "K532"}
        ):
            result = ingress_mod._handle_search({"query": "kaffekanna"})
        assert result == {"success": True, "products": []}

    def test_search_exception(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_read_options", return_value={}):
            with mock.patch(
                "scraper.scraper.KRuokaScraper",
                side_effect=RuntimeError("connection error"),
            ):
                result = ingress_mod._handle_search({"query": "test"})
        assert result["success"] is False
        assert "connection error" in result["error"]


# ---------------------------------------------------------------------------
# _handle_discover
# ---------------------------------------------------------------------------


EAN = "6410405082657"


@pytest.fixture
def options(ingress_mod: ModuleType):
    """The add-on options as the handlers read them."""
    opts = {"store_id": "K532", "storage_url": "http://storage"}
    with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
        yield opts


class TestHandleDiscover:
    def test_queue_item_is_created_stocked_and_marked_done(
        self, ingress_mod: ModuleType, world, options,
    ) -> None:
        world.kruoka.catalogue = {"K532": {EAN: "Pirkka kevytmaito 1l"}}
        world.storage.enqueue(EAN)

        result = ingress_mod._handle_discover()

        assert result["success"] is True
        assert result["skipped"] is False
        assert any("Pirkka kevytmaito 1l" in line["message"] for line in result["logs"])
        product_id = world.storage.barcodes[EAN]
        product = world.storage.products[product_id]
        assert product["name"] == "Pirkka kevytmaito 1l"
        assert product["picture_filename"] == f"{EAN}.jpg"
        assert world.downloads == [f"https://img.example/{EAN}"]
        assert world.storage.stock[product_id] == 1.0
        assert world.storage.queue[0]["status"] == "done"
        assert world.storage.queue[0]["result_product_id"] == product_id

    def test_barcode_found_nowhere_is_marked_as_error(
        self, ingress_mod: ModuleType, world, options,
    ) -> None:
        world.storage.enqueue(EAN)

        result = ingress_mod._handle_discover()

        assert result["success"] is True
        assert world.storage.products == {}
        assert world.storage.queue[0]["status"] == "error"
        assert EAN in world.storage.queue[0]["error_message"]

    def test_unreadable_queue_fails_the_task(
        self, ingress_mod: ModuleType, world, options,
    ) -> None:
        from scraper.storage_client import StorageAPIError

        world.storage.failing["get_barcode_queue"] = StorageAPIError("down")

        result = ingress_mod._handle_discover()

        assert result["success"] is False

    def test_single_barcode_is_created_and_stocked(
        self, ingress_mod: ModuleType, world, options,
    ) -> None:
        world.kruoka.catalogue = {"K532": {EAN: "Pirkka kevytmaito 1l"}}

        result = ingress_mod._handle_discover({"barcode": EAN})

        assert result["success"] is True
        assert result["product"]["name"] == "Pirkka kevytmaito 1l"
        product_id = world.storage.barcodes[EAN]
        assert result["product_id"] == product_id
        assert world.storage.stock[product_id] == 1.0
        assert result["logs"]

    def test_single_barcode_with_add_stock_false_is_created_not_stocked(
        self, ingress_mod: ModuleType, world, options,
    ) -> None:
        # HA-stock's shopping-list scan: the product is wanted, not owned.
        world.kruoka.catalogue = {"K532": {EAN: "Pirkka kevytmaito 1l"}}

        result = ingress_mod._handle_discover({"barcode": EAN, "add_stock": False})

        assert result["success"] is True
        product_id = world.storage.barcodes[EAN]
        assert result["product_id"] == product_id
        assert world.storage.stock.get(product_id, 0) == 0


# ---------------------------------------------------------------------------
# _handle_update
# ---------------------------------------------------------------------------


class TestHandleUpdate:
    def test_update_fills_in_placeholder_name_and_availability(
        self, ingress_mod: ModuleType, world, options,
    ) -> None:
        world.kruoka.catalogue = {"K532": {EAN: "Pirkka kevytmaito 1l"}}
        product_id = world.storage.add_product(f"Unknown product ({EAN})", barcode=EAN)

        result = ingress_mod._handle_update()

        assert result["success"] is True
        assert result["logs"]
        assert world.storage.products[product_id]["name"] == "Pirkka kevytmaito 1l"
        assert world.storage.availability[product_id] == [
            {"store_id": "K532", "available": True}
        ]


# ---------------------------------------------------------------------------
# Discover/Update with no Storage URL
# ---------------------------------------------------------------------------


class TestMissingStorageRefusal:
    """Discover and Update refuse before touching main.py when Storage is gone."""

    MESSAGE = "Storage could not be found - set storage_hostname or storage_url"

    def test_discover_refuses_with_empty_body(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_resolve_storage_url", return_value=""):
            result = ingress_mod._handle_discover({})

        assert result == {"success": False, "error": self.MESSAGE}

    def test_batch_discover_does_not_run_the_pipeline(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_resolve_storage_url", return_value=""):
            with mock.patch("main._discover_products") as discover:
                ingress_mod._handle_discover()

        discover.assert_not_called()

    def test_single_barcode_discover_refuses(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_resolve_storage_url", return_value=""):
            with mock.patch("main._discover_single_barcode") as single:
                result = ingress_mod._handle_discover({"barcode": EAN})

        assert result == {"success": False, "error": self.MESSAGE}
        single.assert_not_called()

    def test_update_refuses(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_resolve_storage_url", return_value=""):
            with mock.patch("main._update_products") as update:
                result = ingress_mod._handle_update()

        assert result == {"success": False, "error": self.MESSAGE}
        update.assert_not_called()


# ---------------------------------------------------------------------------
# _handle_add_products
# ---------------------------------------------------------------------------


class TestHandleAddProducts:
    def test_empty_products(self, ingress_mod: ModuleType) -> None:
        result = ingress_mod._handle_add_products({})
        assert result["success"] is False
        assert "No products" in result["error"]

    def test_products_not_a_list(self, ingress_mod: ModuleType) -> None:
        result = ingress_mod._handle_add_products({"products": "bad"})
        assert result["success"] is False

    def test_missing_storage_config(self, ingress_mod: ModuleType) -> None:
        """With no storage_url and no auto-detection, add_products fails."""
        with mock.patch.object(ingress_mod, "_read_options", return_value={}):
            result = ingress_mod._handle_add_products(
                {"products": [{"name": "Test"}]}
            )
        assert result["success"] is False
        assert result["error"] == ingress_mod._NO_STORAGE_ERROR

    def test_adds_product_successfully(self, ingress_mod: ModuleType) -> None:
        opts = {
            "storage_url": "http://storage",
        }
        mock_storage = mock.MagicMock()
        mock_storage.get_product_by_barcode.return_value = None
        mock_storage.create_product.return_value = 42

        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            with mock.patch(
                "scraper.storage_client.StorageClient", return_value=mock_storage
            ):
                result = ingress_mod._handle_add_products(
                    {
                        "products": [
                            {"name": "Maito 1L", "ean": "6411234000001", "description": "Kevytmaito"},
                        ]
                    }
                )

        assert result["success"] is True
        assert result["added"] == 1
        assert result["errors"] == []
        mock_storage.create_product.assert_called_once_with(
            "Maito 1L", description="Kevytmaito"
        )
        mock_storage.add_barcode.assert_called_once_with(42, "6411234000001")

    def test_skips_existing_barcode(self, ingress_mod: ModuleType) -> None:
        opts = {"storage_url": "http://storage"}
        mock_storage = mock.MagicMock()
        mock_storage.get_product_by_barcode.return_value = {"id": 1, "name": "Existing"}

        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            with mock.patch(
                "scraper.storage_client.StorageClient", return_value=mock_storage
            ):
                result = ingress_mod._handle_add_products(
                    {"products": [{"name": "Existing", "ean": "111"}]}
                )

        assert result["success"] is True
        assert result["added"] == 0
        mock_storage.create_product.assert_not_called()

    def test_handles_storage_error(self, ingress_mod: ModuleType) -> None:
        from scraper.storage_client import StorageAPIError

        opts = {"storage_url": "http://storage"}
        mock_storage = mock.MagicMock()
        mock_storage.get_product_by_barcode.return_value = None
        mock_storage.create_product.side_effect = StorageAPIError("conflict")

        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            with mock.patch(
                "scraper.storage_client.StorageClient", return_value=mock_storage
            ):
                result = ingress_mod._handle_add_products(
                    {"products": [{"name": "Bad", "ean": "222"}]}
                )

        assert result["success"] is False
        assert result["added"] == 0
        assert len(result["errors"]) == 1
        assert "conflict" in result["errors"][0]

    def test_skips_empty_name(self, ingress_mod: ModuleType) -> None:
        opts = {"storage_url": "http://storage"}
        mock_storage = mock.MagicMock()

        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            with mock.patch(
                "scraper.storage_client.StorageClient", return_value=mock_storage
            ):
                result = ingress_mod._handle_add_products(
                    {"products": [{"name": "", "ean": "333"}]}
                )

        assert result["added"] == 0
        mock_storage.create_product.assert_not_called()

    def test_forwards_parent_and_group(self, ingress_mod: ModuleType) -> None:
        """HA-storage files a product it finds for a generic item under it."""
        mock_storage = mock.MagicMock()
        mock_storage.get_product_by_barcode.return_value = None
        mock_storage.create_product.return_value = 43
        with mock.patch.object(ingress_mod, "_read_options", return_value={"storage_url": "http://storage"}):
            with mock.patch("scraper.storage_client.StorageClient", return_value=mock_storage):
                result = ingress_mod._handle_add_products({"products": [
                    {"name": "Valio juustokreemi", "ean": "6408430142842",
                     "parent_id": 1941, "product_group_id": 21},
                    {"name": "Toinen", "ean": "6408430142843", "parent_id": "x", "product_group_id": True},
                ]})
        assert result["added_ids"] == [43, 43]
        first, second = mock_storage.create_product.call_args_list
        assert first.kwargs["parent_id"] == 1941 and first.kwargs["product_group_id"] == 21
        assert "parent_id" not in second.kwargs and "product_group_id" not in second.kwargs

    def test_empty_product_list(self, ingress_mod: ModuleType) -> None:
        result = ingress_mod._handle_add_products({"products": []})
        assert result["success"] is False
        assert "No products" in result["error"]

    def test_unexpected_exception(self, ingress_mod: ModuleType) -> None:
        opts = {"storage_url": "http://storage"}
        mock_storage = mock.MagicMock()
        mock_storage.get_product_by_barcode.return_value = None
        mock_storage.create_product.side_effect = RuntimeError("unexpected")

        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            with mock.patch(
                "scraper.storage_client.StorageClient", return_value=mock_storage
            ):
                result = ingress_mod._handle_add_products(
                    {"products": [{"name": "Fail", "ean": "444"}]}
                )

        assert result["success"] is False
        assert result["added"] == 0
        assert len(result["errors"]) == 1
        assert "unexpected" in result["errors"][0]

    def _add(self, ingress_mod, world, item, **opts):
        opts = {"storage_url": "http://storage", **opts}
        with mock.patch.object(ingress_mod, "_read_options", return_value=opts):
            return ingress_mod._handle_add_products({"products": [item]})

    def test_uploads_image_when_image_url_present(self, ingress_mod, world) -> None:
        result = self._add(ingress_mod, world, {
            "name": "Juice", "ean": "555", "image_url": "https://example.com/juice.jpg",
        }, upload_images=True)

        assert result["added_ids"] == [1]
        assert world.downloads == ["https://example.com/juice.jpg"]
        assert world.storage.products[1]["picture_filename"] == "555.jpg"

    def test_skips_image_upload_when_disabled(self, ingress_mod, world) -> None:
        result = self._add(ingress_mod, world, {
            "name": "Juice", "ean": "555", "image_url": "https://example.com/juice.jpg",
        }, upload_images=False)

        assert result["added"] == 1
        assert world.downloads == []

    def test_writes_availability_for_ean(self, ingress_mod, world) -> None:
        world.kruoka.catalogue = {"N110": {"6411234000001": "Maito 1L"}}

        result = self._add(ingress_mod, world,
                           {"name": "Maito 1L", "ean": "6411234000001"}, store_id="N110")

        assert result["added"] == 1
        assert world.storage.availability == {1: [{"store_id": "N110", "available": True}]}

    def test_sweep_price_used_skips_lookup_price(self, ingress_mod, world) -> None:
        entries = [
            {"store_id": "N110", "available": True, "price": 2.5, "price_currency": "EUR"}
        ]
        with mock.patch("main._make_price_scrapers", return_value=["dummy-scraper"]), \
             mock.patch("main._collect_availability", return_value=entries), \
             mock.patch("main._lookup_price") as mock_lookup:
            result = self._add(ingress_mod, world, {"name": "Juice", "ean": "999"})

        assert result["success"] is True
        assert world.storage.products[1]["unit_price"] == 2.5
        mock_lookup.assert_not_called()

    def test_no_ean_writes_no_barcode_or_availability(self, ingress_mod, world) -> None:
        result = self._add(ingress_mod, world, {"name": "No EAN item"}, store_id="N110")

        assert result["added"] == 1
        assert world.storage.barcodes == {}
        assert world.storage.availability == {}
        assert world.kruoka.requests == []


# ---------------------------------------------------------------------------
# HTTP handler (do_GET / do_POST)
# ---------------------------------------------------------------------------


class TestHTTPHandler:
    """Test the HTTP request handler routing."""

    def _make_handler(
        self,
        ingress_mod: ModuleType,
        method: str,
        path: str,
        body: dict | None = None,
    ) -> tuple[int, dict | str]:
        """Create a mock handler and invoke do_GET or do_POST."""
        body_bytes = json.dumps(body).encode() if body is not None else b""

        handler = ingress_mod._Handler.__new__(ingress_mod._Handler)
        handler.path = path
        handler.headers = {"Content-Length": str(len(body_bytes)), "Content-Type": "application/json"}
        handler.rfile = BytesIO(body_bytes)
        handler.wfile = BytesIO()
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.client_address = ("127.0.0.1", 12345)

        # Capture send_response / send_header / end_headers
        response_status = []
        headers_sent: dict[str, str] = {}

        def mock_send_response(code: int) -> None:
            response_status.append(code)

        def mock_send_header(key: str, val: str) -> None:
            headers_sent[key] = val

        def mock_end_headers() -> None:
            pass

        handler.send_response = mock_send_response
        handler.send_header = mock_send_header
        handler.end_headers = mock_end_headers

        if method == "GET":
            handler.do_GET()
        else:
            handler.do_POST()

        status = response_status[0] if response_status else 0
        output = handler.wfile.getvalue()

        # Try to parse as JSON
        try:
            return status, json.loads(output)
        except (json.JSONDecodeError, ValueError):
            return status, output.decode()

    def _wait_for_task(self, ingress_mod: ModuleType, task_id: str) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, task = self._make_handler(ingress_mod, "GET", f"/api/task/{task_id}")
            assert status == 200
            if task["status"] != "running":
                return task
            time.sleep(0.01)
        raise AssertionError(f"task {task_id} still running")

    def test_get_root_serves_html(self, ingress_mod: ModuleType) -> None:
        status, body = self._make_handler(ingress_mod, "GET", "/")
        assert status == 200
        assert "Scraper" in body

    def test_get_api_config(self, ingress_mod: ModuleType) -> None:
        with mock.patch.object(ingress_mod, "_read_options", return_value={}):
            status, body = self._make_handler(ingress_mod, "GET", "/api/config")
        assert status == 200
        assert body["configured"] is False

    def test_post_search_empty(self, ingress_mod: ModuleType) -> None:
        status, body = self._make_handler(ingress_mod, "POST", "/api/search", body={})
        assert status == 200
        assert body["status"] == "running"
        task_id = body["task_id"]
        time.sleep(0.1)
        status2, result = self._make_handler(ingress_mod, "GET", f"/api/task/{task_id}")
        assert status2 == 200
        assert result["success"] is False

    def test_post_unknown_endpoint(self, ingress_mod: ModuleType) -> None:
        status, body = self._make_handler(ingress_mod, "POST", "/api/unknown", body={})
        assert status == 404

    def test_post_invalid_json(self, ingress_mod: ModuleType) -> None:
        handler = ingress_mod._Handler.__new__(ingress_mod._Handler)
        handler.path = "/api/search"
        bad_body = b"not json"
        handler.headers = {"Content-Length": str(len(bad_body)), "Content-Type": "application/json"}
        handler.rfile = BytesIO(bad_body)
        handler.wfile = BytesIO()
        handler.requestline = "POST /api/search HTTP/1.1"
        handler.client_address = ("127.0.0.1", 12345)

        response_status = []
        handler.send_response = lambda code: response_status.append(code)
        handler.send_header = lambda k, v: None
        handler.end_headers = lambda: None

        handler.do_POST()

        assert response_status[0] == 400

    def test_post_discover_no_config(self, ingress_mod: ModuleType) -> None:
        """Without a Storage URL the queue cannot be read: the task fails."""
        with mock.patch.object(ingress_mod, "_read_options", return_value={}):
            status, body = self._make_handler(ingress_mod, "POST", "/api/discover")
            assert status == 200
            assert body["status"] == "running"
            result = self._wait_for_task(ingress_mod, body["task_id"])
        assert result["success"] is False

    def test_post_add_products_no_body(self, ingress_mod: ModuleType) -> None:
        status, body = self._make_handler(ingress_mod, "POST", "/api/add_products", body={})
        assert status == 200
        assert body["status"] == "running"
        task_id = body["task_id"]
        time.sleep(0.1)
        status2, result = self._make_handler(ingress_mod, "GET", f"/api/task/{task_id}")
        assert status2 == 200
        assert result["success"] is False
        assert "No products" in result["error"]


class TestSingleFlight:
    """Only Update and queue discover take the long-operation lock; scans,
    searches and adds are served while one of them runs."""

    _make_handler = TestHTTPHandler._make_handler
    _wait_for_task = TestHTTPHandler._wait_for_task

    @pytest.fixture
    def running_update(self, ingress_mod: ModuleType, world, options):
        world.kruoka.catalogue = {"K532": {EAN: "Pirkka kevytmaito 1l"}}
        release = threading.Event()

        def slow_update(args):
            logging.getLogger("main").info("Updating product 1 of 2")
            release.wait(5)
            return 0

        with mock.patch("main._update_products", slow_update):
            status, body = self._make_handler(ingress_mod, "POST", "/api/update")
            assert status == 200
            yield body["task_id"]
            release.set()
            assert self._wait_for_task(ingress_mod, body["task_id"])["success"] is True

    def _task_now(self, ingress_mod, task_id):
        return self._make_handler(ingress_mod, "GET", f"/api/task/{task_id}")[1]

    def test_running_task_publishes_its_log_lines(self, ingress_mod, running_update):
        deadline = time.monotonic() + 5
        while not self._task_now(ingress_mod, running_update).get("logs"):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        task = self._task_now(ingress_mod, running_update)
        assert task["status"] == "running"
        assert "Updating product 1 of 2" in task["logs"][0]["message"]

    def test_second_update_and_queue_discover_get_409(self, ingress_mod, running_update):
        assert self._make_handler(ingress_mod, "POST", "/api/update")[0] == 409
        assert self._make_handler(ingress_mod, "POST", "/api/discover")[0] == 409
        assert self._make_handler(ingress_mod, "POST", "/api/discover", body={})[0] == 409

    def test_search_is_served_during_update(self, ingress_mod, running_update):
        status, body = self._make_handler(
            ingress_mod, "POST", "/api/search", body={"query": "kevytmaito"})

        assert status == 200
        result = self._wait_for_task(ingress_mod, body["task_id"])
        assert [p["ean"] for p in result["products"]] == [EAN]

    def test_single_scan_is_served_during_update(self, ingress_mod, world, running_update):
        status, body = self._make_handler(
            ingress_mod, "POST", "/api/discover", body={"barcode": EAN})

        assert status == 200
        result = self._wait_for_task(ingress_mod, body["task_id"])
        assert result["success"] is True
        assert result["product_id"] == world.storage.barcodes[EAN]
        # The scan's log is its own, not the Update's.
        assert not any("Updating product" in line["message"] for line in result["logs"])

    def test_add_products_is_served_during_update(self, ingress_mod, running_update):
        status, body = self._make_handler(
            ingress_mod, "POST", "/api/add_products",
            body={"products": [{"name": "Pirkka kevytmaito 1l", "ean": EAN}]})

        assert status == 200
        assert self._wait_for_task(ingress_mod, body["task_id"])["added"] == 1


# ---------------------------------------------------------------------------
# HTML content checks
# ---------------------------------------------------------------------------


class TestHTMLContent:
    """Verify the HTML UI contains the required UI elements."""

    def test_has_search_input(self, ingress_mod: ModuleType) -> None:
        assert 'id="query"' in ingress_mod._HTML

    def test_has_search_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="search-btn"' in ingress_mod._HTML

    def test_has_discover_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="discover-btn"' in ingress_mod._HTML

    def test_has_update_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="update-btn"' in ingress_mod._HTML

    def test_has_terminal_pane(self, ingress_mod: ModuleType) -> None:
        assert 'id="terminal"' in ingress_mod._HTML

    def test_has_verbose_toggle(self, ingress_mod: ModuleType) -> None:
        assert 'id="verbose-toggle"' in ingress_mod._HTML

    def test_has_clear_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="clear-btn"' in ingress_mod._HTML

    def test_has_max_products_input(self, ingress_mod: ModuleType) -> None:
        assert 'id="max-products"' in ingress_mod._HTML

    def test_has_config_card(self, ingress_mod: ModuleType) -> None:
        assert 'id="config-card"' in ingress_mod._HTML

    def test_esc_escapes_quotes_for_attribute_values(self, ingress_mod: ModuleType) -> None:
        # esc() output goes inside src="..." and alt="..."; innerHTML alone
        # leaves quotes as they are, so a product name could add attributes.
        html = ingress_mod._HTML
        start = html.index("function esc(s)")
        body = html[start:html.index("}", start)]
        assert """.replace(/"/g, "&quot;")""" in body
        assert """.replace(/'/g, "&#39;")""" in body

    def test_errors_shown_once_without_error_prefix(self, ingress_mod: ModuleType) -> None:
        html = ingress_mod._HTML
        assert "esc(err)" not in html
        assert "String(err)" not in html
        assert "function errText(" in html

    def test_run_action_shows_task_error(self, ingress_mod: ModuleType) -> None:
        # Discover/Update can end as {"success": False, "error": ...} with no
        # logs (Storage not found, handler exception); the page must show it.
        html = ingress_mod._HTML
        start = html.index("function runAction(")
        body = html[start:html.index("\n  }\n", start)]
        assert 'logs.push({ level: "ERROR", message: String(data.error) })' in body
        assert 'esc(data.error)' in body

    def test_has_select_all_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="select-all-btn"' in ingress_mod._HTML

    def test_has_select_none_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="select-none-btn"' in ingress_mod._HTML

    def test_has_add_products_button(self, ingress_mod: ModuleType) -> None:
        assert 'id="add-products-btn"' in ingress_mod._HTML

    def test_has_selection_toolbar(self, ingress_mod: ModuleType) -> None:
        assert 'id="selection-toolbar"' in ingress_mod._HTML

    def test_has_selection_count(self, ingress_mod: ModuleType) -> None:
        assert 'id="selection-count"' in ingress_mod._HTML

    def test_has_add_status(self, ingress_mod: ModuleType) -> None:
        assert 'id="add-status"' in ingress_mod._HTML

    def test_do_add_products_uses_its_own_busy_flag(self, ingress_mod: ModuleType) -> None:
        # Add products must have its own flag: while it shared `running` with
        # runAction, clicking Add during an Update silently did nothing.
        html = ingress_mod._HTML
        start = html.index("function doAddProducts")
        end = len(html)
        for marker in ("  function ", "// ── Action runner"):
            idx = html.find(marker, start + 1)
            if idx != -1:
                end = min(end, idx)
        body = html[start:end]
        assert "if (adding) return" in body
        assert "if (running) return" not in body
        assert "actionBtns" not in body


# ---------------------------------------------------------------------------
# Nightly Update
# ---------------------------------------------------------------------------


class TestNightlyUpdate:
    """The add-on starts an Update once a night at ``update_hour``; the test
    drives the clock by calling the loop's tick with the times it would see."""

    _make_handler = TestHTTPHandler._make_handler
    _wait_for_task = TestHTTPHandler._wait_for_task

    @pytest.fixture(autouse=True)
    def _reset_armed(self, ingress_mod: ModuleType) -> None:
        """The arming date persists between tests; start each one clean."""
        ingress_mod._nightly_armed_for = None
        ingress_mod._nightly_shifted_to = None
        yield
        ingress_mod._nightly_armed_for = None
        ingress_mod._nightly_shifted_to = None

    @pytest.fixture
    def runs(self, ingress_mod: ModuleType, world):
        calls: list = []

        def fake_update(args):
            calls.append(args)
            return 0

        with mock.patch("main._update_products", fake_update):
            yield calls

    def _opts(self, ingress_mod, **extra):
        opts = {"store_id": "K532", "storage_url": "http://storage", **extra}
        return mock.patch.object(ingress_mod, "_read_options", return_value=opts)

    def _tick(self, ingress_mod, previous, now):
        from datetime import datetime

        task_id = ingress_mod._nightly_tick(
            datetime.fromisoformat(now), datetime.fromisoformat(previous)
        )
        if task_id is not None:
            self._wait_for_task(ingress_mod, task_id)
        return task_id

    def test_runs_once_when_the_hour_passes(self, ingress_mod, runs):
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00")
            assert self._tick(ingress_mod, "2026-11-18T03:00", "2026-11-18T03:01") is None

        assert len(runs) == 1
        task_id = max(ingress_mod._tasks, key=int)
        assert ingress_mod._tasks[task_id]["success"] is True

    def test_runs_when_the_clock_skips_the_hour(self, ingress_mod, runs):
        """The clock jumps 02:59 -> 04:00, so hour 3 never arrives; the tick
        after the jump still counts as the hour passing."""
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2027-03-28T02:59", "2027-03-28T04:00")
            assert self._tick(ingress_mod, "2027-03-28T04:00", "2027-03-28T04:01") is None

        assert len(runs) == 1

    def test_spring_forward_night_runs_once(self, ingress_mod, runs):
        """Minute by minute in Helsinki wall-clock time: the clock-change
        night starts exactly one Update, and the next normal night one more."""
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo

        helsinki = ZoneInfo("Europe/Helsinki")

        def minute_ticks(start: datetime) -> list:
            """Local Helsinki datetimes for 24*60 consecutive minute ticks,
            tzinfo dropped, the way the loop sees them on the wall clock."""
            out, t = [], start
            for _ in range(24 * 60):
                out.append(t.astimezone(helsinki).replace(tzinfo=None))
                t += timedelta(minutes=1)
            return out

        with self._opts(ingress_mod, update_hour=3):
            # The night the clock skips 03:00.
            times = minute_ticks(datetime(2027, 3, 27, 21, 0, tzinfo=timezone.utc))
            for previous, now in zip(times, times[1:]):
                self._tick(ingress_mod, previous.isoformat(), now.isoformat())
            assert len(runs) == 1

            # The next night is normal: hour 3 arrives and runs once more.
            times = minute_ticks(datetime(2027, 3, 28, 21, 0, tzinfo=timezone.utc))
            for previous, now in zip(times, times[1:]):
                self._tick(ingress_mod, previous.isoformat(), now.isoformat())
            assert len(runs) == 2

    def test_not_twice_the_same_day(self, ingress_mod, runs):
        with self._opts(ingress_mod, update_hour=3):
            self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00")
            # As if the add-on had restarted at 02:59 and watched 03:00 again.
            assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00") is None
            assert self._tick(ingress_mod, "2026-11-19T02:59", "2026-11-19T03:00")

        assert len(runs) == 2

    def test_not_right_after_start(self, ingress_mod, runs):
        """The first tick after a start inside the hour is not an hour passing."""
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-11-18T03:10", "2026-11-18T03:11") is None

        assert runs == []

    def test_not_on_a_start_after_the_hour(self, ingress_mod, runs):
        """A tick after the hour with nothing skipped starts nothing: hour 3
        is simply past, and the clock did not skip it."""
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-11-18T04:10", "2026-11-18T04:11") is None

        assert runs == []

    def test_off_with_minus_one(self, ingress_mod, runs):
        with self._opts(ingress_mod, update_hour=-1):
            for hour in range(24):
                self._tick(ingress_mod, f"2026-11-18T{hour:02d}:00", f"2026-11-18T{hour:02d}:01")
                self._tick(ingress_mod, f"2026-11-17T23:59", f"2026-11-18T{hour:02d}:00")

        assert runs == []

    def test_absent_option_behaves_as_3(self, ingress_mod, runs):
        with self._opts(ingress_mod):
            assert self._tick(ingress_mod, "2026-11-18T01:59", "2026-11-18T02:00") is None
            assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00")

        assert len(runs) == 1

    def test_skipped_while_another_long_operation_runs(self, ingress_mod, runs):
        assert ingress_mod._op_lock.acquire(blocking=False)
        try:
            with self._opts(ingress_mod, update_hour=3):
                assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00") is None
        finally:
            ingress_mod._op_lock.release()

        assert runs == []

    def test_manual_update_gets_409_while_the_nightly_one_runs(self, ingress_mod, world):
        release = threading.Event()
        with mock.patch("main._update_products", lambda args: release.wait(5) and 0), \
             self._opts(ingress_mod, update_hour=3):
            from datetime import datetime

            task_id = ingress_mod._nightly_tick(
                datetime(2026, 11, 18, 3, 0), datetime(2026, 11, 18, 2, 59))
            status, _ = self._make_handler(ingress_mod, "POST", "/api/update")
            release.set()
            self._wait_for_task(ingress_mod, task_id)

        assert status == 409

    def test_skipped_without_stores(self, ingress_mod, runs, caplog):
        with self._opts(ingress_mod, update_hour=3, store_id=""), \
             caplog.at_level(logging.INFO, logger="ingress_server"):
            assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00") is None

        assert runs == []
        assert "no stores" in caplog.text

    def test_skipped_when_storage_is_unreachable(self, ingress_mod, runs, monkeypatch, caplog):
        import requests

        def refuse(url, timeout=None):
            raise requests.ConnectionError("no route")

        monkeypatch.setattr(requests, "get", refuse)
        with self._opts(ingress_mod, update_hour=3), \
             caplog.at_level(logging.INFO, logger="ingress_server"):
            assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00") is None

        assert runs == []
        assert "Storage" in caplog.text

    def test_retries_later_in_the_hour_when_storage_was_unreachable(self, ingress_mod, runs, monkeypatch, caplog):
        import requests

        def refuse(url, timeout=None):
            raise requests.ConnectionError("no route")

        monkeypatch.setattr(requests, "get", refuse)
        with self._opts(ingress_mod, update_hour=3), \
             caplog.at_level(logging.INFO, logger="ingress_server"):
            assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00") is None
        # Storage is back on the next minute.
        monkeypatch.setattr(requests, "get", lambda url, timeout=None: mock.Mock(ok=True))
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-11-18T03:00", "2026-11-18T03:01")

        assert len(runs) == 1

    def test_retries_after_the_skipped_hour_when_storage_was_unreachable(self, ingress_mod, runs, monkeypatch, caplog):
        import requests

        def refuse(url, timeout=None):
            raise requests.ConnectionError("no route")

        monkeypatch.setattr(requests, "get", refuse)
        with self._opts(ingress_mod, update_hour=3), \
             caplog.at_level(logging.INFO, logger="ingress_server"):
            assert self._tick(ingress_mod, "2026-03-29T02:59", "2026-03-29T04:00") is None
        # Storage is back on the next minute.
        monkeypatch.setattr(requests, "get", lambda url, timeout=None: mock.Mock(ok=True))
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-03-29T04:00", "2026-03-29T04:01")

        assert len(runs) == 1

    def test_not_right_after_start_in_the_hour_after_a_skipped_hour(self, ingress_mod, runs):
        """The process starts at 04:30, an hour the clock skipped, so the first
        tick inside it does not count."""
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-03-29T04:30", "2026-03-29T04:31") is None

        assert runs == []

    def test_retries_later_in_the_hour_when_the_lock_was_held(self, ingress_mod, runs):
        assert ingress_mod._op_lock.acquire(blocking=False)
        try:
            with self._opts(ingress_mod, update_hour=3):
                assert self._tick(ingress_mod, "2026-11-18T02:59", "2026-11-18T03:00") is None
        finally:
            ingress_mod._op_lock.release()
        with self._opts(ingress_mod, update_hour=3):
            assert self._tick(ingress_mod, "2026-11-18T03:00", "2026-11-18T03:01")

        assert len(runs) == 1


# ---------------------------------------------------------------------------
# _configure_logging
# ---------------------------------------------------------------------------


def test_capture_does_not_leak_debug_to_addon_log(ingress_mod: ModuleType) -> None:
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    root.handlers[:] = []
    try:
        ingress_mod._configure_logging()
        stream = StringIO()
        root.handlers[0].setStream(stream)
        with ingress_mod._capture_logs() as records:
            logging.getLogger("scraper.scraper").debug("No GraphQL results at offset=0")
            logging.getLogger("scraper.scraper").info("Found 3 products")
    finally:
        root.handlers[:], root.level = old_handlers, old_level
    assert len(records) == 2                       # web terminal keeps DEBUG
    assert "No GraphQL results" not in stream.getvalue()   # add-on log stays at INFO
    assert "Found 3 products" in stream.getvalue()
