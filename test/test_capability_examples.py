import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from src.parsers.capability_scoring import score_capability


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = json.loads((ROOT / "test/fixtures/capability_examples.json").read_text())


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example["name"])
def test_guide_and_backend_agree_on_synthetic_examples(example):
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
    backend_score = score_capability(
        SimpleNamespace(**example["source"]),
        SimpleNamespace(**example["destination"]),
        example["baseline"],
        example["weight"],
    )
    assert guide_score.keys() == backend_score.keys()
    for key, expected in backend_score.items():
        if isinstance(expected, (int, float)):
            assert guide_score[key] == pytest.approx(expected, abs=1e-12)
        else:
            assert guide_score[key] == expected
    assert backend_score["coding_gap"] == pytest.approx(example["expected_gap"])
    assert backend_score["credited_savings_usd"] == pytest.approx(example["expected_savings"])
    assert backend_score["status"] == example["expected_status"]
    if "expected_frontiercode_loss" in example:
        assert backend_score["frontiercode_loss"] == example["expected_frontiercode_loss"]
    assert f'{guide_score["credited_savings_usd"]:.2f}' == f'{example["expected_savings"]:.2f}'
