"""AI 生成媒体生命周期专项测试（终审：2h 自动清理 + 迁移文件豁免）。

核心业务规则：
  1. generated_images/、generated_audio/ 中超过 2 小时保留期的文件被自动清理；
  2. 学生已迁移到其他目录的文件不被清理；
  3. 2 小时内的新文件被保留（在每类 5 个上限内）；
  4. 周期清扫（cleanup_expired_generated_media）不依赖新文件保存触发。

执行：cd backend && python -m pytest tests/test_media_lifecycle.py -v
"""
import os
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("ENV", "development")

from tasks import cleanup_expired_generated_media
from routers import proxy_common


def _touch(path: Path, age_hours: float):
    """创建文件并设置 mtime 为 age_hours 小时前。"""
    path.write_bytes(b"x" * 10)
    old = time.time() - age_hours * 3600
    os.utime(path, (old, old))


def _setup_workspace(tmp_path, monkeypatch):
    """构造临时工作区：s1 学生，含过期/未过期生成文件与迁移文件。"""
    ws = tmp_path / "s1"
    img_dir = ws / "generated_images"
    aud_dir = ws / "generated_audio"
    moved_dir = ws / "my_notes"
    img_dir.mkdir(parents=True)
    aud_dir.mkdir(parents=True)
    moved_dir.mkdir(parents=True)

    _touch(img_dir / "old_img.png", age_hours=3)       # 超 2h → 应清理
    _touch(img_dir / "new_img.png", age_hours=0.5)     # 未超 2h → 保留
    _touch(aud_dir / "old_audio.mp3", age_hours=5)     # 超 2h → 应清理
    _touch(moved_dir / "saved.png", age_hours=10)      # 已迁移 → 保留（即使很旧）

    monkeypatch.setattr(proxy_common, "_WORKSPACE_BASE", tmp_path)
    return ws


def test_expired_generated_media_cleaned_moved_files_kept(tmp_path, monkeypatch):
    """超 2h 生成文件被清理；未过期与已迁移文件保留。"""
    ws = _setup_workspace(tmp_path, monkeypatch)

    removed = cleanup_expired_generated_media()

    assert removed == 2, f"应清理 2 个过期文件，实际 {removed}"
    assert not (ws / "generated_images" / "old_img.png").exists(), "超 2h 图片应被清理"
    assert not (ws / "generated_audio" / "old_audio.mp3").exists(), "超 2h 音频应被清理"
    assert (ws / "generated_images" / "new_img.png").exists(), "未超 2h 文件应保留"
    assert (ws / "my_notes" / "saved.png").exists(), "已迁移到其他目录的文件不应被清理"


def test_no_expired_files_no_removal(tmp_path, monkeypatch):
    """无过期文件时不删除任何文件。"""
    ws = tmp_path / "s1"
    img_dir = ws / "generated_images"
    img_dir.mkdir(parents=True)
    _touch(img_dir / "fresh.png", age_hours=0.1)

    monkeypatch.setattr(proxy_common, "_WORKSPACE_BASE", tmp_path)

    removed = cleanup_expired_generated_media()
    assert removed == 0
    assert (img_dir / "fresh.png").exists()


def test_missing_workspace_dir_safe(tmp_path, monkeypatch):
    """工作区目录不存在时静默返回 0（不抛异常）。"""
    monkeypatch.setattr(proxy_common, "_WORKSPACE_BASE", tmp_path / "nonexistent")
    assert cleanup_expired_generated_media() == 0


if __name__ == "__main__":
    _failed = 0
    for name, fn, args in [
        ("过期清理+迁移豁免", test_expired_generated_media_cleaned_moved_files_kept, None),
        ("无过期不删除", test_no_expired_files_no_removal, None),
        ("目录缺失安全", test_missing_workspace_dir_safe, None),
    ]:
        import traceback, types
        import pathlib, tempfile
        try:
            tmp = pathlib.Path(tempfile.mkdtemp())
            mp = types.SimpleNamespace(setattr=lambda o, k, v: setattr(o, k, v))
            fn(tmp, mp)
            print(f"  [PASS] {name}")
        except Exception:
            traceback.print_exc()
            _failed += 1
            print(f"  [FAIL] {name}")
    print(f"\n{'全部通过' if _failed == 0 else f'{_failed} 个失败'}")
    sys.exit(1 if _failed else 0)
