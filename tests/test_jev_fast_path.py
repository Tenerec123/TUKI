import pytest
from sqlalchemy import MetaData

# Importing the app's credential module imports models.py, whose module-level
# create_all would otherwise require the developer's PostgreSQL instance during
# test collection. Suppress only that bootstrap side effect while loading Jev.
_create_all = MetaData.create_all
MetaData.create_all = lambda self, *args, **kwargs: None
try:
    from backend.ai.voice import fast_path
finally:
    MetaData.create_all = _create_all


@pytest.mark.parametrize("request_fails", [False, True])
def test_jev_failure_degrades_to_other(monkeypatch, request_fails) -> None:
    if request_fails:
        monkeypatch.setattr(fast_path, "get_provider_key", lambda provider: "configured")
        monkeypatch.setattr(
            fast_path.urllib.request,
            "urlopen",
            lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("Jev unavailable")),
        )
    else:
        monkeypatch.setattr(
            fast_path,
            "get_provider_key",
            lambda provider: (_ for _ in ()).throw(RuntimeError("OpenRouter key missing")),
        )
        monkeypatch.setattr(
            fast_path.urllib.request,
            "urlopen",
            lambda *args, **kwargs: pytest.fail("must not request Jev without an OpenRouter key"),
        )

    # A failed Jev arm must never raise: the race treats it as "other"
    # and the LLM wins.
    assert fast_path.classify_with_jev("what should I write?") == "other"
