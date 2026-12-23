# frozen_string_literal: true

require "digest"
require "json"
require "pathname"

require_relative "markdown_links"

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
    header_cells = header ? MarkdownLinks.row_cells(header) : []
    divider_cells = divider ? MarkdownLinks.row_cells(divider) : []
    valid_header = header_cells.size == 2 &&
                   header_cells[0].match?(/\ACriterion\z/i) &&
                   header_cells[1].match?(/\AEvidence\z/i)
    valid_divider = divider_cells.size == 2 && MarkdownLinks.separator_row?(divider_cells)
    if !valid_header || !valid_divider || rows.empty? || rows.any? { |row| !complete_row?(row) }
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
  MISSING_SEPARATOR = "missing separator after requirement table header"
  PYTHON_TEST_DEFINITIONS = <<~'PY'.freeze
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            sys.argv[1],
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 5):
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(result.returncode)
    for line in result.stdout.splitlines():
        if "::" not in line:
            continue
        name = line.rsplit("::", 1)[-1].split("[", 1)[0]
        print(name)
  PY

  def self.validate(root)
    root = Pathname.new(root)
    contents = {}
    Dir.glob(root.join("docs/spec/**/*.md").to_s).sort.flat_map do |file|
      doc = Pathname.new(file)
      doc_name = doc.relative_path_from(root).to_s
      next [] if doc_name == "docs/spec/README.md"

      validate_document(doc, doc_name, root, contents)
    end
  end

  def self.validate_document(doc, doc_name, root, contents)
    source = File.read(doc.to_s)
    scan = MarkdownLinks.scan_document(source)
    ignored = scan.fetch(:ignored_lines).each_with_object({}) { |line, map| map[line] = true }
    links_by_line = Hash.new { |hash, key| hash[key] = [] }
    scan.fetch(:links).each { |link| links_by_line[link.fetch("line")] << link }

    errors = []
    requirement_table = false
    header_pending = false
    header_location = nil
    table_location = nil
    current_table_rows = false
    any_table = false
    close_table = lambda do
      if requirement_table && !current_table_rows
        errors << "#{table_location}: requirement table has no rows"
      end
      requirement_table = false
      current_table_rows = false
    end

    source.lines.each_with_index do |line, index|
      number = index + 1
      next if ignored[number]

      location = "#{doc_name}:#{number}"
      if line.strip.empty?
        if header_pending
          errors << "#{location}: #{MISSING_SEPARATOR}"
          header_pending = false
        end
        close_table.call
        next
      end

      cells = MarkdownLinks.split_row(line)
      if header_pending
        header_pending = false
        if MarkdownLinks.separator_row?(cells) && cells.length == 3
          requirement_table = true
          current_table_rows = false
          any_table = true
          table_location = header_location
          next
        else
          errors << "#{location}: #{MISSING_SEPARATOR}"
        end
      end
      if requirement_header?(cells)
        close_table.call
        header_pending = true
        header_location = location
        next
      end
      close_table.call if requirement_table && !line.include?("|")

      if requirement_table
        current_table_rows = true
        validate_requirement_row(
          cells, doc, root, location, errors, contents, links_by_line[number]
        )
      else
        links_by_line[number].each do |link|
          validate_link(
            link.fetch("label"), link.fetch("href"), doc, root, location,
            errors, contents, require_test_name: false
          )
        end
      end
    end
    errors << "#{header_location}: #{MISSING_SEPARATOR}" if header_pending
    close_table.call
    unless any_table
      errors << "#{doc_name}: no requirement table with ID, Behavior and Verification columns"
    end
    errors
  end

  def self.validate_requirement_row(cells, doc, root, location, errors, contents, links)
    if cells.length != 3
      errors << "#{location}: requirement row has #{cells.length} cells; expected 3"
      return
    end

    verification_paths = []
    resolved = []
    links.each do |link|
      cell = link["cell"]
      path = MarkdownLinks.href_path(link.fetch("href"))
      verification_paths << path if cell == 2 && path
      relative = validate_link(
        link.fetch("label"), link.fetch("href"), doc, root, location,
        errors, contents, require_test_name: cell == 2
      )
      resolved << [cell, relative] if relative
    end

    requirement = MarkdownLinks.plain_id(cells[0])
    if requirement.empty?
      errors << "#{location}: requirement row has an empty ID"
      return
    end
    if cells[1].strip.empty?
      errors << "#{location}: requirement #{requirement} has an empty Behavior"
      return
    end

    verification_links = resolved.select { |cell, _relative| cell == 2 }.map(&:last)
    if verification_links.empty?
      if verification_paths.empty?
        errors << "#{location}: requirement #{requirement} has no test link in verification"
      else
        errors << "#{location}: requirement #{requirement} verification link " \
                  "#{verification_paths.first} is not a pytest test file under tests/"
      end
    else
      verification_links.uniq.each do |relative|
        test_file = root.join(relative)
        next unless test_file.file?
        next if mentions?(test_file, requirement, contents)

        errors << "#{location}: requirement #{requirement} is not mentioned in #{relative}"
      end
    end
  end

  def self.validate_link(
    label, href, doc, root, location, errors, contents, require_test_name:
  )
    path = MarkdownLinks.href_path(href)
    return nil unless path

    relative = test_relative(doc, path, root)
    return nil unless relative

    test_file = root.join(relative)
    unless test_file.file?
      errors << "#{location}: missing test file #{relative} for '#{label}'"
      return relative
    end
    return relative unless require_test_name

    names = label.scan(/(?<![\p{L}\p{N}_])test_[\p{L}\p{N}_]+/).uniq
    if names.empty?
      errors << "#{location}: #{relative} link '#{label}' names no test"
      return relative
    end

    definitions_list = test_definitions(test_file, contents)
    names.each do |name|
      next if definitions_list.include?(name)

      errors << "#{location}: #{relative} has no test #{name}"
    end
    relative
  end

  def self.requirement_header?(cells)
    return false unless cells.length == 3

    cells[0].strip.downcase == "id" &&
      cells[1].strip.downcase == "behavior" &&
      ["verification", "test name"].include?(cells[2].strip.downcase)
  end

  def self.test_relative(doc, path, root)
    target = MarkdownLinks.resolve(doc, path)
    relative = target.relative_path_from(root).to_s
    return nil unless relative.start_with?("tests/") && relative.end_with?(".py")
    return nil unless File.basename(relative).match?(/\A(?:test_.*|.*_test)\.py\z/)

    relative
  rescue ArgumentError
    nil
  end

  def self.content(file, contents)
    contents[file.to_s] ||= File.read(file.to_s)
  end

  def self.test_definitions(test_file, contents)
    source = content(test_file, contents)
    digest = Digest::SHA256.hexdigest(source)
    @definition_cache ||= {}
    @definition_cache[digest] ||= begin
      stdout = IO.popen(
        MarkdownLinks.python_command + ["-c", PYTHON_TEST_DEFINITIONS, test_file.to_s],
        "r", &:read
      )
      abort "Cannot list tests in #{test_file}" unless $?.success?

      stdout.lines.map(&:strip).reject(&:empty?).uniq
    end
  end

  def self.mentions?(file, requirement, contents)
    content(file, contents).match?(/(?<![A-Za-z0-9_-])#{Regexp.escape(requirement)}(?![A-Za-z0-9_-])/)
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
