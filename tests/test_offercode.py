import copy
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from ios_asc.client import Client, AscError
from ios_asc import offercode

PAYLOAD = {"app_id": "1", "iap_id": "2", "codes": [
    {"offer": "Sam", "code": "SAM", "limit": 500},
    {"offer": "Nyla", "code": "NYLA", "limit": 500}]}


class Offline(Client):
    def __init__(self, priced=False, taken=False):
        self.writes = []
        self.responses = {
            "/v1/apps/1": {"data": {"attributes": {"name": "Example"}}},
            "/v1/apps/1/inAppPurchasesV2?limit=200": {"data": [
                {"id": "2", "attributes": {"name": "Pro", "productId": "com.example.pro"}}]},
            "/v2/inAppPurchases/2/offerCodes?limit=200": {"data": [{"id": "o1", "attributes": {"name": "Sam", "active": True}}]},
            "/v1/inAppPurchaseOfferCodes/o1/customCodes?limit=200": {"data": [
                {"attributes": {"customCode": "SAM" if taken else "OLD", "active": True}}]},
            "/v1/inAppPurchaseOfferCodes/o1/prices?include=pricePoint&limit=200": {"data": [
                {"relationships": {"pricePoint": {"data": {"id": "pp"} if priced else None}}}]},
            "/v2/inAppPurchases/2/inAppPurchaseAvailability": {"data": {"id": "2"}},
            "/v1/inAppPurchaseAvailabilities/2/availableTerritories?limit=200": {"data": [{"id": "USA"}, {"id": "CAN"}]},
        }

    def get(self, path):
        return copy.deepcopy(self.responses[path])

    def call(self, method, path, body=None):
        self.writes.append((method, path, body))
        return {"data": {"id": f"new{len(self.writes)}"}}


class OfferCodes(unittest.TestCase):
    def test_direct_write_is_blocked(self):
        c = Offline()
        with self.assertRaises(AscError):
            offercode.perform(c, PAYLOAD)
        self.assertEqual(c.writes, [])

    def test_approved_creates_missing_offer_free_and_both_codes(self):
        c = Offline()
        with patch("herald.red.acting", return_value=1):
            offercode.perform(c, PAYLOAD)
        paths = [w[1] for w in c.writes]
        self.assertEqual(paths, ["/v1/inAppPurchaseOfferCodeCustomCodes", "/v1/inAppPurchaseOfferCodes",
                                 "/v1/inAppPurchaseOfferCodeCustomCodes"])
        offer = c.writes[1][2]
        self.assertTrue(all("pricePoint" not in x["relationships"] for x in offer["included"]))
        self.assertEqual(len(offer["included"]), 2)
        self.assertEqual(c.writes[2][2]["data"]["relationships"]["offerCode"]["data"]["id"], "new2")

    def test_refuses_paid_offer_taken_code_and_bad_code(self):
        for c in (Offline(priced=True), Offline(taken=True)):
            with self.assertRaises(AscError):
                offercode.render(c, PAYLOAD)
        bad = copy.deepcopy(PAYLOAD)
        bad["codes"][0]["code"] = "SAM-1"
        with self.assertRaises(ValueError):
            offercode.render(Offline(), bad)


if __name__ == "__main__":
    unittest.main()
