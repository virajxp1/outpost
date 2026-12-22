# frozen_string_literal: true

require "json"
require "pathname"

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

module SpecLinks
  def self.validate(root)
    root = Pathname.new(root)
    Dir.glob(root.join("docs/spec/*.md").to_s).sort.flat_map do |file|
      doc = Pathname.new(file)
      doc_name = doc.relative_path_from(root).to_s
      guide = doc_name == "docs/spec/README.md"
      File.read(file).each_line.with_index(1).flat_map do |line, number|
        errors = []
        test_links = []
        test_files = []
        line.scan(/\[([^\]]*)\]\(([^)]+)\)/) do |label, url|
          next if url.match?(%r{\A(?:[a-zA-Z][\w+.-]*:|//|[?#])})

          path = url.split(/[?#]/, 2).first
          next if path.nil? || path.empty?

          target = doc.dirname.join(path).cleanpath
          begin
            relative = target.relative_path_from(root).to_s
          rescue ArgumentError
            next
          end
          next unless relative.start_with?("tests/") && relative.end_with?(".py")

          test_links << relative
          test_file = root.join(relative)
          unless test_file.file?
            errors << "#{doc_name}:#{number}: missing test file #{relative} for '#{label}'"
            next
          end

          test_files << test_file
          definitions = File.read(test_file.to_s).scan(/^[ \t]*def[ \t]+(test_\w+)[ \t]*\(/).flatten
          label.scan(/\btest_\w+\b/).uniq.each do |name|
            next if definitions.include?(name)

            errors << "#{doc_name}:#{number}: #{relative} has no test #{name}"
          end
        end

        requirement = guide ? nil : line[/^\s*\|\s*([A-Z]+-\d+)\s*\|/, 1]
        if requirement && test_links.empty?
          errors << "#{doc_name}:#{number}: requirement #{requirement} has no test link"
        elsif requirement && !test_files.empty? &&
              test_files.none? { |f| File.read(f.to_s).match?(/\b#{Regexp.escape(requirement)}\b/) }
          errors << "#{doc_name}:#{number}: requirement #{requirement} is not mentioned in any linked test file"
        end
        errors
      end
    end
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
