import sys

from autotrainer.pyside.application import AutoTrainerGUIApplication

from tools.head_fix.model.app_model import AppModel
from tools.head_fix.view.main_window import MainWindow


def run_head_fix_ui(allow_can_emulation: bool = False) -> int:
    app = AutoTrainerGUIApplication(sys.argv)

    model = AppModel()

    window = MainWindow(app, model)

    window.show()

    window.on_activated()

    return app.exec()
