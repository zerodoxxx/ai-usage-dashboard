import getpass
import os
from pathlib import Path
import runpy
import stat
import warnings

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/configure_artificial_analysis.py"
private_permissions = pytest.mark.skipif(
    not all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "fchmod")),
    reason="Private file permissions require POSIX file checks",
)


def run_setup(monkeypatch, tmp_path, get_key):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(getpass, "getpass", get_key)
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    return result.value.code


@private_permissions
def test_configures_private_key_without_printing_it(monkeypatch, tmp_path, capsys):
    key = "secret-sample-key"
    assert run_setup(monkeypatch, tmp_path, lambda prompt: f"  {key}  ") == 0
    key_path = tmp_path / ".config/ai-usage-dashboard/artificial-analysis.key"
    assert key_path.read_text() == key
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(key_path.parent.stat().st_mode) == 0o700
    output = capsys.readouterr()
    assert key not in output.out + output.err
    assert "https://artificialanalysis.ai/api-key-management-redirect" in output.out
    assert "reopen" in output.out.lower()


@private_permissions
def test_existing_permissive_directory_is_hardened(monkeypatch, tmp_path):
    directory = tmp_path / ".config/ai-usage-dashboard"
    directory.mkdir(parents=True, mode=0o755)
    directory.chmod(0o755)
    assert run_setup(monkeypatch, tmp_path, lambda prompt: "valid-key") == 0
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@private_permissions
def test_symlink_directory_is_rejected_without_changing_target(monkeypatch, tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    config = tmp_path / ".config"
    config.mkdir()
    (config / "ai-usage-dashboard").symlink_to(target, target_is_directory=True)
    assert run_setup(monkeypatch, tmp_path, lambda prompt: "valid-key") != 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert not (target / "artificial-analysis.key").exists()


@pytest.mark.parametrize("capability", ["O_DIRECTORY", "O_NOFOLLOW", "fchmod"])
def test_unsupported_platform_exits_before_prompt(monkeypatch, tmp_path, capsys, capability):
    def unexpected_prompt(prompt):
        pytest.fail("Prompt must not run when private permissions are unavailable")

    with monkeypatch.context() as scoped:
        scoped.delattr(os, capability, raising=False)
        assert run_setup(scoped, tmp_path, unexpected_prompt) != 0
    assert "private file permissions" in capsys.readouterr().out.lower()


@pytest.mark.parametrize("key", ["", " ", "one two", "one\ntwo", "key\x00", "kéy"])
def test_invalid_key_preserves_existing_key(monkeypatch, tmp_path, key, capsys):
    key_path = tmp_path / ".config/ai-usage-dashboard/artificial-analysis.key"
    key_path.parent.mkdir(parents=True)
    key_path.write_text("existing")
    assert run_setup(monkeypatch, tmp_path, lambda prompt: key) != 0
    assert key_path.read_text() == "existing"
    assert "try again" in capsys.readouterr().out.lower()


@pytest.mark.parametrize("failure", [KeyboardInterrupt, EOFError, getpass.GetPassWarning])
def test_cancel_or_echo_warning_preserves_existing_key(monkeypatch, tmp_path, failure, capsys):
    key_path = tmp_path / ".config/ai-usage-dashboard/artificial-analysis.key"
    key_path.parent.mkdir(parents=True)
    key_path.write_text("existing")

    def get_key(prompt):
        if failure is getpass.GetPassWarning:
            warnings.warn("echo enabled", getpass.GetPassWarning)
        raise failure()

    assert run_setup(monkeypatch, tmp_path, get_key) != 0
    assert key_path.read_text() == "existing"
    assert "try again" in capsys.readouterr().out.lower()
