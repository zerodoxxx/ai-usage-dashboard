#!/usr/bin/env python3
"""Read-only usage database and publisher health checks (table or --json)."""
from __future__ import annotations

import argparse
import hashlib
from datetime import datetime, timezone
import json
import os
import plistlib
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import quote

# A diagnostic must not create bytecode in the repository or deployed releases.
sys.dont_write_bytecode = True
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


DEFAULT_DB_RELATIVE_PATH = Path(".local/share/ai-usage/usage.db")
SCHEMA_VERSION = 1
LABEL = "com.zerodoxxx.ai-usage-dashboard.codex-retention"
STALE_SECONDS = 24 * 60 * 60
_RELEASE_TARGET_RE = re.compile(r"releases/[0-9a-f]{64}")
EVENTS = {"codex": ("Stop", "SubagentStop", "Interrupt", "SessionEnd"),
          "claude": ("Stop", "SubagentStop", "SessionEnd"),
          "agy": ("PostInvocation", "Stop")}
# Validate existing pinned publishers without bundling or executing a Python launcher.
LEGACY_LAUNCHER_SHA256 = "5d6e135be4aa5ae4c418fa7219926e913cac7a59702ea23060d9d2fbe62a7921"


def _retention_skips_backups(plist: Path) -> bool:
    try:
        with plist.open("rb") as stream:
            document = plistlib.load(stream)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    return isinstance(document, dict) and "--no-backup" in document.get("ProgramArguments", [])


def _artifact_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(path for path in root.rglob("*") if path.is_file() and not path.is_symlink()):
        relative = item.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        with item.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _expand(value: str | Path, home: Path) -> Path:
    raw = str(value)
    if raw == "~" or raw.startswith("~/"):
        raw = str(home) + raw[1:]
    return Path(os.path.abspath(Path(raw).expanduser()))


def _path(value: str | Path, home: Path) -> Path:
    return _expand(value, home).resolve()


def _valid_launcher(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return _file_digest(path) == LEGACY_LAUNCHER_SHA256
    except OSError:
        return False


def _check_stable_launcher(
    label: str,
    script_part: str,
    expected_launcher: Path,
    ok,
) -> Path | None:
    install_dir = expected_launcher.parent
    releases_dir = install_dir / "releases"
    current = install_dir / "current"

    ok(
        label + ".launcher",
        not install_dir.is_symlink() and install_dir.is_dir() and _valid_launcher(expected_launcher),
        f"launcher={script_part}; expected={expected_launcher}",
    )

    release = None
    current_detail = str(current)
    try:
        if (
            not install_dir.is_symlink()
            and not releases_dir.is_symlink()
            and releases_dir.is_dir()
            and current.is_symlink()
        ):
            raw_target = os.readlink(current)
            current_detail = f"target={raw_target}; releases={releases_dir}"
            if _RELEASE_TARGET_RE.fullmatch(raw_target):
                candidate = install_dir / raw_target
                if not candidate.is_symlink():
                    target = candidate.resolve(strict=True)
                    expected_release = install_dir.resolve(strict=True) / raw_target
                    if target.is_dir() and target == expected_release:
                        release = target
        elif current.exists() or current.is_symlink():
            current_detail = f"not a valid symlink under {releases_dir}: {current}"
        else:
            current_detail = f"missing symlink: {current}"
    except (OSError, RuntimeError) as exc:
        current_detail = f"{current}: {exc}"
    ok(label + ".current", release is not None, current_detail)
    return release


def _is_env_assignment(token: str) -> bool:
    return "=" in token and not token.startswith(("/", ".", "~")) and token.split("=", 1)[0].isidentifier()


def _command(command: str) -> tuple[list[str], dict[str, str]]:
    if not isinstance(command, str):
        raise ValueError("hook command must be a string")
    parts = shlex.split(command)
    environment = {}
    if parts and parts[0] == "env":
        parts.pop(0)
    while parts and _is_env_assignment(parts[0]):
        key, value = parts.pop(0).split("=", 1)
        environment[key] = value
    return parts, environment


def _option(parts: list[str], name: str) -> str | None:
    for index, part in enumerate(parts):
        if part.startswith(name + "="):
            return part.split("=", 1)[1]
        if part == name and index + 1 < len(parts):
            return parts[index + 1]
    return None


def _check_interpreter(
    label: str,
    interpreter: str,
    home: Path,
    verify_codex_python: bool,
    add,
    ok,
) -> None:
    """Verify the hook interpreter exists, is executable, and matches pinned Python for Codex."""
    try:
        located = shutil.which(interpreter) if "/" not in interpreter else interpreter
        executable = _path(located, home) if located else None
        is_executable = bool(executable and executable.is_file() and os.access(executable, os.X_OK))
    except (OSError, RuntimeError, ValueError):
        executable = None
        is_executable = False
    if not is_executable or not verify_codex_python:
        ok(label + ".interpreter", is_executable, interpreter)
        return
    try:
        same_python = bool(sys.executable) and os.path.samefile(executable, sys.executable)
    except OSError as exc:
        add(
            label + ".interpreter",
            "WARN",
            f"unverified ({exc}): {interpreter}; run doctor with the trusted pinned Python",
        )
        return
    if same_python:
        add(label + ".interpreter", "OK", interpreter)
        return
    pinned = sys.executable or "current Python"
    add(
        label + ".interpreter",
        "WARN",
        f"unverified ({interpreter} differs from {pinned}); run doctor with the trusted pinned Python",
    )


def diagnose(home: Path | None = None) -> dict:
    explicit_home = home is not None
    home = (home or Path.home()).expanduser().resolve()
    def provider_home(default: str, *variables: str) -> Path:
        if not explicit_home:
            value = next((os.environ[name] for name in variables if os.environ.get(name)), None)
            if value is not None:
                return _expand(value, home)
        return home / default

    codex_home = provider_home('.codex', 'CODEX_HOME')
    claude_home = provider_home('.claude', 'CLAUDE_CONFIG_DIR', 'CLAUDE_DIR')
    gemini_home = provider_home('.gemini', 'GEMINI_HOME')
    configured = os.environ.get("AI_USAGE_DB_PATH")
    db = _path(configured or home / DEFAULT_DB_RELATIVE_PATH, home)
    now = datetime.now(timezone.utc)
    checks = []

    def add(check, status, detail, **values):
        checks.append({"check": check, "status": status, "detail": detail, **values})

    def ok(check, condition, detail, failure="FAIL", **values):
        add(check, "OK" if condition else failure, detail, **values)

    def load(path, check):
        try:
            document = json.loads(path.read_text())
            if not isinstance(document, dict):
                raise ValueError("expected a JSON object")
            add(check, "OK", str(path))
            return document
        except (OSError, ValueError) as exc:
            add(check, "FAIL", f"{path}: {exc}")
            return None

    ok("db.exists", db.is_file(), str(db), path=str(db), exists=db.is_file())
    if db.is_file():
        connection = None
        try:
            add("db.size", "OK", f"{db.stat().st_size} bytes", size_bytes=db.stat().st_size)
            # immutable prevents SQLite from creating or changing WAL/SHM files.
            # Live WAL data is explicitly reported as unavailable, never silently omitted.
            wal = Path(str(db) + "-wal")
            if wal.exists() and wal.stat().st_size > 32:
                add("db.wal", "WARN", "live WAL present; checks describe the checkpointed snapshot")
            connection = sqlite3.connect(
                f"file:{quote(str(db), safe='/')}?mode=ro&immutable=1", uri=True
            )
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            ok("db.user_version", version == SCHEMA_VERSION, str(version), "WARN", user_version=version)
            integrity = [row[0] for row in connection.execute("PRAGMA quick_check")]
            ok("db.quick_check", integrity == ["ok"], "; ".join(integrity), integrity_check=integrity)
            providers = {key: {"sessions": 0, "events": 0, "last_write": None}
                         for key in ("codex", "claude-code", "antigravity")}
            for table, key in (("sessions", "sessions"), ("token_events", "events")):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                if not columns:
                    raise ValueError(f"missing table: {table}")
                provider = "COALESCE(NULLIF(provider, ''), 'antigravity')" if "provider" in columns else "'antigravity'"
                last = "MAX(updated_at)" if "updated_at" in columns else "NULL"
                for name, count, updated in connection.execute(
                    f"SELECT {provider}, COUNT(*), {last} FROM {table} GROUP BY 1"
                ):
                    row = providers.setdefault(name, {"sessions": 0, "events": 0, "last_write": None})
                    row[key] = count
                    if updated and (not row["last_write"] or updated > row["last_write"]):
                        row["last_write"] = updated
            for name, row in sorted(providers.items()):
                status = "OK"
                note = ""
                try:
                    written = datetime.fromisoformat(row["last_write"].replace("Z", "+00:00"))
                    written = written.replace(tzinfo=written.tzinfo or timezone.utc)
                    age = (now - written).total_seconds()
                    if age > STALE_SECONDS:
                        status, note = "WARN", " STALE"
                except (AttributeError, TypeError, ValueError):
                    status, note = "WARN", " no valid last write time"
                add(f"provider.{name}", status,
                    f"sessions={row['sessions']} events={row['events']} last_write={row['last_write']}{note}", **row)
        except (OSError, sqlite3.Error, ValueError) as exc:
            add("db.read", "FAIL", str(exc))
        finally:
            if connection is not None:
                connection.close()

    def inspect(name, event, handler, provider_home):
        prefix = f"{name}.{event}"
        try:
            parts, environment = _command(handler.get("command", ""))
            if len(parts) < 2:
                return False
            root = provider_home.resolve() / "usage-publisher"

            def publisher_path(value: str) -> Path:
                path = _expand(value, home)
                # Setup may have used a symlink to HOME or to the provider
                # home. Keep every component within the publisher tree literal
                # so release and executable symlinks are still detected.
                for publisher in reversed(path.parents):
                    if publisher.name == root.name and publisher.parent.resolve() == root.parent:
                        return root / path.relative_to(publisher)
                return path

            stable_native = (name == "codex" and parts[1] == "codex-hook"
                             and Path(parts[0]).is_absolute() and publisher_path(parts[0]) == root / "launch.py")
            native = stable_native or (parts[1] == f"{name}-hook" and Path(parts[0]).name == "ai-usage-dashboard")
            script = parts[1]
            legacy_name = {"codex": "codex_usage_writer.py", "claude": "claude_usage_writer.py", "agy": "agy_usage_writer.py"}[name]
            legacy = (Path(script).is_absolute() or script.startswith("~/")) and (
                publisher_path(script) == root / "launch.py" or Path(script).name == legacy_name
            )
            if native:
                if not (Path(parts[0]).is_absolute() or parts[0].startswith("~/")):
                    return False
                path = publisher_path(parts[0])
                if not stable_native and (path.parent.parent != root / "releases" or not re.fullmatch(r"[0-9a-f]{64}", path.parent.name)):
                    return False
            elif legacy:
                if name == "codex" and not Path(parts[0]).name.lower().startswith("python"):
                    # The old installer allowed a custom absolute interpreter only
                    # for its complete, ordered, publisher-owned command shape.
                    interpreter = Path(parts[0])
                    raw_parts = shlex.split(handler.get("command", ""))
                    command_prefix = ["PYTHONDONTWRITEBYTECODE=1"]
                    pin = environment.get("CODEX_USAGE_PUBLISHER_SHA256")
                    if pin is not None:
                        command_prefix.append("CODEX_USAGE_PUBLISHER_SHA256=" + pin)
                    script_path = publisher_path(script)
                    relative_script = script_path.relative_to(root)
                    valid_script = script_path == root / "launch.py" or (
                        len(relative_script.parts) == 4
                        and relative_script.parts[0] == "releases"
                        and re.fullmatch(r"[0-9a-f]{64}", relative_script.parts[1])
                        and relative_script.parts[2:] == ("scripts", legacy_name)
                    )
                    valid_pin = pin is None
                    if pin and re.fullmatch(r"[0-9a-f]{64}", pin):
                        if script_path == root / "launch.py":
                            try:
                                valid_pin = os.readlink(root / "current") == f"releases/{pin}"
                            except OSError:
                                pass
                        else:
                            valid_pin = relative_script.parts[:2] == ("releases", pin)
                    if not (raw_parts == command_prefix + parts
                            and len(parts) == 6 and interpreter.is_absolute()
                            and Path(script).is_absolute() and valid_script and valid_pin
                            and handler.get("type") == "command"
                            and set(environment) <= {"PYTHONDONTWRITEBYTECODE", "CODEX_USAGE_PUBLISHER_SHA256"}
                            and environment.get("PYTHONDONTWRITEBYTECODE") == "1"
                            and parts[2] == "--db" and Path(parts[3]).is_absolute()
                            and parts[4] == "--deadline-seconds"
                            and parts[5] in ("2.5", "25", "25.0")):
                        return False
                path = publisher_path(script)
                try:
                    path.relative_to(root)
                except ValueError:
                    return False
            else:
                return False
        except (OSError, ValueError, RuntimeError):
            return False
        ok(prefix + ".type", handler.get("type") == "command", f"type={handler.get('type')}")
        pinned = _option(parts, "--db") or environment.get("AI_USAGE_DB_PATH")
        ok(prefix + ".db", bool(pinned) and _path(pinned, home) == db, f"pinned={pinned}; resolved={db}")
        is_async = handler.get("async", False)
        ok(prefix + ".sync", name != "codex" or is_async is False, f"async={is_async}")
        if native:
            safe = (not root.is_symlink() and not (root/"releases").is_symlink() and
                    not path.parent.is_symlink() and not path.is_symlink() and
                    path.is_file() and os.access(path, os.X_OK))
            digest = None
            if safe:
                try:
                    digest = _file_digest(path)
                except OSError:
                    pass
            release = root / "releases" / (digest or "") / "ai-usage-dashboard" if stable_native else path
            valid = digest is not None and (stable_native or digest == path.parent.name)
            if stable_native:
                valid = bool(valid and not release.parent.is_symlink() and not release.is_symlink()
                             and release.is_file() and os.access(release, os.X_OK))
                if valid:
                    try:
                        valid = _file_digest(release) == digest
                    except OSError:
                        valid = False
            ok(prefix + ".release", valid, f"deployed={digest}; release={release}")
            current = PROJECT_ROOT / "target/release/ai-usage-dashboard"
            if current.is_file() and digest:
                try:
                    current_hash = _file_digest(current)
                    ok(prefix + ".digest", digest == current_hash, f"deployed={digest}; current={current_hash}", "WARN")
                except OSError as exc:
                    add(prefix + ".digest", "WARN", str(exc))
            return True
        # Existing frozen Python publishers continue to be inspected without executing them.
        _check_interpreter(prefix, parts[0], home, name == "codex", add, ok)
        if name == "codex" and path.name == "launch.py":
            release = _check_stable_launcher(prefix, script, root / "launch.py", ok)
            path = release / "scripts" / legacy_name if release else None
        else:
            release = path.parent.parent
        valid = bool(path and not path.is_symlink() and path.is_file() and release and not release.is_symlink())
        digest = None
        if valid:
            try:
                digest = _artifact_digest(release)
            except OSError:
                pass
        ok(prefix + ".release", bool(digest and digest == release.name), f"deployed={digest}; release={release}")
        add(prefix + ".digest", "WARN" if digest else "FAIL", "Legacy Python publisher cannot be compared to the native executable.")
        if name == "codex" and path and path.name == legacy_name and publisher_path(script) != root / "launch.py":
            ok(prefix + ".pinned_digest", environment.get("CODEX_USAGE_PUBLISHER_SHA256") == digest and digest is not None,
               f"pinned={environment.get('CODEX_USAGE_PUBLISHER_SHA256')}")
        return True

    for name, provider_home, filename in (("codex", codex_home, "hooks.json"), ("claude", claude_home, "settings.json")):
        document = load(provider_home / filename, f"{name}.config")
        hooks = document.get("hooks", {}) if document else {}
        if not isinstance(hooks, dict):
            add(f"{name}.hooks", "FAIL", "hooks must be an object")
            hooks = {}
        for event in EVENTS[name]:
            groups = hooks.get(event, [])
            handlers = [h for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list)
                        for h in g["hooks"] if isinstance(h, dict)] if isinstance(groups, list) else []
            selected = [h for h in handlers if inspect(name, event, h, provider_home)]
            ok(f"{name}.{event}.present", len(selected) == 1, f"{len(selected)} usage hooks")

    agy = load(gemini_home / "config/hooks.json", "agy.config")
    malformed = []

    def walk(value, location="hooks"):
        if isinstance(value, list):
            for index, entry in enumerate(value):
                if not isinstance(entry, dict):
                    malformed.append(f"{location}[{index}]")
                else:
                    walk(entry, f"{location}[{index}]")
        elif isinstance(value, dict):
            if "type" in value or "command" in value or (not value and "[" in location):
                command = value.get("command")
                if not isinstance(command, str) or not command.strip():
                    malformed.append(location)
            else:
                for key, item in value.items():
                    if isinstance(item, (list, dict)):
                        walk(item, f"{location}.{key}")
                    elif "[" in location:
                        malformed.append(location)

    if agy is not None:
        walk(agy)
    ok("agy.entries", not malformed, "malformed entries: " + (", ".join(malformed) or "none"))
    writers = []
    for event in EVENTS["agy"]:
        handlers = []
        for entry in (agy or {}).values():
            if isinstance(entry, dict) and entry.get("enabled", True) is not False:
                event_handlers = entry.get(event, [])
                if isinstance(event_handlers, list):
                    handlers.extend(h for h in event_handlers if isinstance(h, dict))
        selected = [h for h in handlers if inspect("agy", event, h, gemini_home)]
        legacy = []
        # The old external tracker had an enabled named Stop handler. Do not
        # infer its presence from unrelated entries, events or shell wrappers.
        if event == "Stop":
            for name in ("agy-token-tracker", "usage-writer"):
                entry = (agy or {}).get(name)
                if not isinstance(entry, dict) or entry.get("enabled", True) is False:
                    continue
                hooks = entry.get("Stop", [])
                for handler in hooks if isinstance(hooks, list) else []:
                    if not isinstance(handler, dict) or handler.get("type", "command") != "command":
                        continue
                    try:
                        parts, environment = _command(handler.get("command", ""))
                        if (len(parts) < 2 or not Path(parts[0]).name.lower().startswith("python")
                                or Path(parts[1]).name != "track_usage.py"):
                            continue
                        # Only the tracker and its optional database argument are
                        # a legacy invocation, not an unrelated shell pipeline.
                        arguments = parts[2:]
                        if arguments and not (
                            len(arguments) == 2 and arguments[0] == "--db"
                            and arguments[1] and not arguments[1].startswith("-")
                            or len(arguments) == 1 and arguments[0].startswith("--db=")
                            and arguments[0] != "--db="
                        ):
                            continue
                        destination = _option(parts, "--db") or environment.get("AI_USAGE_DB_PATH") or configured or home / DEFAULT_DB_RELATIVE_PATH
                        legacy.append(handler)
                        ok(f"agy.db.{len(legacy)}", _path(destination, home) == db, f"destination={destination}; resolved={db}")
                    except (TypeError, ValueError) as exc:
                        add("agy.command", "FAIL", str(exc))
            if legacy:
                add("agy.Stop.legacy", "WARN", "Legacy Antigravity tracker detected; verify its capture configuration.")
        writers.extend(selected)
        writers.extend(legacy)
        count = len(selected) + len(legacy)
        ok(f"agy.{event}.present", count == 1, f"{len(selected)} native hooks; {len(legacy)} legacy hooks",
           "WARN" if event == "PostInvocation" and count == 0 else "FAIL")
    ok("agy.writer", bool(writers), f"{len(writers)} usage-writer entries")

    plist = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    ok("retention.plist", plist.is_file(), str(plist), "WARN")
    try:
        result = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
                                capture_output=True, text=True, timeout=10, check=False)
        ok("retention.loaded", result.returncode == 0,
           "loaded" if result.returncode == 0 else "not loaded", "WARN")
    except (OSError, subprocess.SubprocessError) as exc:
        add("retention.loaded", "WARN", f"not loaded: {exc}")
    log = home / ".codex/usage-retention/retention.log"
    try:
        last_line = ""
        with log.open(errors="replace") as stream:
            for line in stream:
                last_line = line.rstrip("\n")
        ok("retention.log", bool(last_line), last_line or "empty log", "WARN", last_line=last_line)
    except OSError as exc:
        add("retention.log", "WARN", str(exc))
    try:
        backups = db.parent / "backups"
        files = [path for path in backups.iterdir() if path.is_file()] if backups.is_dir() else []
        if files:
            newest = max(files, key=lambda path: path.stat().st_mtime)
            age = (now.timestamp() - newest.stat().st_mtime)
            ok("backups.newest", age <= STALE_SECONDS,
               f"{newest}; age={age / 3600:.1f}h", "WARN", path=str(newest), age_seconds=age)
        elif _retention_skips_backups(plist):
            add("backups.newest", "OK", "backups disabled (retention runs with --no-backup)")
        else:
            add("backups.newest", "WARN", f"no backups in {backups}")
    except OSError as exc:
        add("backups.newest", "WARN", str(exc))
    statuses = {check["status"] for check in checks}
    code = 1 if "FAIL" in statuses else 2 if "WARN" in statuses else 0
    return {"db_path": str(db), "status": "FAIL" if code == 1 else "WARN" if code == 2 else "OK",
            "exit_code": code, "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print structured JSON")
    parser.add_argument("--home", type=Path, help="inspect configs and defaults under this HOME")
    args = parser.parse_args(argv)
    report = diagnose(args.home)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        rows = [["CHECK", "STATUS", "DETAIL"]] + [[row["check"], row["status"], row["detail"]] for row in report["checks"]]
        widths = [max(len(row[i]) for row in rows) for i in range(2)]
        for row in rows:
            print(f"{row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  {row[2]}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
