# Private owner and jump-host access

The owner service listens on loopback and is exposed privately through
[Tailscale Serve](../../src/outpost/features/access.py). The configured owner
is checked at that trusted loopback boundary, and live session access is
routed through the jump host to one active session. These checks use fake
transports and local HTTP clients only: no Tailscale, GCP or worker network
calls. The [cloud setup guide](../engineering/cloud.md) gives the manual
Serve command. Actual private-route evidence on a cloud VM remains with the
[roadmap phase 2 cloud canary](../product/roadmap.md#2-isolate-each-cloud-session).

Run `uv run --locked --extra core pytest -q tests/test_private_access.py`.

| ID | Behavior | Verification |
| --- | --- | --- |
| ACCESS-1 | Expose only the loopback owner listener through a private HTTPS Tailscale Serve route. Refuse Funnel, public or non-loopback targets, invalid listener ports and malformed owner logins; never expose the private worker listener. Enable the route through the injected Serve transport and disable it when the core stops. | [test_tailscale_serve_exposes_loopback_owner_only](../../tests/test_private_access.py), [test_tailscale_serve_refuses_public_or_invalid_route](../../tests/test_private_access.py), [test_tailscale_serve_refuses_invalid_owner_and_listener](../../tests/test_private_access.py), [test_run_core_uses_private_access_and_closes_on_stop](../../tests/test_private_access.py) |
| ACCESS-2 | Accept the configured owner login only from exactly one `Tailscale-User-Login` and one official `Tailscale-Headers-Info` header on the loopback owner surface. Reject absent, wrong, duplicated, ambiguous or non-ASCII identity values. | [test_owner_boundary_accepts_only_configured_owner](../../tests/test_private_access.py), [test_owner_boundary_rejects_missing_or_wrong_identity](../../tests/test_private_access.py) |
| ACCESS-3 | Reject untrusted identity headers, including Funnel markers, non-Tailscale proxy identity headers and underscore variants. Reject non-loopback peers and identity asserted on the worker surface. Require both the boundary identity and owner bearer secret for owner HTTP routes. | [test_owner_boundary_rejects_untrusted_identity_headers](../../tests/test_private_access.py), [test_owner_boundary_rejects_non_loopback_peer_and_worker_surface](../../tests/test_private_access.py), [test_http_boundary_rejects_identity_and_public_route_problems](../../tests/test_private_access.py) |
| ACCESS-4 | Let the verified owner open agent, shell and single-port forwarding channels through the jump host for a matching STARTING or RUNNING session. Refuse wrong task or session, inactive or unknown sessions, malformed kinds or ports, loopback or public session targets and openings above the active-forward limit. Close a grant if the session closes while the jump host is connecting; a failed jump-host open leaves no active grant. | [test_owner_accesses_live_session_through_jump_host](../../tests/test_private_access.py), [test_owner_access_rejects_wrong_or_inactive_session](../../tests/test_private_access.py), [test_jump_access_refuses_public_target_and_cleans_up_transport_error](../../tests/test_private_access.py), [test_access_request_validates_kind_and_scoped_port](../../tests/test_private_access.py), [test_loopback_target_and_forward_limit_are_refused](../../tests/test_private_access.py) |
| ACCESS-5 | Remove access when the session closes: cancellation, worker result closure and runner reaping tear down every active forward, and checking an existing connection or opening another is denied after closure or revocation. Deleting one forward closes only that channel; duplicate connection identifiers fail closed. Retain and retry failed jump-host closes on the next reap, and close all channels while disabling Serve when the core stops. Rechecking a connection also denies it when the bound session is no longer live. | [test_cancel_closes_all_active_forwards_and_denies_reconnections](../../tests/test_private_access.py), [test_session_closure_on_worker_result_or_cancel_closes_forwards](../../tests/test_private_access.py), [test_open_closes_grant_if_session_closes_during_jump_connect](../../tests/test_private_access.py), [test_duplicate_jump_connection_fails_closed](../../tests/test_private_access.py), [test_cleanup_failure_is_retried_and_close_disables_serve](../../tests/test_private_access.py), [test_owner_can_disconnect_one_forward_and_worker_privileges_stay_separate](../../tests/test_private_access.py), [test_direct_access_checks_revocation_and_single_engine_binding](../../tests/test_private_access.py) |
| ACCESS-6 | Keep owner and worker privileges separate. Access routes exist only on the owner surface, worker tokens do not authorize owner access, Tailscale identity does not authorize worker routes, and jump-host targets carry only the session's private address and scoped channel, never owner or worker secrets. | [test_owner_can_disconnect_one_forward_and_worker_privileges_stay_separate](../../tests/test_private_access.py), [test_owner_accesses_live_session_through_jump_host](../../tests/test_private_access.py) |

The `TailscaleServe` and `JumpTransport` boundaries are injected. `run_core`
accepts the `PrivateAccess` object as `access=`, closes its active channels and
disables its Serve route on stop; the cloud launcher supplies the real
transports when the phase 2 cloud canary verifies them. The offline checks
prove the route arguments, owner boundary, session authorization, scoping,
teardown paths and core stop wiring. They do not prove a live tailnet path,
which the phase 2 cloud canary must exercise on a real VM.
