import pytest
from pydantic import ValidationError

from app.config import Settings


def test_a_negative_page_repeat_is_refused_and_zero_is_allowed():
    with pytest.raises(ValidationError):
        Settings(page_repeat_minutes=-1)
    assert Settings(page_repeat_minutes=0).page_repeat_minutes == 0


def test_a_page_repeat_of_more_than_a_day_is_refused() -> None:
    import pytest
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(page_repeat_minutes=1441)
    assert Settings(page_repeat_minutes=1440).page_repeat_minutes == 1440
