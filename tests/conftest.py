"""Shared fixtures: schema-valid HFX documents and a fake HTTP opener (no network)."""

from __future__ import annotations

import copy
import io
from typing import Any

import pytest

from hfx_tools.remote import FetchOptions

VALID_METADATA: dict[str, Any] = {
    "outputResolution": [{"locus": "A", "resolution": "g"}],
    "hfeMethod": {"method": "EM", "parameters": []},
    "cohortDescription": {
        "species": "Homo sapiens",
        "cohortSize": 2,
        "population": [{"name": "TEST", "geoLocation": {"ISO3166": "US"}, "populationSize": 2}],
    },
    "nomenclatureUsed": {"database": "IPD-IMGT/HLA", "version": "3.57.0"},
    "frequencyLocation": "inline",
}


@pytest.fixture
def valid_doc() -> dict[str, Any]:
    """A minimal schema-valid inline HFX document (a fresh copy per test)."""
    doc: dict[str, Any] = {
        "version": "0.1.1",
        "metadata": copy.deepcopy(VALID_METADATA),
        "frequencyData": [
            {"haplotype": "A*01:01", "frequency": 0.6},
            {"haplotype": "A*02:01", "frequency": 0.4},
        ],
    }
    return doc


class FakeResponse(io.BytesIO):
    """Minimal urlopen() response: context manager with ``headers`` and ``read``."""

    def __init__(self, body: bytes, content_length: int | None = None):
        super().__init__(body)
        length = len(body) if content_length is None else content_length
        self.headers = {"Content-Length": str(length)}


class Short:
    """A response whose body is shorter than the Content-Length it advertises."""

    def __init__(self, body: bytes, claimed_length: int):
        self.body = body
        self.claimed_length = claimed_length


class FakeOpener:
    """Scripted replacement for ``urllib.request.urlopen``.

    Each call consumes the next item of ``script``: a ``bytes`` body, a
    ``Short`` response, or an exception instance to raise.
    """

    def __init__(self, *script: Any):
        self.script = list(script)
        self.calls = 0

    def __call__(self, request: Any, timeout: float | None = None) -> FakeResponse:
        self.calls += 1
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, Short):
            return FakeResponse(item.body, item.claimed_length)
        return FakeResponse(item)


@pytest.fixture
def fetch_options(tmp_path):
    """Factory for FetchOptions with an isolated cache, no sleeping and a fake opener."""

    def make(opener: Any, **kwargs: Any) -> FetchOptions:
        kwargs.setdefault("cache_dir", tmp_path / "cache")
        kwargs.setdefault("backoff", 0.0)
        return FetchOptions(opener=opener, **kwargs)

    return make
