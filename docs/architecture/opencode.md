# OpenCode protocol fixture

Run the [offline replay](../../tests/test_opencode_contract.py) from the
repository root. It needs neither OpenCode nor a provider. It applies the
recorded replacement in memory and checks the result of a fixed test without
executing any command from the trace.

```sh
UV_OFFLINE=1 uv run --locked --extra core pytest -q tests/test_opencode_contract.py
```

## Record with a real server

Opt in on macOS arm64 with the standalone **OpenCode 2.4.6** executable.
Its SHA-256 must be
`d70e06a81dd8649f8b7fec89a3064d1f4690b05f356b10df7f0beec3ce6a250f`.
Set `OPENCODE_BIN` to its absolute path, or use the matching executable on
PATH. The [recorder](../../scripts/record_opencode.py) also looks for
Conductor's bundled copy under
`~/Library/Application Support/com.conductor.app/agent-binaries/opencode/2.4.6/opencode`.
It never installs or updates OpenCode. With locked dependencies cached, run:

```sh
export UV_OFFLINE=1
uv run --locked --extra core python scripts/record_opencode.py
uv run --locked --extra core python scripts/record_opencode.py
git diff --exit-code -- tests/fixtures/opencode/
```

Each invocation checks the binary before launch and the version via
`GET /api/info`. The recorder starts `serve --hostname 127.0.0.1 --port 0`
with a temporary working directory, home, explicit environment and random
server password. The macOS network profile permits outbound connections from
OpenCode and its children only to the fake provider's loopback port. Model
discovery downloads and updates are disabled. The client connects directly
to loopback. No provider key is configured. A changed recording fails before
overwriting the fixture. Live recording stays outside CI. This pin establishes
the macOS exchange only. Verify the target Linux build separately.

## How to read the trace

The [trace](../../tests/fixtures/opencode/trace.json) stores provider POST
bodies in order. Restore each request by adding the top-level `tools` array
to `calls[i].request`. Responses are the exact SSE bodies sent by the fake.
The recorder rejects duplicate JSON fields in API responses and provider
requests before normalization. It replaces the temporary directory and date in the system message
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
   `{}` returns `{"interrupted":true}`. Require EOF at the provider, an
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

The SSE parser covers only these single-line `data: ` events with LF
delimiters. Unknown fields, other tool arguments, malformed events and
truncated completions fail replay. The deliberate interrupt is checked
separately. No images, parallel calls, split arguments or reasoning fields
are covered. The fake supplies illustrative prompt, completion and total
token counts. Replay checks them against OpenCode's input and output counts.
They do not measure billable tokens or establish prices. An interrupted
stream without valid settlement keeps its reservation under the
[offline gateway contract](../spec/gateway.md).

For chat routes the core supplies a model-specific counter that must include
message framing and tool schemas. The [adapter](../../src/outpost/adapters/openrouter.py)
adds provider controls after counting. Its injected transport must deliver
complete SSE events, include numeric USD `usage.cost` in the final choice
event and honor a cancellation event even during a blocked read. The core
checks access every 50 ms during delivery. It buffers the reply before
returning it, so callers receive no incremental output. Offline tests add
synthetic costs to the recording. No network transport ships here.

## Local worker boundary

The [worker check](../spec/worker.md) runs this macOS pin on a private
copy of the two known fixture files. It ignores project configuration and
restricts outbound connections to the loopback provider bridge. The bridge
passes requests through the scoped core model endpoint. Only the launcher
holds the session token. Each provider request signals agent activity.
The heartbeat thread never calls that callback.

The repository devcontainer runs the test independently before and after
the edit. The launcher retains the Docker context until the core requests
deletion. Running OpenCode itself in Docker and accepting arbitrary
repositories remain outside this fixture path.
