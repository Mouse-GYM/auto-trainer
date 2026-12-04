from unittest import mock

from autotrainer.api import ApiDetectorKind, ApiEventKind
from autotrainer.core import EventManager

from tools.acquisition.model import hardware_model


def test_post_detector_event_posts_detector_status():
    manager = mock.MagicMock(spec=EventManager)
    hardware_model._post_detector_event(manager, ApiDetectorKind.deviceAckTimeOut, True, False)
    manager.post_event.assert_called_once()
    info = manager.post_event.call_args.args[0]
    assert info.kind == ApiEventKind.detectorChanged
    assert str(info.context) == (
        "{'detector_id': <ApiDetectorKind.deviceAckTimeOut: 401>, 'is_active': True, 'is_enabled': False}")
