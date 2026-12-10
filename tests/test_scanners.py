import unittest

from agent_guard import scanners


def found(path, text):
    return [(c.start, c.text) for c in scanners.comments(path, text)]


class PythonTest(unittest.TestCase):
    def test_hash_inside_string_is_code(self):
        self.assertEqual(found("a.py", 'x = "# no"\ny = \'#\'\n'), [])

    def test_inline_comment_and_docstrings(self):
        text = '"""mod"""\nx = 1  # yes\ndef f():\n    """doc"""\n    return 1\n'
        self.assertEqual(sorted(found("a.py", text)), [(1, '"""mod"""'), (2, "# yes"), (4, '"""doc"""')])

    def test_pragmas_and_shebang(self):
        text = "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\nimport os  # noqa: F401\nx = y  # type: ignore\n# pragma: no cover\n"
        self.assertEqual(found("a.py", text), [])

    def test_assigned_string_is_not_docstring(self):
        self.assertEqual(found("a.py", 'x = """text"""\n'), [])

    def test_fstring_is_masked_as_string(self):
        text = 'x = f"{a} TODO {b!r:>3}"  # yes\n'
        self.assertEqual(found("a.py", text), [(1, "# yes")])
        self.assertNotIn("TODO", scanners.without_strings("a.py", text))

    def test_broken_source_falls_back(self):
        self.assertEqual(found("a.py", 'def f(:\n    "# no"  # yes\n'), [(2, "# yes")])


class CFamilyTest(unittest.TestCase):
    def test_slashes_in_strings_and_chars(self):
        self.assertEqual(found("a.c", 'char *u = "http://x"; char c = \'/\';\n'), [])

    def test_line_and_block(self):
        self.assertEqual(found("a.cpp", "int a; // one\n/* two\n three */ int b;\n"), [(1, "// one"), (2, "/* two\n three */")])

    def test_cpp_raw_string(self):
        self.assertEqual(found("a.cpp", 'auto s = R"x(// no */ )x";\n'), [])

    def test_preprocessor_is_not_comment(self):
        self.assertEqual(found("a.h", "#include <a>\n#pragma once\n#define X 1\n"), [])

    def test_rust_raw_and_lifetime(self):
        self.assertEqual(found("a.rs", "fn f<'a>(s: &'a str) { let r = r#\"// no\"#; }\n/// doc\n"), [(2, "/// doc")])

    def test_go_backtick_and_directive(self):
        self.assertEqual(found("a.go", "//go:build linux\nvar s = `// no`\n"), [])

    def test_csharp_verbatim(self):
        self.assertEqual(found("a.cs", 'var p = @"C:\\x\\"" // yes";\n'), [])

    def test_java_text_block(self):
        self.assertEqual(found("A.java", 'String s = """\n  // no\n  """;\n'), [])

    def test_dart_single_quoted_strings(self):
        text = "var u = 'http://x'; var m = '''\n// no\n'''; var e = 'it\\'s // no'; // yes\n"
        self.assertEqual(found("a.dart", text), [(3, "// yes")])


class JavaScriptTest(unittest.TestCase):
    def test_template_literal_nesting(self):
        self.assertEqual(found("a.ts", "const t = `a ${ `b // no ${c}` } /* no */`;\n"), [])

    def test_regex_literal(self):
        self.assertEqual(found("a.js", "const r = /\\/\\/[/*]no/g; x = a / b / c; // yes\n"), [(1, "// yes")])

    def test_directives(self):
        self.assertEqual(found("a.ts", "// eslint-disable-next-line no-x\n// @ts-ignore\n/* eslint-disable */\n"), [])


class ShellTest(unittest.TestCase):
    def test_sh(self):
        text = '#!/bin/sh\necho "# no" ${#a} a#b \'#\' # yes\ncat <<EOF\n# no\nEOF\n'
        self.assertEqual(found("a.sh", text), [(2, "# yes")])

    def test_powershell(self):
        self.assertEqual(found("a.ps1", '#Requires -Version 7\n$a = "# no" <# yes #>\n'), [(2, "<# yes #>")])

    def test_yaml_and_toml(self):
        self.assertEqual(found("a.yml", 'a: "# no" # yes\nb: x#y\n'), [(1, "# yes")])
        self.assertEqual(found("a.toml", 'a = """\n# no\n""" # yes\n'), [(3, "# yes")])

    def test_cmake(self):
        self.assertEqual(found("CMakeLists.txt", 'set(a "# no") # yes\n#[[ two ]]\n'), [(1, "# yes"), (2, "#[[ two ]]")])


class MarkupTest(unittest.TestCase):
    def test_html_and_auto_markers(self):
        text = "<p># no // no</p><!-- yes -->\n<!-- AUTO:START:x -->\n<!-- AUTO:END:x -->\n"
        self.assertEqual(found("a.html", text), [(1, "<!-- yes -->")])

    def test_markdown_is_exempt(self):
        self.assertIsNone(scanners.scanner("a.md"))
        self.assertTrue(scanners.exempt("a.md"))


class BlockLengthTest(unittest.TestCase):
    def test_brace_function_length(self):
        body = "\n".join(["  x();"] * 5)
        text = "namespace n {\nvoid f() {\n" + body + "\n}\n}\n"
        self.assertEqual(scanners.long_blocks("a.cpp", text, 4), [(2, 7)])
        self.assertEqual(scanners.long_blocks("a.cpp", text, 10), [])

    def test_python_function_length(self):
        text = "def f():\n" + "    x = 1\n" * 5
        self.assertEqual(scanners.long_blocks("a.py", text, 3), [(1, 6)])


class ComplexityTest(unittest.TestCase):
    def test_python_branches_and_nesting(self):
        text = (
            "def f(a, b):\n"
            "    if a and b:\n"
            "        for x in a:\n"
            "            while x:\n"
            "                x -= 1\n"
            "    elif b:\n"
            "        pass\n"
            "    elif a:\n"
            "        pass\n"
            "    def g():\n"
            "        if a:\n"
            "            pass\n"
        )
        self.assertEqual(scanners.complexity("a.py", text), [("f", 1, 12, 7, 3), ("f.g", 10, 12, 2, 1)])

    def test_else_if_nests_and_filters_branch(self):
        text = "def f(a, b, xs):\n    if a:\n        pass\n    else:\n        if b:\n            pass\n"
        self.assertEqual(scanners.complexity("a.py", text), [("f", 1, 6, 3, 2)])
        text = "def f(xs):\n    return [x for x in xs if x if x > 1]\n"
        self.assertEqual(scanners.complexity("a.py", text), [("f", 1, 2, 4, 0)])

    def test_unparsed_or_unsupported(self):
        self.assertIsNone(scanners.complexity("a.py", "def f(:\n"))
        self.assertEqual(scanners.complexity("a.yaml", "a: 1\n"), [])

    def test_brace_languages(self):
        c = ("int f(int a) {\n  if (a) {\n    for (;;) {\n      if (a && b) { x; }\n    }\n  } else if (b) {\n    y;\n  }\n"
             "  return 0;\n}\nint g(void) { return 1; }\n")
        self.assertEqual(scanners.complexity("a.c", c), [("f", 1, 10, 6, 3), ("g", 11, 11, 1, 0)])
        go = "func (s *S) Run(x int) error {\n\tif x > 0 {\n\t\tfor i := 0; i < x; i++ {\n\t\t}\n\t}\n\treturn nil\n}\n"
        self.assertEqual(scanners.complexity("a.go", go), [("Run", 1, 7, 3, 2)])
        ts = ("export class A {\n  run(a: number): void {\n    if (a) { const o = { k: 1 }; }\n"
              "    switch (a) { case 1: break; case 2: break; }\n  }\n}\nconst f = (x) => {\n  return x ?? 1;\n};\n"
              "if (top) {\n  go();\n}\n")
        self.assertEqual(scanners.complexity("a.ts", ts), [("run", 2, 5, 4, 1), ("f", 7, 9, 2, 0)])

    def test_container_return_types_still_scored(self):
        c = "struct node *make(int a) {\n  if (a) { x; }\n}\nstruct S { int a; };\n"
        self.assertEqual(scanners.complexity("a.c", c), [("make", 1, 3, 2, 1)])
        rs = "fn it() -> impl Iterator<Item = u8> {\n  if a { x }\n}\nimpl A {\n  fn g() { }\n}\n"
        self.assertEqual(scanners.complexity("a.rs", rs), [("it", 1, 3, 2, 1), ("g", 5, 5, 1, 0)])

    def test_shell_languages(self):
        sh = ("f() {\n  if [ \"$a\" ]; then\n    for x in 1 2; do\n      echo $x\n    done\n  elif true; then :\n  fi\n}\n"
              "function g {\n  a && b\n}\n")
        self.assertEqual(scanners.complexity("a.sh", sh), [("f", 1, 8, 4, 2), ("g", 9, 11, 2, 0)])
        ps = "function Get-X($a) {\n  if ($a -and $b) {\n    foreach ($x in $a) { $x }\n  } elseif ($b) { 1 }\n}\n"
        self.assertEqual(scanners.complexity("a.ps1", ps), [("Get-X", 1, 5, 5, 2)])

    def test_review_gaps(self):
        sh = "f() {\n  grep --for x --case y --if-exists z\n  dd if=a of=b\n}\n"
        self.assertEqual(scanners.complexity("a.sh", sh), [("f", 1, 4, 1, 0)])
        tsx = "function A() {\n  return <Foo<string> a={1} />;\n}\nfunction g(x) {\n  if (x) { return 1; }\n}\n"
        self.assertEqual(scanners.complexity("a.tsx", tsx), [("A", 1, 3, 1, 0), ("g", 4, 6, 2, 1)])
        ts = "class A extends Mixin(Base) {\n  run(x) {\n    if (x) { return 1; }\n  }\n}\n"
        self.assertEqual(scanners.complexity("a.ts", ts), [("run", 2, 4, 2, 1)])
        rs = "impl<T: Fn()> Foo<T> {\n    fn go() {}\n}\nunsafe fn run(x: i32) {\n    if x > 0 { }\n}\n"
        self.assertEqual(scanners.complexity("a.rs", rs), [("go", 2, 2, 1, 0), ("run", 4, 6, 2, 1)])
        cpp = "bool operator==(const Foo& o) {\n  return a && b;\n}\n"
        self.assertEqual(scanners.complexity("a.cpp", cpp), [("<block>", 1, 3, 2, 0)])
        js = "export default {\n  a(x) {\n    if (x) { return 1; }\n  },\n  b() {}\n};\n"
        self.assertEqual(scanners.complexity("a.js", js), [("a", 2, 4, 2, 1), ("b", 5, 5, 1, 0)])
        vue = "export default defineComponent({\n  a(x) {\n    if (x) { return 1; }\n  },\n});\n"
        self.assertEqual(scanners.complexity("a.ts", vue), [("a", 2, 4, 2, 1)])
        comma = "A operator,(A b) {\n  return b;\n}\n"
        self.assertEqual(scanners.complexity("a.cpp", comma), [("<block>", 1, 3, 1, 0)])
        dart = "var p = r'C:\\'; // yes\nvar q = r\'\'\'C:\\\'\'\';\nint f(x) {\n  if (x) { return 1; }\n}\n"
        self.assertEqual(found("a.dart", dart), [(1, "// yes")])
        self.assertEqual(scanners.complexity("a.dart", dart), [("f", 3, 5, 2, 1)])

    def test_byte_order_mark(self):
        self.assertEqual(scanners.complexity("a.py", "\ufeffdef f():\n    pass\n"), [("f", 1, 2, 1, 0)])

    def test_too_deep_to_walk(self):
        text = "def f(a):\n    if a == 0:\n        pass\n" + "    elif a == 1:\n        pass\n" * 1000
        self.assertEqual(scanners.complexity("a.py", text)[0][:3], ("<module>", 1, 2003))


class HandoffScannerTest(unittest.TestCase):
    def test_jsx_text_and_attributes(self):
        text = "const a = <p title=\"//x\">See https://x.y, don't {/* yes */}<b>{n / 2}</b></p>; // yes\n"
        self.assertEqual(found("a.jsx", text), [(1, "/* yes */"), (1, "// yes")])
        self.assertEqual(found("a.jsx", "<Comp // comment\n a={1} />\n"), [(1, "// comment")])
        self.assertEqual(found("a.jsx", "<Comp /* a > b */ />\n"), [(1, "/* a > b */")])
        self.assertEqual(found("a.tsx", "const f = <T,>(x: T) => x; // yes\n"), [(1, "// yes")])
        self.assertEqual(found("a.tsx", "return (<ul>{xs.map(x => <li key={x}>it's</li>)}</ul>);\n"), [])

    def test_template_expression_regex(self):
        self.assertEqual(found("a.js", "const t = `${/[//]/.test(x)}`; // yes\n"), [(1, "// yes")])

    def test_python_concatenated_docstring_and_pragmas(self):
        self.assertEqual(found("a.py", 'x = 1\n"" "doc"\n'), [(2, '"" "doc"')])
        self.assertEqual(found("a.py", "# coding: utf-8\nx = 1\n# coding: no\n"), [(3, "# coding: no")])
        self.assertEqual(found("a.sh", "echo\n#Requires x\n"), [(2, "#Requires x")])
        self.assertEqual(found("a.ps1", "#Requires -Version 7\n"), [])

    def test_yaml_block_scalar_and_heredoc_line(self):
        self.assertEqual(found("a.yml", "a: | # yes\n  # no\n  x\nb: 1 # yes\n"), [(1, "# yes"), (4, "# yes")])
        self.assertEqual(found("a.yml", "a: |\r\n  # no\r\n  x\r\nb: 1 # yes\n"), [(4, "# yes")])
        self.assertEqual(found("a.yml", "- >-\n  # no\n"), [])
        self.assertEqual(found("a.sh", "cat <<EOF # yes\n# no\nEOF\n"), [(1, "# yes")])

    def test_rust_nested_comment(self):
        self.assertEqual(found("a.rs", "/* a /* b */ c */ fn f() {}\n"), [(1, "/* a /* b */ c */")])

    def test_container_keyword_in_parameters(self):
        body = "\n".join(["  x();"] * 5)
        self.assertEqual(scanners.long_blocks("a.c", "void f(struct Node *n) {\n" + body + "\n}\n", 4), [(1, 7)])
        self.assertEqual(scanners.long_blocks("a.cpp", "struct S {\n" + body + "\n};\n", 4), [])

    def test_markup_script_and_style(self):
        text = "<p>don't // no</p><script>const u = '//x'; // yes\n</script><style>a { b: c } /* yes */</style>\n"
        self.assertEqual(found("a.vue", text), [(1, "// yes"), (2, "/* yes */")])
        masked = scanners.without_strings("a.html", "<p>TODO list</p>\n<script>debugger;</script>\n")
        self.assertNotIn("TODO", masked)
        self.assertIn("debugger", masked)


if __name__ == "__main__":
    unittest.main()
