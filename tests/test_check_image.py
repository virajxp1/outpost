"""The image rehearsal must never touch a machine that someone uses."""

import pytest
from support_live import script


@pytest.mark.parametrize("value", [None, "", "false"])
def test_rehearsal_refuses_to_run_outside_github_actions(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    def refuse(*_: object, **__: object) -> None:
        pytest.fail("started a process")

    monkeypatch.setattr("subprocess.Popen", refuse)
    if value is None:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", value)
    with pytest.raises(SystemExit, match="only in GitHub Actions"):
        script("check_image").main()
