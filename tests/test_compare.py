import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from calibration_ci import auroc2, brier, compare, ece, load_jsonl
from calibration_ci.cli import main

EX = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture(scope="session", autouse=True)
def examples():
    subprocess.run([sys.executable, str(EX / "make_examples.py")], check=True, capture_output=True)


def test_metrics_known_values():
    y, p = [1, 1, 0, 0], [0.9, 0.8, 0.3, 0.1]
    assert brier(y, p) == pytest.approx((0.01 + 0.04 + 0.09 + 0.01) / 4)
    assert auroc2(y, p) == 1.0
    assert auroc2([1, 0], [0.5, 0.5]) == 0.5
    assert ece([1, 0], [1.0, 0.0]) == 0.0


def test_auroc2_matches_bruteforce():
    rng = random.Random(1)
    y = [rng.randint(0, 1) for _ in range(200)]
    p = [round(rng.random(), 1) for _ in range(200)]  # many ties
    pos = [pi for yi, pi in zip(y, p) if yi]
    neg = [pi for yi, pi in zip(y, p) if not yi]
    brute = sum((a > b) + 0.5 * (a == b) for a in pos for b in neg) / (len(pos) * len(neg))
    assert auroc2(y, p) == pytest.approx(brute)


def test_harmless_change_passes():
    res = compare(load_jsonl(EX / "baseline.jsonl"), load_jsonl(EX / "current_ok.jsonl"), n_boot=300)
    assert not res.regressed


def test_overconfidence_is_caught():
    res = compare(load_jsonl(EX / "baseline.jsonl"), load_jsonl(EX / "current_regressed.jsonl"), n_boot=300)
    assert res.regressed
    failed = {r.name for r in res.results if r.regressed}
    assert "ece" in failed
    assert "accuracy" not in failed


def test_significance_prevents_flaky_failure_on_tiny_sets():
    rng = random.Random(3)
    base = {str(i): (rng.randint(0, 1), rng.random()) for i in range(20)}
    cur = {k: (y, min(1.0, p + rng.uniform(-0.1, 0.15))) for k, (y, p) in base.items()}
    strict = compare(base, cur, policy={"ece": 0.0}, n_boot=300, require_significance=False)
    lenient = compare(base, cur, policy={"ece": 0.0}, n_boot=300, require_significance=True)
    assert strict.regressed or not lenient.regressed  # significance can only make it more lenient
    assert not lenient.regressed


def test_cli_exit_codes(tmp_path):
    assert main(["compare", "--baseline", str(EX / "baseline.jsonl"),
                 "--current", str(EX / "current_ok.jsonl"), "--boot", "200"]) == 0
    out = tmp_path / "r.json"
    assert main(["compare", "--baseline", str(EX / "baseline.jsonl"),
                 "--current", str(EX / "current_regressed.jsonl"), "--boot", "200", "--json", str(out)]) == 1
    assert json.loads(out.read_text())["regressed"] is True
    assert main(["compare", "--baseline", "nope.jsonl", "--current", "nope.jsonl"]) == 2


def test_cli_reads_toml_config(tmp_path):
    cfg = tmp_path / "policy.toml"
    cfg.write_text('[thresholds]\naccuracy = 0.05\n\n[options]\nn_boot = 100\n')
    # with only an accuracy threshold, the overconfident run passes
    assert main(["compare", "--baseline", str(EX / "baseline.jsonl"),
                 "--current", str(EX / "current_regressed.jsonl"), "--config", str(cfg)]) == 0


def test_bad_rows_rejected(tmp_path):
    f = tmp_path / "bad.jsonl"
    f.write_text('{"id": "a", "correct": 1, "confidence": 1.4}\n')
    with pytest.raises(ValueError, match="outside"):
        load_jsonl(f)
    f.write_text('{"id": "a", "correct": 1, "confidence": 0.4}\n{"id": "a", "correct": 0, "confidence": 0.4}\n')
    with pytest.raises(ValueError, match="duplicate"):
        load_jsonl(f)


def test_pytest_fixture(calibration):
    calibration.check(EX / "baseline.jsonl", EX / "current_ok.jsonl", n_boot=200, ece=0.02)


def test_svg_and_markdown_outputs(tmp_path):
    import xml.etree.ElementTree as ET

    svg, md = tmp_path / "r.svg", tmp_path / "c.md"
    assert main(["compare", "--baseline", str(EX / "baseline.jsonl"), "--current", str(EX / "current_regressed.jsonl"),
                 "--boot", "50", "--svg", str(svg), "--markdown", str(md)]) == 1
    root = ET.fromstring(svg.read_text())
    assert root.tag.endswith("svg")
    assert svg.read_text().count("<circle") >= 4
    assert "Calibration regression" in md.read_text()


def test_csv_matches_jsonl_and_cli(tmp_path):
    from calibration_ci import load_records

    baseline = tmp_path / "base.jsonl"
    current = tmp_path / "now.csv"
    rows = [{"id": "a,1", "correct": True, "confidence": 0.9},
            {"id": "b", "correct": False, "confidence": 0.2}]
    rows.extend({"id": str(i), "correct": i % 2, "confidence": 0.5} for i in range(8))
    baseline.write_text("\n".join(map(json.dumps, rows)))
    extra = "".join(f"{i},{i % 2},0.5\n" for i in range(8))
    current.write_text('id,correct,confidence\n"a,1",true,0.9\nb,false,0.2\n' + extra, encoding="utf-8-sig")
    assert load_records(current) == load_records(baseline) == load_jsonl(baseline)
    assert main(["report", str(current)]) == 0
    assert main(["compare", "--baseline", str(baseline), "--current", str(current), "--boot", "0"]) == 0


def test_csv_without_ids_numbers_data_rows_from_one(tmp_path):
    from calibration_ci import load_records

    path = tmp_path / "run.CSV"
    path.write_text("correct,confidence\n0,0.1\n1,0.8\n")
    assert load_records(path) == {"1": (0, 0.1), "2": (1, 0.8)}


@pytest.mark.parametrize("data, message", [
    ("correct,confidence\n", "no rows"),
    ("id,correct,confidence\nx,1,.4\nx,0,.2", "duplicate id"),
    ("correct,confidence\nyes,0.5", "correct"),
    ("correct,confidence\ntrue,1.5", "outside"),
    ("correct,confidence\n0", "confidence"),
    ("correct,score\n1,0.9", "missing field"),
])
def test_csv_invalid_rows_are_cli_input_errors(tmp_path, capsys, data, message):
    path = tmp_path / "invalid.csv"
    path.write_text(data)
    assert main(["report", str(path)]) == 2
    assert message in capsys.readouterr().err
