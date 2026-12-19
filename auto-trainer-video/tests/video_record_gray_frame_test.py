import cv2
import numpy


def test_gray_to_bgr_same_as_tile():
    # video_record uses cv2.cvtColor (fast) in place of numpy.tile, the written frames must stay the same.
    frame = numpy.random.default_rng(0).integers(0, 256, size=(1080, 1440), dtype=numpy.uint8)
    expected = numpy.tile(frame[:, :, numpy.newaxis], (1, 1, 3))
    result = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    assert result.shape == expected.shape
    assert result.dtype == expected.dtype
    assert numpy.array_equal(result, expected)
