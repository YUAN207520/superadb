"""Seed-Key 密钥文件加载与计算

UDS 安全访问（0x27）需要把 ECU 返回的 seed 换算成 key。换算算法由厂商
定义，无法内置，因此从外部文件加载。支持两种格式：

1. **SeedKey DLL**（与 CANoe / Vector 兼容的常见约定）
   自动试探下列导出（含 ANSI / Unicode 两种字符宽度）::

       GenerateKeyExOpt(pSeed, seedLen, level, pVariant, pOptions, pKey, maxKeyLen, pKeyLen)
       GenerateKeyEx   (pSeed, seedLen, level, pVariant, pKey, maxKeyLen, pKeyLen)
       GenerateKey     (pSeed, seedLen, level, pKey, maxKeyLen, pKeyLen)
       SeedToKey       (pSeed, seedLen, level, pKey, maxKeyLen, pKeyLen)

   DLL 一律在**独立子进程**中调用（见 seedkey_helper.py），不在主进程内
   直接 ctypes 加载：厂商 DLL collapse（野指针/死循环）不能拖垮整个 GUI；
   且子进程位数可独立选择，32 位 DLL 与 64 位主程序也能共存。

2. **文本映射表**
   每行 ``<seed>:<key>`` 或 ``<seed>=<key>``，十六进制，忽略 # 注释与空行::

       # SA L1
       A1B2C3D4:1A2B3C4D
       0011223344556677 = 8899AABBCCDDEEFF

用法::

    provider = SeedKeyProvider()
    provider.load(path)          # 失败返回 False，错误在 provider.error
    key = provider.compute(seed_bytes, level=1)
"""

import logging
import os
import sys

logger = logging.getLogger("超级ADB.SeedKeyProvider")

# 映射表文件大小上限：纯文本映射表正常不超过几百 KB，
# 超过此值基本可以确定选错了文件（二进制/日志/Excel 等）
MAX_TABLE_BYTES = 8 * 1024 * 1024


class SeedKeyProvider:
    """从外部密钥文件计算 key"""

    def __init__(self):
        self._entry = None
        self._entry_kind = ""      # 仅 "helper"，保留字段便于扩展
        self._table: dict[str, str] = {}
        self._path = ""
        self._helper_cmd = []      # 辅助子进程命令前缀
        self.error = ""

    # ---- 加载 ----

    def load(self, path: str) -> bool:
        """加载密钥文件。返回是否成功，失败原因见 self.error"""
        self.error = ""
        self._entry = None
        self._table = {}
        self._path = ""
        self._helper_cmd = []

        if not path:
            self.error = "未指定密钥文件路径"
            return False
        if not os.path.exists(path):
            self.error = f"密钥文件不存在: {path}"
            return False

        ext = os.path.splitext(path)[1].lower()
        if ext in (".dll", ".so"):
            ok = self._load_dll(path)
        else:
            ok = self._load_table(path)
        if ok:
            self._path = path
            logger.info("密钥文件已加载: %s", path)
        return ok

    def _load_dll(self, path: str) -> bool:
        """加载密钥 DLL。

        不做「A 位数探测」式的就地加载，一律交给子进程计算（见
        _load_dll_via_helper）：厂商 DLL 内部崩溃（野指针、栈溢出、死循环）
        会直接击穿调用者进程。本应用是 64 位 GUI 主进程，就地 ctypes 调用
        意味着一个坏 DLL 能让整个界面无声消失、且无超时保护（DLL 死循环
        会永久挂住诊断流程）。子进程隔离后最坏结果是「该次计算失败并给出
        错误提示」，主程序不受影响。

        这里只做「能否定位到 helper」的前置判断，不进 DLL。
        """
        if not self._resolve_helper_cmd():
            self.error = (
                "未找到密钥计算辅助程序（seedkey_helper32.exe）。"
                "请确认安装完整，或改用 seed/key 映射表文件。")
            return False
        return self._load_dll_via_helper(path)

    def _load_dll_via_helper(self, path: str) -> bool:
        """改用辅助程序（子进程）计算密钥

        只探测不计算——真正计算在 compute() 里按需起子进程。
        辅助程序有两种形态：
        1. 打包/发行优先：同目录下的 seedkey_helper32.exe（PyInstaller 单文件）
        2. 开发环境：当前解释器 + seedkey_helper.py（helper 脚本本身
           与位数无关，64 位解释器同样可用）

        用子进程而不就地调用的原因见 _load_dll：隔离厂商 DLL 的崩溃与死循环。
        """
        cmd = self._resolve_helper_cmd()
        if not cmd:
            self.error = (
                "未找到密钥计算辅助程序（seedkey_helper32.exe），"
                "无法代为计算。请确认安装完整，或改用 seed/key 映射表文件。")
            return False
        self._helper_cmd = cmd
        self._entry = True          # 标记「DLL 已就绪」，实际调用走子进程
        self._entry_kind = "helper"
        logger.info("密钥 DLL 通过辅助子进程加载: %s (cmd=%s)", path, cmd)
        return True

    @staticmethod
    def _search_dirs() -> list:
        """辅助程序查找目录：打包产物目录优先，其次是模块所在目录

        打包后文件放在 `<root>/app/core/services/` 下。不同 PyInstaller
        版本/模式对模块 __file__ 的取值有差异，这里把两种可能的根都
        显式列出来，避免依赖 __file__ 的具体语义。
        """
        import sys

        roots = []
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            roots.append(meipass)
        if getattr(sys, "frozen", False):
            roots.append(os.path.dirname(sys.executable))

        dirs = []
        for r in roots:
            # helper 在 spec 里被放到 app/core/services（onedir 的 _internal
            # 与 onefile 的 _MEIPASS 都是这个结构），两处都探测
            dirs.append(os.path.join(r, "app", "core", "services"))
            dirs.append(r)
        dirs.append(os.path.dirname(os.path.abspath(__file__)))

        seen, out = set(), []
        for d in dirs:
            if d and d not in seen:
                seen.add(d)
                out.append(d)
        return out

    def _resolve_helper_cmd(self) -> list:
        """返回辅助程序命令前缀；找不到返回 []

        helper 脚本本身与位数无关（只做 ctypes 调用目标 DLL），因此
        「当前解释器 + seedkey_helper.py」永远可用，不依赖系统装 32 位
        Python。优先用打包好的 seedkey_helper32.exe 只是为了目标机不装
        Python 也能跑；两者能力等价，具体能否算成功取决于目标 DLL 位数。
        """
        for d in self._search_dirs():
            exe = os.path.join(d, "seedkey_helper32.exe")
            if os.path.isfile(exe):
                return [exe]

        for d in self._search_dirs():
            p = os.path.join(d, "seedkey_helper.py")
            if os.path.isfile(p):
                # 打包态下 sys.executable 是主程序本身（不是解释器），
                # 拿它跑脚本只会把参数传给主程序、算不出密钥，直接放弃
                if getattr(sys, "frozen", False):
                    logger.warning(
                        "打包态缺少 seedkey_helper32.exe，且无法用主程序"
                        "执行 seedkey_helper.py，请检查安装包完整性")
                    return []
                # 当前解释器即可：跑同一个脚本，子进程隔离同样生效
                return [sys.executable, p]
        return []

    def _load_table(self, path: str) -> bool:
        # utf-8-sig 会自动跳过 BOM；用 utf-8 读带 BOM 文件时 BOM 会变成
        # U+FEFF 留在首行，而 str.strip() 不会去掉它（U+FEFF 不是空白字符），
        # 于是第一条 seed 变成 "\ufeffA1B2" 永远查不到——用户用 Windows
        # 记事本存 UTF-8 就会踩到，表现是"映射表不生效"且毫无报错。
        #
        # 大小上限：映射表是纯文本（每行几十字节），正常几千条也就几百 KB。
        # 用户误选几 MB 的二进制/日志文件时，readlines() 会把整个文件读进
        # 内存并逐行解析，白耗 CPU 且最终只报"未解析到条目"，先按大小拦截。
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.error = f"读取密钥文件失败: {e}"
            return False
        if size > MAX_TABLE_BYTES:
            self.error = (f"密钥文件过大（{size/1024/1024:.1f}MB，上限 "
                          f"{MAX_TABLE_BYTES//1024//1024}MB），"
                          "请确认选择的是 seed=key 纯文本映射表")
            return False
        try:
            with open(path, encoding="utf-8-sig", errors="replace") as f:
                lines = f.readlines()
        except Exception as e:
            self.error = f"读取密钥文件失败: {e}"
            return False

        table: dict[str, str] = {}
        # seed -> 首次出现的行号，用于检测重复条目
        seen_at: dict[str, int] = {}
        dup_conflict = 0
        for lineno, raw in enumerate(lines, 1):
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            sep = ":" if ":" in line else ("=" if "=" in line else None)
            if sep is None:
                continue
            seed, _, key = line.partition(sep)
            seed = self._norm(seed)
            key = self._norm(key)
            if not seed or not key:
                logger.warning("密钥文件第 %d 行格式无效，已跳过", lineno)
                continue
            if seed in table:
                # 同一 seed 出现多次：静默覆盖会让"为什么算出来的 key 不对"
                # 变成纯猜测（用户的表可能从多份文档拼接而来）。同值重复
                # 只提示；不同值属于真冲突，必须留下记录让用户能自查。
                if table[seed] == key:
                    logger.debug("密钥文件第 %d 行与第 %d 行重复（同值），已忽略",
                                 lineno, seen_at[seed])
                else:
                    dup_conflict += 1
                    logger.warning(
                        "密钥文件第 %d 行的 seed %s 与第 %d 行冲突"
                        "（%s vs %s），以第 %d 行为准",
                        lineno, seed, seen_at[seed], table[seed], key,
                        seen_at[seed])
                continue
            table[seed] = key
            seen_at[seed] = lineno

        if dup_conflict:
            # 冲突不阻断加载（用户可能确实要以先出现的为准），但把结论
            # 写进 error 字段的"警告"通道不可行（error 会被 compute 清空），
            # 因此这里记一条汇总日志，并在返回值上不体现——保持加载成功。
            logger.warning("密钥文件共 %d 条 seed 冲突（保留首次出现值）",
                           dup_conflict)

        if not table:
            self.error = "密钥文件中未解析到任何有效 seed=key 条目"
            return False
        self._table = table
        return True

    @staticmethod
    def _norm(text: str) -> str:
        s = text.strip().replace("0x", "").replace("0X", "")
        s = s.replace(" ", "").replace("\t", "").upper()
        # 兜底：BOM(U+FEFF)、零宽空格、全角空格等从 Excel/记事本粘贴
        # 带来的不可见字符，肉眼与普通空格无异，却会让 seed 比对失败
        for ch in ("\ufeff", "\u200b", "\u3000", "\xa0"):
            s = s.replace(ch, "")
        return s

    # ---- 计算 ----

    def is_loaded(self) -> bool:
        return self._entry is not None or bool(self._table)

    def kind(self) -> str:
        if self._entry is not None:
            return "dll"
        if self._table:
            return "table"
        return ""

    def compute(self, seed: bytes, level: int = 1) -> bytes | None:
        """由 seed 计算 key。失败返回 None，原因见 self.error"""
        self.error = ""
        if not self.is_loaded():
            self.error = "密钥文件未加载"
            return None
        if not seed:
            self.error = "seed 为空"
            return None

        if self._entry is not None:
            return self._compute_via_helper(seed, level)
        return self._compute_table(seed)

    def _compute_via_helper(self, seed: bytes, level: int) -> bytes | None:
        """通过辅助子进程计算 key（隔离厂商 DLL 的崩溃与死循环）"""
        import json
        import subprocess

        if not self._helper_cmd:
            self.error = "密钥计算辅助程序未就绪"
            return None

        try:
            proc = subprocess.run(
                list(self._helper_cmd) + [self._path, str(level),
                                          seed.hex().upper()],
                capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            self.error = f"密钥计算辅助程序调用失败: {e}"
            return None

        lines = (proc.stdout or "").strip().splitlines()
        payload = lines[-1] if lines else ""
        try:
            res = json.loads(payload)
        except Exception:
            err = (proc.stderr or "").strip()[-300:]
            self.error = f"密钥计算辅助程序输出异常: {payload[:200] or err}"
            return None

        if not res.get("ok"):
            self.error = res.get("error", "未知错误")
            return None
        try:
            return bytes.fromhex(res["key"])
        except Exception:
            self.error = f"密钥计算辅助程序返回的 key 非法: {res.get('key')}"
            return None

    def _compute_table(self, seed: bytes) -> bytes | None:
        key_hex = self._table.get(seed.hex().upper())
        if key_hex is None:
            self.error = f"密钥表中未找到 seed {seed.hex().upper()} 对应的 key"
            return None
        try:
            return bytes.fromhex(key_hex)
        except ValueError:
            self.error = f"密钥表中的 key 非法: {key_hex}"
            return None

    def path(self) -> str:
        return self._path


def describe_file_types() -> str:
    """给 QFileDialog 用的过滤器字符串"""
    return "密钥文件 (*.dll *.txt *.key *.csv);;密钥 DLL (*.dll);;全部文件 (*)"
