from pathlib import Path

import pytest

from openapi_mcp_bridge.cli import main
from openapi_mcp_bridge.config import ConfigError, load_config, parse_config

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "petstore"
PETSTORE_SPEC = EXAMPLE / "openapi.yaml"
PETSTORE_CONFIG = EXAMPLE / "bridge.yaml"


def test_example_config_loads():
    cfg = load_config(PETSTORE_CONFIG)
    assert cfg.base_url == "https://petstore3.swagger.io/api/v3"
    assert "getPetById" in cfg.allow
    assert cfg.auth.type == "api_key"
    assert cfg.auth.header_name() == "api_key"
    assert cfg.retries.max_attempts == 3


def test_defaults():
    cfg = parse_config({"allow": ["getPetById"]})
    assert cfg.read_only is False
    assert cfg.auth.type == "none"
    assert cfg.auth.headers() == {}
    assert cfg.limits.timeout_seconds == 15.0


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"read_onyl": True}, "unknown config key"),
        ({"limits": {"timeout": 5}}, r"limits\.timeout"),
        ({"read_only": "yes"}, "read_only: must be true or false"),
        ({"auth": {"type": "basic"}}, "auth.type"),
        ({"auth": {"type": "bearer"}}, "auth.env: required"),
        ({"retries": {"max_attempts": 0}}, "at least 1"),
        ({"limits": {"timeout_seconds": "soon"}}, "invalid value"),
        ({"base_url": "petstore.example"}, "absolute"),
        ({"allow": "getPetById"}, "must be a list"),
    ],
)
def test_invalid_config_is_rejected(raw, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(raw)


def test_auth_secret_comes_from_env(monkeypatch):
    cfg = parse_config({"auth": {"type": "bearer", "env": "MY_TOKEN"}})
    monkeypatch.delenv("MY_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="MY_TOKEN is not set"):
        cfg.auth.headers()
    monkeypatch.setenv("MY_TOKEN", "abc123")
    assert cfg.auth.headers() == {"Authorization": "Bearer abc123"}


def test_cli_tools_command(monkeypatch, capsys):
    monkeypatch.setenv("PETSTORE_API_KEY", "special-key")
    args = ["tools", "--spec", str(PETSTORE_SPEC), "--config", str(PETSTORE_CONFIG)]
    assert main([*args, "--read-only"]) == 0
    out = capsys.readouterr().out
    assert "read_only: true" in out
    assert "getPetById" in out
    assert "addPet" not in out


def test_cli_reports_config_errors(tmp_path, capsys):
    bad = tmp_path / "bridge.yaml"
    bad.write_text("allow: [nope]\nbase_url: https://api.example.com\n")
    assert main(["tools", "--spec", str(PETSTORE_SPEC), "--config", str(bad)]) == 2
    assert "match no operation in the spec: nope" in capsys.readouterr().err
