import pickle
import shutil

from autotrainer.inference.analysis.prepare_jetson_data import DEFAULT_CAM_OFFSET_FILE_NAME, make_cam_offsets_dict


def _copy_calib_dir(calib_dir, target):
    # source videos are only listed (by name), no need to copy their content:
    shutil.copytree(calib_dir, target, ignore=shutil.ignore_patterns("*.mp4"))
    for video in calib_dir.joinpath("source_videos").iterdir():
        target.joinpath("source_videos", video.name).touch()
    return target


def test_reload_calib_uses_existing_cam_offsets(app_model, calib_dir, tmp_path):
    target = _copy_calib_dir(calib_dir, tmp_path.joinpath(calib_dir.name))
    with target.joinpath(DEFAULT_CAM_OFFSET_FILE_NAME).open("rb") as fh:
        expected = pickle.load(fh)
    pose_algo = app_model.reload_calib(target)
    assert pose_algo.cam_offsets == expected


def test_reload_calib_without_cam_offsets_file(app_model, calib_dir, tmp_path):
    # first ever 3d-calib: no camera_offsets.pkl yet, it is only written by the diamond-triangle calib.
    target = _copy_calib_dir(calib_dir, tmp_path.joinpath(calib_dir.name))
    target.joinpath(DEFAULT_CAM_OFFSET_FILE_NAME).unlink()
    pose_algo = app_model.reload_calib(target)
    expected = make_cam_offsets_dict()  # same camera angles as written by the diamond-triangle calib
    expected.update(x_off=0., y_off=0., z_off=0.)
    assert pose_algo.cam_offsets == expected
    assert not target.joinpath(DEFAULT_CAM_OFFSET_FILE_NAME).exists()  # nothing written by the reload
