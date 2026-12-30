import logging
import math
import datetime as dtm
import threading
import time
from unittest import mock

import pytest
from autotrainer.api import ApiEventKind, ApiEmergencyStopReason, ApiEmergencyResumeReason, ApiAlarmKind

from autotrainer.behavior.pellet import PelletState
from autotrainer.core import PersistenceConfiguration
from autotrainer.core.configuration.autoclamp_evasion_config import AutoClampSelfDisengageDetectorConfig
from tools.acquisition.model.app_model import AppModel

from tools.acquisition.model.app_model_status import AppModelStatus
from tools.acquisition.model.behavior_model import EmergencyControlSource, EmergencyResumeOutcome
from autotrainer.core.testing import has_api_event_kind, increase_simulate_perf_now
from top_fixtures import MockSystemMachine


@pytest.fixture(autouse=True)
def _use_mock_event_manager(mock_event_manager):
    pass


def test_save_config_include_sensor_analysis_monitors_and_detectors(app_model):
    behavior_model = app_model.behavior
    save = behavior_model.save_configuration
    analysis = behavior_model.analysis
    #
    cfg = analysis.global_animal_presence_alarm.config
    cfg.presence_missing_delay_hours += 1
    new = cfg.presence_missing_delay_hours
    assert save().emergency_alarm.global_animal_presence.presence_missing_delay_hours == new
    #
    cfg = analysis.auto_tunnel_sweep_monitor.config
    new = cfg.enabled = not cfg.enabled
    assert save().auto_tunnel_sweep.enabled == new
    #
    thresh = analysis.headbar_pressure_monitor.load_cell_engaged_threshold
    new = analysis.headbar_pressure_monitor.load_cell_engaged_threshold = thresh + 5
    assert save().headbar_pressure.threshold == new
    #
    val = analysis.load_cell_monitor.config.threshold_duration
    new = analysis.load_cell_monitor.config.threshold_duration = val + 3
    assert save().load_cell.threshold_duration == new
    #
    val = analysis.emergency_alarm_monitor.config.external_doors.use
    new = analysis.emergency_alarm_monitor.config.external_doors.use = not val
    assert save().emergency_alarm.external_doors.use == new
    #
    val = analysis.auto_tunnel_sweep_monitor.config.enabled
    new = analysis.auto_tunnel_sweep_monitor.config.enabled = not val
    assert save().auto_tunnel_sweep.enabled == new
    #
    val = analysis.load_cell_tare_monitor.threshold
    new = analysis.load_cell_tare_monitor.threshold = val + 8
    assert save().auto_tare.threshold == new
    #
    val = analysis.audio_thrashing_monitor.config.threshold_percent
    new = analysis.audio_thrashing_monitor.config.threshold_percent = val + 5
    assert save().audio.threshold_percent == new
    #
    val = analysis.autoclamp_self_disengage_detector.config.self_disengage_trigger
    new = analysis.autoclamp_self_disengage_detector.config.self_disengage_trigger = val + 2
    assert save().autoclamp_self_disengage_detector.self_disengage_trigger == new


def test_load_config_applies_self_disengage_trigger(app_model):
    behavior_model = app_model.behavior
    config = behavior_model.save_configuration()
    config.autoclamp_self_disengage_detector = AutoClampSelfDisengageDetectorConfig(self_disengage_trigger=4)
    behavior_model.load_configuration(config)
    assert behavior_model.analysis.autoclamp_self_disengage_detector.config.self_disengage_trigger == 4


class TestEmergency(MockSystemMachine):

    @pytest.fixture(autouse=True)
    def _use_app_model(self, app_model):
        self._app_model = app_model
        self._behavior = app_model.behavior

    @pytest.mark.parametrize("reason", list(ApiEmergencyStopReason))
    @pytest.mark.parametrize("resume_reason", [ApiEmergencyResumeReason.user_button, ApiEmergencyResumeReason.rpc_service])
    @pytest.mark.parametrize("baseline_intensity", [0, 100])
    def test_pause_then_resume(self, app_model, baseline_intensity, reason, resume_reason):
        algo = app_model.behavior.algorithm
        self.pellet.state = PelletState.loading
        self.pellet_state_trans.clear()
        algo.baseline_intensity = baseline_intensity
        assert not algo.algo_paused
        tunnel_dev = self.tunnel_dev
        pellet_dev = self.pellet_dev
        tunnel_dev.reset_mock()  # ensure clear
        pellet_dev.reset_mock()  # ensure clear
        #
        assert app_model.behavior.source_emergency is None
        assert self.pellet_state_trans == []
        app_model.behavior.emergency_stop(source="testing", reason_code=reason)
        assert self.pellet_state_trans == [PelletState.home]
        assert app_model.behavior.source_emergency == "testing"
        assert algo.algo_paused
        ctx = self.get_api_event_context(ApiEventKind.emergencyStop)
        assert ctx == {'active_alarms': [], 'reason': 'testing', 'reason_code': reason}
        assert tunnel_dev.open_tunnel_gate.call_args_list == [mock.call()]
        assert pellet_dev.send_pellet.call_args_list == []
        assert tunnel_dev.update_head_magnet_intensity.call_args_list == [mock.call(0)]
        tunnel_dev.reset_mock()  # ensure clear
        pellet_dev.reset_mock()  # ensure clear
        assert self.pellet_state_trans == [PelletState.home]
        app_model.behavior.emergency_resume(source="testing", reason_code=resume_reason)
        assert app_model.behavior.source_emergency is None
        assert not algo.algo_paused
        ctx = self.get_api_event_context(ApiEventKind.emergencyResume)
        assert ctx == {'reason': 'testing', 'reason_code': resume_reason, 'resumed_alarms': []}
        assert tunnel_dev.open_tunnel_gate.call_args_list == [mock.call()]
        assert tunnel_dev.update_head_magnet_intensity.call_args_list == [mock.call(algo.baseline_intensity)]
        self.mock_pellet_ack(until_none=True)
        self.mock_pose_response(pellet_seen=True)
        assert self.pellet_state_trans == [
            PelletState.home,
            PelletState.covering,
            PelletState.retract,
        ]
        # assert pellet_m.send_pellet.call_args_list == [mock.call()]  # is now handled by pellet_machine

    def test_exit_after_emergency_stop_is_not_a_self_disengage(self, app_model):
        algo = app_model.behavior.algorithm
        algo.head_fixation_enabled = True
        self.mock_pose_response(pellet_seen=True)
        self.start_trial_in_tunnel(set_recording_status=True)
        self.sensor_analysis.headbar_pressure_monitor.is_engaged = True
        self.mock_pellet_ack(until_none=True)
        assert self.system_machine.auto_clamp_in_progress
        self.increment_perf_now(1)
        app_model.behavior.emergency_stop(source="testing")
        assert not self.system_machine.auto_clamp_in_progress
        self.increment_perf_now(1)
        self.sensor_analysis.load_cell_monitor.is_engaged = False
        assert self.sensor_analysis.autoclamp_self_disengage_detector.self_disengage_count == 0

    def test_engage_many_times_keeps_last_reason(self, app_model):
        algo = app_model.behavior.algorithm
        assert not algo.algo_paused
        tunnel_dev = self.tunnel_dev
        pellet_dev = self.pellet_dev
        #
        app_model.behavior.emergency_stop(source="testing")
        assert app_model.behavior.source_emergency == "testing"
        tunnel_dev.reset_mock()  # ensure clear
        pellet_dev.reset_mock()  # ensure clear
        #
        app_model.behavior.emergency_stop(source="testing2")
        assert app_model.behavior.source_emergency == "testing2"
        assert tunnel_dev.open_tunnel_gate.call_args_list == []
        assert pellet_dev.send_pellet.call_args_list == []
        assert tunnel_dev.update_head_magnet_intensity.call_args_list == []

    @pytest.mark.parametrize("source", [EmergencyControlSource.USER_BUTTON, EmergencyControlSource.RPC_SERVICE])
    def test_admin_source_cannot_be_resumed(self, app_model, source):
        algo = app_model.behavior.algorithm
        assert not algo.algo_paused
        tunnel_dev = self.tunnel_dev
        pellet_dev = self.pellet_dev
        app_model.behavior.emergency_stop(source=source)
        assert app_model.behavior.source_emergency == source
        assert algo.algo_paused
        tunnel_dev.reset_mock()  # ensure clear
        pellet_dev.reset_mock()  # ensure clear
        # now:
        self.m_post_event.reset_mock()
        app_model.behavior.emergency_resume(source="something-else")
        # but still engaged:
        assert algo.algo_paused
        assert app_model.behavior.source_emergency == source
        assert not self.has_api_event(ApiEventKind.emergencyResume)
        assert tunnel_dev.open_tunnel_gate.call_args_list == []
        assert pellet_dev.send_pellet.call_args_list == []
        assert tunnel_dev.update_head_magnet_intensity.call_args_list == []
        # now:
        app_model.behavior.emergency_resume(source=source)
        assert not algo.algo_paused
        ctx = self.get_api_event_context(ApiEventKind.emergencyResume)
        assert ctx == {
            'reason': source,
            'reason_code': ApiEmergencyResumeReason.unknown,  # not passed
            'resumed_alarms': []
        }

    def test_stop_resume_from_alarm(self, app_model):
        algo = app_model.behavior.algorithm
        analysis = app_model.analysis
        fault_alarm = analysis.system_fault_alarm
        fault_alarm.config.use = True
        fault_alarm.config.allow_autoresume_on_cleared = True
        fault_alarm.config.is_emergency_condition = True
        #
        assert not algo.algo_paused
        fault_alarm.force_engaged(True)
        assert algo.algo_paused
        ctx = self.get_api_event_context(ApiEventKind.emergencyStop)
        assert ctx == {
            'reason': 'alarm-monitor: SYSTEM_FAULT',
            'reason_code': ApiEmergencyStopReason.alarm_monitor,
            'active_alarms': [ApiAlarmKind.systemFault],
        }
        self.m_post_event.reset_mock()
        fault_alarm.force_engaged(False)
        assert not algo.algo_paused
        ctx = self.get_api_event_context(ApiEventKind.emergencyResume)
        assert ctx == {
            'reason': 'alarm-monitor-resumed',
            'reason_code': ApiEmergencyResumeReason.alarm_monitor_resume,
            'resumed_alarms': [ApiAlarmKind.systemFault],
        }

    def test_try_resume_reports_resumed(self):
        behavior = self._behavior
        behavior.emergency_stop(source="testing")
        assert behavior.try_emergency_resume("testing") == (EmergencyResumeOutcome.RESUMED, None)
        assert not behavior.algorithm.algo_paused

    def test_try_resume_reports_not_stopped(self):
        assert self._behavior.try_emergency_resume("testing") == (EmergencyResumeOutcome.NOT_STOPPED, None)
        assert not has_api_event_kind(ApiEventKind.emergencyResume)

    def test_try_resume_reports_refused(self):
        behavior = self._behavior
        behavior.emergency_stop(source=EmergencyControlSource.USER_BUTTON)
        outcome, _ = behavior.try_emergency_resume("something-else")
        assert outcome is EmergencyResumeOutcome.REFUSED
        assert behavior.algorithm.algo_paused

    def test_try_resume_reports_failed(self):
        def probe_failed():
            raise RuntimeError("probe failed")

        behavior = self._behavior
        behavior.emergency_stop(source="testing")
        behavior.before_emergency_resumed += probe_failed
        try:
            outcome, detail = behavior.try_emergency_resume("testing")
        finally:
            behavior.before_emergency_resumed -= probe_failed
        assert outcome is EmergencyResumeOutcome.FAILED
        assert "probe failed" in detail
        assert behavior.algorithm.algo_paused

    def test_try_resume_put_func_call_fails(self, monkeypatch):
        behavior = self._behavior
        algo = behavior.algorithm
        behavior.emergency_stop(source="testing")
        failed = mock.MagicMock(side_effect=RuntimeError("foobar"))
        monkeypatch.setattr(algo, algo.put_func_call.__name__, failed)
        with pytest.raises(RuntimeError, match="foobar"):
            behavior.try_emergency_resume("testing")
        assert behavior.algorithm.algo_paused

    def test_try_resume_put_func_call_error_but_resumed_succeed(self, monkeypatch, caplog):
        behavior = self._behavior
        algo = behavior.algorithm
        orig_put_func = algo.put_func_call
        #
        behavior.emergency_stop(source="testing")
        def put_func_error_after_resume(func, args, kwargs, *, wait=False):
            algo.put_func_call = orig_put_func  # need restore it before the normal resume procedure
            func(*args, **kwargs)
            raise RuntimeError("baz")
        mock_put = mock.MagicMock(side_effect=put_func_error_after_resume)
        monkeypatch.setattr(algo, algo.put_func_call.__name__, mock_put)
        outcome = behavior.try_emergency_resume("testing")
        assert outcome[0] is EmergencyResumeOutcome.RESUMED
        assert not behavior.algorithm.algo_paused
        assert "emergency_resumed handler failed after resuming from testing" in caplog.text

    def test_double_same_stop(self):
        behavior = self._behavior
        stopped = []
        def on_stopped(source):
            stopped.append(source)
        behavior.emergency_stopped += on_stopped
        behavior.emergency_stop(source="testing")
        behavior.emergency_stop(source="testing")
        assert stopped == ["testing"]  # only once

    def test_double_stop_with_admin_first(self, caplog):
        behavior = self._behavior
        stopped = []
        def on_stopped(source):
            stopped.append(source)
        behavior.emergency_stopped += on_stopped
        behavior.emergency_stop(source=EmergencyControlSource.USER_BUTTON)
        with caplog.at_level(logging.DEBUG):
            behavior.emergency_stop(source="testing")
        assert stopped == [EmergencyControlSource.USER_BUTTON]  # only once
        assert "ignoring stop emergency from" in caplog.text


mid_day = dtm.datetime(2026,1,1, 12, 0)
mid_night = dtm.datetime(2026, 1, 1, 0, 0)


class TestColorLed:

    @pytest.fixture()
    def app_model(self, app_model, mock_get_perf_now) -> AppModel:  # noqa
        self._app_model = app_model
        app_model.status = AppModelStatus.ACQUIRING  # force
        fault_alarm = self.fault_alarm = app_model.analysis.system_fault_alarm
        # ensure used as emergency condition:
        fault_alarm.config.use = True
        fault_alarm.config.is_emergency_condition = True
        free_disk = app_model.analysis.free_disk_space_detector
        free_disk.use_daemon = False
        free_disk.restart()
        self.ignore_window = app_model.behavior.algorithm.active_config.animal_sleep_window
        alarm_mon = app_model.analysis.emergency_alarm_monitor
        # force not use daemon, so that below set of is_engaged are all handled in this thread.
        alarm_mon.use_daemon = False
        alarm_mon.restart()
        try:
            yield app_model  # noqa
        finally:
            # NB: we use mock get_perf_now,
            # but device-connection is checking its queue only after X duration.
            # so spawn a thread to keep increasing fake perf now:
            is_done = threading.Event()
            def increase_fake_perf_now():
                while not is_done.is_set():
                    mock_get_perf_now.increase_simulate_perf_now(0.5)
                    time.sleep(0.01)
            th = threading.Thread(target=increase_fake_perf_now, daemon=True)
            th.start()
            app_model.on_close()
            is_done.set()
            th.join()

    @property
    def get_color(self):
        return self._app_model.behavior.get_led_color

    def test_start_stop_same_day(self, app_model):
        get_color = self.get_color
        fault_alarm = self.fault_alarm
        free_disk_det = app_model.analysis.free_disk_space_detector
        #
        assert get_color(now=mid_day) == (0, 0, 0)
        assert get_color(now=mid_night) == (0, 100, 0)
        #
        free_disk_det.config.min_limit_mb = math.inf
        free_disk_det.set_persistence_config(PersistenceConfiguration(output_location="/"))
        assert get_color(now=mid_day) == (100, 0, 0)
        assert get_color(now=mid_night) == (100, 0, 0)
        #
        fault_alarm.config.is_emergency_condition = False
        fault_alarm.update_config()
        # this trigger an emergency_resume, which disengage the emergency monitor detectors/sub-detectors.
        # so re-check its state:
        free_disk_det.check_state(force=True)
        assert get_color(now=mid_day) == (0, 0, 0)
        assert get_color(now=mid_night) == (100, 100, 0)

    def test_start_stop_not_same_day(self, app_model: AppModel):
        get_color = self.get_color
        fault_alarm = self.fault_alarm
        free_disk_det = app_model.analysis.free_disk_space_detector
        emergency_mon = app_model.analysis.emergency_alarm_monitor
        #
        self.ignore_window.start = dtm.time(22, 0)
        self.ignore_window.stop = dtm.time(10, 0)
        #
        assert get_color(now=mid_night) == (0, 0, 0)
        assert get_color(now=mid_day) == (0, 100, 0)
        assert not emergency_mon.is_engaged
        #
        free_disk_det.config.min_limit_mb = math.inf
        free_disk_det.set_persistence_config(PersistenceConfiguration(output_location="/"))
        # this trigger an emergency_stop
        assert emergency_mon.is_engaged
        assert get_color(now=mid_day) == (100, 0, 0)
        assert get_color(now=mid_night) == (100, 0, 0)
        #
        fault_alarm.config.is_emergency_condition = False
        fault_alarm.update_config()
        # this trigger an emergency_resume, which disengage the emergency monitor detectors/sub-detectors.
        # so re-check its state:
        free_disk_det.check_state(force=True)
        assert get_color(now=mid_night) == (0, 0, 0)
        assert get_color(now=mid_day) == (100, 100, 0)
        assert not emergency_mon.is_engaged
