import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = json.loads((ROOT / "test/fixtures/capability_examples.json").read_text())


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example["name"])
def test_guide_matches_examples_shared_with_native_backend(example):
    if not shutil.which("node"):
        pytest.skip("Node.js is required for guide parity")
    guide = (ROOT / "docs/capability-simulator.html").read_text()
    script = guide.split('<script id="capability-calculator">', 1)[1].split("</script>", 1)[0]
    program = script + "\nconst e = JSON.parse(process.argv[1]); console.log(JSON.stringify(scoreCapability(e.source, e.destination, e.baseline, e.weight)));"
    result = subprocess.run(
        ["node", "-e", program, json.dumps(example)],
        capture_output=True,
        text=True,
        check=True,
    )
    guide_score = json.loads(result.stdout)
    # The Rust capability test verifies these same checked-in expected values.
    assert guide_score["coding_gap"] == pytest.approx(example["expected_gap"])
    assert guide_score["credited_savings_usd"] == pytest.approx(example["expected_savings"])
    assert guide_score["status"] == example["expected_status"]
    if "expected_frontiercode_loss" in example:
        assert guide_score["frontiercode_loss"] == example["expected_frontiercode_loss"]
    assert f'{guide_score["credited_savings_usd"]:.2f}' == f'{example["expected_savings"]:.2f}'
