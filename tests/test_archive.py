"""archive 原文档案的会话存取 round-trip(方案 A, docs/compaction-plan.md)。

- save_session 带 archive → 落盘顶层 archive 键
- 不带/为空 → 不写该键(旧会话文件样式不变)
- 读回缺 key 补 [] 兼容旧文件
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.sessions import load_session_data, save_session


def test_roundtrip(tmp_path):
    p = tmp_path / "s.json"
    save_session(p, [{"role": "user", "content": "hi"}], archive=[
        {"role": "user", "content": "旧消息"},
        {"role": "user", "content": "(以下是此前对话的摘要)\n\n## Goal"},
    ])
    data = load_session_data(p)
    assert len(data["archive"]) == 2
    assert data["archive"][0]["content"] == "旧消息"

    save_session(p, [{"role": "user", "content": "hi2"}])
    assert "archive" not in load_session_data(p)  # 空档案不落键, 旧样式保持


def test_old_file_compat(tmp_path):
    p = tmp_path / "old.json"
    save_session(p, [{"role": "user", "content": "hi"}])
    assert (load_session_data(p).get("archive") or []) == []


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        test_roundtrip(Path(d))
        test_old_file_compat(Path(d))
    print("ok")
