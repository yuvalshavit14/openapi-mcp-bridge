from __future__ import annotations

from pathlib import Path

import pytest

from openapi_mcp_bridge.spec import ApiSpec, load_spec

PETSTORE_SPEC = Path(__file__).resolve().parent.parent / "examples" / "petstore" / "openapi.yaml"


@pytest.fixture(scope="session")
def petstore() -> ApiSpec:
    return load_spec(PETSTORE_SPEC)
