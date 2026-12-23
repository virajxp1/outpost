# frozen_string_literal: true

require "digest"
require "json"
require "pathname"

require_relative "markdown_links"

module ChangeSpec
  ACCEPTANCE = "Acceptance criteria and verification"
  HEADINGS = ["What", "Why", ACCEPTANCE, "Out of scope"].freeze

  def self.validate(body)
    text = MarkdownLinks.normalize(body)
    scan = MarkdownLinks.scan_document(text)
    hidden = scan.fetch(:hidden_lines)
    code_lines = scan.fetch(:code_lines)
    headings_by_line = {}
    scan.fetch(:headings).each do |heading|
      next unless heading.fetch("tag") == "h2"

      headings_by_line[heading.fetch("line")] = heading.fetch("text")
    end

    visible = scan.fetch(:visible_lines)
    sections = {}
    section_lines = {}
    section = nil
    visible.each_index do |index|
      number = index + 1
      if headings_by_line.key?(number)
        section = headings_by_line[number]
        unless sections.key?(section)
          sections[section] = []
          section_lines[section] = []
        end
        next
      end
      next unless section
      next if code_lines.include?(number)

      visible_line = visible[index].strip
      sections[section] << visible_line
      section_lines[section] << [number, visible_line]
    end

    missing = HEADINGS.reject { |key| sections.fetch(key, []).any? { |line| !line.empty? } }
    errors = missing.map { |key| "Fill in '## #{key}'" }

    # A Markdown row can omit the outer pipes. A blank line ends the table.
    table = section_lines.fetch(ACCEPTANCE, []).map do |number, line|
      hidden.include?(number) ? "" : line
    end
    table = table.drop_while { |line| !line.start_with?("|") }
    block = table.take_while { |line| !line.empty? }
    header, divider, *rows = block
    extra_table = table.drop(block.length).any? { |line| line.start_with?("|") }
    if !header&.match?(/^\|\s*Criterion\s*\|\s*Evidence\s*\|?$/i) ||
       !divider&.match?(/^\|\s*:?-+:?\s*\|\s*:?-+:?\s*\|?$/) ||
       rows.empty? || rows.any? { |row| !complete_row?(row) } || extra_table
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
  Resolution = Struct.new(:path, :relative, :test_file, :test_names, keyword_init: true)
  DEFINITIONS_MARKER = "__DEFINITIONS__"

  PYTHON_TEST_DEFINITIONS = <<~'PY'.sub("__MARKER__", DEFINITIONS_MARKER).freeze
    import contextlib
    import io
    import json
    import os
    import sys

    import pytest

    class Collector:
        def __init__(self):
            self.items = []

        def pytest_collection_modifyitems(self, items):
            for item in items:
                self.items.append(
                    {
                        "path": os.path.realpath(str(item.path)),
                        "name": item.name.split("[", 1)[0],
                    }
                )

    os.environ.pop("PYTEST_ADDOPTS", None)
    paths = [os.path.realpath(path) for path in sys.argv[1:]]
    original_cwd = os.getcwd()
    base = os.path.commonpath([os.path.dirname(path) for path in paths])
    os.chdir(base)
    for path in (base, original_cwd):
        if path not in sys.path:
            sys.path.insert(0, path)
    relative_paths = [os.path.relpath(path, base) for path in paths]
    collector = Collector()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        result = pytest.main(
            [
                "--collect-only",
                "-q",
                "--noconftest",
                "-p",
                "no:cacheprovider",
                *relative_paths,
            ],
            plugins=[collector],
        )
    if result not in (0, 5):
        sys.stderr.write(buffer.getvalue())
        raise SystemExit(result)
    print("__MARKER__" + json.dumps(collector.items))
  PY

  def self.validate(root)
    root = Pathname.new(root)
    contents = {}
    files = Dir.glob("docs/spec/**/*.md", base: root.to_s).sort.map do |relative|
      root.join(relative).to_s
    end
    return ["No spec documents found under docs/spec"] if files.empty?

    documents = files.map do |file|
      doc = Pathname.new(file)
      doc_name = doc.relative_path_from(root).to_s
      source = File.read(file)
      [doc, doc_name, source, MarkdownLinks.scan_document(source)]
    end
    test_files = {}
    documents.each do |doc, _doc_name, _source, scan|
      scan.fetch(:links).each do |link|
        resolution = resolve_link(doc, link.fetch("href"), root)
        file = resolution.test_file
        next unless file

        test_files[file.to_s] = file if file.file?
      end
    end
    preload_definitions(test_files.values.sort, contents)
    documents.flat_map do |doc, doc_name, _source, scan|
      validate_document(
        doc, doc_name, root, contents, scan,
        require_table: doc_name != "docs/spec/README.md"
      )
    end
  end

  def self.validate_document(doc, doc_name, root, contents, scan, require_table: true)
    links = scan.fetch(:links)
    links_by_line = Hash.new { |hash, key| hash[key] = [] }
    links.each { |link| links_by_line[link.fetch("line")] << link }
    tables = scan.fetch(:tables)
    requirement_tables = tables.select { |table| requirement_header?(table.fetch("header")) }
    malformed_tables = tables.select do |table|
      header = table.fetch("header")
      !requirement_header?(header) && requirement_like_header?(header)
    end
    requirement_lines = {}
    requirement_tables.each do |table|
      table.fetch("rows").each { |row| requirement_lines[row.fetch("line")] = true }
    end

    errors = malformed_tables.map do |table|
      "#{doc_name}:#{table.fetch("line")}: requirement table header must be ID, Behavior and Verification"
    end
    links.each do |link|
      next if requirement_lines[link.fetch("line")]

      location = "#{doc_name}:#{link.fetch("line")}"
      validate_link(
        link.fetch("label"), link.fetch("href"), doc, root, location,
        errors, contents, require_test_name: false
      )
    end

    if requirement_tables.empty?
      if require_table && malformed_tables.empty?
        errors << "#{doc_name}: no requirement table with ID, Behavior and Verification columns"
      end
      return errors
    end

    seen_requirements = {}
    requirement_tables.each do |table|
      if table.fetch("rows").empty?
        errors << "#{doc_name}:#{table.fetch("line")}: requirement table has no rows"
        next
      end
      table.fetch("rows").each do |row|
        location = "#{doc_name}:#{row.fetch("line")}"
        cells = row.fetch("cells")
        requirement = cells.empty? ? "" : MarkdownLinks.plain_id(cells[0])
        if !requirement.empty? && seen_requirements[requirement]
          errors << "#{location}: duplicate requirement #{requirement}"
          next
        end
        seen_requirements[requirement] = true unless requirement.empty?
        validate_requirement_row(
          cells, doc, root, location, errors, contents,
          links_by_line[row.fetch("line")],
          raw_cells: row.fetch("raw_cells", cells.length)
        )
      end
    end
    errors
  end

  def self.validate_requirement_row(
    cells, doc, root, location, errors, contents, links, raw_cells: nil
  )
    raw_cells ||= cells.length
    if raw_cells != 3
      errors << "#{location}: requirement row has #{raw_cells} cells; expected 3"
      return
    end

    resolved = links.map do |link|
      cell = link["cell"]
      resolution = validate_link(
        link.fetch("label"), link.fetch("href"), doc, root, location,
        errors, contents, require_test_name: cell == 2
      )
      {
        cell: cell,
        label: link.fetch("label"),
        path: resolution.path,
        relative: resolution.relative,
        test_names: resolution.test_names || []
      }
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

    verification = resolved.select { |item| item.fetch(:cell) == 2 }
    verification_links = verification.map { |item| item.fetch(:relative) }.compact
    if verification_links.empty?
      verification_paths = verification.map { |item| item.fetch(:path) }.compact
      if verification_paths.empty?
        errors << "#{location}: requirement #{requirement} has no test link in verification"
      else
        errors << "#{location}: requirement #{requirement} verification link " \
                  "#{verification_paths.first} is not a pytest test file under tests/"
      end
    else
      named = verification.select do |item|
        item.fetch(:relative) && !item.fetch(:test_names).empty?
      end
      if named.empty?
        first = verification.find { |item| item.fetch(:relative) }
        errors << "#{location}: #{first.fetch(:relative)} link " \
                  "'#{first.fetch(:label)}' names no test"
      end
      verification_links.uniq.each do |relative|
        test_file = root.join(relative)
        next unless test_file.file?
        next if mentions?(test_file, requirement, contents)

        errors << "#{location}: requirement #{requirement} is not mentioned in #{relative}"
      end
    end
  end

  ENGLISH_TEST_WORDS = %w[
    test tests testing tested tester testers testify testimony testament
    testaments
  ].freeze

  def self.test_names(label, definitions = nil)
    definitions = Array(definitions)
    label.scan(/(?<![\p{L}\p{N}_])test[\p{L}\p{N}_]*/).uniq.select do |name|
      definitions.include?(name) || !ENGLISH_TEST_WORDS.include?(name)
    end
  end

  def self.validate_link(
    label, href, doc, root, location, errors, contents, require_test_name:
  )
    resolution = resolve_link(doc, href, root)
    resolution.test_names = require_test_name ? test_names(label) : []
    relative = resolution.relative
    if relative.nil?
      if resolution.path
        target = MarkdownLinks.resolve(doc, resolution.path)
        if target.nil?
          errors << "#{location}: missing link target #{resolution.path} for '#{label}'"
        elsif !target_within?(target, root)
          errors << "#{location}: link target #{resolution.path} escapes repository"
        elsif !target.exist?
          errors << "#{location}: missing link target #{resolution.path} for '#{label}'"
        end
      end
      return resolution
    end

    test_file = resolution.test_file
    unless test_file.file?
      errors << "#{location}: missing test file #{relative} for '#{label}'"
      return resolution
    end
    return resolution unless require_test_name

    definitions_list = test_definitions(test_file, contents)
    names = test_names(label, definitions_list)
    resolution.test_names = names
    if (message = definition_error(test_file, contents))
      errors << "#{location}: cannot collect tests in #{relative}: #{message}"
      return resolution
    end
    return resolution if names.empty?

    names.each do |name|
      next if definitions_list.include?(name)

      errors << "#{location}: #{relative} has no test #{name}"
    end
    resolution
  end

  REQUIREMENT_COLUMNS = %w[id behavior verification].freeze

  def self.target_within?(target, root)
    relative = target.relative_path_from(root).to_s
    relative != ".." && !relative.start_with?("../")
  rescue ArgumentError
    false
  end

  def self.requirement_header?(cells)
    cells.map { |cell| cell.strip.downcase } == REQUIREMENT_COLUMNS
  end

  def self.requirement_like_header?(cells)
    labels = cells.map { |cell| cell.strip.downcase }
    (labels & (REQUIREMENT_COLUMNS + ["test name"])).length >= 2
  end

  def self.resolve_link(doc, href, root)
    path = MarkdownLinks.href_path(href)
    return Resolution.new unless path

    relative = test_relative(doc, path, root)
    return Resolution.new(path: path) unless relative

    Resolution.new(path: path, relative: relative, test_file: root.join(relative))
  end

  def self.test_relative(doc, path, root)
    target = MarkdownLinks.resolve(doc, path)
    return nil unless target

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

  def self.definition_key(file, contents)
    "#{File.realpath(file.to_s)}:#{Digest::SHA256.hexdigest(content(file, contents))}"
  end

  def self.preload_definitions(files, contents)
    return if files.empty?

    @definition_cache ||= {}
    @definition_errors ||= {}
    entries, error = collect_definitions(files.map(&:to_s))
    if error
      files.each do |file|
        file_entries, file_error = collect_definitions([file.to_s])
        store_definitions(file, contents, file_entries, file_error)
      end
      return
    end

    by_path = Hash.new { |hash, key| hash[key] = [] }
    entries.each do |entry|
      by_path[entry.fetch("path")] << entry.fetch("name")
    end
    files.each do |file|
      real = File.realpath(file.to_s)
      @definition_cache[definition_key(file, contents)] = by_path[real].uniq
    end
  end

  def self.store_definitions(file, contents, entries, error)
    key = definition_key(file, contents)
    if error
      @definition_cache[key] = []
      @definition_errors[key] = error
      return
    end

    @definition_errors.delete(key)
    real = File.realpath(file.to_s)
    @definition_cache[key] = entries
      .select { |entry| entry.fetch("path") == real }
      .map { |entry| entry.fetch("name") }
      .uniq
  end

  def self.collect_definitions(paths)
    stdout, success, stderr = MarkdownLinks.python_output(PYTHON_TEST_DEFINITIONS, *paths)
    return [nil, pytest_error(stderr)] unless success

    payload = stdout.lines.reverse.find { |line| line.start_with?(DEFINITIONS_MARKER) }
    return [nil, "missing test definitions output"] unless payload

    [JSON.parse(payload.delete_prefix(DEFINITIONS_MARKER)), nil]
  rescue JSON::ParserError => e
    [nil, e.message]
  end

  def self.pytest_error(stderr)
    lines = stderr.lines.map(&:strip).reject(&:empty?)
    details = lines.select do |line|
      line.start_with?("E ", "ERROR ", "FAILED ")
    end
    return details.first(12).join("; ") unless details.empty?

    lines.last || "pytest collection failed"
  end

  def self.definition_error(test_file, contents)
    @definition_errors ||= {}
    @definition_errors[definition_key(test_file, contents)]
  end

  def self.test_definitions(test_file, contents)
    key = definition_key(test_file, contents)
    @definition_cache ||= {}
    return @definition_cache[key] if @definition_cache.key?(key)

    entries, error = collect_definitions([test_file.to_s])
    store_definitions(test_file, contents, entries, error)
    @definition_cache[key]
  end

  def self.mentions?(file, requirement, contents)
    content(file, contents).match?(/(?<![\p{L}\p{N}_-])#{Regexp.escape(requirement)}(?![\p{L}\p{N}_-])/)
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

  repo_root = File.expand_path("..", __dir__)
  errors = SpecLinks.validate(repo_root)
  errors += ChangeSpec.validate(body) if check_body
  abort errors.join("\n") unless errors.empty?
end
