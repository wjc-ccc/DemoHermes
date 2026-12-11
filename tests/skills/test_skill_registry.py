"""目录里的技能直接可见。user 技能只有所属用户通过 schema 才进入快照。"""
from agent.core.skills.base import load_skill
from agent.core.skills.registry import SkillRegistry


def _write(root, name, *, source="system", owner="", body="# body"):
    folder = root / name
    folder.mkdir(parents=True)
    lines = ["---", f"name: {name}", "description: 说明", f"source: {source}"]
    if owner:
        lines.append(f"owner: {owner}")
    lines.extend(["---", "", body, ""])
    (folder / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")


def test_directory_skills_are_visible_without_promotion(tmp_path):
    root = tmp_path / "skills"
    _write(root, "shared")
    registry = SkillRegistry(skill_dirs=[root])
    assert registry.list_skills() == ["shared"]
    snapshot = registry.freeze()
    assert "shared" in snapshot.render()[0].content
    assert snapshot.load("shared").body == "# body"


def test_user_skill_is_recalled_only_for_its_owner(tmp_path):
    root = tmp_path / "skills"
    _write(root, "shared", source="system")
    _write(root, "private_flow", source="user", owner="alice")
    registry = SkillRegistry(skill_dirs=[root])

    system_only = registry.freeze()
    assert [item.name for item in system_only.selected] == ["shared"]
    assert system_only.user_id == ""

    owned = registry.freeze(user_id="alice")
    assert [item.name for item in owned.selected] == ["private_flow", "shared"]
    assert owned.user_id == "alice"
    assert registry.freeze(user_id="bob").load("private_flow") is None
    assert owned.load("private_flow").body == "# body"


def test_invalid_user_identity_recalls_only_system_skills(tmp_path):
    root = tmp_path / "skills"
    _write(root, "shared")
    _write(root, "private_flow", source="user", owner="alice")
    registry = SkillRegistry(skill_dirs=[root])
    selected = registry.freeze(user_id="../alice")
    assert [item.name for item in selected.selected] == ["shared"]


def test_snapshot_renders_summary_and_loaded_body_from_same_refs(tmp_path):
    root = tmp_path / "skills"
    _write(root, "shared", body="# 步骤\n先读再写")
    snapshot = SkillRegistry(skill_dirs=[root]).freeze()
    assert snapshot.render() == snapshot.render()
    assert "- shared: 说明" in snapshot.render()[0].content
    assert snapshot.render_loaded("shared") == "已加载技能「shared」，请严格按以下说明执行：\n\n# 步骤\n先读再写"
    assert snapshot.render_loaded("missing") is None
    assert SkillRegistry(skill_dirs=[tmp_path / "none"]).freeze().render() == ()


def test_user_skill_without_owner_is_skipped(tmp_path):
    root = tmp_path / "skills"
    _write(root, "broken", source="user")
    _write(root, "shared")
    registry = SkillRegistry(skill_dirs=[root])
    assert registry.list_skills() == ["shared"]
    assert load_skill(root / "shared" / "SKILL.md").source == "system"
