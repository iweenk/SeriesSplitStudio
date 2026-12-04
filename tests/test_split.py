from fractions import Fraction

import pytest

from series_split_studio.errors import StudioError
from series_split_studio.media import FrameTimes
from series_split_studio.split import split_parts


def test_remainder_cfr():
    timeline = FrameTimes(tuple(map(Fraction, range(10))), Fraction(10))
    assert [part.duration for part in split_parts(timeline, count=3)] == [3, 4, 3]
    assert [part.duration for part in split_parts(timeline, seconds=Fraction(4))] == [4, 4, 2]
    assert [part.duration for part in split_parts(
        timeline, seconds=Fraction(4), spread_remainder=True
    )] == [3, 4, 3]


def test_irregular_intervals_and_nonzero_start():
    starts = tuple(Fraction(tick, 10) for tick in (2, 3, 7, 10, 11, 19))
    parts = split_parts(FrameTimes(starts, Fraction(2)), count=3)
    assert [(part.start, part.end) for part in parts] == [
        (Fraction(2, 10), Fraction(7, 10)),
        (Fraction(7, 10), Fraction(11, 10)),
        (Fraction(11, 10), Fraction(2)),
    ]


@pytest.mark.parametrize("options", [{}, {"count": 0}, {"count": 2}, {"seconds": Fraction(0)},
                                     {"count": 1, "seconds": Fraction(1)}])
def test_invalid_split(options):
    with pytest.raises(StudioError):
        split_parts(FrameTimes((Fraction(0),), Fraction(1)), **options)
