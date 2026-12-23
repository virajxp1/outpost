# frozen_string_literal: true

require "digest"
require "json"
require "pathname"

module MarkdownLinks
  PYTHON_SCAN = <<~'PY'.freeze
    import json
    import sys

    from markdown_it import MarkdownIt

    text = sys.stdin.read()
    lines = text.splitlines()
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    ignored = set()
    for token in tokens:
        if token.type in ("fence", "code_block", "html_block") and token.map:
            start, end = token.map
            for index in range(start, min(end, len(lines))):
                ignored.add(index + 1)

    def token_text(tokens):
        parts = []
        for token in tokens or []:
            if token.type in ("text", "code_inline"):
                parts.append(token.content)
            elif token.type == "image":
                parts.append(token_text(token.children) or (token.attrGet("alt") or ""))
            elif token.type in ("softbreak", "hardbreak"):
                parts.append(" ")
            elif token.children:
                parts.append(token_text(token.children))
        return "".join(parts)

    def find_line(start_line, end_line, href, label):
        for index in range(max(0, start_line - 1), min(end_line, len(lines))):
            if href and href in lines[index]:
                return index + 1
        for index in range(max(0, start_line - 1), min(end_line, len(lines))):
            if label and label in lines[index]:
                return index + 1
        return start_line

    def collect_links(children, start_line, end_line, cell):
        found = []
        index = 0
        while index < len(children):
            token = children[index]
            if token.type == "link_open":
                href = token.attrGet("href") or ""
                end = index + 1
                label_parts = []
                nested = []
                while end < len(children) and children[end].type != "link_close":
                    child = children[end]
                    label_parts.append(token_text([child]))
                    if child.type == "image":
                        src = child.attrGet("src") or ""
                        alt = child.attrGet("alt") or token_text(child.children)
                        nested.append((src, alt))
                    end += 1
                label = "".join(label_parts)
                line = find_line(start_line, end_line, href, label)
                found.append({"line": line, "label": label, "href": href, "cell": cell})
                for src, alt in nested:
                    nested_line = find_line(start_line, end_line, src, alt)
                    found.append(
                        {"line": nested_line, "label": alt, "href": src, "cell": cell}
                    )
                index = end + 1
            elif token.type == "image":
                src = token.attrGet("src") or ""
                alt = token.attrGet("alt") or token_text(token.children)
                line = find_line(start_line, end_line, src, alt)
                found.append({"line": line, "label": alt, "href": src, "cell": cell})
                index += 1
            else:
                index += 1
        return found

    links = []
    row_line = None
    cell_index = None
    for token in tokens:
        if token.type == "tr_open":
            row_line = (token.map[0] + 1) if token.map else 1
            cell_index = -1
        elif token.type in ("th_open", "td_open"):
            cell_index += 1
        elif token.type == "tr_close":
            row_line = None
            cell_index = None
        elif token.type == "inline":
            children = token.children or []
            if row_line is not None:
                links.extend(
                    collect_links(children, row_line, row_line + 1, cell_index)
                )
            elif token.map:
                start = token.map[0] + 1
                links.extend(collect_links(children, start, token.map[1], None))

    print(json.dumps({"ignored_lines": sorted(ignored), "links": links}))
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

  def self.scan_document(text)
    source = text.to_s
    digest = Digest::SHA256.hexdigest(source)
    @scan_cache ||= {}
    @scan_cache[digest] ||= begin
      stdout = IO.popen(python_command + ["-c", PYTHON_SCAN], "r+") do |io|
        io.write(source)
        io.close_write
        io.read
      end
      abort "Cannot parse Markdown" unless $?.success?

      data = JSON.parse(stdout)
      {
        ignored_lines: data.fetch("ignored_lines"),
        links: data.fetch("links")
      }
    end
  end

  def self.href_path(href)
    return nil if href.match?(%r{\A(?:[a-zA-Z][\w+.-]*:|//|[?#])})

    path = href.split(/[?#]/, 2).first
    path.nil? || path.empty? ? nil : path
  end

  def self.resolve(doc, path)
    Pathname.new(doc.to_s).dirname.join(path).cleanpath
  end

  def self.escaped?(text, index)
    count = 0
    i = index - 1
    while i >= 0 && text[i] == "\\"
      count += 1
      i -= 1
    end
    count.odd?
  end

  def self.row_cells(row)
    split_row(row)
  end

  def self.split_row(row)
    lead, trail = trim_bounds(row)
    start_idx = lead
    end_idx = trail
    start_idx += 1 if start_idx < end_idx && row[start_idx] == "|"
    end_idx -= 1 if end_idx > start_idx && row[end_idx - 1] == "|" &&
                    !escaped?(row, end_idx - 1)

    cells = []
    cell_start = start_idx
    i = start_idx
    while i < end_idx
      if row[i] == "|" && !escaped?(row, i)
        cells << row[cell_start...i].to_s.strip
        cell_start = i + 1
      end
      i += 1
    end
    cells << row[cell_start...end_idx].to_s.strip
    cells
  end

  def self.trim_bounds(text)
    lead = 0
    lead += 1 while lead < text.length && text[lead] =~ /\s/
    trail = text.length
    trail -= 1 while trail > lead && text[trail - 1] =~ /\s/
    [lead, trail]
  end

  def self.separator_row?(cells)
    !cells.empty? && cells.all? { |cell| cell.match?(/\A:?-+:?\z/) }
  end

  def self.plain_id(raw)
    value = raw.to_s.strip
    wrappers = [["**", "**"], ["__", "__"], ["`", "`"], ["*", "*"], ["_", "_"], ["~~", "~~"]]
    loop do
      changed = false
      wrappers.each do |open, close|
        next unless value.start_with?(open) && value.end_with?(close)
        next if value.length < open.length + close.length

        value = value[open.length...(value.length - close.length)].to_s.strip
        changed = true
      end
      break unless changed
    end
    value
  end
end
