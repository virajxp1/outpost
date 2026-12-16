# frozen_string_literal: true

require "json"

module ChangeSpec
  ACCEPTANCE = "Acceptance criteria and verification"
  HEADINGS = ["What", "Why", ACCEPTANCE, "Out of scope"].freeze

  def self.validate(body)
    sections = {}
    section = nil
    fence = nil
    body.to_s.gsub(/<!--.*?(?:-->|\z)/m, "").each_line do |line|
      if fence
        fence = nil if line.strip.start_with?(fence)
        next
      end
      fence = line[/^ {0,3}(`{3,}|~{3,})/, 1]
      next if fence

      heading = line.match(/^##\s+(.+)/)
      if heading
        section = heading[1].strip
        sections[section] = []
      elsif section
        sections[section] << line.strip
      end
    end

    missing = HEADINGS.reject { |key| sections.fetch(key, []).any? { |line| !line.empty? } }
    errors = missing.map { |key| "Fill in '## #{key}'" }

    # A Markdown row can omit the outer pipes. A blank line ends the table.
    table = sections.fetch(ACCEPTANCE, []).drop_while { |line| !line.start_with?("|") }
    header, divider, *rows = table.take_while { |line| !line.empty? }
    if !header&.match?(/^\|\s*Criterion\s*\|\s*Evidence\s*\|?$/i) ||
       !divider&.match?(/^\|\s*:?-+:?\s*\|\s*:?-+:?\s*\|?$/) ||
       rows.empty? || rows.any? { |row| !complete_row?(row) }
      errors << "Use the template table with a criterion and evidence in every row"
    end
    errors
  end

  def self.complete_row?(row)
    cells = row.delete_prefix("|").delete_suffix("|").split(/(?<!\\)\|/, -1)
    cells.size == 2 && cells.all? { |cell| cell.match?(/[[:alnum:]]/) }
  end
end

if $PROGRAM_NAME == __FILE__
  if ENV["GITHUB_EVENT_NAME"] == "pull_request"
    pr = JSON.parse(File.read(ENV.fetch("GITHUB_EVENT_PATH"))).fetch("pull_request")
    # Dependency updates use the standing criteria in the repository controls.
    exit if pr.dig("user", "login") == "dependabot[bot]"
    body = pr["body"]
  elsif ENV.key?("PR_BODY_FILE")
    body = File.read(ENV.fetch("PR_BODY_FILE"))
  else
    exit
  end

  errors = ChangeSpec.validate(body)
  abort errors.join("\n") unless errors.empty?
end
