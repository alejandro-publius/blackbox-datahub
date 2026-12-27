"""Local setup never needs a real token or a running service in tests."""

import os
import stat
from unittest.mock import Mock

import pytest
from dotenv import dotenv_values

from blackbox.datahub import quickstart


@pytest.fixture
def local(monkeypatch, tmp_path):
    from datahub.cli import cli_utils

    for key in list(os.environ):
        if key.upper() in {"DATAHUB_GMS_TOKEN", "DATAHUB_GMS_URL", "DATAHUB_FRONTEND_URL"}:
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    wait = Mock()
    token = Mock(return_value=("test", "synthetic-local-value"))
    monkeypatch.setattr(quickstart, "_wait", wait)
    monkeypatch.setattr(cli_utils, "generate_access_token", token)
    return tmp_path / ".env", wait, token


@pytest.mark.parametrize("existing", [False, True])
def test_configure_only_writes_private_demo_settings(existing, local):
    path, wait, token = local
    profile = path.parent / ".datahubenv"
    profile.write_text("unrelated CLI configuration")
    if existing:
        path.write_text("BLACKBOX_CREATE_PR=false\nDATAHUB_GMS_TOKEN=old\n")
        path.chmod(0o644)
    quickstart.configure(path)
    values = dotenv_values(path)
    assert values["DATAHUB_GMS_TOKEN"] == "synthetic-local-value"
    assert values["DATAHUB_GMS_URL"] == token.call_args.kwargs["gms_url"] == "http://localhost:8080"
    if existing:
        assert values["BLACKBOX_CREATE_PR"] == "false"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert profile.read_text() == "unrelated CLI configuration"
    assert wait.call_count == 2


@pytest.mark.parametrize("conflict", ["file", "export", "token", "frontend", "link"])
def test_conflicting_destination_or_token_stops_before_network(conflict, local, monkeypatch):
    path, wait, token = local
    if conflict == "file":
        path.write_text("DATAHUB_GMS_URL=https://other.invalid\n")
    elif conflict == "export":
        monkeypatch.setenv("DATAHUB_GMS_URL", "https://other.invalid")
    elif conflict == "token":
        monkeypatch.setenv("DATAHUB_GMS_TOKEN", "stale")
    elif conflict == "frontend":
        monkeypatch.setenv("DATAHUB_FRONTEND_URL", "https://other.invalid")
    else:
        path.symlink_to(path.parent / "outside")
    with pytest.raises(ValueError):
        quickstart.configure(path)
    wait.assert_not_called()
    token.assert_not_called()
