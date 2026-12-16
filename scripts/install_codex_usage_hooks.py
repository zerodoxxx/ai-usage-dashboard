#!/usr/bin/env python3
"""Deploy the dashboard's Codex usage publisher and install user-level hooks.

The installed payload is a frozen copy of the tested publisher and its source
dependencies. Hook commands point only into ``~/.codex/usage-publisher`` so a
git branch switch cannot remove the script while Codex is using it.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any
import uuid


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PUBLISHER_RELATIVE_PATH = Path("scripts/codex_usage_writer.py")
LAUNCHER_NAME = "launch.py"
DEFAULT_CODEX_HOME = Path.home() / ".codex"
HOOK_EVENTS = ("Stop", "SubagentStop", "Interrupt", "SessionEnd")
HOOK_TIMEOUT_SECONDS = 30
SHORT_HOOK_TIMEOUT_SECONDS = 3

_LAUNCHER_SOURCE = '''#!/usr/bin/env python3
"""Fixed launcher that resolves the active Codex usage publisher release."""

from __future__ import annotations

import os
from pathlib import Path
import re
import runpy
import sys

_TARGET_RE = re.compile(r"releases/[0-9a-f]{64}")


def _resolve_writer() -> Path:
    launcher = Path(__file__)
    if launcher.is_symlink():
        raise SystemExit(f"Refusing symlinked launcher: {launcher}")
    install_dir = launcher.resolve(strict=True).parent
    current = install_dir / "current"
    if not current.is_symlink():
        raise SystemExit(f"Active release symlink missing or unsafe: {current}")
    target = os.readlink(current)
    if not _TARGET_RE.fullmatch(target):
        raise SystemExit(f"Unsafe active release target: {target}")
    expected = install_dir / target / "scripts" / "codex_usage_writer.py"
    try:
        writer = expected.resolve(strict=True)
    except OSError as exc:
        raise SystemExit(f"Could not resolve publisher writer: {exc}") from exc
    if writer != expected or not writer.is_file():
        raise SystemExit(f"Unsafe or missing publisher writer: {expected}")
    return writer


def main() -> None:
    writer = _resolve_writer()
    sys.argv[0] = str(writer)
    if sys.path:
        sys.path[0] = str(writer.parent)
    else:
        sys.path.insert(0, str(writer.parent))
    runpy.run_path(str(writer), run_name="__main__")


if __name__ == "__main__":
    main()
'''

_ALLOWED_SOURCE_SUFFIXES = {".py", ".json", ".csv", ".yaml", ".yml", ".txt"}
_DENIED_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".sqlite-wal",
    ".sqlite-shm",
    ".log",
    ".jsonl",
}
_DENIED_DIRECTORY_NAMES = {
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "__pycache__",
    "test",
    "tests",
    "private",
    "secrets",
    "credentials",
    "config",
    "configs",
    "configuration",
    "settings",
    "static",
    "templates",
}
_DENIED_NAME_PARTS = ("credential", "secret", "private", "password")


@dataclass(frozen=True)
class InstallResult:
    """Details of a completed Codex hook deployment."""

    install_directory: Path
    artifact_directory: Path
    publisher_script: Path
    hooks_file: Path
    backup_file: Path | None
    changed: bool
    hooks_changed: bool = False


class InstallError(RuntimeError):
    """Raised when the publisher cannot be installed safely."""


def _default_database_path() -> Path:
    configured = os.environ.get("AI_USAGE_DB_PATH")
    if configured:
        return Path(configured).expanduser()
    # Must match src.usage_store.DEFAULT_DB_RELATIVE_PATH.
    return Path.home() / ".local/share/ai-usage/usage.db"


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _validate_python_interpreter(interpreter: str | Path) -> Path:
    candidate = Path(interpreter).expanduser()
    if not candidate.is_absolute():
        located = shutil.which(str(candidate))
        candidate = Path(located) if located else candidate
    candidate = Path(os.path.abspath(candidate))
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise InstallError(f"Python interpreter does not exist: {candidate}") from exc

    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise InstallError(f"Python interpreter is not executable: {resolved}")

    try:
        probe = subprocess.run(
            [str(candidate), "-c", "import sqlite3, sys; print(sys.version_info[:2])"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(f"Could not validate Python interpreter: {resolved}") from exc

    try:
        version = tuple(int(part) for part in probe.stdout.strip().strip("()").split(", "))
    except ValueError as exc:
        raise InstallError(f"Python interpreter returned an invalid version: {resolved}") from exc
    if version < (3, 12):
        raise InstallError(
            f"Python 3.12 or newer is required for the publisher: {resolved}"
        )
    return candidate


def _is_denied_source_path(relative_path: Path) -> bool:
    parts = [part.lower() for part in relative_path.parts]
    filename = parts[-1]
    suffix = Path(filename).suffix.lower()

    if any(part in _DENIED_DIRECTORY_NAMES for part in parts[:-1]):
        return True
    if any(denied in part for part in parts for denied in _DENIED_NAME_PARTS):
        return True
    if any(part.startswith(".") for part in parts):
        return True
    if any(denied in filename for denied in _DENIED_NAME_PARTS):
        return True
    if filename.startswith("test_") or filename.endswith("_test.py"):
        return True
    if suffix in _DENIED_SUFFIXES:
        return True
    if filename == "install_codex_usage_hooks.py":
        return True
    if "config" in Path(filename).stem or "settings" in Path(filename).stem:
        return True
    if filename.startswith((".env", "credentials.", "secrets.")):
        return True
    return suffix not in _ALLOWED_SOURCE_SUFFIXES


def _copy_payload(source_root: Path, staging_directory: Path) -> None:
    """Copy the exact publisher entry point and safe runtime source tree."""
    entrypoint = source_root / PUBLISHER_RELATIVE_PATH
    source_package = source_root / "src"
    if entrypoint.is_symlink() or not entrypoint.is_file():
        raise InstallError(f"Publisher script is missing: {entrypoint}")
    if source_package.is_symlink() or not source_package.is_dir():
        raise InstallError(f"Publisher dependencies are missing: {source_package}")

    files: list[tuple[Path, Path]] = [(entrypoint, PUBLISHER_RELATIVE_PATH)]
    for item in sorted(source_package.rglob("*")):
        if item.is_symlink() or not item.is_file():
            continue
        relative = item.relative_to(source_root)
        if _is_denied_source_path(relative):
            continue
        files.append((item, relative))

    copied_entrypoint = False
    for source, relative in files:
        target = staging_directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if relative == PUBLISHER_RELATIVE_PATH:
            copied_entrypoint = True
    if not copied_entrypoint:
        raise InstallError("Publisher script was not copied into the staged package")


def _artifact_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(path for path in root.rglob("*") if path.is_file()):
        relative = item.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        with item.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def _validate_staged_publisher(interpreter: Path, staging_directory: Path) -> None:
    script = staging_directory / PUBLISHER_RELATIVE_PATH
    validation_environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        result = subprocess.run(
            [str(interpreter), str(script), "--help"],
            cwd=staging_directory,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=validation_environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError("Could not validate the staged publisher") from exc
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1:] or result.stdout.strip().splitlines()[-1:]
        message = detail[0] if detail else f"exit code {result.returncode}"
        raise InstallError(f"Staged publisher validation failed: {message}")

    try:
        imports = subprocess.run(
            [
                str(interpreter),
                "-c",
                "import src.usage_store; import src.parsers.codex",
            ],
            cwd=staging_directory,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=validation_environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError("Could not validate the staged publisher dependencies") from exc
    if imports.returncode != 0:
        detail = imports.stderr.strip().splitlines()[-1:] or imports.stdout.strip().splitlines()[-1:]
        message = detail[0] if detail else f"exit code {imports.returncode}"
        raise InstallError(f"Staged publisher dependency validation failed: {message}")


def _hook_command(interpreter: Path, script: Path, database: Path) -> str:
    return shlex.join([
        "PYTHONDONTWRITEBYTECODE=1",
        str(interpreter),
        str(script),
        "--db",
        str(database),
    ])


def _handler_for(command: str, event: str) -> dict[str, Any]:
    short_deadline = event in ("Interrupt", "SessionEnd")
    return {
        "type": "command",
        "command": command + " " + shlex.join([
            "--deadline-seconds", "2.5" if short_deadline else "25",
        ]),
        "timeout": SHORT_HOOK_TIMEOUT_SECONDS if short_deadline else HOOK_TIMEOUT_SECONDS,
        # Codex (verified on 0.159) reports an async hook "completed" ~20ms after
        # spawning it and the child is gone before it can finish, so an async
        # publisher never writes. Run synchronously; the writer takes ~0.2s,
        # always exits 0 and prints "{}".
        "async": False,
    }


def _is_env_assignment(token: str) -> bool:
    return "=" in token and not token.startswith(("/", ".", "~")) and token.split("=", 1)[0].isidentifier()


def _is_managed_script(script_token: str, install_directory: Path) -> bool:
    if script_token.startswith("-"):
        return False
    raw_path = Path(script_token)
    if not (raw_path.is_absolute() or script_token.startswith("~/")):
        return False
    candidate = Path(os.path.abspath(raw_path.expanduser()))
    if candidate == install_directory / LAUNCHER_NAME:
        return True
    if candidate.name == LAUNCHER_NAME:
        try:
            return candidate.parent.resolve(strict=True) == install_directory
        except OSError:
            return False
    if candidate.name == PUBLISHER_RELATIVE_PATH.name:
        try:
            relative = candidate.relative_to(install_directory)
        except ValueError:
            try:
                relative = candidate.resolve().relative_to(install_directory)
            except (OSError, ValueError):
                return False
        return relative.parts[-2:] == PUBLISHER_RELATIVE_PATH.parts
    return False


def _is_valid_deadline(token: str) -> bool:
    if token.startswith("-"):
        return False
    try:
        value = float(token)
    except ValueError:
        return False
    return math.isfinite(value) and value > 0


def _full_installer_command_interpreter(
    parts: list[str], install_directory: Path
) -> str | None:
    if not parts or parts[0] != "PYTHONDONTWRITEBYTECODE=1":
        return None
    index = 1
    if index < len(parts) and parts[index].startswith("CODEX_USAGE_PUBLISHER_SHA256="):
        if len(parts[index]) == len("CODEX_USAGE_PUBLISHER_SHA256="):
            return None
        index += 1
    if len(parts) != index + 6:
        return None
    interpreter_token, script_token, db_flag, db_value, deadline_flag, deadline_value = parts[index:]
    if not Path(interpreter_token).is_absolute():
        return None
    if not _is_managed_script(script_token, install_directory):
        return None
    if db_flag != "--db" or not db_value or db_value.startswith("-"):
        return None
    if deadline_flag != "--deadline-seconds" or not _is_valid_deadline(deadline_value):
        return None
    return interpreter_token


def _managed_command_interpreter(handler: Any, install_directory: Path) -> str | None:
    if not isinstance(handler, dict) or not isinstance(handler.get("command"), str):
        return None
    try:
        parts = shlex.split(handler["command"])
    except ValueError:
        return None
    if (interpreter := _full_installer_command_interpreter(parts, install_directory)) is not None:
        return interpreter
    index = 0
    if index < len(parts) and parts[index] == "env":
        index += 1
    while index < len(parts) and _is_env_assignment(parts[index]):
        index += 1
    if index + 1 >= len(parts):
        return None
    interpreter_token, script_token = parts[index], parts[index + 1]
    if interpreter_token.startswith("-") or _is_env_assignment(interpreter_token):
        return None
    if not Path(interpreter_token).name.lower().startswith("python"):
        return None
    if not _is_managed_script(script_token, install_directory):
        return None
    return interpreter_token


def _is_publisher_handler(handler: Any, install_directory: Path) -> bool:
    return _managed_command_interpreter(handler, install_directory) is not None


def _validate_pinned_python_candidate(candidate: str, trusted_python: Path) -> Path:
    raw_path = Path(candidate)
    if not raw_path.is_absolute():
        raise InstallError(
            f"Configured hook Python interpreter must be an absolute path ({candidate}); "
            "re-run with --python <path> to update it."
        )
    candidate_path = Path(os.path.abspath(raw_path))
    try:
        resolved = candidate_path.resolve(strict=True)
    except OSError as exc:
        raise InstallError(
            f"Configured hook Python interpreter does not exist ({candidate_path}); "
            "re-run with --python <path> to update it."
        ) from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise InstallError(
            f"Configured hook Python interpreter is not executable ({candidate_path}); "
            "re-run with --python <path> to update it."
        )
    try:
        same_interpreter = os.path.samefile(candidate_path, trusted_python)
    except OSError as exc:
        raise InstallError(
            f"Configured hook Python interpreter could not be verified ({candidate_path}); "
            "re-run with --python <path> to update it."
        ) from exc
    if not same_interpreter:
        raise InstallError(
            f"Configured hook Python interpreter ({candidate_path}) differs from current Python "
            f"({trusted_python}); re-run with --python <path> to update it."
        )
    return candidate_path


def _extract_pinned_python(
    config: dict[str, Any], install_directory: Path, trusted_python: Path
) -> Path | None:
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return None
    pinned: Path | None = None
    for event in HOOK_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for handler in group["hooks"]:
                candidate = _managed_command_interpreter(handler, install_directory)
                if candidate is None:
                    continue
                validated = _validate_pinned_python_candidate(candidate, trusted_python)
                if pinned is None:
                    pinned = validated
    return pinned


def _upsert_publisher_hook(
    config: dict[str, Any], event: str, handler: dict[str, Any], install_directory: Path
) -> bool:
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise InstallError("Existing hooks.json has a non-object 'hooks' value")

    groups = hooks.get(event, [])
    if not isinstance(groups, list):
        raise InstallError(f"Existing hooks.json has a non-list {event!r} value")

    own_handlers = [
        candidate
        for group in groups
        if isinstance(group, dict) and isinstance(group.get("hooks"), list)
        for candidate in group["hooks"]
        if _is_publisher_handler(candidate, install_directory)
    ]
    if len(own_handlers) == 1 and own_handlers[0] == handler:
        return False

    updated_groups: list[Any] = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            updated_groups.append(group)
            continue

        kept_handlers = [
            candidate
            for candidate in group["hooks"]
            if not _is_publisher_handler(candidate, install_directory)
        ]
        if kept_handlers == group["hooks"]:
            updated_groups.append(group)
            continue
        updated_group = dict(group)
        updated_group["hooks"] = kept_handlers
        if not kept_handlers and set(updated_group) == {"hooks"}:
            continue
        # Keep an otherwise empty custom group intact so its unrelated matcher
        # or metadata is preserved exactly.
        updated_groups.append(updated_group)

    updated_groups.append({"hooks": [handler]})
    hooks[event] = updated_groups
    return True


def _merge_hooks(
    existing: dict[str, Any],
    command: str,
    install_directory: Path,
) -> tuple[dict[str, Any], bool]:
    merged = json.loads(json.dumps(existing))
    if "hooks" not in merged:
        merged["hooks"] = {}
    if not isinstance(merged["hooks"], dict):
        raise InstallError("Existing hooks.json has a non-object 'hooks' value")

    changed = False
    for event in HOOK_EVENTS:
        changed = _upsert_publisher_hook(
            merged,
            event,
            _handler_for(command, event),
            install_directory,
        ) or changed
    return merged, changed


def _load_hooks_file(path: Path) -> tuple[dict[str, Any], bytes | None]:
    if not path.exists():
        return {}, None
    if path.is_symlink() or not path.is_file():
        raise InstallError(f"Refusing to replace non-regular hooks file: {path}")
    raw = path.read_bytes()
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"Existing hooks file is not valid JSON: {path}") from exc
    if not isinstance(document, dict):
        raise InstallError(f"Existing hooks file must contain a JSON object: {path}")
    return document, raw


def _write_bytes_atomic(path: Path, data: bytes, mode: int, prefix: str) -> None:
    temporary: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _switch_symlink_atomic(link_path: Path, target: str) -> None:
    temporary = link_path.parent / f".{link_path.name}.tmp-{uuid.uuid4().hex}"
    try:
        os.symlink(target, temporary)
        os.replace(temporary, link_path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_hooks_file_atomic(path: Path, document: dict[str, Any]) -> Path | None:
    encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    backup: Path | None = None
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    if path.exists():
        backup = path.with_name(f"hooks.json.{_timestamp()}.bak")
        shutil.copy2(path, backup)
    try:
        _write_bytes_atomic(path, encoded, mode, ".hooks.json.tmp-")
    except Exception:
        if backup is not None:
            backup.unlink(missing_ok=True)
        raise
    return backup


def _remove_empty_directory(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def install_codex_usage_hooks(
    *,
    source_root: str | Path = REPOSITORY_ROOT,
    codex_home: str | Path = DEFAULT_CODEX_HOME,
    database_path: str | Path | None = None,
    python_interpreter: str | Path | None = None,
) -> InstallResult:
    """Install the frozen publisher and merge only its user-level hook entries."""
    source = Path(source_root).expanduser().resolve(strict=True)
    home = Path(codex_home).expanduser().resolve()
    database = Path(database_path or _default_database_path()).expanduser().resolve()

    hooks_file = home / "hooks.json"
    existing_config, original_hooks_bytes = _load_hooks_file(hooks_file)

    install_directory = home / "usage-publisher"
    if install_directory.is_symlink() or (
        install_directory.exists() and not install_directory.is_dir()
    ):
        raise InstallError(f"Refusing to replace non-directory publisher path: {install_directory}")

    if python_interpreter is not None:
        validation_interpreter = _validate_python_interpreter(python_interpreter)
        hook_interpreter = validation_interpreter
    else:
        validation_interpreter = _validate_python_interpreter(sys.executable)
        hook_interpreter = (
            _extract_pinned_python(existing_config, install_directory, validation_interpreter)
            or validation_interpreter
        )

    launch_path = install_directory / LAUNCHER_NAME
    current_path = install_directory / "current"
    releases_directory = install_directory / "releases"
    if releases_directory.is_symlink() or (
        releases_directory.exists() and not releases_directory.is_dir()
    ):
        raise InstallError(f"Refusing to use non-directory release directory: {releases_directory}")
    if launch_path.is_symlink() or (launch_path.exists() and not launch_path.is_file()):
        raise InstallError(f"Refusing to replace unsafe launcher path: {launch_path}")
    if (current_path.exists() or current_path.is_symlink()) and not current_path.is_symlink():
        raise InstallError(f"Refusing to replace non-symlink current path: {current_path}")

    command = _hook_command(hook_interpreter, launch_path, database)
    merged_config, hooks_changed = _merge_hooks(
        existing_config,
        command,
        install_directory,
    )
    if hooks_changed:
        expected_bytes = (
            json.dumps(merged_config, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        if original_hooks_bytes == expected_bytes:
            hooks_changed = False

    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError(f"Could not prepare Codex home: {home}") from exc

    staging_directory = home / f".usage-publisher.stage-{uuid.uuid4().hex}"
    release_directory: Path | None = None
    release_created = False
    artifact_changed = False
    launcher_changed = False
    current_changed = False
    previous_launcher_bytes: bytes | None = None
    previous_launcher_mode: int | None = None
    had_previous_current = False
    previous_current_target: str | None = None
    backup_file: Path | None = None

    try:
        staging_directory.mkdir()
        _copy_payload(source, staging_directory)
        _validate_staged_publisher(validation_interpreter, staging_directory)

        publisher_digest = _artifact_digest(staging_directory)
        release_directory = releases_directory / publisher_digest
        if release_directory.is_symlink():
            raise InstallError(f"Refusing to use symlinked publisher release: {release_directory}")

        if release_directory.exists():
            if not release_directory.is_dir() or _artifact_digest(release_directory) != publisher_digest:
                raise InstallError(
                    f"Existing immutable publisher release is corrupt: {release_directory}"
                )
            shutil.rmtree(staging_directory)
        else:
            releases_directory.mkdir(parents=True, exist_ok=True)
            os.replace(staging_directory, release_directory)
            release_created = True
            artifact_changed = True

        launcher_bytes = _LAUNCHER_SOURCE.encode("utf-8")
        if launch_path.exists():
            previous_launcher_bytes = launch_path.read_bytes()
            previous_launcher_mode = stat.S_IMODE(launch_path.stat().st_mode)
        if previous_launcher_bytes != launcher_bytes:
            _write_bytes_atomic(launch_path, launcher_bytes, 0o755, ".launch.py.tmp-")
            launcher_changed = True

        desired_target = os.path.join("releases", publisher_digest)
        had_previous_current = current_path.is_symlink()
        previous_current_target = os.readlink(current_path) if had_previous_current else None
        if previous_current_target != desired_target:
            _switch_symlink_atomic(current_path, desired_target)
            current_changed = True

        if hooks_changed:
            backup_file = _write_hooks_file_atomic(hooks_file, merged_config)

        installed_script = release_directory / PUBLISHER_RELATIVE_PATH
        return InstallResult(
            install_directory=install_directory,
            artifact_directory=release_directory,
            publisher_script=installed_script,
            hooks_file=hooks_file,
            backup_file=backup_file,
            changed=artifact_changed or launcher_changed or current_changed or hooks_changed,
            hooks_changed=hooks_changed,
        )
    except Exception:
        if current_changed:
            if had_previous_current and previous_current_target is not None:
                _switch_symlink_atomic(current_path, previous_current_target)
            else:
                current_path.unlink(missing_ok=True)
        if launcher_changed:
            if previous_launcher_bytes is not None:
                _write_bytes_atomic(
                    launch_path,
                    previous_launcher_bytes,
                    previous_launcher_mode or 0o755,
                    ".launch.py.tmp-",
                )
            else:
                launch_path.unlink(missing_ok=True)
        if release_created and release_directory is not None:
            shutil.rmtree(release_directory, ignore_errors=True)
        _remove_empty_directory(releases_directory)
        _remove_empty_directory(install_directory)
        raise
    finally:
        if staging_directory.exists():
            shutil.rmtree(staging_directory, ignore_errors=True)


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPOSITORY_ROOT,
        help="dashboard checkout containing scripts/codex_usage_writer.py",
    )
    parser.add_argument(
        "--codex-home",
        type=Path,
        default=DEFAULT_CODEX_HOME,
        help="Codex user configuration directory (defaults to ~/.codex)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Shared usage SQLite database path (defaults to AI_USAGE_DB_PATH or ~/.local/share/ai-usage/usage.db)",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="Python 3.12+ interpreter used by Codex lifecycle hooks (defaults to existing pinned interpreter or current Python)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_argument_parser().parse_args(argv)
    try:
        result = install_codex_usage_hooks(
            source_root=args.repo_root,
            codex_home=args.codex_home,
            database_path=args.db,
            python_interpreter=args.python,
        )
    except (InstallError, OSError) as exc:
        print(f"Codex usage hook install failed: {exc}", file=sys.stderr)
        return 1

    print(f"Installed publisher: {result.install_directory}")
    if result.hooks_changed:
        print(f"Updated hooks: {result.hooks_file}")
        if result.backup_file is not None:
            print(f"Previous hooks backed up to: {result.backup_file}")
        print("Review and trust the exact definitions with /hooks in Codex CLI.")
    elif not result.changed:
        print("Codex usage hooks are already up to date.")
    else:
        print(f"Codex usage hooks unchanged: {result.hooks_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
