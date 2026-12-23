# frozen_string_literal: true

require "pathname"

module MarkdownLinks
  LINK = /\[([^\]]*)\]\(([^)\s]+)\)/.freeze

  def self.local_links(line, masked = nil)
    links = []
    offset = 0
    while (match = LINK.match(line, offset))
      offset = match.end(0)
      next if escaped?(line, match.begin(0))
      next if masked && masked[match.begin(0)] == " "

      label = match[1]
      url = match[2]
      next if url.match?(%r{\A(?:[a-zA-Z][\w+.-]*:|//|[?#])})

      path = url.split(/[?#]/, 2).first
      next if path.nil? || path.empty?

      links << [label, url, path]
    end
    links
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

  def self.resolve(doc, path)
    Pathname.new(doc.to_s).dirname.join(path).cleanpath
  end

  def self.row_cells(row, masked = nil)
    split_row(row, masked).map { |raw, _mask| raw }
  end

  def self.split_row(row, masked = nil)
    mask = masked || row
    lead, trail = trim_bounds(row)
    start_idx = lead
    end_idx = trail
    start_idx += 1 if start_idx < end_idx && row[start_idx] == "|"
    if end_idx > start_idx && row[end_idx - 1] == "|" &&
       !escaped?(row, end_idx - 1)
      end_idx -= 1
    end

    segments = []
    cell_start = start_idx
    i = start_idx
    while i < end_idx
      if row[i] == "|" && !escaped?(row, i)
        segments << [cell_start, i]
        cell_start = i + 1
      end
      i += 1
    end
    segments << [cell_start, end_idx]
    segments.map do |from, to|
      trim_pair(row[from...to].to_s, mask[from...to].to_s)
    end
  end

  def self.trim_bounds(text)
    lead = 0
    lead += 1 while lead < text.length && text[lead] =~ /\s/
    trail = text.length
    trail -= 1 while trail > lead && text[trail - 1] =~ /\s/
    [lead, trail]
  end

  def self.trim_pair(raw, mask)
    lead, trail = trim_bounds(raw)
    [raw[lead...trail].to_s, mask[lead...trail].to_s]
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

  def self.live_lines(text, mask_code: true)
    lines = []
    fence_char = nil
    fence_len = 0
    in_comment = false
    text.to_s.each_line.with_index(1) do |line, number|
      if fence_char
        closing = line[/\A\s*(`{3,}|~{3,})\s*\z/, 1]
        if closing && closing[0] == fence_char && closing.length >= fence_len
          fence_char = nil
          fence_len = 0
        end
        next
      end
      opening = line[/\A\s*(`{3,}|~{3,})/, 1]
      if opening && !in_comment
        fence_char = opening[0]
        fence_len = opening.length
        next
      end
      masked, in_comment = mask_line(line, in_comment, mask_code)
      lines << [line, masked, number]
    end
    lines
  end

  def self.mask_line(line, in_comment, mask_code)
    masked = line.dup
    i = 0
    while i < line.length
      if in_comment
        if line[i, 3] == "-->"
          masked[i, 3] = mask_text(line[i, 3])
          in_comment = false
          i += 3
        else
          masked[i] = mask_char(line[i])
          i += 1
        end
        next
      end

      if line[i] == "`" && !escaped?(line, i)
        run = backtick_run(line, i)
        closing = closing_backticks(line, i + run, run)
        if closing
          finish = closing + run
          masked[i, finish - i] = mask_text(line[i...finish]) if mask_code
          i = finish
          next
        end
      end

      if line[i, 4] == "<!--" && !escaped?(line, i)
        masked[i, 4] = mask_text(line[i, 4])
        in_comment = true
        i += 4
        next
      end
      i += 1
    end
    [masked, in_comment]
  end

  def self.backtick_run(line, start)
    finish = start
    finish += 1 while finish < line.length && line[finish] == "`"
    finish - start
  end

  def self.closing_backticks(line, start, run)
    i = start
    while i < line.length
      if line[i] == "`"
        finish = i
        finish += 1 while finish < line.length && line[finish] == "`"
        return i if finish - i == run

        i = finish
      else
        i += 1
      end
    end
    nil
  end

  def self.mask_text(text)
    text.each_char.map { |char| mask_char(char) }.join
  end

  def self.mask_char(char)
    char == "\n" ? "\n" : " "
  end
end
