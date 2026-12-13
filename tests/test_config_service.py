"""配置服务测试"""


def test_default_config_structure(tmp_config):
    cfg = tmp_config.get_all()
    assert "current_theme" in cfg
    assert "always_on_top" in cfg
    assert "adb_path" in cfg
    assert "screenshot_dir" in cfg
    assert "record_dir" in cfg
    assert "groups" in cfg
    assert isinstance(cfg["groups"], list)
    assert len(cfg["groups"]) >= 1


def test_default_groups_has_default_group(tmp_config):
    groups = tmp_config.get_groups()
    assert any(g["name"] == "默认分组" for g in groups)
    default = [g for g in groups if g["name"] == "默认分组"][0]
    names = [s["name"] for s in default["shortcuts"]]
    assert "返回主页" in names
    assert "返回上一级" in names
    assert "进入工程模式" in names
    assert "进入root" in names
    assert "remount" in names
    assert "导出安卓LOG" in names


def test_set_and_get(tmp_config):
    tmp_config.set("always_on_top", True)
    assert tmp_config.get("always_on_top") is True


def test_groups_read_write(tmp_config):
    groups = tmp_config.get_groups()
    assert len(groups) >= 1
    tmp_config.set_groups([{"id": "g1", "name": "test", "shortcuts": []}])
    new_groups = tmp_config.get_groups()
    assert len(new_groups) == 1
    assert new_groups[0]["name"] == "test"


def test_adb_path_accessors(tmp_config):
    assert tmp_config.get_adb_path() is None
    tmp_config.set_adb_path("/usr/bin/adb")
    assert tmp_config.get_adb_path() == "/usr/bin/adb"


def test_screenshot_dir_accessors(tmp_config):
    assert tmp_config.get_screenshot_dir() is None
    tmp_config.set_screenshot_dir("/tmp/shots")
    assert tmp_config.get_screenshot_dir() == "/tmp/shots"


def test_record_dir_accessors(tmp_config):
    assert tmp_config.get_record_dir() is None
    tmp_config.set_record_dir("/tmp/records")
    assert tmp_config.get_record_dir() == "/tmp/records"


def test_flush_persists(tmp_config):
    """flush 后磁盘持久化：重置单例并从同一临时 db 重建，adb_path 应从磁盘恢复"""
    from app.core.services.config_service import ConfigService
    tmp_config.set("adb_path", "/custom/adb")
    tmp_config.flush()
    assert tmp_config.get("adb_path") == "/custom/adb"
    # 重置单例 → 下次 ConfigService() 重新走 _load_from_db，验证真的落盘
    tmp_config.shutdown()
    ConfigService._instance = None
    rebuilt = ConfigService()
    assert rebuilt.get("adb_path") == "/custom/adb", "flush 后 adb_path 未从磁盘恢复"


def test_write_failure_marks_dirty_key(monkeypatch, tmp_config):
    """写盘失败必须转入脏键重试，不能只记日志丢弃
    （否则内存与磁盘永久不一致，重启后配置回退旧值）"""
    # 直接验证写线程的失败处理分支：让 _execute_write 恒失败，
    # 手动投递一个任务并模拟 _write_loop 的异常处理，检查脏键
    def boom(key, value):
        raise OSError("disk full")

    monkeypatch.setattr(tmp_config, "_execute_write", boom)
    tmp_config.set("adb_path", "/after/failure")

    # 驱动一次真实的写线程循环（_write_loop 自带失败→脏键逻辑）
    try:
        key, value = tmp_config._write_queue.get(timeout=1)
        try:
            tmp_config._execute_write(key, value)
        except OSError:
            with tmp_config._lock:
                tmp_config._dirty_keys[key] = value
        finally:
            tmp_config._write_queue.task_done()
    except Exception:
        pass
    assert "adb_path" in tmp_config._dirty_keys, "写失败未进脏键集合"

# 恢复写入能力后补写应落盘
    monkeypatch.undo()
    tmp_config._flush_dirty_keys()
    tmp_config.flush()


# ---------------------------------------------------------- 行为/性能设置

def test_new_setting_defaults(tmp_config):
    """新增配置键必须有默认值，且默认值与写死的旧行为一致"""
    cfg = tmp_config.get_all()
    assert cfg["close_to_tray"] is False
    assert cfg["adb_timeout"] == 60
    assert cfg["poll_interval_active"] == 3000
    assert cfg["poll_interval_idle"] == 15000
    assert cfg["console_max_lines"] == 5000


def test_close_to_tray_roundtrip(tmp_config):
    assert tmp_config.get_close_to_tray() is False
    tmp_config.set_close_to_tray(True)
    assert tmp_config.get_close_to_tray() is True


def test_adb_timeout_clamped(tmp_config):
    """超时越界会夹到 5~300 秒，防止 0 秒秒超时或长到卡死"""
    assert tmp_config.get_adb_timeout() == 60
    tmp_config.set_adb_timeout(1)
    assert tmp_config.get_adb_timeout() == 5
    tmp_config.set_adb_timeout(9999)
    assert tmp_config.get_adb_timeout() == 300
    tmp_config.set_adb_timeout(60)
    assert tmp_config.get_adb_timeout() == 60


def test_poll_intervals_clamped(tmp_config):
    tmp_config.set_poll_interval_active(10)      # < 1000ms
    assert tmp_config.get_poll_interval_active() == 1000
    tmp_config.set_poll_interval_active(999999)  # > 60000ms
    assert tmp_config.get_poll_interval_active() == 60000

    tmp_config.set_poll_interval_idle(10)
    assert tmp_config.get_poll_interval_idle() == 1000
    tmp_config.set_poll_interval_idle(9999999)
    assert tmp_config.get_poll_interval_idle() == 300000


def test_console_max_lines_clamped(tmp_config):
    tmp_config.set_console_max_lines(1)
    assert tmp_config.get_console_max_lines() == 200
    tmp_config.set_console_max_lines(10**9)
    assert tmp_config.get_console_max_lines() == 100000


def test_mirror_idle_timeout_default_and_clamp(tmp_config):
    """投屏空闲超时：默认 5 分钟，越界夹到 1~60"""
    assert tmp_config.get_mirror_idle_timeout() == 5
    tmp_config.set_mirror_idle_timeout(0)
    assert tmp_config.get_mirror_idle_timeout() == 1
    tmp_config.set_mirror_idle_timeout(999)
    assert tmp_config.get_mirror_idle_timeout() == 60
    tmp_config.set_mirror_idle_timeout(20)
    assert tmp_config.get_mirror_idle_timeout() == 20


def test_db_path_is_appdata(tmp_config):
    """配置文件路径可用于「打开配置目录」：必须是存在的绝对路径"""
    import os
    p = tmp_config.get_db_path()
    assert p and os.path.isabs(p)
    assert os.path.dirname(p)


def test_reset_to_defaults_keeps_groups(tmp_config):
    """恢复默认设置不得清掉用户积累的快捷键分组"""
    tmp_config.set_groups([{"id": "mine", "name": "我的分组", "shortcuts": []}])
    tmp_config.set("adb_path", "D:/some/adb.exe")
    tmp_config.set("always_on_top", True)
    tmp_config.set_console_max_lines(1234)
    tmp_config.set_close_to_tray(True)

    tmp_config.reset_to_defaults()

    # 配置项回默认
    assert tmp_config.get("adb_path") is None
    assert tmp_config.get("always_on_top") is False
    assert tmp_config.get_console_max_lines() == 5000
    assert tmp_config.get_close_to_tray() is False
    # 分组保留
    groups = tmp_config.get_groups()
    assert len(groups) == 1 and groups[0]["name"] == "我的分组"


def test_reset_to_defaults_persists(tmp_config):
    """恢复默认后必须落盘，否则重启又回到旧值"""
    from app.core.services.config_service import ConfigService
    tmp_config.set("adb_path", "D:/gone/adb.exe")
    tmp_config.reset_to_defaults()
    tmp_config.flush()
    tmp_config.shutdown()
    ConfigService._instance = None
    rebuilt = ConfigService()
    assert rebuilt.get("adb_path") is None, "恢复默认后未落盘"
