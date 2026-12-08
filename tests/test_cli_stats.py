from __future__ import annotations

import json
from datetime import datetime, timezone

from bug_prospector.cli.main import _llm_cost_by_outcome
from bug_prospector.core.models.record import GenerationInfo
from tests.core.test_storage import _record


def test_llm_cost_by_outcome_groups_by_current_generation_status(tmp_path):
    confirmed, untried = _record("bug-1"), _record("bug-2")
    confirmed.reproduction.generation = GenerationInfo(
        status="confirmed", attempts=1, detail="", provider="p", attempted_at=datetime.now(timezone.utc),
    )
    usage = tmp_path / "llm-usage"
    usage.mkdir()
    lines = [
        {"bug_id": "bug-1", "kind": "generate", "total_cost_usd": 1.5},
        {"bug_id": "bug-1", "kind": "review", "total_cost_usd": 0.5},
        {"bug_id": "bug-2", "kind": "screen", "total_cost_usd": 0.25},
        {"bug_id": "other", "kind": "generate", "total_cost_usd": 9.0},   # 対象外のレコード
    ]
    (usage / "p.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + '\n{"bug_id": "bug-1", "kin\n',  # 書きかけの行
        encoding="utf-8",
    )

    cost = _llm_cost_by_outcome(usage, {"bug-1": confirmed, "bug-2": untried})

    assert cost["calls"] == 3
    assert cost["total_usd"] == 2.25
    assert cost["by_generation_status"] == {"confirmed": 2.0, "(no generation)": 0.25}
    assert cost["by_kind"] == {"generate": 1.5, "review": 0.5, "screen": 0.25}
    assert cost["broken_lines"] == 1


def test_llm_cost_without_usage_dir(tmp_path):
    assert _llm_cost_by_outcome(tmp_path / "none", {})["calls"] == 0
