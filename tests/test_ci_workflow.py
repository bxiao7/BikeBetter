"""The CI workflow runs the tests and the browser smoke test on every PR and on main.

A bot-opened PR (the data refresh, via GITHUB_TOKEN) does not trigger this workflow,
so refresh-data.yml runs the same smoke test itself; test_data_refresh covers that.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github/workflows/ci.yml").read_text()


def test_ci_runs_on_pull_requests_and_pushes_to_main():
    assert re.search(r"\non:\s*\n\s*pull_request:", CI)
    assert re.search(r"push:\s*\n\s*branches:\s*\[main\]", CI)


def test_ci_runs_pytest_and_the_browser_smoke_test():
    assert "python -m pytest" in CI
    assert "scripts/browser_smoke.mjs" in CI


def test_ci_actions_are_pinned_to_a_commit():
    uses = re.findall(r"uses:\s*(\S+)", CI)
    assert uses and all(re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", item) for item in uses), uses
