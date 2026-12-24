"""Tests for resolve_ean: one lookup cascade that tells failure from absence."""

from __future__ import annotations

import pytest

from scraper.lookup import LookupFailed, resolve_ean, resolve_eans
from scraper.scraper import KRuokaScraper
from scraper.searxng_client import SearXNGProduct
from scraper.skaupat_client import SKaupatProduct

EAN = "6410405082657"
SEARXNG = "http://searxng:8080"


def _scrapers(*store_ids: str) -> list[KRuokaScraper]:
    return [KRuokaScraper(store_id=s, request_delay=0) for s in store_ids]


class TestResolveEan:
    def test_found_on_kruoka(self, world):
        world.kruoka.catalogue = {"K532": {EAN: "Pirkka kevytmaito 1l"}}

        found = resolve_ean(EAN, _scrapers("K532"), searxng_url=SEARXNG)

        assert (found.name, found.ean) == ("Pirkka kevytmaito 1l", EAN)
        assert world.asked == []  # no fallback source was needed

    def test_padded_ean_is_found_and_keeps_the_scanned_barcode(self, world):
        # K-Ruoka returns EAN-8s padded to 13 digits; the parser strips them.
        padded = "0000090493508"
        world.kruoka.catalogue = {"K532": {padded: "Pirkka purukumi"}}

        found = resolve_ean(padded, _scrapers("K532"), searxng_url=SEARXNG)

        assert (found.name, found.ean) == ("Pirkka purukumi", padded)
        assert world.asked == []

    def test_found_in_a_later_store(self, world):
        world.kruoka.catalogue = {"N110": {EAN: "Pirkka kevytmaito 1l"}}

        found = resolve_ean(EAN, _scrapers("K532", "N110"))

        assert found.name == "Pirkka kevytmaito 1l"
        assert world.kruoka.asked("graphql") == [("K532", EAN), ("N110", EAN)]

    def test_all_sources_answering_none_returns_none(self, world):
        assert resolve_ean(EAN, _scrapers("K532"), searxng_url=SEARXNG) is None
        assert world.asked == [("skaupat", EAN), ("searxng", EAN)]

    def test_all_sources_failing_raises(self, world):
        world.kruoka.down = True
        world.down |= {"skaupat", "searxng"}

        with pytest.raises(LookupFailed, match="K-Ruoka"):
            resolve_ean(EAN, _scrapers("K532"), searxng_url=SEARXNG)

    def test_kruoka_failing_and_skaupat_finding_returns_skaupat_product(self, world):
        world.kruoka.down = True
        world.skaupat[EAN] = SKaupatProduct(
            name="Kotimaista kevytmaito 1l", ean=EAN, description="Maito",
            image_url="https://cdn.example/kuva1.webp",
        )

        found = resolve_ean(EAN, _scrapers("K532"))

        assert found.name == "Kotimaista kevytmaito 1l"
        assert found.description == "Maito"
        assert found.image_url == "https://cdn.example/kuva1.webp"

    def test_kruoka_failing_and_nothing_found_raises_without_asking_searxng(self, world):
        """A web-search guess must not stand in for the catalogue during an
        outage, least of all the nameless "Unknown product" one."""
        world.kruoka.down = True
        world.searxng[EAN] = SearXNGProduct(name=f"Unknown product ({EAN})", ean=EAN)

        with pytest.raises(LookupFailed):
            resolve_ean(EAN, _scrapers("K532"), searxng_url=SEARXNG)
        assert ("searxng", EAN) not in world.asked

    def test_one_store_failing_is_a_failed_lookup_unless_another_has_it(self, world):
        scrapers = _scrapers("K532", "N110")
        scrapers[0]._session = type(world.kruoka)()  # its own, unreachable K-Ruoka
        scrapers[0]._session.down = True

        with pytest.raises(LookupFailed):
            resolve_ean(EAN, scrapers)

        world.kruoka.catalogue = {"N110": {EAN: "Pirkka kevytmaito 1l"}}
        assert resolve_ean(EAN, scrapers).name == "Pirkka kevytmaito 1l"

    def test_searxng_stands_in_when_the_stores_answered_none(self, world):
        world.searxng[EAN] = SearXNGProduct(
            name="Capsi merisuolamylly 230g", ean=EAN,
            image_url="https://img.example/x", source_url="https://www.k-ruoka.fi/x",
        )

        found = resolve_ean(EAN, _scrapers("K532"), searxng_url=SEARXNG)

        assert (found.name, found.image_url) == ("Capsi merisuolamylly 230g", "https://img.example/x")

    def test_searxng_is_not_asked_without_a_url(self, world):
        world.searxng[EAN] = SearXNGProduct(name="X", ean=EAN)

        assert resolve_ean(EAN, _scrapers("K532")) is None
        assert world.asked == [("skaupat", EAN)]

    def test_a_failing_fallback_alone_is_not_a_failed_lookup(self, world):
        """K-Ruoka answered: S-kaupat or SearXNG being down must not turn
        every product K-Ruoka does not carry into "lookup failed"."""
        world.down |= {"skaupat", "searxng"}

        assert resolve_ean(EAN, _scrapers("K532"), searxng_url=SEARXNG) is None


class TestGraphqlFailuresAreCounted:
    """The caller can tell "K-Ruoka has no such product" from "no answer"."""

    def test_empty_result_is_not_a_failure(self, world):
        scraper = KRuokaScraper(store_id="K532")
        assert list(scraper.search(EAN)) == []
        assert scraper.failed_requests == 0

    def test_unreachable_is_a_failure(self, world):
        world.kruoka.down = True
        scraper = KRuokaScraper(store_id="K532")
        assert list(scraper.search(EAN)) == []
        assert scraper.failed_requests == 1


class TestResolveEans:
    """resolve_eans: K-Ruoka is asked about every barcode first."""

    OLD, NEW = "6400000000001", "6400000000002"

    def test_kruoka_hits_on_the_second_code_win_over_skaupat_on_the_first(self, world):
        world.kruoka.catalogue = {"K532": {self.NEW: "Maito 1l"}}
        world.skaupat[self.OLD] = SKaupatProduct(name="Maito 1l", ean=self.OLD)

        product, matched = resolve_eans([self.OLD, self.NEW], _scrapers("K532"))

        assert (product.name, product.ean) == ("Maito 1l", self.NEW)
        assert matched == self.NEW

    def test_skaupat_hit_wins_without_raising_when_a_store_failed(self, world):
        world.kruoka.down = True  # every K-Ruoka store fails, none has any code
        world.skaupat[self.NEW] = SKaupatProduct(name="Maito 1l", ean=self.NEW)

        product, matched = resolve_eans([self.OLD, self.NEW], _scrapers("K532"))

        assert (product.name, product.ean) == ("Maito 1l", self.NEW)
        assert matched == self.NEW

    def test_searxng_unknown_product_loses_to_a_real_name_on_another_code(self, world):
        """SearXNG only confirmed that the barcode exists, so another code of
        the same product with a real name is worth trying first."""
        world.searxng[self.OLD] = SearXNGProduct(
            name=f"Unknown product ({self.OLD})", ean=self.OLD
        )
        world.searxng[self.NEW] = SearXNGProduct(name="Oikea nimi", ean=self.NEW)

        product, matched = resolve_eans(
            [self.OLD, self.NEW], _scrapers("K532"), searxng_url=SEARXNG
        )

        assert (product.name, product.ean) == ("Oikea nimi", self.NEW)
        assert matched == self.NEW

    def test_searxng_unknown_product_is_returned_when_no_code_has_a_real_name(self, world):
        world.searxng[self.OLD] = SearXNGProduct(
            name=f"Unknown product ({self.OLD})", ean=self.OLD
        )

        product, matched = resolve_eans(
            [self.OLD, self.NEW], _scrapers("K532"), searxng_url=SEARXNG
        )

        assert (product.name, product.ean) == (
            f"Unknown product ({self.OLD})",
            self.OLD,
        )

    def test_searxng_real_name_on_the_first_code_stops_the_search(self, world):
        world.searxng[self.OLD] = SearXNGProduct(name="Oikea nimi", ean=self.OLD)
        world.searxng[self.NEW] = SearXNGProduct(name="Toinen nimi", ean=self.NEW)

        product, matched = resolve_eans(
            [self.OLD, self.NEW], _scrapers("K532"), searxng_url=SEARXNG
        )

        assert (product.name, product.ean) == ("Oikea nimi", self.OLD)
        assert ("searxng", self.NEW) not in world.asked
