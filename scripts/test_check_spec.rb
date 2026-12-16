# frozen_string_literal: true

require_relative "check_spec"

template = File.read(".github/pull_request_template.md")
valid = template.sub("## What\n", "## What\nCheck the proposed change.\n")
                .sub("## Why\n", "## Why\nPrevent empty descriptions.\n")
                .sub("| | |", "| Reject blanks | Tested with an empty body |")
                .sub("## Out of scope\n", "## Out of scope\nExternal links.\n")

{
  "filled template" => valid,
  "Windows line endings" => valid.gsub("\n", "\r\n"),
  "Unicode and optional outer pipes" => valid.sub("| Reject blanks | Tested with an empty body |", "拒绝空白 | 通过"),
  "escaped pipe" => valid.sub("Reject blanks") { 'Reject a \\| b' }
}.each do |name, body|
  abort "Rejected #{name}" unless ChangeSpec.validate(body).empty?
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
  "missing evidence" => valid.sub("Tested with an empty body", ""),
  "missing evidence in second row" => valid.sub("body |", "body |\n| Another | |"),
  "row without outer pipes" => valid.sub("body |", "body |\nAnother | "),
  "detached evidence" => valid.sub("| Reject blanks", "\n| Reject blanks")
}.each do |name, body|
  abort "Accepted #{name}" if ChangeSpec.validate(body).empty?
end
