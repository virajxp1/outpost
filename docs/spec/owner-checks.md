# The owner's checks

After the agent finishes in a [real repository](real-repositories.md), the
[worker](../../src/outpost/worker/checks.py) runs the owner's check commands on
the files of the commit. Agent code, its packages and everything in a container
are untrusted, so each command gets its own fresh container, with the packages
[installed](install.md) again from the core's files.

The commands stand in the owner's
[settings](../../src/outpost/kernel/images.py) in the core, beside the image and
the install folders. Neither the repository nor the agent can change them. They
appear in a public draft, so never put a secret in one. The
[real worker](live.md#live-core) selects this path.

| ID | Behavior | Verification |
| --- | --- | --- |
| CHECK-1 | Run each command with `sh` in a new container without a network, on exactly the committed files. Close the previous container first. The agent's processes, packages, changed tools and other files, and those of an earlier command, are gone. | [test_nothing_the_agent_left_can_pass_a_check, test_each_command_gets_its_own_container, test_checks_run_on_the_committed_files](../../tests/test_owner_checks.py), [real Docker](../../scripts/check_install.py) |
| CHECK-2 | Before the agent starts, run every command on the untouched base. If one does not pass, refuse the task and name the check by its number. Call no model. The worker then gives up with that reason, so the task ends as FAILED at once ([TASK-21](tasks.md)). | [test_failure_on_the_base_refuses_the_task](../../tests/test_owner_checks.py), [real Docker](../../scripts/check_install.py) |
| CHECK-3 | Send no checkpoint and no result before all commands pass on the change. If one does not pass, end the task as FAILED at once with that reason. If the worker is lost during the checks, the task ends as LOST. In both cases the agent's work is lost and nothing is published. | [test_no_checkpoint_before_the_checks_pass, test_contact_survives_the_end_of_the_agent](../../tests/test_owner_checks.py), [test_change_may_remove_what_a_linked_agents_file_names](../../tests/test_real_worker.py), [real Docker](../../scripts/check_install.py) |
| CHECK-4 | A command passes only if it exits with 0 within its time and prints at most 1 MiB. Tell a failed command, a slow one and a noisy one apart with fixed reasons. A lost container is none of these and ends the task with a general reason. Drop the output. It never reaches GitHub, Discord or a log. Set `CI=true`, so that test tools do not write new expected results. | [test_fault_has_a_fixed_reason, test_lost_container_is_not_a_failed_check, test_every_reason_is_known, test_command_results_differ, test_both_streams_count_as_output](../../tests/test_owner_checks.py), [real Docker](../../scripts/check_install.py) |
| CHECK-5 | Allow one to five commands. Each gets five minutes, or up to ten if the owner says so. One run of all commands, with its containers and packages, gets 15 minutes, and a task has two runs. Count 30 seconds for each container and 90 for each install folder. Refuse settings that need more when the core starts, with the sum. Stop a run at 15 minutes. | [test_settings_that_cannot_fit_are_refused_at_the_start, test_a_run_never_passes_its_budget](../../tests/test_owner_checks.py), [test_owner_settings, test_every_part_fits_in_the_start_of_a_task](../../tests/test_worker_packages.py) |
| CHECK-6 | Say in the draft that the worker reported these commands as passed, and on which commit. Say too that the core did not check that itself. The core writes this text from the report in CHECK-10 and the commands that the task had when it started, even if the settings change later. A task without checks opens its draft without a text, as before. | [test_draft_names_the_checks_of_its_own_task, test_sandbox_draft_has_no_text](../../tests/test_publication.py), [test_text_names_the_commands_and_the_commit](../../tests/test_draft_text.py), [test_draft_text_is_sent_only_with_checks](../../tests/test_github_live.py), [test_passes_on_the_settings_of_the_backend](../../tests/test_keep_awake.py) |
| CHECK-7 | Add a fixed warning if the branch changes test files, `package.json`, the settings of lint, type or test tools, or a file that a check command names. The core decides this from the verified commit, by file name. | [test_owner_sees_the_warning_in_the_draft, test_recovered_branch_without_a_draft_warns_in_the_panel](../../tests/test_publication.py), [test_change_that_can_weaken_a_check, test_change_to_a_file_that_a_check_names, test_other_change_has_no_warning](../../tests/test_draft_text.py), [test_changed_files_of_the_whole_branch](../../tests/test_ancestry.py) |
| CHECK-8 | When a task continues a draft, bring its text up to date after the push. Change only the section between Outpost's two markers, only in the task's own open draft, and only after the same checks as before every other write. If a marker is missing or repeated, or the text would pass GitHub's limit, leave the text alone and show that and the warning in the task's activity. Do the same when a lost task's checked work is saved to the branch. If there is no draft yet, show only the warning. | [test_only_the_marked_section_changes](../../tests/test_draft_text.py), [test_update_only_the_section, test_damaged_section_is_never_written, test_text_over_the_limit_of_github_is_left_alone, test_no_update_after_a_change](../../tests/test_github_live.py), [test_continuation_updates_the_text_of_its_draft, test_recovered_continuation_updates_the_text, test_damaged_text_is_left_alone_and_the_panel_warns](../../tests/test_continuation.py) |
| CHECK-9 | Give the number of added and removed lines of the branch by kind: code, tests, generated files, docs and configuration. The core counts them in the verified commit and sorts by file name. An unknown file is code. This is information only and decides nothing. No file name enters the text. | [test_kind_of_a_file, test_text_counts_lines_by_kind_and_names_no_file](../../tests/test_draft_text.py), [test_changed_files_of_the_whole_branch](../../tests/test_ancestry.py) |
| CHECK-10 | Before its first checkpoint the worker names the one commit that passed all commands, again if it gets no answer. The core stores this for a RUNNING task with checks, and never changes it. For such a task, keep, publish and recover only that commit. Without the report refuse a checkpoint and a result, and after any end of the task deliver nothing, also not work that an earlier version saved. | [test_change_that_only_the_worker_refuses_is_never_published, test_core_keeps_no_work_without_a_record, test_stored_work_without_a_record_is_refused, test_checked_work_is_still_recovered, test_record_is_for_one_commit_of_a_running_task, test_giving_up_opens_no_way_to_publish, test_task_without_checks_has_no_record, test_lost_answer_to_the_report_keeps_the_work](../../tests/test_unchecked_work.py) |

## Limits

- The report comes from the worker, and the core cannot prove it. The worker's own
  code runs outside the agent's containers, so an agent cannot send it. A worker
  that is itself taken over can.
- A pass shows that the commands exited with 0. It does not prove that the change
  is right. A change can weaken its own check, for example with a comment that
  turns off a lint rule, which no file name shows.
- The warning goes by name. It can miss a file, for example a script that only
  `package.json` names, and it can appear without need.
- A symbolic link of the repository is not in the container, so a check that needs
  one fails on the base.
- If the agent uses most of the task's hour, also by waiting for a busy model
  service (GATE-12), the checks may not finish in time.
  The task then ends as EXPIRED and publishes nothing.
- GitHub cannot make an update depend on the text that was just read. If a person
  saves the draft's text in the same moment, their edit can be lost.
