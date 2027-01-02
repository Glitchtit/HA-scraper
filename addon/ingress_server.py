"""Interactive ingress web server for the Scraper add-on.

Serves a single-page application that lets users:

* Search for K-Ruoka products by keyword
* Run Discover and Update operations via action buttons
* View console/log output in a terminal pane with verbose toggle

API endpoints
-------------
GET  /                  Serve the HTML UI
GET  /api/config        Return current add-on configuration summary
GET  /api/task/{id}     Poll background task status/result
POST /api/search        Search products on K-Ruoka
POST /api/discover      Run discover pipeline.  Optionally accepts {"barcode": "..."} for
                        single-barcode mode.
POST /api/update        Update existing products from K-Ruoka
POST /api/add_products  Add selected products to the Storage database (an item may
                        carry parent_id / product_group_id to file it under a generic item)

All POST endpoints return ``{"task_id": "...", "status": "running"}`` immediately.
The frontend polls ``GET /api/task/{id}`` until the task completes; while it
runs, the task carries the log lines so far in ``logs``.  Update and queue
discover run one at a time (another one gets 409); searches, single scans and
adds run alongside them.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import threading
from contextlib import contextmanager
from datetime import date, datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any, Generator

_PORT = 8099
_OPTIONS_PATH = "/data/options.json"

# Returned by Discover/Update when the Storage add-on cannot be found.
_NO_STORAGE_ERROR = "Storage could not be found - set storage_hostname or storage_url"

# Ensure the app directory is importable (main.py + scraper package).
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

# Update and queue discover run one at a time.  Searches, single scans and
# adds run alongside them: the kr-api throttle, circuit breaker and
# Cloudflare solution are process-wide and locked in the library.
_op_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Background task tracking (fire-and-poll to avoid Cloudflare timeouts)
# ---------------------------------------------------------------------------

_tasks: dict[str, dict[str, Any]] = {}
_task_counter = 0
_task_lock = threading.Lock()
_MAX_TASKS = 20


def _next_task_id() -> str:
    """Return a unique task ID and prune old completed tasks."""
    global _task_counter
    with _task_lock:
        _task_counter += 1
        tid = str(_task_counter)
        # Prune oldest completed tasks beyond _MAX_TASKS.
        if len(_tasks) > _MAX_TASKS:
            done = [
                k for k, v in _tasks.items()
                if v.get("status") in ("done", "error")
            ]
            for k in done[: len(done) - _MAX_TASKS // 2]:
                _tasks.pop(k, None)
        return tid

logger = logging.getLogger(__name__)

# Logger namespaces whose records are captured for terminal output.
_CAPTURE_NAMESPACES = ("scraper", "main", "__main__")


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def _read_options() -> dict[str, Any]:
    """Read add-on options from ``/data/options.json``."""
    try:
        with open(_OPTIONS_PATH) as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _apply_env_from_options(opts: dict[str, Any]) -> None:
    """Export option values that the scraper backend reads via ``os.environ``.

    The kr-api backend's Cloudflare bypass reads ``FLARESOLVERR_URL`` from the
    environment, but add-on options are only delivered as ``/data/options.json``
    — there is no run-script that exports them.  This bridges the
    ``flaresolverr_url`` option to the env var so price lookups (kr-api only)
    actually work.  Idempotent; safe to call before every scraper operation.
    """
    flaresolverr_url = str(opts.get("flaresolverr_url", "") or "").strip()
    if flaresolverr_url:
        os.environ["FLARESOLVERR_URL"] = flaresolverr_url
    else:
        os.environ.pop("FLARESOLVERR_URL", None)


_cached_storage_url: str | None = None


def _resolve_storage_url(opts: dict[str, Any]) -> str:
    """Derive the Storage addon URL from config, auto-detecting if needed.

    Priority:
    1. Explicit ``storage_url`` (backward compat).
    2. ``storage_hostname`` → ``http://<hostname>:8099``.
    3. Auto-detect from container hostname (derive ``<hash>-ha-storage``).
    4. Supervisor API fallback.
    """
    global _cached_storage_url
    if _cached_storage_url is not None:
        return _cached_storage_url

    # 1. Explicit full URL (legacy / backward compat)
    url = opts.get("storage_url", "").strip().rstrip("/")
    if url:
        _cached_storage_url = url
        return url

    # 2. Bare hostname from config
    hostname = opts.get("storage_hostname", "").strip()
    if hostname:
        # Accept a value typed with a scheme or port (as Storage's docs show it).
        for _prefix in ("http://", "https://"):
            if hostname.startswith(_prefix):
                hostname = hostname[len(_prefix):]
                break
        hostname = hostname.rstrip("/")
        if ":" not in hostname:
            hostname = f"{hostname}:8099"
        _cached_storage_url = f"http://{hostname}"
        return _cached_storage_url

    # 3. Derive from our own container hostname
    import socket
    import subprocess

    my_hostname = os.environ.get("HOSTNAME", "")
    if not my_hostname:
        try:
            my_hostname = socket.gethostname()
        except Exception:
            pass

    if my_hostname:
        normalised = my_hostname.replace("_", "-")
        # Strip our slug suffix to get the repo hash prefix
        for suffix in ("-scraper", ):
            if normalised.endswith(suffix):
                prefix = normalised[: -len(suffix)]
                if prefix:
                    for candidate in (f"{prefix}-ha-storage", f"{prefix}_ha_storage"):
                        probe = f"http://{candidate}:8099"
                        try:
                            import requests as _req
                            r = _req.get(f"{probe}/api/health", timeout=3)
                            if r.ok:
                                logger.info("Storage URL auto-detected via hostname: %s", probe)
                                _cached_storage_url = probe
                                return probe
                        except Exception:
                            pass
                break

    # 4. Supervisor API fallback
    sup_token = os.environ.get("SUPERVISOR_TOKEN", "")
    if sup_token:
        try:
            import requests as _req
            resp = _req.get(
                "http://supervisor/addons",
                headers={"Authorization": f"Bearer {sup_token}"},
                timeout=5,
            )
            if resp.ok:
                for addon in resp.json().get("data", {}).get("addons", []):
                    slug = addon.get("slug", "")
                    if "ha_storage" in slug.lower() or "ha-storage" in slug.lower():
                        info = _req.get(
                            f"http://supervisor/addons/{slug}/info",
                            headers={"Authorization": f"Bearer {sup_token}"},
                            timeout=5,
                        )
                        if info.ok:
                            ip = info.json().get("data", {}).get("ip_address", "")
                            if ip:
                                probe = f"http://{ip}:8099"
                                logger.info("Storage URL auto-detected via Supervisor API: %s", probe)
                                _cached_storage_url = probe
                                return probe
        except Exception:
            pass

    logger.warning("Could not auto-detect Storage URL — please set storage_hostname or storage_url in config.")
    return ""


# ---------------------------------------------------------------------------
# Log-capturing helpers
# ---------------------------------------------------------------------------


class _CapturingHandler(logging.Handler):
    """Logging handler that stores the records logged by the thread that
    created it, for returning to the frontend.  Operations run side by side,
    each in its own thread; each task gets only its own lines."""

    _FORMATTER = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(self._FORMATTER)
        self.records: list[dict[str, str]] = []
        self._thread = threading.get_ident()

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self._thread:
            return
        self.records.append(
            {
                "level": record.levelname,
                "message": self.format(record),
            }
        )


_capture_count = 0
_capture_levels: list[tuple[logging.Logger, int]] = []
_capture_lock = threading.Lock()


def _configure_logging() -> None:
    """Send INFO and above to the add-on log.

    _capture_logs lowers the scraper loggers to DEBUG for the web terminal;
    the root handlers get their own INFO level so those DEBUG lines stay
    out of the add-on log.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setLevel(logging.INFO)


@contextmanager
def _capture_logs() -> Generator[list[dict[str, str]], None, None]:
    """Temporarily attach a capturing handler to scraper loggers.

    The loggers are lowered to DEBUG while any capture is active and get
    their own levels back when the last one ends.
    """
    global _capture_count
    cap = _CapturingHandler()
    targets = [logging.getLogger(ns) for ns in _CAPTURE_NAMESPACES]
    with _capture_lock:
        if _capture_count == 0:
            _capture_levels[:] = [(lgr, lgr.level) for lgr in targets]
            for lgr in targets:
                if lgr.level == logging.NOTSET or lgr.level > logging.DEBUG:
                    lgr.setLevel(logging.DEBUG)
        _capture_count += 1
        for lgr in targets:
            lgr.addHandler(cap)
    try:
        yield cap.records
    finally:
        with _capture_lock:
            for lgr in targets:
                lgr.removeHandler(cap)
            _capture_count -= 1
            if _capture_count == 0:
                for lgr, old_level in _capture_levels:
                    lgr.setLevel(old_level)


# ---------------------------------------------------------------------------
# Namespace builder
# ---------------------------------------------------------------------------


def _build_args(opts: dict[str, Any]) -> argparse.Namespace:
    """Build an ``argparse.Namespace`` from add-on options."""
    _apply_env_from_options(opts)
    return argparse.Namespace(
        store=opts.get("store_id", ""),
        storage_url=_resolve_storage_url(opts),
        upload_images=opts.get("upload_images", True),
        searxng_url=opts.get("searxng_url", ""),
    )


def _handle_config() -> dict[str, Any]:
    """Return a config summary for the settings badge area."""
    opts = _read_options()
    return {
        "configured": bool(_resolve_storage_url(opts)),
        "store_id": opts.get("store_id", ""),
    }


def _handle_search(body: dict[str, Any]) -> dict[str, Any]:
    """Search products on K-Ruoka.

    When multiple store IDs are configured (comma-separated), the scraper
    tries each store in order and returns the first store's hits.
    """
    query = str(body.get("query", "")).strip()
    if not query:
        return {"success": False, "error": "Search query is required."}

    max_products = int(body.get("max_products", 50))
    opts = _read_options()
    _apply_env_from_options(opts)

    try:
        from scraper.scraper import KRuokaScraper

        scraper = KRuokaScraper(store_id=opts.get("store_id", ""))
        products: list[dict[str, str]] = []
        for product in scraper.search(query, max_products=max_products):
            products.append(
                {
                    "name": product.name,
                    "ean": product.ean or "",
                    "description": product.description or "",
                    "image_url": getattr(product, "image_url", "") or "",
                }
            )
        if not products and scraper.failed_requests > 0:
            # K-Ruoka never answered, so "no products" is not a real result.
            stores = ", ".join(scraper.unanswered_stores or scraper.store_ids)
            return {
                "success": False,
                "error": f"K-Ruoka did not answer (store {stores}); "
                "check the store ID or try again",
            }
        return {"success": True, "products": products}
    except Exception as exc:
        logger.exception("Product search failed")
        return {"success": False, "error": str(exc)}


def _handle_discover(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the discover pipeline.

    When *body* contains a ``"barcode"`` key, only that single barcode is
    looked up (K-Ruoka / S-kaupat → Storage); ``"add_stock": false`` skips
    the usual +1 stock for a new product.  Otherwise the full barcode
    queue → K-Ruoka → Storage batch pipeline is executed.
    """
    opts = _read_options()
    if not _resolve_storage_url(opts):
        return {"success": False, "error": _NO_STORAGE_ERROR}

    single_barcode = (body or {}).get("barcode", "").strip() if body else ""

    if single_barcode:
        # --- Single-barcode mode -----------------------------------------------
        import main as _main

        args = _build_args(opts)
        with _capture_logs() as logs:
            result = _main._discover_single_barcode(
                args, single_barcode, add_stock=body.get("add_stock", True) is not False,
            )

        # AI optimize is owned by HA-Storage now; callers (e.g. stock add-on)
        # should fire POST /api/ai/optimize themselves after this returns.
        result["logs"] = logs
        return result

    # --- Batch mode (barcode queue) ----------------------------------------
    import main as _main

    args = _build_args(opts)
    with _capture_logs() as logs:
        result_code, _discovered_ids = _main._discover_products(args)
        # AI optimize is owned by HA-Storage now; the caller is responsible
        # for kicking off /api/ai/optimize against the new product ids.
    return {"success": result_code == 0, "skipped": False, "logs": logs}


def _handle_update() -> dict[str, Any]:
    """Update existing Storage products from K-Ruoka / S-kaupat."""
    opts = _read_options()
    if not _resolve_storage_url(opts):
        return {"success": False, "error": _NO_STORAGE_ERROR}

    import main as _main

    args = _build_args(opts)
    with _capture_logs() as logs:
        result_code: int = _main._update_products(args)
    return {"success": result_code == 0, "logs": logs}


def _handle_add_products(body: dict[str, Any]) -> dict[str, Any]:
    """Add selected products to the Storage database."""
    products = body.get("products")
    if not products or not isinstance(products, list):
        return {"success": False, "error": "No products provided."}

    opts = _read_options()
    _apply_env_from_options(opts)
    storage_url = _resolve_storage_url(opts)
    if not storage_url:
        return {"success": False, "error": _NO_STORAGE_ERROR}

    from scraper.storage_client import StorageClient, StorageAPIError
    from scraper.scraper import Product

    import main as _main

    storage = StorageClient(base_url=storage_url)
    upload_images = opts.get("upload_images", True)
    # Price lookups use the kr-api backend; an empty list without FlareSolverr.
    store_ids = [s.strip().upper() for s in str(opts.get("store_id", "")).split(",") if s.strip()]
    price_scrapers = _main._make_price_scrapers(store_ids)

    # Per-store availability is swept for products added here too, same as
    # the discover and update flows: through kr-api when it is available
    # (its sweep carries the price), otherwise through GraphQL.
    avail_scrapers: list = []
    if store_ids:
        avail_scrapers = list(price_scrapers) or [
            _main.KRuokaScraper(store_id=str(opts.get("store_id", "")))
        ]
        _main._register_stores(storage, store_ids, price_scrapers)

    added = 0
    added_ids: list[int] = []
    errors: list[str] = []
    with _capture_logs() as logs:
        for item in products:
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            ean = str(item.get("ean", "")).strip()
            # HA-storage files a product it finds for a generic item directly
            # under it (which also skips its auto-placement).
            placement = {
                key: item[key] for key in ("parent_id", "product_group_id")
                if isinstance(item.get(key), int) and not isinstance(item.get(key), bool)
            }
            try:
                product_id = _main.sync_product(
                    Product(
                        name=name,
                        ean=ean,
                        description=str(item.get("description", "")).strip(),
                        image_url=str(item.get("image_url", "")).strip(),
                    ),
                    storage,
                    upload_images=upload_images,
                    price_scrapers=price_scrapers,
                    avail_scrapers=avail_scrapers,
                    **placement,
                )
                if product_id is None:
                    logger.info("Skipped '%s' – barcode %s already exists.", name, ean)
                    continue
                logger.info("Added '%s' (id=%d, ean=%s).", name, product_id, ean or "–")
                added += 1
                added_ids.append(product_id)
            except StorageAPIError as exc:
                msg = f"Failed to add '{name}': {exc}"
                logger.error(msg)
                errors.append(msg)
            except Exception as exc:
                msg = f"Unexpected error adding '{name}': {exc}"
                logger.exception(msg)
                errors.append(msg)

        # AI optimize is owned by HA-Storage now; callers should POST
        # /api/ai/optimize with the returned product ids if desired.

    return {
        "success": len(errors) == 0,
        "added": added,
        "added_ids": added_ids,
        "errors": errors,
        "logs": logs,
    }


# ---------------------------------------------------------------------------
# HTML UI
# ---------------------------------------------------------------------------

_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Scraper</title>
  <style>
    /* ── Reset & base ── */
    *, *::before, *::after { box-sizing: border-box; }
    body {
      font-family: Roboto, 'Segoe UI', sans-serif;
      margin: 0; padding: 16px;
      background: #121212; color: #e0e0e0;
      min-height: 100vh;
    }

    /* ── Header ── */
    .header { display:flex; align-items:center; gap:12px; margin-bottom:20px; }
    .header h1 { font-size:1.5rem; font-weight:400; margin:0; color:#e0e0e0; }

    /* ── Cards ── */
    .card {
      background:#1e1e1e; border-radius:12px; padding:20px;
      box-shadow:0 2px 4px rgba(0,0,0,.4); margin-bottom:16px;
    }
    .card h2 { font-size:0.95rem; font-weight:500; margin:0 0 14px; color:#e0e0e0; }

    /* ── Forms ── */
    .form-row { display:flex; gap:12px; align-items:flex-end; flex-wrap:wrap; }
    .form-group { display:flex; flex-direction:column; gap:5px; }
    .form-group.grow { flex:1; min-width:200px; }
    label { font-size:0.8rem; color:#9e9e9e; font-weight:500; letter-spacing:0.02em; }
    input[type="text"], input[type="number"] {
      padding:10px 14px; border:1px solid #444; border-radius:8px;
      background:#2a2a2a; color:#e0e0e0; font-size:0.95rem;
      outline:none; transition:border-color 0.2s;
    }
    input[type="text"]:focus, input[type="number"]:focus { border-color:#03a9f4; }
    input[type="number"] { width:90px; }

    /* ── Buttons ── */
    .btn {
      padding:10px 20px; border:none; border-radius:8px;
      font-size:0.9rem; cursor:pointer; transition:opacity 0.2s;
      white-space:nowrap; font-weight:500;
    }
    .btn:hover { opacity:0.88; }
    .btn:disabled { opacity:0.4; cursor:not-allowed; }
    .btn-primary { background:#03a9f4; color:#fff; }
    .btn-discover { background:#6200ea; color:#fff; }
    .btn-update   { background:#1565c0; color:#fff; }
    .btn-sm {
      padding:5px 12px; font-size:0.78rem; border-radius:6px;
      background:#333; color:#bbb; border:1px solid #555;
    }

    /* ── Status ── */
    .status { margin-top:10px; min-height:20px; font-size:0.85rem; color:#9e9e9e; }
    .error   { color:#f44747; }
    .success { color:#4caf50; }

    /* ── Spinner ── */
    .loader {
      display:inline-block; width:14px; height:14px;
      border:2px solid #444; border-top-color:#03a9f4;
      border-radius:50%; animation:spin 0.7s linear infinite;
      vertical-align:middle; margin-right:6px;
    }
    @keyframes spin { to { transform:rotate(360deg); } }

    /* ── Results grid ── */
    .results {
      display:grid; grid-template-columns:repeat(auto-fill,minmax(270px,1fr));
      gap:12px; margin-bottom:16px;
    }
    .product-card {
      background:#1e1e1e; border-radius:12px; padding:14px;
      box-shadow:0 2px 4px rgba(0,0,0,.4);
      display:flex; gap:12px; align-items:flex-start;
    }
    .product-img {
      width:60px; height:60px; object-fit:contain; border-radius:8px;
      background:#2a2a2a; flex-shrink:0;
    }
    .product-placeholder {
      width:60px; height:60px; background:#2a2a2a; border-radius:8px;
      display:flex; align-items:center; justify-content:center;
      font-size:1.6rem; flex-shrink:0;
    }
    .product-info { flex:1; min-width:0; }
    .product-name {
      font-weight:500; color:#e0e0e0; margin-bottom:4px;
      word-break:break-word; line-height:1.3;
    }
    .product-ean {
      font-size:0.72rem; color:#9e9e9e;
      font-family:monospace; letter-spacing:0.05em;
    }
    .product-desc {
      font-size:0.78rem; color:#9e9e9e; margin-top:4px;
      display:-webkit-box; -webkit-line-clamp:2;
      -webkit-box-orient:vertical; overflow:hidden;
    }
    .no-results {
      text-align:center; color:#9e9e9e; padding:32px 16px;
      grid-column:1/-1; font-size:0.9rem;
    }

    /* ── Selection toolbar ── */
    .selection-toolbar {
      display:flex; gap:10px; align-items:center; flex-wrap:wrap;
      margin-bottom:12px;
    }
    .selection-toolbar.hidden { display:none; }
    .btn-select  { background:#424242; color:#e0e0e0; border:1px solid #555; }
    .btn-add     { background:#4caf50; color:#fff; }
    .selection-count { font-size:0.82rem; color:#9e9e9e; margin-left:auto; }

    /* ── Product checkbox ── */
    .product-card { position:relative; }
    .product-check {
      position:absolute; top:10px; right:10px;
      width:18px; height:18px; cursor:pointer;
      accent-color:#03a9f4;
    }

    /* ── Action row ── */
    .action-row { display:flex; gap:10px; flex-wrap:wrap; }

    /* ── Terminal ── */
    .terminal-header {
      display:flex; align-items:center; gap:10px;
      margin-bottom:10px; flex-wrap:wrap;
    }
    .terminal-header h2 { margin:0; flex:1; min-width:120px; }
    .verbose-label {
      display:inline-flex; align-items:center; gap:6px;
      font-size:0.82rem; color:#9e9e9e; cursor:pointer; user-select:none;
    }
    .verbose-label input[type="checkbox"] { cursor:pointer; }
    .terminal {
      background:#0d0d0d; color:#d4d4d4; border-radius:8px; padding:14px;
      font-family:'Courier New',Courier,monospace; font-size:0.78rem;
      line-height:1.55; overflow-y:auto; max-height:400px;
      white-space:pre-wrap; word-break:break-all;
      scrollbar-width:thin; scrollbar-color:#555 #0d0d0d;
    }
    .terminal:empty::before {
      content:"No output yet. Run an action above.";
      color:#555; font-style:italic;
    }
    .log-debug    { color:#858585; }
    .log-info     { color:#d4d4d4; }
    .log-warning  { color:#ffcc00; }
    .log-error    { color:#f44747; }
    .log-critical { color:#f44747; font-weight:bold; }
    .log-session-head {
      color:#569cd6; font-weight:bold; margin-top:6px;
      border-top:1px solid #333; padding-top:4px;
    }
    .terminal:not(.verbose) .log-debug { display:none; }

    /* ── Config badges ── */
    .config-info { font-size:0.85rem; color:#9e9e9e; display:flex; flex-wrap:wrap; gap:8px; }
    .badge {
      display:inline-flex; align-items:center; padding:3px 10px;
      border-radius:12px; background:#03a9f4; color:#fff;
      font-size:0.75rem; font-weight:600; gap:4px;
    }
    .badge.ok   { background:#4caf50; }
    .badge.warn { background:#ff9800; }
  </style>
</head>
<body>
  <!-- Header -->
  <div class="header"><h1>&#128722; Scraper</h1></div>

  <!-- Search card -->
  <div class="card">
    <h2>Search for products on K-Ruoka</h2>
    <div class="form-row">
      <div class="form-group grow">
        <label for="query">Search term</label>
        <input type="text" id="query"
          placeholder="e.g. maito, leip&auml;, juusto &hellip;" autocomplete="off" />
      </div>
      <div class="form-group">
        <label for="max-products">Max results</label>
        <input type="number" id="max-products" value="10" min="1" max="500" />
      </div>
      <button class="btn btn-primary" id="search-btn">Search</button>
    </div>
    <div class="status" id="search-status"></div>
  </div>

  <!-- Selection toolbar + search results -->
  <div class="selection-toolbar hidden" id="selection-toolbar">
    <button class="btn btn-sm btn-select" id="select-all-btn">Select All</button>
    <button class="btn btn-sm btn-select" id="select-none-btn">Select None</button>
    <button class="btn btn-sm btn-add" id="add-products-btn">&#10133; Add Products</button>
    <span class="selection-count" id="selection-count"></span>
  </div>
  <div class="status" id="add-status"></div>
  <div class="results" id="results"></div>

  <!-- Actions card -->
  <div class="card">
    <h2>&#128295; Actions</h2>
    <div class="action-row">
      <button class="btn btn-discover" id="discover-btn">&#128269; Discover</button>
      <button class="btn btn-update"   id="update-btn">&#128260; Update</button>
    </div>
    <div class="status" id="action-status"></div>
  </div>

  <!-- Terminal output card -->
  <div class="card" id="terminal-card">
    <div class="terminal-header">
      <h2>&#128223; Output</h2>
      <label class="verbose-label">
        <input type="checkbox" id="verbose-toggle" /> Verbose
      </label>
      <button class="btn btn-sm" id="clear-btn">Clear</button>
    </div>
    <div class="terminal" id="terminal"></div>
  </div>

  <!-- Config info card -->
  <div class="card" id="config-card" style="display:none">
    <h2>&#9881;&#65039; Add-on settings</h2>
    <div class="config-info" id="config-info"></div>
  </div>

<script>
(function () {
  "use strict";

  // ── State ─────────────────────────────────────────────────────────────────
  var searching = false;
  var running   = false;
  var adding    = false;
  var verbose   = false;

  // ── DOM refs ──────────────────────────────────────────────────────────────
  var $ = function (sel) { return document.querySelector(sel); };
  var searchBtn   = $("#search-btn");
  var queryInput  = $("#query");
  var maxInput    = $("#max-products");
  var searchStat  = $("#search-status");
  var resultsDiv  = $("#results");
  var selToolbar  = $("#selection-toolbar");
  var selectAllBtn  = $("#select-all-btn");
  var selectNoneBtn = $("#select-none-btn");
  var addProductsBtn = $("#add-products-btn");
  var selectionCount = $("#selection-count");
  var addStatus   = $("#add-status");
  var discoverBtn = $("#discover-btn");
  var updateBtn   = $("#update-btn");
  var actionStat  = $("#action-status");
  var terminal    = $("#terminal");
  var verboseChk  = $("#verbose-toggle");
  var clearBtn    = $("#clear-btn");
  var configCard  = $("#config-card");
  var configInfo  = $("#config-info");

  var actionBtns = [discoverBtn, updateBtn];
  var lastProducts = [];

  // ── Utilities ─────────────────────────────────────────────────────────────
  function esc(s) {
    var d = document.createElement("div");
    d.textContent = String(s);
    return d.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function errText(e) { return e && e.message ? e.message : String(e); }

  function api(method, path, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (resp) {
      if (!resp.ok) {
        return resp.json().then(function (body) {
          throw new Error(body.error || body.detail || ("HTTP " + resp.status));
        }, function () {
          throw new Error("HTTP " + resp.status);
        });
      }
      return resp.json();
    });
  }

  function pollTask(taskId, onProgress) {
    return new Promise(function (resolve, reject) {
      var failures = 0;
      var iv = setInterval(function () {
        fetch("api/task/" + taskId)
          .then(function (r) {
            if (!r.ok) throw new Error("HTTP " + r.status);
            return r.json();
          })
          .then(function (data) {
            failures = 0;
            if (data.status && data.status !== "running") {
              clearInterval(iv);
              resolve(data);
            } else if (onProgress && data.logs && data.logs.length) {
              onProgress(data.logs[data.logs.length - 1].message);
            }
          })
          .catch(function (err) {
            failures++;
            if (failures >= 3) {
              clearInterval(iv);
              reject(err);
            }
          });
      }, 3000);
    });
  }

  // ── Terminal helpers ──────────────────────────────────────────────────────
  function appendLogs(label, logs) {
    var now = new Date().toLocaleTimeString();
    var heading = document.createElement("div");
    heading.className = "log-session-head";
    heading.textContent = "\\u25b6 " + label + "  [" + now + "]";
    terminal.appendChild(heading);

    for (var i = 0; i < logs.length; i++) {
      var entry = logs[i];
      var line = document.createElement("div");
      var lvl = (entry.level || "INFO").toUpperCase();
      line.className = "log-" + lvl.toLowerCase();
      line.setAttribute("data-level", lvl);
      line.textContent = entry.message;
      terminal.appendChild(line);
    }
    terminal.classList.toggle("verbose", verbose);
    terminal.scrollTop = terminal.scrollHeight;
  }

  // ── Search ────────────────────────────────────────────────────────────────
  function doSearch() {
    if (searching) return;
    var q = queryInput.value.trim();
    if (!q) return;

    var max = parseInt(maxInput.value, 10) || 50;
    searching = true;
    searchBtn.disabled = true;
    searchStat.innerHTML = '<span class="loader"></span>Searching for "' + esc(q) + '" \\u2026';
    resultsDiv.innerHTML = "";

    api("POST", "api/search", { query: q, max_products: max })
      .then(function (resp) { return pollTask(resp.task_id); })
      .then(function (data) {
        if (!data.success) {
          searchStat.innerHTML = '<span class="error">Error: ' + esc(data.error) + "</span>";
          return;
        }
        var products = data.products || [];
        searchStat.textContent = products.length > 0
          ? "Found " + products.length + " product(s)."
          : 'No products found for "' + q + '".';
        renderResults(products);
      })
      .catch(function (err) {
        searchStat.innerHTML = '<span class="error">Error: ' + esc(errText(err)) + "</span>";
      })
      .finally(function () {
        searching = false;
        searchBtn.disabled = false;
      });
  }

  function renderResults(products) {
    lastProducts = products;
    if (!products.length) {
      resultsDiv.innerHTML = '<div class="no-results">No products found. Try a different search term.</div>';
      selToolbar.classList.add("hidden");
      addStatus.innerHTML = "";
      return;
    }
    selToolbar.classList.remove("hidden");
    addStatus.innerHTML = "";
    resultsDiv.innerHTML = products.map(function (p, idx) {
      var img = p.image_url
        ? '<img class="product-img" src="' + esc(p.image_url) + '" alt="' + esc(p.name) + '" loading="lazy" />'
        : '<div class="product-placeholder">&#128230;</div>';
      var desc = p.description
        ? '<div class="product-desc">' + esc(p.description) + "</div>"
        : "";
      return '<div class="product-card">' +
        '<input type="checkbox" class="product-check" data-idx="' + idx + '" checked />' +
        img +
        '<div class="product-info">' +
        '<div class="product-name">' + esc(p.name) + "</div>" +
        '<div class="product-ean">' + esc(p.ean || "\\u2014") + "</div>" +
        desc + "</div></div>";
    }).join("");
    updateSelectionCount();
  }

  // ── Selection helpers ──────────────────────────────────────────────────────
  function getCheckboxes() {
    return resultsDiv.querySelectorAll(".product-check");
  }

  function updateSelectionCount() {
    var boxes = getCheckboxes();
    var checked = 0;
    for (var i = 0; i < boxes.length; i++) { if (boxes[i].checked) checked++; }
    selectionCount.textContent = checked + " of " + boxes.length + " selected";
    addProductsBtn.disabled = checked === 0;
  }

  function setAllChecked(val) {
    var boxes = getCheckboxes();
    for (var i = 0; i < boxes.length; i++) { boxes[i].checked = val; }
    updateSelectionCount();
  }

  // ── Add products ───────────────────────────────────────────────────────────
  function doAddProducts() {
    if (adding) return;
    var boxes = getCheckboxes();
    var selected = [];
    for (var i = 0; i < boxes.length; i++) {
      if (boxes[i].checked) {
        selected.push(lastProducts[parseInt(boxes[i].getAttribute("data-idx"), 10)]);
      }
    }
    if (!selected.length) return;

    adding = true;
    addProductsBtn.disabled = true;
    addStatus.innerHTML = '<span class="loader"></span>Adding ' + selected.length + ' product(s) \\u2026';

    api("POST", "api/add_products", { products: selected })
      .then(function (resp) { return pollTask(resp.task_id); })
      .then(function (data) {
        if (data.logs && data.logs.length) appendLogs("Add Products", data.logs);
        if (data.success) {
          addStatus.innerHTML = '<span class="success">\\u2713 Added ' + data.added + ' product(s) to Storage.</span>';
        } else {
          var msg = data.error || (data.errors && data.errors.length ? data.errors.join("; ") : "Unknown error");
          addStatus.innerHTML = '<span class="error">Error: ' + esc(msg) + "</span>";
        }
      })
      .catch(function (err) {
        addStatus.innerHTML = '<span class="error">Error: ' + esc(errText(err)) + "</span>";
      })
      .finally(function () {
        adding = false;
        addProductsBtn.disabled = false;
      });
  }

  // ── Action runner ─────────────────────────────────────────────────────────
  function runAction(endpoint, label) {
    if (running) return;
    running = true;
    actionBtns.forEach(function (b) { b.disabled = true; });
    actionStat.innerHTML = '<span class="loader"></span>Running ' + esc(label) + ' \\u2026';

    api("POST", "api/" + endpoint)
      .then(function (resp) {
        return pollTask(resp.task_id, function (line) {
          actionStat.innerHTML = '<span class="loader"></span>Running ' + esc(label) +
            ' \\u2026 ' + esc(line);
        });
      })
      .then(function (data) {
        var logs = (data.logs || []).slice();
        if (data.error) logs.push({ level: "ERROR", message: String(data.error) });
        if (logs.length) appendLogs(label, logs);

        if (data.error) {
          actionStat.innerHTML = '<span class="error">' + esc(label) +
            " failed: " + esc(data.error) + "</span>";
        } else if (data.success !== true) {
          actionStat.innerHTML = '<span class="error">' + esc(label) +
            " finished with errors \\u2014 see terminal output.</span>";
        } else {
          actionStat.innerHTML = '<span class="success">\\u2713 ' + esc(label) +
            " complete.</span>";
        }
      })
      .catch(function (err) {
        appendLogs(label, [{ level: "ERROR", message: errText(err) }]);
        actionStat.innerHTML = '<span class="error">Error running ' +
          esc(label) + ": " + esc(errText(err)) + "</span>";
      })
      .finally(function () {
        running = false;
        actionBtns.forEach(function (b) { b.disabled = false; });
      });
  }

  // ── Config badges ─────────────────────────────────────────────────────────
  function loadConfig() {
    api("GET", "api/config")
      .then(function (cfg) {
        if (!cfg.configured) return;
        configCard.style.display = "";

        var disc = '<span class="badge ok">&#128260; On-demand discover</span>';
        configInfo.innerHTML =
          '<span class="badge">Store: ' + esc(cfg.store_id || "\\u2014") + "</span>" +
          disc;
      })
      .catch(function () { /* swallow */ });
  }

  // ── Bind events ───────────────────────────────────────────────────────────
  searchBtn.addEventListener("click", doSearch);
  queryInput.addEventListener("keydown", function (e) { if (e.key === "Enter") doSearch(); });
  selectAllBtn.addEventListener("click", function () { setAllChecked(true); });
  selectNoneBtn.addEventListener("click", function () { setAllChecked(false); });
  addProductsBtn.addEventListener("click", doAddProducts);
  resultsDiv.addEventListener("change", function (e) {
    if (e.target.classList.contains("product-check")) updateSelectionCount();
  });
  discoverBtn.addEventListener("click", function () { runAction("discover", "Discover"); });
  updateBtn.addEventListener("click",   function () { runAction("update", "Update"); });
  verboseChk.addEventListener("change", function () {
    verbose = verboseChk.checked;
    terminal.classList.toggle("verbose", verbose);
  });
  clearBtn.addEventListener("click", function () { terminal.innerHTML = ""; });

  // ── Initialise ────────────────────────────────────────────────────────────
  loadConfig();
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP request handler
# ---------------------------------------------------------------------------

# Map of POST endpoint paths to their handler functions.
_POST_HANDLERS: dict[str, Any] = {
    "/api/search": _handle_search,
    "/api/discover": _handle_discover,
    "/api/update": _handle_update,
    "/api/add_products": _handle_add_products,
}


def _start_task(path: str, handler: Any, body: dict[str, Any]) -> str | None:
    """Run *handler* in a background task and return its id.

    Returns ``None`` when the operation is Update or queue discover and one
    of those is already running.  Everything else runs alongside them.
    """
    single_flight = handler is _handle_update or (
        handler is _handle_discover and not str(body.get("barcode", "")).strip()
    )
    if single_flight and not _op_lock.acquire(blocking=False):
        return None

    # Fire-and-poll: the caller gets the task id at once, so Cloudflare
    # never times out.
    task_id = _next_task_id()
    _tasks[task_id] = {"status": "running", "logs": []}

    def _run() -> None:
        try:
            # The running task shows the lines logged so far.
            with _capture_logs() as live:
                _tasks[task_id] = {"status": "running", "logs": live}
                if handler is _handle_update:
                    result = handler()
                else:
                    result = handler(body)
        except Exception as exc:
            logger.exception("API handler %s failed", path)
            result = {"success": False, "error": str(exc)}
        finally:
            if single_flight:
                _op_lock.release()
        result["status"] = "done"
        _tasks[task_id] = result

    threading.Thread(target=_run, daemon=True).start()
    return task_id


# ---------------------------------------------------------------------------
# Nightly Update
# ---------------------------------------------------------------------------

_DEFAULT_UPDATE_HOUR = 3
_nightly_armed_for: date | None = None
_nightly_shifted_to: tuple[date, int] | None = None


def _nightly_state_path() -> Path:
    return Path("/data/nightly_update.json")


def _nightly_tick(now: datetime, previous: datetime) -> str | None:
    """Start the nightly Update when the clock has just entered ``update_hour``.

    Called by the loop with the time now and at its previous tick, so the
    first tick after the add-on starts inside the hour does not count, but
    later ticks in the hour retry.  This keeps a Storage outage or a held
    lock on the first minute from skipping the whole night.  An hour the
    clock skips (spring clock change) counts as entered at the first tick
    after it.  If that first try fails, later ticks in the same hour retry, as
    they would in the skipped hour.  Runs at most once per calendar day (the
    date is kept in /data) and goes through the same task registry and lock as
    ``POST /api/update``.  Returns the task id, or ``None`` when nothing was
    started.
    """
    global _nightly_armed_for, _nightly_shifted_to
    opts = _read_options()
    raw = opts.get("update_hour")
    try:
        hour = _DEFAULT_UPDATE_HOUR if raw is None else int(raw)
    except (TypeError, ValueError):
        hour = -1
    skipped = previous.date() == now.date() and previous.hour < hour < now.hour
    if skipped:
        _nightly_shifted_to = (now.date(), now.hour)
    if _nightly_shifted_to == (now.date(), now.hour):
        hour = now.hour
    if hour not in range(24) or (now.hour != hour and not skipped):
        return None
    if previous.hour != hour or previous.date() != now.date() or skipped:
        _nightly_armed_for = now.date()
    if _nightly_armed_for != now.date():
        return None

    state_path = _nightly_state_path()
    try:
        last_run = json.loads(state_path.read_text()).get("last_run")
    except (OSError, ValueError, AttributeError):
        last_run = None
    if last_run == now.date().isoformat():
        return None

    if not str(opts.get("store_id", "") or "").strip():
        logger.info("Nightly Update skipped: no stores are configured.")
        return None
    storage_url = _resolve_storage_url(opts)
    if not storage_url or not _storage_reachable(storage_url):
        logger.info("Nightly Update skipped: Storage is unreachable.")
        return None

    task_id = _start_task("/api/update", _handle_update, {})
    if task_id is None:
        logger.debug("Nightly Update skipped: another operation is running.")
        return None
    logger.info("Nightly Update started (task %s).", task_id)
    try:
        state_path.write_text(json.dumps({"last_run": now.date().isoformat()}))
    except OSError as exc:
        logger.warning("Could not record the nightly Update: %s", exc)
    return task_id


def _storage_reachable(base_url: str) -> bool:
    import requests as _req

    try:
        return _req.get(f"{base_url}/api/health", timeout=5).ok
    except _req.RequestException:
        return False


def _start_nightly_update(interval: float = 60.0) -> None:
    """Start the thread that checks once a minute whether the Update is due."""
    import time

    def _loop() -> None:
        previous = datetime.now()
        while True:
            time.sleep(interval)
            now = datetime.now()
            try:
                _nightly_tick(now, previous)
            except Exception:
                logger.exception("Nightly Update check failed")
            previous = now

    threading.Thread(target=_loop, daemon=True, name="nightly-update").start()


class _Handler(BaseHTTPRequestHandler):
    """Route requests to the HTML page or JSON API endpoints."""

    def handle(self) -> None:
        try:
            super().handle()
        except BrokenPipeError:
            pass

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/")

        if path in ("/api/config", "api/config"):
            self._json_response(_handle_config())
            return

        # Task polling endpoint: GET /api/task/{id}
        norm = path if path.startswith("/") else "/" + path
        if norm.startswith("/api/task/"):
            task_id = norm[len("/api/task/"):]
            task = _tasks.get(task_id)
            if task is None:
                self._json_response({"error": "Unknown task"}, status=404)
            else:
                self._json_response(task)
            return

        # Everything else serves the HTML UI.
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(_HTML.encode())

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/")

        # Normalise paths: the browser might use relative URLs (no leading /).
        if not path.startswith("/"):
            path = "/" + path

        handler = _POST_HANDLERS.get(path)
        if handler is None:
            self._json_response({"error": "Not found"}, status=404)
            return

        # Read JSON body (if any).
        content_length = int(self.headers.get("Content-Length", 0))
        body: dict[str, Any] = {}
        if content_length > 0:
            raw = self.rfile.read(content_length)
            try:
                body = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                self._json_response({"error": "Invalid JSON"}, status=400)
                return
            if not isinstance(body, dict):
                self._json_response({"error": "Invalid JSON"}, status=400)
                return

        task_id = _start_task(path, handler, body)
        if task_id is None:
            self._json_response(
                {
                    "success": False,
                    "error": "Another operation is already running. Please wait.",
                },
                status=409,
            )
            return
        self._json_response({"task_id": task_id, "status": "running"})

    # Helpers ─────────────────────────────────────────────────────────────────

    def _json_response(self, data: dict[str, Any], status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence per-request access logs."""


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle each request in a new thread so long POST ops don't block GETs."""
    daemon_threads = True
    # Dual-stack socket: sibling add-ons resolve our hostname to IPv4 and IPv6; IPv4-only made their nginx log connection-refused
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)  # container has bindv6only=1
        super().server_bind()


def _wait_for_storage(base_url: str, max_retries: int = 30, delay: float = 5.0) -> None:
    """Block until Storage addon is reachable (best-effort; continues if not found)."""
    import time
    import requests as _req

    for attempt in range(1, max_retries + 1):
        try:
            resp = _req.get(f"{base_url}/api/health", timeout=5)
            if resp.ok:
                logger.info("Storage addon is ready (%s).", resp.json().get("version", "?"))
                return
        except _req.RequestException:
            pass
        if attempt < max_retries:
            logger.info("Storage not ready (attempt %d/%d), retrying in %.0fs…", attempt, max_retries, delay)
            time.sleep(delay)
    logger.warning("Storage addon not reachable after %d attempts — background monitor will keep retrying.", max_retries)


def _start_storage_health_monitor(interval: float = 30.0) -> None:
    """Start a daemon thread that periodically health-checks the cached Storage URL.

    - If the URL is unknown: try to detect it (pre-populate the cache).
    - If the URL is known but unreachable: clear the cache so the next API call
      triggers re-detection, then immediately attempt re-detection here too.
    - Runs forever with no upper retry limit.
    """
    import time
    import requests as _req

    def _monitor() -> None:
        global _cached_storage_url
        while True:
            time.sleep(interval)
            opts = _read_options()
            current = _cached_storage_url
            if not current:
                # Not yet detected — try now.
                _cached_storage_url = None  # ensure fresh detection
                detected = _resolve_storage_url(opts)
                if detected:
                    logger.info("Storage URL detected by health monitor: %s", detected)
            else:
                # Health-check the known URL.
                try:
                    resp = _req.get(f"{current}/api/health", timeout=3)
                    if not resp.ok:
                        raise _req.RequestException("non-OK status")
                except _req.RequestException:
                    logger.warning("Storage at %s unreachable — re-detecting…", current)
                    _cached_storage_url = None
                    detected = _resolve_storage_url(opts)
                    if detected and detected != current:
                        logger.info("Storage re-detected at %s.", detected)
                    elif not detected:
                        logger.warning("Storage not found — will retry next cycle.")

    t = threading.Thread(target=_monitor, daemon=True, name="storage-health-monitor")
    t.start()
    logger.info("Storage health monitor started (interval: %.0fs).", interval)


if __name__ == "__main__":
    _configure_logging()
    opts = _read_options()
    _apply_env_from_options(opts)
    storage_url = _resolve_storage_url(opts)
    if storage_url:
        _wait_for_storage(storage_url)
    _start_storage_health_monitor()
    _start_nightly_update()
    server = _ThreadingHTTPServer(("::", _PORT), _Handler)
    print(f"Ingress server listening on port {_PORT}")
    server.serve_forever()
