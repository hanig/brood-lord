"""No test may create a symlink that points at, or lives at, a real host root.

A test that links a fixture to "/" or to the operator's home turns any later
mutation check of a no-follow deletion guard into deletion of real host
files (2026-12-08). Every test symlink must target a sentinel inside the
test's own temporary directory.

This scans every tests/test_*.py with ``ast``: each ``os.symlink(src, dst)``
and ``<expr>.symlink_to(target)`` call is refused when its target or its link
location is, or is built from, a host root, a system directory or the home
directory. A bare name is followed to the values assigned to it in the
enclosing function and at module level, so one level of indirection cannot
hide a literal.
"""
import ast
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# A string literal naming one of these, or any path below it, is a real host
# location, never a test sentinel.
BANNED_PREFIXES = ("/Applications", "/System", "/Library", "/Users", "/etc",
                   "/usr", "/opt", "/home", "/root", "/Volumes")
# Host directories a test may link a single read-only executable from (a
# fake PATH entry such as /bin/sh) but never link to as a whole.
BANNED_EXACT = ("/", "/bin", "/sbin", "/var", "/private", "/tmp",
                "/private/tmp", "/private/var")
# os.environ / os.getenv keys naming the operator's home.
BANNED_ENV = ("HOME", "USERPROFILE")


def _dangerous_literal(text):
    stripped = text.rstrip("/") or "/"
    if stripped in BANNED_EXACT or text.startswith("~") or \
            text.startswith("//"):
        return True
    for prefix in BANNED_PREFIXES:
        if stripped == prefix or text.startswith(prefix + "/"):
            return True
    return False


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


# Expressions whose value is the home directory or the filesystem root.
BANNED_DOTTED = ("Path.home", "pathlib.Path.home", "os.sep", "os.path.sep",
                 "os.altsep", "os.path.expanduser", "posixpath.expanduser")


def _danger(node):
    """A reason the expression reaches a host root, or None."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            if _dangerous_literal(sub.value):
                return "host path literal %r" % sub.value
            if sub.value in BANNED_ENV:
                return "environment %s" % sub.value
        if isinstance(sub, ast.Attribute):
            if _dotted(sub) in BANNED_DOTTED:
                return _dotted(sub)
            if sub.attr in ("anchor", "expanduser") or (
                    sub.attr == "home" and _dotted(sub.value) in (
                        "Path", "pathlib.Path", "PosixPath")):
                return "attribute .%s" % sub.attr
    return None


def _names(target):
    """Plain names bound by an assignment target (never self.x)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _names(elt)]
    if isinstance(target, ast.Starred):
        return _names(target.value)
    return []


def _assignments(scope):
    """{name: [value nodes]} for plain assignments directly in scope."""
    out = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _names(target):
                    out.setdefault(name, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            if isinstance(node.target, ast.Name) and node.value is not None:
                out.setdefault(node.target.id, []).append(node.value)
    return out


def _resolved_danger(node, scopes, seen):
    reason = _danger(node)
    if reason:
        return reason
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Name) or sub.id in seen:
            continue
        for scope in scopes:
            for value in scope.get(sub.id, ()):
                reason = _resolved_danger(value, scopes, seen | {sub.id})
                if reason:
                    return "%s via %s" % (reason, sub.id)
    return None


def _symlink_operands(call):
    """[(role, node)] for the link target and link location, or []."""
    func = call.func
    if not isinstance(func, ast.Attribute):
        if isinstance(func, ast.Name) and func.id == "symlink":
            func_attr = "os.symlink"
        else:
            return []
    else:
        func_attr = func.attr
    args = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    if func_attr in ("symlink", "os.symlink"):
        src = call.args[0] if call.args else args.get("src")
        dst = call.args[1] if len(call.args) > 1 else args.get("dst")
        return [(role, n) for role, n in (("target", src), ("link", dst))
                if n is not None]
    if func_attr == "symlink_to":
        target = call.args[0] if call.args else args.get("target")
        return [(role, n) for role, n in (("target", target),
                                          ("link", func.value))
                if n is not None]
    return []


def dangerous_symlinks(source, filename="<snippet>"):
    """[(filename, line, role, reason)] for every unsafe symlink call."""
    tree = ast.parse(source, filename)
    module_scope = _assignments(ast.Module(body=[
        n for n in tree.body if not isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))],
        type_ignores=[]))
    findings = []

    def visit(node, scopes):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.Lambda)):
            scopes = [_assignments(node)] + scopes
        if isinstance(node, ast.Call):
            for role, operand in _symlink_operands(node):
                reason = _resolved_danger(operand, scopes, frozenset())
                if reason:
                    findings.append((filename, node.lineno, role, reason))
        for child in ast.iter_child_nodes(node):
            visit(child, scopes)

    visit(tree, [module_scope])
    return findings


class TestEveryTestSymlinkStaysInATemporaryDirectory(unittest.TestCase):
    def test_no_test_file_links_to_a_host_root(self):
        files = sorted(TESTS.glob("test_*.py"))
        self.assertGreater(len(files), 50)
        findings = []
        for path in files:
            findings.extend(dangerous_symlinks(
                path.read_text(encoding="utf-8"), path.name))
        self.assertEqual(findings, [], "\n".join(
            "%s:%d %s %s" % f for f in findings))

    def test_the_scan_sees_real_symlink_calls(self):
        # Guard against a scan that silently matches nothing.
        calls = 0
        for path in sorted(TESTS.glob("test_*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and _symlink_operands(node):
                    calls += 1
        self.assertGreater(calls, 100)


class TestCheckerRejectsHostRoots(unittest.TestCase):
    REJECTED = (
        'os.symlink("/", dst)',
        'os.symlink("/Applications", dst)',
        'os.symlink("/Applications/Foo.app", dst)',
        'os.symlink("/Users", dst)',
        'os.symlink("/System", dst)',
        'os.symlink("/Library", dst)',
        'os.symlink("/etc", dst)',
        'os.symlink("/usr", dst)',
        'os.symlink("/opt", dst)',
        'os.symlink("/home", dst)',
        'os.symlink("~", dst)',
        'os.symlink("~/work", dst)',
        'os.symlink(src="/", dst=dst)',
        'p.symlink_to(Path("/"))',
        'p.symlink_to(target=Path("/Users"))',
        'p.symlink_to(Path.home())',
        'p.symlink_to(Path("~").expanduser())',
        'os.symlink(str(Path.home()), dst)',
        'os.symlink(os.path.expanduser("~"), dst)',
        'os.symlink(os.environ["HOME"], dst)',
        'os.symlink(os.environ.get("HOME"), dst)',
        'os.symlink(os.getenv("HOME"), dst)',
        'os.symlink(os.sep, dst)',
        'os.symlink(Path(tmp).anchor, dst)',
        'os.symlink(str(self.outside), "/usr/local/bin/x")',
        'Path("/opt/link").symlink_to(self.outside)',
        'def f():\n    target = Path("/")\n    os.symlink(target, dst)',
        'def f():\n    t = Path.home()\n    u = t\n    p.symlink_to(u)',
        'ROOT = "/"\ndef f():\n    os.symlink(ROOT, dst)',
    )
    ACCEPTED = (
        'os.symlink(str(self.outside), dst)',
        'os.symlink(str(self.outside / "precious.txt"), str(d / "f"))',
        'p.symlink_to(self.tmp / "missing", target_is_directory=True)',
        'p.symlink_to(sys.executable)',
        'os.symlink("../outside", str(repo / "link.py"))',
        'os.symlink("target", self.root / "link")',
        'def f():\n    target = self.tmp / "t"\n    os.symlink(target, dst)',
        'os.readlink("/")',
        'path.is_symlink()',
    )

    def test_rejects_every_host_root_form(self):
        for snippet in self.REJECTED:
            with self.subTest(snippet=snippet):
                self.assertTrue(dangerous_symlinks(snippet), snippet)

    def test_accepts_temporary_sentinels(self):
        for snippet in self.ACCEPTED:
            with self.subTest(snippet=snippet):
                self.assertEqual(dangerous_symlinks(snippet), [], snippet)

    def test_reports_role_and_line(self):
        found = dangerous_symlinks('x = 1\nos.symlink("/", dst)\n')
        self.assertEqual([(line, role) for _f, line, role, _r in found],
                         [(2, "target")])


if __name__ == "__main__":
    unittest.main()
