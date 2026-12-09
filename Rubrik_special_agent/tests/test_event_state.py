"""Verify Rubrik event cursors remain isolated across querying hosts and clusters."""

# ruff: noqa: S101

import io
from argparse import Namespace
from datetime import UTC, date, datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from cmk_addons.rubrik_agent.agent_based.rubrik_cluster_system_status import (
    parse_rubrik_single,
)


@pytest.fixture
def agent_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load the executable agent without running its main function."""
    source = Path(__file__).resolve().parents[1] / "lib/python3/cmk_addons/rubrik_agent/libexec/agent_rubrik"
    spec = spec_from_loader("rubrik_event_state_test", SourceFileLoader("rubrik_event_state_test", str(source)))
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "tmp_dir", tmp_path)
    return module


def _api(module: ModuleType, hostname: str | None, cluster: str) -> Any:  # noqa: ANN401 - executable loaded dynamically
    api = module.RubrikRscApi(
        hostname=hostname,
        client_id="test",
        client_secret="test",  # noqa: S106 - dummy credential, no network requests
        access_token_uri="https://example.invalid/api/client_token",  # noqa: S106 - dummy endpoint
    )
    api.session.close()
    api.selected_cluster = {"id": cluster}
    return api


def _timestamp(hour: str) -> str:
    return f"{date.today().isoformat()}T{hour}:00:00.000Z"


def test_querying_hosts_have_independent_state(agent_module: ModuleType) -> None:
    """Two querying hosts must not share a cursor for the same cluster."""
    first = _api(agent_module, "host-a", "cluster-a")
    second = _api(agent_module, "host-b", "cluster-a")
    first.save_last_check(_timestamp("10"), {"id": "event-a"})
    assert second.get_last_check()[0] == {}
    second.save_last_check(_timestamp("11"), {"id": "event-b"})
    assert first.get_last_check() == ({"id": "event-a"}, _timestamp("10"))
    assert second.get_last_check() == ({"id": "event-b"}, _timestamp("11"))
    assert first.last_time_file != second.last_time_file


def test_saas_cluster_switch_restores_each_cursor(
    agent_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reuse one API object without carrying a cursor to the next SaaS cluster."""
    api = _api(agent_module, "saas-host", "cluster-a")
    monkeypatch.setattr(api, "list_clusters", lambda filters: [{"id": filters["id"][0]}])
    api.save_last_check(_timestamp("10"), {"id": "event-a"})
    first_path = api.last_time_file
    api.overwrite_cluster("Cluster B", "cluster-b")
    api.resolve_cluster()
    assert api.last_time_file != first_path
    assert api.get_last_check()[0] == {}
    api.save_last_check(_timestamp("11"), {"id": "event-b"})
    api.overwrite_cluster("Renamed Cluster A", "cluster-a")
    api.resolve_cluster()
    assert api.last_time_file == first_path
    assert api.get_last_check() == ({"id": "event-a"}, _timestamp("10"))
    api.overwrite_cluster("Cluster B", "cluster-b")
    api.resolve_cluster()
    assert api.get_last_check() == ({"id": "event-b"}, _timestamp("11"))


def test_event_requests_use_the_selected_cluster_cursor(
    agent_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feed GraphQL the cursor belonging to its cluster filter."""
    api = _api(agent_module, "host-a", "cluster-a")
    api.save_last_check(_timestamp("10"), {"id": "event-a"})
    api.selected_cluster = {"id": "cluster-b"}
    api.save_last_check(_timestamp("11"), {"id": "event-b"})
    requests = []

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        requests.append(variables["filters"])
        return {"activitySeriesConnection": {"edges": []}}

    monkeypatch.setattr(api, "graphql", graphql)
    for cluster in ["cluster-a", "cluster-b"]:
        api.selected_cluster = {"id": cluster}
        assert api.get_cluster_events(None, ["WARNING"], None, None) == []
    assert [(request["clusterId"], request["lastUpdatedTimeGt"]) for request in requests] == [
        ("cluster-a", _timestamp("10")),
        ("cluster-b", _timestamp("11")),
    ]


def test_new_instances_resume_saved_state(agent_module: ModuleType) -> None:
    """Keep state across agent runs and cluster name changes using the UUID."""
    api = _api(agent_module, "host-a", "cluster-a")
    api.save_last_check(_timestamp("10"), {"id": "event-a"})
    restarted = _api(agent_module, "host-a", "cluster-a")
    restarted.selected_cluster["name"] = "Renamed cluster"
    assert restarted.get_last_check() == ({"id": "event-a"}, _timestamp("10"))


@pytest.mark.parametrize("hostname", [None, "../node/..", "node.example.com"])
def test_state_paths_remain_inside_agent_directory(
    agent_module: ModuleType,
    hostname: str | None,
) -> None:
    """Handle optional hostnames and encode path separators in identifiers."""
    api = _api(agent_module, hostname, "../../cluster")
    root = agent_module.tmp_dir / "agents/agent_rubrik"
    assert api.last_time_file.resolve().is_relative_to(root.resolve())
    api.save_last_check(_timestamp("10"), {"id": "event-a"})
    assert api.get_last_check() == ({"id": "event-a"}, _timestamp("10"))


def test_ambiguous_legacy_state_is_not_reused(agent_module: ModuleType) -> None:
    """Do not carry a shared cursor of unknown origin into a cluster namespace."""
    legacy = agent_module.tmp_dir / "agents/agent_rubrik/{self.hostname}"
    legacy.mkdir(parents=True)
    (legacy / "last_time.txt").write_text(_timestamp("10"))
    (legacy / "last_checked.txt").write_text('{"id": "ambiguous-event"}')
    api = _api(agent_module, "host-a", "cluster-a")
    assert api.get_last_check()[0] == {}
    assert api.last_time_file.parent != legacy


def test_node_sections_share_normalized_id(
    agent_module: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep status, disk and health on one host even when its DNS name differs."""
    api = Namespace(
        get_cluster_nodes_status=lambda: [{"id": "cluster:::NODE01"}],
        get_cluster_disk_status=lambda: [{"nodeId": "cluster:::NODE01"}],
        get_cluster_node_hardware_health=lambda: [{"id": "cluster:::NODE01", "hostname": "node01.example.com"}],
    )
    agent_module.resolve_sections(
        Namespace(sections=["node_status", "node_disk_status", "node_hardware_health"], piggyback_hostname_translation=False), api,
    )
    hosts = [line for line in capsys.readouterr().out.splitlines() if line.startswith("<<<<") and line != "<<<<>>>>"]
    assert hosts == ["<<<<NODE01>>>>"] * 3


@pytest.mark.parametrize(
    "event",
    [
        {"message": None, "severity": None},
        {"message": {"nodes": None}, "severity": None},
        {"message": {"nodes": [None, {"message": None}, {"message": "text"}]}, "severity": None},
        {"message": {"nodes": [{"message": "text"}]}, "severity": "WARNING"},
    ],
)
def test_nullable_event_output(
    agent_module: ModuleType,
    event: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Null event connections, nodes, severity and messages must not abort output."""
    api = Namespace(cluster_name="test", get_cluster_events=lambda *args: [event])
    args = Namespace(
        sections=["cluster_event_logwatch"], event_lastactivitytype=None,
        event_severity=None, event_lastactivitystatus=None, event_objecttype=None,
    )
    agent_module.resolve_cluster_section(args, api)
    output = capsys.readouterr().out
    assert output.endswith("<<<<>>>>\n")
    assert "None" not in output
    if event.get("severity") == "WARNING":
        assert "W text" in output
    elif "text" in str(event):
        assert "u text" in output


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-10-12T11:00:00Z",
        "2026-10-12T11:00:00.000Z",
        "2026-10-12T11:00:00.000000+00:00",
        "2026-10-12T13:00:00+02:00",
        "2026-10-12T11:00:00",
    ],
)
def test_timestamp_variants_normalize_to_utc(agent_module: ModuleType, timestamp: str) -> None:
    """Treat equivalent ISO-8601 representations as the same event time."""
    assert agent_module._parse_event_timestamp(timestamp) == datetime(2026, 10, 12, 11, tzinfo=UTC)


def _events_api(module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401 - executable loaded dynamically
    api = _api(module, "host-a", "cluster-a")
    api.cluster_name = "Cluster A"
    api.save_last_check(_timestamp("08"), {"id": "old-event"})
    monkeypatch.setattr(
        api, "graphql", lambda *args: {
            "activitySeriesConnection": {
                "edges": [None, {"node": None}, {"node": {
                    "activitySeriesId": "new-event",
                    "lastUpdated": f"{date.today().isoformat()}T10:00:00Z",
                    "severity": "WARNING",
                    "activityConnection": {"nodes": [{"message": "New event"}]},
                }}],
            },
        },
    )
    return api


def test_fetch_defers_state_until_commit(agent_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fetching alone must not advance the persistent cursor."""
    api = _events_api(agent_module, monkeypatch)
    assert len(api.get_cluster_events(None, ["WARNING"], None, None)) == 1
    assert api.get_last_check() == ({"id": "old-event"}, _timestamp("08"))
    api.commit_event_states()
    assert api.get_last_check()[0]["id"] == "new-event"
    assert api.get_last_check()[1] == _timestamp("10")


@pytest.mark.parametrize("failure", [None, "write", "flush", "logout"])
def test_main_commits_only_after_successful_output(
    agent_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    """A failed output or cleanup must leave events available for the next run."""
    api = _events_api(agent_module, monkeypatch)
    monkeypatch.setattr(agent_module, "RubrikRscApi", lambda **kwargs: api)
    monkeypatch.setattr(api, "login", lambda: None)
    monkeypatch.setattr(api, "resolve_cluster", lambda: api.selected_cluster)
    monkeypatch.setattr(api, "delete_token", lambda: 1 if failure == "logout" else 0)

    class Output(io.StringIO):
        """Simulate a broken consumer or a buffered-output failure."""

        def write(self, text: str) -> int:
            """Fail while writing the event payload when requested."""
            if failure == "write" and "New event" in text:
                raise BrokenPipeError
            return super().write(text)

        def flush(self) -> None:
            """Verify the cursor is unchanged until the output is flushed."""
            assert api.get_last_check()[1] == _timestamp("08")
            if failure == "flush":
                raise BrokenPipeError
            super().flush()

    with monkeypatch.context() as output_patch:
        output_patch.setattr(agent_module.sys, "stdout", Output())
        result = agent_module.main([
            "--client-id", "test", "--client-secret", "test",
            "--access-token-uri", "https://example.invalid/api/client_token",
            "--sections", "cluster_event_logwatch", "--event-severity", "WARNING",
        ])
    assert result == (0 if failure is None else 1)
    if failure is None:
        assert api.get_last_check()[0]["id"] == "new-event"
    else:
        assert api.get_last_check() == ({"id": "old-event"}, _timestamp("08"))


def test_deferred_saas_states_keep_original_cluster_paths(
    agent_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commit multiple queued cursors to their original cluster namespaces."""
    api = _events_api(agent_module, monkeypatch)
    first_path = api.last_time_file
    api.get_cluster_events(None, ["WARNING"], None, None)
    api.selected_cluster = {"id": "cluster-b"}
    api.save_last_check(_timestamp("09"), {"id": "old-b"})
    api.get_cluster_events(None, ["WARNING"], None, None)
    api.commit_event_states()
    assert api.get_last_check()[1] == _timestamp("10")
    assert first_path.read_text() == _timestamp("10")


def test_duplicate_cluster_status_uses_last_valid_entry() -> None:
    """Do not discard status data when multiple piggyback entries arrive."""
    assert parse_rubrik_single([
        ["{'status': 'OK', 'message': 'first'}"],
        ["invalid data"],
        ["{'status': 'DEGRADED', 'message': 'second'}"],
    ]) == {"status": "DEGRADED", "message": "second"}


@pytest.mark.parametrize(
    ("hostnames", "sections", "target"),
    [
        (("short", None), ["node_status", "node_hardware_health", "node_disk_status"], "short"),
        (("short", "short.example.com"), ["node_status", "node_hardware_health", "node_disk_status"], "short"),
        (("short", "short.example.com"), ["node_hardware_health"], "short"),
        (("   ", "health.example.com"), ["node_disk_status"], "health.example.com"),
        ((None, None), ["node_disk_status"], "NODE01"),
    ],
)
def test_hostname_translation_uses_one_target(
    agent_module: ModuleType, capsys: pytest.CaptureFixture[str], hostnames: tuple[str | None, str | None],
    sections: list[str], target: str,
) -> None:
    """Use status names consistently and fall back per node regardless of selected sections."""
    status_name, health_name = hostnames
    api = Namespace(
        selected_cluster_uuid="cluster-a",
        get_cluster_nodes_status=lambda: [{"id": "cluster:::NODE01", "hostname": status_name}],
        get_cluster_node_hardware_health=lambda: [{"id": "NODE01", "hostname": health_name}],
        get_cluster_disk_status=lambda: [{"nodeId": "NODE01"}],
    )
    agent_module.resolve_sections(Namespace(sections=sections, piggyback_hostname_translation=True), api)
    hosts = [line for line in capsys.readouterr().out.splitlines() if line.startswith("<<<<") and line != "<<<<>>>>"]
    assert hosts == [f"<<<<{target}>>>>"] * len(sections)


def test_hostname_collision_in_cluster(agent_module: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    """Reject collisions between a hostname and an ID fallback before emitting rows."""
    api = Namespace(
        selected_cluster_uuid="cluster-a",
        get_cluster_nodes_status=lambda: [{"id": "first", "hostname": "SECOND"}, {"id": "second"}],
        get_cluster_node_hardware_health=list,
    )
    with pytest.raises(agent_module.RubrikApiError, match="ambiguous.*first.*second"):
        agent_module.resolve_sections(Namespace(sections=["node_status"], piggyback_hostname_translation=True), api)
    assert capsys.readouterr().out == ""


def test_saas_collision_discards_partial_output(
    agent_module: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Detect the same target across clusters before sending any SaaS output."""
    api = _api(agent_module, "host-a", "a")
    clusters = [{"id": key, "name": f"cluster-{key}"} for key in ("a", "b")]
    monkeypatch.setattr(agent_module, "RubrikRscApi", lambda **kwargs: api)
    monkeypatch.setattr(api, "login", lambda: None)
    monkeypatch.setattr(api, "delete_token", lambda: 0)
    monkeypatch.setattr(api, "list_clusters", lambda: clusters)
    monkeypatch.setattr(api, "resolve_cluster", lambda: setattr(api, "selected_cluster", {"id": api.cluster_uuid}))
    monkeypatch.setattr(api, "get_cluster_nodes_status", lambda: [{"id": "node", "hostname": "shared"}])
    assert agent_module.main([
        "--client-id", "test", "--client-secret", "test",
        "--access-token-uri", "https://example.invalid/api/client_token",
        "--sections", "node_status", "--saas", "--piggyback-hostname-translation",
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "'shared' is ambiguous: cluster 'a', 'node' and cluster 'b', 'node'" in captured.err
