from __future__ import annotations

from pathlib import Path

import pytest
from fake_upstream import FakeUpstream

from openapi_mcp_bridge.jsonlog import logger
from openapi_mcp_bridge.spec import ApiSpec, load_spec

PETSTORE_SPEC = Path(__file__).resolve().parent.parent / "examples" / "petstore" / "openapi.yaml"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _reset_logging():
    yield
    logger.handlers.clear()
    logger.propagate = True


@pytest.fixture(scope="session")
def petstore() -> ApiSpec:
    return load_spec(PETSTORE_SPEC)


@pytest.fixture
def upstream():
    server = FakeUpstream()
    server.start()
    yield server
    server.stop()
