# frozen_string_literal: true

require "digest"
require "json"
require "pathname"
require "uri"

module MarkdownLinks
  PYTHON_SCAN = <<~'PY'.freeze
    import bisect
    import json
    import sys

    from markdown_it import MarkdownIt

    text = sys.stdin.read()
    lines = text.split("\n")

    def multiline_code_span_spans(content):
        starts = [0]
        for index, character in enumerate(content):
            if character == "\n":
                starts.append(index + 1)

        def line_of(offset):
            return bisect.bisect_right(starts, offset) - 1

        spans = []
        length = len(content)
        index = 0
        while index < length:
            character = content[index]
            if character == "\\":
                if index + 1 < length and content[index + 1] != "\n":
                    index += 2
                else:
                    index += 1
                continue
            if character != "`":
                index += 1
                continue
            run_end = index
            while run_end < length and content[run_end] == "`":
                run_end += 1
            run = run_end - index
            search = run_end
            closing = None
            while search < length:
                if content[search] != "`":
                    search += 1
                    continue
                candidate_end = search
                while candidate_end < length and content[candidate_end] == "`":
                    candidate_end += 1
                if candidate_end - search == run:
                    closing = candidate_end
                    break
                search = candidate_end
            if closing is None:
                index = run_end
                continue
            first_line = line_of(index)
            last_line = line_of(closing - 1)
            if last_line > first_line:
                line_start = starts[last_line]
                line_end = content.find("\n", line_start)
                if line_end < 0:
                    line_end = length
                before = content[line_start:closing - 1]
                line_text = content[line_start:line_end]
                spans.append((first_line, last_line, before, line_text))
            index = closing
        return spans

    def mask_comments(source):
        masked = []
        in_comment = False
        code_run = 0
        for line in source.split("\n"):
            if not line.strip() and not in_comment:
                code_run = 0
            output = []
            index = 0
            length = len(line)
            while index < length:
                if in_comment:
                    closing = line.find("-->", index)
                    if closing < 0:
                        break
                    index = closing + 3
                    in_comment = False
                    continue
                character = line[index]
                if character == "\\" and code_run == 0:
                    output.append(line[index:index + 2])
                    index += 2
                    continue
                if character == "`":
                    end = index
                    while end < length and line[end] == "`":
                        end += 1
                    run = end - index
                    if code_run == 0:
                        code_run = run
                    elif code_run == run:
                        code_run = 0
                    output.append(line[index:end])
                    index = end
                    continue
                if code_run == 0 and line.startswith("<!--", index):
                    in_comment = True
                    index += 4
                    continue
                output.append(character)
                index += 1
            masked.append("".join(output))
        return masked

    def mask_code_spans(source):
        starts = [0]
        for index, character in enumerate(source):
            if character == "\n":
                starts.append(index + 1)
        masked = [list(line) for line in source.split("\n")]
        length = len(source)
        index = 0
        while index < length:
            character = source[index]
            if character == "\\":
                if index + 1 < length and source[index + 1] != "\n":
                    index += 2
                else:
                    index += 1
                continue
            if character != "`":
                index += 1
                continue
            run_end = index
            while run_end < length and source[run_end] == "`":
                run_end += 1
            run = run_end - index
            search = run_end
            closing = None
            while search < length:
                if source[search] != "`":
                    search += 1
                    continue
                candidate_end = search
                while candidate_end < length and source[candidate_end] == "`":
                    candidate_end += 1
                if candidate_end - search == run:
                    closing = candidate_end
                    break
                search = candidate_end
            if closing is None:
                index = run_end
                continue
            for position in range(index, closing):
                if source[position] == "\n":
                    continue
                line_number = bisect.bisect_right(starts, position) - 1
                masked[line_number][position - starts[line_number]] = " "
            index = closing
        return ["".join(characters) for characters in masked]

    commonmark = MarkdownIt("commonmark")
    table_parser = MarkdownIt("commonmark").enable("table")
    visible_lines = mask_comments(text)
    search_lines = mask_code_spans(text)

    protected_source_lines = set()
    for token in commonmark.parse(text):
        if token.type == "inline" and token.map and token.content:
            base = token.map[0]
            for first_line, last_line, before, line_text in multiline_code_span_spans(
                token.content
            ):
                # A closing backtick inside pipe-separated cells belongs to a
                # real table row, not to a code span that wraps the table.
                if "|" in before and line_text.count("|") >= 2:
                    continue
                closing_line = base + last_line
                protected_source_lines.update(range(base + first_line, closing_line + 1))

    def token_text(tokens):
        parts = []
        for token in tokens or []:
            if token.type in ("text", "code_inline"):
                parts.append(token.content)
            elif token.type == "image":
                parts.append(token_text(token.children) or (token.attrGet("alt") or ""))
            elif token.type in ("softbreak", "hardbreak", "html_inline"):
                parts.append(" ")
            elif token.children:
                parts.append(token_text(token.children))
        return "".join(parts)

    def image_info(token):
        return token.attrGet("src") or "", token.attrGet("alt") or token_text(token.children)

    def find_line(start_line, end_line, href, label, used):
        first = max(0, start_line - 1)
        last = min(end_line, len(lines))
        markers = []
        if href and label:
            markers.append("[" + label + "](<" + href + ">")
            markers.append("[" + label + "](" + href)
        if href:
            markers.append("](<" + href + ">")
            markers.append("](" + href)
        if label:
            markers.append("[" + label + "]")
        needles = list(dict.fromkeys(needle for needle in (*markers, href, label) if needle))
        for needle in needles:
            for index in range(first, last):
                seen = used.get((index, needle), 0)
                if search_lines[index].count(needle) > seen:
                    for candidate in needles:
                        used[(index, candidate)] = used.get((index, candidate), 0) + 1
                    return index + 1
        return start_line

    def add_link(found, used, start_line, end_line, label, href, cell):
        line = find_line(start_line, end_line, href, label, used)
        found.append({"line": line, "label": label, "href": href, "cell": cell})

    def collect_links(children, start_line, end_line, cell):
        found = []
        used = {}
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
                        nested.append(image_info(child))
                    end += 1
                label = "".join(label_parts)
                add_link(found, used, start_line, end_line, label, href, cell)
                for src, alt in nested:
                    add_link(found, used, start_line, end_line, alt, src, cell)
                index = end + 1
            elif token.type == "image":
                src, alt = image_info(token)
                add_link(found, used, start_line, end_line, alt, src, cell)
                index += 1
            else:
                index += 1
        return found

    tables = []
    links = []
    hidden_lines = set()
    code_lines = set()
    headings = []

    current = None
    section = None
    row = None
    row_links = []
    cell_index = -1
    suppressed_table = False
    heading_tag = None
    for token in table_parser.parse(text):
        if token.map and not suppressed_table and token.type in (
            "fence",
            "code_block",
            "html_block",
        ):
            line_range = range(token.map[0] + 1, token.map[1] + 1)
            hidden_lines.update(line_range)
            if token.type in ("fence", "code_block"):
                code_lines.update(line_range)

        if token.type == "table_close":
            if not suppressed_table and current is not None:
                tables.append(current)
            current = None
            section = None
            row = None
            row_links = []
            cell_index = -1
            suppressed_table = False
            continue
        if suppressed_table:
            continue
        if token.type == "table_open":
            if token.map and token.map[0] in protected_source_lines:
                suppressed_table = True
                hidden_lines.update(range(token.map[0] + 1, token.map[1] + 1))
                current = None
                continue
            current = {
                "line": (token.map[0] + 1) if token.map else 1,
                "header": [],
                "rows": [],
            }
        elif token.type == "heading_open":
            heading_tag = token.tag if token.level == 0 else None
        elif token.type == "heading_close":
            heading_tag = None
        elif token.type == "thead_open":
            section = "head"
        elif token.type == "tbody_open":
            section = "body"
        elif token.type == "tr_open":
            row = {
                "line": (token.map[0] + 1) if token.map else 1,
                "cells": [],
            }
            row_links = []
            cell_index = -1
        elif token.type in ("th_open", "td_open"):
            if row is not None:
                cell_index += 1
                row["cells"].append("")
        elif token.type == "inline":
            if heading_tag:
                if token.map:
                    headings.append(
                        {
                            "line": token.map[0] + 1,
                            "tag": heading_tag,
                            "text": token_text(token.children or []).strip(),
                        }
                    )
                heading_tag = None
            if row is not None and current is not None:
                row["cells"][cell_index] = token.content.strip()
                row_links.extend(
                    collect_links(token.children or [], row["line"], row["line"], cell_index)
                )
            elif current is None and token.map:
                start, end = token.map
                links.extend(
                    collect_links(token.children or [], start + 1, end, None)
                )
        elif token.type == "tr_close":
            if current is not None and row is not None:
                if section == "head":
                    current["header"] = row["cells"]
                    links.extend(row_links)
                else:
                    current["rows"].append(row)
                    links.extend(row_links)
            row = None
            row_links = []
            cell_index = -1

    print(
        json.dumps(
            {
                "tables": tables,
                "links": links,
                "hidden_lines": sorted(hidden_lines),
                "code_lines": sorted(code_lines),
                "headings": headings,
                "visible_lines": visible_lines,
            }
        )
    )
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

  def self.run_python(script, *args, stdin: nil, error: "Cannot run Python helper")
    stdout = IO.popen(python_command + ["-c", script, *args], "r+") do |io|
      io.write(stdin) if stdin
      io.close_write
      io.read
    end
    abort error unless $?.success?

    stdout
  end

  def self.normalize(text)
    text.to_s.gsub("\r\n", "\n").gsub("\r", "\n")
  end

  def self.scan_document(text)
    source = normalize(text)
    digest = Digest::SHA256.hexdigest(source)
    @scan_cache ||= {}
    @scan_cache[digest] ||= begin
      stdout = run_python(PYTHON_SCAN, stdin: source, error: "Cannot parse Markdown")
      data = JSON.parse(stdout)
      {
        tables: data.fetch("tables"),
        links: data.fetch("links"),
        hidden_lines: data.fetch("hidden_lines"),
        code_lines: data.fetch("code_lines"),
        headings: data.fetch("headings"),
        visible_lines: data.fetch("visible_lines")
      }
    end
  end

  def self.hidden_lines(text)
    source = text.to_s
    source.empty? ? [] : scan_document(source).fetch(:hidden_lines)
  end

  def self.href_path(href)
    return nil if href.match?(%r{\A(?:[a-zA-Z][\w+.-]*:|//|[?#])})

    path = href.split(/[?#]/, 2).first
    path.nil? || path.empty? ? nil : URI::DEFAULT_PARSER.unescape(path)
  end

  def self.resolve(doc, path)
    Pathname.new(doc.to_s).dirname.join(path).cleanpath
  rescue ArgumentError
    nil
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
