"""
Device interface for the CANbus protocol to the Alogus device.

Extends the Device class that defines a fixed API to access the device. This
class relies on the CanInterface class to send and receive data.

"""
import collections
import copy
import dataclasses
import logging
import math
import os
import queue
import threading
import time
import uuid
from functools import partial
from typing import Tuple, Union, SupportsInt, List, Optional, Any, cast, Dict, Literal, Callable, Protocol

from autotrainer.core import Offset3DTuple, get_perf_now, Motor
from autotrainer.core import (SystemStatusMessageKind, SystemCommandKind,
                              AudioSpectrumData, Offset3DTuple)
from autotrainer.core.logging import get_verbose_logger
from autotrainer.core.message import SystemDataArgsKwargs
from autotrainer.core.observable_object import EventHandler
from autotrainer.core.analysis.head_fix_measurement import HeadFixMeasurement

from .motor_steps import MotorSteps
from .device import Device
from .emulation_interface import EmulationInterface
from .device_api import DeviceApi
from .can_interface import CanInterface, Target, target_of_motor
from .device_interface import (
    Acknowledge,
    AnalogOutput,
    AnalogOutputs,
    AudioData,
    DoorData,
    LoadCellReading,
    PressureReading,
    Motor,
    DigitalOutputs,
    Status,
    Tone,
    ColorLed,
    MagnetDigitalInputs,
    PelletDigitalInputs,
    ServoConfig,
    StepperConfig,
    SensorStatus,
    ServoStatus,
    StepperStatus,
    Version, Uptime,
)

logger = get_verbose_logger(__name__)

_force_emulation = os.getenv("AUTOTRAINER_FORCE_CAN_EMULATION_IFACE", "") == "1"
if _force_emulation:
    HAVE_CAN_DEVICE = False
else:
    try:
        from pyjerrycan import JerryCAN, JerryCANMsg, JerryCANCfgMsg, JerryCANCmdType  # noqa

        HAVE_CAN_DEVICE = True
    except ModuleNotFoundError:
        HAVE_CAN_DEVICE = False


# this is used to reduce the rate of messages sent to "clients/listeners" to the property changed callback:
_similar_data_refresh_delay = os.getenv("AUTOTRAINER_DEVICE_SIMILAR_DATA_REFRESH_DELAY") or 2.5
_similar_data_refresh_delay = float(_similar_data_refresh_delay)

# some sentinels object:

class _Sentinel:

    def __init__(self, role):
        self.role = role

    def __repr__(self):
        return self.role


# this is used from CAN reader thread to put to CAN writer thread message queue :
_uuid_ack = _Sentinel(role="uuid_ack")

# this is used by CAN writer thread to manage its handling of internal queue of received commands to be executed.
_next_compound = _Sentinel(role="next_compound")

# for eventual retry when uuid ack timeout:
_retry_compound = _Sentinel(role="retry_compound")
_retry_full = _Sentinel(role="retry_full")


def _no_op():
    return True


def _no_op_handler(_):
    return True


def unpack_data_arg(data):
    if isinstance(data, SystemDataArgsKwargs):
        return data.args, data.kwargs
    return (data,), {}


def apply_system_command_with_data_args(func, data):
    args, kwargs = unpack_data_arg(data)
    return func(*args, **kwargs)


StepperStatusCacheT = Dict[
    SystemStatusMessageKind,
    Tuple[
        Tuple[float, float, bool, bool],
        float
    ],  # data, perf_c
]

ServoStatusCacheT = Dict[
    SystemStatusMessageKind,
    Tuple[float, float],  # position, perf_c
]

@dataclasses.dataclass
class _BoardPendingContext:
    uuid_ack_timeout_engaged_property_name: str  # but actually unused
    target: Optional[Target]  # the associated target (Pellet/Magnet), or None for no-board related commands.
    active_error: Optional[Any] = None  # a possible active error associated with the board
    #
    ctx: Optional[str] = None  # current command context (token)
    kind: Optional[Any] = None  # "kind", can be different things
    uuid: Optional[int] = None # currently awaited uuid ack
    uuid_ack_perf_c: float = -math.inf
    skip_uuid_ack_perf_c: bool = False
    ack_perf_timeout: float = math.inf  # perf timeout for current uuid ack
    prev_command: Optional[Tuple[Any, Any, Optional[Any], Optional[Any]]] = None  # (kind, data, ctx, perf_c)
    prev_command_relative: bool = False
    uuid_ack_timeout_engaged: bool = False
    repeated_command_count: int = 0
    compound_steps: Optional[List[Dict[str, Any]]] = None
    command_perf_c: float = math.nan  # current main command perf_c
    last_command_is_move_stepper: bool = False
    last_command_is_tare: bool = False

    def clear(self):
        """Clear the board of any currently associated command"""
        self.kind = self.ctx = self.uuid = self.prev_command = self.compound_steps = None
        self.repeated_command_count = 0
        self.command_perf_c = math.nan
        self.prev_command_relative = False
        self.last_command_is_move_stepper = False
        self.last_command_is_tare = False

    def is_available(self):
        return (
                self.ctx is None
            and self.uuid is None
            and self.prev_command is None
            and (self.compound_steps is None or len(self.compound_steps) == 0)
        )


class _AdmittedTareToken:
    """Context of the one tare in flight.

    Requester tokens can repeat ("tare") or be None, so the admitted tare travels under this unique token instead;
    acknowledging it is then the single point where the tare ends, whichever path ends it.
    """

    __slots__ = ("ctx",)

    def __init__(self, ctx: Optional[Any]):
        self.ctx = ctx

    def __repr__(self) -> str:
        return f"tare:{self.ctx}"


@dataclasses.dataclass
class _TareGate:
    admitted: Optional[_AdmittedTareToken] = None
    coalesced_contexts: List[Any] = dataclasses.field(default_factory=list)
    last_tare_end_perf_c: float = -math.inf
    last_request_perf_c: float = -math.inf
    # None while not backed off, so the device's default_tare_cooldown_duration applies, even when overridden per
    # instance after construction
    backoff_cooldown_duration: Optional[float] = None


def _make_proc_access(name: str):
    def wrapped(self: "CanDevice"):
        return self._steps_procedures[name]
    wrapped.__name__ = f"_{name}"
    return property(wrapped)


class UptimeEvent(Protocol):
    def __call__(self, target: int, uptime_msecs: int, *, is_boot: bool = False):
        """Uptime event"""


class CanDeviceEvents:
    uptime_refreshed = EventHandler[UptimeEvent]


class CanDevice(Device):

    uptime_refreshed: CanDeviceEvents.uptime_refreshed

    default_command_write_failed_repeat_count: int = 3
    default_command_ack_timeout_duration: float = 3  # seconds
    # Tare cooldown, in seconds: no tare is sent until the cooldown has passed since the previous tare ended. Each
    # request skipped by the cooldown doubles it, up to the max, and it returns to the default once no tare request
    # has arrived for the reset duration.
    # The default must stay above the auto-tare monitor's re-trigger interval (~2.6 s with its 2.0 s buffer), or the
    # monitor's reaction to its own tare gets through as a second hardware tare.
    default_tare_cooldown_duration: float = 3
    max_tare_cooldown_duration: float = 15
    tare_cooldown_reset_quiet_duration: float = 60

    default_command_ack_timeout_repeat_count: int = 3
    default_max_failed_command_count: int = 1  # failed command is command with uuid having been NACKed
    # for now refusing to retry a NACK command, so max_failed_count == 1

    same_data_refresh_delay: float = _similar_data_refresh_delay
    """When > 0: if new data value is equal to previous value,
    and elapsed time since last one is smaller than this delay: skip data update.
    """

    default_board_status_timeout_delay: float = 15  # seconds

    _motor_to_status_kind = {
        Motor.PELLET_X_MOTOR: SystemStatusMessageKind.PELLET_MOTOR_X,
        Motor.PELLET_Y_MOTOR: SystemStatusMessageKind.PELLET_MOTOR_Y,
        Motor.PELLET_Z_MOTOR: SystemStatusMessageKind.PELLET_MOTOR_Z,
        Motor.PELLET_LOAD_SERVO: SystemStatusMessageKind.PELLET_LOAD,
        Motor.PELLET_COVER_SERVO: SystemStatusMessageKind.PELLET_COVER,
        Motor.TUNNEL_MAGNET_SERVO: SystemStatusMessageKind.HEAD_MAGNET,
        Motor.TUNNEL_GATE_SERVO: SystemStatusMessageKind.TUNNEL_GATE_SERVO,
        Motor.TUNNEL_FAN_SERVO: SystemStatusMessageKind.TUNNEL_FAN,
    }

    _motor_to_coordinate_char = {
        Motor.PELLET_X_MOTOR: "x",
        Motor.PELLET_Y_MOTOR: "y",
        Motor.PELLET_Z_MOTOR: "z",
    }
    _motor_to_coordinate_idx = {
        Motor.PELLET_X_MOTOR: 0,
        Motor.PELLET_Y_MOTOR: 1,
        Motor.PELLET_Z_MOTOR: 2,
    }

    def __init__(self, api: Optional[DeviceApi] = None, buffer_size: int = 50, force_emulation: bool = False):
        """
        Initialize the CANbus device interface.

        Args:
            api: The device API instance to use for communication
            buffer_size: Size of the measurement buffer
            force_emulation: Whether to force using emulation mode even if hardware is available
        """
        self._interface: Union[CanInterface, EmulationInterface] = \
            CanInterface() if HAVE_CAN_DEVICE and not force_emulation else EmulationInterface()

        super().__init__(self._interface, api, event_names=tuple(a for a in dir(CanDeviceEvents) if not a.startswith("_")))

        self._want_exit = threading.Event()

        self._measurement_buffer_count = buffer_size
        self._measurements: List[HeadFixMeasurement] = []

        self._current_pressure = 0
        self._current_digital = False
        self._current_temperature = 0
        self._current_humidity = 0
        self._current_audio = []

        self._init_default_move_configs()
        self._compound_movement: Optional[List[Dict[str, Any]]] = None

        self._last_limit_switch: Dict[Motor, Optional[bool]] = {
            Motor.PELLET_X_MOTOR: None,
            Motor.PELLET_Y_MOTOR: None,
            Motor.PELLET_Z_MOTOR: None,
        }
        self._last_pellet_pos = Offset3DTuple(math.nan, math.nan, math.nan)
        self._last_send_pos = Offset3DTuple(math.nan, math.nan, math.nan)

        if not HAVE_CAN_DEVICE:
            logger.warning(
                "Alogus hardware or hardware support not found. Using emulation interface.")

        self._motor_configs: Dict[Motor, Union[StepperConfig, ServoConfig]] = {}
        # ensure we have config for these steppers/servos, even if empty/default:
        for m in {Motor.PELLET_X_MOTOR, Motor.PELLET_Y_MOTOR, Motor.PELLET_Z_MOTOR}:
            self._motor_configs[m] = StepperConfig(motor=m)
        for m in {Motor.TUNNEL_GATE_SERVO, Motor.TUNNEL_FAN_SERVO, Motor.TUNNEL_MAGNET_SERVO,
                  Motor.PELLET_COVER_SERVO, Motor.PELLET_LOAD_SERVO}:
            self._motor_configs[m] = ServoConfig(motor=m)
        # NB: these are the config possibly written/set to the motors.
        # Not the config reported by the motor themselves.

        self._init_handlers()

        self._prev_command_timeout: Optional[float] = self.default_command_ack_timeout_duration
        self._prev_command: Optional[Tuple[
            Any,  # kind
            Any,   # data
            Optional,  # ctx
            Optional,  # perf_c
        ]] = None
        self._prev_command_is_relative = False

        self._commands_queue = queue.Queue()
        self._commands_handler_thread: Optional[threading.Thread] = None
        self._commands_handler_watchdog_perf_c = math.nan
        self._tunnel_pellet_status_check_thread: Optional[threading.Thread] = None
        # internal data cache:
        self._previous_stepper_status_pos_perf_c: StepperStatusCacheT = {}  # (None, -math.inf)
        self._previous_servo_status_pos_perf_c: ServoStatusCacheT = {}  # (None, -math.inf)
        self._prev_tunnel_gate_open_perf_c: Tuple[Optional[bool], float] = (None, -math.inf)

        self._boards_pending_ctx: Dict[Optional[Target], _BoardPendingContext] = {
            None: _BoardPendingContext(
                target=None, uuid_ack_timeout_engaged_property_name=""
            ),
            Target.PELLET_DEVICE: _BoardPendingContext(
                target=Target.PELLET_DEVICE,
                uuid_ack_timeout_engaged_property_name=self.PELLET_UUID_ACK_TIMEOUT_ENGAGED,
            ),
            Target.MAGNET_DEVICE: _BoardPendingContext(
                target=Target.MAGNET_DEVICE,
                uuid_ack_timeout_engaged_property_name=self.MAGNET_UUID_ACK_TIMEOUT_ENGAGED,
            ),
        }
        self._tare_gate = _TareGate()  # only touched from the command handler thread

    _load_pellet = _make_proc_access("load_pellet")
    _send_pellet = _make_proc_access("send_pellet")
    _cover_pellet = _make_proc_access("cover_pellet")
    _release_pellet = _make_proc_access("release_pellet")
    _open_tunnel_gate = _make_proc_access("open_tunnel_gate")
    _close_tunnel_gate = _make_proc_access("close_tunnel_gate")
    _move_retract = _make_proc_access("move_retract")

    def _init_default_move_configs(self):
        self._steps_procedures = dict(
            load_pellet=default_load_pellet(),
            send_pellet=default_send_pellet(),
            cover_pellet=default_cover_pellet(),
            release_pellet=default_release_pellet(),
            open_tunnel_gate=default_open_gate(),
            close_tunnel_gate=default_close_gate(),
            move_retract=default_move_retract(),
        )

    def _clear_caches(self):
        for cache in (
            self._previous_stepper_status_pos_perf_c,
            self._previous_servo_status_pos_perf_c,
        ):
            cache.clear()
        self._prev_tunnel_gate_open_perf_c = (None, -math.inf)

    def _handle_tare(self, data=None):
        success = self._interface.tare_load_cell()
        if success:
            tgt = self._find_command_next_board_target(SystemCommandKind.UPDATE_SCALE_TARE, None)
            board = self._boards_pending_ctx[tgt]
            board.last_command_is_tare = True
        return success

    def _tare_cooldown_duration(self) -> float:
        backoff = self._tare_gate.backoff_cooldown_duration
        return self.default_tare_cooldown_duration if backoff is None else backoff

    def _admit_tare_request(self, ctx) -> Optional[_AdmittedTareToken]:
        """Return the token to dispatch this tare under, or None when the request was merged or skipped."""
        gate = self._tare_gate
        now = get_perf_now()
        quiet_duration = now - gate.last_request_perf_c
        gate.last_request_perf_c = now
        if gate.backoff_cooldown_duration is not None and quiet_duration >= self.tare_cooldown_reset_quiet_duration:
            gate.backoff_cooldown_duration = None
            logger.verbose("tare cooldown reset to %.1fs after %.1fs without tare requests",
                           self.default_tare_cooldown_duration, quiet_duration)
        if gate.admitted is not None:
            logger.verbose("skipping tare request ctx=%s: merged into pending %s", ctx, gate.admitted)
            gate.coalesced_contexts.append(ctx)
            return None
        cooldown = self._tare_cooldown_duration()
        if now < gate.last_tare_end_perf_c + cooldown:
            # not min() alone: that would cut a default already above the max (tests use 60 s) down to the max
            if cooldown < self.max_tare_cooldown_duration:
                cooldown = min(cooldown * 2, self.max_tare_cooldown_duration)
                gate.backoff_cooldown_duration = cooldown
                logger.verbose("tare cooldown raised to %.1fs", cooldown)
            logger.verbose("skipping tare request ctx=%s: %.2fs of tare cooldown left",
                           ctx, gate.last_tare_end_perf_c + cooldown - now)
            if ctx is not None:
                self._acknowledge_command(ctx, error=None, skipped=True)
            return None
        gate.admitted = _AdmittedTareToken(ctx)
        return gate.admitted

    def _handle_delay(self, duration: float):
        success = self._interface.delay(duration)
        if success:
            duration += 1
            logger.debug("delay: setting command timeout to requested duration + 1: (%s)", duration)
            self._prev_command_timeout = duration
        return success

    def _handle_play_tone(self, freq, duration):
        success = self._interface.emit_tone(freq, duration)
        if success:
            duration += 1
            logger.debug("play_tone: setting command timeout to requested duration + 1: (%s)", duration)
            self._prev_command_timeout = duration
        return success

    def _apply_set_or_move(self, func, motor, *args, **kwargs):
        # used for move/set x/y/z
        has_relative = "relative" in kwargs
        is_relative = has_relative and kwargs["relative"]
        if motor is not None:
            cfg = self._motor_configs[motor]
            if cfg.uuid_ack_timeout is not None:
                self._prev_command_timeout = cfg.uuid_ack_timeout
        self._prev_command_is_relative = is_relative
        board_ctx = self._boards_pending_ctx[Target.PELLET_DEVICE]
        iface = self._interface
        board_ctx.last_command_is_move_stepper = func in {
            iface.move_motor_x, iface.move_motor_y, iface.move_motor_z,
        }
        return func(*args, **kwargs)

    def _init_handlers(self):

        def handle_board_clear_error(target: Target):
            board_ctx = self._boards_pending_ctx[target]
            board_ctx.active_error = None
            uuid_ack_timeout_before = self._boards_has_ack_timeout_engaged()
            board_ctx.uuid_ack_timeout_engaged = False
            board_ctx.clear()
            self.command_nack_engaged = any(b.active_error is not None for b in self._boards_pending_ctx.values())
            self.property_changed(self.UUID_ACK_TIMEOUT_ENGAGED, self._boards_has_ack_timeout_engaged(), uuid_ack_timeout_before)
            return True

        def handle_servo_move(motor: Motor, position):
            steps = self._make_servo_move_steps(motor, position)
            return self._start_sequence(MotorSteps(f"move_servo_{motor.name}", steps))

        def handle_servo_sequence(motor: Motor, sequence: MotorSteps):
            step, steps = self._make_servo_steps(motor)
            sequence_steps = [{**step, **sub_step} for sub_step in sequence.steps]
            if len(steps) > 1:  # attach/detach
                step_idx = steps.index(step)
                steps[step_idx:-1] = sequence_steps
            else:
                steps = sequence_steps
            return self._start_sequence(MotorSteps(f"{motor.name}_{sequence.name}", steps))

        def set_steps_proc(name: str, proc: MotorSteps):
            if name not in self._steps_procedures:
                logger.error("Unknown step procedure: %r", name)
                return True
            if isinstance(proc, MotorSteps) and not proc.is_empty:
                self._steps_procedures[name] = proc
                logger.verbose("set procedure %r to %s", name, proc)
            else:
                logger.warning("set_%s_proc: empty proc: %s", name, proc)
            return True

        def set_load_pellet_proc(proc):
            return set_steps_proc("load_pellet", proc)

        def set_send_pellet_proc(proc):
            return set_steps_proc("send_pellet", proc)

        def set_cover_pellet_proc(proc):
            return set_steps_proc("cover_pellet", proc)

        def set_release_pellet_proc(proc):
            return set_steps_proc("release_pellet", proc)

        def set_move_retract_proc(proc):
            return set_steps_proc("move_retract", proc)

        apply_set_or_move = self._apply_set_or_move

        # Initialize command handlers lookup table
        self._command_handlers = {
            SystemCommandKind.REQUEST_VERSION:
                lambda data: self._interface.request_version(),

            SystemCommandKind.BOARD_REBOOT: self._interface.board_reboot,

            SystemCommandKind.BOARD_CLEAR_ERROR: handle_board_clear_error,

            SystemCommandKind.MOVE_MAGNET_SERVO: partial(handle_servo_move, Motor.TUNNEL_MAGNET_SERVO),

            SystemCommandKind.MOVE_LOAD_SERVO: partial(handle_servo_move, Motor.PELLET_LOAD_SERVO),

            SystemCommandKind.MOVE_COVER_SERVO: partial(handle_servo_move, Motor.PELLET_COVER_SERVO),

            SystemCommandKind.MOVE_GATE_SERVO: partial(handle_servo_move, Motor.TUNNEL_GATE_SERVO),

            SystemCommandKind.SET_X: partial(apply_set_or_move, self._interface.set_motor_x, None),

            SystemCommandKind.SET_Y: partial(apply_set_or_move, self._interface.set_motor_y, None),

            SystemCommandKind.SET_Z: partial(apply_set_or_move, self._interface.set_motor_z, None),

            SystemCommandKind.MOVE_X: partial(apply_set_or_move, self._interface.move_motor_x,
                                              Motor.PELLET_X_MOTOR),

            SystemCommandKind.MOVE_Y: partial(apply_set_or_move, self._interface.move_motor_y,
                                              Motor.PELLET_Y_MOTOR),

            SystemCommandKind.MOVE_Z: partial(apply_set_or_move, self._interface.move_motor_z,
                                              Motor.PELLET_Z_MOTOR),

            # NB: at the moment SEND_TO_LIMITS == SEND_HOME basically
            SystemCommandKind.SEND_TO_LIMITS:
                lambda data: self._start_sequence(MotorSteps(
                    "send_to_limits",
                    [mk_step("home", d)
                     for d in (data if isinstance(data, (list, tuple)) else [data])
                     ]
                )),

            SystemCommandKind.SEND_HOME:
                lambda _: self._start_sequence(MotorSteps(
                    "send_home",
                    [mk_step("home", m)
                     for m in (Motor.PELLET_Y_MOTOR, Motor.PELLET_Z_MOTOR, Motor.PELLET_X_MOTOR)]
                )),

            # NB: only used by test and can_console, we should always use SEND_PELLET instead.
            SystemCommandKind.SEND_FIXED_XYZ: lambda _: self._interface.fixed_position(),

            # NB: the following sequences are using "predefined" move,
            # that are below automatically handled for possible servo attach/detach
            SystemCommandKind.LOAD_PELLET: lambda _: self._start_sequence(self._load_pellet),
            SystemCommandKind.SEND_PELLET: lambda _: self._start_sequence(self._send_pellet),

            SystemCommandKind.RELEASE_PELLET: lambda _: self._start_sequence(self._release_pellet),
            SystemCommandKind.COVER_PELLET: lambda _: self._start_sequence(self._cover_pellet),

            SystemCommandKind.SEND_RETRACT: lambda _: self._start_sequence(self._move_retract),

            # on the other side we don't have "predefined" for open/close gate:
            SystemCommandKind.OPEN_TUNNEL_GATE: lambda _: handle_servo_sequence(Motor.TUNNEL_GATE_SERVO, self._open_tunnel_gate),
            SystemCommandKind.CLOSE_TUNNEL_GATE: lambda _: handle_servo_sequence(Motor.TUNNEL_GATE_SERVO, self._close_tunnel_gate),

            SystemCommandKind.TUNNEL_FAN_ON: \
                lambda _: self._interface.set_digital_output(DigitalOutputs(1), True),
            SystemCommandKind.TUNNEL_FAN_OFF:
                lambda _: self._interface.set_digital_output(DigitalOutputs(1), False),

            # digital only allow 2 "position"
            # SystemCommandKind.TUNNEL_FAN_SET: partial(handle_servo_move, Motor.TUNNEL_FAN_SERVO),

            SystemCommandKind.DELAY: self._handle_delay,

            SystemCommandKind.READ_MOTOR_CONFIGURATION: self._interface.request_motor_config,

            SystemCommandKind.WRITE_MOTOR_CONFIGURATION: self._handle_write_motor_configuration,

            SystemCommandKind.SET_STEPS_PROCEDURE: set_steps_proc,

            SystemCommandKind.SET_LOAD_PELLET_PROCEDURE: set_load_pellet_proc,

            SystemCommandKind.SET_SEND_PELLET_PROCEDURE: set_send_pellet_proc,

            SystemCommandKind.SET_COVER_PELLET_PROCEDURE: set_cover_pellet_proc,

            SystemCommandKind.SET_RELEASE_PELLET_PROCEDURE: set_release_pellet_proc,

            SystemCommandKind.SET_MOVE_RETRACT_PROCEDURE: set_move_retract_proc,

            SystemCommandKind.UPDATE_SCALE_TARE: self._handle_tare,

            SystemCommandKind.SET_DIGITAL_OUTPUT:
                lambda data: self._interface.set_digital_output(DigitalOutputs(data[0]), data[1]),

            SystemCommandKind.SET_ANALOG_OUTPUT:
                lambda data: self._interface.set_analog_output(AnalogOutputs(data[0]), data[1]),

            SystemCommandKind.SET_RGB_LED:
                lambda data: self._interface.set_color_led(data[0], data[1], data[2]),

            SystemCommandKind.PLAY_TONE:
                lambda data: self._handle_play_tone(*((data[0], data[1]) if isinstance(data, tuple) else (data, 0.5))),

            SystemCommandKind.SET_MOTOR_DRIFT: self._interface.set_motors_drift,
            SystemCommandKind.SET_AUTO_CORRECT_DRIFT: self._interface.set_auto_correct_motor_drift,

            SystemCommandKind.SERVO_ATTACH: self._interface.servo_attach,
            SystemCommandKind.SERVO_DETACH: self._interface.servo_detach,

            # No-op handlers
            SystemCommandKind.STREAM_START: _no_op_handler,
            SystemCommandKind.STREAM_STOP: _no_op_handler,
        }

        # Initialize data / response handlers lookup table

        def set_current_pressure(m):
            self._current_pressure = m.pressure

        def set_current_temp_humidity(m):
            self._current_temperature = m.temperature_c
            self._current_humidity = m.humidity_percent

        def set_current_digital(m: MagnetDigitalInputs):
            self._current_digital = m.continuity_0

        def handle_motor_config(m: Union[StepperConfig, ServoConfig]):
            # do we want to:
            #   self._motor_configs[m.motor] = m
            # as we do for written motor configs ? but probably better to not do it here.
            self._api.send_message(SystemStatusMessageKind.MOTOR_CONFIGURATION, m)

        previous_stimuli_data_perf_c = (None, -math.inf)
        def handle_stimuli_msg(m):
            nonlocal previous_stimuli_data_perf_c
            new_data = [m.stimulus_1, m.stimulus_2, m.stimulus_3, m.stimulus_4]
            prev_data, prev_perf_c = previous_stimuli_data_perf_c
            p_now = get_perf_now()
            if new_data != prev_data or p_now - prev_perf_c > self.same_data_refresh_delay:
                previous_stimuli_data_perf_c = (new_data, p_now)
                self._api.send_message(SystemStatusMessageKind.STIMULUS_INPUTS, new_data)

        previous_door_data_perf_c = (None, -math.inf)
        def handle_door_msg(m: DoorData):
            nonlocal previous_door_data_perf_c
            new_data = (m.door1, m.door2, m.door3, m.ext_button)
            p_now = get_perf_now()
            prev_data, prev_perf_c = previous_door_data_perf_c
            if new_data != prev_data or p_now - prev_perf_c > self.same_data_refresh_delay:
                previous_door_data_perf_c = (new_data, p_now)
                send_msg = self._api.send_message
                send_msg(SystemStatusMessageKind.FRONT_DOOR, m.door1 != 0),
                send_msg(SystemStatusMessageKind.DRAWER_DOOR, m.door2 != 0),
                send_msg(SystemStatusMessageKind.SPARE_DOOR, m.door3 != 0),
                send_msg(SystemStatusMessageKind.EXT_BUTTON, m.ext_button != 0)

        prev_color_led = (None, -math.inf)
        def handle_color_led(m: ColorLed):
            nonlocal prev_color_led
            new_data = (m.red, m.green, m.blue)
            p_now = get_perf_now()
            prev_data, prev_perf_c = prev_color_led
            if new_data != prev_data or p_now - prev_perf_c > self.same_data_refresh_delay:
                self._api.send_message(SystemStatusMessageKind.COLOR_LED, m)
                prev_color_led = (new_data, p_now)

        self._data_handlers = {
            Status: _no_op_handler,  # No-op for Status messages
            Tone: _no_op_handler,
            ColorLed: handle_color_led,
            AnalogOutput: _no_op_handler,

            LoadCellReading: self._handle_load_cell_reading,
            PressureReading: set_current_pressure,
            SensorStatus: set_current_temp_humidity,

            MagnetDigitalInputs: set_current_digital,

            PelletDigitalInputs: handle_stimuli_msg,

            AudioData: lambda message: (
                self._api.send_message(SystemStatusMessageKind.AUDIO_SPECTRUM,
                                       AudioSpectrumData(when_val=message.when,
                                                         index_val=message.index,
                                                         magnitudes_val=message.magnitudes))
            ),

            StepperStatus: self._report_stepper_status,

            ServoStatus: self._report_servo_status,

            StepperConfig: handle_motor_config,
            ServoConfig: handle_motor_config,

            Version: lambda message: \
                self._api.send_message(SystemStatusMessageKind.FIRMWARE_VERSION, message.version),

            DoorData: handle_door_msg,

            Acknowledge: self._handle_ack,

            Uptime: self._handle_uptime,
        }

    @property
    def writer_watchdog_perf_c(self) -> float:
        return self._commands_handler_watchdog_perf_c

    def _put_to_cmd_queue(self, obj):
        cmd_thread = self._commands_handler_thread
        # cmd thread is started on connect()
        if cmd_thread is not None and not cmd_thread.is_alive():
            raise RuntimeError("CAN command handler thread not anymore alive: %s", cmd_thread)
        self._commands_queue.put(obj)

    def _check_tunnel_pellet_status_age(self):
        logger.verbose("running")
        self.pellet_status_timeout_engaged = False
        self.tunnel_status_timeout_engaged = False
        while not self._want_exit.wait(1):  # no need check more often
            p_now = get_perf_now()
            boards_timeout = self.default_board_status_timeout_delay  # re-read
            pellet_age = p_now - self._interface.pellet_status_perf_c
            tunnel_age = p_now - self._interface.tunnel_status_perf_c
            if any(age > boards_timeout / 2 for age in (pellet_age, tunnel_age)):
                logger.verbose("pellet_status_age=%.1f tunnel_status_age=%.1f", pellet_age, tunnel_age)
            self.pellet_status_timeout_engaged = pellet_age > boards_timeout
            self.tunnel_status_timeout_engaged = tunnel_age > boards_timeout
        logger.verbose("exiting")

    def _command_handler(self):
        try:
            self.__command_handler()
        except BaseException as err:
            logger.exception("command handler crashed: %s", err)
            raise

    def _boards_has_ack_timeout_engaged(self) -> bool:
        for board in self._boards_pending_ctx.values():
            if board.uuid_ack_timeout_engaged:
                return True
        return False

    def _handle_command_error(
        self, board: _BoardPendingContext, ctx, error,
        *, perf_c: Optional[float]=None, set_error_to_board: bool=True):
        board.clear()
        if set_error_to_board:
            board.active_error = error
        if perf_c is None:
            perf_c = get_perf_now()
        self._acknowledge_command(ctx, perf_c=perf_c, error=error)

    def _acknowledge_command(self, token, *, perf_c: Optional[float] = None, error: Optional[Any] = None,
                             skipped: bool = False):
        if isinstance(token, _AdmittedTareToken):
            self._conclude_admitted_tare(token, perf_c=perf_c, error=error)
            return
        super()._acknowledge_command(token, perf_c=perf_c, error=error, skipped=skipped)

    def _conclude_admitted_tare(self, token: _AdmittedTareToken, *, perf_c: Optional[float], error: Optional[Any]):
        gate = self._tare_gate
        result = self._command_token_2_command_result.pop(token, None)
        coalesced_contexts: List[Any] = []
        if token is gate.admitted:
            coalesced_contexts, gate.coalesced_contexts = gate.coalesced_contexts, []
            gate.admitted = None
            gate.last_tare_end_perf_c = get_perf_now()
            logger.verbose("%s ended (error=%s): answering %s merged request(s), cooldown %.1fs",
                           token, error, len(coalesced_contexts), self._tare_cooldown_duration())
        else:
            logger.warning("acknowledging %s, which is not the pending tare %s", token, gate.admitted)
        if token.ctx is not None:
            if result is not None:
                self._command_token_2_command_result[token.ctx] = result
            super()._acknowledge_command(token.ctx, perf_c=perf_c, error=error)
        for coalesced_ctx in coalesced_contexts:
            if coalesced_ctx is not None:
                super()._acknowledge_command(coalesced_ctx, perf_c=perf_c, error=error, skipped=True)

    def _perform_next_compound(self, board: _BoardPendingContext, ctx, steps: Optional[List[Dict]]) -> bool:
        if steps is None or len(steps) == 0:
            logger.warning("Got empty compound steps. board=%s kind=%s ctx=%s",
                           board.target, board.kind, board.ctx)
            self._acknowledge_command(ctx, error=f"command {board.kind}: empty compound steps")
            return False
        self._prev_command_timeout = self.default_command_ack_timeout_duration
        attempt_idx = 0
        while True:
            success = self._perform_next_compound_step(board, steps)
            if success:
                return True
            attempt_idx += 1
            if attempt_idx > self.default_command_write_failed_repeat_count:
                break
        self._handle_command_error(board, ctx, "too many failure trying _perform_next_compound_step")
        return False

    def __command_handler(self):
        leftover = self._tare_gate.admitted
        if leftover is not None:
            # only after a crashed handler thread: a normal exit acknowledges the admitted tare
            self._conclude_admitted_tare(
                leftover, perf_c=None, error="CAN command handler restarted before the tare finished")
        cur_commands = []
        input_q = self._commands_queue
        has_read_from_queue = False
        boards_pending_ctx = self._boards_pending_ctx

        def sort_available_commands(r):
            k, d, c, r_perf_c = r  # kind data ctx perf
            t = self._find_command_next_board_target(k, d)
            b: _BoardPendingContext = self._boards_pending_ctx[t]
            return (0 if b.is_available() else 1), r_perf_c

        def search_board_for_uuid(search_uuid) -> Optional[_BoardPendingContext]:
            logger.spam("searching uuid=%s", msg_uuid)
            for s_target, s_board_ctx in boards_pending_ctx.items():
                if s_board_ctx.uuid is not None and s_board_ctx.uuid == search_uuid:
                    return s_board_ctx
            return None

        p_before_loop = get_perf_now()
        while True:
            if has_read_from_queue:
                input_q.task_done()
                has_read_from_queue = False

            p_now = get_perf_now()
            if __debug__ and os.getenv("_AUTOTRAINER_SIMULATE_CAN_WRITER_THREAD_CRASH") == "1":
                if p_now > p_before_loop + int(os.getenv("_AUTOTRAINER_SIMULATE_CAN_WRITER_THREAD_CRASH_TIMEOUT", "180")):
                    1 / 0

            # always update watchdog_perf_c:
            self._commands_handler_watchdog_perf_c = get_perf_now()

            # don't loop too often, when nothing to do:
            if len(cur_commands) == 0 and all(board.is_available() for board in boards_pending_ctx.values()):
                timeout = 0.25
            else:
                timeout = 0.01  # there might be next-compound to execute, or wait for uuid-ack
            # what can anyway unblock, is receiving anything, including _uuid_ack, in this input_q:
            try:
                raw = input_q.get(timeout=timeout)
            except queue.Empty:
                raw = None, None, None
                p_now = None
            else:
                has_read_from_queue = True
                p_now = time.perf_counter()
            if raw is None:
                input_q.task_done()
                logger.verbose("received exit sentinel, exiting main loop ..")
                break
            kind, data, ctx = raw
            if kind == SystemCommandKind.UPDATE_SCALE_TARE:
                admitted = self._admit_tare_request(ctx)
                if admitted is None:
                    continue
                ctx = admitted
            if kind not in {_uuid_ack, _retry_full, _retry_compound, _next_compound, None}:
                # legit new command
                # if ctx is not None:
                self._command_token_2_command_result[ctx] = self.CommandResult()
            raw = kind, data, ctx, p_now
            found_board_with_uuid_ack = None
            if kind is _uuid_ack:
                msg_uuid, msg_err, msg_perf_c = data
                board_ctx = found_board_with_uuid_ack = search_board_for_uuid(msg_uuid)
                if board_ctx is not None:
                    assert found_board_with_uuid_ack is board_ctx
                    ctx = board_ctx.ctx
                    logger.debug("board=%s ctx=%s kind=%s can_error=%s uuid_ack_perf_c=%.3f",
                                 board_ctx.target, ctx, board_ctx.kind, msg_err, msg_perf_c)
                    if (msg_err == -11  # temporary: EAGAIN
                        and board_ctx.target == Target.PELLET_DEVICE
                        and board_ctx.last_command_is_move_stepper
                    ):
                        logger.verbose("Received EAGAIN (%s) on stepper move, consider ok", msg_err)
                        msg_err = 0
                    elif msg_err in (1, 2) and board_ctx.last_command_is_tare:
                        logger.verbose("Received %s on tare, consider ok", msg_err)
                        msg_err = 0
                    if msg_err == 0:
                        cur_commands.insert(0, (_uuid_ack, data, ctx, -math.inf))
                        board_ctx.repeated_command_count = 0
                    else:
                        cmd_res = self._command_token_2_command_result.get(ctx)
                        if cmd_res is not None:
                            cmd_res.add_nack(msg_err)
                        # command rejected by corresponding motor/element,
                        # eventual todo: depending on command and error: allow or disallow command retry
                        board_ctx.repeated_command_count += 1
                        if (
                            board_ctx.repeated_command_count >= self.default_max_failed_command_count
                        ):
                            err = (
                                f"Reached default_max_failed_command_count {board_ctx.repeated_command_count} "
                                f"on board {board_ctx.target!r}")
                            self._handle_command_error(board_ctx, ctx, err, perf_c=msg_perf_c)
                            self.command_nack_engaged = True
                            continue
                        prev_cmd = board_ctx.prev_command
                        logger.debug("prev_cmd=%s", prev_cmd)
                        if prev_cmd is not None:
                            board_ctx.ctx = None  # ensure cleared
                            cur_commands.insert(0, prev_cmd)  # can be either _retry_compound or _retry_full
                    # do not reset board_ctx.ctx here.
                    board_ctx.uuid = None
                    board_ctx.prev_command = None
                    # nb: don't use board_ctx.clear(), which also resets the command_repeated_count here
                    if board_ctx.skip_uuid_ack_perf_c:
                        board_ctx.skip_uuid_ack_perf_c = False
                    else:  # if board_ctx.ctx is not None and board_ctx.kind is not None:
                        board_ctx.uuid_ack_perf_c = msg_perf_c
                    if board_ctx.uuid_ack_timeout_engaged:
                        board_ctx.uuid_ack_timeout_engaged = False
                        if not self._boards_has_ack_timeout_engaged():
                            self.property_changed(
                                self.UUID_ACK_TIMEOUT_ENGAGED,
                                False,
                                True,
                            )
                if found_board_with_uuid_ack is None:
                    logger.debug("skipping unknown CAN uuid: %s", data)
                    continue
            else:
                if kind is not None:
                    target = self._find_command_next_board_target(kind, data)
                    board = boards_pending_ctx[target]
                    commands_for_board_waiting = any(
                        self._find_command_next_board_target(k, d) == target
                        for (k, d, _, _) in cur_commands
                    )
                    if not commands_for_board_waiting and board.is_available():
                        cur_commands.insert(0, raw)
                    else:
                        # target board not available, new command will have to wait
                        cur_commands.append(raw)
                        continue
            #
            p_now = get_perf_now()
            retrying_board = None
            if kind is not None:
                # ensure we don't try to retry a command when we got anything to do
                search_retry_boards = {}
            else:
                search_retry_boards = boards_pending_ctx
            for target, board_ctx in sorted(search_retry_boards.items(), key=lambda t: t[1].ack_perf_timeout):
                if board_ctx.uuid is None or p_now < board_ctx.ack_perf_timeout:
                    continue
                logger.warning(
                    "timeout waiting ack previous command: %s ; context=%s ; pending_uuid=%s",
                    board_ctx.kind,
                    board_ctx.ctx,
                    board_ctx.uuid,
                )
                if not board_ctx.uuid_ack_timeout_engaged:
                    # note: checking the "before" value doesn't really matter,
                    # given "property_changed" always relays the value to listeners.
                    before = self._boards_has_ack_timeout_engaged()
                    board_ctx.uuid_ack_timeout_engaged = True
                    self.property_changed(self.UUID_ACK_TIMEOUT_ENGAGED, True, before)
                board_ctx.repeated_command_count += 1
                if board_ctx.repeated_command_count >= self.default_command_ack_timeout_repeat_count:
                    error = f"Reached default_command_ack_timeout_repeat_count {board_ctx.repeated_command_count} on board {target}"
                    self._handle_command_error(board_ctx, board_ctx.ctx, error)
                    continue
                if board_ctx.prev_command_relative:
                    self._handle_command_error(
                        board_ctx,
                        board_ctx.ctx,
                        f"Command {board_ctx.prev_command} uuid ack timed out ; refusing retry given relative."
                    )
                    continue
                retrying_board = board_ctx
                cur_commands.insert(0, board_ctx.prev_command)
                board_ctx.prev_command = None
                board_ctx.uuid = None
                board_ctx.ctx = None  # it's also included in prev_command
                break  # only retry 1 board at a time
            # check for possible _next_compound to process:
            has_compound_left = any(
                board_ctx.compound_steps is not None and len(board_ctx.compound_steps) > 0
                for board_ctx in boards_pending_ctx.values()
            )
            if retrying_board is None and has_compound_left and kind is not _uuid_ack:
                for board_ctx in boards_pending_ctx.values():
                    if board_ctx.uuid is None and board_ctx.compound_steps is not None:
                        cur_commands.insert(0, (_next_compound, (board_ctx.kind, board_ctx.compound_steps), board_ctx.ctx, board_ctx.command_perf_c))
                        # don't forget detach (even if temporarily):
                        # or else below is_available() check will say no..
                        board_ctx.compound_steps = None
                        board_ctx.ctx = None
                        board_ctx.prev_command = None
                        break
            #
            if len(cur_commands) == 0:
                continue
            kind, data, ctx, perf_c = cur_commands[0]
            # check if need wait for another board:
            if kind is _uuid_ack:
                assert found_board_with_uuid_ack is not None
                steps = found_board_with_uuid_ack.compound_steps
                if steps:
                    target_board = boards_pending_ctx[self._find_steps_next_board_target(found_board_with_uuid_ack.kind, steps)]
                    if target_board is not found_board_with_uuid_ack and not target_board.is_available():
                        # target board has to finish some operation
                        cur_commands.pop(0)  # still pop it.
                        # but reinsert as _next_compound:
                        cur_commands.append((_next_compound, (found_board_with_uuid_ack.kind, steps), found_board_with_uuid_ack.ctx, perf_c))
                        found_board_with_uuid_ack.ctx = None
                        found_board_with_uuid_ack.kind = None
                        found_board_with_uuid_ack.compound_steps = None
                        continue
                else:
                    found_board_with_uuid_ack.compound_steps = None  # ensure None, always
                    target_board = found_board_with_uuid_ack
            elif kind is _retry_compound:
                target_board = retrying_board
                if target_board is None:
                    target_board = self._boards_pending_ctx[self._find_step_board(data[1])]
                assert isinstance(target_board, _BoardPendingContext)
                # Skip the is_available() check on purpose: the board still holds its remaining
                # compound_steps (they are only cleared once the sequence completes), so
                # is_available() would always be False here and the retry would never be consumed.
            else:
                # sort by availability and oldest first:
                # but only if not uuid_ack.
                cur_commands = sorted(cur_commands, key=sort_available_commands)
                kind, data, ctx, perf_c = cur_commands[0]
                target_board = boards_pending_ctx[self._find_command_next_board_target(kind, data)]
                if not target_board.is_available():
                    logger.spam("target %s not available yet", target_board.target)
                    continue
            # start processing of cur_commands[0]
            cur_commands.pop(0)  # (kind, data, ctx, perf_c) will be pushed back if command need to eventually retry
            #
            target_board.last_command_is_move_stepper = False
            target_board.last_command_is_tare = False
            #
            if target_board.active_error is not None:
                # if board had already error, refuse/error the new command,
                # with that same error:
                if kind != SystemCommandKind.BOARD_CLEAR_ERROR:  # but only if not clear-error command
                    logger.error("kind=%s: target board already error: %s", kind, target_board.target)
                    self._handle_command_error(target_board, ctx,
                                               f"Board {target_board.target} has an active error not cleared: {target_board.active_error}",
                                               set_error_to_board=False)
                    continue
            #
            # execute command
            logger.verbose("executing command kind: %s with ctx=%s ; target_board: ctx=%s",
                           kind, ctx, target_board.ctx)
            #
            self._prev_command_is_relative = False  # always before trying new command, it's used on ack timeout
            before_uuid = self._interface.uuid()  # to know if some command has used, or not, a new CAN uuid
            #
            if kind is _retry_compound:
                kind, step, steps = data
                step_tp = step["type"]
                step_val = step["value"]
                logger.verbose("retrying perform next compound with %s", {step_tp: step_val})
                steps.insert(0, step)
                data = kind, steps
                kind = _next_compound
            #
            # preset the possible default command (uuid) timeout:
            self._prev_command_timeout = self.default_command_ack_timeout_duration
            #
            if kind is _next_compound:
                kind, steps = data
                target_board.kind = kind
                target_board.compound_steps = steps
                target_board.command_perf_c = perf_c
                if not self._perform_next_compound(target_board, ctx, steps):
                    continue

            elif kind is _uuid_ack:
                assert found_board_with_uuid_ack is not None
                assert target_board is not None
                logger.debug("executing ack perform next compound, board_target=%s",
                             found_board_with_uuid_ack.target)
                # detach current steps:
                kind = found_board_with_uuid_ack.kind
                steps = found_board_with_uuid_ack.compound_steps
                found_board_with_uuid_ack.compound_steps = None
                if steps is not None and len(steps) > 0:
                    # and attach to target:
                    assert target_board.compound_steps is None
                    target_board.compound_steps = steps
                    target_board.ctx = found_board_with_uuid_ack.ctx
                    target_board.kind = found_board_with_uuid_ack.kind
                    target_board.command_perf_c = found_board_with_uuid_ack.command_perf_c
                    if found_board_with_uuid_ack is not target_board:
                        found_board_with_uuid_ack.ctx = None
                        found_board_with_uuid_ack.kind = None
                    if not self._perform_next_compound(target_board, target_board.ctx, steps):
                        continue
                else:
                    assert target_board is found_board_with_uuid_ack

            else:
                if kind is _retry_full:
                    kind, data = data
                handler = self._command_handlers.get(kind)
                if handler is None:  # actually not anymore necessary,
                    # since we check target_board
                    logger.warning("unhandled command queue message: %s", kind)
                    self._acknowledge_command(ctx, error=f"Unknown kind {kind}")
                    continue
                success = False
                for _ in range(self.default_command_write_failed_repeat_count):
                    logger.debug("executing cmd %s with ctx %s", kind, ctx)
                    if isinstance(data, SystemDataArgsKwargs):
                        success = handler(*data.args, **data.kwargs)
                    else:
                        success = handler(data)
                    if success:
                        break
                    logger.error("Failed sending %s to bus", kind)
                if not success:
                    self._handle_command_error(target_board, ctx,
                                         f"Failed writing too many consecutive times to the device/bus. kind={kind} ctx={ctx}")
                    continue
                target_board.kind = kind  # only used for debug/log
            # end possible handling cases
            #
            # get CAN uuid after, to distinguish both cases (with or without uuid used):
            after_uuid = self._interface.uuid()
            #
            if ctx is not None and target_board.ctx != ctx:
                logger.debug("attaching ctx %s to target_board %s", ctx, target_board.target)
                target_board.ctx = ctx
            #
            compound = self._compound_movement
            if compound is not None and len(compound) > 0:  # on start_sequence commands
                assert not target_board.compound_steps, f"{target_board.compound_steps=}"
                target_board.compound_steps = compound
            self._compound_movement = None  # always
            #
            target_board.prev_command_relative = self._prev_command_is_relative
            self._prev_command_is_relative = False
            #
            if after_uuid != before_uuid:
                assert target_board.target is not None, (kind, ctx,)
                assert target_board.uuid is None
                #
                t_perf_last_command_with_uuid = get_perf_now()
                # for now we have this rule:
                if after_uuid != before_uuid + 1 and (before_uuid != 255 or after_uuid != 1):
                    # but this can eventually happens if/when we retry several time the same (write-) command
                    logger.warning("Unexpected uuid change count: before=%s after=%s", before_uuid, after_uuid)
                #
                prev_command = self._prev_command
                self._prev_command = None
                if prev_command is None:  # given compound step do set it itself
                    t_prev_command = (_retry_full, (kind, data), ctx, perf_c)
                else:
                    assert prev_command[0] is _retry_compound
                    t_prev_command = (
                        prev_command[0],   # _retry_compound
                        prev_command[1],   # data
                        ctx,  # ensure it keeps the context/token as well
                        perf_c  # and the perf_c as well.
                    )
                    t_prev_command[1][0] = kind  # and the original kind
                target_board.uuid = after_uuid
                cmd_timeout = self._prev_command_timeout
                if cmd_timeout is None:
                    cmd_timeout = self.default_command_ack_timeout_duration
                target_board.ack_perf_timeout = t_perf_last_command_with_uuid + cmd_timeout
                # _prev_command_timeout is always preset to default before cmd execution,
                # and eventually replaced during cmd execution.
                target_board.prev_command = t_prev_command
            else:
                # no uuid generated
                compound_steps = target_board.compound_steps
                has_compound_left = compound_steps is not None and len(compound_steps) > 0
                if not has_compound_left:
                    target_board.compound_steps = None
                    logger.success("finished executing %s ; target_board=%s ctx=%s board=%s perf_c=%.3f",
                                   kind, target_board.target, ctx, target_board.ctx, target_board.uuid_ack_perf_c)
                    if ctx is not None:
                        self._acknowledge_command(ctx, perf_c=target_board.uuid_ack_perf_c, error=None)
                    target_board.clear()
        # end while True  # main loop
        # ensure all pending commands are NACKed:
        tokens_acked = set()
        nack_quit_err = "CAN device exiting"
        for board_ctx in self._boards_pending_ctx.values():
            tok = board_ctx.ctx
            if tok is not None and tok not in tokens_acked:
                self._acknowledge_command(tok, error=nack_quit_err)
                tokens_acked.add(tok)
        for cmd in cur_commands:
            k, d, tok, r_perf_c = cmd  # kind data ctx perf
            if tok is not None and tok not in tokens_acked:
                self._acknowledge_command(tok, error=nack_quit_err)
                tokens_acked.add(tok)

    def _handle_ack(self, msg: Acknowledge):
        cur_can_uuid = self._interface.uuid()
        perf_c = msg.perf_c
        logger.debug("Received ack: target=%s - uuid=%s ; cur_can_uuid=%s ; perf_c=%.3f ; err=%s",
                     msg.target, msg.uuid, cur_can_uuid, perf_c, msg.error)
        self._put_to_cmd_queue((_uuid_ack, (msg.uuid, msg.error, perf_c), None))

    def _handle_uptime(self, msg: Uptime):
        self.uptime_refreshed(msg.target, msg.msecs, is_boot=msg.is_boot)

    @property
    def api(self):
        """
        Get the current device API instance.

        Returns:
            The current DeviceApi instance
        """
        return self._api

    @api.setter
    def api(self, value: DeviceApi):
        """
        Set the device API instance.

        Args:
            value: The DeviceApi instance to use
        """
        self._api = value

    @property
    def connected(self) -> bool:
        iface = self._interface
        thread = self._commands_handler_thread
        return iface is not None and iface.is_open and thread is not None and thread.is_alive()

    def connect(self):
        # only start the command handler thread on connect,
        # which means we have already obtained the addr of desired devices.
        self._prev_command_timeout = self.default_command_ack_timeout_duration

        if self._commands_handler_thread is not None:
            logger.verbose("CAN command Handler thread already alive")
            self.disconnect()

        self._want_exit.clear()
        self._clear_caches()
        self._init_default_move_configs()

        logger.info("Starting CanCommandHandler thread handler")
        self.command_nack_engaged = False  # reset
        self._commands_handler_watchdog_perf_c = get_perf_now()
        thread = threading.Thread(target=self._command_handler, name="CanCommandHandler", daemon=True)
        thread.start()
        self._commands_handler_thread = thread  # only assign after start
        thread = self._tunnel_pellet_status_check_thread
        if thread is not None and thread.is_alive():
            logger.debug("TunnelPelletStatus check thread already alive")
        else:
            thread = threading.Thread(target=self._check_tunnel_pellet_status_age, name="CheckTunnelPelletStatus", daemon=True)
            thread.start()
            self._tunnel_pellet_status_check_thread = thread

    def disconnect(self):
        self._want_exit.set()
        thread = self._tunnel_pellet_status_check_thread
        if thread is not None:
            thread.join(3)
            if thread.is_alive():  # very unlikely
                logger.warning("PelletTunnel check thread still alive but continuing")
            self._tunnel_pellet_status_check_thread = None
        #
        cmd_thread, cmd_queue = self._commands_handler_thread, self._commands_queue
        if cmd_thread is not None:
            if cmd_thread.is_alive():
                logger.verbose("requesting commands handler thread to exit")
                cmd_queue.put(None)
            if cmd_thread == threading.current_thread():
                logger.warning("disconnect from commands handler thread")
            else:
                logger.debug("joining commands handler thread")
                cmd_thread.join(3)
                if cmd_thread.is_alive():
                    # should be very unlikely too
                    logger.warning("CanCommand handler thread still alive: %s", cmd_thread)
                else:
                    self._commands_handler_thread = None
                    # NB: only set to None when joined,
                    # allows it to be eventually joined after many disconnect.
            # cmd_queue.join()  # not totally necessary here

    def _start_sequence(self, movements: MotorSteps) -> bool:
        """
        Start a sequence of activities.

        Args:
            movements: The motor/device steps to execute
        """
        move_steps = copy.deepcopy(movements.steps)
        logger.notice("Starting sequence %s (%s steps): %s", movements.name, len(move_steps), move_steps)
        assert self._compound_movement is None or len(self._compound_movement) == 0
        self._compound_movement = move_steps  # link
        tgt = self._find_steps_next_board_target("sequence", move_steps)
        board = self._boards_pending_ctx[tgt]
        success = self._perform_next_compound_step(board, move_steps)
        if not success:
            self._compound_movement = None  # unlink
        return success

    def _find_step_board(self, step) -> Union[Literal["unhandled"], Optional[Target]]:
        tp = step["type"]
        val = step["value"]
        if tp in {'x', 'x_rel', 'send_x_rel'}:
            motor = Motor.PELLET_X_MOTOR
        elif tp in {'y',  'y_rel',  'send_y_rel'}:
            motor = Motor.PELLET_Y_MOTOR
        elif tp in {'z',  'z_rel',  'send_z_rel'}:
            motor = Motor.PELLET_Z_MOTOR
        elif tp == 'load_arm':
            motor = Motor.PELLET_LOAD_SERVO
        elif tp == 'barrier_arm':
            motor = Motor.PELLET_COVER_SERVO
        elif tp == 'gate':
            motor = Motor.TUNNEL_GATE_SERVO
        elif tp == 'magnet':
            motor = Motor.TUNNEL_MAGNET_SERVO
        elif tp == '_servo_move':
            motor = val[0]
        elif tp in {'_servo_max_pos', '_servo_min_pos'}:
            motor = val
        elif tp == 'delay':
            motor = Motor.DELAY
        elif tp == 'tone':
            motor = Motor.TONE
        elif tp in {'servo_attach', 'servo_detach'}:
            motor = val
        elif tp == 'home':
            motor = val
        elif tp == '_internal_func':
            motor = step['_internal_func_motor']
        elif tp == 'predefined':
            predef = val
            if predef in {'send', 'cover', 'release', 'retrieve', 'home', 'scoop'}:
                # single one where we don't use motor = ..
                # but they are all on PELLET board.
                return Target.PELLET_DEVICE
            elif predef == "noop":
                return None
            return "unhandled"
        else:
            return "unhandled"
        return target_of_motor(motor)

    def _find_steps_next_board_target(self, kind, steps) -> Optional[Target]:
        if len(steps) == 0:
            logger.warning("find_steps_next_board: got empty steps ; kind=%s", kind)
            return None
        for step in steps:
            tgt = self._find_step_board(step)
            if tgt != "unhandled":
                return tgt
        raise ValueError(f"Found no target board for kind={kind} steps: {steps}")

    def _find_command_next_board_target(self, kind, data) -> Optional[Target]:
        # NB: following is kind of fragile:
        # would need update if at least some of the devices change of board(target)
        if kind is _next_compound:
            kind, steps = data
            return self._find_steps_next_board_target(kind, steps)
        elif kind is _retry_compound:
            kind, step, steps = data
            return self._find_steps_next_board_target(kind, [step] + steps)
        elif kind is _retry_full:
            kind, data = data
            return self._find_command_next_board_target(kind, data)
        elif kind == SystemCommandKind.UPDATE_SCALE_TARE:
            return Target.MAGNET_DEVICE
        elif kind in {
            SystemCommandKind.SET_DIGITAL_OUTPUT,
            SystemCommandKind.SET_ANALOG_OUTPUT,
            SystemCommandKind.SET_RGB_LED,
            SystemCommandKind.MOVE_X,
            SystemCommandKind.MOVE_Y,
            SystemCommandKind.MOVE_Z,
            SystemCommandKind.SET_X,
            SystemCommandKind.SET_Y,
            SystemCommandKind.SET_Z,
            SystemCommandKind.COVER_PELLET,
            SystemCommandKind.RELEASE_PELLET,
            SystemCommandKind.LOAD_PELLET,
            SystemCommandKind.SEND_PELLET,
            SystemCommandKind.SEND_HOME,
            SystemCommandKind.MOVE_COVER_SERVO,
            SystemCommandKind.MOVE_LOAD_SERVO,
            SystemCommandKind.SEND_TO_LIMITS,
            SystemCommandKind.SEND_RETRACT,
            SystemCommandKind.SEND_FIXED_XYZ,
        }:
            return Target.PELLET_DEVICE
        elif kind == SystemCommandKind.MOVE_MAGNET_SERVO:
            motor = Motor.TUNNEL_MAGNET_SERVO
        elif kind in {
            SystemCommandKind.TUNNEL_FAN_ON,
            SystemCommandKind.TUNNEL_FAN_OFF,
        }:
            motor = Motor.TUNNEL_FAN_SERVO
        elif kind in {
            SystemCommandKind.MOVE_GATE_SERVO,
            SystemCommandKind.OPEN_TUNNEL_GATE,
            SystemCommandKind.CLOSE_TUNNEL_GATE,
        }:
            motor = Motor.TUNNEL_GATE_SERVO
        elif kind == SystemCommandKind.DELAY:
            motor = Motor.DELAY
        elif kind == SystemCommandKind.PLAY_TONE:
            motor = Motor.TONE
        elif kind == SystemCommandKind.WRITE_MOTOR_CONFIGURATION:
            motor = data[0]
        elif kind == SystemCommandKind.READ_MOTOR_CONFIGURATION:
            motor = data
        elif kind == SystemCommandKind.SERVO_ATTACH:
            motor = data
        elif kind == SystemCommandKind.SERVO_DETACH:
            motor = data
        elif kind in {SystemCommandKind.BOARD_REBOOT, SystemCommandKind.BOARD_CLEAR_ERROR}:
            return data
        elif kind == SystemCommandKind.REQUEST_VERSION:
            # it's both boards, but doesn't use uuid, so does not matter, safe to give any:
            return None
        elif kind in {SystemCommandKind.STREAM_START, SystemCommandKind.STREAM_STOP}:
            # is no CAN operation
            return None
        elif kind in {
            SystemCommandKind.SET_STEPS_PROCEDURE,
            SystemCommandKind.SET_LOAD_PELLET_PROCEDURE,
            SystemCommandKind.SET_SEND_PELLET_PROCEDURE,
            SystemCommandKind.SET_COVER_PELLET_PROCEDURE,
            SystemCommandKind.SET_RELEASE_PELLET_PROCEDURE,
            SystemCommandKind.SET_MOVE_RETRACT_PROCEDURE,
        }:
            # is no CAN operation
            return None
        elif kind in {
            SystemCommandKind.SET_MOTOR_DRIFT, SystemCommandKind.SET_AUTO_CORRECT_DRIFT
        }:
            # no CAN operation, also currently unused.
            return None
        else:
            raise ValueError(f"Invalid kind for _find_command_next_board: {kind}")
        return target_of_motor(motor)

    def _handle_write_motor_configuration(self, data: Tuple[Motor, Union[StepperConfig, ServoConfig]]):
        """
        Handle writing motor configuration.

        Args:
            data: A tuple containing motor and config
        """
        # assert isinstance(data, Tuple)
        motor = data[0]
        config = data[1]
        # assert isinstance(motor, Motor)
        # assert isinstance(config, (ServoConfig, StepperConfig))
        success = self._interface.set_motor_configuration(motor, config)
        if success:
            logger.debug("setting internal motor %s cfg to %s", motor, config)
            self._motor_configs[motor] = copy.deepcopy(config)
        return success

    def notify_message(self, kind: int, data: Any, context: Optional[Any] = None):
        """
        This method is called when a command to a target is requested. This method
        translates the application command to the appropriate call to the CanInterface
        instance.
        
        Args:
            kind: The kind of system command
            data: The data associated with the command
            context: The context object for this command
        """
        self._put_to_cmd_queue((kind, data, context))

    def notify_data(self, data: Any) -> None:
        """
        This method is called when data from the target is received. The data is
        forwarded to a DeviceAPI class.

        Args:
            data: The data received from the device
        """
        if self._api is None:
            return

        for message in data:
            # Get handler for the message type
            handler = self._data_handlers.get(type(message))
            if handler is not None:
                handler(message)
            else:
                logger.warning("Unhandled data type: %s", type(message))

    def _handle_load_cell_reading(self, message: LoadCellReading):
        """
        Handle a load cell reading message.

        Args:
            message: The LoadCellReading message
        """
        measurement = HeadFixMeasurement(
            when=message.timestamp_ns / 1e9,
            timestamp=message.index,
            weight=message.load,
            switch=self._current_digital,
            pressure=self._current_pressure,
            temperature=self._current_temperature,
            humidity=self._current_humidity,
        )

        measures = self._measurements
        measures.append(measurement)
        if len(measures) >= self._measurement_buffer_count:
            self._api.send_message(SystemStatusMessageKind.MEASUREMENTS, measures)
            self._measurements = []

    def _report_stepper_status(self, message: StepperStatus):
        """
        Report stepper status to the API.

        Args:
            message: StepperStatus
        """
        motor_idx = self._motor_to_coordinate_idx.get(message.motor, None)
        if motor_idx is not None:
            prev_limit_switch = self._last_limit_switch[message.motor]
            last_pos = list(self._last_pellet_pos)
            last_send_pos = list(self._last_send_pos)
            if message.is_at_limit != prev_limit_switch:
                logger.notice("%s: limit_switch: %s -> %s ; pos=%.02f (last=%.02f) send_pos=%.02f",
                              message.motor, prev_limit_switch, message.is_at_limit,
                              message.position, last_pos[motor_idx], message.send_position)
                self._last_limit_switch[message.motor] = message.is_at_limit
            last_pos[motor_idx] = message.position
            last_send_pos[motor_idx] = message.send_position
            self._last_pellet_pos = Offset3DTuple(last_pos)
            self._last_send_pos = Offset3DTuple(last_send_pos)
        kind = CanDevice._motor_to_status_kind.get(message.motor, None)
        api = self._api
        if api is not None and kind is not None:
            prev_data, prev_perf_c = self._previous_stepper_status_pos_perf_c.get(kind, (None, -math.inf))
            perf_now = get_perf_now()
            data = (message.position, message.send_position, message.is_at_limit, message.position_error)
            if data != prev_data or perf_now - prev_perf_c > self.same_data_refresh_delay:
                self._previous_stepper_status_pos_perf_c[kind] = (data, perf_now)
                api.send_message(kind, message)

    def _report_servo_status(self, message: ServoStatus):
        """
        Report servo status to the API.

        Args:
            motor: The motor that has reported its status
            position: The current position of the motor
        """
        motor = message.motor
        position = message.position
        kind = CanDevice._motor_to_status_kind.get(motor, None)
        if kind is None:
            return
        api = self._api
        # if self._api is not None and kind is not None:
        prev_data, prev_perf_c = self._previous_servo_status_pos_perf_c.get(kind, (None, -math.inf))
        perf_now = get_perf_now()
        if prev_data != position or perf_now - prev_perf_c > self.same_data_refresh_delay:
            self._previous_servo_status_pos_perf_c[kind] = (position, perf_now)
            api.send_message(kind, position)
        if motor == Motor.TUNNEL_GATE_SERVO:
            gate_cfg = self._motor_configs[motor]
            assert isinstance(gate_cfg, ServoConfig)
            new_open = math.isclose(position, gate_cfg.minimum_position, abs_tol=0.5)
            prev_open, prev_perf_c = self._prev_tunnel_gate_open_perf_c
            if new_open != prev_open or perf_now - prev_perf_c > self.same_data_refresh_delay:
                self._prev_tunnel_gate_open_perf_c = (new_open, perf_now)
                api.send_message(SystemStatusMessageKind.TUNNEL_GATE_OPEN_STATUS, new_open)

    #

    def _make_servo_steps(self, motor: Motor) -> Tuple[Dict, List[Dict]]:
        cfg = self._motor_configs[motor]
        assert isinstance(cfg, ServoConfig)
        want_detach = cfg.detach
        step = {}
        if cfg.uuid_ack_timeout is not None:
            step['uuid_ack_timeout'] = cfg.uuid_ack_timeout
        if want_detach:
            return step, [mk_step('servo_attach', motor), step, mk_step('servo_detach', motor)]
        return step, [step]

    def _make_servo_move_steps(self, motor, position):
        step, steps = self._make_servo_steps(motor)
        step.update(mk_step('_servo_move', (motor, position)))
        return steps

    def _make_servo_iface_func_steps(self, motor, func):
        step, steps = self._make_servo_steps(motor)
        step.update(mk_step('_internal_func', func))
        step['_internal_func_motor'] = motor
        return step, steps

    def _handle_servo_move_compound(self, compound_movements, motor, position):
        steps = self._make_servo_move_steps(motor, position)
        # replace current compound move by this new list of steps:
        # the [0] = : replace whatever previous step leaded to this _handle_servo_move_compound,
        # by one doing nothing now:
        compound_movements[0] = mk_step('_internal_func', _no_op)
        compound_movements[0]['_internal_func_motor'] = motor
        compound_movements[1:1] = steps
        logger.verbose("injected steps: new=%s", compound_movements)
        return True

    def _handle_servo_iface_cmd_compound(self, compound_movements, motor, iface_func):
        step, steps = self._make_servo_iface_func_steps(motor, iface_func)
        # replace current compound move by this new list of steps:
        # the [0] = : replace whatever previous step leaded to this _handle_servo_iface_cmd_compound,
        # by one doing nothing now:
        compound_movements[0] = mk_step("_internal_func", _no_op)
        compound_movements[0]["_internal_func_motor"] = motor
        compound_movements[1:1] = steps
        return True

    def _perform_send_rel_move(self, step: Dict[str, Any]):
        tp = step["type"]
        rel_val = step["value"]
        if tp == 'send_x_rel':
            motor = Motor.PELLET_X_MOTOR
            meth = self._interface.move_motor_x
            m_idx = 0
        elif tp == 'send_y_rel':
            motor = Motor.PELLET_Y_MOTOR
            meth = self._interface.move_motor_y
            m_idx = 1
        else:
            assert tp == 'send_z_rel'
            motor = Motor.PELLET_Z_MOTOR
            meth = self._interface.move_motor_z
            m_idx = 2
        # calculate position:
        new_pos = self._last_send_pos[m_idx] + rel_val
        if not math.isfinite(new_pos):
            logger.warning(
                "skipping %s given last known send_position not finite (%s)",
                step, self._last_send_pos,
            )
            # or should we move to 0 instead ?
            return motor, True
        return motor, self._apply_set_or_move(meth, None, new_pos)

    def _perform_next_compound_step(self, board: _BoardPendingContext, compound_movements: List[Dict[str, Any]]) -> bool:
        """
        Issue the next step in a multi-step motor sequence.
        """
        step = compound_movements[0]
        step_type = step.get("type")
        step_val = step.get("value")
        step_clean = {step_type: step_val}
        logger.debug("executing next compound step: %s (remains after=%s)",
                     step_clean, len(compound_movements) - 1,  # don't include current one
                     )

        assert isinstance(step, dict)
        save_as_fixed: bool = step.get("save_as_fixed", False)

        motor = None  # noqa, in case of.
        before_uuid = self._interface.uuid()
        before_prev_cmd_timeout = self._prev_command_timeout
        self._prev_command_timeout = None  # temporary,
            # used to know if some command/step has overwritten it.

        if step_type == 'x':
            motor = Motor.PELLET_X_MOTOR
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._interface.move_motor_x(location, save_as_fixed=save_as_fixed)
            board.last_command_is_move_stepper = not save_as_fixed

        elif step_type == 'y':
            motor = Motor.PELLET_Y_MOTOR
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._interface.move_motor_y(location, save_as_fixed=save_as_fixed)
            board.last_command_is_move_stepper = not save_as_fixed

        elif step_type == 'z':
            motor = Motor.PELLET_Z_MOTOR
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._interface.move_motor_z(location, save_as_fixed=save_as_fixed)
            board.last_command_is_move_stepper = not save_as_fixed

        elif step_type == '_servo_move':  # should be internal only
            motor, position = step_val  # noqa
            success = self._interface.move_servo_motor(motor, position)

        elif step_type == 'load_arm':
            motor = Motor.PELLET_LOAD_SERVO
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._handle_servo_move_compound(compound_movements, motor, location)

        elif step_type == 'barrier_arm':
            motor = Motor.PELLET_COVER_SERVO
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._handle_servo_move_compound(compound_movements, motor, location)

        elif step_type == 'magnet':
            motor = Motor.TUNNEL_MAGNET_SERVO
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._handle_servo_move_compound(compound_movements, motor, location)

        elif step_type == 'gate':
            motor = Motor.TUNNEL_GATE_SERVO
            location = step_val
            location: Union[float, Tuple[float, float]]
            success = self._handle_servo_move_compound(compound_movements, motor, location)

        # _servo_max_pos / _servo_max_pos are internal and should not be used from outside.
        elif step_type == '_servo_max_pos':
            motor: Motor = step_val  # noqa
            cfg = self._motor_configs[motor]
            assert isinstance(cfg, ServoConfig)
            success = self._interface.move_servo_motor(motor, cfg.maximum_position)

        elif step_type == '_servo_min_pos':
            motor: Motor = step_val  # noqa
            cfg = self._motor_configs[motor]
            assert isinstance(cfg, ServoConfig)
            success = self._interface.move_servo_motor(motor, cfg.minimum_position)

        elif step_type == 'delay':
            motor = Motor.DELAY
            step_val: float
            success = self._handle_delay(step_val)

        elif step_type == 'tone':
            motor = Motor.TONE
            freq, duration = step_val  # noqa
            success = self._handle_play_tone(freq, duration)
            if success:
                board.skip_uuid_ack_perf_c = True
                # NB: this is to not include the tone duration in the release pellet compound move

        elif step_type == 'predefined':

            predefined = step_val

            if predefined == 'send':
                motor = Motor.PELLET_X_MOTOR  # could choose Y or Z
                success = self._interface.fixed_position()
                board.last_command_is_move_stepper = True

            elif predefined == 'cover':
                motor = Motor.PELLET_COVER_SERVO
                success = self._handle_servo_iface_cmd_compound(compound_movements, motor, self._interface.cover_pellet)

            elif predefined == 'release':
                motor = Motor.PELLET_COVER_SERVO
                success = self._handle_servo_iface_cmd_compound(compound_movements, motor, self._interface.release_pellet)

            elif predefined == 'retrieve':
                motor = Motor.PELLET_LOAD_SERVO
                success = self._handle_servo_iface_cmd_compound(compound_movements, motor, self._interface.retrieve_pellet)

            elif predefined == 'scoop':  # NB: unused
                motor = Motor.PELLET_LOAD_SERVO
                success = self._handle_servo_iface_cmd_compound(compound_movements, motor, self._interface.scoop_pellet)

            elif predefined == 'home':
                # replace by home steps (not predefined->home), 1 for each XYZ :
                motor = Motor.PELLET_Y_MOTOR
                step = mk_step('home', motor)  # for possible retry on ack timeout
                compound_movements[0] = step
                # inject at index 1 the steps:
                compound_movements[1:1] = [
                    mk_step('home', m)
                    for m in [Motor.PELLET_Z_MOTOR, Motor.PELLET_X_MOTOR]
                ]
                logger.debug("initiated home steps: %s", compound_movements)
                success = self._interface.stepper_home(motor)
                board.last_command_is_move_stepper = True
            elif predefined == "noop":
                motor = Motor.NONE
                logger.info("executed noop for kind=%s", board.kind)
                success = True

            else:
                raise RuntimeError(f"Received unhandled 'predefined' value: {predefined}")

        elif step_type == 'servo_attach':
            motor: Motor = step_val  # noqa
            success = self._interface.servo_attach(motor)

        elif step_type == 'servo_detach':
            motor: Motor = step_val  # noqa
            success = self._interface.servo_detach(motor)

        elif step_type == 'home':
            # NB: to not mix with predefined->home, which is 3 times this home but each with separate stepper.
            motor: Motor = step_val  # noqa
            success = self._interface.stepper_home(motor)
            board.last_command_is_move_stepper = True

        elif step_type == '_internal_func':
            func = step_val
            motor: Motor = step['_internal_func_motor']  # noqa
            success = func()  # noqa

        elif step_type in {'send_x_rel', 'send_y_rel', 'send_z_rel'}:
            motor, success = self._perform_send_rel_move(step)

        # actually now unused:
        elif step_type == 'x_rel':
            motor = Motor.PELLET_X_MOTOR
            step_val: Union[float, Tuple[float, float]]
            success = self._apply_set_or_move(self._interface.move_motor_x, motor, step_val, relative=True)

        elif step_type == 'y_rel':
            motor = Motor.PELLET_Y_MOTOR
            step_val: Union[float, Tuple[float, float]]
            success = self._apply_set_or_move(self._interface.move_motor_y, motor, step_val, relative=True)

        elif step_type == 'z_rel':
            motor = Motor.PELLET_Z_MOTOR
            step_val: Union[float, Tuple[float, float]]
            success = self._apply_set_or_move(self._interface.move_motor_z, motor, step_val, relative=True)

        else:
            raise RuntimeError(f"Received unknown/unhandled compound step: {step}")

        assert motor is not None, "all possible compound steps relate to a specific Motor"

        if success:
            if step_type in {'x_rel', 'y_rel', 'z_rel'}:
                self._prev_command_is_relative = True

            after_uuid = self._interface.uuid()
            compound_movements.pop(0)  # remove the one that was just executed successfully
            logger.debug("executed %s write command ; uuid: before=%s after=%s",
                         step_clean, before_uuid, after_uuid)
            if after_uuid != before_uuid:
                # in case need for retry for ack timeout:
                self._prev_command = (_retry_compound, [None, step, compound_movements], None, None)
                # prefer eventual step.uuid_ack_timeout over motor_config.uuid_ack_timeout,
                # but only if prev_command_timeout wasn't overwritten during step execution
                if self._prev_command_timeout is None:
                    self._prev_command_timeout = before_prev_cmd_timeout  # restore before always
                    source = None
                    cmd_ack_timeout = step.get('uuid_ack_timeout')
                    if cmd_ack_timeout is None:
                        if motor is not None:
                            motor_cfg = self._motor_configs.get(motor)
                            if motor_cfg is not None:
                                cmd_ack_timeout = motor_cfg.uuid_ack_timeout
                                source = "motor config"
                    else:
                        source = "step"
                    if cmd_ack_timeout is not None:
                        logger.debug("using %s uuid_ack_timeout %s", source, cmd_ack_timeout)
                        self._prev_command_timeout = cmd_ack_timeout
        else:
            logger.error("%s write command failed", step_clean)

        return success


def mk_step(tp, val):
    return dict(type=tp, value=val)


def default_load_pellet() -> MotorSteps:
    """
    Create the default motor step sequence for loading a pellet.

    Returns:
        A MotorSteps object containing the load pellet sequence
    """
    return MotorSteps("load_pellet",
                      [
                          mk_step('x', 0.0),
                          mk_step('predefined', 'retrieve'),
                          mk_step('delay', 1.0),  # in sec
                          mk_step('z', 5.0),
                          mk_step('predefined', 'scoop'),
                          mk_step('delay', 1.0),
                          mk_step('z', 0.0),  # in mm
                          mk_step('delay', 1.0),                      ]
                      )


def default_send_pellet() -> MotorSteps:
    """
    Create the default motor step sequence for sending a pellet.

    Returns:
        A MotorSteps object containing the send pellet sequence
    """
    return MotorSteps("send_pellet",
                      [
                          mk_step('predefined', 'send'),
                      ]
                      )


def default_cover_pellet() -> MotorSteps:
    """
    Create the default motor step sequence for covering a pellet.

    Returns:
        A MotorSteps object containing the cover pellet sequence
    """
    return MotorSteps("cover_pellet",
                      [
                          mk_step('predefined', 'cover'),
                      ]
                      )


def default_release_pellet() -> MotorSteps:
    """
    Create the default motor step sequence for releasing a pellet.

    Returns:
        A MotorSteps object containing the release pellet sequence
    """
    return MotorSteps("release_pellet",
                      [
                          mk_step('predefined', 'release'),
                      ]
                      )


def default_open_gate() -> MotorSteps:
    """
    Create the default motor step sequence for open gate.

    Returns:
        A MotorSteps object containing the open gate sequence
    """
    return MotorSteps("open_gate", [mk_step('_servo_min_pos', Motor.TUNNEL_GATE_SERVO)])


def default_close_gate() -> MotorSteps:
    """
    Create the default motor step sequence for close gate.

    Returns:
        A MotorSteps object containing the close gate sequence
    """
    return MotorSteps("close_gate", [mk_step('_servo_max_pos', Motor.TUNNEL_GATE_SERVO)])


def default_move_retract() -> MotorSteps:
    """
    Create the default motor step sequence for move retract.

    Returns:
        A MotorSteps object containing the move retract sequence
    """
    return MotorSteps("move_retract", [
        # NB: need to have each one, even if 0 relative,
        # to make the corresponding axis move to the desired send axis position.
            mk_step("send_z_rel", 0),  # move up/down first
            mk_step("send_x_rel", 0),  # then left/right
            mk_step("send_y_rel", -15),  # then forward/backward
        ],
    )
