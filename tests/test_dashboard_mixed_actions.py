import json
import tempfile
from pathlib import Path

from scripts.sync_formal_files import render_same_day_formal_decision_index


def test_dashboard_projects_mixed_actions_and_new_trial_opportunity():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "events" / "decisions").mkdir(parents=True)
        (root / "data" / "state").mkdir(parents=True)
        (root / "data" / "state" / "CURRENT.json").write_text(
            json.dumps({"generated_at_beijing": "2026-12-18T10:00:00+08:00"}),
            encoding="utf-8",
        )
        (root / "events" / "decisions" / "mixed.json").write_text(
            json.dumps(
                {
                    "event_type": "FORMAL_DECISION",
                    "decision_id": "fd-mixed-1",
                    "decision_time_beijing": "2026-12-18T09:59:00+08:00",
                    "presentation_binding": {
                        "full_content": """【当前正式判断】
1. 通信ETF国泰（515880）：Trial继续但不追加。
2. 红利低波100ETF博时（159307）：Confirm继续持有。
3. 旅游ETF富国（159766）：建议新建5,000元Trial，资金来自现金；仅为人工执行建议，不自动下单。

【最终管理动作】
1. 通信ETF国泰（515880）：Trial继续但不追加。
2. 红利低波100ETF博时（159307）：Confirm继续持有。
3. 旅游ETF富国（159766）：建议新建5,000元Trial，实际新增部署0元，待人工执行。"""
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        result = render_same_day_formal_decision_index(root, {})
        row = next(line for line in result.splitlines() if line.startswith("|09:59|"))
        assert "旅游ETF富国（159766）" in row.split("|")[3]
        assert row.split("|")[3] == "旅游ETF富国（159766）"
        assert "3. 旅游ETF富国（159766）" not in row.split("|")[3]
        assert row.split("|")[6] == "新建Trial建议、Trial继续、Confirm继续"
        assert "实际新增部署0元" in row
