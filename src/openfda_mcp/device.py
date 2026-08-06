"""openFDA device-endpoint helpers (CDRH).

Endpoints used, all under ``https://api.fda.gov/device/``:

* ``510k``           — ``k_number`` → applicant, device_name, product_code, decision_date.
* ``pma``            — ``pma_number`` → applicant, trade_name, product_code, decision_date.
* ``classification`` — ``product_code`` → device_class (I/II/III), medical_specialty.

Two things here are not obvious from FDA's documentation and were established
empirically:

1. **De Novo grants (``DEN######``) live in the 510(k) endpoint**, in the
   ``k_number`` field. There is no separate De Novo endpoint, and looking for
   one leads you to conclude — wrongly — that De Novo numbers are unresolvable.
2. **HDE numbers (``H######``) are not carried by either endpoint.** No product
   code is retrievable, so no classification lookup is possible. HDE is by
   definition the pathway for devices that would otherwise require a PMA, i.e.
   class III, so the class is assertable by regulatory inference even though
   the medical specialty genuinely is not.
"""
from __future__ import annotations

import re
from typing import Any

from .http import first_result

__all__ = [
    "normalize_device_number",
    "submission_type",
    "lookup_device",
    "classify_product_code",
    "infer_device_category",
    "validate_and_enrich",
]


def normalize_device_number(number: str) -> str:
    """Strip supplement suffix and whitespace: ``'P230044/S001'`` → ``'P230044'``."""
    return re.split(r"[/\s]", (number or "").strip())[0].upper()


def submission_type(number: str) -> str:
    """Classify a device number by its prefix into an FDA submission pathway."""
    n = normalize_device_number(number)
    if n.startswith("DEN"):
        return "De Novo"
    if n.startswith("K"):
        return "510(k)"
    if n.startswith("P"):
        return "PMA"
    if n.startswith("H"):
        return "HDE"
    return "Other"


def lookup_device(number: str) -> dict[str, Any] | None:
    """Look up a device submission by K/DEN/P/H number.

    Returns the raw openFDA record with an ``_endpoint`` marker naming the
    endpoint that matched, or ``None`` if openFDA has no such record.

    Raises:
        OpenFDATransientError: openFDA was unreachable. Distinct from ``None``,
            which means "looked, genuinely not there".
    """
    n = normalize_device_number(number)
    # P and H numbers are PMA-shaped, so try that endpoint first; everything
    # else (including De Novo) is far more likely to be in 510k.
    order = ["pma", "510k"] if n.startswith(("P", "H")) else ["510k", "pma"]

    for endpoint in order:
        field = "k_number" if endpoint == "510k" else "pma_number"
        rec = first_result(
            f"device/{endpoint}.json", {"search": f'{field}:"{n}"', "limit": 1}
        )
        if rec:
            rec = dict(rec)
            rec["_endpoint"] = endpoint
            return rec
    return None


def classify_product_code(product_code: str) -> dict[str, Any]:
    """Resolve a CDRH product code to ``{device_class, medical_specialty}``.

    ``device_class`` is normalized from openFDA's numeric strings to the roman
    numerals FDA itself publishes (``1`` → ``I``). Values that are neither
    (openFDA carries a few) pass through unchanged rather than being dropped.
    """
    empty = {"device_class": None, "medical_specialty": None, "device_name_generic": None}
    if not product_code:
        return empty

    c = first_result(
        "device/classification.json",
        {"search": f'product_code:"{product_code}"', "limit": 1},
    )
    if not c:
        return empty

    raw = c.get("device_class")
    device_class = {"1": "I", "2": "II", "3": "III"}.get(str(raw), raw)
    return {
        "device_class": device_class,
        "medical_specialty": (
            c.get("medical_specialty_description") or c.get("medical_specialty")
        ),
        "device_name_generic": c.get("device_name"),
    }


# Keyword heuristics for a coarse product category. Deliberately a heuristic and
# reported as one: `device_class` and `medical_specialty` come from FDA's own
# classification database and are the authoritative axes. Order matters — the
# first pattern that matches wins, so the more specific categories come first.
CATEGORY_RULES: list[tuple[str, str]] = [
    (
        r"software|algorithm|machine learning|artificial intelligence|\bAI\b|analytic|"
        r"cloud|notification|prediction|mobile app|clinical decision",
        "Device - software (SaMD / AI-ML)",
    ),
    (
        r"implant|prosth|stent|graft|\blens\b|valve|scaffold|\bcoil\b",
        "Device - implant / prosthetic",
    ),
    (
        r"assay|reagent|\btest\b|diagnostic|panel|sequenc|genome|genetic|in vitro|"
        r"\bIVD\b|detection|biomarker|next generation sequenc",
        "Device - diagnostic / IVD",
    ),
    (
        r"imaging|\bMRI\b|\bCT\b|ultrasound|x-ray|radiograph|tomograph|angiograph",
        "Device - imaging",
    ),
    (r"monitor|wearable|sensor|holter|continuous glucose", "Device - monitoring / wearable"),
    (
        r"catheter|ablation|balloon|dilat|surg|therap|stimulat|\bpump\b|prosthesis|"
        r"defibrillat|pacemaker",
        "Device - therapeutic / interventional",
    ),
]


def infer_device_category(*texts: str) -> str:
    """Best-effort product category from device name text. Always heuristic."""
    blob = " ".join(t for t in texts if t)
    for pattern, category in CATEGORY_RULES:
        if re.search(pattern, blob, flags=re.IGNORECASE):
            return category
    return "Device - other"


def validate_and_enrich(number: str) -> dict[str, Any]:
    """Validate a device number and derive class, specialty and category in one call.

    Chains :func:`lookup_device` → :func:`classify_product_code`. Returns a flat
    dict; ``validated`` is False when openFDA has no matching record.
    """
    stype = submission_type(number)
    rec = lookup_device(number)

    if not rec:
        return {
            "number": number,
            "submission_type": stype,
            "validated": False,
            # See the module docstring: HDE implies class III by pathway.
            "device_class": "III" if stype == "HDE" else None,
            "device_class_source": (
                "HDE pathway (regulatory inference)" if stype == "HDE" else None
            ),
            "medical_specialty": None,
            "intended_use": None,
            "product_category": "Device - other",
            "category_is_heuristic": True,
        }

    product_code = rec.get("product_code")
    cls = classify_product_code(product_code)
    device_name = rec.get("device_name") or rec.get("trade_name") or ""
    generic = rec.get("generic_name") or cls.get("device_name_generic") or ""

    return {
        "number": number,
        "submission_type": stype,
        "validated": True,
        "endpoint": rec.get("_endpoint"),
        "applicant": rec.get("applicant"),
        "device_name": device_name,
        "product_code": product_code,
        "decision_date": rec.get("decision_date"),
        "device_class": cls["device_class"],
        "medical_specialty": cls["medical_specialty"],
        # FDA's classification generic device-type name is the closest structured
        # analogue of an "intended use" statement for a device. The specific
        # indications-for-use text lives in the device summary PDF, not openFDA.
        "intended_use": cls.get("device_name_generic"),
        "product_category": infer_device_category(device_name, generic),
        "category_is_heuristic": True,
    }
