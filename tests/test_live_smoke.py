import json
import signal
import subprocess
from base64 import urlsafe_b64decode
from collections.abc import Generator
from datetime import timedelta
from http.client import IncompleteRead
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from support_chat import request as chat
from support_live import (
    KEY,
    KEY_NOW,
    GitHub,
    Reply,
    Socket,
    key_clock,
    key_info,
    offline,
    script,
    zero_retention,
)
from test_repositories import REPO

from outpost.adapters import github_live, openrouter_live
from outpost.adapters.github import InstallationStop
from outpost.adapters.openrouter import pinned
from outpost.adapters.openrouter_live import LiveRouter

SMOKE = script("live_smoke")
CLEANUP = {"metadata": "read", "contents": "write", "pull_requests": "write"}
ARGS = '{"path":"answer.txt","oldString":"wrong","newString":"right"}'
CALL = json.dumps(
    {
        "delta": {
            "role": "assistant",
            "content": "hi",
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call-secret",
                    "type": "function",
                    "function": {"name": "edit", "arguments": ARGS},
                }
            ],
        },
        "finish_reason": "tool_calls",
    },
    separators=(",", ":"),
)[1:-1]
STREAM = (
    ": OPENROUTER PROCESSING\n\n"
    'data: {"id":"gen-secret","object":"chat.completion.chunk",'
    '"created":7,"model":"'
    + SMOKE.MODEL
    + '","system_fingerprint":"fp-secret","choices":[{"index":0,'
    + CALL
    + "}]}\r\n\r\n"
    'data: {"id":"gen-secret","object":"chat.completion.chunk","created":7,'
    '"model":"' + SMOKE.MODEL + '","choices":[],"usage":{"cost":0.00002}}\n\n'
    "data: [DONE]\n\n"
)


def routes(**change: object) -> bytes:
    return zero_retention(SMOKE.MODEL, SMOKE.PROVIDER, **change)


@pytest.fixture
def paid(tmp_path: Path) -> Generator[list[str]]:
    path = tmp_path / "key"
    path.touch(mode=0o600)
    path.write_text(KEY)
    out = str(tmp_path / "reply.sse")
    with key_clock():
        yield ["model", "--live", "--key-file", str(path), "--out", out]


# SMOKE-1
@pytest.mark.parametrize(
    "args",
    [
        ["model", "--key-file", "k", "--out", "o"],
        "github --repo a/b --app-id 1 --installation-id 1 --private-key-file k".split(),
    ],
)
def test_needs_approval(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(openrouter_live, "HTTPSConnection", side_effect=AssertionError),
        patch.object(github_live, "HTTPSConnection", side_effect=AssertionError),
        pytest.raises(SystemExit) as stopped,
    ):
        SMOKE.main(args)
    assert stopped.value.code == 2 and "--live" in capsys.readouterr().err


# SMOKE-2
def test_model_saves_sanitized_stream(
    paid: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    server = Socket([Reply(key_info()), Reply(routes()), Reply(STREAM.encode())])
    with patch.object(openrouter_live, "HTTPSConnection", server):
        SMOKE.main(paid)
        with pytest.raises(SystemExit):  # Never pay to overwrite a saved reply.
            SMOKE.main(paid)
    saved = Path(paid[-1]).read_text()
    assert saved.startswith(": OPENROUTER PROCESSING\n\ndata: {")
    assert saved.endswith("data: [DONE]\n\n") and saved.count("\n\n") == 4
    assert "secret" not in saved and saved.count('"id-1"') == 2
    assert '"content": "hi"' in saved and '"cost": 2e-05' in saved
    assert "2e-05 USD" in capsys.readouterr().out
    assert [row[:2] for row in server.requests] == [
        ("GET", "/api/v1/key"),
        ("GET", "/api/v1/endpoints/zdr"),
        ("POST", "/api/v1/chat/completions"),
    ]


# SMOKE-2
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"finish_reason":"tool_calls"', '"finish_reason":"error"'),
        ('"finish_reason":"tool_calls"', '"finish_reason":"length"'),
        ('"name":"edit"', '"name":"other"'),
        ('"tool_calls":[', '"other":['),
        ('"choices":[],', '"choices":[],"error":{"code":502},'),
        ('"cost"', '"tokens"'),
    ],
)
def test_unusable_reply_fails(paid: list[str], old: str, new: str) -> None:
    changed = STREAM.replace(old, new)
    assert changed != STREAM
    server = Socket([Reply(key_info()), Reply(routes()), Reply(changed.encode())])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="FAIL"),
    ):
        SMOKE.main(paid)
    assert "data: " in Path(paid[-1]).read_text()  # The paid reply is still saved.


# SMOKE-2
@pytest.mark.parametrize(
    "arguments",
    [
        "{}",
        '{"path":"answer.txt"}',
        '{"path":"answer.txt","oldString":"wrong","newString":1}',
        "not json",
    ],
)
def test_edit_arguments_must_match_schema(paid: list[str], arguments: str) -> None:
    changed = STREAM.replace(json.dumps(ARGS), json.dumps(arguments))
    assert changed != STREAM
    server = Socket([Reply(key_info()), Reply(routes()), Reply(changed.encode())])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="FAIL"),
    ):
        SMOKE.main(paid)


# SMOKE-2
def test_malformed_choices_fail_cleanly(paid: list[str]) -> None:
    changed = STREAM.replace('"choices":[', '"choices":["x"],"other":[')
    server = Socket([Reply(key_info()), Reply(routes()), Reply(changed.encode())])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="FAIL") as failed,
    ):
        SMOKE.main(paid)
    assert "AttributeError" not in str(failed.value)


# SMOKE-2
def test_text_answer_fails(paid: list[str]) -> None:
    text = json.dumps(
        {
            "delta": {"role": "assistant", "content": "I did not edit."},
            "finish_reason": "stop",
        },
        separators=(",", ":"),
    )[1:-1]
    changed = STREAM.replace(CALL, text)
    assert changed != STREAM
    server = Socket([Reply(key_info()), Reply(routes()), Reply(changed.encode())])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="FAIL"),
    ):
        SMOKE.main(paid)
    assert "data: " in Path(paid[-1]).read_text()


# SMOKE-2
def test_unknown_lines_are_redacted() -> None:
    events = [
        "event: user_123\ndata: {'broken\n\n",
        'data: {"user":"u_1"}\n\n',
        '{"content":"secret@example.com"}\n\n',
        'data: {"content":"a\u2028b"}\n\n',
    ]
    saved = "".join(SMOKE.sanitize(events))
    assert "user_123" not in saved and "broken" not in saved and "u_1" not in saved
    assert "secret" not in saved and 'data: {"content": "a\\u2028b"}' in saved


# SMOKE-2
def test_existing_output_symlink_is_refused(paid: list[str], tmp_path: Path) -> None:
    out = Path(paid[-1])
    out.symlink_to(tmp_path / "missing")
    with (
        patch.object(openrouter_live, "HTTPSConnection", side_effect=AssertionError),
        patch.object(github_live, "HTTPSConnection", side_effect=AssertionError),
        pytest.raises(SystemExit, match="exists"),
    ):
        SMOKE.main(paid)


# SMOKE-3
@pytest.mark.parametrize(
    "change",
    [
        {"limit": None},
        {"limit": 1.01},
        {"limit": True},
        {"limit_reset": "daily"},
        {"expires_at": None},
        {"expires_at": "2999-01-01T00:00:00Z"},
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"expires_at": "2999-01-01T00:00:00"},
        {"expires_at": (KEY_NOW + timedelta(hours=25)).isoformat()},
    ],
)
def test_uncapped_key(paid: list[str], change: dict[str, object]) -> None:
    server = Socket([Reply(key_info(**change))])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="Set the key"),
    ):
        SMOKE.main(paid)
    assert len(server.requests) == 1 and not Path(paid[-1]).exists()


# SMOKE-3
@pytest.mark.parametrize(
    ("change", "warning"),
    [
        (
            {
                "limit": 50,
                "limit_reset": "monthly",
                "expires_at": "2999-01-01T00:00:00Z",
            },
            "credit limit 50 USD, reset monthly, expiry 2999-01-01T00:00:00+00:00",
        ),
        (
            {"limit": None, "expires_at": None},
            "credit limit none, reset none, expiry none",
        ),
    ],
)
def test_accepted_key_limits(
    paid: list[str],
    capsys: pytest.CaptureFixture[str],
    change: dict[str, object],
    warning: str,
) -> None:
    server = Socket(
        [Reply(key_info(**change)), Reply(routes()), Reply(STREAM.encode())]
    )
    with patch.object(openrouter_live, "HTTPSConnection", server):
        SMOKE.main([*paid, "--accept-key-limits"])
    printed = capsys.readouterr()
    assert warning in printed.err and "PASS model" in printed.out
    assert KEY not in printed.err + printed.out
    # The flag leaves the routing, price ceiling and output cap in place.
    body = server.requests[2][2]
    assert body["provider"]["zdr"] is True and body["max_tokens"] == 256
    assert body["provider"]["max_price"]["completion"] == 0.5


# SMOKE-3
@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (Reply(b"secret", 401), "HTTP 401"),
        (Reply(key_info(expires_at="2000-01-01T00:00:00Z")), "expired"),
        (Reply(key_info(expires_at="2999-01-01T00:00:00")), "expire"),
        (Reply(key_info(expires_at=7)), "expire"),
        (Reply(key_info(limit=0)), "credit limit is 0"),
        (Reply(key_info(limit=True)), "unknown limits"),
        (Reply(key_info(limit_reset="secret")), "unknown limits"),
        (Reply(key_info(limit_reset=["daily"])), "unknown limits"),
    ],
)
def test_accepted_limits_need_a_working_key(
    paid: list[str], capsys: pytest.CaptureFixture[str], reply: Reply, message: str
) -> None:
    server = Socket([reply])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match=message) as failed,
    ):
        SMOKE.main([*paid, "--accept-key-limits"])
    assert "secret" not in str(failed.value) + capsys.readouterr().err
    assert len(server.requests) == 1 and not Path(paid[-1]).exists()


# SMOKE-3
def test_accepted_limits_keep_the_route_check(paid: list[str]) -> None:
    server = Socket([Reply(key_info(limit=50)), Reply(routes(safety_retention=True))])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="zero retention"),
    ):
        SMOKE.main([*paid, "--accept-key-limits"])
    assert len(server.requests) == 2 and not Path(paid[-1]).exists()


# SMOKE-3
@pytest.mark.parametrize(
    "change",
    [
        {"tag": "openai"},
        {"tag": "amazon-bedrock-other"},
        {"model_id": "x/z"},
        {"safety_retention": True},
        {"tag": "amazon-bedrock/us-east-2", "safety_retention": True},
    ],
)
def test_route_that_may_keep_prompts(
    paid: list[str], change: dict[str, object]
) -> None:
    server = Socket([Reply(key_info()), Reply(routes(**change))])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="zero retention"),
    ):
        SMOKE.main(paid)
    assert not server.replies and not Path(paid[-1]).exists()


# SMOKE-2
def test_rejected_request_can_be_repeated(paid: list[str]) -> None:
    server = Socket([Reply(key_info()), Reply(routes()), Reply(b"", 402)])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(SystemExit, match="HTTP 402"),
    ):
        SMOKE.main(paid)
    assert not Path(paid[-1]).exists()


# SMOKE-3
def test_shared_key_file(paid: list[str]) -> None:
    Path(paid[3]).chmod(0o644)
    with pytest.raises(SystemExit, match="OpenRouter key"):
        SMOKE.main(paid)


ROUTER = LiveRouter(SecretStr(KEY), 10, 50)
BODY = json.dumps(chat(0) | {"provider": pinned("approved")})


# SMOKE-4
def test_request_policy() -> None:
    server = Socket([Reply(STREAM.encode())])
    with patch.object(openrouter_live, "HTTPSConnection", server):
        assert "".join(ROUTER(BODY, Event())) == STREAM.replace("\r", "")
    ((method, path, body, headers),) = server.requests
    assert server.hosts == ["openrouter.ai"] and server.closed == 1
    assert (method, path) == ("POST", "/api/v1/chat/completions")
    assert headers["Authorization"] == f"Bearer {KEY}" and KEY not in repr(ROUTER)
    expected: dict[str, Any] = chat(0)
    del expected["stream_options"]
    expected["max_tokens"] = expected.pop("max_completion_tokens")
    assert body == expected | {
        "reasoning": {"effort": "none"},
        "provider": {
            "only": ["approved"],
            "allow_fallbacks": False,
            "data_collection": "deny",
            "zdr": True,
            "require_parameters": True,
            "max_price": {"prompt": 0.1, "completion": 0.5, "request": 0},
        },
    }


# SMOKE-4
@pytest.mark.parametrize(
    "reply",
    [
        Reply(b"", 307),
        Reply(b"secret", 402),
        Reply(b"data: {}"),
        Reply(b"\xff\n\n"),
        Reply(b"x" * (openrouter_live._REPLY_BYTES + 1)),  # pyright: ignore[reportPrivateUsage]
    ],
)
def test_bad_reply(reply: Reply) -> None:
    server = Socket([reply])
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(ConnectionError) as error,
    ):
        list(ROUTER(BODY, Event()))
    assert "secret" not in str(error.value)
    assert len(server.requests) == server.closed == 1


# SMOKE-4
def test_cancel_unblocks_read() -> None:
    abort, shut = Event(), Event()

    class Blocked(Reply):
        def readline(self, size: int | None = -1, /) -> bytes:
            abort.set()
            assert shut.wait(5)
            raise IncompleteRead(b"")

    server = Socket([Blocked(b"")])
    server.on_shutdown = shut.set
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(ConnectionError),
    ):
        list(ROUTER(BODY, abort))
    assert server.closed == 1


# SMOKE-4
def test_cancel_ending_at_eof_fails() -> None:
    abort, shut = Event(), Event()

    class Blocked(Reply):
        def readline(self, size: int | None = -1, /) -> bytes:
            abort.set()
            assert shut.wait(5)
            return b""

    server = Socket([Blocked(b"")])
    server.on_shutdown = shut.set
    with (
        patch.object(openrouter_live, "HTTPSConnection", server),
        pytest.raises(ConnectionError),
    ):
        list(ROUTER(BODY, abort))
    assert server.closed == 1


@pytest.fixture
def remote() -> GitHub:
    return GitHub()


def run_github(remote: GitHub) -> None:
    names = {"--app-id": "3", "--installation-id": "17", "--private-key-file": "k"}
    args = [part for pair in names.items() for part in pair]
    with (
        offline(remote),
        patch.object(SMOKE, "request", remote),
    ):
        SMOKE.main(["github", "--live", "--repo", REPO, *args])


# SMOKE-5
def test_github_draft(remote: GitHub, capsys: pytest.CaptureFixture[str]) -> None:
    run_github(remote)
    assert f"https://github.com/{REPO}/pull/1 " in capsys.readouterr().out
    assert remote.pulls[0]["state"] == "closed" and set(remote.refs) == {"main"}
    assert remote.pulls[0]["head"]["ref"].startswith("outpost/")
    assert remote.calls[-1] == "DELETE /installation/token"


# SMOKE-5
@pytest.mark.parametrize(
    "write",
    ["POST /repos", "PUT /repos", f"POST /repos/{REPO}/pulls", "PATCH", "DELETE /repo"],
)
def test_lost_write_is_cleaned_up(remote: GitHub, write: str) -> None:
    remote.fail = write
    if write.startswith("P") and write != "PATCH":
        with pytest.raises(SystemExit, match="lost"):
            run_github(remote)
    else:
        run_github(remote)
    assert not remote.fail and set(remote.refs) == {"main"}
    assert all(pull["state"] == "closed" for pull in remote.pulls)
    assert remote.calls[-1] == "DELETE /installation/token"


# SMOKE-5
@pytest.mark.parametrize("fail", ["", "POST /repos", f"POST /repos/{REPO}/pulls"])
@pytest.mark.parametrize("stale", range(1, 5))
def test_cleanup_survives_stale_listing(remote: GitHub, stale: int, fail: str) -> None:
    remote.stale, remote.fail = stale, fail
    if fail:
        with pytest.raises(SystemExit, match="lost"):
            run_github(remote)
    else:
        run_github(remote)
    assert set(remote.refs) == {"main"}


# SMOKE-5
@pytest.mark.parametrize("during", ["create", "cleanup"])
def test_ctrl_c_finishes_cleanup(remote: GitHub, during: str) -> None:
    original = remote.answer
    moment = "PUT" if during == "create" else "PATCH"

    def answer(method: str, path: str, body: Any) -> Any:
        result = original(method, path, body)
        # A second one must not stop the removal or the last revocation.
        if method == moment or (method == "DELETE" and len(remote.minted) == 2):
            signal.raise_signal(signal.SIGINT)
        return result

    previous = signal.getsignal(signal.SIGINT)
    with patch.object(remote, "answer", answer):
        if during == "create":
            with pytest.raises(SystemExit, match="FAIL KeyboardInterrupt"):
                run_github(remote)
        else:
            run_github(remote)
    assert set(remote.refs) == {"main"}
    assert all(pull["state"] == "closed" for pull in remote.pulls)
    assert remote.calls[-1] == "DELETE /installation/token"
    assert signal.getsignal(signal.SIGINT) is previous


# SMOKE-5
def test_failed_cleanup_names_the_branch(
    remote: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    remote.deny, remote.fail = "DELETE /repos", f"POST /repos/{REPO}/pulls"
    with pytest.raises(SystemExit, match="yourself.*denied.*lost") as stopped:
        run_github(remote)
    branch = next(name for name in remote.refs if name != "main")
    assert branch in str(stopped.value) and branch in capsys.readouterr().out
    assert remote.calls[-1] == "DELETE /installation/token"


# SMOKE-5
def test_failed_revocation_keeps_the_branch_name(remote: GitHub) -> None:
    remote.deny = "DELETE /repos"
    with pytest.raises(SystemExit, match="Delete branch outpost/.*yourself"):
        run_github(remote)


# SMOKE-5
def test_failed_delete_with_stale_listing(remote: GitHub) -> None:
    remote.stale = 6
    original = remote.answer

    def answer(method: str, path: str, body: Any) -> Any:
        if method == "DELETE" and "/git/refs/heads/outpost/" in path:
            raise OSError("GitHub answered HTTP 502 to DELETE")
        return original(method, path, body)

    with (
        patch.object(remote, "answer", answer),
        pytest.raises(SystemExit, match="Delete branch outpost/.*yourself") as failed,
    ):
        run_github(remote)
    branch = next(name for name in remote.refs if name != "main")
    assert branch in str(failed.value) and remote.refs[branch] == "b" * 40


# SMOKE-5
def test_normal_revocation_failure_warns(remote: GitHub) -> None:
    remote.deny = "DELETE /installation/token"
    with pytest.raises(SystemExit, match="not revoked"):
        run_github(remote)
    assert set(remote.refs) == {"main"}


# SMOKE-5
def test_truncated_listing_names_branch(remote: GitHub) -> None:
    original = remote.answer

    def answer(method: str, path: str, body: Any) -> Any:
        if method == "GET" and "/git/matching-refs/" in path:
            raise OSError("GitHub sent an incomplete reply")
        return original(method, path, body)

    with (
        patch.object(remote, "answer", answer),
        pytest.raises(SystemExit, match="Delete branch outpost/.*yourself"),
    ):
        run_github(remote)


# SMOKE-5
def test_lost_token_mint_warns(
    remote: GitHub, caplog: pytest.LogCaptureFixture
) -> None:
    remote.fail = "POST /app/installations/17/access_tokens"
    with pytest.raises(SystemExit, match="lost"):
        run_github(remote)
    assert "Uninstall the App or wait one hour" in caplog.text


# SMOKE-5
def test_interrupted_token_mint_warns(
    remote: GitHub, caplog: pytest.LogCaptureFixture
) -> None:
    original = remote.answer

    def answer(method: str, path: str, body: Any) -> Any:
        if path.endswith("/access_tokens"):
            raise KeyboardInterrupt
        return original(method, path, body)

    with (
        patch.object(remote, "answer", answer),
        pytest.raises(SystemExit, match="KeyboardInterrupt"),
    ):
        run_github(remote)
    assert "Uninstall the App or wait one hour" in caplog.text


# SMOKE-5
def test_interrupted_revocation_warns(
    remote: GitHub, caplog: pytest.LogCaptureFixture
) -> None:
    original = remote.answer

    def answer(method: str, path: str, body: Any) -> Any:
        if path == "/installation/token":
            raise KeyboardInterrupt
        return original(method, path, body)

    with (
        patch.object(remote, "answer", answer),
        pytest.raises(SystemExit, match="KeyboardInterrupt"),
    ):
        run_github(remote)
    assert "not revoked" in caplog.text


# SMOKE-5
def test_retire_already_clean(remote: GitHub) -> None:
    with (
        patch.object(github_live, "request", remote),
        patch.object(github_live.time, "sleep"),
    ):
        github_live.retire(remote.issue(CLEANUP), REPO, "outpost/1", tip="b" * 40)
    assert not any(call.startswith("DELETE") for call in remote.calls)


# SMOKE-5
def test_retire_tip_survives_stale_listing(remote: GitHub) -> None:
    remote.refs["outpost/1"] = "b" * 40
    remote.stale = 4
    with (
        patch.object(github_live, "request", remote),
        patch.object(github_live.time, "sleep"),
    ):
        github_live.retire(remote.issue(CLEANUP), REPO, "outpost/1", tip="b" * 40)
    assert "outpost/1" not in remote.refs
    assert any(
        call.startswith("DELETE /repos/tester/sample/git/refs/heads/outpost/1")
        for call in remote.calls
    )


# SMOKE-5
def test_retire_tip_rejects_stale_branch(remote: GitHub) -> None:
    remote.refs["outpost/1"] = "b" * 40
    remote.stale = 20
    with (
        patch.object(github_live, "request", remote),
        patch.object(github_live.time, "sleep"),
        pytest.raises(OSError, match="did not confirm"),
    ):
        github_live.retire(remote.issue(CLEANUP), REPO, "outpost/1", tip="b" * 40)
    assert "outpost/1" in remote.refs


# SMOKE-5
def test_retire_tip_fails_on_listing_error(remote: GitHub) -> None:
    remote.refs["outpost/1"] = "b" * 40
    original = remote.answer

    def answer(method: str, path: str, body: Any) -> Any:
        if method == "GET" and "/git/matching-refs/" in path:
            raise OSError("GitHub sent an incomplete reply")
        return original(method, path, body)

    with (
        patch.object(remote, "answer", answer),
        patch.object(github_live, "request", remote),
        patch.object(github_live.time, "sleep"),
        pytest.raises(OSError, match="did not confirm"),
    ):
        github_live.retire(remote.issue(CLEANUP), REPO, "outpost/1", tip="b" * 40)
    assert "outpost/1" in remote.refs


# SMOKE-5
def test_close_refused_still_deletes_branch(remote: GitHub) -> None:
    remote.deny = "PATCH /repos/tester/sample/pulls"
    with pytest.raises(SystemExit, match="Delete branch outpost/.*yourself"):
        run_github(remote)
    assert set(remote.refs) == {"main"}
    assert any(
        call.startswith("DELETE /repos/tester/sample/git/refs/heads/outpost/")
        for call in remote.calls
    )


# SMOKE-5
def test_base_quotes_branch(remote: GitHub) -> None:
    remote.default = "stable/v1"
    remote.refs = {"stable/v1": "a" * 40}
    with patch.object(SMOKE, "request", remote):
        base = SMOKE._base(remote.issue(CLEANUP), REPO)

    assert base == ("stable/v1", "a" * 40)
    assert f"GET /repos/{REPO}/branches/stable%2Fv1" in remote.calls


# SMOKE-7
def test_truncated_github_reply() -> None:
    server = Socket([Reply(b'{"a": ')])
    with (
        patch.object(github_live, "HTTPSConnection", server),
        pytest.raises(OSError, match="incomplete"),
    ):
        github_live.request(SecretStr("t"), "/x")
    assert server.closed == 1


# SMOKE-6
@pytest.mark.parametrize("change", ["grant", "repository", "unprotected"])
def test_unsafe_installation(remote: GitHub, change: str) -> None:
    if change == "grant":
        remote.permissions["workflows"] = "write"
    elif change == "repository":
        remote.repositories.append("tester/other")
    else:
        remote.protected = False
    with pytest.raises(SystemExit, match="GATE-2|Protect"):
        run_github(remote)
    writes = [call for call in remote.calls if not call.startswith("GET")]
    token = ["POST /app/installations/17/access_tokens", "DELETE /installation/token"]
    # The first token lists the repositories. The second one could write.
    assert writes == token * {"grant": 0, "repository": 1, "unprotected": 2}[change]
    assert not remote.tokens


# SMOKE-5, SMOKE-6
def test_smoke_token_scope(remote: GitHub) -> None:
    run_github(remote)
    listing, working = (token for _, token in remote.minted)
    assert listing.permissions == {"metadata": "read"}
    assert working.permissions == CLEANUP and working.repositories == [REPO]


# SMOKE-6
def test_smoke_names_missing_permissions(remote: GitHub) -> None:
    del remote.permissions["checks"]
    with pytest.raises(SystemExit, match="Checks, Commit statuses and Deployments"):
        run_github(remote)
    assert [token.permissions for _, token in remote.minted] == [{"metadata": "read"}]


# SMOKE-6
def test_never_targets_outpost() -> None:
    args = "--app-id 3 --installation-id 17 --private-key-file k".split()
    with pytest.raises(SystemExit, match="never a target"):
        SMOKE.main(["github", "--live", "--repo", "VirajXP1/outpost", *args])


# SMOKE-6
def test_retire_spares_other_commits(remote: GitHub) -> None:
    remote.refs["outpost/1"] = "c" * 40
    with (
        patch.object(github_live, "request", remote),
        pytest.raises(InstallationStop),
    ):
        github_live.retire(remote.issue(CLEANUP), REPO, "outpost/1", tip="b" * 40)
    assert "outpost/1" in remote.refs


# SMOKE-7
def test_app_jwt(tmp_path: Path) -> None:
    key = tmp_path / "app.pem"
    generate = ["openssl", "genrsa", "-out", str(key), "2048"]
    subprocess.run(generate, check=True, capture_output=True)
    key.chmod(0o600)
    with patch.object(github_live.time, "time", return_value=1000):
        token = github_live._jwt(3, key).get_secret_value()  # pyright: ignore[reportPrivateUsage]
    head, claims, signature = token.split(".")
    assert json.loads(urlsafe_b64decode(claims + "==")) == {
        "iss": "3",
        "iat": 940,
        "exp": 1480,
    }
    public, signed = tmp_path / "public", tmp_path / "signature"
    export = ["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(public)]
    subprocess.run(export, check=True, capture_output=True)
    signed.write_bytes(urlsafe_b64decode(signature + "=="))
    verify = ["openssl", "dgst", "-sha256", "-verify", str(public)]
    subprocess.run(
        [*verify, "-signature", str(signed)],
        input=f"{head}.{claims}".encode(),
        check=True,
        capture_output=True,
    )
    key.chmod(0o644)
    with pytest.raises(InstallationStop, match="Only you"):
        github_live._jwt(3, key)  # pyright: ignore[reportPrivateUsage]


# SMOKE-7
@pytest.mark.parametrize(
    ("status", "method", "error"),
    [
        (500, "GET", OSError),
        (422, "POST", github_live.Rejected),
        (422, "DELETE", github_live.Rejected),
        (404, "GET", InstallationStop),
        (302, "GET", InstallationStop),
    ],
)
def test_github_status(status: int, method: str, error: type[Exception]) -> None:
    server = Socket([Reply(b"secret", status)])
    with (
        patch.object(github_live, "HTTPSConnection", server),
        pytest.raises(error) as caught,
    ):
        github_live.request(SecretStr("t"), "/x", method)
    assert "secret" not in str(caught.value) and str(status) in str(caught.value)
