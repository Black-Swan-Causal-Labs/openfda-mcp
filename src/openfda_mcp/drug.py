"""openFDA drug-endpoint helpers (CDER / CBER).

Endpoints used, under ``https://api.fda.gov/drug/``:

* ``label``     — SPL label text, searchable per section, with an ``openfda``
                  metadata block (brand_name, generic_name, application_number).
* ``drugsfda``  — Drugs@FDA application records: sponsor, type, products,
                  submission history.

Two gotchas worth knowing before you use these:

1. **Drugs@FDA stores ``application_number`` WITH its prefix** (``BLA761180``,
   not ``761180``). Stripping the prefix before searching returns nothing, with
   no error — it just looks like the application doesn't exist.
2. **Drugs@FDA is CDER-centric by design.** Vaccines and other CBER-regulated
   products (allergenics, cell and gene therapy) live in a separate FDA
   tracking system that openFDA does not fully mirror. An empty result for a
   CBER product is a coverage gap, not a bug, and is not fixable here.
"""
from __future__ import annotations

import time
from typing import Any

from .http import OpenFDAError, request

__all__ = [
    "LABEL_SECTIONS",
    "SCREEN_TERMS",
    "label_search",
    "drugsfda_lookup",
    "resolve_drug_name",
    "sweep_candidates",
]

# SPL sections most likely to describe registry / natural-history evidence.
LABEL_SECTIONS = [
    "clinical_studies",
    "clinical_pharmacology",
    "postmarketing_studies",
    "use_in_specific_populations",
    "warnings_and_cautions",
    "boxed_warning",
    "indications_and_usage",
]

# Default screen terms. Deliberately broad: this is a recall-oriented sweep whose
# output is meant to be filtered, not consumed directly. See the note on
# `sweep_candidates` about false positives.
SCREEN_TERMS = [
    '"registry"',
    '"natural history"',
    '"real-world data"',
    '"real-world evidence"',
    '"observational study"',
    '"non-interventional"',
    '"externally controlled"',
    '"external control"',
]


def label_search(
    term: str,
    section: str | None = None,
    limit: int = 100,
    skip: int = 0,
) -> dict[str, Any]:
    """Search openFDA drug labels for ``term``, optionally scoped to one section.

    With no ``section``, searches across :data:`LABEL_SECTIONS` with an OR.
    Returns openFDA's parsed response; an absent result set comes back as an
    empty ``results`` array rather than ``None``, so callers can treat the shape
    uniformly.
    """
    query = f"{section}:{term}" if section else " OR ".join(
        f"{s}:{term}" for s in LABEL_SECTIONS
    )
    body = request(
        "drug/label.json",
        {"search": query, "limit": min(limit, 1000), "skip": skip},
    )
    return body or {"results": [], "meta": {"total": 0, "note": "No results"}}


def drugsfda_lookup(application_number: str) -> dict[str, Any]:
    """Fetch the Drugs@FDA record for an NDA/BLA/ANDA number.

    The prefix is required and preserved (see the module docstring); case is
    normalized for you, so ``bla761180`` works.
    """
    app = (application_number or "").strip().upper()
    body = request(
        "drug/drugsfda.json",
        {"search": f'application_number:"{app}"', "limit": 1},
    )
    return body or {"results": [], "meta": {"note": "Not found"}}


def resolve_drug_name(drug_name: str, limit: int = 10) -> dict[str, Any]:
    """Resolve a brand or generic drug name to its NDA/BLA application number(s).

    Queries ``openfda.brand_name`` and ``openfda.generic_name`` together, then
    aggregates the metadata of every matching label by application number.

    This is intentionally **not** ``label_search(term=drug_name)``: that searches
    section prose and produces false hits wherever one drug's label happens to
    mention another drug by name.
    """
    name = (drug_name or "").strip().strip('"')
    query = f'openfda.brand_name:"{name}" OR openfda.generic_name:"{name}"'
    body = request("drug/label.json", {"search": query, "limit": min(limit, 100)})

    if not body:
        return {"query": name, "n_matches": 0, "matches": [], "note": "No results"}

    fields = ("brand_name", "generic_name", "manufacturer_name", "product_type", "route")
    applications: dict[str, dict[str, set[str]]] = {}

    for hit in body.get("results", []):
        ofda = hit.get("openfda", {})
        for app in ofda.get("application_number") or []:
            entry = applications.setdefault(app, {f: set() for f in fields})
            for f in fields:
                entry[f].update(ofda.get(f) or [])

    matches = [
        {
            "application_number": app,
            "brand_names": sorted(e["brand_name"]),
            "generic_names": sorted(e["generic_name"]),
            "manufacturer_names": sorted(e["manufacturer_name"]),
            "product_types": sorted(e["product_type"]),
            "route": sorted(e["route"]),
        }
        for app, e in applications.items()
    ]
    return {"query": name, "n_matches": len(matches), "matches": matches}


def sweep_candidates(
    terms: list[str] | None = None,
    limit_per_term: int = 200,
    throttle: float = 0.3,
) -> list[dict[str, Any]]:
    """Run the screen terms across the label corpus and aggregate by application.

    Returns one record per unique application number, carrying which terms
    matched and a short snippet per matching section.

    .. warning::
       **This is an unvalidated discovery sweep.** It has no ground-truth oracle
       and a known false-positive problem: below the strongest hits, results are
       dominated by generic applications whose labels contain the bare word
       "registry" in an unrelated sense. Treat the output as candidates for
       review, never as a finding. Establishing recall against a held-out set of
       known cases is an open problem, not something this function claims.

    A transient failure on one term is logged into the result rather than
    aborting the sweep, so a partial network problem degrades coverage instead
    of losing everything — but the caller can see which terms failed.
    """
    terms = terms or SCREEN_TERMS
    candidates: dict[str, dict[str, Any]] = {}
    failed: list[str] = []

    for term in terms:
        try:
            resp = label_search(term=term, limit=limit_per_term)
        except OpenFDAError:
            failed.append(term)
            continue

        for hit in resp.get("results", []):
            ofda = hit.get("openfda", {})
            for app in ofda.get("application_number") or []:
                rec = candidates.setdefault(
                    app,
                    {
                        "application_number": app,
                        "brand_names": ofda.get("brand_name", []),
                        "generic_names": ofda.get("generic_name", []),
                        "manufacturer": ofda.get("manufacturer_name", []),
                        "matched_terms": set(),
                        "matched_sections": {},
                    },
                )
                rec["matched_terms"].add(term)

                bare = term.strip('"')
                for section in LABEL_SECTIONS:
                    sec = hit.get(section)
                    if not sec:
                        continue
                    text = " ".join(sec) if isinstance(sec, list) else str(sec)
                    idx = text.lower().find(bare.lower())
                    if idx >= 0:
                        snippet = text[max(0, idx - 80): idx + 200].replace("\n", " ")
                        rec["matched_sections"].setdefault(section, []).append(
                            {"term": bare, "snippet": f"...{snippet}..."}
                        )

        if throttle:
            time.sleep(throttle)  # courtesy throttle; openFDA is a free service

    out = []
    for rec in candidates.values():
        rec["matched_terms"] = sorted(rec["matched_terms"])
        if failed:
            rec["incomplete_sweep_terms"] = failed
        out.append(rec)
    return out
