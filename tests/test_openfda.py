"""Tests for the openFDA MCP server.

Two tiers, split by marker:

* **unit** (default) — no network. Covers the parts where the logic is ours:
  number normalization, pathway classification, category heuristics, and the
  retry/error contract in the HTTP layer, which is exercised against a stubbed
  transport rather than the live API.
* **live** (``-m live``) — hits api.fda.gov and asserts against known-good
  fixtures. These are the ones that catch openFDA changing under us.

Run::

    pytest                 # unit only (offline, fast)
    pytest -m live         # live API checks
    pytest -m ''           # everything
"""
from __future__ import annotations

import pytest
import requests

from openfda_mcp import OpenFDARequestError, OpenFDATransientError
from openfda_mcp import device, drug, http

# ---------------------------------------------------------------------------
# Unit — number handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("P230044/S001", "P230044"),   # supplement suffix stripped
        (" k203571 ", "K203571"),      # whitespace + case
        ("DEN160026", "DEN160026"),
        ("H170001", "H170001"),
        ("", ""),
    ],
)
def test_normalize_device_number(raw, expected):
    assert device.normalize_device_number(raw) == expected


@pytest.mark.parametrize(
    "number,expected",
    [
        ("K203571", "510(k)"),
        ("DEN160026", "De Novo"),      # must NOT be read as a K-number
        ("P230044", "PMA"),
        ("H170001", "HDE"),
        ("NDA021436", "Other"),
    ],
)
def test_submission_type(number, expected):
    assert device.submission_type(number) == expected


def test_den_is_not_misread_as_510k():
    """DEN is checked before K — otherwise 'DEN...' never matches its own rule."""
    assert device.submission_type("DEN160026") == "De Novo"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Cloud-based AI algorithm for lesion detection", "Device - software (SaMD / AI-ML)"),
        ("Resorbable implant for ACL repair", "Device - implant / prosthetic"),
        ("Next generation sequencing assay panel", "Device - diagnostic / IVD"),
        ("Continuous glucose monitor", "Device - monitoring / wearable"),
        ("Widget of unknown purpose", "Device - other"),
    ],
)
def test_infer_device_category(text, expected):
    assert device.infer_device_category(text) == expected


# ---------------------------------------------------------------------------
# Unit — the HTTP contract. This is the regression guard for the bug that
# motivated this layer: a transient failure MUST NOT look like a real absence.
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"results": [{"ok": True}]}

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._payload


def test_404_is_a_genuine_absence_not_an_error(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Response(404))
    assert http.request("drug/label.json", {}) is None


def test_timeout_retries_then_raises_transient(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise requests.Timeout("read timeout")

    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(http.time, "sleep", lambda s: None)  # don't actually wait

    with pytest.raises(OpenFDATransientError):
        http.request("drug/label.json", {}, retries=3)

    assert len(calls) == 3, "should retry up to `retries` times before giving up"


def test_transient_is_distinguishable_from_absence(monkeypatch):
    """The whole point: a caller must be able to tell 'not there' from 'failed'.

    Returning None for both is what let a one-off timeout get cached as a real
    miss and silently blank a record.
    """
    monkeypatch.setattr(http.time, "sleep", lambda s: None)

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Response(404))
    absent = http.request("device/510k.json", {})

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Response(503))
    with pytest.raises(OpenFDATransientError):
        http.request("device/510k.json", {})

    assert absent is None  # and the failure raised instead of returning None


def test_retryable_status_recovers(monkeypatch):
    seq = [_Response(429), _Response(200, {"results": [{"recovered": True}]})]
    monkeypatch.setattr(requests, "get", lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    body = http.request("drug/label.json", {})
    assert body["results"][0]["recovered"] is True


def test_client_error_raises_immediately(monkeypatch):
    calls = []

    def bad(*a, **k):
        calls.append(1)
        return _Response(400)

    monkeypatch.setattr(requests, "get", bad)
    with pytest.raises(OpenFDARequestError):
        http.request("drug/label.json", {})
    assert len(calls) == 1, "4xx is not retryable"


def test_api_key_is_read_at_call_time(monkeypatch):
    monkeypatch.delenv("OPENFDA_API_KEY", raising=False)
    assert http.api_key() is None
    monkeypatch.setenv("OPENFDA_API_KEY", "abc123")
    assert http.api_key() == "abc123"


def test_api_key_is_optional_and_omitted_when_unset(monkeypatch):
    seen = {}

    def capture(url, params=None, **k):
        seen.update(params or {})
        return _Response(200)

    monkeypatch.delenv("OPENFDA_API_KEY", raising=False)
    monkeypatch.setattr(requests, "get", capture)
    http.request("drug/label.json", {"search": "x"})
    assert "api_key" not in seen, "anonymous access must not send an empty key"


# ---------------------------------------------------------------------------
# Live — known-good fixtures. Skipped unless `-m live`.
# ---------------------------------------------------------------------------

pytestmark_live = pytest.mark.live


@pytest.mark.live
@pytest.mark.parametrize(
    "number,expected_class,expected_specialty",
    [
        ("K203571", "II", "Ophthalmic"),
        ("DEN160026", "II", "Immunology"),   # De Novo resolves via the 510k endpoint
        ("P230044", "III", None),            # class III; specialty not asserted
    ],
)
def test_live_device_validation(number, expected_class, expected_specialty):
    """Device coverage — absent from the original project's smoke test entirely."""
    result = device.validate_and_enrich(number)
    assert result["validated"] is True, f"{number} did not resolve against openFDA"
    assert result["device_class"] == expected_class
    if expected_specialty is not None:
        assert result["medical_specialty"] == expected_specialty


@pytest.mark.live
def test_live_hde_infers_class_iii_without_a_record():
    """HDE numbers aren't in openFDA; class III is asserted by pathway."""
    result = device.validate_and_enrich("H170001")
    assert result["validated"] is False
    assert result["device_class"] == "III"
    assert "regulatory inference" in (result["device_class_source"] or "")
    assert result["medical_specialty"] is None  # genuinely unavailable


@pytest.mark.live
@pytest.mark.parametrize(
    "app,sponsor_fragment",
    [
        ("BLA761180", "LEO PHARMA"),
        ("NDA022526", "SPROUT"),
        ("NDA203388", "GENENTECH"),
    ],
)
def test_live_drugsfda_lookup(app, sponsor_fragment):
    """The prefix-preservation fixtures. A regression here means bare-digit search."""
    body = drugsfda_lookup_results(app)
    assert body, f"{app} returned no results — is the prefix being stripped?"
    assert sponsor_fragment.lower() in body[0].get("sponsor_name", "").lower()


def drugsfda_lookup_results(app: str):
    return drug.drugsfda_lookup(app).get("results") or []


@pytest.mark.live
def test_live_resolve_drug_name():
    out = drug.resolve_drug_name("Adbry")
    assert out["n_matches"] >= 1
    assert any(m["application_number"] == "BLA761180" for m in out["matches"])
