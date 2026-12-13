"""
超级ADB - 顶层启动脚本
向 sys.path 注入项目根并调用 app.main:main()
"""

import os
import sys

if __name__ == "__main__":
    # 确保能找到 app 模块
    base_path = os.path.dirname(os.path.abspath(__file__))
    if base_path not in sys.path:
        sys.path.insert(0, base_path)

    from app.main import main
    main()
