"""The integration's setup form points at the real Storage add-on address."""

import importlib.util
import json
from pathlib import Path

INTEGRATION = Path(__file__).resolve().parent.parent / "custom_components" / "scraper"
STORAGE_URL = "http://0a9ed235-ha-storage:8099"


def _storage_url_hint(name):
    data = json.loads((INTEGRATION / name).read_text())
    return data["config"]["step"]["user"]["data_description"]["storage_url"]


def test_storage_url_example_is_the_storage_addon_address():
    for name in ("strings.json", "translations/en.json"):
        assert STORAGE_URL in _storage_url_hint(name), name


def test_strings_and_english_translation_are_identical():
    strings = json.loads((INTEGRATION / "strings.json").read_text())
    english = json.loads((INTEGRATION / "translations" / "en.json").read_text())
    assert strings == english


def test_setup_form_defaults_to_the_storage_addon_address():
    # const.py imports nothing, so it loads without Home Assistant installed.
    spec = importlib.util.spec_from_file_location("scraper_const", INTEGRATION / "const.py")
    const = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(const)
    assert const.DEFAULT_STORAGE_URL == STORAGE_URL
    flow = (INTEGRATION / "config_flow.py").read_text()
    assert "vol.Required(CONF_STORAGE_URL, default=DEFAULT_STORAGE_URL)" in flow
