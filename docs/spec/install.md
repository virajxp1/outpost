# Installing packages without a network

The agent for a [real repository](real-repositories.md) needs the repository's npm
packages, but its container has no network. The core therefore
[downloads](packages.md) what the lockfile pins, the
[worker](../../src/outpost/worker/packages.py) asks the core for those files, and
npm installs them from a small server inside the container.

The owner's settings in the core name an [image](../../src/outpost/kernel/images.py)
and up to five install folders. Neither the repository nor the agent can change
them. Nothing selects this path yet.

| ID | Behavior | Verification |
| --- | --- | --- |
| INSTALL-1 | After the worker proves its session, read the lockfiles of the assigned commit, download their files and list each registry path with its hash. Serve each file by its hash. Answer a repeated request again without a new download. | [test_worker_gets_the_files_of_its_lockfiles](../../tests/test_dependencies.py) |
| INSTALL-2 | Give the same answer for a hash that another task uses and one that does not exist. Accept no write. Require the session's token for each request. | [test_worker_learns_nothing_about_other_files, test_packages_need_the_session_token](../../tests/test_dependencies.py) |
| INSTALL-3 | Hash a file again when the core reads it, when the worker receives it and when npm installs it. Never use one that differs. | [test_changed_cache_file_is_not_served](../../tests/test_dependencies.py), [test_worker_checks_the_hash_again](../../tests/test_worker_packages.py), [real Docker](../../scripts/check_install.py) |
| INSTALL-4 | End the task and name the package if a lockfile breaks a [rule](packages.md), or if two folders give one file two hashes. Contact nothing first. Keep the task if the registry does not answer, and let the worker say so. The worker contacts the core before the download, because a silent start ends after six minutes. | [test_refused_lockfile_ends_the_task, test_two_folders_cannot_disagree_about_a_file, test_outage_is_not_a_refusal](../../tests/test_dependencies.py), [test_core_answers](../../tests/test_worker_packages.py) |
| INSTALL-5 | Keep the files in the cache until the session ends, then release them. This includes a session that ends during its download or is killed while it installs. | [test_end_of_a_session_frees_the_cache, test_cancel_during_a_download_frees_the_cache](../../tests/test_dependencies.py), [real Docker](../../scripts/check_install.py) |
| INSTALL-6 | Install before any code of the repository runs. Send the files as one stream, then run `npm ci --ignore-scripts` in each folder against a server on the loopback interface that knows only the listed paths. Our flags override the repository's `.npmrc`. Stop the server and delete its files before the agent starts. Allow ten minutes for each part. Give each failure a fixed reason, and never quote npm. | [test_install_feeds_checked_files, test_failed_install_has_a_fixed_reason, test_failed_transfer](../../tests/test_worker_packages.py), [test_packages_come_before_the_agent](../../tests/test_real_worker.py), [real Docker](../../scripts/check_install.py) |
| INSTALL-7 | Refuse a repository that tracks a file or link in the `node_modules` of an install folder, because npm would replace it. Do so before any download. | [test_tracked_packages_refused](../../tests/test_worker_packages.py), [test_tracked_packages_stop_before_any_download](../../tests/test_real_worker.py) |
| INSTALL-8 | Accept only an image from the built-in list, pinned by digest, and at most five different install folders. A real repository without these settings is an error. | [test_owner_settings, test_images_are_pinned](../../tests/test_worker_packages.py), [test_real_launch_passes_the_environment](../../tests/test_local.py) |
| INSTALL-9 | Never pull an image. If one is missing, tell the owner the exact command. | [test_missing_image_names_the_command](../../tests/test_worker_packages.py), [test_owner_reads_the_command_for_a_missing_image](../../tests/test_real_worker.py) |
| INSTALL-10 | Limit the container to 4 GiB of memory without swap, 2 CPUs, 512 processes, 2.5 GiB of files in memory and 60 minutes. Keep it without a network, capabilities, a writable root, root rights or the Docker socket. | [test_container_limits](../../tests/test_worker_packages.py), [real Docker](../../scripts/check_install.py) |

## Evidence for the security review

The [real Docker check](../../scripts/check_install.py) has one function for each
question that needs a container.

| Question | Evidence |
| --- | --- |
| Can the container reach any address, including the host, DNS and cloud metadata? | `check_network` |
| Can a lockfile make the core contact another address? | [test_only_the_exact_registry_address](../../tests/test_lockfile.py), [test_refused_lockfile_ends_the_task](../../tests/test_dependencies.py) |
| Can a wrong or swapped file be used? | [test_changed_cache_file_is_not_served](../../tests/test_dependencies.py), `check_attack` |
| Can one task affect another? | [test_worker_learns_nothing_about_other_files](../../tests/test_dependencies.py) |
| Can hostile files in the workspace harm the host? | [test_hostile_entry](../../tests/test_workspace.py) |
| Can it exhaust the computer or its disk? | `check_limits`, [test_total_size_never_passes_the_limit](../../tests/test_package_cache.py) |
| Is everything gone after a kill? | `check_session` |
| Can a package run code during the install? | `check_attack` |

## Limits

- The packages, npm's copy of them and OpenCode's own files share 734 MiB at `/tmp`,
  so the downloads can hold about 360 MiB. The installed files and the repository
  share 1,792 MiB.
- Install scripts do not run, so a package that needs one may not work.
- A repository whose `.npmrc` sends a package scope to another registry cannot
  install, because the container reaches none.
- The image brings the C++ library that OpenCode needs. OpenCode's own copy would
  reach the agent's commands through `LD_LIBRARY_PATH`, so this path never sets it.
- Docker needs at least 4 GiB of memory for the full limit.

```sh
uv run --locked --extra core python scripts/check_install.py
```

This needs local Docker, the pinned images and the public npm registry. Add
`--public` to install the lockfile of one public repository and report its time,
memory and disk.
