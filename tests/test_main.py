"""Tests for the scraper's operations (addon/main.py)."""

from __future__ import annotations

from argparse import Namespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from main import (
    sync_product, _parse_store_ids,
    _collect_availability, _register_stores,
)
from scraper.scraper import KRuokaScraper as RealScraper, Product
from scraper.storage_client import StorageAPIError, StorageClient, write_availability


# ---------------------------------------------------------------------------
# parse_args
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# sync_product
# ---------------------------------------------------------------------------

class TestSyncProduct:
    """The create sequence itself is tested in test_create_in_storage.py."""

    def test_existing_barcode_returns_none_without_store_lookups(self, world):
        world.storage.add_product("Maito", barcode="555")
        scraper = MagicMock()

        assert sync_product(
            Product(name="Maito", ean="555"), world.storage,
            price_scrapers=[scraper], avail_scrapers=[scraper],
        ) is None
        scraper.check_store_availability.assert_not_called()
        scraper.search.assert_not_called()
        assert world.storage.called("create_product") == []

    def test_no_image_upload_when_disabled(self, world):
        product = Product(name="Maito", ean="123", image_url="https://img.example.com/photo.jpg")

        assert sync_product(product, world.storage, upload_images=False) == 1
        assert world.downloads == []
        assert world.storage.products[1]["picture_filename"] is None


# ---------------------------------------------------------------------------
# _image_extension helper
# ---------------------------------------------------------------------------

class TestImageExtension:
    def test_known_mime_types(self):
        from scraper.storage_client import _image_extension
        assert _image_extension("image/jpeg", "") == ".jpg"
        assert _image_extension("image/png", "") == ".png"
        assert _image_extension("image/webp", "") == ".webp"

    def test_unknown_mime_falls_back_to_url(self):
        from scraper.storage_client import _image_extension
        assert _image_extension("application/octet-stream", "https://example.com/img.png?w=100") == ".png"

    def test_unknown_mime_no_ext_defaults_to_jpg(self):
        from scraper.storage_client import _image_extension
        assert _image_extension("application/octet-stream", "https://example.com/img") == ".jpg"


# ---------------------------------------------------------------------------
# main – dry run
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# main – missing Storage config
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _validate_args
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _validate_args – --delete-all
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _delete_all_products
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# parse_args – --discover flag
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _validate_args – --discover mode
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _discover_products
# ---------------------------------------------------------------------------

class TestDiscoverProducts:
    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_no_pending_returns_0(self, MockStorage, MockScraper):
        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = []
        storage_instance.get_barcode_queue.return_value = []

        from main import _discover_products
        from argparse import Namespace
        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 0
        assert discovered_ids == []

    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_unknown_barcode_searched_on_kruoka(self, MockStorage, MockScraper):
        from main import _discover_products
        from argparse import Namespace

        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = []
        storage_instance.get_barcode_queue.return_value = [
            {"id": 42, "barcode": "6410405082657", "source": "scanner"},
        ]
        storage_instance.get_product_by_barcode.side_effect = [
            None,  # sync_product check
            None,  # create_in_storage check
        ]
        storage_instance.create_product.return_value = 99

        scraper_instance = MockScraper.return_value
        scraper_instance.search.return_value = iter([
            Product(name="Pirkka kevytmaito 1l", ean="6410405082657"),
        ])

        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 0
        assert discovered_ids == [99]
        scraper_instance.search.assert_called_once()
        storage_instance.create_product.assert_called_once()
        storage_instance.add_stock.assert_called_once_with(99, amount=1.0)
        storage_instance.update_barcode_queue_item.assert_called_once_with(
            42, status="done", result_product_id=99,
        )

    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_grocy_import_without_amount_skips_stock(self, MockStorage, MockScraper):
        """A grocy-import queue item with NULL amount had no stock: skip, do not add 1."""
        from main import _discover_products
        from argparse import Namespace

        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = []
        storage_instance.get_barcode_queue.return_value = [
            {"id": 42, "barcode": "6410405082657",
             "source": "grocy-import", "import_stock_amount": None},
        ]
        storage_instance.get_product_by_barcode.side_effect = [
            None,  # sync_product check
            None,  # create_in_storage check
        ]
        storage_instance.create_product.return_value = 99

        scraper_instance = MockScraper.return_value
        scraper_instance.search.return_value = iter([
            Product(name="Pirkka kevytmaito 1l", ean="6410405082657"),
        ])

        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 0
        assert discovered_ids == [99]
        storage_instance.add_stock.assert_not_called()

    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_barcode_already_in_storage_stocks_existing_product(self, MockStorage, MockScraper):
        """A queued barcode that already maps to a product is stocked, not re-created."""
        from main import _discover_products
        from argparse import Namespace

        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = [{"barcode": "6410405082657"}]
        storage_instance.get_barcode_queue.return_value = [
            {"id": 42, "barcode": "6410405082657", "source": "scanner"},
        ]
        storage_instance.get_product_by_barcode.return_value = {"id": 5, "name": "Maito"}
        # Storage rejects a second product's barcode with 409.
        storage_instance.add_barcode.side_effect = StorageAPIError("409 already exists")
        MockScraper.return_value.search.return_value = iter([
            Product(name="Pirkka kevytmaito 1l", ean="6410405082657"),
        ])

        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 0
        assert discovered_ids == [5]
        storage_instance.create_product.assert_not_called()
        storage_instance.add_stock.assert_called_once_with(5, amount=1.0)
        storage_instance.update_barcode_queue_item.assert_called_once_with(
            42, status="done", result_product_id=5,
        )

    @patch("scraper.lookup.skaupat_lookup")
    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_not_found_on_kruoka_or_skaupat_skips(self, MockStorage, MockScraper, mock_sk):
        from main import _discover_products
        from argparse import Namespace

        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = []
        storage_instance.get_barcode_queue.return_value = [
            {"id": 42, "barcode": "0000000000000", "source": "scanner"},
        ]

        scraper_instance = MockScraper.return_value
        scraper_instance.search.return_value = iter([])
        mock_sk.return_value = None

        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 0
        assert discovered_ids == []
        storage_instance.create_product.assert_not_called()
        storage_instance.update_barcode_queue_item.assert_called_once_with(
            42, status="error",
            error_message="Product not found for EAN 0000000000000",
        )
        mock_sk.assert_called_once_with("0000000000000")

    @patch("scraper.lookup.skaupat_lookup")
    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_skaupat_fallback_creates_product(self, MockStorage, MockScraper, mock_sk):
        """When K-Ruoka has no match, S-kaupat result is used."""
        from scraper.skaupat_client import SKaupatProduct
        from main import _discover_products
        from argparse import Namespace

        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = []
        storage_instance.get_barcode_queue.return_value = [
            {"id": 77, "barcode": "6414893095588", "source": "scanner"},
        ]
        storage_instance.get_product_by_barcode.side_effect = [
            None,  # sync_product check
            None,  # create_in_storage check
        ]
        storage_instance.create_product.return_value = 88

        scraper_instance = MockScraper.return_value
        scraper_instance.search.return_value = iter([])  # K-Ruoka empty.

        mock_sk.return_value = SKaupatProduct(
            name="Kotimaista luomukananmunat M6",
            ean="6414893095588",
            description="Luomumunia 6 kpl.",
            brand="Kotimaista",
            image_url="https://cdn.s-cloud.fi/v1/w720h720@_q75/product/ean/6414893095588_kuva1.webp",
        )

        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 0
        assert discovered_ids == [88]
        mock_sk.assert_called_once_with("6414893095588")
        storage_instance.create_product.assert_called_once()
        call_args = storage_instance.create_product.call_args
        assert call_args[0][0] == "Kotimaista luomukananmunat M6"
        storage_instance.add_stock.assert_called_once_with(88, amount=1.0)
        storage_instance.update_barcode_queue_item.assert_called_once_with(
            77, status="done", result_product_id=88,
        )

    @patch("main.KRuokaScraper")
    @patch("main.StorageClient")
    def test_queue_fetch_error_returns_1(self, MockStorage, MockScraper):
        from scraper.storage_client import StorageAPIError
        from main import _discover_products
        from argparse import Namespace

        MockStorage.return_value.get_all_barcodes.return_value = []
        MockStorage.return_value.get_barcode_queue.side_effect = StorageAPIError("fail")

        args = Namespace(
            storage_url="https://storage.example.com",
            store="N110",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
        )
        rc, discovered_ids = _discover_products(args)
        assert rc == 1
        assert discovered_ids == []


# ---------------------------------------------------------------------------
# _parse_store_ids
# ---------------------------------------------------------------------------

class TestParseStoreIds:
    def test_single_store(self):
        assert _parse_store_ids("N110") == ["N110"]

    def test_multiple_stores(self):
        assert _parse_store_ids("N110,N137") == ["N110", "N137"]

    def test_strips_whitespace(self):
        assert _parse_store_ids(" N110 , N137 ") == ["N110", "N137"]

    def test_empty_string(self):
        assert _parse_store_ids("") == []

    def test_trailing_comma(self):
        assert _parse_store_ids("N110,") == ["N110"]

    def test_only_commas(self):
        assert _parse_store_ids(",,,") == []

    def test_upper_cases_store_ids(self):
        assert _parse_store_ids(" k532,n110 ") == ["K532", "N110"]


# ---------------------------------------------------------------------------
# Multi-store fallback – _run_scraper
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Multi-store fallback – _discover_products
# ---------------------------------------------------------------------------

class TestMultiStoreDiscoverFallback:
    """Test that discover tries multiple stores for each barcode."""

    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_discover_tries_second_store(
        self, MockScraper, MockStorage, mock_skaupat,
    ):
        from main import _discover_products

        # Set up barcode queue to return one pending barcode.
        storage_instance = MockStorage.return_value
        storage_instance.get_all_barcodes.return_value = []
        storage_instance.get_barcode_queue.return_value = [
            {"id": 10, "barcode": "123", "source": "scanner"},
        ]
        storage_instance.get_product_by_barcode.return_value = {"id": 1}

        # First scraper (store N110) raises; second scraper (N137) succeeds.
        scrapers = []
        call_idx = {"n": 0}

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                s.search.side_effect = RuntimeError("store N110 down")
            else:
                s.search.return_value = iter([
                    Product(name="Milk", ean="123"),
                ])
            scrapers.append(s)
            return s

        MockScraper.side_effect = make_scraper

        args = Namespace(
            discover=True, query=None, browse=False,
            sort=False, date=False, group=False, optimize=False,
            delete_all=False, update=False,
            storage_url="https://storage.example.com",
            store="N110,N137",
            location_id=2,
            quantity_unit_id=2,
            upload_images=False,
            skip_existing=False,
        )
        rc, discovered_ids = _discover_products(args)
        # Two scrapers created for the two stores.
        assert MockScraper.call_count == 2
        # The product was found via the second store and synced.
        assert rc == 0
        assert discovered_ids == [1]


# ---------------------------------------------------------------------------
# Multi-store fallback – _update_products
# ---------------------------------------------------------------------------

class TestMultiStoreUpdateFallback:
    """Test that update tries multiple stores for each barcode."""

    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_update_tries_second_store(
        self, MockScraper, MockStorage, mock_skaupat,
    ):
        from main import _update_products

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Unknown product (123)"},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "123"},
        ]

        # First scraper (store N110) raises; second (N137) succeeds.
        call_idx = {"n": 0}

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                s.search.side_effect = RuntimeError("store N110 down")
            else:
                s.search.return_value = iter([
                    Product(name="New Milk", ean="123"),
                ])
            return s

        MockScraper.side_effect = make_scraper

        args = Namespace(
            store="N110,N137",
            storage_url="https://storage.example.com",
            upload_images=False,
        )
        rc = _update_products(args)
        assert MockScraper.call_count == 2
        assert rc == 0
        storage_instance.update_product.assert_called_once()


class TestUpdateSearXNGConfidence:
    """Fallback names (SearXNG, S-kaupat) may fill placeholder names but
    must never overwrite an existing real product name."""

    def _args(self):
        return Namespace(
            store="K532",
            storage_url="https://storage.example.com",
            upload_images=False,
            searxng_url="http://searxng:8080",
        )

    def _no_hit_scraper(self, MockScraper):
        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            s.search.return_value = iter([])
            return s
        MockScraper.side_effect = make_scraper

    @patch("scraper.lookup.searxng_lookup")
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_searxng_does_not_overwrite_real_name(
        self, MockScraper, MockStorage, mock_skaupat, mock_searxng,
    ):
        from main import _update_products
        from scraper.searxng_client import SearXNGProduct

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Aranciata Rossa Sparkling Water"},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "8002270626883"},
        ]
        self._no_hit_scraper(MockScraper)
        mock_searxng.return_value = SearXNGProduct(
            name="Junk Title From The Web", ean="8002270626883",
        )

        rc = _update_products(self._args())
        assert rc == 0
        # No name overwrite → no update at all (no price configured either).
        for call in storage_instance.update_product.call_args_list:
            assert "name" not in call.kwargs

    @patch("scraper.lookup.searxng_lookup")
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_searxng_fills_placeholder_name(
        self, MockScraper, MockStorage, mock_skaupat, mock_searxng,
    ):
        from main import _update_products
        from scraper.searxng_client import SearXNGProduct

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Unknown product (8002270626883)"},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "8002270626883"},
        ]
        self._no_hit_scraper(MockScraper)
        mock_searxng.return_value = SearXNGProduct(
            name="San Pellegrino Aranciata Rossa 330ml", ean="8002270626883",
        )

        rc = _update_products(self._args())
        assert rc == 0
        storage_instance.update_product.assert_called_once()
        _, kwargs = storage_instance.update_product.call_args
        assert kwargs["name"] == "San Pellegrino Aranciata Rossa 330ml"

    @patch("scraper.lookup.searxng_lookup")
    @patch("scraper.lookup.skaupat_lookup")
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_skaupat_does_not_overwrite_real_name(
        self, MockScraper, MockStorage, mock_skaupat, mock_searxng,
    ):
        """A real store hit (S-kaupat) does not replace a real name either."""
        from main import _update_products
        from scraper.skaupat_client import SKaupatProduct

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Old stale name"},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "123"},
        ]
        self._no_hit_scraper(MockScraper)
        mock_skaupat.return_value = SKaupatProduct(
            name="Fresh S-kaupat name", ean="123",
        )

        rc = _update_products(self._args())
        assert rc == 0
        mock_searxng.assert_not_called()
        for call in storage_instance.update_product.call_args_list:
            assert "name" not in call.kwargs


class TestUpdateRenamesOnlyPlaceholders:
    """Update never undoes a rename made in Storage, by hand or by the
    optimizer: only placeholder names are replaced."""

    def _update(self, MockScraper, MockStorage, current_name):
        from main import _update_products

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": current_name},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "123"},
        ]

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            s.search.return_value = iter(
                [Product(name="Sprite Zero 6x0,33l", ean="123")]
            )
            s.check_store_availability.return_value = []
            return s

        MockScraper.side_effect = make_scraper
        rc = _update_products(Namespace(
            store="K532",
            storage_url="https://storage.example.com",
            upload_images=False,
        ))
        assert rc == 0
        return storage_instance

    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_real_name_is_kept(self, MockScraper, MockStorage, mock_skaupat):
        storage = self._update(MockScraper, MockStorage, "Sprite Zero 0,33l")
        for call in storage.update_product.call_args_list:
            assert "name" not in call.kwargs

    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_placeholder_name_is_replaced(self, MockScraper, MockStorage, mock_skaupat):
        storage = self._update(MockScraper, MockStorage, "Unknown product (123)")
        storage.update_product.assert_called_once()
        _, kwargs = storage.update_product.call_args
        assert kwargs["name"] == "Sprite Zero 6x0,33l"


class TestUpdateTrafficReduction:
    """Availability sweeps use GraphQL; kr-api is reserved for prices and
    gated by a per-run budget with staleness rotation."""

    def _args(self):
        return Namespace(
            store="K532,N141",
            storage_url="https://storage.example.com",
            upload_images=False,
        )

    @patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs:8191"})
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_availability_swept_via_graphql_not_krapi(
        self, MockScraper, MockStorage, mock_skaupat, tmp_path, monkeypatch,
    ):
        from main import _update_products

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Maito", "unit_price": None},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "123"},
        ]

        graphql_scrapers, krapi_scrapers = [], []

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            s.search.return_value = iter([Product(name="Maito", ean="123")])
            s.check_store_availability.return_value = []
            (graphql_scrapers if kwargs.get("use_graphql", True)
             else krapi_scrapers).append(s)
            return s

        MockScraper.side_effect = make_scraper

        rc = _update_products(self._args())
        assert rc == 0
        assert any(s.check_store_availability.called for s in graphql_scrapers)
        assert not any(s.check_store_availability.called for s in krapi_scrapers)

    @patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs:8191"})
    @patch("main._PRICE_BUDGET", 1)
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_price_budget_caps_krapi_lookups(
        self, MockScraper, MockStorage, mock_skaupat, tmp_path, monkeypatch,
    ):
        from main import _update_products

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Maito", "unit_price": None},
            {"id": 2, "name": "Leipä", "unit_price": None},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "111"},
            {"product_id": 2, "barcode": "222"},
        ]

        krapi_scrapers = []

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            # Only kr-api scrapers carry prices (like the real backends).
            price = None if kwargs.get("use_graphql", True) else 2.0
            s.search.side_effect = lambda q, max_products=None, _p=price: iter(
                [Product(name="X", ean=q, price=_p)]
            )
            s.check_store_availability.return_value = []
            if not kwargs.get("use_graphql", True):
                krapi_scrapers.append(s)
            return s

        MockScraper.side_effect = make_scraper

        rc = _update_products(self._args())
        assert rc == 0
        # Budget=1: exactly one product got a kr-api price lookup.
        priced_eans = {
            call.args[0]
            for s in krapi_scrapers for call in s.search.call_args_list
        }
        assert len(priced_eans) == 1
        # State file records the refreshed product for rotation.
        import json as _json
        state = _json.loads((tmp_path / "price_refresh.json").read_text())
        assert len(state) >= 1

    @patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs:8191"})
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_fresh_products_skip_price_lookup(
        self, MockScraper, MockStorage, mock_skaupat, tmp_path, monkeypatch,
    ):
        import json as _json
        import time as _time
        from main import _update_products

        # Product 1 was price-refreshed moments ago -> within TTL, skip.
        (tmp_path / "price_refresh.json").write_text(
            _json.dumps({"1": _time.time()})
        )
        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Maito", "unit_price": None},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "111"},
        ]

        krapi_scrapers = []

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            s.search.return_value = iter([Product(name="Maito", ean="111")])
            s.check_store_availability.return_value = []
            if not kwargs.get("use_graphql", True):
                krapi_scrapers.append(s)
            return s

        MockScraper.side_effect = make_scraper

        rc = _update_products(self._args())
        assert rc == 0
        assert not any(s.search.called for s in krapi_scrapers)


def _krapi_response(status: int, payload: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(
            f"{status} Client Error", response=resp
        )
    else:
        resp.raise_for_status.return_value = None
        resp.json.return_value = payload
    return resp


class TestPriceRotation:
    """The price budget goes to products kr-api can price, and a product
    counts as refreshed only once kr-api has answered for it."""

    def _args(self):
        return Namespace(
            store="K532",
            storage_url="https://storage.example.com",
            upload_images=False,
        )

    def _graphql_scraper(self, **kwargs):
        s = MagicMock()
        s.store_id = kwargs.get("store_id", "")
        s.search.side_effect = lambda q, max_products=None: iter(
            [Product(name="X", ean=q)]
        )
        s.check_store_availability.return_value = []
        return s

    def _krapi_scraper(self, session):
        """A real kr-api scraper on a fake session, so failures take the
        real path through _request_json."""
        return RealScraper(
            store_id="K532", session=session, request_delay=0, use_graphql=False
        )

    def _products(self, storage_instance, ids=(1,)):
        storage_instance.get_all_products.return_value = [
            {"id": i, "name": f"Product {i}", "unit_price": None} for i in ids
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": i, "barcode": str(i) * 3} for i in ids
        ]

    @patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs:8191"})
    @patch("main._PRICE_BUDGET", 3)
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_products_without_barcodes_take_no_budget(
        self, MockScraper, MockStorage, mock_skaupat, tmp_path, monkeypatch,
    ):
        from main import _update_products

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = (
            [{"id": i, "name": f"Concept {i}", "unit_price": None} for i in (1, 2, 3)]
            + [{"id": i, "name": f"Real {i}", "unit_price": None} for i in (4, 5)]
        )
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 4, "barcode": "444"},
            {"product_id": 5, "barcode": "555"},
        ]

        priced: list[str] = []

        def make_scraper(**kwargs):
            s = self._graphql_scraper(**kwargs)
            if not kwargs.get("use_graphql", True):
                def search(q, max_products=None):
                    priced.append(q)
                    return iter([Product(name="X", ean=q, price=2.0)])
                s.search.side_effect = search
            return s

        MockScraper.side_effect = make_scraper

        assert _update_products(self._args()) == 0
        assert sorted(priced) == ["444", "555"]

    @pytest.mark.parametrize("failure", ["429", "403", "breaker open"])
    @patch("main._make_price_scrapers")
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_failed_lookup_leaves_product_unstamped(
        self, MockScraper, MockStorage, mock_skaupat, mock_price_scrapers,
        failure, tmp_path, monkeypatch,
    ):
        import scraper.scraper as scraper_mod
        from main import _load_price_state, _update_products

        monkeypatch.delenv("FLARESOLVERR_URL", raising=False)
        monkeypatch.setattr("scraper.scraper.time.sleep", lambda s: None)
        self._products(MockStorage.return_value)
        MockScraper.side_effect = self._graphql_scraper

        session = MagicMock(spec=requests.Session)
        session.headers = {}
        if failure == "breaker open":
            for _ in range(3):
                scraper_mod._krapi_circuit.record_failure()
        else:
            session.post.return_value = _krapi_response(int(failure))
        mock_price_scrapers.return_value = [self._krapi_scraper(session)]

        assert _update_products(self._args()) == 0
        assert _load_price_state() == {}

    @patch("main._make_price_scrapers")
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_definite_no_price_is_stamped(
        self, MockScraper, MockStorage, mock_skaupat, mock_price_scrapers,
        tmp_path, monkeypatch,
    ):
        from main import _load_price_state, _update_products

        self._products(MockStorage.return_value)
        MockScraper.side_effect = self._graphql_scraper

        session = MagicMock(spec=requests.Session)
        session.headers = {}
        session.post.return_value = _krapi_response(200, {"result": []})
        mock_price_scrapers.return_value = [self._krapi_scraper(session)]

        assert _update_products(self._args()) == 0
        assert list(_load_price_state()) == ["1"]

    @patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs:8191"})
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_state_is_saved_after_each_stamped_product(
        self, MockScraper, MockStorage, mock_skaupat, tmp_path, monkeypatch,
    ):
        from main import _load_price_state, _update_products

        storage_instance = MockStorage.return_value
        self._products(storage_instance, ids=(1, 2))
        # The run dies while writing the second product.
        storage_instance.update_product.side_effect = [None, RuntimeError("killed")]

        def make_scraper(**kwargs):
            s = self._graphql_scraper(**kwargs)
            if not kwargs.get("use_graphql", True):
                s.search.side_effect = lambda q, max_products=None: iter(
                    [Product(name="X", ean=q, price=2.0)]
                )
            return s

        MockScraper.side_effect = make_scraper

        with pytest.raises(RuntimeError):
            _update_products(self._args())
        assert list(_load_price_state()) == ["1"]


class TestUpdatePrices:
    """Prices are fetched via the kr-api backend and written as unit_price."""

    @patch.dict("os.environ", {"FLARESOLVERR_URL": "http://flaresolverr:8191"})
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_update_writes_unit_price_from_krapi(
        self, MockScraper, MockStorage, mock_skaupat,
    ):
        from main import _update_products

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Pirkka kevytmaito", "unit_price": None},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "123"},
        ]

        # Build order in _update_products: name scraper (GraphQL, no price)
        # first, then the kr-api price scraper (use_graphql=False) which carries
        # the mobilescan price.
        scrapers_built: list[dict] = []

        def make_scraper(**kwargs):
            scrapers_built.append(kwargs)
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            if kwargs.get("use_graphql", True):
                s.search.return_value = iter([Product(name="Pirkka kevytmaito", ean="123")])
            else:
                s.search.return_value = iter([
                    Product(name="Pirkka kevytmaito", ean="123", price=1.35),
                ])
            return s

        MockScraper.side_effect = make_scraper

        args = Namespace(
            store="K532",
            storage_url="https://storage.example.com",
            upload_images=False,
        )
        rc = _update_products(args)

        assert rc == 0
        # A price scraper (use_graphql=False) was created.
        assert any(k.get("use_graphql") is False for k in scrapers_built)
        storage_instance.update_product.assert_called_once()
        _, kwargs = storage_instance.update_product.call_args
        assert kwargs["unit_price"] == 1.35
        assert kwargs["unit_price_currency"] == "EUR"

    @patch.dict("os.environ", {}, clear=False)
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_no_cf_bypass_skips_price_scrapers(
        self, MockScraper, MockStorage, mock_skaupat,
    ):
        import os
        from main import _update_products

        # Ensure no CF bypass is configured.
        os.environ.pop("FLARESOLVERR_URL", None)

        storage_instance = MockStorage.return_value
        storage_instance.get_all_products.return_value = [
            {"id": 1, "name": "Unknown product (123)", "unit_price": None},
        ]
        storage_instance.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": "123"},
        ]

        def make_scraper(**kwargs):
            s = MagicMock()
            s.store_id = kwargs.get("store_id", "")
            s.search.return_value = iter([Product(name="New Milk", ean="123")])
            return s

        MockScraper.side_effect = make_scraper

        args = Namespace(
            store="K532",
            storage_url="https://storage.example.com",
            upload_images=False,
        )
        rc = _update_products(args)

        assert rc == 0
        # Only the single GraphQL name scraper is built — no price scraper.
        assert MockScraper.call_count == 1
        # Name still updated, but no price written.
        _, kwargs = storage_instance.update_product.call_args
        assert "unit_price" not in kwargs


class TestUpdatePackBarcodes:
    """A pack barcode Storage folded into the single product (pack_size N)
    must not put the pack's price on one item."""

    PACK, SINGLE = "5000112000001", "6408430000001"

    def _run(self, barcodes, single_found=True, pack_price=6.48,
             name="Coca-Cola 0,33l", upload_images=False):
        from main import _update_products

        storage = MagicMock()
        storage.get_all_products.return_value = [
            {"id": 1, "name": name, "unit_price": 1.20,
             "description": "Yksi tölkki", "picture_filename": None},
        ]
        storage.get_all_barcodes.return_value = barcodes
        searched: list[str] = []

        def make(**kw):
            s = MagicMock()
            s.store_id = kw.get("store_id")
            s.failed_requests = 0
            priced = kw.get("use_graphql", True) is False

            def search(q, max_products=10):
                searched.append(q)
                if q == self.PACK:
                    return iter([Product(name="Coca-Cola 6x0,33l", ean=q,
                                         description="Kuusi tölkkiä",
                                         image_url="https://img/pack.jpg",
                                         price=pack_price if priced else None)])
                if q == self.SINGLE and single_found:
                    return iter([Product(name="Coca-Cola 0,33l", ean=q,
                                         image_url="https://img/can.jpg",
                                         price=1.29 if priced else None)])
                return iter([])
            s.search.side_effect = search
            s.check_store_availability.return_value = []
            return s

        with patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs"}), \
             patch("scraper.lookup.skaupat_lookup", return_value=None), \
             patch("main.StorageClient", return_value=storage), \
             patch("main.KRuokaScraper", side_effect=make), \
             patch("main._collect_availability", return_value=[]) as collect, \
             patch("main._save_price_state"), \
             patch("main._load_price_state", return_value={}), \
             patch("main.upload_image") as upload:
            rc = _update_products(Namespace(
                store="K532", storage_url="x", upload_images=upload_images))
        assert rc == 0
        self.upload = upload
        return storage, collect

    def test_single_barcode_preferred_over_pack(self):
        storage, collect = self._run([
            {"product_id": 1, "barcode": self.PACK, "pack_size": 6},
            {"product_id": 1, "barcode": self.SINGLE, "pack_size": 1},
        ])
        _, kwargs = storage.update_product.call_args
        assert kwargs["unit_price"] == 1.29
        assert collect.call_args.args[0] == self.SINGLE

    def test_pack_price_divided_when_only_pack_found(self):
        storage, collect = self._run([
            {"product_id": 1, "barcode": self.PACK, "pack_size": 6},
            {"product_id": 1, "barcode": self.SINGLE, "pack_size": None},
        ], single_found=False)
        _, kwargs = storage.update_product.call_args
        assert kwargs["unit_price"] == pytest.approx(1.08)
        assert "description" not in kwargs

    def test_pack_name_and_picture_not_copied_when_only_pack_found(self):
        storage, _ = self._run([
            {"product_id": 1, "barcode": self.PACK, "pack_size": 6},
            {"product_id": 1, "barcode": self.SINGLE, "pack_size": 1},
        ], single_found=False, name=f"Unknown product ({self.SINGLE})",
            upload_images=True)
        _, kwargs = storage.update_product.call_args
        assert "name" not in kwargs
        assert kwargs["unit_price"] == pytest.approx(1.08)
        self.upload.assert_not_called()

    def test_single_name_and_picture_copied_when_single_found(self):
        storage, _ = self._run([
            {"product_id": 1, "barcode": self.SINGLE, "pack_size": 1},
        ], name=f"Unknown product ({self.SINGLE})", upload_images=True)
        _, kwargs = storage.update_product.call_args
        assert kwargs["name"] == "Coca-Cola 0,33l"
        self.upload.assert_called_once()

    def test_pack_availability_prices_are_per_item(self):
        from main import _update_products

        storage = MagicMock()
        storage.get_all_products.return_value = [{"id": 1, "name": "x"}]
        storage.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": self.PACK, "pack_size": 6},
        ]
        entries = [{"store_id": "K532", "available": True, "price": 6.0}]
        with patch("main.StorageClient", return_value=storage), \
             patch("main.KRuokaScraper"), \
             patch("main.resolve_ean", return_value=None), \
             patch("main._collect_availability", return_value=entries), \
             patch("main.write_availability") as write:
            _update_products(Namespace(
                store="K532", storage_url="x", upload_images=False))
        assert write.call_args.args[2][0]["price"] == 1.0

    def test_pack_price_division_is_rounded(self):
        # 5.94 / 6 is 0.9900000000000001 in binary floating point; the
        # stored per-item price must be exactly 0.99.
        storage, collect = self._run(
            [{"product_id": 1, "barcode": self.PACK, "pack_size": 6}],
            single_found=False,
            pack_price=5.94,
        )
        _, kwargs = storage.update_product.call_args
        assert kwargs["unit_price"] == 0.99

    def test_availability_price_division_is_rounded(self):
        # 7.47 / 3 is 2.4899999999999998 in binary floating point; the
        # availability entry must carry exactly 2.49.
        from main import _update_products

        storage = MagicMock()
        storage.get_all_products.return_value = [{"id": 1, "name": "x"}]
        storage.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": self.PACK, "pack_size": 3},
        ]
        entries = [{"store_id": "K532", "available": True, "price": 7.47}]
        with patch("main.StorageClient", return_value=storage), \
             patch("main.KRuokaScraper"), \
             patch("main.resolve_ean", return_value=None), \
             patch("main._collect_availability", return_value=entries), \
             patch("main.write_availability") as write:
            _update_products(Namespace(
                store="K532", storage_url="x", upload_images=False))
        assert write.call_args.args[2][0]["price"] == 2.49


class TestAvailabilitySweep:
    def test_writes_merged_entries(self):
        from unittest.mock import MagicMock
        from scraper.scraper import StoreAvailability

        storage = MagicMock()
        s1 = MagicMock()
        s1.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=True, price=2.35),
        ]
        s2 = MagicMock()
        s2.check_store_availability.return_value = [
            StoreAvailability(store_id="K532", available=False),
        ]
        write_availability(storage, 42, _collect_availability("6410405082657", [s1, s2]))
        storage.set_product_availability.assert_called_once_with(42, [
            {"store_id": "N110", "available": True,
             "price": 2.35, "price_currency": "EUR"},
            {"store_id": "K532", "available": False},
        ])

    def test_first_scraper_wins_duplicate_stores(self):
        from unittest.mock import MagicMock
        from scraper.scraper import StoreAvailability

        storage = MagicMock()
        s1 = MagicMock()
        s1.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=True, price=2.0),
        ]
        s2 = MagicMock()
        s2.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=False),
        ]
        write_availability(storage, 1, _collect_availability("123", [s1, s2]))
        entries = storage.set_product_availability.call_args[0][1]
        assert entries == [{"store_id": "N110", "available": True,
                            "price": 2.0, "price_currency": "EUR"}]

    def test_no_entries_no_write(self):
        from unittest.mock import MagicMock
        storage = MagicMock()
        scraper = MagicMock()
        scraper.check_store_availability.return_value = []
        write_availability(storage, 1, _collect_availability("123", [scraper]))
        storage.set_product_availability.assert_not_called()

    def test_empty_ean_or_scrapers_noop(self):
        from unittest.mock import MagicMock
        storage = MagicMock()
        write_availability(storage, 1, _collect_availability("", [MagicMock()]))
        write_availability(storage, 1, _collect_availability("123", []))
        storage.set_product_availability.assert_not_called()

    def test_returns_true_only_when_storage_is_unreachable(self):
        from unittest.mock import MagicMock
        from scraper.scraper import StoreAvailability
        from scraper.storage_client import StorageAPIError, write_availability

        scraper = MagicMock()
        scraper.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=True),
        ]
        entries = _collect_availability("123", [scraper])

        storage = MagicMock()
        storage.set_product_availability.side_effect = StorageAPIError("x")
        assert write_availability(storage, 1, entries) is True

        storage = MagicMock()
        storage.set_product_availability.side_effect = StorageAPIError("503", status=503)
        assert write_availability(storage, 1, entries) is True

        storage = MagicMock()
        storage.set_product_availability.side_effect = StorageAPIError("404", status=404)
        assert write_availability(storage, 1, entries) is False

        storage = MagicMock()
        assert write_availability(storage, 1, entries) is False

        storage = MagicMock()
        assert write_availability(storage, 1, []) is False

    def test_scraper_exception_skipped_storage_error_swallowed(self):
        from unittest.mock import MagicMock
        from scraper.scraper import StoreAvailability
        from scraper.storage_client import StorageAPIError

        storage = MagicMock()
        storage.set_product_availability.side_effect = StorageAPIError("down")
        bad = MagicMock()
        bad.check_store_availability.side_effect = RuntimeError("cf wall")
        good = MagicMock()
        good.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=True),
        ]
        # Must not raise despite both failure modes.
        write_availability(storage, 1, _collect_availability("123", [bad, good]))
        storage.set_product_availability.assert_called_once()


class TestRegisterStores:
    def test_friendly_name_from_first_resolving_scraper(self):
        from unittest.mock import MagicMock

        storage = MagicMock()
        s1 = MagicMock()
        s1.fetch_store_name.return_value = None
        s2 = MagicMock()
        s2.fetch_store_name.return_value = "K-Citymarket Kupittaa"
        _register_stores(storage, ["N110"], [s1, s2])
        storage.upsert_store.assert_called_once_with("N110", "K-Citymarket Kupittaa")

    def test_unresolved_name_is_not_written(self):
        """A failed name lookup must not overwrite the name Storage has."""
        storage = MagicMock()
        s = MagicMock()
        s.fetch_store_name.return_value = None
        _register_stores(storage, ["N110"], [s])
        _register_stores(storage, ["N110"], [])
        storage.upsert_store.assert_not_called()

    def test_registered_once_per_process(self):
        storage = MagicMock()
        s = MagicMock()
        s.fetch_store_name.return_value = "K-Citymarket Kupittaa"
        _register_stores(storage, ["N110"], [s])
        _register_stores(storage, ["N110"], [s])
        storage.upsert_store.assert_called_once_with("N110", "K-Citymarket Kupittaa")
        s.fetch_store_name.assert_called_once_with("N110")

    def test_failed_lookup_is_retried_on_the_next_operation(self):
        storage = MagicMock()
        s = MagicMock()
        s.fetch_store_name.side_effect = [None, "K-Citymarket Kupittaa"]
        _register_stores(storage, ["N110"], [s])
        storage.upsert_store.assert_not_called()
        _register_stores(storage, ["N110"], [s])
        storage.upsert_store.assert_called_once_with("N110", "K-Citymarket Kupittaa")

    def test_errors_never_raise(self):
        from unittest.mock import MagicMock
        from scraper.storage_client import StorageAPIError

        storage = MagicMock()
        storage.upsert_store.side_effect = StorageAPIError("down")
        bad = MagicMock()
        bad.fetch_store_name.side_effect = RuntimeError("cf")
        good = MagicMock()
        good.fetch_store_name.return_value = "K-Citymarket Kupittaa"
        _register_stores(storage, ["N110", "K532"], [bad, good])  # must not raise
        assert storage.upsert_store.call_count == 2


class TestScanWhileKrApiFails:
    """kr-api refusing every request during one barcode scan: the store keeps
    the name Storage has and the scan still succeeds, without a price."""

    @patch("main._make_price_scrapers")
    @patch("scraper.lookup.skaupat_lookup", return_value=None)
    @patch("main.StorageClient")
    @patch("main.KRuokaScraper")
    def test_scan_succeeds_and_store_name_is_untouched(
        self, MockScraper, MockStorage, mock_skaupat, mock_price_scrapers,
        monkeypatch,
    ):
        from main import _discover_single_barcode

        monkeypatch.delenv("FLARESOLVERR_URL", raising=False)
        monkeypatch.setattr("scraper.scraper.time.sleep", lambda s: None)
        ean = "6410405082657"
        graphql = MockScraper.return_value
        graphql.search.return_value = iter(
            [Product(name="Pirkka kevytmaito 1l", ean=ean)]
        )
        graphql.check_store_availability.return_value = []

        session = MagicMock(spec=requests.Session)
        session.headers = {}
        session.get.return_value = _krapi_response(403)
        session.post.return_value = _krapi_response(403)
        mock_price_scrapers.return_value = [RealScraper(
            store_id="N110", session=session, request_delay=0, use_graphql=False,
        )]

        storage = MockStorage.return_value
        storage.get_product_by_barcode.side_effect = [
            None,  # already-known check
            None,  # sync_product check
            None,  # create_in_storage check
        ]
        storage.create_product.return_value = 99

        result = _discover_single_barcode(Namespace(
            storage_url="https://storage.example.com", store="N110",
            location_id=None, quantity_unit_id=None,
            upload_images=False,
        ), ean)

        assert result["success"] is True
        assert result["product_id"] == 99
        storage.upsert_store.assert_not_called()


# ---------------------------------------------------------------------------
# _price_from_entries
# ---------------------------------------------------------------------------

class TestLookupPrice:
    class _Scraper:
        store_id = "K532"

        def search(self, query, max_products=None):
            # The parser strips padding zeros from the EANs K-Ruoka returns.
            yield Product(name="Pirkka purukumi", ean="90493508", price=1.99)

    def test_padded_ean_finds_the_price(self):
        from main import _lookup_price

        assert _lookup_price([self._Scraper()], "0000090493508") == 1.99

    def test_other_ean_finds_no_price(self):
        from main import _lookup_price

        assert _lookup_price([self._Scraper()], "6410405082657") is None


class TestPriceFromEntries:
    def test_first_available_priced_entry_wins(self):
        from main import _price_from_entries

        entries = [
            {"store_id": "N110", "available": False},
            {"store_id": "K532", "available": True,
             "price": 1.5, "price_currency": "EUR"},
            {"store_id": "N137", "available": True,
             "price": 9.9, "price_currency": "EUR"},
        ]
        assert _price_from_entries(entries) == 1.5

    def test_unavailable_priced_entry_is_skipped(self):
        from main import _price_from_entries

        entries = [
            {"store_id": "N110", "available": False,
             "price": 3.0, "price_currency": "EUR"},
            {"store_id": "K532", "available": True,
             "price": 4.0, "price_currency": "EUR"},
        ]
        assert _price_from_entries(entries) == 4.0

    def test_no_priced_entries_returns_none(self):
        from main import _price_from_entries

        entries = [{"store_id": "N110", "available": True}]
        assert _price_from_entries(entries) is None

    def test_empty_entries_returns_none(self):
        from main import _price_from_entries

        assert _price_from_entries([]) is None


# ---------------------------------------------------------------------------
# sync_product – price derived from the availability sweep (no duplicate
# kr-api lookup for the same EAN; see CLAUDE.md finding on CF-walled traffic)
# ---------------------------------------------------------------------------

class TestSyncProductSweepPricing:
    def _storage(self):
        g = MagicMock(spec=StorageClient)
        g.get_product_by_barcode.return_value = None
        g.create_product.return_value = 123
        return g

    def test_price_from_sweep_avoids_second_lookup(self):
        from scraper.scraper import StoreAvailability

        storage = self._storage()
        avail_scraper = MagicMock()
        avail_scraper.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=True, price=3.49),
        ]
        price_scraper = MagicMock()
        product = Product(name="Maito", ean="123456")

        result = sync_product(
            product, storage,
            price_scrapers=[price_scraper],
            avail_scrapers=[avail_scraper],
        )

        assert result == 123
        storage.create_product.assert_called_once_with(
            "Maito", description="",
            unit_price=3.49, unit_price_currency="EUR",
        )
        # Price came from the availability sweep — _lookup_price's
        # per-store `.search()` must never be called for this EAN.
        price_scraper.search.assert_not_called()
        # Only one sweep of the availability endpoint total (reused for
        # both price derivation and the availability write below).
        avail_scraper.check_store_availability.assert_called_once_with("123456")
        storage.set_product_availability.assert_called_once_with(
            123, [{"store_id": "N110", "available": True,
                   "price": 3.49, "price_currency": "EUR"}],
        )

    def test_lookup_price_fallback_when_sweep_has_no_price(self):
        from scraper.scraper import StoreAvailability

        storage = self._storage()
        avail_scraper = MagicMock()
        avail_scraper.check_store_availability.return_value = [
            StoreAvailability(store_id="N110", available=False),
        ]
        price_scraper = MagicMock()
        priced = Product(name="Maito", ean="123456", price=2.10)
        price_scraper.search.return_value = iter([priced])
        product = Product(name="Maito", ean="123456")

        result = sync_product(
            product, storage,
            price_scrapers=[price_scraper],
            avail_scrapers=[avail_scraper],
        )

        assert result == 123
        price_scraper.search.assert_called_once()
        storage.create_product.assert_called_once_with(
            "Maito", description="",
            unit_price=2.10, unit_price_currency="EUR",
        )

    def test_no_avail_scrapers_still_uses_lookup_price(self):
        storage = self._storage()
        price_scraper = MagicMock()
        priced = Product(name="Maito", ean="123456", price=1.99)
        price_scraper.search.return_value = iter([priced])
        product = Product(name="Maito", ean="123456")

        sync_product(
            product, storage,
            price_scrapers=[price_scraper],
            avail_scrapers=[],
        )

        price_scraper.search.assert_called_once()
        storage.create_product.assert_called_once_with(
            "Maito", description="",
            unit_price=1.99, unit_price_currency="EUR",
        )


# ---------------------------------------------------------------------------
# _discover_single_barcode (HA-stock scan of an unknown barcode)
# ---------------------------------------------------------------------------

@patch("main._collect_availability", return_value=[])
@patch("main._register_stores")
@patch("main._make_price_scrapers", return_value=[])
@patch("main.KRuokaScraper")
@patch("main.StorageClient")
class TestDiscoverSingleBarcode:
    EAN = "6410405082657"

    def _run(self, MockStorage, MockScraper):
        from main import _discover_single_barcode
        MockScraper.return_value.search.return_value = iter([
            Product(name="Pirkka kevytmaito 1l", ean=self.EAN),
        ])
        args = Namespace(
            storage_url="https://storage.example.com", store="N110",
            location_id=2, quantity_unit_id=2,
            upload_images=False,
        )
        return _discover_single_barcode(args, self.EAN)

    def test_happy_path_creates_and_stocks(self, MockStorage, MockScraper, *_):
        storage = MockStorage.return_value
        storage.get_product_by_barcode.side_effect = [
            None,  # already-known check
            None,  # sync_product check
            None,  # create_in_storage check
        ]
        storage.create_product.return_value = 99
        result = self._run(MockStorage, MockScraper)
        assert result["success"] is True
        assert result["product_id"] == 99
        assert result["already_existed"] is False
        storage.add_barcode.assert_called_once_with(99, self.EAN)
        storage.add_stock.assert_called_once_with(99, amount=1.0)

    def test_already_known_barcode(self, MockStorage, MockScraper, *_):
        storage = MockStorage.return_value
        storage.get_product_by_barcode.return_value = {"id": 5, "name": "Maito"}
        result = self._run(MockStorage, MockScraper)
        assert result["success"] is True
        assert result["already_existed"] is True
        assert result["product_id"] == 5
        storage.create_product.assert_not_called()

    def test_create_failure_reports_error(self, MockStorage, MockScraper, *_):
        storage = MockStorage.return_value
        storage.get_product_by_barcode.return_value = None
        storage.create_product.side_effect = StorageAPIError("restarting")
        result = self._run(MockStorage, MockScraper)
        assert result["success"] is False
        assert "Pirkka kevytmaito 1l" in result["error"]
        storage.add_stock.assert_not_called()

    def test_barcode_failure_reports_error_and_removes_orphan(self, MockStorage, MockScraper, *_):
        storage = MockStorage.return_value
        storage.get_product_by_barcode.return_value = None
        storage.create_product.return_value = 99
        storage.add_barcode.side_effect = StorageAPIError("rejected")
        result = self._run(MockStorage, MockScraper)
        assert result["success"] is False
        storage.delete_product.assert_called_once_with(99)
        storage.add_stock.assert_not_called()

    def test_unresolvable_product_id_reports_error(self, MockStorage, MockScraper, *_):
        storage = MockStorage.return_value
        storage.get_product_by_barcode.side_effect = [None, None, StorageAPIError("down")]
        storage.create_product.return_value = 99
        result = self._run(MockStorage, MockScraper)
        assert result["success"] is False
        storage.add_stock.assert_not_called()


# ---------------------------------------------------------------------------
# K-Ruoka unreachable: a failed lookup, not "product not found"
# ---------------------------------------------------------------------------

class TestKRuokaUnreachable:
    EAN = "6410405082657"

    def _args(self):
        return Namespace(
            store="K532", storage_url="http://storage", upload_images=False,
            searxng_url="http://searxng:8080",
            location_id=None, quantity_unit_id=None,
        )

    def test_single_scan_fails_and_creates_nothing(self, world):
        from main import _discover_single_barcode
        from scraper.searxng_client import SearXNGProduct

        world.kruoka.down = True
        world.searxng[self.EAN] = SearXNGProduct(
            name=f"Unknown product ({self.EAN})", ean=self.EAN,
        )

        result = _discover_single_barcode(self._args(), self.EAN)

        assert result["success"] is False
        assert "Lookup failed" in result["error"]
        assert "again" in result["error"]
        assert world.storage.products == {}

    def test_queue_item_stays_pending_until_the_next_run(self, world):
        from main import _discover_products

        world.kruoka.catalogue = {"K532": {self.EAN: "Pirkka kevytmaito 1l"}}
        world.kruoka.down = True
        world.storage.enqueue(self.EAN)

        rc, _ = _discover_products(self._args())

        assert rc == 1
        assert world.storage.queue[0]["status"] == "pending"
        assert world.storage.products == {}

        world.kruoka.down = False
        rc, _ = _discover_products(self._args())

        assert rc == 0
        assert world.storage.queue[0]["status"] == "done"
        assert world.storage.stock[world.storage.barcodes[self.EAN]] == 1.0

    def test_update_skips_the_product_unstamped(self, world, monkeypatch):
        from main import _load_price_state, _update_products

        monkeypatch.setenv("FLARESOLVERR_URL", "http://fs:8191")
        world.storage.add_product("Maito", barcode=self.EAN)
        world.kruoka.down = True

        rc = _update_products(self._args())

        assert rc == 1
        assert _load_price_state() == {}
        assert world.storage.called("update_product") == []
        assert world.storage.called("set_product_availability") == []

    def test_update_stops_after_three_storage_write_failures(self, world, monkeypatch):
        """Storage down: stop the run instead of looking up every product."""
        from main import _update_products

        monkeypatch.setenv("FLARESOLVERR_URL", "http://fs:8191")
        cat = {}
        for i in range(20):
            ean = f"64104050{i:05d}"
            cat[ean] = f"Tuote {i}"
            world.storage.add_product(f"Unknown product ({ean})", barcode=ean)
        world.kruoka.catalogue = {"K532": cat}
        down = StorageAPIError("Failed to update product: Connection refused")
        for m in ("update_product", "set_product_availability", "upload_product_image",
                  "get_product_by_barcode", "upsert_store"):
            world.storage.failing[m] = down

        rc = _update_products(Namespace(store="K532", storage_url="http://storage",
                                        upload_images=True, searxng_url=""))

        assert rc == 1
        # The availability write is the first Storage call for a product, so
        # with Storage down it is the one that counts and stops the run:
        # update_product is never reached.
        assert len(world.storage.called("set_product_availability")) == 3
        assert len(world.kruoka.asked("graphql")) <= 3
        assert len(world.kruoka.asked("krapi-search")) <= 3

    def test_update_stops_when_storage_is_down_and_nothing_changed(self, world, monkeypatch):
        """A normal night: nothing to update, so only the availability write
        shows that Storage is down – it must still stop the run."""
        from main import _update_products

        monkeypatch.setenv("FLARESOLVERR_URL", "http://fs:8191")
        cat = {}
        for i in range(20):
            ean = f"64104050{i:05d}"
            cat[ean] = f"Tuote {i}"
            world.storage.add_product(f"Tuote {i}", barcode=ean)
        world.kruoka.catalogue = {"K532": cat}
        down = StorageAPIError("Failed to update product: Connection refused")
        for m in ("update_product", "set_product_availability", "upload_product_image",
                  "get_product_by_barcode", "upsert_store"):
            world.storage.failing[m] = down

        rc = _update_products(Namespace(store="K532", storage_url="http://storage",
                                        upload_images=True, searxng_url=""))

        assert rc == 1
        assert len(world.storage.called("set_product_availability")) == 3
        assert len(world.kruoka.asked("graphql")) <= 3

    def test_update_is_not_stopped_by_storage_answering_4xx(self, world, monkeypatch):
        """Storage answered (404: product deleted mid-run): every product is
        still tried."""
        from main import _update_products

        monkeypatch.setenv("FLARESOLVERR_URL", "http://fs:8191")
        cat = {}
        for i in range(6):
            ean = f"64104050{i:05d}"
            cat[ean] = f"Tuote {i}"
            world.storage.add_product(f"Unknown product ({ean})", barcode=ean)
        world.kruoka.catalogue = {"K532": cat}
        world.storage.failing["update_product"] = StorageAPIError(
            "Failed to update product: 404 Not Found", status=404,
        )

        rc = _update_products(Namespace(store="K532", storage_url="http://storage",
                                        upload_images=True, searxng_url=""))

        assert rc == 1
        assert len(world.storage.called("update_product")) == 6
        assert len(world.kruoka.asked("graphql")) == 6
        assert len(world.kruoka.asked("krapi-search")) == 6

    def test_update_continues_when_the_write_failures_are_not_in_a_row(
        self, world, monkeypatch,
    ):
        """A success resets the counter: only three *consecutive* failures stop."""
        from main import _update_products

        monkeypatch.setenv("FLARESOLVERR_URL", "http://fs:8191")
        cat = {}
        for i in range(6):
            ean = f"64104050{i:05d}"
            cat[ean] = f"Tuote {i}"
            world.storage.add_product(f"Unknown product ({ean})", barcode=ean)
        world.kruoka.catalogue = {"K532": cat}
        # Products 1, 2, 4 and 5 fail; 3 and 6 succeed.
        original = world.storage.update_product
        seen: list[int] = []

        def flaky(product_id, **fields):
            seen.append(product_id)
            if product_id in (1, 2, 4, 5):
                raise StorageAPIError("Failed to update product: Connection refused")
            original(product_id, **fields)

        monkeypatch.setattr(world.storage, "update_product", flaky)

        rc = _update_products(Namespace(store="K532", storage_url="http://storage",
                                        upload_images=True, searxng_url=""))

        assert rc == 1
        assert seen == [1, 2, 3, 4, 5, 6]


# ---------------------------------------------------------------------------
# Storage hiccups while saving a queued scan: the item stays pending
# ---------------------------------------------------------------------------

class TestStorageHiccupWhileSavingAQueuedScan:
    EAN = "6410405082657"

    def _args(self):
        return Namespace(
            store="K532", storage_url="http://storage", upload_images=False,
            searxng_url="http://searxng:8080",
            location_id=None, quantity_unit_id=None,
        )

    def test_queue_item_stays_pending_and_is_saved_next_run(self, world):
        from main import _discover_products

        world.kruoka.catalogue = {"K532": {self.EAN: "Pirkka kevytmaito 1l"}}
        world.storage.enqueue(self.EAN)
        world.storage.failing["create_product"] = StorageAPIError(
            "Failed to create product 'Pirkka kevytmaito 1l': "
            "503 Server Error: Service Unavailable",
            status=503,
        )

        rc, _ = _discover_products(self._args())

        assert rc == 1
        assert world.storage.queue[0]["status"] == "pending"

        del world.storage.failing["create_product"]
        rc, _ = _discover_products(self._args())

        assert rc == 0
        assert world.storage.queue[0]["status"] == "done"
        assert world.storage.stock[world.storage.barcodes[self.EAN]] == 1.0

    def test_connection_error_stays_pending(self, world):
        from main import _discover_products

        world.kruoka.catalogue = {"K532": {self.EAN: "Pirkka kevytmaito 1l"}}
        world.storage.enqueue(self.EAN)
        world.storage.failing["create_product"] = StorageAPIError(
            "Failed to create product 'Pirkka kevytmaito 1l': connection refused",
        )

        rc, _ = _discover_products(self._args())

        assert rc == 1
        assert world.storage.queue[0]["status"] == "pending"

    def test_rejected_by_storage_is_marked_error(self, world):
        from main import _discover_products

        world.kruoka.catalogue = {"K532": {self.EAN: "Pirkka kevytmaito 1l"}}
        world.storage.enqueue(self.EAN)
        world.storage.failing["create_product"] = StorageAPIError(
            "Failed to create product 'Pirkka kevytmaito 1l': 422 Unprocessable Entity",
            status=422,
        )

        rc, _ = _discover_products(self._args())

        assert rc == 1
        assert world.storage.queue[0]["status"] == "error"
        assert "422" in world.storage.queue[0]["error_message"]


# ---------------------------------------------------------------------------
# Update does no more than it needs to
# ---------------------------------------------------------------------------

class TestUpdateDoesLess:
    EAN = "6410405082657"

    def _update(self, world, upload_images=True):
        from main import _update_products

        world.kruoka.catalogue = {"K532": {self.EAN: "Pirkka kevytmaito 1l"}}
        return _update_products(Namespace(
            store="K532", storage_url="http://storage",
            upload_images=upload_images, searxng_url="",
        ))

    def test_product_with_a_picture_gets_no_image_download(self, world):
        world.storage.add_product("Maito", barcode=self.EAN, picture_filename="mine.jpg")

        assert self._update(world) == 0
        assert world.downloads == []
        assert world.storage.called("upload_product_image") == []

    def test_product_without_a_picture_gets_one(self, world):
        pid = world.storage.add_product("Maito", barcode=self.EAN)

        self._update(world)

        assert world.storage.products[pid]["picture_filename"] == f"{self.EAN}.jpg"

    def test_availability_reuses_the_lookup_response(self, world):
        pid = world.storage.add_product("Maito", barcode=self.EAN)

        self._update(world)

        assert world.kruoka.asked("graphql") == [("K532", self.EAN)]
        assert world.storage.availability[pid] == [{"store_id": "K532", "available": True}]

    def test_unchanged_description_is_not_written(self, world, monkeypatch):
        world.storage.add_product("Maito", barcode=self.EAN, description="Kevytmaito")
        monkeypatch.setattr(
            "scraper.scraper.KRuokaScraper._parse_graphql_result",
            staticmethod(lambda item: Product(
                name="Pirkka kevytmaito 1l", ean=item["ean"], description="Kevytmaito",
            )),
        )

        self._update(world)

        assert world.storage.called("update_product") == []

    def test_changed_description_is_written(self, world, monkeypatch):
        pid = world.storage.add_product("Maito", barcode=self.EAN, description="Vanha")
        monkeypatch.setattr(
            "scraper.scraper.KRuokaScraper._parse_graphql_result",
            staticmethod(lambda item: Product(
                name="Pirkka kevytmaito 1l", ean=item["ean"], description="Kevytmaito",
            )),
        )

        self._update(world)

        assert world.storage.called("update_product") == [((pid,), {"description": "Kevytmaito"})]


# ---------------------------------------------------------------------------
# Update: K-Ruoka is asked about every barcode before the fallbacks
# ---------------------------------------------------------------------------

class TestUpdateTriesKRuokaForEveryBarcodeFirst:
    OLD, NEW = "6400000000001", "6400000000002"

    def test_kruoka_barcode_preferred_over_skaupat_hit(self):
        from main import _update_products
        from scraper.skaupat_client import SKaupatProduct

        storage = MagicMock()
        storage.get_all_products.return_value = [
            {"id": 1, "name": "Maito 1l", "unit_price": 1.00}]
        storage.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": self.OLD, "pack_size": 1},
            {"product_id": 1, "barcode": self.NEW, "pack_size": 1},
        ]

        def make(**kw):
            s = MagicMock()
            s.store_id = kw.get("store_id")
            s.failed_requests = 0
            priced = kw.get("use_graphql", True) is False
            s.search.side_effect = lambda q, max_products=10: iter(
                [Product(name="Maito 1l", ean=self.NEW, price=1.25 if priced else None)]
                if q == self.NEW else [])
            return s

        def skaupat(ean, **kw):
            return SKaupatProduct(name="Maito 1l", ean=ean) if ean == self.OLD else None

        with patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs"}), \
             patch("scraper.lookup.skaupat_lookup", side_effect=skaupat), \
             patch("main.StorageClient", return_value=storage), \
             patch("main.KRuokaScraper", side_effect=make), \
             patch("main._collect_availability", return_value=[]) as collect, \
             patch("main._save_price_state"), \
             patch("main._load_price_state", return_value={}):
            _update_products(Namespace(store="K532", storage_url="x", upload_images=False))

        assert collect.call_args.args[0] == self.NEW
        _, kwargs = storage.update_product.call_args
        assert kwargs["unit_price"] == 1.25

    def test_pack_price_used_when_single_only_on_skaupat(self):
        """Same root cause, multipack flavour: the single can is on S-kaupat
        but K-Ruoka lists only the 6-pack. The S-kaupat hit for the single
        stops the lookup, so the pack's K-Ruoka price (6.48 / 6) is never
        written."""
        from main import _update_products
        from scraper.skaupat_client import SKaupatProduct

        PACK, SINGLE = "5000112000001", "6408430000001"

        storage = MagicMock()
        storage.get_all_products.return_value = [
            {"id": 1, "name": "Coca-Cola 0,33l", "unit_price": 1.20}]
        storage.get_all_barcodes.return_value = [
            {"product_id": 1, "barcode": PACK, "pack_size": 6},
            {"product_id": 1, "barcode": SINGLE, "pack_size": 1},
        ]

        def make(**kw):
            s = MagicMock()
            s.store_id = kw.get("store_id")
            s.failed_requests = 0
            priced = kw.get("use_graphql", True) is False
            s.search.side_effect = lambda q, max_products=10: iter(
                [Product(name="Coca-Cola 6x0,33l", ean=PACK,
                         price=6.48 if priced else None)] if q == PACK else [])
            return s

        with patch.dict("os.environ", {"FLARESOLVERR_URL": "http://fs"}), \
             patch("scraper.lookup.skaupat_lookup",
                   side_effect=lambda e, **k: SKaupatProduct(name="Coca-Cola 0,33l", ean=e)
                   if e == SINGLE else None), \
             patch("main.StorageClient", return_value=storage), \
             patch("main.KRuokaScraper", side_effect=make), \
             patch("main._collect_availability", return_value=[]), \
             patch("main._save_price_state"), \
             patch("main._load_price_state", return_value={}):
            _update_products(Namespace(store="K532", storage_url="x", upload_images=False))

        assert storage.update_product.called
        _, kwargs = storage.update_product.call_args
        assert abs(kwargs["unit_price"] - 1.08) < 1e-9
