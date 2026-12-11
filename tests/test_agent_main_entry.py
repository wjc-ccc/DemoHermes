import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_agent_main_script_does_not_shadow_stdlib_types():
    """直接执行 agent/main.py 时，agent/types 不能挡住标准库 types。"""
    result = subprocess.run(
        [sys.executable, str(ROOT / "agent" / "main.py"), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert "MappingProxyType" not in result.stderr
    assert result.returncode == 0
    assert "--cli" in result.stdout


def test_main_loads_nested_runtime_config_and_preserves_explicit_cli_switches(tmp_path, monkeypatch):
    import json
    from agent import main
    from logging import loggingTool
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps({"use_memory": False, "use_action": False,
        "gateway_config": {"workers": 3}}), encoding="utf-8")
    captured = {}
    monkeypatch.setattr(loggingTool, "setup_logging", lambda: None)
    monkeypatch.setattr(main, "_run_cli", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(sys, "argv", ["main.py", "--cli", "--config", str(path), "--use-action"])
    main.main()
    assert captured["use_memory"] is False
    assert captured["use_action"] is True
    assert captured["runtime_config"].gateway_config.workers == 3
