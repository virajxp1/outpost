# frozen_string_literal: true

require "yaml"

module WorkflowPolicy
  PROHIBITED_EVENTS = %w[pull_request_target workflow_run].freeze
  ALLOWED_PERMISSION_LEVELS = %w[read none].freeze
  MAX_TIMEOUT_MINUTES = 360
  # Workflow path => { permission scope => reason }. A write scope needs an
  # explicit entry with a non-empty reason.
  WRITE_ALLOWLIST = {}.freeze

  def self.validate(file, source)
    begin
      workflow = YAML.safe_load(source)
    rescue Psych::Exception => e
      return ["#{file}: #{e.message}"]
    end
    return ["#{file}: expected a workflow mapping"] unless workflow.is_a?(Hash)

    errors = []
    errors.concat(permission_errors(file, workflow, "top-level", true))
    errors.concat(concurrency_errors(file, workflow))

    events = workflow_events(workflow)
    PROHIBITED_EVENTS.each do |event|
      errors << "#{file}: prohibited trigger #{event}" if events.include?(event)
    end

    jobs = workflow["jobs"]
    unless jobs.is_a?(Hash)
      errors << "#{file}: expected a jobs mapping"
      return errors
    end

    pull_request = events.include?("pull_request")
    if pull_request && secret_reference?(workflow.reject { |key, _| key == "jobs" })
      errors << "#{file}: workflow references secrets in a pull_request workflow"
    end
    jobs.each do |job_id, job|
      label = "job #{job_id.to_s.inspect}"
      unless job.is_a?(Hash)
        errors << "#{file}: #{label} must be a mapping"
        next
      end

      errors.concat(permission_errors(file, job, label, false))
      errors.concat(timeout_errors(file, label, job))
      errors.concat(action_errors(file, label, job))
      errors.concat(secret_errors(file, label, job)) if pull_request
    end
    errors.uniq
  end

  def self.permission_errors(file, container, label, required)
    unless container.key?("permissions")
      return required ? ["#{file}: missing top-level permissions"] : []
    end

    permissions = container["permissions"]
    if permissions.is_a?(String)
      return ["#{file}: #{label} permissions must not use #{permissions}"] if %w[write-all read-all].include?(permissions)

      return ["#{file}: #{label} permissions must be a mapping of read or none scopes"]
    end
    unless permissions.is_a?(Hash)
      return ["#{file}: #{label} permissions must be a mapping of read or none scopes"]
    end

    errors = []
    permissions.each do |scope, level|
      if level == "write"
        reason = WRITE_ALLOWLIST.fetch(file, {}).fetch(scope.to_s, nil)
        next if reason.is_a?(String) && !reason.strip.empty?

        errors << "#{file}: #{label} requests write permission for #{scope}"
      elsif !ALLOWED_PERMISSION_LEVELS.include?(level)
        errors << "#{file}: #{label} has unsupported permission #{scope}: #{level.inspect}"
      end
    end
    errors
  end

  def self.concurrency_errors(file, workflow)
    return ["#{file}: missing concurrency"] unless workflow.key?("concurrency")

    concurrency = workflow["concurrency"]
    valid = (concurrency.is_a?(String) && !concurrency.strip.empty?) ||
            (concurrency.is_a?(Hash) && concurrency["group"].is_a?(String) && !concurrency["group"].strip.empty?)
    valid ? [] : ["#{file}: concurrency must define a non-empty group"]
  end

  def self.workflow_events(workflow)
    value = workflow.key?("on") ? workflow["on"] : workflow[true]
    case value
    when String then [value]
    when Array then value.select { |event| event.is_a?(String) }
    when Hash then value.keys.map(&:to_s)
    else []
    end
  end

  def self.timeout_errors(file, label, job)
    return ["#{file}: #{label} is missing timeout-minutes"] unless job.key?("timeout-minutes")

    timeout = job["timeout-minutes"]
    valid = timeout.is_a?(Integer) && timeout.between?(1, MAX_TIMEOUT_MINUTES)
    return [] if valid

    ["#{file}: #{label} timeout-minutes must be an integer from 1 to #{MAX_TIMEOUT_MINUTES}"]
  end

  def self.action_errors(file, label, job)
    errors = []
    if job.key?("uses")
      error = action_reference_error(file, "#{label} workflow", job["uses"])
      errors << error if error
    end
    steps = job["steps"]
    if steps.is_a?(Array)
      steps.each_with_index do |step, index|
        next unless step.is_a?(Hash) && step.key?("uses")

        error = action_reference_error(file, "#{label} step #{index + 1}", step["uses"])
        errors << error if error
      end
    end
    errors
  end

  def self.action_reference_error(file, label, reference)
    return "#{file}: #{label} uses must be a string" unless reference.is_a?(String)
    return nil if reference.start_with?("./")
    return nil if reference.match?(/\A[^@\s]+@[0-9a-fA-F]{40}\z/)

    "#{file}: #{label} action #{reference.inspect} must be pinned to a full 40-character commit SHA"
  end

  def self.secret_errors(file, label, job)
    errors = []
    if job.key?("secrets")
      errors << "#{file}: #{label} must not receive secrets in a pull_request workflow"
    end
    if secret_reference?(job)
      errors << "#{file}: #{label} references secrets in a pull_request workflow"
    end
    errors.uniq
  end

  def self.secret_reference?(value)
    case value
    when String
      value.match?(/\$\{\{(?:[^}]|\}(?!\}))*?(?<![.\w])secrets\s*(?:\.|\[)/) ||
        value.match?(/\A\s*secrets\s*(?:\.|\[)/)
    when Array then value.any? { |item| secret_reference?(item) }
    when Hash then value.any? { |key, item| secret_reference?(key) || secret_reference?(item) }
    else false
    end
  end

  def self.workflow_files
    Dir.glob(".github/workflows/*.{yml,yaml}").sort
  end

  def self.validate_files(files)
    files.flat_map { |file| validate(file, File.read(file)) }
  end
end

if $PROGRAM_NAME == __FILE__
  files = WorkflowPolicy.workflow_files
  abort "No workflow files found under .github/workflows" if files.empty?
  errors = WorkflowPolicy.validate_files(files)
  abort errors.join("\n") unless errors.empty?
end
