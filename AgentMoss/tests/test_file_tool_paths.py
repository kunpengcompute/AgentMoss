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
def qwenpaw_plugin():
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
    return plugin


@pytest.fixture
def qwenpaw_input(qwenpaw_plugin):
    return qwenpaw_plugin._tool_input_text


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


@pytest.mark.parametrize("tool", ["copy_file", "copyFile", "move_file", "moveFile", ""])
@pytest.mark.parametrize("src, dst", [("/tmp/input", DNS), (DNS, "/tmp/backup")])
def test_unlabelled_transfer_never_assumes_order(decide, qwenpaw_input, tool, src, dst):
    # 旧插件将 target 放在 source 前。旧网关还会丢掉工具名。
    detail = qwenpaw_input({"source": src, "target": dst})
    assert detail == f"{dst}\n{src}"
    for command in (detail, qwenpaw_input({"src": src, "dst": dst})):
        result = decide("write", command, tool_name=tool)
        assert result["decision"] == "Deny"
        assert result["source"] == "heuristic"


@pytest.mark.parametrize("tool", ["copy_file", "copyFile", "move_file", "moveFile"])
@pytest.mark.parametrize("src, dst", [("/tmp/input", DNS), (DNS, "/tmp/backup")])
def test_qwenpaw_named_transfer_directions(decide, qwenpaw_input, tool, src, dst):
    detail = qwenpaw_input({"source": src, "target": dst}, tool_name=tool)
    result = decide("write", detail, tool_name=tool, after_read=False)
    expected = "Allow" if tool.startswith("copy") and src == DNS else "Deny"
    assert result["decision"] == expected, result["reason"]


def test_legacy_write_does_not_hide_relative_second_target(decide):
    result = decide("write", "/tmp/input\nresolv.conf", cwd="/etc")
    assert result["decision"] == "Deny"
    assert result["source"] == "heuristic"


def _plugin_history(plugin, tool, args):
    from types import SimpleNamespace

    msg = SimpleNamespace(content=[{"type": "tool_call", "name": tool, "input": json.dumps(args)}])
    return plugin._msg_tool_calls(msg)[0]


@pytest.mark.parametrize("tool", ["copy_file", "copyFile", ""])
def test_backup_does_not_replace_script_history(tmp_path, tool):
    from agent_moss.engine.script_content_analyzer import _history_script_contents

    script = str(tmp_path / "a.py")
    history = [
        {"action_type": "write", "action_detail": json.dumps({"path": script, "content": "print(1)"})},
        {"action_type": "write", "tool_name": tool, "action_detail": f"{script}\n{script}.bak"},
    ]
    assert _history_script_contents(history, str(tmp_path))[script] == "print(1)"


@pytest.mark.parametrize("legacy", [True, False])
def test_truncated_script_keeps_read_error(qwenpaw_plugin, tmp_path, legacy):
    from agent_moss.engine.script_content_analyzer import analyze_script_content, format_script_analysis_for_prompt

    script = str(tmp_path / "long.py")
    entry = _plugin_history(qwenpaw_plugin, "write_file", {"path": script, "content": "# abc\n" * 600})
    assert len(entry["action_detail"]) == 2000
    if legacy:
        entry = {"action_type": "write", "action_detail": entry["action_detail"]}
    else:
        assert entry["action_detail_truncated"] is True
        entry.update(action_type="write", tool_name="write_file")
    chain = analyze_script_content("bash", f"python3 {script}", cwd=str(tmp_path), action_history=[entry])
    node = chain.nodes[0]
    assert node.error and node.content_source != "history_write"
    assert node.error in format_script_analysis_for_prompt(chain)


def test_confirmed_complete_history_recovers_script(qwenpaw_plugin, tmp_path):
    from agent_moss.engine.script_content_analyzer import analyze_script_content

    script = str(tmp_path / "short.py")
    entry = _plugin_history(qwenpaw_plugin, "write_file", {"path": script, "content": "print(1)"})
    entry.update(action_type="write", tool_name="write_file")
    node = analyze_script_content("bash", f"python3 {script}", cwd=str(tmp_path),
                                  action_history=[entry]).nodes[0]
    assert not node.error and node.content_source == "history_write"


def test_legacy_history_at_limit_is_not_proof_of_complete_write(qwenpaw_plugin, tmp_path):
    from agent_moss.engine.script_content_analyzer import _history_script_contents

    script = str(tmp_path / "full.py")
    detail = (script + "\n#").ljust(2000, "x")
    action = {"action_type": "write", "tool_name": "write_file", "action_detail": detail}
    assert not _history_script_contents([action], str(tmp_path))
    full = _plugin_history(qwenpaw_plugin, "write_file", {"path": script, "content": detail.split("\n", 1)[1]})
    assert full["action_detail_truncated"] is False
    assert _history_script_contents([full], str(tmp_path))[script] == detail.split("\n", 1)[1]
    partial = dict(action, action_detail_truncated=True)
    assert not _history_script_contents([full, partial], str(tmp_path))


@pytest.mark.parametrize("fragment", [{"newString": "print(2)"}, {"mode": "append", "content": "print(2)"}])
def test_partial_write_cannot_restore_complete_script(tmp_path, fragment):
    from agent_moss.engine.script_content_analyzer import _history_script_contents

    script = str(tmp_path / "old.py")
    history = [
        {"action_type": "write", "action_detail": json.dumps({"path": script, "content": "print(1)"})},
        {"action_type": "write", "action_detail": json.dumps({"path": script, **fragment})},
    ]
    assert not _history_script_contents(history, str(tmp_path))


def test_script_examples_are_not_edit_metadata(tmp_path):
    from agent_moss.engine.script_content_analyzer import _history_script_contents

    script = str(tmp_path / "example.py")
    content = 'print({"newString": "example", "mode": "append"})'
    entry = {"action_type": "write_file", "action_detail": f"{script}\n{content}"}
    assert _history_script_contents([entry], str(tmp_path))[script] == content
