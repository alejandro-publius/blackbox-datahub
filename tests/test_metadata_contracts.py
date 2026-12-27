"""Real SDK objects and local DuckDB, with no outgoing service requests."""

import sys
from pathlib import Path
from unittest.mock import Mock

import duckdb
import pytest

from blackbox.config import settings
from blackbox.datahub import ingest, mcp_bridge
from pipeline.generate_sources import generate
from pipeline.run import build


def test_ingest_matches_warehouse_schema_and_sql(monkeypatch, tmp_path):
    import datahub.sdk

    src, warehouse = tmp_path / "sources", tmp_path / "warehouse"
    generate("healthy", src, warehouse)
    build(src, warehouse)
    monkeypatch.setattr(settings, "warehouse_path", warehouse / "blackbox.duckdb")
    transforms = Path(__file__).resolve().parents[1] / "pipeline" / "transforms"
    monkeypatch.setattr(settings, "transforms_dir", transforms)
    client = Mock()
    monkeypatch.setattr(datahub.sdk, "DataHubClient", lambda **kw: client)
    result = ingest.ingest()
    assert len(result["datasets"]) == 8
    assert result["lineage_edges"] == 6
    assert client._graph.emit.call_count == len(ingest.OWNERS)
    datasets = [call.args[0] for call in client.entities.upsert.call_args_list]
    assert [str(ds.urn) for ds in datasets] == [ingest.dataset_urn(t) for t in ingest.TABLES]
    with duckdb.connect(str(settings.warehouse_path), read_only=True) as con:
        for table, ds in zip(ingest.TABLES, datasets, strict=True):
            names = con.sql(f"SELECT * FROM {table} LIMIT 0").columns
            assert [field.field_path for field in ds.schema] == names
    for spec, call in zip(ingest.LINEAGE, client.lineage.add_lineage.call_args_list, strict=True):
        up, down, sql, columns = spec
        assert str(call.kwargs["upstream"]) == ingest.dataset_urn(up)
        assert str(call.kwargs["downstream"]) == ingest.dataset_urn(down)
        assert call.kwargs["column_lineage"] == columns
        assert call.kwargs["transformation_text"] == (transforms / sql).read_text()


@pytest.mark.parametrize("token", ["", "fixture-gms-token"])
def test_mcp_reader_receives_only_intended_credentials(token, monkeypatch, tmp_path):
    unrelated = ("GH_TOKEN", "ANTHROPIC_API_KEY", "BLACKBOX_OPERATOR_TOKEN",
                 "GITHUB_TOKEN", "UV_INDEX_URL", "UNRELATED_SECRET")
    for name in unrelated:
        monkeypatch.setenv(name, "unrelated")
    monkeypatch.setenv("TOOLS_IS_MUTATION_ENABLED", "true")
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", "ambient")
    monkeypatch.setattr(settings, "datahub_gms_token", token)
    params = mcp_bridge._server_parameters(str(tmp_path))
    assert Path(params.cwd) == tmp_path
    assert "mcp-server-datahub==0.8.0" in params.args
    assert "--no-config" in params.args
    assert params.env["DATAHUB_GMS_URL"] == settings.datahub_gms_url
    assert params.env.get("DATAHUB_GMS_TOKEN") == (token or None)
    assert not set(unrelated).intersection(params.env)
    assert params.env["TOOLS_IS_MUTATION_ENABLED"] == "false"


def test_bridge_rejects_non_reader_tools_before_connecting(monkeypatch):
    bridge = mcp_bridge.McpBridge()
    monkeypatch.setattr(bridge, "ensure_started", lambda: pytest.fail("started a server"))
    with pytest.raises(ValueError, match="Unsupported DataHub read tool"):
        bridge.call_tool("add_tags", {})


def test_mcp_round_trip_uses_local_stdio_and_closes(monkeypatch, tmp_path):
    """Exercise the locked MCP protocol against our own inert Python process."""
    server = tmp_path / "fixture.py"
    server.write_text("""
from mcp.server import MCPServer
import os

app = MCPServer("fixture")

@app.tool()
def search(query: str) -> dict:
    if query == "error":
        raise ValueError("private server details")
    return {"query": query, "operator": os.getenv("BLACKBOX_OPERATOR_TOKEN")}

@app.tool()
def get_entities(urns: list[str]) -> list[dict[str, str]]:
    return [{"urn": urn} for urn in urns]

@app.tool()
def add_tags() -> str:
    return "should never run"

app.run()
""")
    monkeypatch.setenv("BLACKBOX_OPERATOR_TOKEN", "secret-for-operator-only")
    monkeypatch.setattr(settings, "datahub_gms_token", "")
    parameters = mcp_bridge._server_parameters
    workdirs = []

    def local_reader(cwd):
        workdirs.append(Path(cwd))
        params = parameters(cwd)
        params.command = sys.executable
        params.args = ["-I", "-B", str(server)]
        return params

    monkeypatch.setattr(mcp_bridge, "_server_parameters", local_reader)
    bridge = mcp_bridge.McpBridge()
    try:
        assert bridge.available, bridge.failure
        assert bridge.tool_names() == ["get_entities", "search"]
        assert bridge.call_tool("search", {"query": "revenue"}) == {
            "query": "revenue", "operator": None,
        }
        with pytest.raises(RuntimeError, match="search returned an error") as err:
            bridge.call_tool("search", {"query": "error"})
        assert "private server details" not in str(err.value)
        assert bridge.call_tool("get_entities", {"urns": ["one", "two"]}) == [
            {"urn": "one"}, {"urn": "two"},
        ]
    finally:
        bridge.close()
    assert len(workdirs) == 1 and not workdirs[0].exists()
    assert bridge.tool_names() == [] and bridge.failure is None
