"""FastMCP server exposing openFDA drug and device regulatory metadata.

Seven tools: four over ``/drug/*`` (CDER, CBER) and three over ``/device/*``
(CDRH). The device tools exist because openFDA's device half is a genuinely
different API from its drug half, and resolving a device number to a risk class
takes a three-hop chain that is easy to get wrong.

Run as an MCP subprocess; see the README for client configuration.
"""
from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .device import (
    classify_product_code,
    lookup_device,
    validate_and_enrich,
)
from .drug import (
    SCREEN_TERMS,
    drugsfda_lookup,
    label_search,
    resolve_drug_name,
    sweep_candidates,
)

mcp = FastMCP("openfda")


# --------------------------------------------------------------------------
# Drug tools (CDER / CBER)
# --------------------------------------------------------------------------

@mcp.tool()
def search_drug_label(
    term: str,
    section: str | None = None,
    limit: int = 100,
    skip: int = 0,
) -> dict[str, Any]:
    """Search openFDA drug labels (SPL) for a term.

    Args:
        term: Search term. Quote multi-word phrases, e.g. '"natural history"'.
        section: Optional SPL section to scope to (e.g. "clinical_studies").
            Defaults to searching the RWE-relevant sections together.
        limit: Max results per page (1-1000, default 100).
        skip: Pagination offset.

    Returns:
        openFDA's parsed response. The 'results' array holds label records, each
        with an 'openfda' metadata block plus the text of matching sections.
    """
    return label_search(term=term, section=section, limit=limit, skip=skip)


@mcp.tool()
def lookup_drugsfda_application(application_number: str) -> dict[str, Any]:
    """Fetch Drugs@FDA application metadata for an NDA/BLA/ANDA number.

    Args:
        application_number: The number WITH its prefix ("NDA021436",
            "BLA761180"). Case-insensitive. A bare digit string will not match —
            Drugs@FDA stores the prefix as part of the value.

    Returns:
        Parsed JSON with sponsor_name, application_type, products and submission
        history. Empty 'results' if not found — note that CBER products
        (vaccines, cell and gene therapy) are frequently absent by design.
    """
    return drugsfda_lookup(application_number)


@mcp.tool()
def resolve_drug_to_application(drug_name: str, limit: int = 10) -> dict[str, Any]:
    """Resolve a brand or generic drug name to its NDA/BLA application number(s).

    Bridges drug-name-only sources (registry inventories, product lists) to FDA
    regulatory metadata. Searches the brand and generic name fields directly
    rather than label prose, so another product merely *mentioning* this drug
    does not produce a false match.

    Args:
        drug_name: Brand or generic name, e.g. "Adbry" or "tralokinumab".
        limit: Max label records to aggregate (default 10).

    Returns:
        {query, n_matches, matches[]} where each match carries
        application_number plus the brand/generic/manufacturer/route metadata
        aggregated across every label under that application.
    """
    return resolve_drug_name(drug_name, limit=limit)


@mcp.tool()
def screen_for_rwe_signals(
    extra_terms: list[str] | None = None,
    limit_per_term: int = 200,
) -> list[dict[str, Any]]:
    """EXPERIMENTAL. Sweep drug labels for registry / real-world-evidence signals.

    Searches the label corpus for terms suggesting registry, natural-history or
    other real-world evidence, then aggregates hits by application number with
    snippets showing where each term matched.

    **This tool is unvalidated and has a known false-positive problem.** It has
    no ground-truth oracle, and below the strongest hits the results are
    dominated by applications whose labels use "registry" in an unrelated sense.
    Its output is a candidate list for human review — not a finding, and not a
    count you should report.

    Args:
        extra_terms: Additional quoted terms to add to the default screen.
        limit_per_term: Max label records per term (default 200).

    Returns:
        Candidate records with application_number, names, matched_terms and
        matched_sections. A term whose request failed is reported in
        'incomplete_sweep_terms' rather than silently reducing coverage.

    Note:
        Multi-request: 8+ HTTP calls for the default term list. Slower without
        an API key because of rate limiting.
    """
    return sweep_candidates(
        terms=SCREEN_TERMS + (extra_terms or []), limit_per_term=limit_per_term
    )


# --------------------------------------------------------------------------
# Device tools (CDRH)
# --------------------------------------------------------------------------

@mcp.tool()
def lookup_device_submission(number: str) -> dict[str, Any]:
    """Look up a CDRH device submission by its number.

    Handles all four device pathways: 510(k) K-numbers ("K203571"), De Novo
    grants ("DEN160026" — stored in the 510(k) endpoint, not a separate one),
    PMA P-numbers ("P230044"), and HDE H-numbers. Supplement suffixes
    ("P230044/S001") are stripped before lookup.

    Args:
        number: Device number with prefix. Case-insensitive.

    Returns:
        The openFDA device record (applicant, device_name/trade_name,
        product_code, decision_date, ...) plus an '_endpoint' marker naming the
        endpoint that matched, or {"found": false} if openFDA has no record.
        Note HDE numbers are not carried by openFDA at all.
    """
    rec = lookup_device(number)
    return rec if rec else {"found": False, "number": number}


@mcp.tool()
def classify_device_product_code(product_code: str) -> dict[str, Any]:
    """Resolve a CDRH product code to its device class and medical specialty.

    Args:
        product_code: The 3-letter CDRH product code, e.g. "HQD", "SDQ".

    Returns:
        {device_class: 'I'|'II'|'III', medical_specialty, device_name_generic}.
        Values are None when the code is not found.
    """
    return classify_product_code(product_code)


@mcp.tool()
def validate_device_application(number: str) -> dict[str, Any]:
    """Validate a device number and derive class, specialty and category in one call.

    Chains lookup_device_submission -> classify_device_product_code, which is
    the full three-hop resolution: number -> product_code -> classification.

    Args:
        number: Device number with prefix (K/DEN/P/H). Case-insensitive.

    Returns:
        Flat dict with number, submission_type, validated, applicant,
        device_name, product_code, decision_date, device_class,
        medical_specialty, intended_use, product_category. 'validated' is False
        when openFDA has no record; for HDE numbers device_class is still
        reported as III by regulatory inference (HDE is a PMA-class pathway),
        with device_class_source saying so. 'product_category' is always a
        heuristic — device_class and medical_specialty are the authoritative
        axes.
    """
    return validate_and_enrich(number)


def main() -> None:
    """Console entry point (``openfda-mcp``)."""
    mcp.run()


if __name__ == "__main__":
    main()
