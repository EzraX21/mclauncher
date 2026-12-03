"""mclw.exe：双击直接开图形界面（不带控制台窗口）。"""

import os
import sys

# windowed 模式下 stdout/stderr 是 None，print 会炸；丢到 devnull。
# 这两个句柄要活到进程结束，故意不关，所以用 keep-open 的写法而不是 with。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

sys.argv = ["mcl", "gui"]

from mcl.cli import main  # noqa: E402  (必须在 sys.argv 设置之后导入)

raise SystemExit(main())
