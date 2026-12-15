# frozen_string_literal: true

require_relative "check_spec"

template = File.read(".github/pull_request_template.md")
ChangeSpec::HEADINGS.each do |heading|
  abort "Template missing #{heading}" unless template.lines.map(&:strip).include?("## #{heading}")
end

valid = <<~SPEC
  ## What
  Check the proposed change.
  ## Why
  Prevent empty descriptions.
  ## Acceptance criteria and verification
  | Criterion | Evidence |
  | --- | --- |
  | Reject blanks | Tested with an empty body |
  ## Out of scope
  External links.
SPEC

[valid, valid.gsub("\n", "\r\n")].each do |body|
  abort "Rejected a completed spec" unless ChangeSpec.validate(body).empty?
end

{
  "missing body" => nil,
  "untouched template" => template,
  "quoted example" => "~~~\n#{valid}~~~",
  "missing headers" => valid.sub("| Criterion | Evidence |", "| | |"),
  "missing section" => valid.sub("## Why", "## Other"),
  "hidden instructions" => valid.sub("External links.", "<!-- hint -->"),
  "empty table" => valid.sub(/^\| Reject blanks.*$/, ""),
  "missing criterion" => valid.sub("Reject blanks", " "),
  "missing evidence in a second row" => valid.sub("## Out", "| Another | |\n## Out")
}.each do |name, body|
  abort "Accepted #{name}" if ChangeSpec.validate(body).empty?
end
