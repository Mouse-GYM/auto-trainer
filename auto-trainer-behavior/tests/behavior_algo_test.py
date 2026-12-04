
import math
import queue
import threading
import time
from datetime import timedelta
from unittest import mock

import numpy

from autotrainer.api import ApiEventKind
from autotrainer.behavior import BehaviorAlgorithm, SystemState, behavior_algorithm
from autotrainer.core.diamond_triangle_config import DiamondTriangleOffsetConfig
from autotrainer.behavior.behavior_algorithm import BehaviorAlgoStatus
from autotrainer.core.interfaces import CoverServoStatus
from autotrainer.behavior.pellet import PelletState
from autotrainer.core import BehaviorConfiguration, Offset3DTuple, ProjectInfo
from autotrainer.core.capture import CaptureProcessStatus
from autotrainer.core.testing import increase_simulate_perf_now, AlmostEqualFloat, get_api_event_context, \
    has_api_event_kind

import pytest


class SomeError(RuntimeError):
    """Only a specific exception"""


@pytest.fixture
def algo(monkeypatch, mock_get_perf_now, project_info) -> BehaviorAlgorithm:
    del mock_get_perf_now  # used for its side effect
    monkeypatch.setattr(BehaviorAlgorithm, "_no_handler_thread", True)
    assert BehaviorAlgorithm._no_handler_thread is True
    algo = BehaviorAlgorithm(project_info=project_info)
    algo.active_config.pellet_delivery.pellet_send_wait_delay = 0
    algo.pellet_delivery_enabled = algo.pellet_cover_enabled = True
    algo.status = BehaviorAlgoStatus.ANIMAL_IN_TRAINING
    return algo
    # in case need cleanup


def test_project_info(algo):
    prj = algo.project
    new_prj = ProjectInfo()
    algo.project = new_prj
    assert prj != algo.project
    assert algo.project is new_prj


def test_auto_clamp_release_tone_freq(algo):
    prev = algo.auto_clamp_release_tone_freq
    assert prev \
            == algo.auto_clamp_release_tone_freq \
            == algo.head_clamp_config.auto_clamp_release_tone_freq \
            == algo.active_config.head_clamp.auto_clamp_release_tone_freq
    algo.auto_clamp_release_tone_freq += 42
    assert prev + 42 \
           == algo.auto_clamp_release_tone_freq \
           == algo.head_clamp_config.auto_clamp_release_tone_freq \
           == algo.active_config.head_clamp.auto_clamp_release_tone_freq


def test_cover_servo_status(algo):
    assert algo.cover_servo_status is CoverServoStatus.OK
    assert not algo.cover_servo_status.is_error
    algo.cover_servo_status = CoverServoStatus.COVER_POSITION_ERROR
    assert algo.cover_servo_status.is_error


def test_diamond_triangle_seen(algo):
    assert math.isinf(algo.triangle_last_seen) and algo.triangle_last_seen < 0
    assert algo.diamond_recently_seen is False
    assert algo.triangle_recently_seen is False
    assert algo.pellet_recently_seen is False


def test_triangle_pellet_offset(algo):
    assert algo.triangle_pellet_offset == Offset3DTuple(math.nan, math.nan, math.nan)
    o3d = algo.triangle_pellet_offset = Offset3DTuple(1, 1, 1)
    assert algo.triangle_pellet_offset == o3d


def test_triangle_pellet_diff_too_far_threshold(algo):
    prev = algo.triangle_pellet_diff_too_far_threshold
    assert prev \
            == algo.triangle_pellet_diff_too_far_threshold \
            == algo.pellet_delivery_config.triangle_pellet_diff_too_far_threshold \
            == algo.active_config.pellet_delivery.triangle_pellet_diff_too_far_threshold
    algo.triangle_pellet_diff_too_far_threshold += 5
    assert prev + 5 \
           == algo.triangle_pellet_diff_too_far_threshold \
           == algo.pellet_delivery_config.triangle_pellet_diff_too_far_threshold \
           == algo.active_config.pellet_delivery.triangle_pellet_diff_too_far_threshold


def test_pellet_delivery_enabled(algo):
    prev = algo.pellet_delivery_enabled
    assert prev == algo.pellet_delivery_enabled == algo.pellet_delivery_config.is_enabled == algo.active_config.pellet_delivery.is_enabled
    algo.pellet_delivery_enabled = not algo.pellet_delivery_enabled
    assert not prev == algo.pellet_delivery_enabled == algo.pellet_delivery_config.is_enabled == algo.active_config.pellet_delivery.is_enabled


def test_pellet_missing_time(algo):
    prev = algo.pellet_missing_time
    assert prev \
           == algo.pellet_missing_time \
           == algo.pellet_delivery_config.max_pellet_missing_seconds \
           == algo.active_config.pellet_delivery.max_pellet_missing_seconds
    algo.pellet_missing_time += 5
    assert prev + 5 \
           == algo.pellet_missing_time \
           == algo.pellet_delivery_config.max_pellet_missing_seconds \
           == algo.active_config.pellet_delivery.max_pellet_missing_seconds


def test_auto_clamp_intensity(algo):
    prev = algo.auto_clamp_intensity
    assert prev \
           == algo.auto_clamp_intensity \
           == algo.head_clamp_config.auto_clamp_intensity \
           == algo.active_config.head_clamp.auto_clamp_intensity
    algo.auto_clamp_intensity += 5
    assert prev + 5 \
           == algo.auto_clamp_intensity \
           == algo.head_clamp_config.auto_clamp_intensity \
           == algo.active_config.head_clamp.auto_clamp_intensity


def test_auto_clamp_before_reengage_delay(algo):
    prev = algo.auto_clamp_before_reengage_delay
    algo.auto_clamp_before_reengage_delay += 5
    assert prev + 5 == algo.auto_clamp_before_reengage_delay == algo.active_config.head_clamp.before_reengage_delay


def test_default_diamond_triangle_offset_config_path(algo):
    assert algo.diamond_triangle_offset_config_path == DiamondTriangleOffsetConfig.DEFAULT_CONFIG_PATH


def test_pellet_uncover_y_dcs(algo):
    prev = algo.pellet_uncover_y_dcs
    assert prev == algo.active_config.pellet_uncover.min_y_dcs
    algo.pellet_uncover_y_dcs += 5
    assert prev + 5 == algo.pellet_uncover_y_dcs == algo.active_config.pellet_uncover.min_y_dcs


def test_use_triangle_pellet_distance_too_far(algo):
    prev = algo.use_triangle_pellet_distance_too_far
    assert prev \
           == algo.use_triangle_pellet_distance_too_far \
           == algo.active_config.pellet_delivery.use_triangle_pellet_distance_too_far \
           == algo.pellet_delivery_config.use_triangle_pellet_distance_too_far
    algo.use_triangle_pellet_distance_too_far = not prev
    assert not prev \
           == algo.use_triangle_pellet_distance_too_far \
           == algo.active_config.pellet_delivery.use_triangle_pellet_distance_too_far \
           == algo.pellet_delivery_config.use_triangle_pellet_distance_too_far


def test_triangle_pellet_expected_distance(algo):
    prev = algo.triangle_pellet_expected_distance
    assert prev \
           == algo.triangle_pellet_expected_distance \
           == algo.active_config.pellet_delivery.triangle_pellet_expected_distance \
           == algo.pellet_delivery_config.triangle_pellet_expected_distance
    algo.triangle_pellet_expected_distance += 5
    assert prev + 5 \
               == algo.triangle_pellet_expected_distance \
               == algo.active_config.pellet_delivery.triangle_pellet_expected_distance \
               == algo.pellet_delivery_config.triangle_pellet_expected_distance


def test_capture_status(algo):
    cs = algo.capture_status
    assert cs == CaptureProcessStatus.UNKNOWN
    algo.capture_status = CaptureProcessStatus.RUNNING
    assert algo.capture_status == CaptureProcessStatus.RUNNING


def test_set_put_func_call_mode(algo):

    def record_sync_call_mode(result):
        result.append(getattr(algo._thread_locals, "sync_call_mode"))

    result = []
    prev = getattr(algo._thread_locals, "sync_call_mode", None)
    with algo.set_put_func_call_mode(False):
        algo.put_func_call(record_sync_call_mode, (result,), None)
        assert result[-1] is False
        #
        with algo.set_put_func_call_mode(True):
            algo.put_func_call(record_sync_call_mode, (result,), None)
            assert result[-1] is True
        #
        algo.put_func_call(record_sync_call_mode, (result,), None)
        assert result[-1] is False
    #
    algo.put_func_call(record_sync_call_mode, (result,), None)
    assert prev is result[-1]


@pytest.mark.parametrize("count", [5, 10])
def test_reset_config(algo, count):
    algo.reset_configuration()
    config = BehaviorConfiguration()
    config.head_clamp.auto_clamp_release_load_count = count
    algo.load_configuration(config)
    assert algo.auto_clamp_release_load_count == count
    algo.auto_clamp_release_load_count = 2 * count
    algo.reset_configuration()
    assert algo.auto_clamp_release_load_count == count


def test_start_twice_trial_fails(algo):
    assert algo.is_in_trial_capture is False
    assert algo.start_trial_capture(reason="manual") is True
    assert algo.is_in_trial_capture is True
    assert algo.start_trial_capture(reason="manual") is False
    assert algo.is_in_trial_capture is True


def test_end_trial_if_not_running_fails(algo):
    assert algo.is_in_trial_capture is False
    assert algo.end_capture_trial() is False
    assert algo.is_in_trial_capture is False


def test_delivery_basic(algo):
    algo.pellet_delivery_enabled = False
    assert algo.can_load_pellet() is False
    assert algo.can_send_pellet() is False
    #
    assert algo.can_release_pellet() is False
    assert algo.can_cover_pellet() is False
    for pellet_state in list(PelletState):
        assert algo.can_retract_pellet(pellet_state=pellet_state) is False
    #
    algo.pellet_delivery_enabled = True
    #
    assert algo.can_send_pellet() is False
    assert algo.can_load_pellet() is False

    # still same for retract:
    assert algo.can_retract_pellet(pellet_state=PelletState.retract) is False, "don't repeat move_retract !"
    for pellet_state in set(PelletState) - {PelletState.retract}:
        assert algo.can_retract_pellet(pellet_state=pellet_state) is True

    algo.update_triangle_seen(True)
    assert algo.can_load_pellet() is True
    assert algo.can_send_pellet() is False
    #
    assert algo.can_release_pellet() is False
    assert algo.can_cover_pellet() is True
    #
    algo.pellet_cover_enabled = False
    assert algo.can_release_pellet() is True
    assert algo.can_cover_pellet() is False
    #
    algo.active_config.pellet_delivery.pellet_send_wait_delay = 1
    algo.capture_status = CaptureProcessStatus.RUNNING
    algo.start_trial_capture(reason="manual")
    assert algo.can_send_pellet() is False
    algo.capture_status = CaptureProcessStatus.RECORDING
    assert algo.can_send_pellet() is False
    increase_simulate_perf_now(algo.active_config.pellet_delivery.pellet_send_wait_delay)
    assert algo.can_send_pellet() is True


def test_can_send_load_pellet_retract_disabled(algo):
    cfg = algo.active_config.pellet_delivery
    cfg.is_enabled = True
    cfg.retract_enabled = False
    assert algo.pellet_recently_seen is False
    assert algo.can_load_pellet() is False
    algo.update_triangle_seen(True)
    assert algo.can_load_pellet() is True
    algo.system_state = SystemState.intertrial
    assert algo.can_load_pellet() is False
    assert algo.can_retract_pellet(pellet_state=PelletState.retract) is False
    for pellet_state in set(PelletState) - {PelletState.retract}:
        assert algo.can_retract_pellet(pellet_state=pellet_state) is True
    #
    for system_state in list(SystemState):
        algo.system_state = system_state
        assert algo.can_send_pellet() is False
    algo.update_pellet_seen(True)
    assert algo.pellet_recently_seen is True
    algo.system_state = SystemState.intertrial
    assert algo.can_send_pellet() is False
    for system_state in {SystemState.cage, SystemState.tunnel}:
        algo.system_state = system_state
        assert algo.can_send_pellet() is True
    algo.start_trial_capture()
    assert algo.is_in_trial_capture
    # algo.active_config.head_clamp.enabled = True
    # need be set on algo itself :
    algo.head_fixation_enabled = True
    algo.active_config.head_clamp.wait_engaged_before_send_pellet = True
    cfg.retract_enabled = False
    assert algo.can_send_pellet() is True
    cfg.retract_enabled = True
    assert algo.can_send_pellet() is False
    assert algo.can_retract_pellet(pellet_state=PelletState.monitoring) is True
    algo.autoclamp_in_progress = True
    assert algo.can_send_pellet() is True
    assert algo.can_retract_pellet(pellet_state=PelletState.monitoring) is False
    #
    algo.head_fixation_enabled = False
    algo.record_prebuffer_duration = 5
    assert algo.can_send_pellet() is False
    algo.set_capture_status(CaptureProcessStatus.RECORDING)
    assert algo.can_send_pellet() is False
    increase_simulate_perf_now(algo.record_prebuffer_duration)
    assert algo.can_send_pellet() is True
    cfg.pellet_send_wait_delay = 3
    assert algo.can_send_pellet() is False
    increase_simulate_perf_now(cfg.pellet_send_wait_delay)
    assert algo.can_send_pellet() is True


@pytest.mark.parametrize("enabled", (False, True))
def test_can_perform_intertrial_analysis(algo, enabled):
    assert algo.can_perform_intertrial_analysis() is False
    algo.update_mouse_seen(True)
    assert algo.can_perform_intertrial_analysis() is False
    algo.start_trial_capture()
    assert algo.can_perform_intertrial_analysis() is False
    algo.update_mouse_seen(True)
    algo.active_config.pellet_delivery.is_intertrial_analysis_enabled = enabled
    assert algo.can_perform_intertrial_analysis() is enabled


@pytest.mark.parametrize("minimum_duration", (1, 5))
def test_too_short_trial_end_capture_is_delayed(algo, minimum_duration):
    algo.start_trial_capture()
    minimum_duration = AlmostEqualFloat(minimum_duration)
    algo.trial_minimum_duration = minimum_duration
    assert algo.is_in_trial_capture
    with mock.patch.object(behavior_algorithm, "make_daemon_timer") as m_make_timer:
        algo.end_capture_trial(reason="manual")
    assert algo.is_in_trial_capture
    assert m_make_timer.return_value.start.call_args_list == [mock.call()]
    assert m_make_timer.call_args.args[0] == minimum_duration
    func = m_make_timer.call_args.args[1]
    increase_simulate_perf_now(minimum_duration)
    func()
    assert not algo.is_in_trial_capture


def test_algo_paused(algo):
    algo.algo_paused = True
    assert algo.start_trial_capture() is False
    assert algo.can_send_pellet() is False
    assert algo.can_release_pellet() is False
    assert algo.can_cover_pellet() is False
    assert algo.can_load_pellet() is False
    for pellet_state in list(PelletState):
        assert algo.can_retract_pellet(pellet_state=pellet_state) is False
    algo.algo_paused = False
    assert algo.can_send_pellet() is False
    assert algo.can_cover_pellet() is True
    assert algo.triangle_recently_seen is False
    assert algo.can_load_pellet() is False  # given not triangle recently seen
    algo.update_triangle_seen(True)
    assert algo.triangle_recently_seen is True
    assert algo.can_load_pellet() is True  # given triangle recently seen
    assert algo.pellet_recently_seen is False  # but not pellet


def test_pellets_consumed_posts_count_change_events(mock_event_manager, algo):
    algo.increase_pellets_consumed(2)
    total = get_api_event_context(ApiEventKind.pelletConsumedCountChanged)
    assert total is not None
    assert total == {"change": 2, "count": algo.pellet_consumed_total}
    assert list(total) == ["change", "count"]
    day = get_api_event_context(ApiEventKind.dayPelletConsumedCountChanged)
    assert day is not None
    assert day == {"change": 2, "count": algo.pellet_consumed_day}
    assert list(day) == ["change", "count"]


def test_algo_paused_posts_pause_and_resume(mock_event_manager, algo):
    algo.algo_paused = True
    algo.algo_paused = False
    assert has_api_event_kind(ApiEventKind.algorithmPause)
    assert has_api_event_kind(ApiEventKind.algorithmResume)
    assert get_api_event_context(ApiEventKind.algorithmPause) is None
    assert get_api_event_context(ApiEventKind.algorithmResume) is None


def test_start_trial_with_invalid_project(algo, caplog):
    algo.project = ProjectInfo()
    assert algo.start_trial_capture() is False
    assert "refusing start trial when project not valid" in caplog.text


def test_diamond_triangle_drift(algo):
    algo.diamond_triangle_config = DiamondTriangleOffsetConfig(
        used_position=Offset3DTuple(1, 2, 3),
        measured_offset=Offset3DTuple(3, 30, -8),
        version=DiamondTriangleOffsetConfig.current_config_version,
    )
    o1 = Offset3DTuple(0.5, 1, -1)
    p1 = Offset3DTuple(8, 6, 5)
    assert algo.get_diamond_triangle_drifts() is None
    algo.handle_diamond_triangle_offset(o1, p1)
    d1 = algo.get_diamond_triangle_drifts()
    assert d1 is not None
    algo.handle_diamond_triangle_offset(o1, p1)
    d1 = algo.get_diamond_triangle_drifts()
    d2 = algo.get_diamond_triangle_drifts()
    assert d1 == d2
    algo.get_diamond_triangle_drifts(reset=True)
    assert algo.get_diamond_triangle_drifts() is None


def test_cover_pellet_offset(algo):
    o1 = Offset3DTuple(1, 2, 3)
    o2 = Offset3DTuple(3, 4, 5)
    algo.handle_cover_pellet_offset(o1)
    algo.handle_cover_pellet_offset(o2)
    # todo: continue...


def test_release_pellet_offset(algo):
    o1 = Offset3DTuple(1, 2, 3)
    o2 = Offset3DTuple(3, 4, 5)
    algo.handle_release_pellet_offset(o1)
    algo.handle_release_pellet_offset(o2)
    # todo: continue...


@pytest.mark.parametrize("use_dist_too_far", [False, True])
@pytest.mark.parametrize("bad_dist", [0, math.inf, None])  # 0 == too close, inf == far too far
def test_can_load_when_pellet_triangle_too_far(algo, use_dist_too_far, bad_dist):
    algo.pellet_delivery_enabled = True
    algo.pellet_cover_enabled = False
    #
    algo.use_triangle_pellet_distance_too_far = use_dist_too_far
    if bad_dist is None:
        bad_dist = algo.triangle_pellet_expected_distance + algo.triangle_pellet_diff_too_far_threshold
    #
    correct_offset = Offset3DTuple(0, 0, algo.triangle_pellet_expected_distance)
    assert numpy.isclose(correct_offset.distance, algo.triangle_pellet_expected_distance)
    #
    algo.update_triangle_seen(True)
    algo.update_pellet_seen(True)
    #
    algo.triangle_pellet_offset = correct_offset
    assert algo.is_triangle_pellet_distance_too_far() is False
    #
    algo.triangle_pellet_offset = Offset3DTuple(0, 0, bad_dist)
    assert algo.is_triangle_pellet_distance_too_far() is True

    assert algo.can_load_pellet(pellet_state=PelletState.retract) is False
    assert algo.can_load_pellet(pellet_state=PelletState.loading) is False
    assert algo.can_load_pellet(pellet_state=PelletState.home) is False
    assert algo.can_load_pellet(pellet_state=PelletState.sending) is False
    # but:
    assert algo.can_load_pellet(pellet_state=PelletState.monitoring) is use_dist_too_far
    #
    algo.triangle_pellet_offset = correct_offset
    assert algo.is_triangle_pellet_distance_too_far() is False
    assert algo.can_load_pellet(pellet_state=PelletState.monitoring) is False


def test_handle_diamond_triangle_offset_without_config(algo):
    assert algo.diamond_triangle_drift_data_points_size == 0
    algo.handle_diamond_triangle_offset(Offset3DTuple(0, 0, 0), Offset3DTuple(0, 0, 0))
    assert algo.diamond_triangle_drift_data_points_size == 0


@pytest.mark.parametrize("count_name", (
    'pellets_presented_day',
    'pellet_reaches_day',
    'pellet_consumed_day',
    'successful_reaches_day',
))
def test_new_day_reset_daily_counts_when_accessed(algo, count_name):
    cur_day = algo._pellet_counts_day_date
    with mock.patch.object(behavior_algorithm, "date") as m_date:
        # ensure same to start with:
        m_date.today.return_value = cur_day
        cur_count = getattr(algo, count_name)
        new_count = cur_count + 5
        setattr(algo, count_name, new_count)
        assert getattr(algo, count_name) == new_count
        another_day = cur_day + timedelta(days=2)
        m_date.today.return_value = another_day
        after_count = getattr(algo, count_name)
        assert after_count == 0


class TestBehaviorAlgoWithHandlerThread:

    @pytest.fixture
    def algo(self, monkeypatch, mock_get_perf_now, project_info) -> BehaviorAlgorithm:
        assert (
            behavior_algorithm._DEFAULT_ALGO_HANDLER_THREAD_CALL_SYNC_WAIT_MODE is True
        ), "we rely on this one"
        del mock_get_perf_now  # used for its side effect
        monkeypatch.setattr(BehaviorAlgorithm, "_no_handler_thread", False)  # double ensure
        algo = BehaviorAlgorithm(project_info=project_info)
        try:
            yield algo
        finally:
            algo.close_algorithm_handler()

    def test_default_put_wait(self, algo):
        func1_done = threading.Event()
        def func1():
            time.sleep(0.15)
            func1_done.set()
        algo.put_func_call(func1)
        assert func1_done.is_set()

    def test_error_in_func_does_not_kill_handler(self, algo):
        def func1():
            raise RuntimeError("FOOBAR")
        algo.put_func_call(func1)
        func2_done = threading.Event()
        def func2():
            func2_done.set()
        algo.put_func_call(func2)
        assert func2_done.is_set()

    def test_reentrant_default_after(self, algo):
        outer_event = threading.Event()
        inner_event = threading.Event()
        def func1():
            def inner_func1():
                outer_event.wait(2)
                inner_event.set()
            algo.put_func_call(inner_func1)
        algo.put_func_call(func1)
        assert not inner_event.is_set()
        outer_event.set()
        assert inner_event.wait(1) is True

    def test_set_allow_reentrant(self, algo):
        inner_event = threading.Event()
        def func1():
            def inner_func1():
                inner_event.set()
            with algo.set_allow_reentrant(True):
                algo.put_func_call(inner_func1)
        algo.put_func_call(func1)
        assert inner_event.is_set()

    def test_set_sync_call_mode(self, algo):
        inner_event = threading.Event()
        def func1():
            inner_event.wait(0.15)
            inner_event.set()

        with algo.set_put_func_call_mode(wait=False):
            algo.put_func_call(func1)
        assert not inner_event.is_set()
        assert inner_event.wait(1) is True

    @pytest.mark.parametrize("enabled", [False, True])
    def test_set_force_wait(self, algo, enabled):
        wait_dur = 0.25
        seen_force_wait = None

        @algo.relay_func(wait=not enabled)
        def foobar():
            time.sleep(wait_dur)

        algo.foobar = foobar
        unique = object()
        before_force_wait = getattr(algo._thread_locals, "force_wait", unique)
        assert before_force_wait is unique
        with algo.set_force_wait_mode(enabled):
            seen_force_wait = getattr(algo._thread_locals, "force_wait", unique)
            p_before = time.perf_counter()
            algo.foobar()
            p_after = time.perf_counter()
        after_force_wait = getattr(algo._thread_locals, "force_wait", unique)
        assert seen_force_wait is enabled
        assert after_force_wait is unique
        duration = p_after - p_before
        if enabled:
            assert duration >= wait_dur
        else:
            assert duration < 0.02, ("unless test runner overloaded, "
                                     "without wait the duration should be almost 0")

    def test_put_func_with_queue_full_raises(self, algo, request):
        th_q_ = algo._handler_thread_queue
        assert th_q_ is not None
        algo_queue = th_q_[1]
        def void():
            pass
        entered = threading.Event()
        finished = threading.Event()
        request.addfinalizer(finished.set)
        def func1():
            entered.set()
            finished.wait(42)
        algo.put_func_call(func1, wait=False)
        assert entered.wait(1)
        # we are able to put without wait up to queue maxsize:
        for _ in range(algo_queue.maxsize):
            algo.put_func_call(void, wait=False, put_timeout=0)
        # then it raises:
        with pytest.raises(queue.Full):
            algo.put_func_call(void, wait=False, put_timeout=0)


class TestBehaviorAlgoWithoutHandlerThread:

    # this is essencientialy checking that without handler thread has same "characteristcs" than with,
    # for the allow_reentrant

    def test_set_allow_reentrant(self, algo):
        TestBehaviorAlgoWithHandlerThread.test_set_allow_reentrant(self, algo)

    def test_without_allow_reentrant_execute_after(self, algo):
        # cannot use:
        # TestBehaviorAlgoWithHandlerThread.test_reentrant_default_after(self, algo)

        # need custom one:
        inner1_t = None
        inner2_t = None
        inner3_t = None
        after_inner2 = None
        def func1():
            nonlocal inner1_t
            inner1_t = time.perf_counter()
            def inner_func1():
                nonlocal inner2_t, after_inner2
                inner2_t = time.perf_counter()
                def inner_func2():
                    nonlocal inner3_t
                    time.sleep(0.1)
                    inner3_t = time.perf_counter()
                algo.put_func_call(inner_func2)
                after_inner2 = time.perf_counter()
            algo.put_func_call(inner_func1)
        algo.put_func_call(func1)
        assert all(map(math.isfinite, (inner1_t, inner2_t, inner3_t, after_inner2)))
        assert inner1_t < inner2_t < after_inner2 < inner3_t

    def test_with_allow_reentrant_not_execute_after(self, algo):
        inner1_t = None
        inner2_t = None
        inner3_t = None
        after_inner2_t = None
        inner1_evt = threading.Event()
        inner2_evt = threading.Event()
        inner3_evt = threading.Event()
        def func1():
            nonlocal inner1_t
            inner1_t = time.perf_counter()
            def inner_func1():
                nonlocal inner2_t, after_inner2_t
                inner2_t = time.perf_counter()
                def inner_func2():
                    nonlocal inner3_t
                    time.sleep(0.1)
                    inner3_t = time.perf_counter()
                    inner3_evt.set()
                with algo.set_allow_reentrant(True):
                    algo.put_func_call(inner_func2)
                after_inner2_t = time.perf_counter()
                inner2_evt.set()
            algo.put_func_call(inner_func1)
            inner1_evt.set()
        algo.put_func_call(func1)
        # order does not matter:
        inner1_evt.wait()
        inner2_evt.wait()
        inner3_evt.wait()
        # then:
        assert all(map(math.isfinite, (inner1_t, inner2_t, inner3_t, after_inner2_t)))
        assert inner1_t < inner2_t < inner3_t < after_inner2_t

    def test_error_in_func_raise_to_caller(self, algo):
        def func():
            raise SomeError
        with pytest.raises(SomeError):
            algo.put_func_call(func)

    def test_error_in_reentrant_func_raise_to_caller(self, algo):
        def func():
            def inner():
                raise SomeError
            algo.put_func_call(inner)
        with pytest.raises(SomeError):
            algo.put_func_call(func)
