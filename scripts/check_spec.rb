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
    MarkdownLinks.live_lines(body.to_s).each do |_raw, line, _code, _number|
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
  def self.validate(root)
    root = Pathname.new(root)
    contents = {}
    definitions = {}
    Dir.glob(root.join("docs/spec/**/*.md").to_s).sort.flat_map do |file|
      doc = Pathname.new(file)
      doc_name = doc.relative_path_from(root).to_s
      next [] if doc_name == "docs/spec/README.md"

      validate_document(doc, doc_name, root, contents, definitions)
    end
  end

  def self.validate_document(doc, doc_name, root, contents, definitions)
    lines = MarkdownLinks.live_lines(File.read(doc.to_s))
    errors = []
    requirement_table = false
    header_pending = false
    table_declared = false
    table_rows = false
    lines.each do |line, comment_masked, code_masked, number|
      location = "#{doc_name}:#{number}"
      MarkdownLinks.link_syntax_errors(line, code_masked).each do |message|
        errors << "#{location}: #{message}"
      end
      if comment_masked.strip.empty?
        if header_pending
          errors << "#{location}: missing separator after requirement table header"
          header_pending = false
        end
        requirement_table = false
        next
      end

      cells = MarkdownLinks.split_row(line, comment_masked, code_masked)
      comment_cells = cells.map { |_raw, comment, _code| comment.strip }
      if header_pending
        header_pending = false
        if MarkdownLinks.separator_row?(comment_cells) && cells.length == 3
          requirement_table = true
          table_declared = true
          next
        else
          errors << "#{location}: missing separator after requirement table header"
        end
      end
      if requirement_header?(comment_cells)
        header_pending = true
        requirement_table = false
        next
      end
      if requirement_table && !comment_masked.include?("|")
        requirement_table = false
      end

      if requirement_table
        table_rows = true
        validate_requirement_row(cells, comment_cells, doc, root, location, errors, contents, definitions)
      else
        MarkdownLinks.live_links(line, code_masked).each do |label, _url, path|
          validate_link(
            label, path, doc, root, location, errors, contents, definitions,
            require_test_name: false
          )
        end
      end
    end
    errors << "#{doc_name}: missing separator after requirement table header" if header_pending
    if !table_rows
      if table_declared
        errors << "#{doc_name}: requirement table has no rows"
      else
        errors << "#{doc_name}: no requirement table with ID, Behavior and Verification columns"
      end
    end
    errors
  end

  def self.validate_requirement_row(
    cells, comment_cells, doc, root, location, errors, contents, definitions
  )
    verification_paths = []
    resolved = cells.each_with_index.map do |(raw, _comment, code_mask), index|
      links = MarkdownLinks.live_links(raw, code_mask)
      verification_paths = links.map { |_label, _url, path| path } if index == 2
      links.map do |label, _url, path|
        validate_link(
          label, path, doc, root, location, errors, contents, definitions,
          require_test_name: index == 2
        )
      end.compact
    end
    if cells.length != 3
      errors << "#{location}: requirement row has #{cells.length} cells; expected 3"
      return
    end

    requirement = MarkdownLinks.plain_id(comment_cells[0])
    if requirement.empty?
      errors << "#{location}: requirement row has an empty ID"
      return
    end
    if comment_cells[1].strip.empty?
      errors << "#{location}: requirement #{requirement} has an empty Behavior"
      return
    end

    verification_links = resolved[2]
    if verification_links.empty?
      if verification_paths.empty?
        errors << "#{location}: requirement #{requirement} has no test link in verification"
      else
        errors << "#{location}: requirement #{requirement} verification link " \
                  "#{verification_paths.first} is not a Python test under tests/"
      end
    else
      existing = verification_links.map { |relative| root.join(relative) }.select(&:file?)
      if !existing.empty? && existing.none? { |f| mentions?(f, requirement, contents) }
        errors << "#{location}: requirement #{requirement} is not mentioned in any linked test file"
      end
    end
  end

  def self.validate_link(
    label, path, doc, root, location, errors, contents, definitions,
    require_test_name:
  )
    relative = test_relative(doc, path, root)
    return nil unless relative

    test_file = root.join(relative)
    unless test_file.file?
      errors << "#{location}: missing test file #{relative} for '#{label}'"
      return relative
    end

    names = label.scan(/(?<![\p{L}\p{N}_])test_[\p{L}\p{N}_]+/).uniq
    if require_test_name && names.empty?
      errors << "#{location}: #{relative} link '#{label}' names no test"
      return relative
    end

    definitions_list = test_definitions(test_file, contents, definitions)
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

    relative
  rescue ArgumentError
    nil
  end

  def self.content(file, contents)
    contents[file.to_s] ||= File.read(file.to_s)
  end

  PYTHON_TEST_DEFINITIONS = <<~'PY'.freeze
    import ast
    import sys

    def collect(nodes):
        names = []
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    names.append(node.name)
            elif isinstance(node, ast.ClassDef):
                bases = [
                    base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
                    for base in node.bases
                ]
                is_unittest = any(base.endswith("TestCase") for base in bases)
                methods = [
                    child
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                has_init = any(method.name == "__init__" for method in methods)
                if is_unittest or (node.name.startswith("Test") and not has_init):
                    for method in methods:
                        if method.name.startswith("test_"):
                            names.append(method.name)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    name = alias.asname or alias.name
                    if name.startswith("test_"):
                        names.append(name)
            elif isinstance(
                node,
                (
                    ast.If,
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.With,
                    ast.AsyncWith,
                    ast.Try,
                    ast.Match,
                ),
            ):
                names.extend(collect(node.body))
                names.extend(collect(getattr(node, "orelse", [])))
                for handler in getattr(node, "handlers", []):
                    names.extend(collect(handler.body))
                names.extend(collect(getattr(node, "finalbody", [])))
        return names

    for name in dict.fromkeys(collect(ast.parse(sys.stdin.read()).body)):
        print(name)
  PY

  def self.python_command
    @python_command ||= begin
      venv = File.expand_path("../.venv/bin/python", __dir__)
      if File.executable?(venv)
        [venv]
      else
        ["uv", "run", "--locked", "--extra", "core", "python"]
      end
    end
  end

  def self.test_definitions(test_file, contents, definitions)
    key = test_file.to_s
    definitions[key] ||= begin
      stdout = IO.popen(python_command + ["-c", PYTHON_TEST_DEFINITIONS], "r+") do |io|
        io.write(content(test_file, contents))
        io.close_write
        io.read
      end
      abort "Cannot list tests in #{key}" unless $?.success?

      stdout.lines.map(&:strip).reject(&:empty?)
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
