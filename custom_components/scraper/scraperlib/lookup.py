"""Look a product up by barcode across every source the scraper knows."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Optional

from .scraper import KRuokaScraper, Product, _normalize_ean
from .searxng_client import SearXNGError, lookup_ean as searxng_lookup
from .skaupat_client import SKaupatError, lookup_ean as skaupat_lookup

logger = logging.getLogger(__name__)


class LookupFailed(Exception):
    """K-Ruoka could not be asked and no other source found the product.

    Unlike a ``None`` result this says nothing about whether the product
    exists: the caller should try again later rather than record "not found".
    """


def _resolve_ean_kruoka(
    ean: str,
    scrapers: list[KRuokaScraper],
    unanswered: list[str],
) -> Optional[Product]:
    """Ask every K-Ruoka store about *ean*; the first hit wins.

    Stores that got no answer are appended to *unanswered*.
    """
    # K-Ruoka strips padding zeros from the EANs it returns; the product
    # keeps the barcode it was asked for, which is what Storage holds.
    target = _normalize_ean(ean)
    for scraper in scrapers:
        failed_before = scraper.failed_requests
        try:
            for product in scraper.search(ean, max_products=10):
                if product.ean == target or target in {
                    _normalize_ean(str(e)) for e in (product.extra or {}).get("eans") or []
                }:
                    return replace(product, ean=ean)
        except Exception as exc:
            logger.warning(
                "K-Ruoka store %s failed for EAN %s: %s", scraper.store_id, ean, exc
            )
            unanswered.append(scraper.store_id)
            continue
        if scraper.failed_requests != failed_before:
            unanswered.append(scraper.store_id)
    return None


def _resolve_ean_skaupat(ean: str) -> Optional[Product]:
    """S-kaupat for *ean*; a failure is logged and counts as "not there"."""
    try:
        found = skaupat_lookup(ean)
    except SKaupatError as exc:
        logger.warning("S-kaupat lookup failed for EAN %s: %s", ean, exc)
    else:
        if found is not None:
            logger.info("Found on S-kaupat: '%s'.", found.name)
            return Product(
                name=found.name,
                ean=found.ean,
                description=found.description,
                image_url=found.image_url,
            )
    return None


def _resolve_ean_searxng(ean: str, searxng_url: str) -> Optional[Product]:
    """SearXNG for *ean*; a failure is logged and counts as "not there"."""
    try:
        found = searxng_lookup(ean, searxng_url=searxng_url)
    except SearXNGError as exc:
        logger.warning("SearXNG lookup failed for EAN %s: %s", ean, exc)
    else:
        if found is not None:
            logger.info("Found via SearXNG: '%s'.", found.name)
            return Product(
                name=found.name, ean=found.ean, image_url=found.image_url
            )
    return None


def resolve_eans(
    eans: list[str],
    scrapers: list[KRuokaScraper],
    *,
    searxng_url: Optional[str] = None,
) -> tuple[Optional[Product], str]:
    """Return ``(product, matched_ean)`` for *eans*, or ``(None, "")``.

    K-Ruoka (each store's scraper in turn) is asked about **every** code
    first, then S-kaupat about every code, then SearXNG when *searxng_url*
    is set; the first hit in that order wins.  K-Ruoka comes first for all
    codes because it is the catalogue with prices and availability: a
    fallback hit on an older barcode must not hide the barcode the
    catalogue actually carries.

    K-Ruoka is the catalogue, the other two are fallbacks, so only its
    failure is a failed lookup: when no K-Ruoka store has any code and no
    fallback found it either, and a store's scraper got no answer,
    :class:`LookupFailed` is raised, and SearXNG is not asked — a
    web-search name must not stand in for the catalogue during an outage.
    A fallback that fails while K-Ruoka answered is logged and counts as
    "not there".  A SearXNG "Unknown product" placeholder only wins when no
    other barcode has a real name.
    """
    unanswered: list[str] = []
    for ean in eans:
        product = _resolve_ean_kruoka(ean, scrapers, unanswered)
        if product is not None:
            return product, ean

    for ean in eans:
        product = _resolve_ean_skaupat(ean)
        if product is not None:
            return product, ean

    if unanswered:
        raise LookupFailed(
            f"K-Ruoka did not answer (store {', '.join(unanswered)})"
        )

    if searxng_url:
        placeholder: Optional[tuple[Product, str]] = None
        for ean in eans:
            product = _resolve_ean_searxng(ean, searxng_url)
            if product is None:
                continue
            if product.name == f"Unknown product ({ean})":
                if placeholder is None:
                    placeholder = (product, ean)
                continue
            return product, ean
        if placeholder is not None:
            return placeholder

    return None, ""


def resolve_ean(
    ean: str,
    scrapers: list[KRuokaScraper],
    *,
    searxng_url: Optional[str] = None,
) -> Optional[Product]:
    """Return the product behind *ean*, or ``None`` when no source has it.

    Sources in order: K-Ruoka (each store's scraper in turn), S-kaupat, then
    SearXNG when *searxng_url* is set.  The first hit wins.

    K-Ruoka is the catalogue, the other two are fallbacks, so only its
    failure is a failed lookup: when a store's scraper got no answer and
    S-kaupat does not have the product either, :class:`LookupFailed` is
    raised, and SearXNG is not asked — a web-search name must not stand in
    for the catalogue during an outage.  A fallback that fails while
    K-Ruoka answered is logged and counts as "not there".
    """
    return resolve_eans([ean], scrapers, searxng_url=searxng_url)[0]
