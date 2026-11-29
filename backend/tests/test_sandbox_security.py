from pathlib import Path

from backend.app.agents.sandbox import (
    _container_security_args,
    _has_python_tests,
)


def test_sandbox_container_disables_network_and_mounts_source_read_only(tmp_path):
    args = _container_security_args(tmp_path / "source")
    assert "--network=none" in args
    assert "--read-only" in args
    assert "--cap-drop=ALL" in args
    assert "--security-opt=no-new-privileges" in args
    assert "--pids-limit=64" in args
    assert "-v" in args
    mount_index = args.index("-v") + 1
    assert args[mount_index].endswith(":/workspace:ro")


def test_python_test_discovery_detects_test_files(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_example.py").write_text("def test_ok(): pass")
    assert _has_python_tests(tmp_path)


def test_python_test_discovery_ignores_virtualenvs(tmp_path):
    venv = tmp_path / ".venv" / "lib"
    venv.mkdir(parents=True)
    (venv / "test_vendor.py").write_text("def test_vendor(): pass")
    assert not _has_python_tests(tmp_path)


def test_python_test_discovery_detects_unittest_suffix(tmp_path):
    (tmp_path / "module_test.py").write_text("import unittest")
    assert _has_python_tests(tmp_path)
