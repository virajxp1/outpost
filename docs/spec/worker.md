# Local OpenCode worker

The core gives [run](../../src/outpost/worker/main.py) a request function
bound to one session, a container lease and a separate activity callback.
It boots the repository devcontainer and drives OpenCode inside it over
exec streams. The container has no network and never receives the token.
Only the core validates the bundle, accepts work and removes the container.

| ID | Behavior | Verification |
| --- | --- | --- |
| WORKER-1 | Start only the pinned executable inside the devcontainer. Require a completed answer edit, successful foreground test with PASS and successful idle outcome. Kill the agent on exit. | [test_server, test_pin_required and test_requires_tool_success](../../tests/test_worker_opencode.py) |
| WORKER-2 | Report ready after setup. Send contact every five seconds while running, including blocked model calls. Report agent requests separately. Stop on denied contact. | [test_session](../../tests/test_worker.py) |
| WORKER-3 | Import only the assigned base and regular fixture files. Reject setup hooks. Commit only the changed answer of at most 4096 bytes as a direct child of that base. Bound both bundles by the core byte limit. | [test_assigned_checkout, test_wrong_base and test_unsafe_tree](../../tests/test_worker_repository.py) |
| WORKER-4 | Require the fixture test to fail before the edit. Require it to pass in the devcontainer on a fresh copy of the committed files. Submit the same bundle for checkpoint and result in that order. Stop on refusal. | [test_session](../../tests/test_worker.py) |
| WORKER-5 | Accept one bounded, anonymous chat request at a time from the agent. Reject malformed requests and oversized or failed server replies. Stop within 15 seconds of silence and at once when the agent exits. | [test_model_request, test_bad_model_request, test_bad_reply and test_agent_death](../../tests/test_worker_opencode.py) |

Run the [integration check](../../scripts/check_worker.py) with local Docker,
the validation images and the [pinned OpenCode image](../architecture/opencode.md).

```sh
uv run --locked --extra core python scripts/check_worker.py
```

The check uses the core HTTP apps in process and a scripted upstream. It
inspects the container for the running pinned executable and absence of a
network, and matches the edit to the agent's own tool result. It
checks the accepted parent and tip in SHIPPING, agent death followed by
60 seconds of simulated silence (LOST), budget refusal (EXPIRED) and
cancellation during final upload (CANCELLED). Every case requires denied
token reuse and container removal. It does not publish.
