import shutil
import unittest

from agent_guard import scanners


def found(path, text):
    return [(c.start, c.text) for c in scanners.comments(path, text)]


@unittest.skipUnless(shutil.which("pygmentize"), "pygments not installed")
class CommentTest(unittest.TestCase):
    def test_python(self):
        text = '"""mod"""\nx = "# no"  # yes\ndef f():\n    """doc"""\n    return 1\n'
        self.assertEqual(found("a.py", text), [(1, '"""mod"""'), (2, "# yes"), (4, '"""doc"""')])
        self.assertEqual(found("a.py", 'x = """text"""\n'), [])
        self.assertEqual(found("a.py", 's = "' + "é" * 60 + '"\n' + "a = 1\n" * 20 + "# yes\n"), [(22, "# yes")])

    def test_pragmas_and_shebang(self):
        text = "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\nimport os  # noqa: F401\n# pragma: no cover\n"
        self.assertEqual(found("a.py", text), [])

    def test_python_statement_context(self):
        text = "async def f():\n    'docs'\n    return (\n        \"\"\"value\"\"\"\n    )\n"
        self.assertEqual(found("a.py", text), [(2, "'docs'")])

    def test_explicit_lexer_mappings(self):
        for path, comment in (("CMakeLists.txt", "# note"), ("a.mts", "// note"), ("a.cts", "// note"),
                              ("a.psd1", "# note"), ("a.svelte", "<!-- note -->")):
            self.assertEqual(found(path, comment + "\n"), [(1, comment)], path)

    def test_brace_languages(self):
        self.assertEqual(found("a.cpp", "int a; // one\n/* two\n three */ int b;\n"), [(1, "// one"), (2, "/* two\n three */")])
        self.assertEqual(found("k.cu", '__global__ void k() { const char* s = "// no"; } // yes\n'), [(1, "// yes")])
        self.assertEqual(found("a.rs", "/* a /* b */ c */ fn f() {}\n"), [(1, "/* a /* b */ c */")])
        self.assertEqual(found("a.ts", "const u = 'http://x'; // yes\n"), [(1, "// yes")])

    def test_shell_and_config(self):
        self.assertEqual(found("a.sh", 'echo "# no"\n# yes\n'), [(2, "# yes")])
        self.assertEqual(found("a.ps1", '#Requires -Version 7\n$a = "# no" <# yes #>\n'), [(2, "<# yes #>")])
        self.assertEqual(found("a.yaml", 'a: "# no"  # yes\n'), [(1, "# yes")])

    def test_strings_masked(self):
        self.assertNotIn("TODO", scanners.without_strings("a.py", 'x = f"{a} TODO"\n'))
        self.assertNotIn("TODO", scanners.without_strings("a.html", "<p>TODO list</p>\n"))
        self.assertIn("debugger", scanners.without_strings("a.js", "debugger;\n"))


class KindTest(unittest.TestCase):
    def test_kinds(self):
        self.assertTrue(scanners.scanner("CMakeLists.txt"))
        self.assertTrue(scanners.scanner("k.cuh"))
        self.assertFalse(scanners.scanner("a.md"))
        self.assertTrue(scanners.exempt("a.md"))


@unittest.skipUnless(shutil.which("lizard"), "lizard not installed")
class FunctionTest(unittest.TestCase):
    def test_python_and_cuda(self):
        py = "def f(x):\n    if x:\n        for i in x:\n            if i:\n                return 1\n    return 2\n"
        [f] = scanners.functions("a.py", py)
        self.assertEqual((f["name"], f["start"], f["end"], f["ccn"], f["nesting"]), ("f", "1", "6", "4", "3"))
        cu = "__global__ void k(int x) {\n  if (x) { return; }\n}\n"
        [k] = scanners.functions("k.cu", cu)
        self.assertEqual((k["name"], k["ccn"]), ("k", "2"))
        [c] = scanners.functions("c.py", "def caf\u00e9(x):\n    return x\n")
        self.assertEqual(c["name"], "caf\u00e9")
