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
    common_tokens = MarkdownIt("commonmark").parse(text)
    paragraphs = []
    for token in common_tokens:
        if token.type == "paragraph_open" and token.map:
            paragraphs.append((token.map[0], token.map[1]))

    def table_allowed(header_index):
        return not any(start < header_index < end for start, end in paragraphs)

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

    tables = []
    table_links = []
    accepted_ranges = []
    current = None
    section = None
    row = None
    row_links = []
    cell_index = -1
    for token in MarkdownIt("commonmark").enable("table").parse(text):
        if token.type == "table_open":
            current = {
                "line": (token.map[0] + 1) if token.map else 1,
                "header": [],
                "rows": [],
            }
            allowed = table_allowed(token.map[0]) if token.map else True
            if allowed and token.map:
                accepted_ranges.append((token.map[0], token.map[1]))
            if not allowed:
                current = False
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
        elif token.type == "inline" and row is not None:
            if current is not False:
                row["cells"][cell_index] = token.content.strip()
                row_links.extend(
                    collect_links(token.children or [], row["line"], row["line"], cell_index)
                )
        elif token.type == "tr_close":
            if current is not False and row is not None:
                if section == "head":
                    current["header"] = row["cells"]
                else:
                    current["rows"].append(row)
                    table_links.extend(row_links)
            row = None
            row_links = []
            cell_index = -1
        elif token.type == "table_close":
            if current is not False and current is not None:
                tables.append(current)
            current = None
            section = None

    links = []
    for token in common_tokens:
        if token.type != "inline" or not token.map:
            continue
        start, end = token.map
        if any(start < range_end and end > range_start for range_start, range_end in accepted_ranges):
            continue
        links.extend(
            collect_links(token.children or [], start + 1, end, None)
        )
    links.extend(table_links)
    print(json.dumps({"tables": tables, "links": links}))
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

  def self.scan_document(text)
    source = text.to_s
    digest = Digest::SHA256.hexdigest(source)
    @scan_cache ||= {}
    @scan_cache[digest] ||= begin
      stdout = run_python(PYTHON_SCAN, stdin: source, error: "Cannot parse Markdown")
      data = JSON.parse(stdout)
      { tables: data.fetch("tables"), links: data.fetch("links") }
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
