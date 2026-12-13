"""can_service_factory 测试：厂商标识归一化、共享实例、退出清理

工厂是「UI 只认识 BaseCanService」这个分层的关键：UI/装配层拿到的
必须是同一个实例（驱动常驻），且未知厂商名不能导致启动失败。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services import can_service_factory as factory
from app.core.services.base_can_service import BaseCanService


def _reset():
    factory.shutdown_all()
    factory.reset_for_test()


class TestVendors:
    def teardown_method(self):
        _reset()

    def test_both_vendors_registered(self):
        vendors = factory.available_vendors()
        assert "tosun" in vendors
        assert "zlg" in vendors

    def test_normalize_known(self):
        assert factory.normalize_vendor("tosun") == "tosun"
        assert factory.normalize_vendor("zlg") == "zlg"

    def test_normalize_case_and_space(self):
        assert factory.normalize_vendor("  TOSUN ") == "tosun"
        assert factory.normalize_vendor("ZLG") == "zlg"

    def test_normalize_none_is_default(self):
        assert factory.normalize_vendor(None) == factory.DEFAULT_VENDOR
        assert factory.DEFAULT_VENDOR == "tosun"

    def test_normalize_unknown_falls_back(self):
        """未知厂商必须回落而不是抛异常：旧配置/手改配置写错字不能让程序起不来"""
        assert factory.normalize_vendor("vector") == "tosun"
        assert factory.normalize_vendor("") == "tosun"

    def test_labels_cover_all_vendors(self):
        for v in factory.available_vendors():
            assert factory.vendor_label(v)
            assert factory.vendor_label(v) != v or v in ("",)


class TestShared:
    def teardown_method(self):
        _reset()

    def test_get_shared_is_idempotent(self):
        a = factory.get_shared("tosun")
        b = factory.get_shared("tosun")
        assert a is b, "驱动常驻策略要求同厂商实例唯一"

    def test_different_vendors_different_instances(self):
        a = factory.get_shared("tosun")
        b = factory.get_shared("zlg")
        assert a is not b
        assert a.VENDOR == "tosun"
        assert b.VENDOR == "zlg"

    def test_shared_are_base_instances(self):
        for v in factory.available_vendors():
            assert isinstance(factory.get_shared(v), BaseCanService)

    def test_unknown_vendor_shares_default(self):
        a = factory.get_shared("nonsense")
        b = factory.get_shared("tosun")
        assert a is b

    def test_create_makes_new_instance(self):
        a = factory.create("tosun")
        b = factory.create("tosun")
        assert a is not b, "create 每次新建（仅测试/一次性场景用）"


class TestShutdownAll:
    def teardown_method(self):
        _reset()

    def test_shutdown_all_calls_each_once(self):
        ts = factory.get_shared("tosun")
        zlg = factory.get_shared("zlg")
        calls = []
        # 用假的 shutdown 记录调用（不触碰真实驱动）
        ts.shutdown = lambda: calls.append("tosun")
        zlg.shutdown = lambda: calls.append("zlg")
        factory.shutdown_all()
        assert sorted(calls) == ["tosun", "zlg"]

    def test_shutdown_all_survives_exceptions(self):
        """某厂商 shutdown 抛异常不能阻断其他厂商的清理"""
        ts = factory.get_shared("tosun")
        zlg = factory.get_shared("zlg")
        calls = []

        def boom():
            raise RuntimeError("驱动崩了")

        ts.shutdown = boom
        zlg.shutdown = lambda: calls.append("zlg")
        factory.shutdown_all()
        assert calls == ["zlg"]

    def test_reset_for_test_clears_cache(self):
        a = factory.get_shared("tosun")
        factory.reset_for_test()
        b = factory.get_shared("tosun")
        assert a is not b
