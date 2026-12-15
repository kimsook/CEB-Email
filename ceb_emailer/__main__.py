from __future__ import annotations

import argparse
import sys

from .storage import Store


def main():
    parser = argparse.ArgumentParser(description='CEB Emailer desktop application')
    parser.add_argument('--data-dir', help='Separate local database and approved message storage')
    parser.add_argument('--worker', action='store_true', help='Run the independent queue worker without a window')
    parser.add_argument('--once', action='store_true', help='Worker: process the current queue once')
    parser.add_argument('--smoke-test', action='store_true', help='Open and close the interface without sending')
    args = parser.parse_args()
    if args.worker:
        from .worker import main as worker_main
        worker_args = ['--data-dir', args.data_dir] if args.data_dir else []
        if args.once:
            worker_args.append('--once')
        return worker_main(worker_args)
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication
    from .ui import MainWindow
    app = QApplication(sys.argv[:1])
    app.setStyle('Fusion')
    app.setPalette(app.style().standardPalette())
    app.setApplicationName('CEB Emailer')
    app.setOrganizationName('Central Entertainment Bureau')
    app.setFont(QFont('Segoe UI', 10))
    window = MainWindow(Store(args.data_dir))
    window.show()
    if args.smoke_test:
        QTimer.singleShot(800, app.quit)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
