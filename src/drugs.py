"""Generic drug ingredient normalization for RxNorm medication descriptions."""

from __future__ import annotations

import re

# Small override map for brand-only packs/devices and known source typos.
EXACT_OVERRIDES: dict[str, str] = {
    "camila 28 day pack": "norethindrone",
    "errin 28 day pack": "norethindrone",
    "jolivette 28 day pack": "norethindrone",
    "estrostep fe 28 day pack": "ethinyl estradiol / ferrous fumarate / norethindrone",
    "kyleena 19.5 mg intrauterine system": "levonorgestrel",
    "liletta 52 mg intrauterine system": "levonorgestrel",
    "mirena 52 mg intrauterine system": "levonorgestrel",
    "levora 0.15/30 28 day pack": "ethinyl estradiol / levonorgestrel",
    "natazia 28 day pack": "dienogest / estradiol valerate",
    "norinyl 1+50 28 day pack": "mestranol / norethindrone",
    "nuvaring 0.12/0.015 mg per 24hr 21 day vaginal ring": "ethinyl estradiol / etonogestrel",
    "ortho tri-cyclen 28 day pack": "ethinyl estradiol / norgestimate",
    "trinessa 28 day pack": "ethinyl estradiol / norgestimate",
    "seasonique 91 day pack": "ethinyl estradiol / levonorgestrel",
    "yaz 28 day pack": "drospirenone / ethinyl estradiol",
    "verzenio 100 mg oral tablet": "abemaciclib",
    "pulmozyme (dornase alfa)": "dornase alfa",
    "24hr nicotine transdermal patch": "nicotine",
    "vitamin b 12 5 mg/ml injectable solution": "vitamin b12",
}

# Inorganic/compound names where salt tokens are part of the active ingredient.
KEEP_SALT_NAMES: set[str] = {
    "sodium chloride",
    "calcium carbonate",
    "ferrous sulfate",
    "ferrous fumarate",
}

_SALT_SUFFIX_RE = re.compile(
    r"\s+(?:hydrochloride|hydrocholoride|hydrobromide|sodium|potassium|sulfate|"
    r"bitartrate|maleate|succinate|acetate|bromide|monohydrate|macrocrystals|"
    r"modified|porcine|human|isophane)\b",
    re.IGNORECASE,
)

_LEADING_PREFIX_RE = re.compile(
    r"^(?:(?:abuse-deterrent|nda\d+)\s+)*"
    r"(?:\d+(?:\.\d+)?\s*(?:hr|h|ml|mg|actuat|day|pack)\s+)*",
    re.IGNORECASE,
)

_STRENGTH_RE = re.compile(
    r"\s+\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)?\s*"
    r"(?:mg/ml|mg/actuat|mg/hr|mg/24hr|unt/ml|mcg/ml|g/ml|mg|mcg|g|unt|iu|ml|%)\b.*$",
    re.IGNORECASE,
)

_UNIT_RATIO_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mg|unt|mcg|g|iu)\s*/\s*(?:ml|actuat|hr|24hr|l)\b",
    re.IGNORECASE,
)

_FORM_RE = re.compile(
    r"\s+(?:extended release|delayed release|chewable|oral|injectable|prefilled|"
    r"metered dose|dry powder|transdermal|topical|mucosal|vaginal|intrauterine|"
    r"inhalant|inhalation|auto-injector|pen injector|drug implant|tablet|capsule|"
    r"injection|solution|suspension|syringe|inhaler|spray|cream|system|ring|patch|"
    r"pack)\b.*$",
    re.IGNORECASE,
)

_BRACKET_BRAND_RE = re.compile(r"\s*\[[^\]]*\]")
_PAREN_NOTE_RE = re.compile(r"\s*\([^)]*\)")
_COMBO_SPLIT_RE = re.compile(r"\s+/\s+|(?<=[A-Za-z]{4})/(?=[A-Za-z]{4})")


def _clean_single_ingredient(part: str) -> str:
    text = part.strip().lower()
    text = _BRACKET_BRAND_RE.sub("", text)
    text = _PAREN_NOTE_RE.sub("", text)
    text = _LEADING_PREFIX_RE.sub("", text)
    text = _STRENGTH_RE.sub("", text)
    text = _FORM_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;-")

    # Normalize common source modifiers/typos.
    text = text.replace("hydrocholoride", "hydrochloride")
    text = text.replace("regular insulin human", "insulin human")

    if text not in KEEP_SALT_NAMES:
        while True:
            updated = _SALT_SUFFIX_RE.sub("", text).strip()
            if updated == text or not updated:
                break
            text = updated

    if not text or not re.search(r"[a-z]", text):
        return ""
    return text


def normalize_drug_name(description: str | None) -> tuple[str, str]:
    """Return (normalized_ingredient_string, status).

    status is one of: 'parsed', 'override', 'unparsed'.
    Combination products return sorted unique ingredients joined by ' / '.
    """
    if description is None or not description.strip():
        return ("unknown", "unparsed")

    raw = re.sub(r"\s+", " ", description.strip())
    key = raw.lower()
    if key in EXACT_OVERRIDES:
        return (EXACT_OVERRIDES[key], "override")

    no_brand = _BRACKET_BRAND_RE.sub("", raw).strip()
    # Replace unit ratios like MG/ML before splitting on combo slashes.
    no_ratios = _UNIT_RATIO_RE.sub(lambda m: m.group(0).replace("/", " per "), no_brand)
    parts = _COMBO_SPLIT_RE.split(no_ratios)
    ingredients: list[str] = []
    for part in parts:
        cleaned = _clean_single_ingredient(part)
        if not cleaned:
            return (key, "unparsed")
        if cleaned not in ingredients:
            ingredients.append(cleaned)

    if not ingredients:
        return (key, "unparsed")

    return (" / ".join(sorted(ingredients)), "parsed")
