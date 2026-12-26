from unittest import mock

import requests

from scraper import lookup
from scraper.scraper import KRuokaScraper


def test_second_ean_of_an_assortment_result_is_found():
    resp = {"data": {"productAndAssortmentSearchV2": {"totalHits": 1, "results": [{
        "__typename": "AssortmentSearchResult", "id": "ASSORT_1",
        "eans": ["6410405082657", "6410405082664"],
        "localizedName": {"finnish": "Pirkka maito"}, "imageUrl": ""}]}}}
    sc = KRuokaScraper(store_id="K532", session=requests.Session(), request_delay=0)
    with mock.patch.object(KRuokaScraper, "_post_graphql", return_value=resp), \
         mock.patch.object(lookup, "skaupat_lookup", return_value=None):
        found = lookup.resolve_ean("6410405082664", [sc])
    assert found is not None
    assert (found.name, found.ean) == ("Pirkka maito", "6410405082664")
