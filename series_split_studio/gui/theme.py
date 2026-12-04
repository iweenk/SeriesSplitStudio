STYLE = """
QWidget { background: #171b23; color: #e7edf7; font-size: 13px; }
QMainWindow { background: #171b23; }
QLabel#title { font-size: 23px; font-weight: 650; color: #f0f5ff; }
QLabel#section { font-weight: 600; color: #d3deef; }
QLabel#muted { color: #9facc0; }
QLabel#error { color: #ff9a94; }
QPushButton, QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit {
    background: #262e3b; border: 1px solid #3a4659; border-radius: 5px;
    min-height: 27px; padding: 3px 8px; selection-background-color: #305b99;
}
QPushButton:hover { background: #344257; border-color: #6899d9; }
QPushButton:pressed { background: #1d2b42; }
QPushButton[primary="true"] { background: #285db4; border-color: #437fcf; color: #fff; font-weight: 600; }
QPushButton[primary="true"]:hover { background: #3471ce; }
QPushButton:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {
    color: #8794a7; background: #202630; border-color: #313949;
}
QComboBox::drop-down { border: 0; width: 23px; }
QGroupBox { background: #1d232d; border: 1px solid #303a4b; border-radius: 6px; margin-top: 14px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #d6e0ef; }
QTabWidget::pane { border: 1px solid #303a4b; background: #1d232d; }
QTabBar::tab { background: #212835; padding: 9px 10px; color: #aeb9ca; }
QTabBar::tab:selected { background: #2b3c58; color: #eef5ff; border-bottom: 2px solid #538fe5; }
QScrollArea { border: none; }
QTableView, QListWidget { background: #1d232d; alternate-background-color: #232b37;
    gridline-color: #303a4b; border: 1px solid #303a4b; selection-background-color: #365582; }
QHeaderView::section { background: #263141; color: #cbd6e7; border: 0; padding: 6px; }
QStackedWidget#monitor, QStackedWidget#monitor QLabel, QVideoWidget { background: #10141c; color: #aeb9ca; }
QProgressBar { background: #222b38; border: 1px solid #364154; border-radius: 5px; text-align: center; min-height: 17px; }
QProgressBar::chunk { background: #3b76d1; }
QSplitter::handle { background: #171b23; }
QSlider::groove:horizontal { height: 4px; background: #3a465a; }
QSlider::handle:horizontal { background: #629ef0; width: 13px; margin: -5px 0; border-radius: 6px; }
"""
