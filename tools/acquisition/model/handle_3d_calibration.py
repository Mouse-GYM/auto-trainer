import collections
import os
import time
import dataclasses
from typing import Dict, Any, Optional, List, Callable, Tuple
from pathlib import Path

from autotrainer.core import (
    Offset3DTuple,
    get_verbose_logger,
    ProjectInterval,
    get_perf_now,
)
from autotrainer.inference import calibration_FLIR
from autotrainer.video import VideoRecordMode
from autotrainer.core.capture import CaptureProcessStatus

from tools.acquisition.model.app_model import AppModel
from tools.acquisition.model.video_capture_model import VideoCaptureModel

logger = get_verbose_logger(__name__)


SCALE_MOTOR_COORDS = float(os.getenv("AUTOTRAINER_3D_CALIB_SCALE_MOTOR_COORDS", "1"))
# optional to scale down motor coords during move. use 0.5 for instance.

RECORD_CLOSE_TIMEOUT = 60  # seconds, for the cameras video record threads to write all queued frames.
MIN_GOOD_PAIRS = 10  # fewer good checkerboard pairs (both cameras) fails the processing.


class Calibration3dCancelled(Exception):
    pass

x, y, z = 'xyz'

start = (
    (x, -9.4),
    (y, 10.0),
    (z, -35.0),
)

moves = [
    (z, -30.0),
    (x, -5.0),
    (y, 15.0),
    (z, -35.0),
    (x, -1.0),
    (z, -27.0),
    (x, -9.0),
    (y, 20.0),
    (z, -35.0),
    (x, 0.0),
    (z, -25.0),
    (y, 25.0),
    (x, -9.0),
    (z, -35.0),
    (z, -30.0),
    (x, 5.0),
    (z, -25.0),
    (y, 30.0),
    (x, -7.0),
    (z, -35.0),
    (z, -27.0),
    (y, 35.0),
    (x, 10.0),
    (z, -22.0),
    (x, -5.0),
    # move through center:
    (z, -27.0),
    (x, -3.0),
    (y, 30.0),
    (z, -30.0),
    (x, -5.0),
    (y, 25.0),
    (z, -30.0),
    (x, -9.0),
    (y, 20.0),
    (z, -35.0),
    (y, 15.0),
]


# start = [
#     (x, -11.7),
#     (y, 38.5),
#     (z, -1.9),
# ]
#
#
# moves = [
#     (x, 0),
#     (z, -4),
#     (x, -11.7),
#     (z, -1.9),
# ]


default_params = dict(
    vbin=1,
    hbin=1,
    width=int(os.getenv("AUTOTRAINER_3D_CALIB_WIDTH", "1440")),
    height=int(os.getenv("AUTOTRAINER_3D_CALIB_HEIGHT", "1080")),
    exposure=4500,
    fps=float(os.getenv("AUTOTRAINER_3D_CALIB_FPS", "40")),
    # primary=cam is left,
    offsetx=0,
    offsety=0,
    # gain=1,
    # gamma: 0.7
)
# for a calibration with ambient (room) light instead of the IR one: ~10x the light of default_params
# (exposure 4.5 ms, camera default gain 1 dB): 20 ms still allows 40 fps and limits the motion blur, + 7 dB gain.
ambient_params = dict(
    default_params,
    exposure=float(os.getenv("AUTOTRAINER_3D_CALIB_AMBIENT_EXPOSURE", "20000")),
    gain=float(os.getenv("AUTOTRAINER_3D_CALIB_AMBIENT_GAIN", "8")),
)


def process_capture(src_dir, on_frame: Optional[Callable[[int, int, dict], None]] = None) -> dict:
    # Can be set to false while refining other variables
    calibrate = True
    # Of no consequence??
    alpha = 1
    # Threshold for automatic corner-finding quality assessment, between 0 and 1
    quality = 0.925
    # Gamma correction can improve chessboard corner finding
    gamma = 2
    # Number of frames to extract
    num_frames = None
    # Prepare for out-of-plane camera correction
    camera_pos = {
        'camLele': 12.5,
        'camRele': 30,
        'camLazi': -55,
        'camRazi': -5,
    }
    return calibration_FLIR.create_corner_matrix(
        src_dir,
        num_frames=num_frames,
        gamma=gamma,
        camera_pos=camera_pos,
        alpha=alpha,
        quality=quality,
        calibrate=calibrate,
        on_frame=on_frame,
        min_pairs=MIN_GOOD_PAIRS,
    )


def make_3d_calib(
    app_model: AppModel,
    cam_params: Optional[Dict[str, Any]] = None,
    # record_mode: VideoRecordMode = VideoRecordMode.TRIGGER,
    *,
    scale_motor_coords: float = SCALE_MOTOR_COORDS,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[str, int, int], None] = lambda text, value, total: None,  # total=0 for busy
) -> Tuple[Path, dict]:
    """ returns the result dir and the processing stats (see calibration_FLIR.create_corner_matrix) """
    record_mode: VideoRecordMode = VideoRecordMode.TRIGGER  # only working with this one for now,
    scale_motor_coords = min(1, max(0, scale_motor_coords))  # ensure it stays in [0, 1]
    # given/because of bad paths otherwise used by the recording side.
    if cam_params is None:
        cam_params = default_params
    left = app_model.left_camera
    right = app_model.right_camera
    cameras: List[VideoCaptureModel] = []
    # put primary first:
    for camera in (left, right):
        if camera.is_primary:
            cameras.insert(0, camera)
        else:
            cameras.append(camera)
    cams_before_cfg = tuple(camera.save_configuration() for camera in cameras)
    hard = app_model.hardware
    diamond_triangle_cfg = app_model.behavior.algorithm.diamond_triangle_config
    if diamond_triangle_cfg is None:
        raise RuntimeError("Please first calibrate diamond-triangle by starting the acquisition")
    orig_d_to_m = diamond_triangle_cfg.diamond_to_motor
    # diamond_to_motor:
    def d_to_m(v: Offset3DTuple):
        return orig_d_to_m(v) * scale_motor_coords
    # moves:
    def m_x(v):
        return hard.move_x(d_to_m(Offset3DTuple(v, 0, 0)).x)
    def m_y(v):
        return hard.move_y(d_to_m(Offset3DTuple(0, v, 0)).y)
    def m_z(v):
        return hard.move_z(d_to_m(Offset3DTuple(0, 0, v)).z)
    coord2m = {
        x: m_x,
        y: m_y,
        z: m_z,
    }
    #
    project = app_model.make_project_info()
    project.calculate_next_trial_index()
    #
    sess_path = project.get_trial_path()
    logger.info("Using session path: %s", sess_path)
    #
    square_size = 4  # in millimeters
    row_ct = 6
    col_ct = 8
    # If the frames were sampled at a higher resolution than will be used for
    # normal acquisition, this is the x-fold oversampling factor
    oversample = 4
    src_dir = Path(
        calibration_FLIR.make_new_calibration(square_size, row_ct, col_ct, oversample, sess_path.location))

    def check_cancelled():
        if is_cancelled():
            raise Calibration3dCancelled("3D calibration cancelled")

    def wait_cams_capture_status(capture_status: CaptureProcessStatus, timeout: float = 3):
        p_before = get_perf_now()
        p_timeout = p_before + timeout
        for cam in cameras:
            if not cam.wait_for_capture_status(capture_status, timeout=p_timeout - get_perf_now()):
                raise RuntimeError(f"cam={cam.name}: failed to wait for status={capture_status}")
            logger.info("%s: got %s", cam.name, capture_status)

    def prepare():
        logger.notice("Preparing ..")
        on_progress("Preparing: homing", 0, 0)
        check_cancelled()
        #
        logger.info("Connecting to HW ..")
        hard.connect(app_model.message_handler.input_queue)
        tokens = set()
        with hard.wait_pending_command_acked(tokens, timeout=hard.send_home_timeout):
            token = hard.send_home()
            if token is None:
                raise RuntimeError("Failed to send home command")
            tokens.add(token)
        #
        logger.verbose("Setting start position")
        on_progress("Preparing: moving to start position", 0, 0)
        for coord, value in start:
            check_cancelled()
            tokens.clear()
            with hard.wait_pending_command_acked(tokens):
                token = coord2m[coord](value)
                if token is None:
                    raise RuntimeError(f"Failed to execute move: {coord} -> {value}.")
                tokens.add(token)
        #
        check_cancelled()
        on_progress("Preparing: starting cameras", 0, 0)
        for cam, cfg in zip(cameras, cams_before_cfg):
            params = cam_params.copy()
            params["primary"] = cfg.params.get("primary", "off")
            logger.info("Preparing cam %s with params=%s", cam.name, params)
            new_cfg = dataclasses.replace(
                cfg,
                record_mode=record_mode,
                record_prebuffer_duration=0,
                is_enabled=True,
                is_record_enabled=True,
                params=params,
            )
            cam.load_configuration(new_cfg)
            cam.project = project

        #

        for cam in cameras:
            if cam.is_primary:
                logger.info("%s: prepare capture ..", cam.name)
                if not cam.on_prepare_capture():
                    raise RuntimeError(f"{cam.name}.on_prepare_capture() failed")
                if not cam.wait_for_capture_status(CaptureProcessStatus.RUNNING, timeout=hard.config.camera_start_timeout):
                    raise RuntimeError(f"{cam.name} failed to go to RUNNING")

        for cam in cameras:
            if not cam.is_primary:
                logger.info("%s: prepare capture ..", cam.name)
                if not cam.on_prepare_capture():
                    raise RuntimeError(f"{cam.name}.on_prepare_capture() failed")

        wait_cams_capture_status(CaptureProcessStatus.RUNNING, timeout=hard.config.camera_start_timeout)

        for cam in cameras:
            if not cam.is_primary:
                logger.info("%s: capture start ..", cam.name)
                cam.on_capture_start()
        for cam in cameras:
            if cam.is_primary:
                logger.info("%s: capture start ..", cam.name)
                cam.on_capture_start()

        check_cancelled()
        if record_mode == VideoRecordMode.TRIGGER:
            app_model.drain_record_stop_sema()  # ensure only this recording end is waited in run()
            logger.info("Triggering recording")
            for cam in cameras:
                cam.on_trigger_recording(True)

        logger.notice("Waiting RECORDING on cams")
        wait_cams_capture_status(CaptureProcessStatus.RECORDING, 5)

    def run():
        logger.notice("Running 3d calib ..")

        time.sleep(0.05)
        logger.info("Now executing calib moves ..")

        tokens = set()
        # execute each move and wait it's acked before going next
        for idx, (coord, value) in enumerate(moves):
            check_cancelled()  # only between moves: a move already sent still completes
            on_progress(f"Moving: {idx + 1}/{len(moves)}", idx, len(moves))
            logger.verbose("coord-%s -> %s", coord, value)
            tokens.clear()
            with hard.wait_pending_command_acked(tokens):
                key = coord2m[coord](value)
                tokens.add(key)
            time.sleep(0.5)

        logger.success("executed %s moves", len(moves))

        if record_mode == VideoRecordMode.TRIGGER:
            logger.info("Requesting cameras stop recording")
            for cam in reversed(cameras):
                cam.on_trigger_recording(False)
            wait_cams_capture_status(CaptureProcessStatus.RUNNING, 15)
            # RUNNING is set as soon as the end of recording is queued, the video record threads may still
            # be writing queued frames: they would be lost if the cameras are stopped before they finish.
            logger.info("Waiting cameras finish writing their videos")
            on_progress("Finishing videos", 0, 0)
            if not app_model.wait_record_stop_sema(len(cameras), timeout=RECORD_CLOSE_TIMEOUT):
                logger.warning("Not all calibration videos closed in time, some last frames may be missing")

    failed = "miss-execution"
    try:
        prepare()
        run()
    except Calibration3dCancelled as err:
        logger.notice("3d calib cancelled")
        failed = err
    except Exception as err:
        logger.exception("Could not prepare and run 3d calib: %s", err)
        failed = err
    else:
        failed = None
    finally:
        for camera in reversed(cameras):
            logger.info("%s: notify end cam", camera.name)
            camera.on_capture_notify_end()
        for camera in reversed(cameras):
            logger.info("%s: stopping cam", camera.name)
            camera.on_capture_stop()
        hard.disconnect()
        try:
            wait_cams_capture_status(CaptureProcessStatus.TERMINATED, 5)
        except Exception as err:
            logger.warning("Cameras not TERMINATED: %s ; but continuing", err)
        logger.verbose("Resetting cams to previous config")
        for camera, cam_cfg in zip(cameras, cams_before_cfg):
            camera.load_configuration(cam_cfg)

    if failed is not None:
        raise failed

    for camera in cameras:
        vp = Path(project.get_video_path(
            camera.name,
            allow_overwrite=True,
            interval=ProjectInterval.HOUR if record_mode == VideoRecordMode.CONTINUOUS else ProjectInterval.NONE
        )[0])
        target = src_dir.joinpath(f"source_videos/{camera.name}.mp4")
        logger.verbose("%s -> %s", vp.as_posix(), target.as_posix())
        vp.rename(target)

    def on_frame(count, num_frames, stats):
        check_cancelled()
        if count + 1 < num_frames:
            found = ", ".join(f"{cam} {n}" for cam, n in stats['found'].items())
            on_progress(f"Processing frames: {count + 1}/{num_frames}\n"
                        f"corners found: {found}\ngood pairs kept: {stats['pairs']}", count, num_frames)
        else:  # last frame, then computing calibration which can't be cancelled
            on_progress("Computing calibration (can't be cancelled)", 0, 0)

    logger.notice("Processing capture in %s", src_dir)
    stats = process_capture(src_dir.as_posix(), on_frame=on_frame)
    on_progress("Finishing", 0, 0)

    # strip the session prefix from any path in the resulting processed directory:
    prefixed_str = f"{sess_path.prefix}_"
    renamed = 0
    for path in src_dir.rglob("*"):
        if path.name.startswith(prefixed_str):
            path.rename(path.parent.joinpath(path.name[len(prefixed_str):]))
            renamed += 1
    logger.debug("renamed %s files from session and 3d processing", renamed)

    logger.success("Successfully processed capture: %s", stats)

    return src_dir, stats
