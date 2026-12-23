# frozen_string_literal: true

require "json"
require "pathname"

require_relative "markdown_links"

module ChangeSpec
  ACCEPTANCE = "Acceptance criteria and verification"
  HEADINGS = ["What", "Why", ACCEPTANCE, "Out of scope"].freeze

  def self.validate(body)
    sections = {}
    section = nil
    MarkdownLinks.live_lines(body.to_s, mask_code: false).each do |_raw, line, _number|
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
    cells = MarkdownLinks.row_cells(row)
    cells.size == 2 && cells.all? { |cell| cell.match?(/[[:alnum:]]/) }
  end
end

module SpecLinks
  def self.validate(root)
    root = Pathname.new(root)
    Dir.glob(root.join("docs/spec/*.md").to_s).sort.flat_map do |file|
      doc = Pathname.new(file)
      doc_name = doc.relative_path_from(root).to_s
      next [] if doc_name == "docs/spec/README.md"

      errors = []
      requirement_table = false
      found_table = false
      MarkdownLinks.live_lines(File.read(file)).each do |line, masked, number|
        cells = MarkdownLinks.row_cells(line, masked, 3)
        if requirement_header?(cells)
          requirement_table = true
          found_table = true
          next
        end
        if requirement_table && (line.strip.empty? || !masked.include?("|"))
          requirement_table = false
        end
        next if requirement_table && separator_row?(cells)

        MarkdownLinks.local_links(line, masked).each do |label, _url, path|
          relative = test_relative(doc, path, root)
          next unless relative

          test_file = root.join(relative)
          unless test_file.file?
            errors << "#{doc_name}:#{number}: missing test file #{relative} for '#{label}'"
            next
          end

          definitions = test_definitions(test_file)
          label.scan(/\btest_\w+\b/).uniq.each do |name|
            next if definitions.include?(name)

            errors << "#{doc_name}:#{number}: #{relative} has no test #{name}"
          end
        end

        next unless requirement_table

        row_cells = MarkdownLinks.split_row(line, masked, 3)
        requirement = MarkdownLinks.plain_id(row_cells[0] ? row_cells[0][0] : "")
        next if requirement.empty?

        verification = row_cells[2]
        verification_raw = verification ? verification[0] : ""
        verification_mask = verification ? verification[1] : ""
        verification_links = MarkdownLinks.local_links(verification_raw, verification_mask)
                                        .map { |_label, _url, path| test_relative(doc, path, root) }
                                        .compact
        if verification_links.empty?
          errors << "#{doc_name}:#{number}: requirement #{requirement} has no test link in verification"
        else
          existing = verification_links.map { |relative| root.join(relative) }.select(&:file?)
          if !existing.empty? && existing.none? { |f| mentions?(f, requirement) }
            errors << "#{doc_name}:#{number}: requirement #{requirement} is not mentioned in any linked test file"
          end
        end
      end
      unless found_table
        errors << "#{doc_name}: no requirement table with ID, Behavior and Verification columns"
      end
      errors
    end
  end

  def self.requirement_header?(cells)
    return false unless cells.length >= 3

    cells[0].strip.downcase == "id" &&
      cells[1].strip.downcase == "behavior" &&
      ["verification", "test name"].include?(cells[2].strip.downcase)
  end

  def self.separator_row?(cells)
    !cells.empty? && cells.all? { |cell| cell.match?(/\A:?-+:?\z/) }
  end

  def self.test_relative(doc, path, root)
    target = MarkdownLinks.resolve(doc, path)
    relative = target.relative_path_from(root).to_s
    return nil unless relative.start_with?("tests/") && relative.end_with?(".py")

    relative
  rescue ArgumentError
    nil
  end

  def self.test_definitions(test_file)
    File.read(test_file.to_s).scan(/^[ \t]*(?:async[ \t]+)?def[ \t]+(test_\w+)[ \t]*\(/).flatten
  end

  def self.mentions?(file, requirement)
    File.read(file.to_s).match?(/(?<![A-Za-z0-9])#{Regexp.escape(requirement)}(?![A-Za-z0-9])/)
  end
end

if $PROGRAM_NAME == __FILE__
  body = nil
  check_body = false
  if ENV["GITHUB_EVENT_NAME"] == "pull_request"
    pr = JSON.parse(File.read(ENV.fetch("GITHUB_EVENT_PATH"))).fetch("pull_request")
    # Dependency updates use the standing criteria in the repository controls.
    unless pr.dig("user", "login") == "dependabot[bot]"
      body = pr["body"]
      check_body = true
    end
  elsif ENV.key?("PR_BODY_FILE")
    body = File.read(ENV.fetch("PR_BODY_FILE"))
    check_body = true
  end

  errors = SpecLinks.validate(".")
  errors += ChangeSpec.validate(body) if check_body
  abort errors.join("\n") unless errors.empty?
end
