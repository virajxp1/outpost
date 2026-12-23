# frozen_string_literal: true

require "fileutils"
require "open3"
require "rbconfig"
require "tmpdir"

require_relative "check_spec"

template = File.read(".github/pull_request_template.md")
valid = template.sub("## What\n", "## What\nCheck the proposed change.\n")
                .sub("## Why\n", "## Why\nPrevent empty descriptions.\n")
                .sub("| | |", "| Reject blanks | Tested with an empty body |")
                .sub("## Out of scope\n", "## Out of scope\nExternal links.\n")

{
  "filled template" => valid,
  "Windows line endings" => valid.gsub("\n", "\r\n"),
  "carriage return line endings" => valid.gsub("\n", "\r"),
  "Unicode and optional outer pipes" => valid.sub("| Reject blanks | Tested with an empty body |", "拒绝空白 | 通过"),
  "escaped pipe" => valid.sub("Reject blanks") { 'Reject a \\| b' },
  "indented headings" => valid.gsub(/^## /, "  ## "),
  "heading with trailing comment" => valid.sub("## What\n", "## What <!-- note -->\n"),
  "comment with visible text" => valid.sub("External links.", "<!-- note --> None."),
  "inline code comment marker" => valid.sub("Check the proposed change.", "Keep `<!--` literal."),
  "escaped comment marker" => valid.sub("External links.", "Literal \\<!-- marker."),
  "duplicate heading keeps content" => valid.sub("## Out of scope\n", "## Why\n\n## Out of scope\n"),
  "comment marker in criterion" => valid.sub("Reject blanks", "`<!--` ok"),
  "unclosed comment in tilde fence" => valid.sub(
    "External links.",
    "External links.\n~~~html\n<!-- unclosed\n~~~"
  ),
  "unclosed comment in backtick fence" => valid.sub(
    "External links.",
    "External links.\n```html\n\n<!-- unclosed\n```"
  ),
  "comment marker inside pre block" => valid.sub(
    "External links.",
    "External links.\n<pre>\n<!--\n</pre>"
  )
}.each do |name, body|
  abort "Rejected #{name}" unless ChangeSpec.validate(body).empty?
end

indented_evidence = <<~MD
  ## What

  Change.

  ## Why

  Reason.

  ## Acceptance criteria and verification

      | Criterion | Evidence |
      | --- | --- |
      | A | B |

  ## Out of scope

  None.
MD

raw_html_sections = <<~MD
  <details>
  ## What
  Hidden
  ## Why
  Hidden
  ## Acceptance criteria and verification
  | Criterion | Evidence |
  | --- | --- |
  | A | B |
  ## Out of scope
  Hidden
  </details>
MD

extra_table = valid.sub(
  "| Reject blanks | Tested with an empty body |",
  "| A | B |\n\n| C | |"
)

comment_in_table = valid.sub("| --- | --- |", "<!-- x -->\n| --- | --- |")
unclosed_backtick = <<~MD
  ## What
  Change.
  ## Why
  Y `unclosed
  ## Acceptance criteria and verification
  | Criterion | Evidence |
  | --- | --- |
  | A | B |
  ## Out of scope
  <!-- secret -->
MD

{
  "indented evidence table" => indented_evidence,
  "raw HTML sections" => raw_html_sections,
  "malformed table after blank line" => extra_table,
  "comment between table header and divider" => comment_in_table,
  "unclosed backtick does not hide comments" => unclosed_backtick,
  "missing body" => nil,
  "untouched template" => template,
  "quoted example" => "~~~\n#{valid}~~~",
  "missing headers" => valid.sub("| Criterion | Evidence |", "| | |"),
  "missing section" => valid.sub("## Why", "## Other"),
  "hidden instructions" => valid.sub("External links.", "<!-- hint -->"),
  "empty table" => valid.sub(/^\| Reject blanks.*$/, ""),
  "missing criterion" => valid.sub("Reject blanks", " "),
  "missing evidence" => valid.sub("Tested with an empty body", ""),
  "missing evidence in second row" => valid.sub("body |", "body |\n| Another | |"),
  "row without outer pipes" => valid.sub("body |", "body |\nAnother | "),
  "detached evidence" => valid.sub("| Reject blanks", "\n| Reject blanks")
}.each do |name, body|
  abort "Accepted #{name}" if ChangeSpec.validate(body).empty?
end

def write_spec_tree(root, spec, tests)
  doc = File.join(root, "docs/spec/example.md")
  FileUtils.mkdir_p(File.dirname(doc))
  File.write(doc, spec)
  return unless tests

  test_file = File.join(root, "tests/test_example.py")
  FileUtils.mkdir_p(File.dirname(test_file))
  File.write(test_file, tests)
  fixture = File.join(root, "tests/fixtures/example/Dockerfile")
  FileUtils.mkdir_p(File.dirname(fixture))
  File.write(fixture, "FROM scratch\n")
end

def check_spec_links(label, spec, tests, expected = nil)
  Dir.mktmpdir do |root|
    write_spec_tree(root, spec, tests)
    errors = SpecLinks.validate(root)
    if expected.nil?
      abort "Rejected #{label}: #{errors.join("; ")}" unless errors.empty?
    else
      expected = [expected] unless expected.is_a?(Array)
      abort "Accepted #{label}" if errors.empty?
      if errors.length != expected.length
        abort "Wrong error count for #{label}: #{errors.join("; ")}"
      end
      expected.each_with_index do |error, index|
        next if errors[index].include?(error)

        abort "Wrong error for #{label}: #{errors.join("; ")}"
      end
    end
  end
end

spec = <<~MD
  | ID | Behavior | Verification |
  | --- | --- | --- |
  | EX-1 | Works. | [test_one, test_two, test_three and test_async](../../tests/test_example.py#checks) |
  | EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |
MD
tests = <<~PY
  # EX-1
  def test_one():
      pass

  def test_two():
      pass

  def test_three():
      pass

  async def test_async():
      pass

  # EX-2
  def test_four():
      pass
PY

check_spec_links("valid spec links", spec, tests)
check_spec_links(
  "nonstandard requirement ID",
  spec.sub("EX-2", "AUTH-1A"),
  tests.sub("EX-2", "AUTH-1A")
)
check_spec_links(
  "backticked requirement and test name",
  spec.sub("| EX-1 |", "| `EX-1` |").sub("[test_one,", "[`test_one`,"),
  tests
)
check_spec_links(
  "bold requirement ID",
  spec.sub("| EX-2 |", "| **EX-2** |"),
  tests
)
check_spec_links(
  "code span containing comment marker",
  spec.sub("| EX-1 | Works. |", "| EX-1 | Documents `<!--` here. |"),
  tests
)
no_outer = spec.lines.map do |line|
  next line unless line.start_with?("|")

  line.delete_prefix("| ").sub(/ \|\n?\z/, "\n")
end.join
check_spec_links("requirement table without outer pipes", no_outer, tests)
check_spec_links(
  "missing requirement table",
  "# Notes\n\nNo requirement table.\n",
  tests,
  "no requirement table"
)
check_spec_links(
  "requirement table without separator",
  spec.sub("| --- | --- | --- |\n", ""),
  tests,
  "no requirement table with ID, Behavior and Verification columns"
)
check_spec_links(
  "table-like multiline code span is validated",
  spec + "\nUse `example\n| ID | Behavior | Verification |\n| --- | --- | --- |\nend` in prose.\n",
  tests,
  "requirement row has 1 cells; expected 3"
)
check_spec_links(
  "unrelated secondary table",
  spec + "\n| Field | Behavior |\n| --- | --- |\n| a | b |\n",
  tests
)
check_spec_links(
  "requirement row with extra cell",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |",
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) | junk |"
  ),
  tests,
  "requirement row has 4 cells; expected 3"
)
check_spec_links(
  "duplicate requirement ID",
  spec + "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |\n",
  tests,
  "docs/spec/example.md:5: duplicate requirement EX-2"
)
check_spec_links(
  "deleted non-underscore test name",
  spec.sub(
    "[test_four](../../tests/test_example.py)",
    "[test_one, testfoo](../../tests/test_example.py)"
  ),
  tests,
  "tests/test_example.py has no test testfoo"
)
check_spec_links(
  "legacy test-name header rejected",
  spec.sub("| ID | Behavior | Verification |", "| ID | Behavior | Test name |"),
  tests,
  "requirement table header must be ID, Behavior and Verification"
)
check_spec_links(
  "malformed requirement table beside valid table",
  spec + "\n| ID | Behavior | Verification | Extra |\n" \
         "| --- | --- | --- | --- |\n" \
         "| OLD-1 | Stale | None | x |\n",
  tests,
  "requirement table header must be ID, Behavior and Verification"
)
check_spec_links(
  "parametrized test with colons",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_parametrized](../../tests/test_example.py)" },
  tests + "\n\nimport pytest\n\n@pytest.mark.parametrize('value', ['a::b'])\ndef test_parametrized(value):\n    pass\n"
)
Dir.mktmpdir do |root|
  errors = SpecLinks.validate(root)
  abort "Accepted missing spec docs" unless errors.any? { |error| error.include?("No spec documents found under docs/spec") }
end
check_spec_links(
  "escaped backticks around verification link",
  spec.sub(
    "| EX-1 | Works. | [test_one, test_two, test_three and test_async](../../tests/test_example.py#checks) |"
  ) do
    "| EX-1 | Works. | \\` [test_one, test_two, test_three and test_async](../../tests/test_example.py#checks) \\` |"
  end,
  tests
)
check_spec_links(
  "escaped comment marker",
  spec.sub("| EX-1 | Works. |") { "| EX-1 | Literal \\<!-- marker. |" },
  tests
)
check_spec_links(
  "requirement ID inside a longer token",
  spec,
  tests.sub("# EX-1\n", "# MY_EX-1\n"),
  "requirement EX-1 is not mentioned in tests/test_example.py"
)
check_spec_links(
  "requirement ID inside a longer Unicode token",
  spec,
  tests.sub("# EX-2\n", "# EX-2é\n"),
  "requirement EX-2 is not mentioned in tests/test_example.py"
)
check_spec_links(
  "missing non-test link target",
  spec.sub(
    "../../tests/fixtures/example/Dockerfile",
    "../../tests/fixtures/example/missing"
  ),
  tests,
  "missing link target ../../tests/fixtures/example/missing for 'fixture'"
)
check_spec_links(
  "missing non-test verification link target",
  spec.sub(
    "[test_four](../../tests/test_example.py)",
    "[test_four](../../tests/test_example.py), [helper](../../scripts/missing.py)"
  ),
  tests,
  "missing link target ../../scripts/missing.py for 'helper'"
)
check_spec_links(
  "percent-encoded NUL link target",
  spec.sub(
    "../../tests/fixtures/example/Dockerfile",
    "missing%00.md"
  ),
  tests,
  "missing link target missing\u0000.md for 'fixture'"
)
check_spec_links(
  "root-relative link target",
  spec.sub(
    "../../tests/fixtures/example/Dockerfile",
    "/docs/foo.md"
  ),
  tests,
  "missing link target /docs/foo.md for 'fixture'"
)
check_spec_links(
  "link target escapes repository",
  spec.sub(
    "../../tests/fixtures/example/Dockerfile",
    "../../../../../../../../etc/passwd"
  ),
  tests,
  "link target ../../../../../../../../etc/passwd escapes repository"
)
check_spec_links(
  "raw pipe inside a code span",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |",
    "| EX-2 | Uses `a | b`. | [test_four](../../tests/test_example.py) |"
  ),
  tests,
  "requirement row has 4 cells; expected 3"
)
check_spec_links(
  "blank requirement ID",
  spec.sub("| EX-2 |", "| |"),
  tests,
  "requirement row has an empty ID"
)
check_spec_links(
  "unmatched backtick run",
  spec.sub(
    "| EX-1 | Works. | [test_one, test_two, test_three and test_async](../../tests/test_example.py#checks) |"
  ) do
    "| EX-1 | Works. | `` [test_missing](../../tests/test_example.py) ` |"
  end,
  tests,
  "tests/test_example.py has no test test_missing"
)
commented_table = <<~MD
  <!--
  | ID | Behavior | Verification |
  | --- | --- | --- |
  | OLD-1 | Old | None |
  -->
MD
check_spec_links(
  "commented-out requirement table",
  commented_table,
  tests,
  "no requirement table"
)
check_spec_links("commented table beside live table", spec + commented_table, tests)
check_spec_links(
  "verification link outside tests",
  spec.sub("../../tests/test_example.py)", "../../test/test_example.py)"),
  tests,
  [
    "missing link target ../../test/test_example.py for 'test_four'",
    "verification link ../../test/test_example.py is not a pytest test file under tests/"
  ]
)
check_spec_links(
  "file-level verification link beside named test",
  spec.sub(
    "[test_four](../../tests/test_example.py)",
    "[test_four](../../tests/test_example.py), [docker tests](../../tests/test_example.py)"
  ),
  tests
)
Dir.mktmpdir do |root|
  other_test = File.join(root, "tests/test_other.py")
  FileUtils.mkdir_p(File.dirname(other_test))
  File.write(other_test, "def test_other():\n    pass\n")
  write_spec_tree(root, spec.sub(
    "[test_four](../../tests/test_example.py)",
    "[test_four](../../tests/test_example.py), [other tests](../../tests/test_other.py)"
  ), tests)
  errors = SpecLinks.validate(root)
  expected = "requirement EX-2 is not mentioned in tests/test_other.py"
  abort "Accepted unmentioned second test file: #{errors.inspect}" unless errors.any? { |error| error.include?(expected) }
end
check_spec_links(
  "verification link without a test name",
  spec.sub("[test_four](../../tests/test_example.py)") { "[see](../../tests/test_example.py)" },
  tests,
  "tests/test_example.py link 'see' names no test"
)
check_spec_links(
  "multiline code span",
  "# Notes\n\n`[fake](../../tests/test_missing.py)\ncontinues` here.\n\n" + spec,
  tests
)
check_spec_links(
  "quoted fence ends with quote",
  spec + "\n> ```\n> example\n[broken](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "multiline code span stops at heading",
  spec + "\nText `unclosed\n[broken](../../tests/test_missing.py)\n# heading `\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "same-line code span ending with escaped backtick",
  spec + "\nUse `foo\\` here.\nSee `bar` here.\n",
  tests
)
check_spec_links(
  "inline triple backticks are not a fence",
  spec + "\n```inline``` and [broken](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "indented fence is not a fence",
  spec + "\n    ```\n[broken](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "empty behavior cell",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |",
    "| EX-2 | | [test_four](../../tests/test_example.py) |"
  ),
  tests,
  "requirement EX-2 has an empty Behavior"
)
check_spec_links(
  "comment-only behavior cell",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |",
    "| EX-2 | <!-- todo --> | [test_four](../../tests/test_example.py) |"
  ),
  tests,
  "requirement EX-2 has an empty Behavior"
)
check_spec_links(
  "prose verification label",
  spec.sub("[test_four](../../tests/test_example.py)", "[test the flow](../../tests/test_example.py)"),
  tests + "\n\ndef test_flow():\n    pass\n",
  "tests/test_example.py link 'test the flow' names no test"
)
check_spec_links(
  "test name inside a string literal",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_ghost](../../tests/test_example.py)" },
  tests + "\n\ndoc = \"\"\"\ndef test_ghost():\n    pass\n\"\"\"\n",
  "tests/test_example.py has no test test_ghost"
)
check_spec_links(
  "test name inside a non-Test class",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_ghost](../../tests/test_example.py)" },
  tests + "\n\nclass Helper:\n    def test_ghost(self):\n        pass\n",
  "tests/test_example.py has no test test_ghost"
)
check_spec_links(
  "nested test function",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_ghost](../../tests/test_example.py)" },
  tests + "\n\ndef test_real():\n    def test_ghost():\n        pass\n",
  "tests/test_example.py has no test test_ghost"
)
check_spec_links(
  "empty requirement table",
  "| ID | Behavior | Verification |\n| --- | --- | --- |\n",
  tests,
  "requirement table has no rows"
)
check_spec_links(
  "angle-bracket link destination",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_four](<../../tests/test_example.py>)" },
  tests
)
check_spec_links(
  "escaped bracket before link",
  spec + "\nUse \\[ to start, see [broken](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "indented code block",
  spec + "\n    [broken](../../tests/test_missing.py)\n",
  tests
)
check_spec_links(
  "indented list continuation",
  spec + "\n- Item\n    [broken](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "link with title",
  spec.sub("[test_four](../../tests/test_example.py)") { '[test_four](../../tests/test_example.py "title")' },
  tests
)
check_spec_links(
  "link label with code brackets",
  spec.sub("[test_four](../../tests/test_example.py)") { "[see `a[0]` test_four](../../tests/test_example.py)" },
  tests
)
check_spec_links(
  "image-wrapped link",
  spec + "\n[![alt](../../tests/fixtures/example/Dockerfile)](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "matrix bracket notation",
  spec + "\nUse matrix[i][j] in prose.\n",
  tests
)
check_spec_links(
  "reference link resolved",
  spec + "\n[ref]: ../../tests/test_missing.py\n\nUse [ref].\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "prose link naming a test-like helper",
  spec + "\nSee [test_fixtures helpers](../../tests/test_example.py).\n",
  tests
)
check_spec_links(
  "nested link inside label",
  spec + "\n[![alt](../../tests/test_missing_inner.py)](../../tests/test_missing_outer.py)\n",
  tests,
  [
    "missing test file tests/test_missing_outer.py",
    "missing test file tests/test_missing_inner.py"
  ]
)
check_spec_links(
  "list item second paragraph",
  spec + "\n- Item\n\n    [broken](../../tests/test_missing.py)\n",
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "empty table before valid table",
  "| ID | Behavior | Verification |\n| --- | --- | --- |\n\n" + spec,
  tests,
  "requirement table has no rows"
)
check_spec_links(
  "unittest subclass test",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_case](../../tests/test_example.py)" },
  tests + "\n\nimport unittest\n\nclass Helper(unittest.TestCase):\n    def test_case(self):\n        pass\n"
)
check_spec_links(
  "imported test function",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_imported](../../tests/test_example.py)" },
  tests + "\n\nfrom os.path import isfile as test_imported\n"
)
check_spec_links(
  "aliased test function",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_alias](../../tests/test_example.py)" },
  tests + "\n\ntest_alias = test_four\n"
)
check_spec_links(
  "inherited test method",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_inherited](../../tests/test_example.py)" },
  tests + "\n\nclass Base:\n    def test_inherited(self):\n        pass\n\nclass TestChild(Base):\n    pass\n"
)
check_spec_links(
  "conditional test function",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_conditional](../../tests/test_example.py)" },
  tests + "\n\nif True:\n    def test_conditional():\n        pass\n"
)
check_spec_links(
  "match case test function",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_match_case](../../tests/test_example.py)" },
  tests + "\n\nmatch 1:\n    case 1:\n        def test_match_case():\n            pass\n"
)
check_spec_links(
  "non-ASCII test name",
  spec.sub("[test_four](../../tests/test_example.py)") { "[test_café](../../tests/test_example.py)" },
  tests + "\n\ndef test_café():\n    pass\n"
)
check_spec_links(
  "test names without underscores",
  spec.sub("[test_four](../../tests/test_example.py)") do
    "[test1, testVersion, testfoo and test](../../tests/test_example.py)"
  end,
  tests + "\n\ndef test1():\n    pass\n\n\ndef testVersion():\n    pass\n" \
          "\n\ndef testfoo():\n    pass\n\n\ndef test():\n    pass\n"
)
check_spec_links(
  "unmatched backticks across table rows",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |"
  ) do
    "| EX-2 | Uses `a | [test_four](../../tests/test_example.py) |\n" \
      "| EX-3 | Uses b` | [test_five](../../tests/test_example.py) |"
  end,
  tests + "\n# EX-3\ndef test_five():\n    pass\n"
)
check_spec_links(
  "prose link immediately before requirement table",
  "See [broken](../../tests/test_missing.py)\n" + spec,
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "preceding code span equal to table header",
  "Use `| ID | Behavior | Verification |`\n" + spec,
  tests
)
check_spec_links(
  "crossing backtick before requirement table",
  "Notes: a `typo line\n" + spec.sub(
    "| EX-1 | Works. | [test_one, test_two, test_three and test_async](../../tests/test_example.py#checks) |",
    "| EX-1 | Uses `foo` and works. | [test_one](../../tests/test_example.py) |"
  ),
  tests
)
check_spec_links(
  "stray backtick before requirement table",
  "See `note\n" + spec.sub(
    "| EX-1 | Works. | [test_one, test_two, test_three and test_async](../../tests/test_example.py#checks) |",
    "| EX-1 | Uses ` here. | [test_one](../../tests/test_example.py) |"
  ),
  tests
)
check_spec_links(
  "requirement table after multiline code span",
  "Use `example\nend`\n" + spec,
  tests
)
check_spec_links(
  "pipe-heavy closing prose for multiline code span",
  spec + "\nUse `example\n| ID | Behavior | Verification |\n| --- | --- | --- |\n" \
         "| OLD-1 | Old | None |\nend` in prose with a | b | c\n",
  tests,
  [
    "requirement OLD-1 has no test link in verification",
    "requirement end` in prose with a has no test link in verification"
  ]
)
check_spec_links(
  "multiline code span ending on table row line",
  "Notes: `example\n| ID | Behavior | Verification |\n| --- | --- | --- |\n" \
  "| OLD-1 | Old | [test_one](../../tests/test_example.py) |` done.\n",
  tests,
  "requirement row has 4 cells; expected 3"
)
blockquoted_table = <<~MD
  > | ID | Behavior | Verification |
  > | --- | --- | --- |
  > | EX-1 | Works | [test_one](../../tests/test_example.py) |
MD
check_spec_links(
  "blockquoted requirement table",
  blockquoted_table,
  tests
)

Dir.mktmpdir do |root|
  nested = File.join(root, "docs/spec/nested/example.md")
  FileUtils.mkdir_p(File.dirname(nested))
  File.write(nested, spec.gsub("../../tests/", "../../../tests/"))
  nested_test = File.join(root, "tests/test_example.py")
  FileUtils.mkdir_p(File.dirname(nested_test))
  File.write(nested_test, tests)
  nested_fixture = File.join(root, "tests/fixtures/example/Dockerfile")
  FileUtils.mkdir_p(File.dirname(nested_fixture))
  File.write(nested_fixture, "FROM scratch\n")
  nested_errors = SpecLinks.validate(root)
  abort "Rejected nested spec docs: #{nested_errors.join("; ")}" unless nested_errors.empty?

  File.write(nested, spec.gsub("../../tests/", "../../../tests/")
                         .sub("../../../tests/test_example.py#checks", "../../../tests/test_missing.py"))
  nested_errors = SpecLinks.validate(root)
  abort "Accepted broken nested spec link" unless nested_errors.any? { |error| error.include?("missing test file tests/test_missing.py") }

  paren_test = File.join(root, "tests/test_(x).py")
  File.write(paren_test, "# EX-1\ndef test_paren() -> None:\n    pass\n")
  File.write(nested, spec.gsub("../../tests/", "../../../tests/")
                         .sub("../../../tests/test_example.py#checks", "../../../tests/test_(x).py")
                         .sub("test_one, test_two, test_three and test_async", "test_paren"))
  paren_errors = SpecLinks.validate(root)
  abort "Rejected parenthesized test path: #{paren_errors.join("; ")}" unless paren_errors.empty?

  helper = File.join(root, "tests/helper.py")
  File.write(helper, "# EX-1\ndef test_helper() -> None:\n    pass\n")
  File.write(
    nested,
    spec.gsub("../../tests/", "../../../tests/")
        .sub("../../../tests/test_example.py#checks", "../../../tests/helper.py")
        .sub("test_one, test_two, test_three and test_async", "test_helper")
  )
  helper_errors = SpecLinks.validate(root)
  abort "Accepted uncollected helper test: #{helper_errors.join("; ")}" unless helper_errors.any? { |error| error.include?("is not a pytest test file under tests/") }
end
check_spec_links(
  "renamed test",
  spec,
  tests.sub("def test_two", "def test_renamed"),
  "tests/test_example.py has no test test_two"
)
check_spec_links(
  "missing test file",
  spec.sub("../../tests/test_example.py#checks", "../../tests/test_missing.py"),
  tests,
  "missing test file tests/test_missing.py"
)
check_spec_links(
  "missing test name",
  spec,
  tests.sub("def test_three", "def test_other"),
  "tests/test_example.py has no test test_three"
)
check_spec_links(
  "requirement without a test link",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |",
    "| EX-2 | Links a fixture. | None |"
  ),
  tests,
  "requirement EX-2 has no test link in verification"
)
check_spec_links(
  "behavior link without verification link",
  spec.sub(
    "| EX-2 | Links a [fixture](../../tests/fixtures/example/Dockerfile). | [test_four](../../tests/test_example.py) |",
    "| EX-2 | See [helper](../../tests/test_example.py). | None |"
  ),
  tests,
  "requirement EX-2 has no test link in verification"
)
check_spec_links(
  "requirement missing from linked test",
  spec,
  tests.sub("# EX-2\n", ""),
  "requirement EX-2 is not mentioned in tests/test_example.py"
)

Dir.mktmpdir do |root|
  ignored = <<~MD

    Inline `[fake](../../tests/test_missing.py)` and <!-- [hidden](../../tests/test_missing.py) -->.
    Escaped \\[fake](../../tests/test_missing.py).
    ```markdown
    [fenced](../../tests/test_missing.py)
    ```
    ````markdown
    ```python
    [nested](../../tests/test_missing.py)
    ```
    ````
    > ```markdown
    > [quoted](../../tests/test_missing.py)
    > ```
    ```
    > ```
    [in-fence](../../tests/test_missing.py)
    ```
    > ```markdown
    > [quoted](../../tests/test_missing.py)
    ```
    [after-quote-fence](../../tests/test_missing.py)
    ```
  MD
  write_spec_tree(root, spec + ignored, tests)
  errors = SpecLinks.validate(root)
  abort "Accepted markdown examples: #{errors.join("; ")}" unless errors.empty?
end

check_spec_links(
  "inline HTML separates test names in a verification link",
  spec.sub(
    "[test_one, test_two, test_three and test_async](../../tests/test_example.py#checks)"
  ) { "[test_one<br>test_two](../../tests/test_example.py)" },
  tests
)
check_spec_links(
  "requirement table directly after a paragraph line",
  "Notes:\n" + spec,
  tests
)

Dir.mktmpdir do |root|
  prose = "\nSee [first](../../tests/test_missing.py) and\n" \
          "[second](../../tests/test_missing.py).\n"
  document = spec + prose
  write_spec_tree(root, document, tests)
  errors = SpecLinks.validate(root)
  first_line = document.lines.index { |line| line.include?("[first]") } + 1
  second_line = document.lines.index { |line| line.include?("[second]") } + 1
  expected = [
    "docs/spec/example.md:#{first_line}: missing test file tests/test_missing.py",
    "docs/spec/example.md:#{second_line}: missing test file tests/test_missing.py"
  ]
  abort "Wrong repeated-link errors: #{errors.inspect}" unless errors.length == 2
  expected.each_with_index do |message, index|
    abort "Wrong repeated-link errors: #{errors.inspect}" unless errors[index].include?(message)
  end
end

Dir.mktmpdir do |root|
  prose = "\nLiteral `](../../tests/test_missing.py)` in prose.\n" \
          "See [test_missing](../../tests/test_missing.py).\n"
  document = spec + prose
  write_spec_tree(root, document, tests)
  errors = SpecLinks.validate(root)
  link_line = document.lines.index { |line| line.include?("[test_missing]") } + 1
  expected = "docs/spec/example.md:#{link_line}: missing test file tests/test_missing.py"
  unless errors.length == 1 && errors[0].include?(expected)
    abort "Wrong link line attribution: #{errors.inspect}"
  end
end

Dir.mktmpdir do |root|
  prose = "\nSee [first](../../tests/test_missing.py) and\n" \
          "[**second**](../../tests/test_missing.py).\n"
  document = spec + prose
  write_spec_tree(root, document, tests)
  errors = SpecLinks.validate(root)
  first_line = document.lines.index { |line| line.include?("[first]") } + 1
  second_line = document.lines.index { |line| line.include?("[**second**]") } + 1
  expected = [
    "docs/spec/example.md:#{first_line}: missing test file tests/test_missing.py",
    "docs/spec/example.md:#{second_line}: missing test file tests/test_missing.py"
  ]
  abort "Wrong formatted-link errors: #{errors.inspect}" unless errors.length == 2
  expected.each_with_index do |message, index|
    abort "Wrong formatted-link errors: #{errors.inspect}" unless errors[index].include?(message)
  end
end

Dir.mktmpdir do |root|
  prose = "\nSee `[test_missing]` in prose.\n" \
          "Use [test_missing][ref].\n\n" \
          "[ref]: ../../tests/test_missing.py\n"
  document = spec + prose
  write_spec_tree(root, document, tests)
  errors = SpecLinks.validate(root)
  link_line = document.lines.index { |line| line.include?("Use [test_missing][ref]") } + 1
  expected = "docs/spec/example.md:#{link_line}: missing test file tests/test_missing.py"
  unless errors.length == 1 && errors[0].include?(expected)
    abort "Wrong reference-link line attribution: #{errors.inspect}"
  end
end

Dir.mktmpdir do |root|
  prose = "\nUse `unclosed\n\nSee [x](../../tests/test_missing.py) and\n" \
          "[test_missing](../../tests/test_missing.py)\nand `bar`\n"
  document = spec + prose
  write_spec_tree(root, document, tests)
  errors = SpecLinks.validate(root)
  first_line = document.lines.index { |line| line.include?("See [x]") } + 1
  second_line = document.lines.index { |line| line.include?("[test_missing]") && !line.include?("See [x]") } + 1
  expected = [
    "docs/spec/example.md:#{first_line}: missing test file tests/test_missing.py",
    "docs/spec/example.md:#{second_line}: missing test file tests/test_missing.py"
  ]
  abort "Wrong block-scoped attribution: #{errors.inspect}" unless errors.length == 2
  expected.each_with_index do |message, index|
    abort "Wrong block-scoped attribution: #{errors.inspect}" unless errors[index].include?(message)
  end
end

Dir.mktmpdir("repo[1]") do |root|
  write_spec_tree(root, spec, tests)
  errors = SpecLinks.validate(root)
  abort "Rejected glob-metachar root: #{errors.inspect}" unless errors.empty?
end

Dir.mktmpdir do |root|
  prose = "\nText <!-- [a](../../tests/test_missing.py) -->\n" \
          "[a](../../tests/test_missing.py)\n"
  document = spec + prose
  write_spec_tree(root, document, tests)
  errors = SpecLinks.validate(root)
  link_line = document.lines.index { |line| line.strip == "[a](../../tests/test_missing.py)" } + 1
  expected = "docs/spec/example.md:#{link_line}: missing test file tests/test_missing.py"
  unless errors.length == 1 && errors[0].include?(expected)
    abort "Wrong comment-scoped line attribution: #{errors.inspect}"
  end
end

entries, error = SpecLinks.collect_definitions([File.expand_path("tests/test_ci_skip_policy.py")])
unless error.nil? &&
       entries.any? { |entry| entry.fetch("name") == "test_root_conftest_applies_policy_to_repo_probes" }
  abort "Cannot collect repository policy tests: #{error}"
end

Dir.mktmpdir do |root|
  write_spec_tree(root, spec.sub(
    "[test_four](../../tests/test_example.py)",
    "[test_bad](../../tests/test_bad.py)"
  ), tests)
  bad_test = File.join(root, "tests/test_bad.py")
  File.write(bad_test, "# EX-2\ndef broken(:\n    pass\n")
  errors = SpecLinks.validate(root)
  expected = "docs/spec/example.md:4: cannot collect tests in tests/test_bad.py"
  unless errors.length == 1 && errors[0].include?(expected) &&
         errors[0].include?("SyntaxError")
    abort "Wrong broken-test diagnostic: #{errors.inspect}"
  end
end

Dir.mktmpdir do |root|
  document = File.join(root, "docs/spec/example.md")
  FileUtils.mkdir_p(File.dirname(document))
  unicode_test = File.join(root, "tests/test_café.py")
  FileUtils.mkdir_p(File.dirname(unicode_test))
  File.write(unicode_test, "# EX-1\ndef test_café():\n    pass\n")
  File.write(document, <<~MD)
    | ID | Behavior | Verification |
    | --- | --- | --- |
    | EX-1 | Works. | [test_café](../../tests/test_café.py) |
  MD
  errors = SpecLinks.validate(root)
  abort "Rejected non-ASCII test path: #{errors.join("; ")}" unless errors.empty?

  File.delete(unicode_test)
  space_test = File.join(root, "tests/test_space name.py")
  File.write(space_test, "# EX-1\ndef test_space():\n    pass\n")
  File.write(document, <<~MD)
    | ID | Behavior | Verification |
    | --- | --- | --- |
    | EX-1 | Works. | [test_space](<../../tests/test_space name.py>) |
  MD
  errors = SpecLinks.validate(root)
  abort "Rejected test path with a space: #{errors.join("; ")}" unless errors.empty?
end

Dir.mktmpdir do |root|
  FileUtils.mkdir_p(File.join(root, ".github/ISSUE_TEMPLATE"))
  %w[bug.yml change.yml].each do |name|
    FileUtils.cp(
      File.join(".github/ISSUE_TEMPLATE", name),
      File.join(root, ".github/ISSUE_TEMPLATE", name)
    )
  end
  FileUtils.mkdir_p(File.join(root, "docs"))
  File.write(File.join(root, "docs/café.md"), "# Café\n")
  File.write(File.join(root, "docs/with space.md"), "# Space\n")
  File.write(
    File.join(root, "docs/valid.md"),
    "[café](caf%C3%A9.md) and [space](<with space.md>)\n"
  )
  File.write(
    File.join(root, "docs/table.md"),
    "| [missing](missing.md) | B | V |\n| --- | --- | --- |\n| X | Y | Z |\n"
  )
  abort "Cannot initialize test repository" unless system("git", "init", "-q", chdir: root)
  abort "Cannot track test files" unless system("git", "add", ".", chdir: root)

  script = File.expand_path("check.rb", __dir__)
  output, status = Open3.capture2e(RbConfig.ruby, script, chdir: root)
  unless !status.success? &&
         output.include?("docs/table.md:1: missing tracked link target missing.md")
    abort "Check script did not find table header link: #{output}"
  end

  File.write(
    File.join(root, "docs/table.md"),
    "| [present](valid.md) | B | V |\n| --- | --- | --- |\n| X | Y | Z |\n"
  )
  abort "Cannot track updated files" unless system("git", "add", ".", chdir: root)
  output, status = Open3.capture2e(RbConfig.ruby, script, chdir: root)
  abort "Check script rejected valid links: #{output}" unless status.success?
end
