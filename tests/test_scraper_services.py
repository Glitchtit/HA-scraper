"""Unit tests for the scraper integration service layer.

These tests import the integration module by file path (it lives under
custom_components/, which is not importable as a normal package from the
test root) and exercise the pure helper; test_create_in_storage.py runs the
add_product service against the fake Storage. No Home Assistant runtime or network is used.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from scraper.scraper import Product

# ---------------------------------------------------------------------------
# Bootstrap: inject a fake "scraper_integration" package so that relative
# imports inside services.py (e.g. ``from .const import DOMAIN``) resolve
# without needing the full custom_components tree on sys.path.
# ---------------------------------------------------------------------------

_CC_ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "scraper"

# Fake parent package
_PKG_NAME = "scraper_integration"
_pkg = ModuleType(_PKG_NAME)
_pkg.__path__ = [str(_CC_ROOT)]  # type: ignore[attr-defined]
_pkg.__package__ = _PKG_NAME
sys.modules[_PKG_NAME] = _pkg

# Load const.py as scraper_integration.const
_const_spec = importlib.util.spec_from_file_location(
    f"{_PKG_NAME}.const", _CC_ROOT / "const.py"
)
_const_mod = importlib.util.module_from_spec(_const_spec)
_const_mod.__package__ = _PKG_NAME
sys.modules[f"{_PKG_NAME}.const"] = _const_mod
_const_spec.loader.exec_module(_const_mod)

# Load custom_components/scraper/services.py directly by path so the test
# does not depend on Home Assistant package layout.
_SERVICES_PATH = _CC_ROOT / "services.py"
_spec = importlib.util.spec_from_file_location(
    f"{_PKG_NAME}.services",
    _SERVICES_PATH,
    submodule_search_locations=[],
)
_spec.submodule_search_locations = None  # mark as a module, not a package
services = importlib.util.module_from_spec(_spec)
sys.modules[f"{_PKG_NAME}.services"] = services
_spec.loader.exec_module(services)


class TestShapeSearchResults:
    def test_shapes_product_dataclasses(self):
        raw = [
            Product(
                name="Sprite 0,33 l",
                ean="1234567890123",
                product_id="abc",
                description="Virvoitusjuoma",
                image_url="https://img/sprite.webp",
                extra={"price": 1.5},
            )
        ]
        assert services.shape_search_results(raw) == [
            {
                "name": "Sprite 0,33 l",
                "ean": "1234567890123",
                "description": "Virvoitusjuoma",
                "image_url": "https://img/sprite.webp",
            }
        ]

    def test_shapes_plain_dicts(self):
        raw = [
            {
                "name": "Maito 1 l",
                "ean": "2000000000001",
                "description": "",
                "image_url": "",
                "extra_field": "ignored",
            }
        ]
        assert services.shape_search_results(raw) == [
            {
                "name": "Maito 1 l",
                "ean": "2000000000001",
                "description": "",
                "image_url": "",
            }
        ]

    def test_missing_optional_fields_default_to_empty_string(self):
        raw = [Product(name="Pelkkä nimi", ean="")]
        assert services.shape_search_results(raw) == [
            {"name": "Pelkkä nimi", "ean": "", "description": "", "image_url": ""}
        ]

    def test_empty_input_returns_empty_list(self):
        assert services.shape_search_results([]) == []


class TestSearchSync:
    def test_during_kruoka_outage_is_not_empty_success(self, world, monkeypatch):
        """An outage raises instead of returning [] ("product does not exist").

        ``services.py`` imports the vendored ``scraperlib`` copy, so the
        ``world`` fixture's fake session has to be patched into *that* module
        (``scraperlib.scraper``), not the add-on's ``scraper.scraper``.
        """
        importlib.import_module(f"{_PKG_NAME}.scraperlib.scraper")
        scraperlib_scraper = sys.modules[f"{_PKG_NAME}.scraperlib.scraper"]

        world.kruoka.catalogue = {"K532": {"6410405060457": "Sprite 0,33 l"}}
        world.kruoka.down = True
        monkeypatch.setattr(
            scraperlib_scraper, "_make_graphql_session", lambda: world.kruoka
        )

        with pytest.raises(services.HomeAssistantError) as err:
            services._search_sync("K532", "sprite", 50)
        assert str(err.value) == "K-Ruoka did not answer (store K532); check the store ID or try again"

    def test_unanswered_store_is_named(self, world, monkeypatch):
        """The error names the store that never answered, so a wrong store id
        is recognisable."""
        importlib.import_module(f"{_PKG_NAME}.scraperlib.scraper")
        scraperlib_scraper = sys.modules[f"{_PKG_NAME}.scraperlib.scraper"]

        world.kruoka.broken_stores = {"K9999"}
        monkeypatch.setattr(
            scraperlib_scraper, "_make_graphql_session", lambda: world.kruoka
        )

        with pytest.raises(services.HomeAssistantError) as err:
            services._search_sync("K9999", "sprite", 50)
        assert "K9999" in str(err.value)

    def test_without_hits_is_still_an_empty_list(self, world, monkeypatch):
        """K-Ruoka answers and has no match: that really is no products."""
        importlib.import_module(f"{_PKG_NAME}.scraperlib.scraper")
        scraperlib_scraper = sys.modules[f"{_PKG_NAME}.scraperlib.scraper"]

        world.kruoka.catalogue = {"K532": {"6410405060457": "Sprite 0,33 l"}}
        monkeypatch.setattr(
            scraperlib_scraper, "_make_graphql_session", lambda: world.kruoka
        )

        assert services._search_sync("K532", "kaffekanna", 50) == []
