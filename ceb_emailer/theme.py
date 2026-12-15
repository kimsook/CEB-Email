from pathlib import Path


STYLE = '''
QMainWindow, QDialog { background: #f3f4f8; color: #242237; }
QWidget { font-family: "Segoe UI", "Arial"; font-size: 11pt; color: #242237; }
QFrame#sidebar { background: #211b32; border: 0; }
QFrame#sidebar QLabel { color: #c7bfd4; }
QFrame#sidebar QPushButton { text-align: left; background: transparent; color: #ddd6e8; border: 0; padding: 13px 15px; border-radius: 6px; }
QFrame#sidebar QPushButton:checked { background: #493253; color: white; font-weight: 600; }
QFrame#sidebar QPushButton:hover { background: #372b45; }
QLabel#title { font-size: 25pt; font-weight: 700; color: #292137; }
QLabel#muted { color: #67647a; }
QLabel#mode { padding: 10px 15px; background: #eee7f5; color: #67347a; border-radius: 6px; font-weight: 600; }
QLabel#importStatus { padding: 8px 10px; background: #eee7f5; color: #55306b; border: 1px solid #d5c1e0; border-radius: 5px; }
QLabel#importStatus[state="error"] { background: #fcebed; color: #8e2028; border-color: #d9a1a7; font-weight: 600; }
QLabel#importStatus[state="ready"] { background: #eaf5ee; color: #255c3c; border-color: #b2d0bd; }
QLineEdit, QPlainTextEdit, QTextBrowser, QComboBox, QSpinBox, QDoubleSpinBox { background: white; border: 1px solid #d5d3df; border-radius: 5px; padding: 8px; selection-background-color: #e5d7ed; }
QLineEdit:focus,QPlainTextEdit:focus { border-color: #89519e; }
QComboBox QAbstractItemView { background: white; color: #242237; selection-background-color: #e8dcf0; selection-color: #242237; border: 1px solid #d5d3df; }
QComboBox QAbstractItemView::item { min-height: 28px; padding: 5px 8px; }
QPushButton { background: #e1cbed; color: #482856; border: 1px solid #bd9ace; border-radius: 5px; padding: 9px 14px; }
QPushButton:hover { background: #d5b6e4; }
QPushButton:pressed { background: #c7a2d9; }
QPushButton:focus { border-color: #753b8b; }
QPushButton#primary { background: #753b8b; border-color: #753b8b; color: white; font-weight: 600; }
QPushButton#primary:hover { background: #5e2e71; }
QPushButton#danger { background: #b32f35; border-color: #b32f35; color: white; font-weight: 600; }
QPushButton#danger:hover { background: #97262c; border-color: #97262c; }
QPushButton#danger:pressed, QPushButton#danger:focus { border-color: #6d1620; }
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#danger:disabled { background: #eeedf2; color: #93909c; border-color: #dedce5; }
QGroupBox { background: white; border: 1px solid #dfdce7; border-radius: 7px; margin-top: 16px; padding: 17px 12px 12px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; color: #5c426b; font-weight: 600; }
QTableWidget,QListWidget { background: white; alternate-background-color: #faf9fc; border: 1px solid #dedbe6; border-radius: 5px; gridline-color: #eeecf3; selection-background-color: #e8dcf0; selection-color: #292137; }
QTableView::indicator { width: 20px; height: 20px; border: 2px solid #756381; border-radius: 4px; background: white; }
QTableView::indicator:checked { background: #753b8b; border-color: #753b8b; image: url("__ASSETS__/checkmark.svg"); }
QHeaderView::section { background: #efedf4; padding: 9px; border: 0; border-bottom: 1px solid #dedbe6; font-weight: 600; color: #63566e; }
QCheckBox { color: #242237; font-size: 12pt; spacing: 10px; padding: 4px; border: 2px solid transparent; border-radius: 5px; }
QCheckBox:focus { background: #eee7f5; border-color: #753b8b; }
QCheckBox:disabled { color: #67647a; }
QCheckBox::indicator { width: 22px; height: 22px; border: 2px solid #756381; border-radius: 4px; background: white; }
QCheckBox::indicator:unchecked:hover:enabled { background: #f6eff9; border-color: #753b8b; }
QCheckBox::indicator:checked { background: #753b8b; border-color: #753b8b; image: url("__ASSETS__/checkmark.svg"); }
QCheckBox::indicator:checked:hover:enabled { background: #5e2e71; border-color: #5e2e71; }
QCheckBox::indicator:disabled { background: #f0eef3; border-color: #98929f; }
QCheckBox::indicator:checked:disabled { background: #6f6a7c; border-color: #6f6a7c; }
QScrollArea#settingsScroll, QScrollArea#composerScroll, QScrollArea#customerScroll, QScrollArea#importScroll { background: white; border: 1px solid #dfdce7; border-radius: 6px; }
QWidget#settingsViewport, QWidget#settingsContent, QWidget#composerViewport, QWidget#composerContent, QWidget#customerViewport, QWidget#customerContent, QWidget#importViewport, QWidget#importContent { background: white; color: #242237; }
QScrollArea QScrollBar:vertical { background: #f1eef5; width: 16px; border: none; margin: 2px; }
QScrollArea QScrollBar::handle:vertical { background: #a093ad; border-radius: 5px; min-height: 36px; }
QScrollArea QScrollBar::handle:vertical:hover { background: #753b8b; }
QScrollArea QScrollBar::add-line:vertical, QScrollArea QScrollBar::sub-line:vertical { height: 0; border: none; }
QScrollArea QScrollBar::add-page:vertical, QScrollArea QScrollBar::sub-page:vertical { background: transparent; }
QProgressBar#connectionProgress { background: #eee7f5; border: 0; border-radius: 3px; }
QProgressBar#connectionProgress::chunk { background: #753b8b; border-radius: 3px; }
QStatusBar { background: #f3f4f8; color: #6f6a7c; }
QSplitter::handle { background: #e2dfe9; }
'''.replace('__ASSETS__',(Path(__file__).parent/'assets').as_posix())
