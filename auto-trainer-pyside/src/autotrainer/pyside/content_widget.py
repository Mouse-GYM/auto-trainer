from PySide6.QtWidgets import QWidget

from autotrainer.pyside.application import call_on_gui


def InvokeMethod(func, *args, **kwargs):
    call_on_gui(func)(*args, **kwargs)


invoke_method = call_on_gui


class ContentWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.setContentsMargins(0, 0, 0, 0)

    def set_is_editable(self, is_editable: bool):
        """Set widget as editable"""

    def set_is_capture_active(self, is_active: bool):
        """Set capture as active"""

    def on_activated(self):
        """On activated"""

    def on_close(self):
        """On close"""
