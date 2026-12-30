# Installing packages without a network

The agent for a [real repository](real-repositories.md) needs the repository's npm
packages, but its container has no network. The core therefore
[downloads](packages.md) what the lockfile pins, the
[worker](../../src/outpost/worker/packages.py) asks the core for those files, and
npm installs them from a small server inside the container.

Each of the [owner's checks](owner-checks.md) gets its own container and installs
the packages again. The owner's settings in the core name an [image](../../src/outpost/kernel/images.py)
and up to five install folders. Neither the repository nor the agent can change
them. The [real worker](live.md#live-core) selects this path.

| ID | Behavior | Verification |
| --- | --- | --- |
| INSTALL-1 | After the worker proves its session, read the lockfiles of the assigned commit, download their files and list each registry path with its hash. Serve each file by its hash. Answer a repeated request again without a new download or another look at the repository. | [test_worker_gets_the_files_of_its_lockfiles](../../tests/test_dependencies.py) |
| INSTALL-2 | Give the same answer for a hash that another task uses and one that does not exist. Accept no write. Keep at most four files in memory for one worker, however slowly it reads. Require the session's token for each request. | [test_worker_learns_nothing_about_other_files, test_packages_need_the_session_token, test_slow_readers_cannot_fill_the_cores_memory, test_file_counts_as_open_until_it_is_sent](../../tests/test_dependencies.py) |
| INSTALL-3 | Hash a file again when the core reads it, when the worker receives it and when npm installs it. Never use one that differs. | [test_changed_cache_file_is_not_served](../../tests/test_dependencies.py), [test_worker_checks_the_hash_again](../../tests/test_worker_packages.py), [real Docker](../../scripts/check_install.py) |
| INSTALL-4 | End the task and name the package if a lockfile breaks a [rule](packages.md), or if two folders give one file two hashes. Contact nothing first. Keep the task if the registry does not answer, and let the worker say so. The worker contacts the core before the download, because a silent start ends after six minutes. | [test_refused_lockfile_ends_the_task, test_two_folders_cannot_disagree_about_a_file, test_outage_is_not_a_refusal](../../tests/test_dependencies.py), [test_core_answers](../../tests/test_worker_packages.py) |
| INSTALL-5 | Keep the files in the cache until the session ends, then release them. This includes a session that ends during its download or is killed while it installs. An ended session stops before its next file and does not delay another task. | [test_end_of_a_session_frees_the_cache, test_cancel_during_a_download_frees_the_cache, test_ended_download_does_not_block_the_next_task](../../tests/test_dependencies.py), [real Docker](../../scripts/check_install.py) |
| INSTALL-6 | Install before any code of the repository runs. Send the files as one stream, then run `npm ci --ignore-scripts` in each folder against a server on the loopback interface that knows only the listed paths. Our flags override the repository's `.npmrc`, which could otherwise name a program to run as Git, skip the install, move it to another folder or leave out the programs that npm scripts call. Stop the server and delete its files before the agent starts. Allow five minutes to send and seven to install, so that every part fits in the task's hour. The checks of the base, with their own limit, and the download fit in the 30 minutes that a task may take to start. Give each failure a fixed reason, and never quote npm. A file that npm could not write in full is a failure, although npm only warns about it. So is a missing package that is neither optional nor a peer. | [test_install_feeds_checked_files, test_every_part_fits_in_the_start_of_a_task, test_failed_install_has_a_fixed_reason, test_script_reports_what_npm_only_warns_about, test_success_needs_every_required_package, test_repository_cannot_leave_out_the_programs, test_slow_transfer_does_not_blame_the_disk, test_failed_transfer](../../tests/test_worker_packages.py), [test_packages_come_before_the_agent](../../tests/test_real_worker.py), [real Docker](../../scripts/check_install.py) |
| INSTALL-7 | Refuse a repository that tracks a file or link in the `node_modules` of an install folder, because npm would replace it, or whose install folder has no `package.json`. Do so before any download. | [test_tracked_packages_refused, test_install_folder_needs_its_own_package_file](../../tests/test_worker_packages.py), [test_tracked_packages_stop_before_any_download](../../tests/test_real_worker.py) |
| INSTALL-8 | Accept only an image from the built-in list, pinned by digest, and at most five different install folders. A real repository without these settings is an error. | [test_owner_settings, test_images_are_pinned](../../tests/test_worker_packages.py), [test_real_launch_passes_the_environment](../../tests/test_local.py) |
| INSTALL-9 | Never pull an image. If one is missing, tell the owner the exact command. | [test_missing_image_names_the_command](../../tests/test_worker_packages.py), [test_owner_reads_the_command_for_a_missing_image](../../tests/test_real_worker.py) |
| INSTALL-10 | Limit the container to 4 GiB of memory without swap, 2 CPUs, 512 processes, 2.5 GiB of files in memory and 60 minutes. Keep it without a network, capabilities, a writable root, root rights or the Docker socket. | [test_container_limits](../../tests/test_worker_packages.py), [real Docker](../../scripts/check_install.py) |

## Evidence for the security review

The [real Docker check](../../scripts/check_install.py) has one function for each
question that needs a container.

| Question | Evidence |
| --- | --- |
| Can the container reach any address, including the host, DNS, cloud metadata and link-local ones? | `check_network` |
| Can it open a vsock socket, the direct line from a virtual machine to its host? | `check_vsock` |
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
- A Git dependency cannot install, and npm skips an optional one.
- The repository's `.npmrc` can leave out optional and peer packages.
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
