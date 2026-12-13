"""快捷键分组服务测试"""
from app.core.models.shortcut import Shortcut
from app.core.services.shortcut_service import ShortcutService


def test_default_groups_loaded(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    groups = svc.get_groups()
    assert len(groups) >= 1
    default = [g for g in groups if g.name == "默认分组"][0]
    assert len(default.shortcuts) == 6
    assert default.shortcuts[0].name == "返回主页"


def test_default_group_commands_correct(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    groups = svc.get_groups()
    default = [g for g in groups if g.name == "默认分组"][0]
    remount = [s for s in default.shortcuts if s.name == "remount"][0]
    assert remount.commands == ["adb root", "adb remount"]
    assert remount.interval == 1.0
    assert remount.loop_count == 1


def test_add_group(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    gid = svc.add_group("新分组")
    assert gid
    g = svc.get_group(gid)
    assert g.name == "新分组"
    assert len(g.shortcuts) == 0


def test_update_group(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    gid = svc.add_group("tmp")
    svc.update_group(gid, "renamed")
    assert svc.get_group(gid).name == "renamed"


def test_remove_group(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    n = len(svc.get_groups())
    gid = svc.add_group("tmp")
    svc.remove_group(gid)
    assert len(svc.get_groups()) == n


def test_add_shortcut(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    gid = svc.add_group("g")
    sc = Shortcut(name="sc1", commands=["adb devices"], interval=0.5, loop_count=2)
    sid = svc.add_shortcut(gid, sc)
    assert sid
    g = svc.get_group(gid)
    assert len(g.shortcuts) == 1
    assert g.shortcuts[0].name == "sc1"


def test_update_shortcut(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    gid = svc.add_group("g")
    sc = Shortcut(name="sc1", commands=["adb devices"])
    sid = svc.add_shortcut(gid, sc)
    sc.name = "renamed"
    svc.update_shortcut(sc)
    assert svc.get_shortcut(sid).name == "renamed"


def test_remove_shortcut(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    gid = svc.add_group("g")
    sc = Shortcut(name="sc1", commands=["adb devices"])
    sid = svc.add_shortcut(gid, sc)
    svc.remove_shortcut(sid)
    assert svc.get_shortcut(sid) is None


def test_persist_after_reload(tmp_config, qt_app):
    svc = ShortcutService(tmp_config)
    gid = svc.add_group("persisted")
    svc.add_shortcut(gid, Shortcut(name="x", commands=["adb shell ls"]))
    tmp_config.flush()
    svc2 = ShortcutService(tmp_config)
    assert svc2.get_group(gid) is not None
    assert len(svc2.get_group(gid).shortcuts) == 1
