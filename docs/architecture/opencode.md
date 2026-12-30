# OpenCode protocol fixture

Run the [offline replay](../../tests/test_opencode_contract.py) from the
repository root. It needs neither OpenCode nor a provider. It applies the
recorded replacement in memory and checks the result of a fixed test without
executing any command from the trace.

```sh
UV_OFFLINE=1 uv run --locked --extra core pytest -q tests/test_opencode_contract.py
```

## Record with a real server

Opt in on an arm64 host with local Docker 28 or later. The agent runs from
the project's official **OpenCode 2.4.6** Alpine image, pinned by digest in
the [Docker adapter](../../src/outpost/adapters/compute/docker.py). It holds
the same executable as the `opencode-linux-arm64-musl` release archive and
the C++ libraries missing from the devcontainer base. An image for a real
repository brings its own. Pull it once. Nothing
else downloads or updates OpenCode:

```sh
docker pull ghcr.io/anomalyco/opencode@sha256:d5863713d6f656a7901a7778ad3a955f206075e0c4a46494db8ba302d2571478
uv run --locked --extra core python scripts/record_opencode.py
git diff --exit-code -- tests/fixtures/opencode/
```

The [recorder](../../scripts/record_opencode.py) uses the
[worker's own driver](../../src/outpost/worker/opencode.py) in a
[repository devcontainer](../spec/docker.md#repository-devcontainers). Docker
mounts the pinned image read-only at `/opt/opencode`. Before launch the
container checks that the executable's SHA-256 is
`eba88cd0ad9a9ef3064538972f8fe581f3ddfb979233c37a698df57bd06a15c9`.
Other architectures fail this check. Record their exchange before adding a
digest. The driver then checks the version via `GET /api/info`. A changed
recording fails before overwriting the fixture. Live recording stays outside CI.

The container has no network, so the driver carries HTTP over Docker exec
streams. BusyBox `nc` connects to the server on loopback port 4096 and
listens on port 4097 for one model request at a time. The next listener
opens before each reply, so the agent never finds the port closed. A random
server password and the configuration travel over stdin. Model discovery and
updates are disabled. No provider key is configured.

## Long sessions

The [long recorder](../../scripts/record_long.py) captures 15 requests in a
repository with difficult names, including a command of 130 seconds. Run it the
same way, then compare `tests/fixtures/opencode/long.json`. It stores the last
request and the length of each earlier one, because every request repeats the
whole history. Restore the tools from `trace.json`. The
[replay](../../tests/test_long_recording.py) feeds each request to the worker.

The recording and the source of the pin show what the
[worker](../spec/real-repositories.md) must allow for:

- **Read tools.** `read`, `grep` and `glob` exist, but the pin hides a tool whose
  permission is denied everywhere. The agent reads with `shell` instead.
- **Slow commands.** OpenCode moves a command to the background after two
  minutes, and no setting changes that. Only the call's own `timeout` does, so
  the worker adds one that is longer than its own five-minute wait.
- **Summaries.** Near a full context OpenCode asks the model for a summary in a
  separate request. `compaction.auto: false` prevents it. The same session with
  a reported context of 190,000 tokens stopped at a summary request without that
  setting, and finished normally with it.
- **Status replies.** Each message holds one model turn, so one tool call. A
  finished `edit` stores its input and a patch of the old and new lines. `write`
  stores only its input, and `shell` at most 16 KiB of output. The session's end
  is a message of its own, without files. A patch of a very large file can exceed
  the worker's 4 MiB, but only until the agent's next request.
- **Midnight.** The system message shows the date in the container's time zone.
  When the date changes, OpenCode adds a user message.
- **Slow replies.** OpenCode repeats a request that gets no HTTP response for five
  minutes, so the worker sends the response head at once in every session. The core
  can wait for 90 seconds before its last attempt of a [model call](../spec/gateway.md).

## How to read the trace

The [trace](../../tests/fixtures/opencode/trace.json) stores provider POST
bodies in order. Restore each request by adding the top-level `tools` array
to `calls[i].request`. Responses are the exact SSE bodies sent by the fake.
The recorder rejects duplicate JSON fields in API responses and provider
requests before normalization. It replaces the workspace path and date in the system message
and omits HTTP headers, local IDs and timings. `result` and `interrupt` contain
selected observations from the server, filesystem and provider socket.

1. Create a titled session with `POST /api/session` using
   `{"title":"Example","model":{"id":"synthetic","providerID":"fixture"}}`.
   Use `data.id` for `POST /api/session/{id}/prompt` with `{"text":"Fix answer.txt and run sh test.sh."}`.
   The response acknowledges queueing. Read `GET /api/session/{id}/message`
   newest first until an idle outcome.
2. OpenCode posts to `/v1/chat/completions` using its OpenAI-compatible
   adapter. The first reply requests an `edit` from `wrong` to `right`.
   The second requests `shell` with `sh test.sh`. The next request includes
   `PASS`. The recorder checks the file, exit code and untruncated output.
   The third reply ends with `stop` and the server reports `succeeded`.
3. In a new session prompt with `{"text":"Cancel me."}`. After one text
   delta, leave the stream open. `POST /api/session/{id}/interrupt` with
   `{}` returns `{"interrupted":true}`. Require the agent to close its
   provider connection while the reply is still open (`provider_eof`), an
   `aborted` error and an `interrupted` idle outcome. There is no final usage
   or completion marker. This is evidence of local cancellation only.

## Minimum replay subset and cost inputs

| Field | Observed contract and accounting consequence |
| --- | --- |
| `model` | `synthetic` selects the fixture model. A real model and route determine tokenization and rates. The core owns those choices. |
| `messages` | Count the full history on **each** call, including role and message framing, system context, user text, assistant function names, call IDs and JSON arguments, and matching tool results. Tool calls use null content. Tool results link by `tool_call_id`. Count actual text before normalization. |
| `tools` | Include all names, descriptions, schemas and framing every time. The pin advertises `edit`, `opencode_worktree_remove`, `shell` and `write`. Only one edit and one foreground test are exercised. Advertisement grants no permission. |
| `max_completion_tokens` | Reserve for up to 1,024 output tokens per request, including generated tool calls. A tool round trip starts a new estimate with the expanded input. |
| `stream`, `stream_options.include_usage` | Both true. These control delivery and reporting. Each complete stream has a single choice at index zero, one assistant delta, an empty delta with `tool_calls` or `stop` and usage, then `data: [DONE]` with a blank line. |

Replay covers only these single-line `data: ` events with LF delimiters.
The gateway [joins other stream shapes](../spec/gateway.md) into this format.
Unknown fields, other tool arguments, malformed events and truncated
completions fail replay. The deliberate interrupt is checked separately.
Images, parallel calls and reasoning fields remain out of scope; split
arguments are accepted through the gateway join. The fake supplies
illustrative prompt, completion and total token counts. Replay checks them
against OpenCode's input and output counts. They do not measure billable
tokens or establish prices. An interrupted stream without valid settlement
keeps its reservation under the
[offline gateway contract](../spec/gateway.md).

For chat routes the core supplies a model-specific counter that must include
message framing and tool schemas. The [adapter](../../src/outpost/adapters/openrouter.py)
adds provider controls after counting. Its injected transport must deliver
complete SSE events, include numeric USD `usage.cost` in the final choice
event and honor a cancellation event even during a blocked read. The core
checks access every 50 ms during delivery. It buffers the reply before
returning it, so callers receive no incremental output. Offline tests add
synthetic costs to the recording. The [live transport](../spec/live.md) meets the same contract.

## Worker boundary

The [worker](../spec/worker.md) runs this pin inside the session's
devcontainer, next to the repository files and tests. Its launcher process
stays outside, holds the session token and passes each model request to the
scoped core endpoint. The container receives neither the token nor a
provider key. Each model request signals agent activity. The heartbeat
thread never calls that callback.

The core owns the container and requests its deletion. It has a separate path for [real repositories](../spec/real-repositories.md),
which the owner selects in the [live settings](../spec/live.md#live-core). On the other path, without a live model
the worker accepts only the fixture repository. With one it accepts a
[small text repository](../spec/worker.md) and still drives the same three
turns: one edit, one test, one closing message. It replaces the four recorded
tool definitions with an exact edit and `sh test.sh`, because the model would
otherwise be offered tools that OpenCode denies. A task that needs more turns,
more than one edited file or a larger repository fails there.
