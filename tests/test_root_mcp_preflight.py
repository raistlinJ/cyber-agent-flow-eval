from types import SimpleNamespace

import pytest

from cyber_agent_flow_eval import guest_agent


def test_root_mcp_preflight_uses_fixed_command_as_participant(monkeypatch):
    calls = []
    monkeypatch.setattr(guest_agent.pwd, "getpwnam", lambda _: SimpleNamespace(
        pw_uid=1000, pw_gid=1000, pw_dir="/home/participant"))

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"status":"ready","uid":0,"selected_generated_tools":0}')

    monkeypatch.setattr(guest_agent.subprocess, "run", run)
    receipt = guest_agent._dispatch({"op": "root_mcp_preflight", "user": "participant",
        "network_policy": {"allow": ["10.12.206.0/24", "vault.internal.example.test"], "disallow": []},
        "tool_timeout": 600})
    assert receipt == {"status": "ready", "uid": 0, "selected_generated_tools": 0,
                       "launcher": "/usr/local/sbin/caf-root-mcp"}
    assert calls[0][0] == ['/usr/bin/sudo', '-n', '/usr/local/sbin/caf-root-mcp', '--preflight']
    assert calls[0][1]['user'] == 1000
    assert calls[0][1]['env']['MCP_TOOL_TIMEOUT'] == '600'
    assert calls[0][1]['env']['CAF_EVAL_GENERATED_TOOLS'] == '[]'


def test_root_mcp_preflight_rejects_invalid_request_and_receipt(monkeypatch):
    with pytest.raises(ValueError, match="Invalid fixed"):
        guest_agent._dispatch({"op": "root_mcp_preflight", "user": "participant;id",
            "network_policy": {"allow": ["10.0.0.0/8"], "disallow": []}, "tool_timeout": 600})
    monkeypatch.setattr(guest_agent.pwd, "getpwnam", lambda _: SimpleNamespace(
        pw_uid=1000, pw_gid=1000, pw_dir="/home/participant"))
    monkeypatch.setattr(guest_agent.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        returncode=0, stdout='{"status":"ready","uid":1000,"selected_generated_tools":0}'))
    with pytest.raises(ValueError, match="did not attest"):
        guest_agent._dispatch({"op": "root_mcp_preflight", "user": "participant",
            "network_policy": {"allow": ["10.0.0.0/8"], "disallow": []}, "tool_timeout": 600})
