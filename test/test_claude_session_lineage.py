from hashlib import sha256
from pathlib import Path

from src.parsers.claude_session_lineage import recover_claude_session_parents


def _source_hash(path: Path) -> str:
    return sha256(str(path.resolve()).encode("utf-8")).hexdigest()


def test_recovers_pruned_children_from_verified_capture_paths(tmp_path):
    projects = tmp_path / "projects"
    project = projects / "workspace"
    project.mkdir(parents=True)
    (project / "current.jsonl").touch()
    hashes = {
        "current": (_source_hash(project / "current.jsonl"),),
        "historical": (_source_hash(project / "historical.jsonl"),),
        "agent-current": (_source_hash(project / "current/subagents/agent-current.jsonl"),),
        "agent-historical": (_source_hash(project / "historical/subagents/agent-historical.jsonl"),),
    }

    assert recover_claude_session_parents(projects, hashes, ()) == {
        ("claude-code", "agent-current"): ("claude-code", "current"),
        ("claude-code", "agent-historical"): ("claude-code", "historical"),
    }


def test_requires_verified_paths_and_omits_ambiguous_or_known_children(tmp_path):
    project = tmp_path / "projects" / "workspace"
    project.mkdir(parents=True)
    other = tmp_path / "missing" / "workspace"
    hashes = {
        "one": (_source_hash(project / "one.jsonl"),),
        "two": (_source_hash(project / "two.jsonl"),),
        "unverified": (_source_hash(other / "unverified.jsonl"),),
        "../unsafe": (_source_hash(project / "../unsafe.jsonl"),),
        "agent-ambiguous": (
            _source_hash(project / "one/subagents/agent-ambiguous.jsonl"),
            _source_hash(project / "two/subagents/agent-ambiguous.jsonl"),
        ),
        "agent-known": (_source_hash(project / "one/subagents/agent-known.jsonl"),),
        "agent-bad-hash": ("invalid",),
        "agent-unverified": (_source_hash(project / "unverified/subagents/agent-unverified.jsonl"),),
        "agent-unsafe": (_source_hash(project / "../unsafe/subagents/agent-unsafe.jsonl"),),
        "agent-../invalid": (_source_hash(project / "one/subagents/agent-../invalid.jsonl"),),
    }

    assert recover_claude_session_parents(project.parent, hashes, {"agent-known"}) == {}


def test_cache_uses_resolved_project_dirs_and_returns_fresh_results(tmp_path):
    projects = tmp_path / "projects"
    target = tmp_path / "workspace"
    target.mkdir()
    hashes = {
        "driver": (_source_hash(target / "driver.jsonl"),),
        "agent-child": (_source_hash(target / "driver/subagents/agent-child.jsonl"),),
    }
    assert recover_claude_session_parents(projects, hashes, ()) == {}

    projects.mkdir()
    (projects / "alias").symlink_to(target, target_is_directory=True)
    key = ("claude-code", "agent-child")
    recovered = recover_claude_session_parents(projects, hashes, ())
    assert recovered.pop(key) == ("claude-code", "driver")
    assert key in recover_claude_session_parents(projects, hashes, ())
    assert recover_claude_session_parents(projects, hashes, {"agent-child"}) == {}
    assert recover_claude_session_parents(projects, {"driver": hashes["driver"]}, ()) == {}
    (projects / "alias").unlink()
    assert recover_claude_session_parents(projects, hashes, ()) == {}


def test_skips_paths_with_unencodable_components(tmp_path):
    projects = tmp_path / "projects"
    project = projects / "workspace"
    project.mkdir(parents=True)
    hashes = {
        "driver": (_source_hash(project / "driver.jsonl"),),
        "driver-\udcff": ("invalid",),
        "agent-invalid-\udcff": ("invalid",),
        "agent-child": (_source_hash(project / "driver/subagents/agent-child.jsonl"),),
    }

    assert recover_claude_session_parents(projects, hashes, ()) == {
        ("claude-code", "agent-child"): ("claude-code", "driver"),
    }
