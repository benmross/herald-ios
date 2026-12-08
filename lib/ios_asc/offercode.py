"""Give an in-app purchase away free with custom offer codes, through an approved red action.

Payload: {"app_id", "iap_id", "codes": [{"offer", "code", "limit"}]}. Each code goes on
the purchase's offer with that reference name, made free in every territory the
purchase is sold in when no such offer exists yet. A custom code cannot be edited once
made, so the tap shows exactly what Apple will be given.
"""
import re

from .client import AscError

CODE = re.compile(r"^[A-Za-z0-9]{1,64}$")
#: Apple accepts only these redemption limits for a custom code (409 UNSUPPORTED_NUMBER_OF_CODES, 8 Dec 2026).
LIMITS = (500, 1000, 1500, 2000, 2500, 5000, 7500, 10000, 15000, 20000, 25000)


def _check(p):
    if set(p) != {"app_id", "iap_id", "codes"} or not isinstance(p["codes"], list) or not p["codes"]:
        raise ValueError("ios.offer-code needs exactly app_id, iap_id and a non-empty codes list")
    for k in ("app_id", "iap_id"):
        if not isinstance(p[k], str) or not p[k].isdigit():
            raise ValueError(f"invalid {k}")
    seen = set()
    for c in p["codes"]:
        if set(c) != {"offer", "code", "limit"}:
            raise ValueError("each code needs exactly offer, code and limit")
        if not isinstance(c["offer"], str) or not 1 <= len(c["offer"].strip()) <= 64:
            raise ValueError("offer name must be 1 to 64 characters")
        if not isinstance(c["code"], str) or not CODE.match(c["code"]):
            raise ValueError(f"custom code {c['code']!r} must be 1 to 64 letters or digits")
        if c["limit"] not in LIMITS:
            raise ValueError(f"limit must be one of {', '.join(map(str, LIMITS))}")
        if c["code"].upper() in seen:
            raise ValueError(f"code {c['code']} appears twice")
        seen.add(c["code"].upper())


def _state(c, p):
    _check(p)
    app = c.get(f"/v1/apps/{p['app_id']}")["data"]["attributes"]
    iap = next((i["attributes"] for i in
                c.get(f"/v1/apps/{p['app_id']}/inAppPurchasesV2?limit=200")["data"]
                if i["id"] == p["iap_id"]), None)
    if iap is None:
        raise AscError("that purchase does not belong to this app")
    offers = {o["attributes"]["name"]: o for o in
              c.get(f"/v2/inAppPurchases/{p['iap_id']}/offerCodes?limit=200")["data"]}
    existing = {}
    for name, o in offers.items():
        for cc in c.get(f"/v1/inAppPurchaseOfferCodes/{o['id']}/customCodes?limit=200")["data"]:
            if cc["attributes"].get("active"):
                existing[cc["attributes"]["customCode"].upper()] = name
    for code in p["codes"]:
        if code["code"].upper() in existing:
            raise AscError(f"code {code['code']} is already active on offer {existing[code['code'].upper()]}")
        o = offers.get(code["offer"])
        if o and not o["attributes"].get("active"):
            raise AscError(f"offer {code['offer']} is inactive")
        if o:
            prices = c.get(f"/v1/inAppPurchaseOfferCodes/{o['id']}/prices?include=pricePoint&limit=200")["data"]
            if any((pr["relationships"].get("pricePoint") or {}).get("data") for pr in prices):
                raise AscError(f"offer {code['offer']} is not free in every territory; refusing to add a code to it")
    return app, iap, offers


def render(c, p):
    app, iap, offers = _state(c, p)
    lines = [f"Create these App Store offer codes for {app['name']}?", "",
             f"Purchase: {iap['name']} ({iap['productId']})", ""]
    for code in p["codes"]:
        where = (f"existing offer \"{code['offer']}\"" if code["offer"] in offers
                 else f"new offer \"{code['offer']}\", free in every territory, new customers only")
        lines.append(f"{code['code']}: unlocks it free, up to {code['limit']} redemptions, no expiry ({where})")
    lines += ["", "A custom code cannot be edited later, only deactivated."]
    return "\n".join(lines)


def _new_offer(c, p, name):
    avail = c.get(f"/v2/inAppPurchases/{p['iap_id']}/inAppPurchaseAvailability")["data"]["id"]
    terr = c.get(f"/v1/inAppPurchaseAvailabilities/{avail}/availableTerritories?limit=200")["data"]
    if not terr:
        raise AscError("the purchase is sold in no territory")
    prices = [{"type": "inAppPurchaseOfferPrices", "id": f"${{p{i}}}",
               "relationships": {"territory": {"data": {"type": "territories", "id": t["id"]}}}}
              for i, t in enumerate(terr)]
    body = {"data": {"type": "inAppPurchaseOfferCodes",
                     "attributes": {"name": name, "customerEligibilities": ["NON_SPENDER"]},
                     "relationships": {
                         "inAppPurchase": {"data": {"type": "inAppPurchases", "id": p["iap_id"]}},
                         "prices": {"data": [{"type": x["type"], "id": x["id"]} for x in prices]}}},
            "included": prices}
    return c.write("POST", "/v1/inAppPurchaseOfferCodes", body)["data"]["id"]


def perform(c, p):
    _, _, offers = _state(c, p)
    made = []
    for code in p["codes"]:
        oid = offers[code["offer"]]["id"] if code["offer"] in offers else None
        if oid is None:
            oid = _new_offer(c, p, code["offer"])
            offers[code["offer"]] = {"id": oid, "attributes": {"active": True}}
        r = c.write("POST", "/v1/inAppPurchaseOfferCodeCustomCodes", {"data": {
            "type": "inAppPurchaseOfferCodeCustomCodes",
            "attributes": {"customCode": code["code"], "numberOfCodes": code["limit"]},
            "relationships": {"offerCode": {"data": {"type": "inAppPurchaseOfferCodes", "id": oid}}}}})
        made.append(f"{code['code']} ({r['data']['id']})")
    return (f"Created offer codes {', '.join(c_['code'] for c_ in p['codes'])}",
            "customCodes " + ", ".join(made))
