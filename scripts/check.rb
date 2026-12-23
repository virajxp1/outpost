# frozen_string_literal: true

require "pathname"
require "set"
require "yaml"

require_relative "markdown_links"

if ENV.key?("PR_TITLE") && !ENV["PR_TITLE"].match?(/\A[a-z]+(?:\([^()\s]+\))?!?: \S.*\z/)
  abort "Expected a Conventional Commits title, e.g. docs: explain setup"
end

# Only tracked paths exist in a clean checkout. A local draft must not mask a broken link.
paths = IO.popen(%w[git ls-files -z], &:read).split("\0").to_set
abort "Cannot list tracked files" unless $?.success? && !paths.empty?
errors = []
paths.grep(/\.md\z/).each do |file|
  next unless File.file?(file)

  MarkdownLinks.scan_document(File.read(file)).each do |_line, _comment, _code, number, syntax_errors, links|
    syntax_errors.each do |message|
      errors << "#{file}:#{number}: #{message}"
    end
    links.each do |_label, url, path|
      target = MarkdownLinks.resolve(file, path).to_s
      next if paths.include?(target) && File.file?(target)
      next if target == "."
      next if File.directory?(target) && paths.any? { |path| path.start_with?("#{target}/") }

      errors << "#{file}:#{number}: missing tracked link target #{url}"
    end
  end
end

configs = {}
paths.grep(%r{\A\.github/.*\.ya?ml\z}).each do |file|
  next unless File.file?(file)

  configs[file] = YAML.safe_load(File.read(file))
rescue Psych::Exception => e
  abort "#{file}: #{e.message}"
end

%w[bug change].each do |name|
  file = ".github/ISSUE_TEMPLATE/#{name}.yml"
  fields = configs.dig(file, "body")
  abort "#{file}: expected an issue form with a body" unless fields.is_a?(Array)
  required = fields.select { |field| field.dig("validations", "required") == true }
  ids = %w[what why acceptance out-of-scope]
  ids << "repro" if name == "bug"
  (ids - required.map { |field| field["id"] }).each do |id|
    errors << "#{file}: missing required field #{id}"
  end
end

abort errors.join("\n") unless errors.empty?
