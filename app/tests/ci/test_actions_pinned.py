import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]  # app/tests/ci/ -> repo root


def test_every_action_is_pinned_to_a_sha():
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows, "no workflow files found: is ROOT the repo root?"
    for wf in workflows:
        for line in wf.read_text().splitlines():
            m = re.search(r"uses:\s*([^\s#]+)", line)
            if m and not m.group(1).startswith("./"):
                assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", m.group(1)), f"{wf.name}: {line.strip()}"
