import math
from typing import Optional, Any, Protocol, Dict

from autotrainer.api import ApiEventKind, build_event
from autotrainer.api.event import CommandContext

from autotrainer.core import (
    EventManager,
    SystemStatusMessageKind,
    ObservableObject,
    get_perf_now,
)
from autotrainer.core.logging import get_verbose_logger
from autotrainer.core.message.message_handler import CommandResult

from .device_interface import DeviceInterface
from .device_api import DeviceApi

logger = get_verbose_logger(__name__)


class Device(ObservableObject):
    """Defines the required methods to represent a device."""

    CommandResult = CommandResult

    UUID_ACK_TIMEOUT_ENGAGED = "uuid_ack_timeout_engaged"  # when any of pellet or magnet uuid ack times out
    PELLET_UUID_ACK_TIMEOUT_ENGAGED = "pellet_uuid_ack_timeout_engaged"  # actually unused
    MAGNET_UUID_ACK_TIMEOUT_ENGAGED = "magnet_uuid_ack_timeout_engaged"  # actually unused
    PELLET_STATUS_TIMEOUT_ENGAGED = "pellet_status_timeout_engaged"  # all pellet board status messages
    TUNNEL_STATUS_TIMEOUT_ENGAGED = "tunnel_status_timeout_engaged"  # all magnet board status messages
    COMMAND_NACK_ENGAGED = "command_nack_engaged"  # when any command with uuid is NACKed

    def __init__(
        self,
        dev_interface: DeviceInterface,
        api: Optional[DeviceApi] = None,
        *,
        event_names=(),
    ):
        super().__init__(event_names=event_names)
        self._api = api
        self._interface = dev_interface
        self._tunnel_status_timeout_engaged = False
        self._pellet_status_timeout_engaged = False
        self._command_nack_engaged = False
        self._command_token_2_command_result: Dict[Any, CommandResult] = {}

    @property
    def connected(self) -> bool:
        """Say if it's connected to device"""

    @property
    def writer_watchdog_perf_c(self) -> float:
        """The writer command thread watchdog perf counter"""

    def connect(self):
        """Request connect to the device"""

    def disconnect(self):
        """Request disconnect from the device"""

    def notify_data(self, data: Any) -> None:
        """Notification for data received from the device

        :param data: one or more bytes received from the device to be handled/interpreted by this Device instance
        """

    def notify_message(self, kind: int, data: Any, context: Optional[Any] = None) -> None:
        """Notification for messages received from the client script or application

        A set of message kind values and any expected associated data are typically defined by specific Device subclass
        implementation.  Context is an optional argument whose value is returned to the caller when the action taken by
        the message kind is complete.  For example, if the action is to send data to the physical device and received a
        response, the context will be returned as part of the DeviceApi message_callback.

        :param kind: A value whose interpretation will be Device dependent
        :param data: Any additional data required for the message beyond the kind
        :param context: A value to be returned to caller upon completion of the message
        """

    def _acknowledge_command(self, token, *, perf_c: Optional[float]=None, error: Optional[Any] = None,
                             skipped: bool = False):
        cmd_res = self._command_token_2_command_result.pop(token, None)  # always pop
        if token is None:  # if a caller has given a None token, it means it doesn't want to get the ack,
            # so makes that.
            return
        if perf_c is None:
            perf_c = get_perf_now()
        EventManager.default().post_event(build_event(
            ApiEventKind.deviceCommandAcknowledge, CommandContext(context=token)))
        api = self._api
        if api is None:
            return
        if cmd_res is None:  # should not happen but is ok to be liberal here
            cmd_res = CommandResult()
        cmd_res.succeeded = error is None
        cmd_res.error = error
        cmd_res.skipped = skipped
        (logger.verbose if cmd_res.succeeded else logger.error)(
            "sending command ack: %s perf_c=%.3f result=%s", token, perf_c, cmd_res)
        api.send_message(SystemStatusMessageKind.ACKNOWLEDGE, (token, perf_c, cmd_res))

    @property
    def api(self):
        return self._api

    @api.setter
    def api(self, value: DeviceApi):
        self._api = value

    @property
    def device_interface(self) -> DeviceInterface:
        return self._interface

    @property
    def tunnel_status_timeout_engaged(self) -> bool:
        return self._tunnel_status_timeout_engaged

    @tunnel_status_timeout_engaged.setter
    def tunnel_status_timeout_engaged(self, value):
        prev, self._tunnel_status_timeout_engaged = self._tunnel_status_timeout_engaged, value
        if prev != value:
            (logger.notice if prev else logger.error)("tunnel_status_timeout=%s", value)
        self._on_property_changed(self.TUNNEL_STATUS_TIMEOUT_ENGAGED, value, prev)

    @property
    def pellet_status_timeout_engaged(self) -> bool:
        return self._pellet_status_timeout_engaged

    @pellet_status_timeout_engaged.setter
    def pellet_status_timeout_engaged(self, value):
        prev, self._pellet_status_timeout_engaged = self._pellet_status_timeout_engaged, value
        if prev != value:
            (logger.notice if prev else logger.error)("pellet_status_timeout=%s", value)
        self._on_property_changed(self.PELLET_STATUS_TIMEOUT_ENGAGED, value, prev)

    @property
    def command_nack_engaged(self) -> bool:
        return self._command_nack_engaged

    @command_nack_engaged.setter
    def command_nack_engaged(self, value):
        prev, self._command_nack_engaged = self._command_nack_engaged, value
        self._on_property_changed(self.COMMAND_NACK_ENGAGED, value, prev)
