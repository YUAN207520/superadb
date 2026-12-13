"""32 位 SeedKey 计算辅助脚本（由 64 位主进程以子进程方式调用）

用法:
    python32 seedkey_helper.py <dll_path> <level> <seed_hex>

输出（stdout 单行 JSON）:
    {"ok": true, "key": "A1B2C3D4"}
    {"ok": false, "error": "..."}

为什么需要它：SeedKey DLL 多为 32 位（Vector/CANoe 时代产物），而主程序
跑在 64 位 Python 上，WinError 193（%1 不是有效的 Win32 应用程序）就是
位数不匹配。用 32 位解释器做纯计算，结果回传，避免整个 app 降级到 32 位。
"""

import ctypes
import json
import os
import sys

DLL_ENTRY_POINTS = [
    ("GenerateKeyExOpt", "opt"),
    ("GenerateKeyEx", "ex"),
    ("GenerateKey", "simple"),
    ("SeedToKey", "simple"),
]


def _bind(lib):
    for name, kind in DLL_ENTRY_POINTS:
        if not hasattr(lib, name):
            continue
        fn = getattr(lib, name)
        if kind == "opt":
            fn.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                ctypes.c_wchar_p, ctypes.c_wchar_p,
                ctypes.c_void_p, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
        elif kind == "ex":
            fn.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                ctypes.c_wchar_p,
                ctypes.c_void_p, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
        else:
            fn.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
        fn.restype = ctypes.c_int
        return fn, kind, name
    return None, None, None


def main():
    if len(sys.argv) < 4:
        print(json.dumps({"ok": False, "error": "参数不足"}))
        return 1

    dll_path, level_s, seed_hex = sys.argv[1], sys.argv[2], sys.argv[3]
    try:
        level = int(level_s, 0)
    except ValueError:
        print(json.dumps({"ok": False, "error": f"level 非法: {level_s}"}))
        return 1

    try:
        seed = bytes.fromhex(seed_hex)
    except ValueError:
        print(json.dumps({"ok": False, "error": f"seed 非法: {seed_hex}"}))
        return 1

    try:
        d = os.path.dirname(os.path.abspath(dll_path))
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(d)
            except Exception:
                pass
        lib = ctypes.WinDLL(dll_path)
    except Exception as e:
        print(json.dumps({
            "ok": False,
            "error": f"加载密钥 DLL 失败: {e}",
            "bits": 64 if sys.maxsize > 2 ** 32 else 32,
        }))
        return 1

    fn, kind, name = _bind(lib)
    if fn is None:
        print(json.dumps({
            "ok": False,
            "error": "密钥 DLL 中未找到已知入口函数 "
                     f"({', '.join(n for n, _ in DLL_ENTRY_POINTS)})",
        }))
        return 1

    seed_buf = ctypes.create_string_buffer(seed, len(seed))
    key_buf = ctypes.create_string_buffer(256)
    key_len = ctypes.c_int(0)

    try:
        if kind == "opt":
            rc = fn(seed_buf, len(seed), level, None, None,
                    key_buf, 256, ctypes.byref(key_len))
        elif kind == "ex":
            rc = fn(seed_buf, len(seed), level, None,
                    key_buf, 256, ctypes.byref(key_len))
        else:
            rc = fn(seed_buf, len(seed), level,
                    key_buf, 256, ctypes.byref(key_len))
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"调用 {name} 异常: {e}"}))
        return 1

    if rc != 0:
        print(json.dumps({
            "ok": False,
            "error": f"{name} 返回 {rc}（非 0 表示失败）",
        }))
        return 1

    n = key_len.value
    key = bytes(key_buf.raw[:n]) if 0 < n <= 256 else b""
    if not key:
        print(json.dumps({"ok": False, "error": f"{name} 返回 0 长度 key"}))
        return 1

    print(json.dumps({"ok": True, "key": key.hex().upper(), "entry": name}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
