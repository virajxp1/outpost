# frozen_string_literal: true

require "pathname"

module MarkdownLinks
  def self.local_links(line)
    links = []
    line.scan(/\[([^\]]*)\]\(([^)\s]+)\)/) do |label, url|
      next if url.match?(%r{\A(?:[a-zA-Z][\w+.-]*:|//|[?#])})

      path = url.split(/[?#]/, 2).first
      next if path.nil? || path.empty?

      links << [label, url, path]
    end
    links
  end

  def self.resolve(doc, path)
    Pathname.new(doc.to_s).dirname.join(path).cleanpath
  end

  def self.live_lines(text)
    lines = []
    fence = nil
    in_comment = false
    text.each_line.with_index(1) do |line, number|
      if fence
        fence = nil if line.strip.start_with?(fence)
        next
      end

      stripped = line.lstrip
      if !in_comment && (opening = stripped[/\A(`{3,}|~{3,})/, 1])
        fence = opening
        next
      end

      line, in_comment = strip_comments(line, in_comment)
      line = line.gsub(/`+[^`]*`+/, "")
      lines << [line, number]
    end
    lines
  end

  def self.strip_comments(line, in_comment)
    output = String.new
    rest = line
    loop do
      if in_comment
        closing = rest.index("-->")
        break unless closing

        rest = rest[(closing + 3)..-1] || ""
        in_comment = false
      else
        opening = rest.index("<!--")
        unless opening
          output << rest
          break
        end
        output << rest[0...opening]
        rest = rest[(opening + 4)..-1] || ""
        in_comment = true
      end
    end
    [output, in_comment]
  end
end
