from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

# Keep interpreter/Qt caches inside the project for source runs.
if not getattr(sys, "frozen", False):
    sys.pycache_prefix = str(Path(__file__).resolve().parent / "local-only" / "pycache")


def main():
    parser = argparse.ArgumentParser(description="PaperLoom · 译览")
    parser.add_argument("pdf", nargs="*", help="要打开的 PDF，可同时传入多个文件")
    parser.add_argument("--smoke-test", metavar="SCREENSHOT", help=argparse.SUPPRESS)
    parser.add_argument("--self-test", metavar="OUTPUT", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.self_test:
        from paperloom.selftest import run
        return run(args.self_test)
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from paperloom.ui import STYLE
    from paperloom.workspace import DocumentWindow
    app = QApplication(sys.argv[:1])
    app.setApplicationName("PaperLoom")
    app.setOrganizationName("PaperLoom")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = DocumentWindow(args.pdf)
    window.show()
    if args.smoke_test:
        def capture():
            if window.busy():
                QTimer.singleShot(500, capture)
                return
            QTimer.singleShot(1000, finish)
        def finish():
            target = Path(args.smoke_test)
            target.parent.mkdir(parents=True, exist_ok=True)
            window.grab().save(str(target))
            window.close()
            app.quit()
        QTimer.singleShot(1500, capture)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
