import resource
from types import SimpleNamespace

import pytest
import rag_indexer


@pytest.mark.parametrize(
    ("platform", "self_rss", "child_rss", "expected_mb"),
    [
        ("darwin", 1585 * 1024 * 1024, 100 * 1024 * 1024, 1585.0),
        ("darwin", 100 * 1024 * 1024, 1585 * 1024 * 1024, 1585.0),
        ("linux", 1585 * 1024, 100 * 1024, 1585.0),
        ("linux", 100 * 1024, 1585 * 1024, 1585.0),
    ],
)
def test_peak_rss_mb_uses_platform_units(
    monkeypatch, platform, self_rss, child_rss, expected_mb
):
    usage = {
        resource.RUSAGE_SELF: SimpleNamespace(ru_maxrss=self_rss),
        resource.RUSAGE_CHILDREN: SimpleNamespace(ru_maxrss=child_rss),
    }
    monkeypatch.setattr(rag_indexer.sys, "platform", platform)
    monkeypatch.setattr(rag_indexer.resource, "getrusage", lambda who: usage[who])

    assert rag_indexer._peak_rss_mb() == pytest.approx(expected_mb)
