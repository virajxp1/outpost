# frozen_string_literal: true

require "pathname"

module MarkdownLinks
  LINK = /\[([^\]]*)\]\(([^)\s]+)\)/.freeze

  def self.live_links(line, code_masked)
    links = []
    offset = 0
    while (match = LINK.match(line, offset))
      offset = match.end(0)
      next if escaped?(line, match.begin(0))
      next if code_masked[match.begin(0)] == " "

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

  def self.row_cells(row, comment_masked = nil, code_masked = nil)
    split_row(row, comment_masked, code_masked).map { |raw, _comment, _code| raw }
  end

  def self.split_row(row, comment_masked = nil, code_masked = nil)
    delimiter_mask = comment_masked || row
    code_mask = code_masked || delimiter_mask
    lead, trail = trim_bounds(row)
    start_idx = lead
    end_idx = trail
    if start_idx < end_idx && delimiter_mask[start_idx] == "|" &&
       !escaped?(row, start_idx)
      start_idx += 1
    end
    if end_idx > start_idx && delimiter_mask[end_idx - 1] == "|" &&
       !escaped?(row, end_idx - 1)
      end_idx -= 1
    end

    segments = []
    cell_start = start_idx
    i = start_idx
    while i < end_idx
      if delimiter_mask[i] == "|" && !escaped?(row, i)
        segments << [cell_start, i]
        cell_start = i + 1
      end
      i += 1
    end
    segments << [cell_start, end_idx]
    segments.map do |from, to|
      trim_cells(
        row[from...to].to_s,
        delimiter_mask[from...to].to_s,
        code_mask[from...to].to_s
      )
    end
  end

  def self.trim_bounds(text)
    lead = 0
    lead += 1 while lead < text.length && text[lead] =~ /\s/
    trail = text.length
    trail -= 1 while trail > lead && text[trail - 1] =~ /\s/
    [lead, trail]
  end

  def self.trim_cells(raw, comment_mask, code_mask)
    lead, trail = trim_bounds(raw)
    [raw[lead...trail].to_s, comment_mask[lead...trail].to_s, code_mask[lead...trail].to_s]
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

  def self.live_lines(text)
    lines = []
    fence_char = nil
    fence_len = 0
    in_comment = false
    text.to_s.each_line.with_index(1) do |line, number|
      marker = fence_marker(line)
      if fence_char
        if marker && marker[0] == fence_char && marker[1] >= fence_len &&
           marker[2].empty?
          fence_char = nil
          fence_len = 0
        end
        next
      end
      if marker && !in_comment
        fence_char = marker[0]
        fence_len = marker[1]
        next
      end
      comment_masked, code_masked, in_comment = mask_line(line, in_comment)
      lines << [line, comment_masked, code_masked, number]
    end
    lines
  end

  def self.fence_marker(line)
    text = strip_blockquotes(line)
    spaces = 0
    spaces += 1 while spaces < text.length && text[spaces] == " "
    return nil if spaces > 3

    text = text[spaces..-1].to_s
    return nil if text.empty?

    char = text[0]
    return nil unless char == "`" || char == "~"

    count = 0
    count += 1 while count < text.length && text[count] == char
    return nil if count < 3

    rest = text[count..-1].to_s
    return nil if char == "`" && rest.include?("`")

    [char, count, rest.strip]
  end

  def self.strip_blockquotes(line)
    text = line
    loop do
      spaces = 0
      spaces += 1 while spaces < text.length && text[spaces] == " "
      break unless spaces <= 3 && text[spaces] == ">"

      text = text[(spaces + 1)..-1].to_s
      text = text[1..-1].to_s if text.start_with?(" ", "\t")
    end
    text
  end

  def self.unmatched_backtick_runs(line)
    unmatched = []
    i = 0
    while i < line.length
      if line[i] == "`" && !escaped?(line, i)
        run = backtick_run(line, i)
        closing = closing_backticks(line, i + run, run)
        if closing
          i = closing + run
        else
          unmatched << run
          i += run
        end
      else
        i += 1
      end
    end
    unmatched
  end

  def self.backtick_run_lengths(line)
    lengths = []
    i = 0
    while i < line.length
      if line[i] == "`"
        run = backtick_run(line, i)
        lengths << run
        i += run
      else
        i += 1
      end
    end
    lengths
  end

  def self.mask_line(line, in_comment)
    comment_masked = line.dup
    code_masked = line.dup
    i = 0
    while i < line.length
      if in_comment
        if line[i, 3] == "-->"
          text = mask_text(line[i, 3])
          comment_masked[i, 3] = text
          code_masked[i, 3] = text
          in_comment = false
          i += 3
        else
          masked_char = mask_char(line[i])
          comment_masked[i] = masked_char
          code_masked[i] = masked_char
          i += 1
        end
        next
      end

      if line[i] == "`" && !escaped?(line, i)
        run = backtick_run(line, i)
        closing = closing_backticks(line, i + run, run)
        if closing
          finish = closing + run
          code_masked[i, finish - i] = mask_text(line[i...finish])
          i = finish
          next
        else
          i += run
          next
        end
      end

      if line[i, 4] == "<!--" && !escaped?(line, i)
        text = mask_text(line[i, 4])
        comment_masked[i, 4] = text
        code_masked[i, 4] = text
        in_comment = true
        i += 4
        next
      end
      i += 1
    end
    [comment_masked, code_masked, in_comment]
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
        length = backtick_run(line, i)
        return i if length == run

        i += length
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
