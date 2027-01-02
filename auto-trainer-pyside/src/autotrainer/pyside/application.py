import functools

from PySide6 import QtWidgets, QtCore


def call_on_gui(func):
    """Helper to relay all the calls of a function to the UI (main) thread"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        app = QtWidgets.QApplication.instance()
        if app is None:
            raise RuntimeError('AutoTrainerGUIApplication not initialized')
        assert isinstance(app, AutoTrainerGUIApplication)
        # It is safe to use a signal emit from any other thread.
        app.ui_work_load.emit((func, args, kwargs))
    return wrapper


@QtCore.Slot(object)  # not necessary but still keeping, as it's better usage.
def ui_work_load_execute(raw):
    func, args, kwargs = raw
    func(*args, **kwargs)


class AutoTrainerGUIApplication(QtWidgets.QApplication):
    """AutoTrainer Main Application"""

    ui_work_load = QtCore.Signal(object)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ui_work_load.connect(ui_work_load_execute)
