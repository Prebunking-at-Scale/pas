import os
from unittest.mock import MagicMock, call, patch

import pytest

with patch.dict(os.environ, STORAGE_BUCKET_NAME="local"):
    from tokscraper import __main__ as main


class StopLoop(Exception):
    pass


@pytest.mark.parametrize(
    "targets, rescrape_error",
    [
        ([], None),
        ([{"id": "a"}, {"id": "b"}], None),
        ([{"id": "a"}, {"id": "b"}], ValueError("no")),
    ],
    ids=["no targets", "all rescraped", "all failed"],
)
def test_waits_before_asking_for_more_targets(targets, rescrape_error):
    calls = MagicMock()
    calls.get_targets.side_effect = [targets, StopLoop]
    with (
        patch.object(
            main.coreapi.api_client, "get_rescrape_targets", calls.get_targets
        ),
        patch.object(main, "rescrape_short", side_effect=rescrape_error) as rescrape,
        patch.object(main, "time", calls.time),
        pytest.raises(StopLoop),
    ):
        main.rescrape_shorts()

    assert rescrape.call_count == len(targets)
    assert calls.get_targets.call_count == 2
    assert calls.mock_calls[-2] == call.time.sleep(main.RESCRAPE_COOLDOWN_SECONDS)
