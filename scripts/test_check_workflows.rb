# frozen_string_literal: true

require_relative "check_workflows"

workflow_files = WorkflowPolicy.workflow_files
abort "No workflow files found under .github/workflows" if workflow_files.empty?
current_errors = WorkflowPolicy.validate_files(workflow_files)
abort current_errors.join("\n") unless current_errors.empty?

base = <<~'YAML'
  name: Test
  on:
    pull_request:
  permissions:
    contents: read
  concurrency:
    group: test-${{ github.ref }}
    cancel-in-progress: true
  jobs:
    test:
      runs-on: ubuntu-latest
      timeout-minutes: 5
      steps:
        - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
YAML

valid = WorkflowPolicy.validate("valid.yml", base)
abort "Rejected valid workflow: #{valid.join("; ")}" unless valid.empty?

local_action = base.sub(
  "        - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n",
  "        - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n" \
    "        - uses: ./.github/actions/local\n"
)
local_errors = WorkflowPolicy.validate("local.yml", local_action)
abort "Rejected local action: #{local_errors.join("; ")}" unless local_errors.empty?

non_pr_secret = base.sub("on:\n  pull_request:", "on:\n  push:")
                      .sub("    runs-on: ubuntu-latest\n",
                           "    runs-on: ubuntu-latest\n    env:\n      TOKEN: ${{ secrets.TOKEN }}\n")
non_pr_errors = WorkflowPolicy.validate("push.yml", non_pr_secret)
abort "Rejected non-pull_request secret: #{non_pr_errors.join("; ")}" unless non_pr_errors.empty?

path_named_secrets = base.sub("        - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n",
                              "        - run: cat secrets.json\n")
path_errors = WorkflowPolicy.validate("path.yml", path_named_secrets)
abort "Rejected path named secrets: #{path_errors.join("; ")}" unless path_errors.empty?

failures = {
  "write permission" => [
    base.sub("contents: read", "contents: write"),
    "requests write permission for contents"
  ],
  "missing top-level permissions" => [
    base.sub(/^permissions:\n  contents: read\n/, ""),
    "missing top-level permissions"
  ],
  "read-all permission" => [
    base.sub("permissions:\n  contents: read", "permissions: read-all"),
    "must not use read-all"
  ],
  "write-all permission" => [
    base.sub("permissions:\n  contents: read", "permissions: write-all"),
    "must not use write-all"
  ],
  "job write permission" => [
    base.sub("    runs-on: ubuntu-latest\n",
             "    permissions:\n      contents: write\n    runs-on: ubuntu-latest\n"),
    "requests write permission for contents"
  ],
  "tag-pinned action" => [
    base.sub(/@[0-9a-f]{40}/, "@v4"),
    "must be pinned to a full 40-character commit SHA"
  ],
  "pull_request_target trigger" => [
    base.sub("  pull_request:", "  pull_request_target:"),
    "prohibited trigger pull_request_target"
  ],
  "workflow_run trigger" => [
    base.sub("  pull_request:", "  workflow_run:"),
    "prohibited trigger workflow_run"
  ],
  "secrets in pull_request job" => [
    base.sub("    runs-on: ubuntu-latest\n",
             "    runs-on: ubuntu-latest\n    env:\n      TOKEN: ${{ secrets.TOKEN }}\n"),
    "references secrets in a pull_request workflow"
  ],
  "secrets in pull_request workflow env" => [
    base.sub("jobs:\n", "env:\n  TOKEN: ${{ secrets.TOKEN }}\njobs:\n"),
    "workflow references secrets in a pull_request workflow"
  ],
  "secrets in format expression" => [
    base.sub("    runs-on: ubuntu-latest\n",
             "    runs-on: ubuntu-latest\n    env:\n      TOKEN: ${{ format('{0}', secrets.TOKEN) }}\n"),
    "references secrets in a pull_request workflow"
  ],
  "bare secrets reference in pull_request job" => [
    base.sub("    runs-on: ubuntu-latest\n",
             "    runs-on: ubuntu-latest\n    env:\n      TOKEN: secrets.TOKEN\n"),
    "references secrets in a pull_request workflow"
  ],
  "inherited secrets in pull_request job" => [
    base.sub("    runs-on: ubuntu-latest\n",
             "    uses: owner/repo/.github/workflows/reuse.yml@3d3c42e5aac5ba805825da76410c181273ba90b1\n" \
             "    secrets: inherit\n"),
    "must not receive secrets in a pull_request workflow"
  ],
  "missing timeout-minutes" => [
    base.sub(/^    timeout-minutes: 5\n/, ""),
    "is missing timeout-minutes"
  ],
  "invalid timeout-minutes" => [
    base.sub("timeout-minutes: 5", "timeout-minutes: 0"),
    "timeout-minutes must be an integer from 1 to 360"
  ],
  "missing concurrency" => [
    base.sub(/^concurrency:\n  group: [^\n]+\n  cancel-in-progress: true\n/, ""),
    "missing concurrency"
  ]
}

failures.each do |name, (source, expected)|
  errors = WorkflowPolicy.validate("#{name}.yml", source)
  abort "Accepted #{name}" if errors.empty?
  abort "Unexpected error for #{name}: #{errors.inspect}" unless errors.any? { |error| error.include?(expected) }
end
