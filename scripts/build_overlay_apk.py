"""构建 Monkey 悬浮窗 APK（vendor/monkey-overlay.apk）

纯 JDK + Android SDK 命令行工具链，不依赖 Gradle。产物是一个最小的
Android 应用，提供「不可点击」的实时统计浮层，用于车机屏幕现场观察
monkey 运行状态。

用法:
    python scripts/build_overlay_apk.py

前置:
    - Android SDK（含 build-tools 与 platforms/android-XX）
    - JDK 17+（javac / keytool）
    两者可用环境变量覆盖：ANDROID_HOME / JAVA_HOME

构建流程:
    1. aapt2 compile  资源 → .flat
    2. aapt2 link     生成基础 APK + R.java
    3. javac          编译 Java（含 R.java）
    4. d8             class → classes.dex
    5. 把 dex 塞进 APK
    6. zipalign + apksigner 签名（调试密钥，仅测试工具用）
"""

import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "vendor" / "overlay-src"
OUT_APK = ROOT / "vendor" / "monkey-overlay.apk"
KEYSTORE = ROOT / "vendor" / "overlay-debug.keystore"

PACKAGE = "com.superadb.monkeyoverlay"
MIN_SDK = 26          # Android 8.0+：TYPE_APPLICATION_OVERLAY 起始版本
TARGET_SDK = 34


def find_sdk() -> Path:
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        v = os.environ.get(env)
        if v and Path(v).is_dir():
            return Path(v)
    guesses = [
        Path.home() / "AppData" / "Local" / "Android" / "Sdk",
        Path("C:/Android/Sdk"),
    ]
    for g in guesses:
        if g.is_dir():
            return g
    raise SystemExit("找不到 Android SDK，请设置 ANDROID_HOME")


def find_build_tools(sdk: Path) -> Path:
    bt = sdk / "build-tools"
    if not bt.is_dir():
        raise SystemExit(f"缺少 build-tools: {bt}")
    versions = sorted(
        (p for p in bt.iterdir() if p.is_dir() and p.name[0].isdigit()),
        key=lambda p: [int(x) for x in p.name.split(".") if x.isdigit()],
    )
    if not versions:
        raise SystemExit("没有可用的 build-tools 版本")
    return versions[-1]


def find_platform(sdk: Path) -> Path:
    platforms = sdk / "platforms"
    if not platforms.is_dir():
        raise SystemExit(f"缺少 platforms: {platforms}")
    candidates = []
    for p in platforms.iterdir():
        if not p.is_dir() or not p.name.startswith("android-"):
            continue
        try:
            api = int(p.name.split("-")[1])
        except (IndexError, ValueError):
            continue
        if api >= MIN_SDK:
            candidates.append((api, p))
    if not candidates:
        raise SystemExit("没有符合最低 API 的 platform")
    # 优先 target 34，找不到就取最接近的
    candidates.sort(key=lambda x: (abs(x[0] - TARGET_SDK), -x[0]))
    return candidates[0][1]


def find_java_home() -> Path:
    env = os.environ.get("JAVA_HOME")
    if env and (Path(env) / "bin" / "javac.exe").is_file():
        return Path(env)
    for guess in [
        Path("C:/Program Files/Android/Android Studio/jbr"),
        Path(os.environ.get("LOCALAPPDATA", "")) /
        "Programs/Android Studio/jbr",
    ]:
        if (guess / "bin" / "javac.exe").is_file():
            return guess
    raise SystemExit("找不到 JDK（需要 javac）")


def exe(path: Path) -> str:
    return str(path)


def run(cmd: list[str], **kw):
    print("  $", " ".join(cmd[:4]), "..." if len(cmd) > 4 else "")
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        print(r.stdout[-4000:])
        print(r.stderr[-4000:], file=sys.stderr)
        raise SystemExit(f"命令失败: {cmd[0]}")
    return r


def main():
    sdk = find_sdk()
    bt = find_build_tools(sdk)
    platform = find_platform(sdk)
    java_home = find_java_home()

    aapt2 = bt / "aapt2.exe"
    zipalign = bt / "zipalign.exe"
    apksigner = bt / "apksigner.bat"
    d8 = bt / "d8.bat"
    android_jar = platform / "android.jar"
    javac = java_home / "bin" / "javac.exe"
    keytool = java_home / "bin" / "keytool.exe"

    for p in (aapt2, zipalign, apksigner, d8, android_jar, javac):
        if not p.exists():
            raise SystemExit(f"缺少必要工具: {p}")

    print(f"SDK        : {sdk}")
    print(f"build-tools: {bt.name}")
    print(f"platform   : {platform.name}")
    print(f"JDK        : {java_home}")

    manifest = SRC / "AndroidManifest.xml"
    java_src = SRC / "src"
    if not manifest.is_file():
        raise SystemExit(f"缺少 manifest: {manifest}")
    if not java_src.is_dir():
        raise SystemExit(f"缺少 Java 源码目录: {java_src}")

    with tempfile.TemporaryDirectory(prefix="overlay_build_") as tmpdir:
        tmp = Path(tmpdir)
        res_dir = tmp / "res"
        res_dir.mkdir()
        # 无自定义资源：aapt2 需要一个存在的 res 目录，用空目录即可
        compiled = tmp / "compiled.zip"
        gen_java = tmp / "gen"
        gen_java.mkdir()
        base_apk = tmp / "base.apk"
        classes_dir = tmp / "classes"
        classes_dir.mkdir()
        dex_dir = tmp / "dex"
        dex_dir.mkdir()
        aligned = tmp / "aligned.apk"

        print("[1/6] aapt2 compile")
        run([exe(aapt2), "compile", "--dir", str(res_dir), "-o", str(compiled)])

        print("[2/6] aapt2 link")
        run([
            exe(aapt2), "link",
            "-o", str(base_apk),
            "-I", str(android_jar),
            "--manifest", str(manifest),
            "--java", str(gen_java),
            "--min-sdk-version", str(MIN_SDK),
            "--target-sdk-version", str(TARGET_SDK),
            str(compiled),
        ])

        print("[3/6] javac")
        sources = [str(p) for p in java_src.rglob("*.java")]
        sources += [str(p) for p in gen_java.rglob("*.java")]
        if not sources:
            raise SystemExit("没有 Java 源码")
        run([
            exe(javac),
            "-source", "8", "-target", "8",
            "-bootclasspath", str(android_jar),
            "-classpath", str(android_jar),
            "-d", str(classes_dir),
            *sources,
        ])

        print("[4/6] d8")
        class_files = [str(p) for p in classes_dir.rglob("*.class")]
        run([str(d8), "--min-api", str(MIN_SDK),
             "--output", str(dex_dir), *class_files])

        print("[5/6] 打包 dex")
        dex_file = dex_dir / "classes.dex"
        if not dex_file.is_file():
            raise SystemExit("d8 未生成 classes.dex")
        with zipfile.ZipFile(base_apk, "a", zipfile.ZIP_DEFLATED) as z:
            z.write(dex_file, "classes.dex")

        print("[6/6] zipalign + 签名")
        run([exe(zipalign), "-f", "-p", "4", str(base_apk), str(aligned)])

        if not KEYSTORE.is_file():
            print("  生成调试密钥...")
            run([
                exe(keytool), "-genkeypair",
                "-keystore", str(KEYSTORE),
                "-alias", "overlay",
                "-keyalg", "RSA",
                "-keysize", "2048",
                "-validity", "36500",
                "-storepass", "superadb",
                "-keypass", "superadb",
                "-dname", "CN=SuperADB Overlay, OU=Test, O=SuperADB, C=CN",
            ])

        OUT_APK.parent.mkdir(parents=True, exist_ok=True)
        run([
            str(apksigner), "sign",
            "--ks", str(KEYSTORE),
            "--ks-key-alias", "overlay",
            "--ks-pass", "pass:superadb",
            "--key-pass", "pass:superadb",
            "--out", str(OUT_APK),
            str(aligned),
        ])
        # 签名后 zipalign 校验
        r = subprocess.run([exe(zipalign), "-c", "-v", "4", str(OUT_APK)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(r.stdout[-2000:])
            raise SystemExit("APK 对齐校验失败")

    size_mb = OUT_APK.stat().st_size / 1024 / 1024
    print(f"\n构建完成: {OUT_APK}  ({size_mb:.2f} MB)")
    print(f"包名    : {PACKAGE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
