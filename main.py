"""Arknights Angelina-pet-YuYuan - Desktop Pet Entry Point."""
import sys
import traceback
import time

from PySide6.QtWidgets import QApplication

from core import (
    load_settings, save_settings, ensure_single_instance,
    ERROR_LOG,
)
from pet_window import PetWindow


def _log_excepthook(et, ev, tb):
    """把未捕获异常（含 Qt 槽函数里的）写进 pet_error.log。

    PySide6 里槽函数抛异常会直接终止进程、且不经过 main() 的 try/except，
    所以之前"桌宠突然消失"在 pet_error.log 里毫无记录。装了这个钩子就能看到真凶。
    """
    import os as _os
    import time as _time
    import traceback as _tb
    try:
        p = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "pet_error.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(_time.ctime() + "  [slot/uncaught]\n")
            _tb.print_exception(et, ev, tb, file=f)
    except Exception:
        pass
    try:
        sys.__excepthook__(et, ev, tb)
    except Exception:
        pass


sys.excepthook = _log_excepthook


def main():
    if not ensure_single_instance():
        return 1

    app = QApplication(sys.argv)
    # 托盘应用的必备设置：对话框关闭后 Qt 判定"最后一个窗口已关闭"会自动退出，
    # 表现就是"打开设置点确定或×，桌宠直接消失"（且不产生任何异常日志）。
    app.setQuitOnLastWindowClosed(False)
    app.setQuitOnLastWindowClosed(False)   # 原为 True：对话框一关 Qt 就退出

    # Minimal QSS for checkbox checkmark visibility
    app.setStyleSheet(
        "QCheckBox::indicator:checked{background:#e8913a;border:2px solid #e8913a;border-radius:3px;}"
        "QCheckBox::indicator{width:16px;height:16px;border:2px solid #999;border-radius:3px;background:#fff;}"
        # 下拉框的弹出列表：全局 QSS 会把它一起涂黑，导致所有选项都看不见
        "QComboBox QAbstractItemView{background:#ffffff;color:#222222;"
        "selection-background-color:#e8913a;selection-color:#ffffff;outline:none;}"
        "QListView{background:#ffffff;color:#222222;}"
    )

    settings = load_settings()
    save_settings(settings)

    PetWindow()
    return app.exec()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        try:
            with open(ERROR_LOG, "a", encoding="utf-8") as f:
                f.write(f"{time.ctime()}\n")
                traceback.print_exc(file=f)
        except OSError:
            pass
        raise
