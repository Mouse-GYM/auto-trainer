import math
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Optional, List
from uuid import UUID

from transitions import Machine

from autotrainer.api.event import BatchAnalysisStartedContext, BatchAnalysisEndedContext, SessionStartedContext, \
    SessionEndedContext, SessionTrialContext, IntertrialResponseContext, IntensityContext, IsEnabledContext, \
    PelletDriftResetContext, ReleaseToneContext, Vector3Context

from autotrainer.api import ApiEventKind, build_event

from autotrainer.core import (ProjectInfo, SensorAnalysis, LoadCellMonitor, Offset3DTuple,
                              HeadbarPressureMonitor, transitions_allow_functions, SystemMessageHandler, get_perf_now)
from autotrainer.core.logging import get_verbose_logger
from autotrainer.core.message.message_handler import CommandResult
from autotrainer.core.interfaces import (CaptureAnalysisResult, RecordingEndingReason)
from autotrainer.core.pose_elements import SceneElement, AllHandsParts
from autotrainer.core.multiproc import make_daemon_timer, no_op_timer
from autotrainer.core.video_detection import PresenceDetectionAttrs
from autotrainer.core.analysis.detector import BaseDetector
from autotrainer.core.diamond_triangle_config import DiamondTriangleOffsetConfig
from autotrainer.core.configuration.behavior_configuration import (
    HeadClampReleaseMode,
)

from autotrainer.inference import PoseResponse, InferenceStatus, InferenceCommandMessageKind
from autotrainer.inference.analysis import IntertrialResponse

from .behavior_algorithm import BehaviorAlgorithm, BehaviorAlgoProps, BehaviorAlgoStatus
from .inference_protocol import InferenceProtocol
from .intertrial import IntertrialMachine, IntertrialState
from .pellet import PelletState
from .pellet.pellet_machine import PelletMachine
from .pellet_device_protocol import PelletDeviceProtocol
from .pellet_shift import ShiftXYZHandler
from .state_machine import StateMachine
from .system_machine_state import SystemState
from .tunnel_device_protocol import TunnelDeviceProtocol

logger = get_verbose_logger(__name__)

# NB: this is to ensure we can patch the exact desired one (and only that one) from tests:
_clean_raw_data_timer = make_daemon_timer
_auto_clamp_release_timer = make_daemon_timer
_consider_start_trial_timer = make_daemon_timer
_consider_end_trial_timer = make_daemon_timer
_consider_auto_end_trial_timer = make_daemon_timer
_check_missing_timer = make_daemon_timer
_consider_disengage_autoclamp_timer = make_daemon_timer
_consider_close_gate_timer = make_daemon_timer

#


class SystemMachine(StateMachine):

    # _events_class

    states = list(SystemState)

    def __init__(self,
                 *,
                 msg_handler: SystemMessageHandler,
                 analysis: SensorAnalysis,
                 tunnel_device: TunnelDeviceProtocol,
                 pellet_device: PelletDeviceProtocol,
                 inference: InferenceProtocol,
                 algorithm: Optional[BehaviorAlgorithm] = None,
                 topcam_presence: Optional[PresenceDetectionAttrs] = None,
                 ):

        initial_state = SystemState.cage
        super().__init__(initial_state=initial_state)

        self.machine = Machine(
            model=[self],
            states=self.states,
            transitions=self.transitions,
            auto_transitions=False,
            initial=initial_state,
            model_override=True,
        )

        self._project_info: ProjectInfo = ProjectInfo.get_null_project()
        #
        # during same tunnel session:
        self._tot_trials_recorded = 0
        self._tot_trials_analysed = 0
        self._tot_trials_failed_analysed = 0
        #
        self._next_shift_xyz_to_apply: Optional[Offset3DTuple] = None
        self._batch_current_id: Optional[str] = None  # NB: is set to batch-id at enter-tunnel
        self._batch_project_trials_start_list: List[ProjectInfo] = []
        self._batch_project_trials_list: List[ProjectInfo] = []
        self._batch_processing_in_progress: bool = False
        self._batch_project_trials_finished: int = 0
        self._batch_current_trial_index: int = 0  # 0 -> #trials-in-batch - 1
        self._batch_failed_count: int = 0
        self._batch_trials_total_duration: float = 0
        #
        self._timer_consider_start_trial_capture = no_op_timer
        self._timer_consider_end_trial_capture = no_op_timer  # this is used when pellet-load command is executed
        self._timer_consider_auto_end_trial_capture = no_op_timer  # this is used from start of trial, for trial timeout basically
        self._timer_consider_close_gate = no_op_timer
        self._gate_closed_for_intertrial = False

        # TODO: should be moved to config somewhere:
        self._delay_timer_consider_end_trial: float = 1
        # delay to wait, when/once a pellet load is executed (on start),
        # and that a trial is active, to trigger an eventual end_trial().
        # If 0 (or lower) : immediately consider end trial on start of pellet-load.

        # todo: should probably make/use a state "Machine" for AutoClamp itself
        self._auto_clamp_in_progress = False
        self._auto_clamp_disengage_in_progress = False
        self._timer_auto_clamp_evaluate = no_op_timer
        self._timer_auto_clamp_disengage = no_op_timer
        self._disengage_auto_clamp_load_count = 0
        self._last_disengage_autoclamp_perf_c = -math.inf

        self._is_handling_diamond_triangle = False

        self._trial_started_perf_c = -math.inf

        self._pellet_device = pellet_device
        self._tunnel_device = tunnel_device
        self._msg_handler = msg_handler
        # Request order. The device answers tare requests in the order it takes them in, so when a token's ACK
        # arrives, every token recorded before it has already been answered.
        self._auto_tare_tokens: List[UUID] = []
        if msg_handler is not None:
            msg_handler.ack_received += self._on_device_ack_received

        algo = self._algorithm = BehaviorAlgorithm(
            project_info=self._project_info,
            topcam_presence=topcam_presence,
        ) if algorithm is None else algorithm
        del algorithm  # using algo

        algo.trial_starting += self._on_trial_capture_started
        algo.trial_capture_ending += self._on_trial_capture_ended
        algo.trial_ending += self._on_trial_ending
        algo.property_changed += self._on_algorithm_property_changed
        algo.relay_transitions(self, wait=False)  # NB: must be done AFTER creation of previous `self.machine` instance

        shift_xyz_handler = self._shift_xyz_handler = ShiftXYZHandler(algo=algo)
        # NB: could use the shift_xyz_handler.property_changed callback handler with LAST_PROCESSED_SHIFT_XYZ name too:
        shift_xyz_handler.set_processed_handler(self._handle_processed_shift_xyz)
        #

        def sync_algo_system_state(_, new_state):
            self._algorithm.system_state = new_state
        self.events.state_changed += sync_algo_system_state
        algo.system_state = self._state  # to be sure

        self._analysis = analysis
        analysis.load_cell_monitor.property_changed += self._on_load_cell_monitor_property_changed
        analysis.headbar_pressure_monitor.property_changed += self._on_headbar_pressure_monitor_property_changed
        analysis.load_cell_tare_monitor.tare_callback = self._on_load_cell_tare_requested
        analysis.auto_tunnel_sweep_monitor.property_changed += self._on_auto_tunnel_sweep_property_changed

        self._inference = inference
        inference.pose_response_ready += self._on_pose_changed
        inference.detection_result_ready += self._on_detection_result_ready
        inference.property_changed += self._on_inference_property_changed
        inference.segmentation_finished += self._on_inference_segmentation_finished

        pellet_machine = self._pellet_machine = PelletMachine(algo, msg_handler, pellet_device)
        pellet_events = pellet_machine.events
        pellet_events.state_changed += self._on_pellet_state_changed
        pellet_events.pellet_loading += self._on_pellet_loading
        pellet_events.pellet_loaded += self._on_pellet_loaded
        pellet_events.pellet_sending += self._on_pellet_sending
        pellet_events.pellet_sent += self._on_pellet_sent
        pellet_events.pellet_load_failed += self._on_pellet_load_failed
        pellet_events.pellet_released += self._on_pellet_released
        self._last_pellet_loaded_perf_c = -math.inf
        self._last_pellet_loading_perf_c = -math.inf
        self._last_pellet_failed_loaded_perf_c = -math.inf

        intertrial_machine = self._intertrial = IntertrialMachine(
            algorithm=algo,
            inference=inference,
        )
        intertrial_machine.events.on_analysis_ended += self._on_intertrial_analysis_ended
        intertrial_machine.events.state_changed += self._on_intertrial_state_changed

    def cancel_timers(self):
        for timer in (
            self._timer_consider_start_trial_capture,
            self._timer_consider_end_trial_capture,
            self._timer_consider_auto_end_trial_capture,
            self._timer_consider_close_gate,
            self._timer_auto_clamp_disengage,
            self._timer_auto_clamp_evaluate,
        ):
            if not timer.finished.is_set():
                logger.debug("cancelling timer %s", timer)
                timer.cancel()
        self._timer_consider_start_trial_capture = no_op_timer
        self._timer_consider_end_trial_capture = no_op_timer
        self._timer_consider_close_gate = no_op_timer
        self._timer_auto_clamp_disengage = no_op_timer

    @property
    def inference(self) -> InferenceProtocol:
        return self._inference

    @property
    def tunnel_device(self) -> TunnelDeviceProtocol:
        return self._tunnel_device

    @property
    def pellet_device(self) -> PelletDeviceProtocol:
        return self._pellet_device

    @property
    def analysis(self) -> SensorAnalysis:
        return self._analysis

    @property
    def algorithm(self) -> BehaviorAlgorithm:
        return self._algorithm

    @property
    def pellet(self) -> PelletMachine:
        return self._pellet_machine

    @property
    def intertrial(self) -> IntertrialMachine:
        return self._intertrial

    @property
    def project(self) -> ProjectInfo:
        return self._project_info

    @project.setter
    def project(self, value: ProjectInfo):
        logger.verbose("Received new project-info, relaying to event manager, algo and inference ..")
        prev, self._project_info = self._project_info, value
        if value is prev:
            logger.debug("skipping send of same previous project info")
        else:
            self._event_manager.project = value
            self._algorithm.project = value
            self._inference.project = value

    @property
    def shift_xyz_handler(self) -> ShiftXYZHandler:
        return self._shift_xyz_handler

    def before_enter_tunnel(self, *, reason: str = "NA", force_from_cage: bool=False):
        pellet_state = self._pellet_machine.state
        algo = self._algorithm
        project = self._project_info
        logger.debug("before_enter_tunnel: reason=%s state=%s pellet_state=%s pellet_recently_seen=%s",
                     reason, self._state, pellet_state, algo.is_pellet_recently_seen())
        if self._state == SystemState.cage or force_from_cage:
            self._tot_trials_recorded = 0
            self._tot_trials_analysed = 0
            self._tot_trials_failed_analysed = 0
            self._batch_current_id = (
                project.set_batch_id() if algo.batch_trial_recording_config.enabled
                else None
            )
            self._event_manager.post_event(build_event(ApiEventKind.tunnelEnter))
            self._event_manager.post_event(build_event(
                ApiEventKind.sessionStarted,
                SessionStartedContext(
                    session_id=project.session_id,
                    is_analysis_deferred=algo.batch_trial_recording_config.enabled)))
            algo.session_starting(project.session_id)
            # always when enter tunnel, but only if was in cage before.
            self.execute_disengage_auto_clamp_if_in_progress()

    def after_enter_tunnel(self, *, reason: str = "NA", force_from_cage: bool=False):
        self._consider_start_trial(reason=reason)
        self._evaluate_auto_clamp(caller="after_enter_tunnel")

    def after_exit_tunnel(self, *, reason: str = "NA"):
        logger.verbose("after_exit_tunnel: %s", reason)
        algo = self._algorithm
        self._timer_consider_start_trial_capture.cancel()
        self._timer_consider_end_trial_capture.cancel()
        with algo.set_allow_reentrant(True):
            self.execute_disengage_auto_clamp_if_in_progress()
        self._event_manager.post_event(build_event(ApiEventKind.tunnelExit))
        if algo.is_in_trial_capture:
            algo.end_capture_trial(reason=RecordingEndingReason.EXIT_TUNNEL)
        else:
            batch_projects = self._batch_project_trials_list
            intertrial_is_idle = self._intertrial.state == IntertrialState.idle
            if intertrial_is_idle and len(batch_projects) == 0:
                self._post_api_session_ended(self._project_info.session_id)
            else:
                if not intertrial_is_idle:
                    # this can happen when a trial is in analysis processing (offline or analysis), for instance
                    logger.verbose("exit_tunnel but intertrial state=%s, doing nothing. n_batch_trials=%s",
                                   self._intertrial.state, len(batch_projects))
                elif len(batch_projects) > 0:
                    prj = batch_projects[0]
                    with algo.set_allow_reentrant(True):
                        self.enter_intertrial(prj, reason="exit-tunnel-with-trials-batch-list")

    def after_enter_intertrial(self, project_info: ProjectInfo, *, reason="NA"):
        algo = self._algorithm
        intertrial = self._intertrial
        inference = self._inference
        batch_list = self._batch_project_trials_list
        logger.verbose("enter_intertrial: reason=%s, n_batch=%s, in-session=%s",
                       reason, len(batch_list), algo.is_in_trial_capture)

        if len(batch_list) > 0:
            # set intersession and inference current project to the one from the batch:
            logger.verbose("setting project_info to intertrial and inference")
            inference.project = project_info
            wait_stop_recorded = len(batch_list) == 1 and project_info == self._project_info
            # only wait stop_recorded if batch_list len is 1, and it's currently set/activated self._projet_info
            # otherwise it's not needed.

            if not self._batch_processing_in_progress:
                self._batch_processing_in_progress = True
                self._batch_project_trials_start_list = batch_list.copy()
                self._batch_current_trial_index = 0
                self._batch_failed_count = 0
                self._batch_project_trials_finished = 0
                cur_batch_id = project_info.batch_id or project_info.set_batch_id()
                logger.info("Starting batch analysis with %s trials", len(batch_list))
                algo.batch_analysis_starting(batch_len=len(batch_list))
                self._event_manager.post_event(build_event(
                    ApiEventKind.batchAnalysisStarted,
                    BatchAnalysisStartedContext(
                        session_id=project_info.session_id,
                        analysis_trial_count=len(batch_list),
                        batch_id=cur_batch_id)))
        else:
            self._batch_project_trials_start_list = []
            self._batch_project_trials_finished = 0
            wait_stop_recorded = True

        logger.info("processing trial project %s", project_info)
        algo.trial_processing_starting()
        with algo.set_allow_reentrant(True):
            intertrial.perform_segmentation(project_info)
        self._inference.send_message(InferenceCommandMessageKind.ProcessOffline, (project_info, wait_stop_recorded))
        self._consider_close_gate_during_intertrial()
        # pellet machine can react to system-state == intertrial,
        # which is here the case (def *after*_enter_intertrial):
        with algo.set_allow_reentrant(True):
            self._pellet_machine.environment_changed()

    def after_exit_intertrial(self, project: ProjectInfo):
        self._timer_consider_close_gate.cancel()
        if self._analysis.load_cell_monitor.is_engaged:
            # the load-cell can engage after the gate was auto-closed (mouse back in the tunnel while the gate
            # was moving, or a spurious engage), and nothing reopens the gate from the tunnel/cage states:
            if self._gate_closed_for_intertrial:
                self._gate_closed_for_intertrial = False
                self._tunnel_device.open_tunnel_gate()
            with self._algorithm.set_allow_reentrant(True):
                self.exit_intertrial_to_tunnel(project)
        else:
            # always ensure open gate on intertrial ended (to cage)
            self._gate_closed_for_intertrial = False
            self._tunnel_device.open_tunnel_gate()
            self.execute_disengage_auto_clamp_if_in_progress()
            with self._algorithm.set_allow_reentrant(True):
                self.exit_intertrial_to_cage(project)

    def after_exit_intertrial_to_cage(self, project: ProjectInfo):
        self._post_api_session_ended(project.session_id)
        # ensure pellet goes back where necessary:
        self._pellet_machine.environment_changed(caller="exit_intertrial_to_cage")

    def after_exit_intertrial_to_tunnel(self, project: ProjectInfo):
        if project.session_id != self._project_info.session_id:
            # animal has exited/re-entered the tunnel during the intertrial, so:
            self._post_api_session_ended(project.session_id)
            force_from_cage = True
            # this allows to have new tunnelEnter / sessionStarted events emitted from the below enter_tunnel()
        else:
            force_from_cage = False
        with self._algorithm.set_allow_reentrant(True):
            self.enter_tunnel(reason="exit_intertrial_to_tunnel", force_from_cage=force_from_cage)

    @staticmethod
    def _clean_raw_data(project: ProjectInfo, *, wait_before_clean: float = 10):

        def do_clean():
            paths_removed = []
            for cam_name in (project.camera_1, project.camera_2):
                paths = map(Path, chain(
                    project.get_video_path(cam_name, allow_overwrite=True),
                    [project.get_intertrial_pose_path(cam_name, suffix="_live")],
                ))
                for path in paths:
                    if path.exists():
                        paths_removed.append(path.as_posix())
                        path.unlink(missing_ok=True)
            logger.debug("removed %s", paths_removed)

        # using timer given when called the monitor data queue might still be writing to disk/still be in live trial,
        # making the deletes to not work here
        t = _clean_raw_data_timer(wait_before_clean, do_clean)
        # changed timer to 15s: seen some cases where close of file handles in monitor data queue was bit slower,
        # and made some of the data files not be removed (given written to after).
        # if that still happens (like with overloaded system), then some files will be left on disk still.
        t.start()

    @BehaviorAlgorithm.relay_func(wait=False)
    def _consider_auto_end_trial_capture(self):
        self._timer_consider_auto_end_trial_capture.cancel()  # required
        analysis = self._analysis
        load_cell_tare = analysis.load_cell_tare_monitor
        algo = self._algorithm
        cfg = algo.auto_end_trial_config
        if not algo.is_in_trial_capture:
            logger.debug("skipping consider_auto_end_trial given not in capture")
            return
        perf_now = get_perf_now()
        in_trial_age = algo.is_in_trial_age
        # first possibility:
        if cfg.no_activity_delay_minutes > 0:
            mouse_last_seen_age = algo.mouse_last_seen_age  # reminder: this is the nose part which is accounted for mouse_seen
            last_activity_age1 = min(mouse_last_seen_age, in_trial_age)
            remains1 = 60 * cfg.no_activity_delay_minutes - last_activity_age1
        else:
            remains1 = math.inf
        # second possibility:
        ctx = load_cell_tare.get_context()
        load_cell_low_var_age = perf_now - ctx.low_variance_engaged_perf_c
        tun_missing_age = algo.all_cams_scene_parts_presence_context.get_animal_absence_age(perf_now=perf_now)
        if remains1 > 0 and cfg.animal_tunnel_no_activity_delay > 0:
            if ctx.low_variance_engaged:
                min_age = min(tun_missing_age, load_cell_low_var_age)
                last_activity_age2 = min(min_age, in_trial_age)
                remains2 = cfg.animal_tunnel_no_activity_delay - last_activity_age2
                if math.isinf(remains2):
                    # is actually only possible if cfg.animal_tunnel_no_activity_delay is math.inf
                    remains2 = cfg.animal_tunnel_no_activity_delay
            else:
                remains2 = cfg.animal_tunnel_no_activity_delay
        else:
            remains2 = math.inf
        #
        min_remain = min(remains1, remains2)
        if min_remain <= 0:
            algo.end_capture_trial(reason=RecordingEndingReason.MISSING_ANIMAL_ACTIVITY_TIMEOUT)
            return
        if math.isinf(min_remain):  # both disabled
            logger.info("Stopping consider auto_end_trial given all conditions disabled")
            return
        logger.info("started new timer for consider_auto_end_trial in %.1fs ; variance=%s age=%s ; missing_age=%s "
                    "r1=%s r2=%s",
                    min_remain, ctx.low_variance_engaged, load_cell_low_var_age, tun_missing_age,
                    remains1, remains2)
        timer = self._timer_consider_auto_end_trial_capture = _consider_auto_end_trial_timer(
            min_remain, self._consider_auto_end_trial_capture
        )
        timer.start()

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_trial_capture_started(self):
        algo = self._algorithm
        project = self._project_info
        dcs_send_pos = self._pellet_device.last_dcs_set_position
        if dcs_send_pos is None:
            logger.warning("current dcs_send_pos None (DCS), diamond-triangle not calibrated?")
        self._trial_started_perf_c = get_perf_now()
        self._tot_trials_recorded += 1
        pellet_recent_seen = algo.is_pellet_recently_seen()
        pellet_m = self._pellet_machine
        logger.verbose("trial_capture_started: dcs_send_pos=%s prj.when=%s",
                       dcs_send_pos, project.when)
        # ensure inference has the correct project info,
        # this is required for trial batch processing.
        #  EDIT: maybe not anymore since we added project_info as argument to intertrial state trigger functions..
        project.send_position = self._pellet_device.last_set_position
        project.dcs_send_position = dcs_send_pos
        logger.info("Associated dcs_send_pos=%s with project", dcs_send_pos)
        if pellet_m.state == PelletState.monitoring and pellet_recent_seen:
            self._set_pellet_delivered_presented(project, 0)
        self._inference.project = project
        with algo.set_allow_reentrant(True):
            self._evaluate_auto_clamp(caller="on_trial_capture_started")
        self._consider_auto_end_trial_capture()  # this will postpone the auto-end of the needed delay

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_trial_capture_ended(self, reason: RecordingEndingReason):
        self._timer_consider_auto_end_trial_capture.cancel()
        if reason == RecordingEndingReason.MISSING_ANIMAL_ACTIVITY_TIMEOUT:
            logger.notice("Forcing tare load cell due to %s", reason)
            self._tunnel_device.tare_load_cell()
        p_now = get_perf_now()
        self._batch_trials_total_duration += p_now - self._trial_started_perf_c
        cur_project = self._project_info.to_local_value()
        logger.verbose("capture_ended: project=%s", cur_project)
        algo = self._algorithm
        if not algo.active_config.pellet_delivery.retract_enabled:
            # then stays at current position, whatever it is,
            # it will be resumed/continued once intertrial finishes (and inference comes back live).
            logger.debug("retract disabled, not moving arm after capture ended")
        elif self._pellet_machine.state == PelletState.monitoring:
            with algo.set_allow_reentrant(True):
                self._pellet_machine.move_retract()

        can_perform_analysis = (
            algo.can_perform_intertrial_analysis()
            and self._intertrial.can_perform_segmentation(cur_project)
        )
        real_can_perform_analysis = can_perform_analysis
        can_batch_trial = False
        cur_trials_batch = self._batch_project_trials_list
        batch_trial_cfg = algo.batch_trial_recording_config
        load_cell_engaged = self._analysis.load_cell_monitor.is_engaged
        if can_perform_analysis:
            if batch_trial_cfg.enabled or len(cur_trials_batch) > 0:
                # > 0:  in case it's disabled while there is some trial(s) currently batched
                cur_trials_batch.append(cur_project)
                if 0 < batch_trial_cfg.maximum_batch_size <= len(cur_trials_batch):
                    logger.verbose("reached maximum_batch_size, doing batch-intertrial analysis")
                elif not load_cell_engaged:
                    logger.verbose("load-cell disengaged, doing batch-intertrial analysis")
                elif not batch_trial_cfg.enabled:
                    logger.verbose("batch disabled, doing batch-intertrial analysis")
                else:
                    logger.info("added trial %s to current batch list len=%s", cur_project, len(cur_trials_batch))
                    can_batch_trial = True
                    can_perform_analysis = False
        else:
            can_batch_trial = (
                load_cell_engaged
                and batch_trial_cfg.enabled  #  or len(cur_trials_batch) > 0
            )
        #
        logger.notice(
            "trial ended: prj=%s intertrial.state=%s system_machine.state=%s algo.system_state=%s "
            "pellet_machine.state=%s intertrial_enabled=%s trial_mouse_seen=%s "
            "can_batch=%s can_perform_analysis=%s real=%s",
            cur_project.short_id,
            self._intertrial.state, self.state, algo.system_state,
            self._pellet_machine.state,
            algo.intertrial_enabled, algo.trial_mouse_seen,
            can_batch_trial, can_perform_analysis, real_can_perform_analysis,
        )
        # first:
        if (    not can_perform_analysis
            and not can_batch_trial
            and not algo.trial_mouse_seen
        ):
            if algo.clean_raw_data_on_inactive_trial:
                self._clean_raw_data(cur_project)
        #
        self._batch_project_trials_finished = 0
        if (can_perform_analysis or len(cur_trials_batch) > 0) and not can_batch_trial:
            prj = cur_project if len(cur_trials_batch) == 0 else cur_trials_batch[0]
            with algo.set_allow_reentrant(True):
                self.enter_intertrial(prj, reason="capture-ended-and-can-perform-analysis")
        else:
            # at the end of live recording pose-process automatically goes to offline mode,
            # so we ask it to switch back to live:
            self._inference.send_message(InferenceCommandMessageKind.SetOfflineToLive)
            algo.end_trial(
                cur_project,
                CaptureAnalysisResult.ANALYSIS_DELAYED if real_can_perform_analysis
                else CaptureAnalysisResult.CAPTURE_ONLY)

    def _post_api_session_ended(self, session_id: str):
        self._event_manager.post_event(build_event(
            ApiEventKind.sessionEnded,
            SessionEndedContext(
                session_id=session_id,
                capture_trial_count=self._tot_trials_recorded,
                analysis_trial_count=self._tot_trials_analysed,
                failed_trial_count=self._tot_trials_failed_analysed,
            )))
        self._algorithm.session_ending(session_id)

    def _on_trial_ending(self, project: ProjectInfo, result: CaptureAnalysisResult):
        pass
        # was used to post api-event-sessionEnded, but correct place is in exit_interession_xxx triggers

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_intertrial_analysis_ended(self, project: ProjectInfo, result: CaptureAnalysisResult):
        logger.verbose("intertrial ended: trial=%s result=%s", project.short_id, result)
        self._tot_trials_analysed += 1
        cur_batch = self._batch_project_trials_list
        if result == CaptureAnalysisResult.ANALYSIS_FAILED:
            self._batch_failed_count += 1
            self._tot_trials_failed_analysed += 1
        algo = self._algorithm
        algo.end_trial(project, result)
        if len(cur_batch) > 0:
            self._batch_project_trials_finished += 1
            del cur_batch[0]
            if len(cur_batch) > 0:  #  and not self._algorithm.algo_paused:
                # continue remaining trial(s) in batch in all cases
                self._batch_current_trial_index += 1
                with algo.set_allow_reentrant(True):
                    self.reenter_intertrial(cur_batch[0], reason="reenter-batch-trial")
                return
            shift_xyz = self._next_shift_xyz_to_apply
            if shift_xyz is not None:
                self._next_shift_xyz_to_apply = None
                self._apply_processed_shift_xyz(shift_xyz)
            self._batch_processing_in_progress = False
            self._batch_trials_total_duration = 0
            logger.info("batch analysis ending, failed=%s", self._batch_failed_count)
            algo.batch_analysis_ending(failed_count=self._batch_failed_count)
            cur_batch_id = project.batch_id or project.set_batch_id()
            self._event_manager.post_event(build_event(
                ApiEventKind.batchAnalysisEnded,
                BatchAnalysisEndedContext(
                    session_id=project.session_id, batch_id=cur_batch_id,
                    analysis_trial_count=len(self._batch_project_trials_start_list),
                    failed_trial_count=self._batch_failed_count)))
            #
            # force inference project-info back to current/live one:
            live_project = self._project_info
            self._inference.project = live_project
            batch_cfg = algo.batch_trial_recording_config
            cur_batch_id = live_project.batch_id
            if cur_batch_id is not None or batch_cfg.enabled:  # also check if has been enabled meanwhile.
                self._batch_current_id = live_project.set_batch_id()

        with algo.set_allow_reentrant(True):
            self.exit_intertrial(project)

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_inference_property_changed(self, name: str, new_value, prev_value):
        if name == InferenceProtocol.STATUS:
            logger.verbose("Inference status change: %s -> %s ; system_state=%s",
                           prev_value, new_value, self.state)
            self._consider_enter_tunnel(reason="inference_begin_live_when_load_cell_engaged")

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_inference_segmentation_finished(self, project: ProjectInfo, success: bool, *, error: str="NA"):
        logger.verbose("got inference segmentation finished: %s ; err=%s prj=%s", success, error, project)
        inference = self._inference
        cur_batch_list = self._batch_project_trials_list
        logger.debug("remaining batch trials list size: %s", len(cur_batch_list))
        if len(cur_batch_list) <= 1:
            inference.send_message(InferenceCommandMessageKind.SetOfflineToLive)

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_headbar_pressure_monitor_property_changed(self, name: str, value, _):
        if name == HeadbarPressureMonitor.IS_ENGAGED_PROPERTY:
            self._event_manager.post_event(build_event(
                ApiEventKind.headFixationForceDetectorChanged, IsEnabledContext(is_enabled=value)))
            if value:
                self._evaluate_auto_clamp(caller="headbar_pressure_on")

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_load_cell_monitor_property_changed(self, name: str, value, _):
        if self._state == SystemState.intertrial:
            self._event_manager.post_event(build_event(ApiEventKind.headfixLoadCellChangedInIntersession,
                                                       IsEnabledContext(is_enabled=value)))

        if name == LoadCellMonitor.IS_ENGAGED_PROPERTY:
            self._event_manager.post_event(build_event(
                # really not sure about this "headfixLoadCellEnabledChanged"
                ApiEventKind.headfixLoadCellEnabledChanged, IsEnabledContext(is_enabled=value)))
            if value:
                self._analysis.global_animal_presence_alarm.stop()
                # always reset new session_id for any seen "tunnel enter" (or re-enter)
                self._project_info.reset_session_id()
                # so that, in case of batch analysis in progress,
                # if animal reenter the tunnel, then a new session_id is set.
                self._consider_enter_tunnel(reason="load_cell_engaged_when_in_cage")
            else:
                # before the exit is processed below, since that disengages the clamp
                try:
                    self._analysis.autoclamp_self_disengage_detector.on_tunnel_exit(
                        self._analysis.load_cell_monitor.context.last_disengaged_perf_c)
                except Exception as err:
                    # listeners run inline: none of them may prevent the clamp release below
                    logger.exception("failed reporting tunnel exit to the self-disengage detector: %s", err)
                if self._inference.status == InferenceStatus.live:
                    self._analysis.global_animal_presence_alarm.start()
                inter_state = self.intertrial.state
                if self._state != SystemState.cage:
                    if inter_state == IntertrialState.idle:
                        with self._algorithm.set_allow_reentrant(True):
                            self.exit_tunnel(reason="load_cell_disengaged_intertrial_idle")
                    else:
                        # this does same than exit_tunnel, without updating the current state,
                        # which is either segmentation or detection
                        self.after_exit_tunnel(reason="load_cell_disengaged_intertrial_in_progress")
                else:
                    self._event_manager.post_event(build_event(ApiEventKind.headfixLoadCellChangedWrongState,
                                                               IsEnabledContext(is_enabled=self._state)))

    @property
    def auto_clamp_in_progress(self) -> bool:
        return self._auto_clamp_in_progress

    @property
    def auto_clamp_disengage_in_progress(self) -> bool:
        return self._auto_clamp_disengage_in_progress

    @BehaviorAlgorithm.relay_func(wait=False)
    def _evaluate_auto_clamp(self, *, caller: str="NA"):
        algo = self._algorithm
        if algo.algo_paused:
            logger.debug("auto_clamp: algo-paused, skipping evaluate")
            return
        if self._auto_clamp_in_progress:
            logger.debug("auto_clamp already in progress")
            return
        if not algo.head_fixation_enabled:
            logger.info("auto-clamp: disabled (no action taken)")
            return
        if not self._analysis.load_cell_monitor.is_engaged:
            logger.info("auto-clamp: load-cell not engaged (no action taken)")
            return
        if self._intertrial.state != IntertrialState.idle:
            logger.info("auto-clamp: intertrial not idle (no action taken)")
            return
        if not algo.is_in_trial_capture:
            logger.info("auto-clamp: algo not in-trial (no action taken)")
            return
        if not self._analysis.headbar_pressure_monitor.is_engaged:
            logger.info("auto-clamp: detector not engaged (no action taken)")
            return
        self._timer_auto_clamp_evaluate.cancel()
        p_now = get_perf_now()
        cfg = algo.active_config.head_clamp
        disengage_age = p_now - self._last_disengage_autoclamp_perf_c
        remains = cfg.before_reengage_delay - disengage_age
        if remains > 0:
            logger.verbose("delaying evaluate auto-clamp in %.1fs due to recent disengage ; age=%.1fs",
                         remains, disengage_age)
            timer = make_daemon_timer(remains, partial(self._evaluate_auto_clamp, caller="timer"))
            self._timer_auto_clamp_evaluate = timer
            timer.start()
            return
        intensity = cfg.auto_clamp_intensity
        logger.info("auto-clamp setting position to %s ; caller=%s", intensity, caller)
        self._autoclamp_set_in_progress(True)
        self._update_magnet_position(intensity)
        self._event_manager.post_event(
            build_event(ApiEventKind.autoClampEngaged, IntensityContext(intensity=intensity)))
        self._disengage_auto_clamp_load_count = 0
        self._timer_auto_clamp_disengage.cancel()  # in case of
        if cfg.release_mode == HeadClampReleaseMode.ACTIVITY:
            t_delay = cfg.auto_clamp_no_activity_release_delay
        else:
            t_delay = cfg.fixed_duration_release_delay
        if t_delay > 0:
            logger.debug("starting new timer for disengage_auto_clamp in %.2f seconds", t_delay)
            new_timer = self._timer_auto_clamp_disengage = _consider_disengage_autoclamp_timer(
                t_delay, self._disengage_auto_clamp,
            )
            new_timer.start()

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_load_cell_tare_requested(self, *, force: bool = False):
        if force or not self._algorithm.is_in_trial_capture:
            token = self._tunnel_device.tare_load_cell()
            if token is not None:
                self._auto_tare_tokens.append(token)
        else:
            logger.notice("skipping tare given algo.is_in_trial and not forced")
        return False

    # Relayed like the tare request itself, so a token's ACK is always handled after the request recorded it, even
    # when the device answers a skipped request immediately. Don't filter tokens before relaying.
    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_device_ack_received(self, token: UUID, result: CommandResult, *, perf_c: Optional[float] = None):
        tokens = self._auto_tare_tokens
        if token not in tokens:
            return
        position = tokens.index(token)
        unanswered = tokens[:position]
        del tokens[:position + 1]
        if unanswered:
            logger.warning("auto-tare token(s) %s were never acknowledged before %s", unanswered, token)
        if result.succeeded and not result.skipped:
            self._event_manager.post_event(build_event(ApiEventKind.headfixAutoTare))
        else:
            logger.verbose("auto-tare %s did not tare the load cell: %s", token, result)

    def _evaluate_home_on_excessive_drift(self):
        # might be todo: convert to a detector
        algo = self._algorithm
        home_on_drift_cfg = algo.home_on_excessive_drift_distance_config
        nb_points = algo.diamond_triangle_drift_data_points_size
        #
        if not (
            home_on_drift_cfg.enabled
            and nb_points >= home_on_drift_cfg.min_samples
        ):
            return
        # also reset if distance is good,
        # so that we'll have to get min_samples data point before next check
        cur_drift = algo.get_diamond_triangle_drifts(reset=True, show_log=False)
        drift_dist = math.nan if cur_drift is None else cur_drift.distance
        if math.isnan(drift_dist) or drift_dist < home_on_drift_cfg.excessive_distance_threshold:
            return
        assert cur_drift is not None
        logger.notice("Measured motor drift too high (%.1fmm), executing home procedure",
                      drift_dist)
        self._event_manager.post_event(build_event(
            ApiEventKind.pelletDriftReset,
            PelletDriftResetContext(drift=Vector3Context(x=cur_drift.x, y=cur_drift.y, z=cur_drift.z))))
        with algo.set_allow_reentrant(True):
            self._pellet_machine.move_home()
        if algo.is_in_trial_capture:
            with algo.set_allow_reentrant(True):
                algo.end_capture_trial(reason=RecordingEndingReason.MOTOR_DRIFT_HOMING)

    # @BehaviorAlgorithm.relay_func(wait=False)
    # not needed, already called by _pose_changed which has already it.
    def _handle_diamond_triangle_offset_changed(self, offset: Optional[Offset3DTuple]):
        if offset is None:
            return
        algo = self._algorithm
        if (
            # self._state == SystemState.tunnel
            # TODO: we could also decide to check in SystemState.cage as well,
            #  as far as we can ensure pellet is at deliver/send position
            self._pellet_machine.state == PelletState.monitoring
            and self._pellet_machine.can_use_pellet_command()
        ):
            last_pos = self._pellet_device.last_position
            if last_pos is not None:
                if not self._is_handling_diamond_triangle:
                    self._is_handling_diamond_triangle = True
                    logger.info("Starting handling diamond-triangle offset ; current offset=%s pos=%s",
                                offset.humanize(), last_pos.humanize())
                    # ensure we get refreshed data:
                    algo.get_diamond_triangle_drifts(reset=True, show_log=False)
                    # don't show log, to not show most likely bad value due to previous motor move
                algo.handle_diamond_triangle_offset(offset, last_pos)
                # if not algo.is_in_trial:
                self._evaluate_home_on_excessive_drift()
        else:
            if self._is_handling_diamond_triangle:
                self._is_handling_diamond_triangle = False
                algo.get_diamond_triangle_drifts(show_log=True)

    def _handle_triangle_pellet_offset_changed(self, offset: Optional[Offset3DTuple]):
        if offset is None:  # not sure we should not let it pass to algo
            return
        self._algorithm.triangle_pellet_offset = offset

    def _handle_star_triangle_offset_changed(self, offset: Optional[Offset3DTuple]):
        if offset is None:
            return
        pellet_machine = self._pellet_machine
        if not pellet_machine.can_use_pellet_command():
            # never consider any release or cover check when pellet cannot be used yet.
            return
        algo = self._algorithm
        # only check cover if not in trial and pellet covered state is True (== covered) and in monitoring
        check_cover_distance = not algo.is_in_trial_capture and (
            (pellet_machine.state == PelletState.monitoring
             and pellet_machine.covered_state is True)
        )
        if check_cover_distance:
            algo.handle_cover_pellet_offset(offset)
            # ofc never consider the check release position when we checked the cover one
            return
        # otherwise, given can_use_pellet_command() is True (check above),
        # we know we have to check release pos distance if state is monitoring and covered state is False ( == released)
        check_release_distance = (
            pellet_machine.state == PelletState.monitoring
            and pellet_machine.covered_state is False
        )
        if check_release_distance:
            algo.handle_release_pellet_offset(offset)

    def _handle_pellet_uncover(self, response: PoseResponse):
        project = self._project_info
        algo = self._algorithm
        active_cfg = self._algorithm.active_config
        if not (algo.is_in_trial_capture and active_cfg.pellet_delivery.is_pellet_cover_enabled):
            return
        pellet_m = self._pellet_machine
        if pellet_m.covered_state is False:  # already uncovered/released
            return
        if not math.isfinite(project.t_pellet_delivered):  # wait pellet is delivered
            return
        uncov_cfg = active_cfg.pellet_uncover
        min_y = math.inf
        max_y = -math.inf
        for part in AllHandsParts:
            part_3d = response.locations_3d.get(part, None)
            if part_3d is not None:
                if part_3d.y < min_y:
                    min_y = part_3d.y
                if part_3d.y > max_y:
                    max_y = part_3d.y
        perf_now = get_perf_now()
        valid = max_y < uncov_cfg.min_y_dcs
        ctx = self._algorithm.uncover_context
        prev_valid = ctx.y_dcs_valid
        if not prev_valid and valid:
            logger.verbose("setting pellet-uncover valid ; dist: min=%.1f max=%.1f loc3d=%s",
                           min_y, max_y, response.locations_3d)
            ctx.start_min_y = min_y
        elif not valid and prev_valid:
            logger.verbose("unsetting pellet-uncover valid ; max_dist=%.1f loc3d=%s",
                           max_y, response.locations_3d)
        if valid:
            if not math.isfinite(ctx.start_y_dcs_valid_perf_c):
                ctx.start_y_dcs_valid_perf_c = perf_now
        else:
            # as well, so that compare with minimum duration threshold give expected result
            ctx.start_y_dcs_valid_perf_c = perf_now

        ctx.y_dcs_valid = valid

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_pose_changed(self, response: PoseResponse):
        p_now = get_perf_now()
        analysis = self._analysis
        algo = self._algorithm
        if algo.is_in_trial_capture and not algo.trial_mouse_seen and response.mouse_seen:
            logger.success("trial first mouse_seen: parts=%s locations=%s", response.parts_flags, response.locations)
        if __debug__:
            t_last = getattr(self, "_last_pose_changed_logged", 0)
            p_now = get_perf_now()
            if p_now - t_last >= 30:
                logger.debug("pose_changed: %s", response.round(2))
                self._last_pose_changed_logged = p_now
        #
        pellet_3d = response.locations_3d.get(SceneElement.Pellet)
        analysis.pellet_misplaced_monitor.update(pellet_3d)
        #
        self._handle_diamond_triangle_offset_changed(
            response.get_parts_3d_offset(SceneElement.Diamond, SceneElement.Triangle))

        self._handle_star_triangle_offset_changed(
            response.get_parts_3d_offset(SceneElement.Star, SceneElement.Triangle))

        self._handle_triangle_pellet_offset_changed(
            response.get_parts_3d_offset(SceneElement.Triangle, SceneElement.Pellet))
        #
        prev_pellet_seen = algo.is_pellet_recently_seen()
        #
        algo.update_parts_seen(response)  # replace many previous update_xxx_seen()
        # refresh analysis with the parts presence context:
        analysis.presence_in_cage_alarm.update_parts_context(algo.all_cams_scene_parts_presence_context)
        new_pellet_recently_seen = algo.is_pellet_recently_seen()
        if math.isinf(self._last_pellet_loaded_perf_c) and new_pellet_recently_seen:
            # ensure ok if pellet already loaded on start
            # take the min of response and p_now for loading_perf_c:
            self._last_pellet_loading_perf_c = min(response.perf_c, p_now)
            # so that loaded_perf_c is always >= than loading.
            self._last_pellet_loaded_perf_c = p_now
            logger.info("set first last_pellet_loading=%.4f and last_pellet_loaded=%.4f",
                        self._last_pellet_loading_perf_c, self._last_pellet_loaded_perf_c)
        #
        if not prev_pellet_seen and response.pellet_seen and (
            self._state == SystemState.tunnel
            and not algo.is_in_trial_capture
            and self._analysis.load_cell_monitor.is_engaged
            and (
                self._pellet_machine.state == PelletState.monitoring
                or algo.head_fixation_enabled)  # or using auto-clamp which allows start trial before
        ):
            # this is mainly for when app/acquisition starts :
            # if load-cell is engaged before inference is live then we need this case/if.
            self._consider_start_trial(reason="first-pellet-seen")
        #
        self._handle_pellet_uncover(response)
        self._pellet_machine.pellet_seen(response.pellet_seen)

    # AUTO-CLAMP / HEAD-BAR

    def _autoclamp_set_in_progress(self, prog: bool):
        self._auto_clamp_in_progress = prog
        self._algorithm.autoclamp_in_progress = prog
        det = self._analysis.autoclamp_evasion_detector
        det.autoclamp_in_progress = prog
        if prog:
            self._analysis.autoclamp_self_disengage_detector.on_clamp_engaged(get_perf_now())

    @BehaviorAlgorithm.relay_func(wait=False)
    def forget_auto_clamp_engagement(self):
        self._analysis.autoclamp_self_disengage_detector.forget_clamp_engagements()

    @BehaviorAlgorithm.relay_func(wait=False)
    def execute_disengage_auto_clamp_if_in_progress(self):
        self._timer_auto_clamp_evaluate.cancel()  # in case of
        self._timer_auto_clamp_disengage.cancel()  # better needed
        if not self._auto_clamp_in_progress:
            return
        baseline_intensity = self._algorithm.baseline_intensity
        logger.info("Disengaging auto-clamp to intensity %s", baseline_intensity)
        self._last_disengage_autoclamp_perf_c = get_perf_now()
        self._analysis.autoclamp_self_disengage_detector.on_clamp_release_started(self._last_disengage_autoclamp_perf_c)
        self._update_magnet_position(baseline_intensity)
        self._event_manager.post_event(
            build_event(ApiEventKind.autoClampDisengaged, IntensityContext(intensity=baseline_intensity)))
        self._autoclamp_set_in_progress(False)
        self._auto_clamp_disengage_in_progress = False
        with self._algorithm.set_allow_reentrant(True):
            self._pellet_machine.environment_changed()

    @BehaviorAlgorithm.relay_func(wait=False)
    def _pre_disengage_auto_clamp(self):
        clamp_cfg = self._algorithm.head_clamp_config
        self._timer_auto_clamp_evaluate.cancel()  # not sure that we want this one
        self._timer_auto_clamp_disengage.cancel()  # ensure no other disengage timer remain
        pre_duration = clamp_cfg.prerelease_duration
        if pre_duration > 0:
            intensity = clamp_cfg.prerelease_intensity
            logger.verbose("setting head-clamp to pre-release intensity %s", intensity)
            self._update_magnet_position(intensity)
            self._event_manager.post_event(
                build_event(ApiEventKind.autoClampPreDisengage, IntensityContext(intensity=intensity)))
            logger.debug("started timer for really disengage auto-clamp in %.1fs", pre_duration)
            timer = self._timer_auto_clamp_disengage = _auto_clamp_release_timer(
                pre_duration, self.execute_disengage_auto_clamp_if_in_progress
            )
            timer.start()
        else:
            self.execute_disengage_auto_clamp_if_in_progress()

    @BehaviorAlgorithm.relay_func(wait=False)
    def _disengage_auto_clamp(self):
        if not self._auto_clamp_in_progress:
            logger.debug("skipping disengage auto-clamp if not in progress")
            return
        if self._auto_clamp_disengage_in_progress:
            logger.debug("skipping new disengage while disengage already in progress")
            return
        self._auto_clamp_disengage_in_progress = True
        self._analysis.autoclamp_self_disengage_detector.on_clamp_release_started(get_perf_now())
        logger.info("auto-clamp: starting disengage procedure..")
        self._timer_auto_clamp_evaluate.cancel()  # no sure about this one
        self._timer_auto_clamp_disengage.cancel()
        pellet_dev = self._pellet_device
        algo = self._algorithm
        clamp_cfg = algo.head_clamp_config
        if algo.is_in_trial_capture:
            freq = clamp_cfg.auto_clamp_release_tone_freq
            logger.debug("sending tone (freq=%s) to indicate auto-clamp disengaging", freq)
            pellet_dev.play_tone(freq, 0.5)
            self._event_manager.post_event(build_event(ApiEventKind.autoClampPlayReleaseTone,
                                                       ReleaseToneContext(frequency=freq, duration=0.5)))
        after_tone_delay = algo.auto_clamp_release_tone_delay
        if after_tone_delay > 0:
            logger.debug(
                "changing magnet to baseline intensity in %.2f seconds", after_tone_delay)
            timer = self._timer_auto_clamp_disengage = _auto_clamp_release_timer(
                after_tone_delay,
                self._pre_disengage_auto_clamp,
            )
            timer.start()
        else:
            with algo.set_allow_reentrant(True):
                self._pre_disengage_auto_clamp()

    @BehaviorAlgorithm.relay_func(wait=False)
    def _consider_close_gate_during_intertrial(self):
        self._timer_consider_close_gate.cancel()  # always
        algo = self._algorithm
        close_cfg = algo.auto_close_gate_on_intertrial_config
        if not close_cfg.enabled:
            logger.debug("auto_close_gate disabled, skipping auto-close-gate")
            return
        topcam_pres = algo.top_camera_presence_detection
        if topcam_pres is None:
            logger.warning("topcam presence not enabled, forced skipping auto-close-gate")
            return
        if algo.algo_paused:
            logger.debug("algo disabled, skipping auto-close-gate")
            return
        if self._state != SystemState.intertrial:
            logger.debug("not anymore intertrial, skipping auto-close-gate")
            return
        duration = self._batch_trials_total_duration
        if duration < close_cfg.trial_min_duration:
            logger.debug("trial duration too short, skipping auto-close-gate ; duration=%.1fs", duration)
            return
        load_cell_mon = self._analysis.load_cell_monitor.context
        auto_close_gate_cfg = algo.auto_close_gate_on_intertrial_config
        topcam_pres = topcam_pres.to_local_value()  # get local value to ensure consistency lookups
        perf_now = get_perf_now()
        if (
            not load_cell_mon.is_engaged
            and topcam_pres.last_presence_start_perf_c >= load_cell_mon.last_disengaged_perf_c
            # ensure load-cell is not re-entered by the mouse:
            and topcam_pres.last_presence_start_perf_c > load_cell_mon.last_engaged_perf_c
            and perf_now - topcam_pres.last_presence_start_perf_c > close_cfg.delay_after_cage_enter
        ):
            logger.notice(
                "Closing tunnel gate for intertrial ;"
                " perf_now=%.1f load_cell.last_disengaged=%.1f last_engaged=%.1f topcam.last_pres=%.1f",
                perf_now, load_cell_mon.last_disengaged_perf_c, load_cell_mon.last_engaged_perf_c,
                topcam_pres.last_presence_start_perf_c,
            )
            self._gate_closed_for_intertrial = True
            self._tunnel_device.close_tunnel_gate()
        else:
            # retry:
            delay = min(
                1.0,
                max(0.1,
                    auto_close_gate_cfg.delay_after_cage_enter - (perf_now - topcam_pres.last_presence_start_perf_c))
            )
            # logger.debug("starting timer for consider_close_gate in %.1fs", delay)
            timer = self._timer_consider_close_gate = _consider_close_gate_timer(
                delay, self._consider_close_gate_during_intertrial)
            timer.start()

    def _set_pellet_delivered_presented(self, project: ProjectInfo, t_rel_start: float):
        if not math.isfinite(project.t_pellet_delivered):
            logger.debug("set project.t_pellet_delivered=%.3f", t_rel_start)
            project.t_pellet_delivered = t_rel_start
        #
        if (
            math.isfinite(project.t_pellet_delivered)
            and not math.isfinite(project.t_pellet_presented)
            and self._pellet_machine.covered_state is False
        ):
            logger.debug("set project.t_pellet_presented=%.3f", t_rel_start)
            project.t_pellet_presented = t_rel_start
            self._event_manager.post_event(build_event(
                ApiEventKind.trialPelletPresented,
                SessionTrialContext(session_id=project.session_id, trial_id=project.trial)))

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_algorithm_property_changed(self, name: str, new_value, old_value):
        # Always back off to the baseline intensity when auto-clamp is disabled.
        pellet_dev = self._pellet_device
        props = BehaviorAlgoProps
        #
        if name == props.HEAD_FIXATION_ENABLED:
            if not new_value:
                logger.debug("auto-clamp disabled (backing off to baseline intensity)")
                self._disengage_auto_clamp()
                # todo: don't we want : self._execute_disengage_auto_clamp() ?

        elif name == props.AUTO_CORRECT_MOTOR_DRIFT:
            pellet_dev.set_auto_correct_motor_drift(new_value)

        elif name == props.ALGO_PAUSED:
            algo = self._algorithm
            if new_value:
                self.cancel_timers()
            else:  # disengaged
                if algo.status != BehaviorAlgoStatus.IDLE:
                    self._gate_closed_for_intertrial = False
                    self._tunnel_device.open_tunnel_gate()
                    self._update_magnet_position(algo.baseline_intensity)
                # No need of pellet_dev.send_pellet() :
                # pellet-machine will resume whatever operation needs to be, like going from home -> send-pellet,
                # or load-pellet, depending on live conditions.
                #
                # trigger load cell property changed check, so that new trial will be started if mouse still in tunnel
                self._on_load_cell_monitor_property_changed(
                    LoadCellMonitor.IS_ENGAGED_PROPERTY, self._analysis.load_cell_monitor.is_engaged, None
                )
                # also trigger others checks:
                self._on_inference_property_changed(InferenceProtocol.STATUS, self._inference.status, None)

        elif name == props.DIAMOND_TRIANGLE_CONFIG:
            self._analysis.pellet_misplaced_monitor.dcs_config = new_value

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_auto_tunnel_sweep_property_changed(self, name, value, old_value):
        if name == BaseDetector.IS_ENGAGED:
            if value and not old_value:
                self._tunnel_device.open_tunnel_gate()  # ensure open
                self._pellet_device.set_tunnel_fan_on()
            elif not value:  #  and old_value:
                with self._algorithm.set_allow_reentrant(True):
                    self._consider_close_gate_during_intertrial()
                self._pellet_device.set_tunnel_fan_off()

    def _on_pellet_loading(self):
        algo = self._algorithm
        analysis = self._analysis
        p_now = get_perf_now()

        # ensure this new loading was preceded by a successful pellet_loaded:
        consumed = (
            self._last_pellet_loaded_perf_c >
            self._last_pellet_loading_perf_c >
            self._last_pellet_failed_loaded_perf_c
        )
        logger.verbose("on_pellet_loading: consumed=%s last_loaded=%.4f last_loading=%.4f  last_failed=%.4f",
                    consumed, self._last_pellet_loaded_perf_c, self._last_pellet_loading_perf_c,
                    self._last_pellet_failed_loaded_perf_c)
        self._last_pellet_loading_perf_c = p_now
        if consumed:
            analysis.autoclamp_evasion_detector.increment_pellets_consumed()

        self._timer_consider_start_trial_capture.cancel()  # we will get a pellet_loaded event once it's finished

        #
        clamp_cfg = algo.active_config.head_clamp
        self._disengage_auto_clamp_load_count += 1
        if clamp_cfg.release_mode == HeadClampReleaseMode.ACTIVITY:
            if self._disengage_auto_clamp_load_count >= clamp_cfg.auto_clamp_release_load_count:
                self._disengage_auto_clamp()

        if algo.is_in_trial_capture and self._state != SystemState.intertrial:
            self._consider_end_trial(reason=RecordingEndingReason.PELLET_LOADING)

    def _on_pellet_loaded(self):
        p_now = get_perf_now()
        self._last_pellet_loaded_perf_c = p_now
        logger.verbose("received pellet_loaded p_now=%.4f", self._last_pellet_loaded_perf_c)
        self._algorithm.pellet_loaded()
        self._analysis.system_maintenance_alarm.update_failed_pellet_load(consecutive=0)
        self._consider_start_trial(reason="pellet_loaded")

    def _on_pellet_load_failed(self, *, consecutive: int):
        logger.verbose("received pellet_load_failed consecutive=%s", consecutive)
        self._last_pellet_failed_loaded_perf_c = get_perf_now()
        self._analysis.system_maintenance_alarm.update_failed_pellet_load(consecutive=consecutive)

    def _on_pellet_state_changed(self, old_value, new_value):
        logger.verbose("pellet_state_changed: %s -> %s", old_value, new_value)
        algo = self._algorithm
        if new_value == PelletState.monitoring:
            if not algo.is_in_trial_capture:
                self._consider_start_trial(reason="pellet-monitoring")
        elif new_value == PelletState.releasing:
            if algo.is_in_trial_capture:
                algo.pellet_uncover_context.has_released = True

    def _on_pellet_sending(self):
        self._consider_start_trial(reason="pellet-sending")

    def _on_pellet_sent(self, *, perf_c: float):
        if self._algorithm.is_in_trial_capture:
            project = self._project_info
            if not math.isfinite(project.t_pellet_delivered):
                t_delivered = perf_c - self._algorithm.recording_start_perf_c
                self._set_pellet_delivered_presented(project, t_delivered)
        else:
            self._consider_start_trial(reason="pellet-sent")

    def _on_pellet_released(self, *, perf_c: float):
        project = self._project_info
        # for some reason the cover arm looks to sometimes still be finishing its move up to ~2-3 frames after
        # the perf_c we receive, it might be it's related to its inertia.
        perf_c += 0.012  # small correction for best result
        algo = self._algorithm
        logger.debug(
            "_on_pellet_released: perf_c=%.2f in_session=%s sess_started=%.2f project=%s",
            perf_c, algo.is_in_trial_capture, self._trial_started_perf_c, project)
        if algo.is_in_trial_capture:
            self._set_pellet_delivered_presented(project, perf_c - algo.recording_start_perf_c)

    def _update_magnet_position(self, position: float):
        self._tunnel_device.update_head_magnet_intensity(position)

    def _consider_enter_tunnel(self, reason: str="NA"):
        if not (
            self._state == SystemState.cage
            and self._inference.status == InferenceStatus.live
            and not self._algorithm.algo_paused
            and self._analysis.load_cell_monitor.is_engaged
        ):
            return
        with self._algorithm.set_allow_reentrant(True):
            self.enter_tunnel(reason=reason)

    @BehaviorAlgorithm.relay_func(wait=False)
    def _consider_start_trial(self, reason: str = "NA"):
        self._timer_consider_start_trial_capture.cancel()  # in case of
        self._timer_consider_start_trial_capture = no_op_timer
        algo = self._algorithm
        if algo.algo_paused:
            return
        if algo.status != BehaviorAlgoStatus.ANIMAL_IN_TRAINING:
            return
        perf_now = get_perf_now()
        pellet_seen_age = algo.pellet_presence_age
        pellet_machine = self._pellet_machine
        send_begin_age = pellet_machine.get_pellet_send_begin_age(perf_now)
        send_end_age = pellet_machine.get_pellet_send_end_age(perf_now)
        logger.verbose(
            "consider_start_trial: load_cell.engaged=%s "
            "state=%s pellet-state=%s recently_seen=%s seen_age=%.1f in_trial=%s "
            "send_begin_age=%.1f send_end_age=%.1f",
            self._analysis.load_cell_monitor.is_engaged,
            self._state, self._pellet_machine.state, algo.pellet_recently_seen, pellet_seen_age,
            algo.is_in_trial_capture, send_begin_age, send_end_age)
        if not (
            self._state == SystemState.tunnel
            and not algo.is_in_trial_capture
            and self._analysis.load_cell_monitor.is_engaged
            and algo.is_pellet_recently_seen()
        ):
            logger.debug("Not good state")
            return
        if not self._project_info.is_valid():
            logger.error("refusing start_trial without valid project")
            return
        algo.start_trial_capture(reason=reason)

    @BehaviorAlgorithm.relay_func(wait=False)
    def _consider_end_trial(self, *, reason: RecordingEndingReason = RecordingEndingReason.NA):
        algo = self._algorithm
        if not algo.is_in_trial_capture:
            logger.debug("_consider_end_trial: reason=%s but not in trial ; state=%s pellet=%s",
                         reason, self._state, self._pellet_machine.state)
            return
        delay = self._delay_timer_consider_end_trial
        if delay > 0:
            prev_timer = self._timer_consider_end_trial_capture
            # check if there is not an eventual previous timer not finished,
            # in case timer delay is greater than load duration and that many load-pellet happens due
            # to missed load.
            if prev_timer.finished.is_set():
                logger.verbose("creating timer for consider_end_trial within %.1f", delay)
                timer = self._timer_consider_end_trial_capture = _consider_end_trial_timer(
                    # NB: using algo.put_func_call to ensure it's executed with algo thread handler
                    delay, lambda: algo.put_func_call(algo.end_capture_trial, kwargs=dict(reason=reason), wait=False))
                timer.start()
        else:
            algo.end_capture_trial(reason=reason)

    def _on_intertrial_state_changed(self, old, new):
        self._algorithm.intertrial_state = new

    @BehaviorAlgorithm.relay_func(wait=False)
    def _on_detection_result_ready(self, prj: ProjectInfo, res: IntertrialResponse):
        logger.success("Intertrial analysis result: prj=%s result=%s", prj, res)
        #
        api_ctx = IntertrialResponseContext(
            session_id=prj.session_id,
            trial_id=prj.trial,
            batch_id=prj.batch_id,
            response_data=res,
        )
        self._event_manager.post_event(build_event(ApiEventKind.intertrialResponse, api_ctx))
        #
        start_list = self._batch_project_trials_start_list
        if len(start_list) > 0:
            is_batch = True
            is_first = prj == start_list[0]
            is_last = prj == start_list[-1]
        else:
            is_batch = False
            is_first = is_last = True
        #
        self._shift_xyz_handler.put_intertrial_response(prj, res,
                                                        is_first=is_first, is_last=is_last, is_batch=is_batch)
        #
        algo = self._algorithm
        algo.set_previous_intertrial_analysis_rsp(prj, res)
        #
        if res.food_consumed > 0:
            algo.increase_pellets_consumed(res.food_consumed)
        if res.successful_reaches > 0:
            algo.increase_successful_reaches(res.successful_reaches)
        # NB: now using pellet-sent event to count presented.
        # if res.pellets_presented > 0:
        #     algo.increase_pellets_presented(res.pellets_presented)
        if res.total_reaches > 0:
            algo.increase_pellet_total_reaches(res.total_reaches)
        #

    def _handle_processed_shift_xyz(self, project: ProjectInfo, shift: Offset3DTuple):
        logger.success("Received processed shift xyz: %s ; project=%s", shift.round(1), project)
        if len(self._batch_project_trials_list) > 0:
            self._next_shift_xyz_to_apply = shift
            return
        if __debug__:
            start_batch_list = self._batch_project_trials_start_list
            if len(start_batch_list) > 0:
                assert project == start_batch_list[-1]
        self._apply_processed_shift_xyz(shift)

    def _apply_processed_shift_xyz(self, shift: Offset3DTuple):
        algo = self._algorithm
        dev = self._pellet_device
        if dev is None or not algo.intertrial_pellet_shift_enabled:
            logger.debug("intertrial_pellet_shift_enabled False or pellet_device None")
            return
        # flips are at the moment statics, but handle possible custom flips ; defensive:
        cfg = algo.diamond_triangle_config
        if cfg is None:
            cfg = DiamondTriangleOffsetConfig
        logger.notice("applying pellet send_position shift: %s", shift.round(1))
        # NB: dev.set_x/y/z is in motor coordinate system,
        # but we want the shifts to be in inference system :
        for idx, (val, meth) in enumerate((
            (shift[0], dev.set_x),
            (shift[1], dev.set_y),
            (shift[2], dev.set_z),
        )):
            coord = "XYZ"[idx]
            if val != 0:
                logger.debug("applying shift-%s with: %.1f", coord, val)
                val *= cfg.flips_motor_diamond[idx]
                token = meth(val, absolute=False, sender="processed_shift_xyz")
                if token is None:
                    logger.error("Could not apply shift-%s ; command not successfully sent", coord)
                    # TODO: what todo ?
            else:
                logger.debug("%s == 0 ; skip", coord)

    # region State Machine Requirements
    # Methods required for model_override=True to work.
    def trigger(self):
        """Trigger"""

    def may_trigger(self):
        """Trigger"""

    def enter_tunnel(self, *, reason: str = "NA", force_from_cage: bool=False):
        """Enter tunnel"""

    def may_enter_tunnel(self):
        """Enter tunnel"""

    def exit_tunnel(self, *, reason: str = "NA"):
        """Exit tunnel"""

    def may_exit_tunnel(self):
        """Exit tunnel"""

    def enter_intertrial(self, project_info: ProjectInfo, *, reason: str= "NA"):
        """Enter intertrial"""

    def may_enter_intertrial(self):
        """May Enter intertrial"""

    def reenter_intertrial(self, project_info: ProjectInfo, *, reason: str= "NA"):
        """ReEnter intertrial (from previous intertrial)"""

    def may_reenter_intertrial(self):
        """May ReEnter intertrial"""

    def exit_intertrial(self, project: ProjectInfo):
        """Exit intertrial"""

    def exit_intertrial_to_tunnel(self, project: ProjectInfo):
        """Exit intertrial"""

    def exit_intertrial_to_cage(self, project: ProjectInfo):
        """Exit intertrial"""

    def may_exit_intertrial(self):
        """Exit intertrial"""

    def may_exit_intertrial_to_tunnel(self):
        """Exit intertrial"""

    def may_exit_intertrial_to_cage(self):
        """Exit intertrial"""

    def is_cage(self):
        """Is cage"""

    def is_tunnel(self):
        """Is tunnel"""

    def is_intertrial(self):
        """Is intertrial"""
    # endregion

    transitions = transitions_allow_functions([
        dict(
            trigger=enter_tunnel,
            source=[SystemState.cage, SystemState.tunnel],
            dest=SystemState.tunnel,
            before=before_enter_tunnel,
            after=after_enter_tunnel,
        ),

        dict(
            trigger=exit_tunnel,
            source=SystemState.tunnel,
            dest=SystemState.cage,
            after=after_exit_tunnel,
        ),

        dict(
            trigger=enter_intertrial,
            source=(SystemState.cage, SystemState.tunnel),
            dest=SystemState.intertrial,
            after=after_enter_intertrial,
        ),

        dict(
            trigger=reenter_intertrial,
            source=SystemState.intertrial,
            dest=SystemState.intertrial,
            after=after_enter_intertrial,
        ),

        dict(  # previous behavior
            trigger=exit_intertrial,
            source=SystemState.intertrial,
            dest=SystemState.intertrial,
            after=after_exit_intertrial,
        ),

        dict(
            trigger=exit_intertrial_to_tunnel,
            source=SystemState.intertrial,
            dest=SystemState.tunnel,
            after=after_exit_intertrial_to_tunnel,
        ),
        dict(
            trigger=exit_intertrial_to_cage,
            source=SystemState.intertrial, dest=SystemState.cage,
            after=after_exit_intertrial_to_cage,
        )
    ])
