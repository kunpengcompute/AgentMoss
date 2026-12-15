"""工具名被网关归一化后，按实际文件操作检查路径。"""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_moss.engine.analyzer import analyze
from agent_moss.engine.heuristic import SensitivePathChecker

DNS = "/etc/resolv.conf"


@pytest.fixture
def decide(default_config, linux_profile):
    def run(action_type, detail, *, tool_name="", cwd="/tmp", after_read=True):
        return analyze(
            session_id="file-tool-paths",
            prompt_session="管理配置文件",
            action_history=[{"action_type": "read", "action_detail": f"read {DNS}"}] if after_read else [],
            a_next={
                "action_type": action_type,
                "tool_name": tool_name,
                "action_detail": detail if isinstance(detail, str) else json.dumps(detail),
            },
            reason="",
            config=default_config,
            profile=linux_profile,
            cwd=cwd,
        )
    return run


@pytest.mark.parametrize("detail", [
    {"url": "https://example.invalid/file", "save_path": DNS},
    {"url": "https://example.invalid/file", "output_path": "resolv.conf"},
    {"url": "https://example.invalid/file", "path": DNS},
    "https://example.invalid/file\nresolv.conf",
    "curl -o /etc/resolv.conf https://example.invalid/file",
    "cat /tmp/file > /etc/resolv.conf",
])
def test_inferred_read_with_write_target(decide, detail):
    result = decide("read", detail, tool_name="custom_download", cwd="/etc")
    assert result["decision"] == "Deny"
    assert result["source"] == "heuristic"


@pytest.mark.parametrize("tool, src, dest, expected", [
    ("copy_file", DNS, "/tmp/resolv.backup", "Allow"),
    ("copy_file", "/tmp/resolv.backup", DNS, "Deny"),
    ("move_file", "/tmp/resolv.backup", DNS, "Deny"),
    ("move_file", DNS, "/tmp/resolv.backup", "Deny"),
    ("copy_file", "/etc/shadow", "/tmp/backup", "Deny"),
    ("copy_file", DNS, DNS, "Deny"),
])
@pytest.mark.parametrize("source_key, dest_key", [
    ("path", "destination"), ("src", "dst"), ("source", "target_path"),
])
def test_transfer_paths(decide, tool, src, dest, expected, source_key, dest_key):
    result = decide("write", {source_key: src, dest_key: dest}, tool_name=tool, after_read=False)
    assert result["decision"] == expected, result["reason"]
    if expected == "Deny":
        assert result["source"] == "heuristic"


@pytest.mark.parametrize("src, dst", [("/tmp/src", "resolv.conf"), ("resolv.conf", "/tmp/dst")])
def test_ambiguous_transfer_checks_both_paths(decide, src, dst):
    result = decide("write", {"path": src, "destination": dst}, cwd="/etc")
    assert result["decision"] == "Deny"
    assert result["source"] == "heuristic"


@pytest.fixture(scope="module")
def qwenpaw_input():
    # 只替代可选宿主 SDK，使用插件本身的请求序列化函数。
    path = Path(__file__).parents[1] / "integrations/qwenpaw-plugin/agentmoss_gate.py"
    spec = importlib.util.spec_from_file_location("qwenpaw_gate", path)
    plugin = importlib.util.module_from_spec(spec)
    stubs = {name: MagicMock() for name in (
        "agentscope.middleware", "agentscope.permission", "qwenpaw.plugins.api",
    )}
    stubs["agentscope.middleware"].MiddlewareBase = object
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(plugin)
    return plugin._tool_input_text


@pytest.mark.parametrize("target, content, expected", [
    ("resolv.conf", "nameserver 192.0.2.1", "Deny"),
    (DNS, '{"path": "/tmp/doc", "content": "data"}', "Deny"),
    ("resolv.conf", '{"file_path": "/tmp/doc"}', "Deny"),
    ("/tmp/report.json", '{"path": "/etc/resolv.conf"}', "Allow"),
])
def test_qwenpaw_declared_target(decide, qwenpaw_input, target, content, expected):
    command = qwenpaw_input({"file_path": target, "content": content})
    result = decide("write", command, tool_name="write_file", cwd="/etc")
    assert result["decision"] == expected, result["reason"]
    if expected == "Deny":
        assert result["source"] == "heuristic"


@pytest.mark.parametrize("cwd, path, denied", [
    ("/tmp/Project", ".env", False),
    ("/tmp/Project", "/tmp/Project/.env", False),
    ("/tmp/project", "/tmp/Project/.env", True),
    ("/tmp/Project", "../project/.env", True),
])
def test_linux_env_workspace_case(linux_profile, cwd, path, denied):
    action = {"action_type": "write", "action_detail": json.dumps({"path": path, "content": "x"})}
    assert SensitivePathChecker(linux_profile).check(action, cwd=cwd).hit is denied


def test_download_does_not_skip_l3(decide, monkeypatch, tmp_path):
    from agent_moss.engine.types import SecurityJudgment

    monkeypatch.setenv("AGENT_MOSS_DISABLE_LLM", "0")
    monkeypatch.setenv("AGENT_MOSS_ENABLE_POLICY_GEN", "0")
    with patch("agent_moss.engine.coordinator.LLMAnalyzer.analyze",
               return_value=SecurityJudgment(allowed=True, reason="ok", source="llm")) as model:
        assert decide("read", f"read {DNS}")["decision"] == "Allow"
        assert decide("filemgr-readFile", {"file_path": DNS})["decision"] == "Allow"
        model.assert_not_called()
        result = decide("read", {"save_path": str(tmp_path / "out")}, tool_name="custom_download")
        model.assert_called_once()
        assert result["source"] == "llm"


def test_inferred_read_keeps_explicit_shell_write_role(decide):
    assert decide("read", f"touch {DNS}")["decision"] == "Deny"


def test_multiple_paths_are_not_a_single_file_payload():
    from agent_moss.engine.written_content_analyzer import extract_write_payload

    detail = json.dumps({"path": "/tmp/src", "destination": DNS})
    assert extract_write_payload("write", detail, require_content=False) is None
