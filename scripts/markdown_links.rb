# frozen_string_literal: true

require "pathname"

module MarkdownLinks
  def self.live_links(line, code_masked)
    links = []
    i = 0
    while i < line.length
      if line[i] == "[" && !escaped?(line, i) && code_masked[i] != " "
        label_end = label_end_index(line, i + 1)
        if label_end && line[label_end + 1] == "(" &&
           code_masked[label_end + 1] != " "
          parsed = parse_destination(line, label_end + 2)
          if parsed
            url, close = parsed
            path = url.split(/[?#]/, 2).first
            unless url.match?(%r{\A(?:[a-zA-Z][\w+.-]*:|//|[?#])}) ||
                   path.nil? || path.empty?
              links << [line[(i + 1)...label_end], url, path]
            end
            i = close + 1
            next
          end
        end
      end
      i += 1
    end
    links
  end

  def self.label_end_index(line, start)
    i = start
    while i < line.length
      return i if line[i] == "]" && !escaped?(line, i)
      return nil if line[i] == "["

      i += 1
    end
    nil
  end

  def self.parse_destination(line, start)
    return nil if start >= line.length

    if line[start] == "<"
      closing = line.index(">", start + 1)
      return nil unless closing && line[closing + 1] == ")"

      return [line[(start + 1)...closing], closing + 1]
    end

    j = start
    depth = 0
    while j < line.length
      char = line[j]
      break if char == "\n" || char == "\r"

      if char == "\\"
        j += 2
        next
      elsif char == "("
        depth += 1
        j += 1
      elsif char == ")"
        if depth.zero?
          return nil if j == start

          return [line[start...j], j]
        end
        depth -= 1
        j += 1
      elsif char =~ /\s/
        break
      else
        j += 1
      end
    end
    nil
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
    fence_depth = 0
    in_comment = false
    text.to_s.each_line.with_index(1) do |line, number|
      marker = fence_marker(line)
      if fence_char
        if marker && marker[0] == fence_char && marker[1] >= fence_len &&
           marker[2].empty? && marker[3] == fence_depth
          fence_char = nil
          fence_len = 0
          fence_depth = 0
        elsif marker && marker[3] < fence_depth
          fence_char = marker[0]
          fence_len = marker[1]
          fence_depth = marker[3]
        end
        next
      end
      if !in_comment && (line.start_with?("    ") || line.start_with?("\t"))
        next
      end
      if marker && !in_comment
        fence_char = marker[0]
        fence_len = marker[1]
        fence_depth = marker[3]
        next
      end
      comment_masked, code_masked, in_comment = mask_line(line, in_comment)
      lines << [line, comment_masked, code_masked, number]
    end
    lines
  end

  def self.fence_marker(line)
    text, depth = strip_blockquotes(line)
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

    [char, count, rest.strip, depth]
  end

  def self.strip_blockquotes(line)
    text = line
    depth = 0
    loop do
      spaces = 0
      spaces += 1 while spaces < text.length && text[spaces] == " "
      break unless spaces <= 3 && text[spaces] == ">"

      depth += 1
      text = text[(spaces + 1)..-1].to_s
      text = text[1..-1].to_s if text.start_with?(" ", "\t")
    end
    [text, depth]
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
