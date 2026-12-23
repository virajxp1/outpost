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

      if in_comment
        next unless line.include?("-->")

        in_comment = false
        line = line.split("-->", 2)[1]
      end

      line = line.gsub(/<!--.*?-->/, "")
      if line.include?("<!--")
        line = line.split("<!--", 2)[0]
        in_comment = true
      end
      line = line.gsub(/`+[^`]*`+/, "")
      lines << [line, number]
    end
    lines
  end
end
