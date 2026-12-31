
import contextlib
import logging
import math
import time
from itertools import chain
from pathlib import Path
from threading import Timer
from unittest import mock

import pytest

from autotrainer.api import ApiEventKind
from autotrainer.core.capture import CaptureProcessStatus
from autotrainer.core.analysis import HeadbarSwitchMonitor
from autotrainer.core.testing import feed_headbar_switch
from top_fixtures import MockSystemMachine, FifoExitStack

from autotrainer.behavior import IntertrialState
from autotrainer.core.interfaces import CaptureAnalysisResult, RecordingEndingReason
from autotrainer.behavior import SystemState, SystemMachine
from autotrainer.behavior.pellet import PelletState
from autotrainer.behavior.pellet.pellet_machine import PelletMachine
from autotrainer.inference.analysis import IntertrialResponse


@pytest.fixture(autouse=True)
def _use_mock_event_manager(mock_event_manager):
    pass


class _AutoClampTestCase(MockSystemMachine):

    def start_trial_in_tunnel(self, *, engage_headbar: bool = False):  # noqa
        self.mock_pose_response(pellet_seen=True)
        super().start_trial_in_tunnel(set_recording_status=True)
        if engage_headbar:
            self.sensor_analysis.headbar_pressure_monitor.is_engaged = True
            self.mock_pellet_ack(until_none=True)

    @property
    def headbar_pressure(self):
        return self.sensor_analysis.headbar_pressure_monitor

    @property
    def update_magnet_mock(self) -> mock.MagicMock:
        return self.tunnel_dev.update_head_magnet_intensity  # noqa

    def test_when_intertrial_with_exit_tunnel(self, machine, caplog):
        algo = self.algo
        algo.intertrial_enabled = True
        self.start_trial_in_tunnel(engage_headbar=False)
        assert self.update_magnet_mock.call_args_list == []
        algo.update_mouse_seen(True)  # to have intertrial started
        with self.mock_analysis():  # stack:
            assert self.update_magnet_mock.call_args_list == []
            assert machine.state == SystemState.tunnel
            assert machine.intertrial.state == IntertrialState.idle
            with caplog.at_level(logging.INFO):
                self.headbar_pressure.is_engaged = True
            machine.exit_tunnel()
            assert machine.state == SystemState.intertrial
            assert machine.intertrial.state == IntertrialState.segmentation


class TestDisabled(_AutoClampTestCase):

    @pytest.fixture(autouse=True)
    def _init_autoclamp(self, machine):
        machine.algorithm.head_fixation_enabled = False

    def test_when_not_in_trial(self, machine, caplog):
        algo = machine.algorithm
        pressure_monitor = machine.analysis.headbar_pressure_monitor
        assert algo.is_in_trial_capture is False
        assert algo.system_state != SystemState.tunnel
        with caplog.at_level(logging.INFO):
            pressure_monitor.is_engaged = True
        assert "auto-clamp: disabled (no action taken)" in caplog.text

    def test_when_in_trial(self, machine, caplog):
        algo = machine.algorithm
        pressure_monitor = machine.analysis.headbar_pressure_monitor
        algo.head_fixation_enabled = False
        algo.start_trial_capture()
        assert algo.is_in_trial_capture
        with caplog.at_level(logging.INFO):
            pressure_monitor.is_engaged = True
        assert "auto-clamp: disabled (no action taken)" in caplog.text
        assert self.update_magnet_mock.call_args_list == []

    def test_when_intertrial_with_exit_tunnel(self, machine, caplog):
        super().test_when_intertrial_with_exit_tunnel(machine, caplog)  # same
        assert "auto-clamp: disabled (no action taken)" in caplog.text
        assert self.update_magnet_mock.call_args_list == []


class TestEnabled(_AutoClampTestCase):

    @pytest.fixture(autouse=True)
    def _init_autoclamp(self, machine):
        self.algo.head_fixation_enabled = True
        self.algo.head_clamp_config.prerelease_duration = 0  # this disables the prerelease
        self.algo.auto_clamp_release_tone_delay = 0  # this skip an extra timer overhead
        machine._delay_timer_consider_end_trial = 0  # TODO: use some config

    def test_when_not_in_trial(self, machine, caplog):
        algo = machine.algorithm
        pressure_monitor = machine.analysis.headbar_pressure_monitor
        assert algo.is_in_trial_capture is False
        assert algo.system_state != SystemState.tunnel
        with caplog.at_level(logging.INFO):
            pressure_monitor.is_engaged = True
        assert "auto-clamp: load-cell not engaged (no action taken)" in caplog.text

    def test_when_intertrial_with_exit_tunnel(self, machine, caplog):
        super().test_when_intertrial_with_exit_tunnel(machine, caplog)  # same
        assert "auto-clamp setting position to " in caplog.text
        assert self.update_magnet_mock.call_args_list == [
            mock.call(self.algo.auto_clamp_intensity),
            mock.call(0),
        ]

    @pytest.mark.parametrize("baseline_intensity", [10, 80])
    @pytest.mark.parametrize("no_activity_release_delay", [0, 60])
    @pytest.mark.parametrize("release_tone_delay", [0, 1])
    @pytest.mark.parametrize("prerelease_duration, prerelease_intensity", [[0, None], [5, 50], [10, 75]])
    def test_when_in_trial(self, machine, baseline_intensity, no_activity_release_delay, release_tone_delay, prerelease_duration, prerelease_intensity, caplog):
        algo = self.algo
        algo.baseline_intensity = baseline_intensity
        #
        cfg = algo.head_clamp_config
        cfg.auto_clamp_no_activity_release_delay = no_activity_release_delay
        cfg.auto_clamp_release_tone_delay = release_tone_delay
        #
        cfg.prerelease_duration = prerelease_duration
        cfg.prerelease_intensity = prerelease_intensity

        with self.patch_timer("autotrainer.behavior.system_machine._consider_disengage_autoclamp_timer") as consider_disengage_timer:
            self.start_trial_in_tunnel(engage_headbar=True)

        update_magnet_mock = self.update_magnet_mock
        assert update_magnet_mock.call_args_list == [
            mock.call(algo.auto_clamp_intensity),
        ]
        self.tunnel_dev.reset_mock()

        if no_activity_release_delay > 0:
            assert consider_disengage_timer.call_count == 1
            assert consider_disengage_timer.call_args[0][0] == no_activity_release_delay
            disengage_func = consider_disengage_timer.call_args[0][1]
            with self.patch_timer("autotrainer.behavior.system_machine._auto_clamp_release_timer") as release_clamp_timer:
                with caplog.at_level(logging.INFO):
                    disengage_func()

        else:
            algo.auto_clamp_release_load_count = 3
            with self.patch_timer("autotrainer.behavior.system_machine._auto_clamp_release_timer") as release_clamp_timer:
                for load_attempt in range(algo.auto_clamp_release_load_count):
                    assert release_clamp_timer.call_count == 0
                    with caplog.at_level(logging.INFO):
                        self.pellet.load_pellet(force=True)

        assert "auto-clamp: starting disengage procedure.." in caplog.text

        if release_tone_delay > 0:
            assert release_clamp_timer.call_count == 1
            assert release_clamp_timer.call_args[0][0] == release_tone_delay
            func = release_clamp_timer.call_args[0][1]
            assert func == machine._pre_disengage_auto_clamp
            with self.patch_timer(
                    "autotrainer.behavior.system_machine._auto_clamp_release_timer") as release_clamp_timer:
                func()

        if cfg.prerelease_duration > 0:
            assert update_magnet_mock.call_args_list == [mock.call(cfg.prerelease_intensity)]
            assert release_clamp_timer.call_count == 1
            assert release_clamp_timer.call_args[0][0] == cfg.prerelease_duration
            update_magnet_mock.reset_mock()
            func = release_clamp_timer.call_args[0][1]
            func()
        else:
            assert release_clamp_timer.call_count == 0

        assert update_magnet_mock.call_args_list == [mock.call(algo.baseline_intensity)]

    def test_headbar_reengaged_while_in_progress_do_not_reengage_clamp(self, machine, caplog):
        self.start_trial_in_tunnel()
        assert not machine._auto_clamp_in_progress
        self.headbar_pressure.is_engaged = True
        assert machine._auto_clamp_in_progress
        self.headbar_pressure.is_engaged = False
        assert machine._auto_clamp_in_progress
        self.tunnel_dev.reset_mock()
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        assert "auto_clamp already in progress" in caplog.text
        assert self.update_magnet_mock.call_count == 0

    def test_exit_tunnel_without_engaged(self, machine):
        self.start_trial_in_tunnel()
        assert machine.state == SystemState.tunnel
        assert self.update_magnet_mock.call_args_list == []
        machine.exit_tunnel()
        assert machine.state == SystemState.cage
        assert self.update_magnet_mock.call_args_list == []
        assert self.pellet_dev.play_tone.call_args_list == []

    def test_when_algo_paused(self, caplog):
        self.start_trial_in_tunnel()
        self.algo.algo_paused = True
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        assert "auto_clamp: algo-paused, skipping evaluate" in caplog.text

    def test_reset_to_baseline_when_disabled(self, caplog):
        algo = self.algo
        self.start_trial_in_tunnel()
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        assert "auto-clamp setting position to" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            algo.head_fixation_enabled = False
        assert "auto-clamp disabled (backing off to baseline intensity)" in caplog.text

    def test_does_disengage_when_exit_tunnel(self, caplog):
        with caplog.at_level(logging.DEBUG):
            self.start_trial_in_tunnel(engage_headbar=True)
        assert "auto-clamp setting position to" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.INFO):
            self.exit_tunnel()
        assert f"Disengaging auto-clamp to intensity {self.algo.baseline_intensity}" in caplog.text

    def test_fully_disengage_when_exit_tunnel(self, caplog):
        algo = self.algo
        algo.auto_clamp_release_load_count = 1  # for doing a single load-pellet to trigger disengage
        algo.active_config.head_clamp.prerelease_duration = 3  # > 0 for having multi-steps disengage procedure
        self.start_trial_in_tunnel()
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        assert "auto-clamp setting position to" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.INFO):
            self.pellet.load_pellet(force=True)
        assert "auto-clamp: starting disengage procedure.." in caplog.text
        caplog.clear()
        self.tunnel_dev.reset_mock()  # ensure cleared
        with caplog.at_level(logging.DEBUG):
            self.exit_tunnel()
        assert self.tunnel_dev.update_head_magnet_intensity.call_args_list == [mock.call(self.algo.baseline_intensity)]
        assert (
            f"Disengaging auto-clamp to intensity {self.algo.baseline_intensity}"
            in caplog.text
        )

    def test_before_reengage_delay(self, caplog):
        algo = self.algo
        pellet = self.pellet
        algo.head_clamp_config.before_reengage_delay = 30
        algo.auto_clamp_release_load_count = 1  # for doing a single load-pellet to trigger disengage
        algo.head_clamp_config.auto_clamp_release_tone_delay = 0
        self.start_trial_in_tunnel()
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        assert "auto-clamp setting position to" in caplog.text
        self.headbar_pressure.is_engaged = False
        caplog.clear()
        with caplog.at_level(logging.INFO):
            pellet.load_pellet(force=True)
        assert "auto-clamp: starting disengage procedure.." in caplog.text
        assert "Disengaging auto-clamp to intensity" in caplog.text
        algo.update_pellet_seen(True)
        self.mock_pellet_ack(until_none=True)
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        self.headbar_pressure.is_engaged = False
        assert f"delaying evaluate auto-clamp in {algo.head_clamp_config.before_reengage_delay:.1f}s" in caplog.text
        half_delay = algo.head_clamp_config.before_reengage_delay // 2
        self.increment_perf_now(half_delay)
        #
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            self.headbar_pressure.is_engaged = True
        self.headbar_pressure.is_engaged = False
        assert f"delaying evaluate auto-clamp in {half_delay:.1f}s" in caplog.text

    def test_not_trigger_when_in_intertrial(self, caplog):
        algo = self.algo
        algo.intertrial_enabled = True
        algo.batch_trial_recording_config.maximum_batch_size = 1
        algo.head_fixation_enabled = False
        self.start_trial_in_tunnel(engage_headbar=False)
        with self.mock_analysis():
            self.mock_pose_response(pellet_seen=True, mouse_seen=True)
            self.pellet.load_pellet(force=True)  # force load-pellet to trigger end-capture -> intertrial
            self.mock_pellet_ack(until_none=True)
            assert self._machine.state == SystemState.intertrial
            algo.head_fixation_enabled = True
            with caplog.at_level(logging.DEBUG):
                self.headbar_pressure.is_engaged = True
            self.headbar_pressure.is_engaged = False  # but back to False
        assert "auto-clamp: intertrial not idle (no action taken)" in caplog.text
        assert self.tunnel_dev.update_head_magnet_intensity.call_count == 0

    def test_execute_disengage_twice(self, caplog, machine):
        algo = self.algo
        algo.head_clamp_config.prerelease_duration = 5  # this ensures the prerelease is enabled
        self.start_trial_in_tunnel(engage_headbar=False)
        assert not machine.auto_clamp_in_progress
        self.sensor_analysis.headbar_pressure_monitor.is_engaged = True
        assert machine.auto_clamp_in_progress
        assert not machine.auto_clamp_disengage_in_progress
        algo.head_fixation_enabled = False  # this will disengage 1st time
        assert machine.auto_clamp_in_progress
        assert machine.auto_clamp_disengage_in_progress
        algo.head_fixation_enabled = True  # re-enable
        with caplog.at_level(logging.DEBUG):
            algo.head_fixation_enabled = False  # this will try disengage 2nd time
        assert "skipping new disengage while disengage already in progress" in caplog.text
        assert machine.auto_clamp_in_progress
        assert machine.auto_clamp_disengage_in_progress  # still obv

    def test_without_trial_in_capture(self, machine, caplog):
        algo = self.algo
        algo.pellet_delivery_config.retract_enabled = True
        algo.head_clamp_config.wait_engaged_before_send_pellet = True
        #
        assert not algo.pellet_recently_seen
        with caplog.at_level(logging.DEBUG):
            self.sensor_analysis.load_cell_monitor.is_engaged = True
        assert machine.state == SystemState.tunnel
        # print(caplog.text)
        assert "auto-clamp: algo not in-trial (no action taken)" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            self.sensor_analysis.headbar_pressure_monitor.is_engaged = True
        # print(caplog.text)
        assert "auto-clamp: algo not in-trial (no action taken)" in caplog.text
        assert not machine.auto_clamp_in_progress
        caplog.clear()
        # now:
        self.mock_pose_response(pellet_seen=True, mouse_seen=True)
        assert algo.pellet_recently_seen
        # self.mock_pellet_ack(until_none=True)
        # print(caplog.text)
        assert algo.is_in_trial_capture
        assert machine.auto_clamp_in_progress
        # both trial capture started and auto-clamp engaged


class TestSelfDisengage(MockSystemMachine):

    @pytest.fixture(autouse=True)
    def _init_autoclamp(self, machine):
        algo = machine.algorithm
        algo.head_fixation_enabled = True
        algo.head_clamp_config.prerelease_duration = 0
        algo.auto_clamp_release_tone_delay = 0

    @property
    def detector(self):
        return self.sensor_analysis.autoclamp_self_disengage_detector

    @property
    def load_cell(self):
        return self.sensor_analysis.load_cell_monitor

    @property
    def headbar_pressure(self):
        return self.sensor_analysis.headbar_pressure_monitor

    @property
    def switch(self) -> HeadbarSwitchMonitor:
        return self.sensor_analysis.headbar_switch_monitor

    def set_switch(self, closed: bool):
        start = self.get_current_perf_now()
        last = feed_headbar_switch(self.switch.update, closed, start)
        # the next feed or event comes one reading later, as it would on the rig
        self.increment_perf_now(last - start + 0.012)
        assert self.switch.is_engaged is closed

    def start_trial(self):
        self.mock_pose_response(pellet_seen=True)
        self.start_trial_in_tunnel(set_recording_status=True)

    def engage_clamp(self):
        self.start_trial()
        self.headbar_pressure.is_engaged = True
        self.mock_pellet_ack(until_none=True)
        assert self.system_machine.auto_clamp_in_progress

    def reengage_clamp(self):
        self.headbar_pressure.is_engaged = False
        self.headbar_pressure.is_engaged = True
        assert self.system_machine.auto_clamp_in_progress

    def drop_weight_until(self, condition):
        for _ in range(100):
            if condition():
                return
            self.increment_perf_now(0.25)
            self.load_cell.update(self.load_cell.config.weight_inactive_threshold - 1, time.time(),
                                  int(self.get_current_perf_now() * 1e9))
        pytest.fail("condition never reached")

    def start_leaving(self):
        """The weight dropped, but the load cell still holds its engaged state."""
        self.drop_weight_until(lambda: self.load_cell._p_start_inactive is not None)
        assert self.load_cell.is_engaged

    def finish_leaving(self):
        self.drop_weight_until(lambda: not self.load_cell.is_engaged)

    def test_exit_while_clamped(self, machine):
        alarm = self.sensor_analysis.animal_evasion_alarm
        alarm.default_timer_delay = None
        alarm.start()
        self.engage_clamp()
        assert not self.detector.is_engaged
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 1
        assert self.detector.is_engaged
        assert alarm.is_engaged
        assert not machine.auto_clamp_in_progress

    def test_clamp_never_engaged(self, machine):
        self.start_trial()
        assert not machine.auto_clamp_in_progress
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_head_fixation_disabled(self, machine):
        machine.algorithm.head_fixation_enabled = False
        self.start_trial()
        self.headbar_pressure.is_engaged = True
        self.mock_pellet_ack(until_none=True)
        assert not machine.auto_clamp_in_progress
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_exit_after_release(self, machine):
        alarm = self.sensor_analysis.animal_evasion_alarm
        alarm.default_timer_delay = None
        alarm.start()
        self.engage_clamp()
        self.increment_perf_now(1)
        machine._disengage_auto_clamp()
        assert not machine.auto_clamp_in_progress
        self.increment_perf_now(1)
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0
        assert not alarm.is_engaged

    def test_exit_during_release_tone(self, machine):
        machine.algorithm.auto_clamp_release_tone_delay = 1
        self.engage_clamp()
        self.increment_perf_now(1)
        with self.patch_timer("autotrainer.behavior.system_machine._auto_clamp_release_timer"):
            machine._disengage_auto_clamp()
            assert machine.auto_clamp_in_progress
            assert machine.auto_clamp_disengage_in_progress
            self.increment_perf_now(0.5)
            self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_exit_during_reduced_intensity(self, machine):
        machine.algorithm.head_clamp_config.prerelease_duration = 5
        self.engage_clamp()
        self.increment_perf_now(1)
        with self.patch_timer("autotrainer.behavior.system_machine._auto_clamp_release_timer"):
            machine._disengage_auto_clamp()
            assert machine.auto_clamp_in_progress
            assert machine.auto_clamp_disengage_in_progress
            self.increment_perf_now(0.5)
            self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_exit_after_head_fixation_turned_off(self, machine):
        self.engage_clamp()
        self.increment_perf_now(1)
        machine.algorithm.head_fixation_enabled = False
        self.increment_perf_now(1)
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_exit_after_engagement_forgotten(self, machine):
        self.engage_clamp()
        machine.forget_auto_clamp_engagement()
        assert machine.auto_clamp_in_progress
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_exit_during_intertrial(self, machine):
        algo = machine.algorithm
        algo.intertrial_enabled = True
        self.engage_clamp()
        algo.update_mouse_seen(True)
        with self.mock_analysis():
            algo.end_capture_trial(reason=RecordingEndingReason.PELLET_LOADING)
            assert machine.state == SystemState.intertrial
            assert machine.auto_clamp_in_progress
            self.exit_tunnel()
            assert self.detector.self_disengage_count == 1
        assert self.detector.self_disengage_count == 1

    def test_release_inside_hold_period(self, machine):
        self.engage_clamp()
        self.start_leaving()
        machine._disengage_auto_clamp()
        assert not machine.auto_clamp_in_progress
        self.finish_leaving()
        assert self.detector.self_disengage_count == 1

    def test_reengagement_inside_hold_period(self, machine):
        machine.algorithm.head_clamp_config.before_reengage_delay = 0
        self.engage_clamp()
        self.start_leaving()
        machine._disengage_auto_clamp()
        self.increment_perf_now(0.25)
        self.reengage_clamp()
        self.finish_leaving()
        assert self.detector.self_disengage_count == 1

    def test_left_between_release_and_reengagement(self, machine):
        machine.algorithm.head_clamp_config.before_reengage_delay = 0
        self.engage_clamp()
        self.increment_perf_now(1)
        machine._disengage_auto_clamp()
        self.start_leaving()
        self.increment_perf_now(0.25)
        self.reengage_clamp()
        self.finish_leaving()
        assert self.detector.self_disengage_count == 0

    def test_exit_reported_when_state_is_already_cage(self, machine):
        self.engage_clamp()
        machine.state = SystemState.cage
        self.load_cell.is_engaged = False
        assert self.detector.self_disengage_count == 1

    def test_failure_does_not_prevent_exit(self, machine, monkeypatch, caplog):
        self.engage_clamp()
        monkeypatch.setattr(self.detector, "on_tunnel_exit", mock.MagicMock(side_effect=RuntimeError("faked")))
        self.exit_tunnel()
        assert "failed reporting tunnel exit to the self-disengage detector: faked" in caplog.text
        assert not machine.auto_clamp_in_progress
        assert machine.state == SystemState.cage
        assert self.has_api_event(ApiEventKind.tunnelExit)

    def engage_qualified_clamp(self):
        self.engage_clamp()
        self.set_switch(True)

    def engage_clamp_with_switch_closed(self):
        self.start_trial()
        self.set_switch(True)
        self.headbar_pressure.is_engaged = True
        self.mock_pellet_ack(until_none=True)
        assert self.system_machine.auto_clamp_in_progress

    def test_switch_opening_counts_while_load_cell_engaged(self, machine):
        alarm = self.sensor_analysis.animal_evasion_alarm
        alarm.default_timer_delay = None
        alarm.start()
        self.set_switch(False)
        self.engage_qualified_clamp()
        self.set_switch(False)
        assert self.detector.self_disengage_count == 1
        assert self.detector.is_engaged
        assert alarm.is_engaged
        assert self.load_cell.is_engaged
        assert machine.auto_clamp_in_progress
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 1

    def test_load_cell_exit_not_counted_while_switch_closed(self, machine, caplog):
        self.set_switch(False)
        self.engage_qualified_clamp()
        with caplog.at_level(logging.WARNING):
            self.exit_tunnel()
        assert self.detector.self_disengage_count == 0
        assert "not counted as a break-free" in caplog.text
        assert not machine.auto_clamp_in_progress

    def test_switch_opening_after_release_not_counted(self, machine):
        self.set_switch(False)
        self.engage_qualified_clamp()
        self.increment_perf_now(1)
        machine._disengage_auto_clamp()
        self.increment_perf_now(0.5)
        self.set_switch(False)
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_switch_closed_before_clamp_qualifies(self, machine):
        self.set_switch(False)
        self.engage_clamp_with_switch_closed()
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0

    def test_switch_stuck_closed_uses_load_cell(self, machine):
        self.set_switch(True)
        self.engage_clamp()
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 1

    def test_switch_not_reopened_uses_load_cell_on_next_engagement(self, machine):
        machine.algorithm.head_clamp_config.before_reengage_delay = 0
        self.set_switch(False)
        self.engage_clamp_with_switch_closed()
        self.increment_perf_now(1)
        machine._disengage_auto_clamp()
        self.increment_perf_now(1)
        self.reengage_clamp()
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 1

    def test_switch_reopened_qualifies_next_engagement(self, machine):
        machine.algorithm.head_clamp_config.before_reengage_delay = 0
        self.set_switch(False)
        self.engage_clamp_with_switch_closed()
        self.increment_perf_now(1)
        machine._disengage_auto_clamp()
        self.increment_perf_now(1)
        self.set_switch(False)
        self.set_switch(True)
        self.reengage_clamp()
        self.exit_tunnel()
        assert self.detector.self_disengage_count == 0
