"""导入、改正文、切换 user，以及恢复后必须重新扫描才生效。"""
from __future__ import annotations

from pathlib import Path

from agent.core.perception.perception_engine import PerceptionBuilder
from agent.core.skills.registry import SkillRegistry
from agent.core.skills.repository import SkillRepository
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.conversation import Message, Session


def _repo(tmp_path: Path):
    root = tmp_path / "skills"
    root.mkdir()
    storage = RuntimeStorage.open(tmp_path / "agent.db")
    return root, SkillRepository(root, db=storage.db), storage


def test_import_then_update_then_assign_user(tmp_path: Path):
    root, repo, storage = _repo(tmp_path)
    created = repo.import_skill(name="flow", description="流程", body="## 步骤\n\n1. a")
    assert created.ok and created.source == "system" and created.revision == 1
    registry = SkillRegistry(skill_dirs=[root])
    assert registry.get("flow").source == "system"
    assert registry.get("flow").body == "## 步骤\n\n1. a"

    updated = repo.import_skill(name="flow", description="流程", body="## 步骤\n\n1. b")
    assert updated.ok and updated.revision == 2
    assert registry.get("flow").body == "## 步骤\n\n1. a"
    registry.reload()
    assert registry.get("flow").body == "## 步骤\n\n1. b"

    assigned = repo.assign_user("flow", "alice")
    assert assigned.ok and assigned.source == "user" and assigned.revision == 3
    registry.reload()
    assert registry.get("flow").owner == "alice"
    assert [item.name for item in registry.freeze().selected] == []
    assert [item.name for item in registry.freeze(user_id="alice").selected] == ["flow"]

    blocked = repo.import_skill(name="flow", description="流程", body="## 步骤\n\n1. c")
    assert blocked.ok is False and blocked.code == "user_owned"
    with storage.db.read() as conn:
        rows = conn.execute(
            "SELECT revision, source FROM skill_versions WHERE name='flow' ORDER BY revision"
        ).fetchall()
    assert rows == [(1, "system"), (2, "system"), (3, "user")]


def test_import_does_not_replace_an_unreadable_user_skill(tmp_path: Path):
    root, repo, _storage = _repo(tmp_path)
    folder = root / "flow"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: flow\nsource: user\n---\n\n# 未完成\n", encoding="utf-8")
    result = repo.import_skill(name="flow", description="流程", body="# 覆盖")
    assert result.ok is False and result.code == "user_owned"
    assert "未完成" in (folder / "SKILL.md").read_text(encoding="utf-8")


def test_restore_is_visible_only_after_rescan(tmp_path: Path):
    root, repo, _storage = _repo(tmp_path)
    repo.import_skill(name="flow", description="流程", body="## 步骤\n\n1. a")
    repo.import_skill(name="flow", description="流程", body="## 步骤\n\n1. b")
    registry = SkillRegistry(skill_dirs=[root])
    assert "1. b" in registry.get("flow").body

    restored = repo.restore("flow", 1)
    assert restored.ok
    assert "1. b" in registry.get("flow").body
    registry.reload()
    assert "1. a" in registry.get("flow").body
    assert registry.get("flow").source == "system"


def test_version_record_failure_does_not_block_directory_load(tmp_path: Path):
    root = tmp_path / "skills"
    folder = root / "flow"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: flow\ndescription: 流程\nsource: system\n---\n\n# flow\n",
        encoding="utf-8",
    )

    class Broken:
        def write(self):
            raise RuntimeError("db down")

    SkillRepository(root, db=Broken()).record(SkillRegistry(skill_dirs=[root]).loaded())
    assert SkillRegistry(skill_dirs=[root]).list_skills() == ["flow"]


def test_perception_receives_the_frozen_skill_summary(tmp_path: Path):
    root, repo, _storage = _repo(tmp_path)
    repo.import_skill(name="flow", description="整理流程", body="# 步骤")
    folder = root / "note"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: note\ndescription: 私人笔记\nsource: user\nowner: alice\n---\n\n# 笔记\n",
        encoding="utf-8",
    )
    registry = SkillRegistry(skill_dirs=[root])
    snapshot = registry.freeze(user_id="alice")
    session = Session(session_id="s")
    session.add_message(Message(role="user", content_text="问题"))
    messages = PerceptionBuilder().build(session, snapshots=(snapshot,)).messages
    skill_messages = [item["content"] for item in messages if "可用技能" in str(item.get("content"))]
    assert skill_messages
    assert "flow" in skill_messages[0] and "note" in skill_messages[0]
    system_only = registry.freeze()
    bare = PerceptionBuilder().build(
        session, snapshots=(system_only,),
    ).messages
    text = "\n".join(str(item.get("content")) for item in bare)
    assert "flow" in text and "note" not in text
