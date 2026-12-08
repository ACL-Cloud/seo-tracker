"""Country helpers: GSC uses ISO 3166 alpha-3 (lower case); SERP APIs use alpha-2 and their own location codes."""
A3_TO_A2 = {
    "usa": "us", "gbr": "gb", "fra": "fr", "deu": "de", "esp": "es", "ita": "it", "bra": "br", "prt": "pt",
    "bel": "be", "che": "ch", "can": "ca", "nld": "nl", "pol": "pl", "rus": "ru", "ind": "in", "aus": "au",
    "mex": "mx", "arg": "ar", "tur": "tr", "ukr": "ua", "aut": "at", "irl": "ie", "mar": "ma", "dza": "dz",
    "tun": "tn", "sen": "sn", "civ": "ci", "idn": "id", "phl": "ph", "vnm": "vn", "col": "co", "chl": "cl",
}
LANG = {
    "us": "en", "gb": "en", "ca": "en", "au": "en", "ie": "en", "in": "en", "ph": "en", "fr": "fr", "be": "fr",
    "ch": "fr", "ma": "fr", "dz": "fr", "tn": "fr", "sn": "fr", "ci": "fr", "de": "de", "at": "de", "es": "es",
    "mx": "es", "ar": "es", "co": "es", "cl": "es", "it": "it", "br": "pt", "pt": "pt", "nl": "nl", "pl": "pl",
    "ru": "ru", "ua": "uk", "tr": "tr", "id": "id", "vn": "vi",
}
# Google Ads geo target ids, used by DataForSEO as location_code
LOCATION_CODE = {
    "us": 2840, "gb": 2826, "fr": 2250, "de": 2276, "es": 2724, "it": 2380, "br": 2076, "pt": 2620, "be": 2056,
    "ch": 2756, "ca": 2124, "nl": 2528, "pl": 2616, "ru": 2643, "in": 2356, "au": 2036, "mx": 2484, "ar": 2032,
    "tr": 2792, "ua": 2804, "at": 2040, "ie": 2372, "ma": 2504,
}


def a2(country: str) -> str | None:
    c = (country or "").lower()
    if len(c) == 2:
        return c
    return A3_TO_A2.get(c)


def lang_for(country: str) -> str:
    return LANG.get(a2(country) or "", "en")
