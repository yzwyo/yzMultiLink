"""开发期入口（源码直接运行）：

    python run_app.py            # 启动界面
    python run_app.py --demo     # 演示数据
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from multilink.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
