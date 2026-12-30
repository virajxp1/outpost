# Downloading npm packages

A worker container has no network, so the core must bring the packages that a
repository needs. The [lockfile reader](../../src/outpost/features/lockfile.py)
lists the files that `package-lock.json` pins. The
[downloader](../../src/outpost/adapters/npm.py) gets each one from the public
registry, and the [cache](../../src/outpost/features/packages.py) keeps it under
its SHA-512 hash. The core never unpacks or runs a package.

Treat the lockfile, the registry's answers and the name service as written by an
attacker. A file counts only if its bytes match the hash in the lockfile. The
[install step](install.md) hands the files to the [real worker](live.md#live-core). The
tests use a local stand-in for the registry.

| ID | Behavior | Verification |
| --- | --- | --- |
| PKG-1 | Read `package-lock.json` for one install folder from a full commit ID in the core's mirror. The first task's commit on the default branch must hold the same file. Refuse a missing file, a link, a folder, a file over 8 MiB, any `npm-shrinkwrap.json` beside it, JSON that is not valid or repeats a field, and a `lockfileVersion` other than 2 or 3. Name the package or file in the reason, with unusual characters escaped. | [test_reads_the_pinned_commit, test_unusable_lockfile_in_git, test_hostile_tree_order, test_shrinkwrap_beside_a_lockfile, test_unreadable_lockfile, test_lockfile_size_and_version, test_deep_nesting_is_cheap, test_message_hides_odd_characters](../../tests/test_lockfile.py) |
| PKG-2 | List each pinned file once, however often it is installed. Follow an alias to the real package name. | [test_selects_pinned_packages](../../tests/test_lockfile.py) |
| PKG-3 | Build each address from the checked name and version, and require the lockfile to hold exactly that text. This refuses every other host, IP address, port, user name, query, `..`, encoded slash, `file:`, Git and `http:` address, and a missing one. Refuse links and folders outside `node_modules`, a field with the wrong type, and two hashes for one file. Check every entry, even one for another platform, before any contact. | [test_only_the_exact_registry_address, test_bad_location, test_bad_field, test_one_file_has_one_hash](../../tests/test_lockfile.py), [test_package_cannot_name_another_file](../../tests/test_npm_registry.py) |
| PKG-4 | Require exactly one SHA-512 hash for every package. Refuse a missing hash, SHA-1 or another algorithm, several hashes and an unusual spelling of the same bytes. | [test_needs_one_sha512](../../tests/test_lockfile.py) |
| PKG-5 | Select for Linux, arm64 and musl with npm's rules for `os`, `cpu` and `libc`. Leave out an optional package for another platform. Refuse a required one. A package without a hash is accepted only inside a pinned package that bundles its own dependencies. | [test_platform, test_bundled_packages](../../tests/test_lockfile.py) |
| PKG-6 | Send only a GET over HTTPS to `registry.npmjs.org`, with its certificate checked, no credentials and no proxy. | [test_download, test_proxy_settings_are_ignored, test_certificate_must_match](../../tests/test_npm_registry.py) |
| PKG-7 | Refuse every redirect and contact nothing else. | [test_redirect](../../tests/test_npm_registry.py) |
| PKG-8 | Refuse a file that does not match its hash, is cut short, passes the size limit or comes with a status other than 200. Require the registry to state the size first, because Python's HTTP client can read a chunked reply without a limit. | [test_wrong_bytes, test_too_large, test_size_must_be_stated](../../tests/test_npm_registry.py) |
| PKG-9 | Try a failed connection, an incomplete reply, a server error or a rate limit three times. Then report an outage, not a fault in the task. End any reply when the time is up, however slowly it arrives. Report a full disk as itself. | [test_dropped_connection_is_tried_again, test_outage, test_deadline_ends_a_slow_reply, test_deadline_ends_a_closing_reply, test_deadline_covers_every_address, test_disk_error_is_not_an_outage](../../tests/test_npm_registry.py) |
| PKG-10 | Look the name up once per task and connect only to the addresses that were checked. If any answer is not a public internet address, use none of them. | [test_internal_address, test_public_address, test_name_is_looked_up_once, test_lookup_failures, test_next_address_is_tried, test_retry_starts_with_another_address](../../tests/test_npm_registry.py) |
| PKG-11 | Keep the cache in owner-only folders. Download a file that is already there only if it is damaged. | [test_download_once_and_read, test_folder_must_be_private](../../tests/test_package_cache.py) |
| PKG-12 | Give a task only the files on its own list, and nothing after it ends. | [test_serves_only_the_tasks_list](../../tests/test_package_cache.py) |
| PKG-13 | Hash a file again on every read. Never return changed, cut, oversized or linked bytes. The next task downloads the file again. | [test_changed_file_is_never_served, test_grown_file_is_repaired](../../tests/test_package_cache.py) |
| PKG-14 | After a failure keep only complete, checked files, so a retry continues from there. | [test_failed_download_leaves_nothing](../../tests/test_package_cache.py) |
| PKG-15 | Accept at most 3,000 packages, 64 MiB each and 1 GiB per task, counting files already in the cache. Allow ten minutes for all downloads. | [test_task_limits, test_cached_files_count_for_the_task, test_time_limit](../../tests/test_package_cache.py) |
| PKG-16 | Store at most 2 GiB, plus the one file that each task is downloading. Reserve a full 1 GiB for each running task, or more if other tasks stored more of its list. Then remove the files that were used longest ago until the rest fits. | [test_oldest_unused_files_go_first, test_total_size_never_passes_the_limit, test_long_list_cannot_protect_more_than_the_limit](../../tests/test_package_cache.py) |
| PKG-17 | Never remove a file on a running task's list, also when another process holds it. If two tasks already hold the cache, tell a third to try later. | [test_files_in_use_stay, test_file_replaced_during_a_read, test_two_users_at_once, test_other_process_keeps_its_files_until_it_dies](../../tests/test_package_cache.py) |
| PKG-18 | After a crash the next task removes what the dead one left and gets its space back. Leave files alone that the cache did not create. | [test_crash_leaves_a_usable_cache, test_unknown_files_are_left_alone](../../tests/test_package_cache.py) |

## Using it

1. `read_lockfile(mirror, base, folder, first=...)` returns the lockfile's bytes.
2. `select_packages(data)` returns the packages, each with its `path` on the
   registry and its `digest`.
3. `PackageCache(root).hold(packages, Registry())` downloads what is missing. Inside
   the `with` block, `read(digest)` returns checked bytes for that task's list.

`PackageRefused` means the task cannot run and its text is safe to show the owner.
`PackagesUnavailable` means a later try can work. After a restart, call `hold`
again with the same packages.

## How it follows npm

The rules come from npm 11: its `package-lock.json` page, `@npmcli/arborist`
and `npm-install-checks`.

- npm reads `packages` and ignores the older `dependencies` list beside it.
- Many lockfiles do not record `libc`. npm then installs the files for both C
  libraries, so the core downloads both.
- npm also leaves out an optional package that does not support the Node version,
  and packages that only an omitted package needs. The core downloads them anyway,
  because an unused file is harmless and a missing one is not.
- `lockfileVersion` 1 makes npm ask the registry for missing facts. Version 4 marks
  packages that npm changes after the download. Neither works here.

## Limits

- Every package needs a hash and a registry address. Workspaces, local folders,
  Git dependencies, private registries and other package managers are refused.
- The core trusts the certificate authorities of its own machine. A false registry
  can delay or stop a download, but cannot change a file.
- A lookup that hangs is abandoned after 20 seconds. Its thread ends by itself.
- Deleting the cache folder is safe while no task runs.
