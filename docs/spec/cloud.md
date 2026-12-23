# Cloud networking and core storage

The [cloud policy module](../../src/outpost/features/registry.py) defines what a
worker may reach through the core and how the core keeps its durable files. The
owner and operator rely on it before the first Compute Engine deployment.
These checks are offline: synthetic Git data, local TLS creation and injected
registry replies. Real GCP network isolation and restart evidence remain with
the [roadmap phase 2 cloud canary](../product/roadmap.md#2-isolate-each-cloud-session).

Run `uv run --locked --extra core pytest -q tests/test_cloud_policy.py`.

| ID | Behavior | Verification |
| --- | --- | --- |
| CLOUD-1 | Require one dedicated project network and separate RFC 1918 core and worker subnets. Refuse the default network, overlapping or public ranges, public core or resolver addresses, GCP-reserved subnet addresses and invalid listener ports. Bind the worker listener to the core's private address and TLS port. | [test_dedicated_network_and_private_listener](../../tests/test_cloud_policy.py), [test_refuse_unsafe_network_values](../../tests/test_cloud_policy.py), [test_refuse_overlapping_network](../../tests/test_cloud_policy.py) |
| CLOUD-2 | Resolve only allowlisted registry names, and only through the core's private resolver. Refuse lookups through any other server, unapproved names and literal metadata addresses. | [test_resolution_only_through_core_resolver](../../tests/test_cloud_policy.py) |
| CLOUD-3 | Permit GET and HEAD downloads from approved HTTPS registry endpoints and allowlisted redirect hops, following at most five redirects, passing the remaining cumulative response-size budget plus one as the fetch read cap before it reads, and refusing an oversized or truncated reply. Hide registry URLs from repr output. Refuse uploads and other methods, non-HTTPS or out-of-policy endpoints, embedded credentials, non-default ports, fragments, malformed, missing or excessive redirects and loops. | [test_permitted_download_follows_allowlisted_redirect](../../tests/test_cloud_policy.py), [test_refuse_registry_uploads](../../tests/test_cloud_policy.py), [test_refuse_out_of_policy_endpoints](../../tests/test_cloud_policy.py), [test_refuse_redirect_outside_allowlist](../../tests/test_cloud_policy.py), [test_redirect_limit_and_download_size](../../tests/test_cloud_policy.py), [test_repr_hides_registry_urls](../../tests/test_cloud_policy.py) |
| CLOUD-4 | Allow only POST model requests to the core's private listener for an owner-approved model at `/tasks/<number>/<session>/model`. Require the gateway certificate pin from the core's persisted identity; refuse malformed, unknown or untrusted pins, invalid network/model/registry inputs and any other endpoint, path or method. | [test_permitted_model_route_and_pinned_identity](../../tests/test_cloud_policy.py), [test_refuse_untrusted_pins](../../tests/test_cloud_policy.py), [test_refuse_model_outside_policy](../../tests/test_cloud_policy.py), [test_refuse_invalid_policy_inputs](../../tests/test_cloud_policy.py) |
| CLOUD-5 | Keep the task database, mirrors, handoff artifacts and gateway identity across core restart in one owner-only storage directory, with an optional mount requirement for deployment. Refuse symlinked or shared roots, linked or foreign database and artifact paths, missing identity or database beside existing durable state, and incomplete, damaged, expired, not-yet-valid or mismatched identity files; create identities atomically without replacing an existing directory, provide explicit rotation even for unusable identities and cleanup of stale identity leftovers, and never silently rotate a persisted pin. | [test_restart_retains_core_state](../../tests/test_cloud_policy.py), [test_storage_refuses_unsafe_or_damaged_identity](../../tests/test_cloud_policy.py), [test_storage_refuses_damaged_identity_and_linked_state](../../tests/test_cloud_policy.py), [test_storage_refuses_missing_durable_state](../../tests/test_cloud_policy.py), [test_identity_creation_is_atomic](../../tests/test_cloud_policy.py), [test_private_read_refuses_negative_limit](../../tests/test_cloud_policy.py), [test_identity_validity_and_rotation](../../tests/test_cloud_policy.py), [test_open_cleans_stale_identity_leftovers](../../tests/test_cloud_policy.py), [test_storage_mount_and_concurrent_open](../../tests/test_cloud_policy.py) |

The default registry allowlist is host-level, not path-level. Update it with
policy evidence and verify the real redirect hops in the phase 2 cloud canary;
permitted registries and networked CI remain exposure risks described in the
[cloud setup guide](../engineering/cloud.md#residual-risk). The policy and
storage primitives here are not yet wired into the live core; the phase 2
cloud canary must exercise them live before any deployment is trusted.
