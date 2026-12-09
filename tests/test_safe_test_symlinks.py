"""No test may create a symlink that points at, or lives at, a real host root.

Linking a fixture to "/" or home turns a later mutation check of a no-follow
deletion guard into deletion of real host files (2026-12-08). An ``ast`` scan
of tests/test_*.py refuses each ``os.symlink(src, dst)`` and
``<expr>.symlink_to(target)`` whose target or location is, or is built from,
a host root, system directory or home. A bare name is followed to its value
at the call (branches and loops keep every value), else to every value its
enclosing scopes assign. An f-string is judged by its leading literal and
formatted expressions.
"""
import ast
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# A literal naming one of these, or a path below it, is a real host location.
BANNED_PREFIXES = ("/Applications", "/System", "/Library", "/Users", "/etc",
                   "/usr", "/opt", "/home", "/root", "/Volumes", "/lib",
                   "/dev", "/proc", "/sys", "/boot", "/var/log")
# A test may link to one executable below these (/bin/sh), never create one.
LINK_BANNED_PREFIXES = ("/bin", "/sbin", "/var", "/tmp", "/private")
# Never linked to as a whole, nor created as a link.
BANNED_EXACT = ("/", "/bin", "/sbin", "/var", "/private", "/tmp",
                "/private/tmp", "/private/var")
# os.environ / os.getenv keys naming the operator's home.
BANNED_ENV = ("HOME", "USERPROFILE")
ROLES = ("target", "link")


def _dangerous_literal(text, role="target"):
    stripped = text.rstrip("/") or "/"
    if stripped in BANNED_EXACT or text.startswith("~") or \
            text.startswith("//"):
        return True
    prefixes = BANNED_PREFIXES + (
        LINK_BANNED_PREFIXES if role == "link" else ())
    for prefix in prefixes:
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


def _walk(node):
    """ast.walk; an f-string yields only its leading literal and fields."""
    stack = [node]
    while stack:
        sub = stack.pop()
        yield sub
        if isinstance(sub, ast.JoinedStr):
            for index, part in enumerate(sub.values):
                if isinstance(part, ast.FormattedValue):
                    stack.append(part.value)
                elif index == 0:
                    stack.append(part)
            continue
        stack.extend(ast.iter_child_nodes(sub))


def _const_str(node):
    """A str constant, folding constant '+' ('/us' + 'r'), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _const_str(node.left), _const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


ENV_READERS = ("os.environ.get", "environ.get", "os.getenv", "getenv")


def _danger(node, role="target"):
    """A reason the expression itself reaches a host root, or None."""
    for sub in _walk(node):
        text = _const_str(sub)
        if text is not None and _dangerous_literal(text, role):
            return "host path literal %r" % text
        key = None
        if isinstance(sub, ast.Subscript) and _dotted(sub.value) in (
                "os.environ", "environ"):
            key = _const_str(sub.slice)
        elif isinstance(sub, ast.Call) and sub.args and \
                _dotted(sub.func) in ENV_READERS:
            key = _const_str(sub.args[0])
        if key in BANNED_ENV:
            return "environment %s" % key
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
    """{name: [value nodes]} for every plain assignment in scope."""
    out = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _names(target):
                    out.setdefault(name, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            if isinstance(node.target, ast.Name) and node.value is not None:
                out.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            for name in _names(node.target):
                out.setdefault(name, []).append(node.iter)
        elif isinstance(node, ast.withitem) and node.optional_vars:
            for name in _names(node.optional_vars):
                out.setdefault(name, []).append(node.context_expr)
    return out


def _resolved_danger(node, role, env, scopes, seen=frozenset()):
    """Why node reaches a host root as `role`, or None. env maps local
    names to {role: reason}; other names resolve through scopes."""
    reason = _danger(node, role)
    if reason:
        return reason
    for sub in _walk(node):
        if not isinstance(sub, ast.Name) or sub.id in seen:
            continue
        if env is not None and sub.id in env:
            reason = env[sub.id][role]
            if reason:
                return "%s via %s" % (reason, sub.id)
            continue
        for scope in scopes:
            for value in scope.get(sub.id, ()):
                reason = _resolved_danger(value, role, None, scopes,
                                          seen | {sub.id})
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


def _merge(*envs):
    """Bindings after alternative paths: any dangerous value wins."""
    out = {}
    for env in envs:
        for name, reasons in env.items():
            have = out.get(name, {role: None for role in ROLES})
            out[name] = {role: have[role] or reasons[role] for role in ROLES}
    return out


class _Scan(object):
    """Walks statements in order, carrying each scope's local bindings."""

    def __init__(self, filename):
        self.filename = filename
        self.findings = []

    def reasons(self, node, env, scopes):
        return {role: _resolved_danger(node, role, env, scopes)
                for role in ROLES}

    def bind(self, target, value, env, scopes):
        reasons = self.reasons(value, env, scopes)
        for name in _names(target):
            env[name] = reasons

    def expr(self, node, env, scopes):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                for role, operand in _symlink_operands(sub):
                    reason = _resolved_danger(operand, role, env, scopes)
                    if reason:
                        self.findings.append(
                            (self.filename, sub.lineno, role, reason))
        for sub in ast.walk(node):
            if isinstance(sub, ast.NamedExpr):
                self.bind(sub.target, sub.value, env, scopes)

    def block(self, stmts, env, scopes, inner):
        for stmt in stmts:
            self.stmt(stmt, env, scopes, inner)

    def branches(self, bodies, env, scopes, inner, keep_entry):
        """Run each body from a copy of env, then merge them into env."""
        outs = []
        for body in bodies:
            branch = dict(env)
            self.block(body, branch, scopes, inner)
            outs.append(branch)
        merged = _merge(*(([dict(env)] if keep_entry else []) + outs))
        env.clear()
        env.update(merged)

    def stmt(self, stmt, env, scopes, inner):
        """inner: the fallback scopes a function defined here would see."""
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in stmt.decorator_list + stmt.args.defaults + [
                    d for d in stmt.args.kw_defaults if d is not None]:
                self.expr(node, env, scopes)
            own = [_assignments(stmt)] + inner
            self.block(stmt.body, {}, inner, own)
        elif isinstance(stmt, ast.ClassDef):
            for node in stmt.decorator_list + stmt.bases + [
                    kw.value for kw in stmt.keywords]:
                self.expr(node, env, scopes)
            self.block(stmt.body, {}, scopes, inner)
        elif isinstance(stmt, ast.Assign):
            self.expr(stmt.value, env, scopes)
            for target in stmt.targets:
                self.expr(target, env, scopes)
                self.bind(target, stmt.value, env, scopes)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self.expr(stmt.value, env, scopes)
                self.bind(stmt.target, stmt.value, env, scopes)
        elif isinstance(stmt, ast.AugAssign):
            self.expr(stmt.value, env, scopes)
            if isinstance(stmt.target, ast.Name):
                combined = ast.BinOp(left=ast.Name(id=stmt.target.id,
                                                   ctx=ast.Load()),
                                     op=stmt.op, right=stmt.value)
                self.bind(stmt.target, combined, env, scopes)
        elif isinstance(stmt, ast.If):
            self.expr(stmt.test, env, scopes)
            self.branches([stmt.body, stmt.orelse], env, scopes, inner,
                          keep_entry=False)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            self.expr(stmt.iter, env, scopes)
            self.bind(stmt.target, stmt.iter, env, scopes)
            self.branches([stmt.body, stmt.orelse], env, scopes, inner,
                          keep_entry=True)
        elif isinstance(stmt, ast.While):
            self.expr(stmt.test, env, scopes)
            self.branches([stmt.body, stmt.orelse], env, scopes, inner,
                          keep_entry=True)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self.expr(item.context_expr, env, scopes)
                if item.optional_vars is not None:
                    self.bind(item.optional_vars, item.context_expr, env,
                              scopes)
            self.block(stmt.body, env, scopes, inner)
        elif isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
            body = dict(env)
            self.block(stmt.body, body, scopes, inner)
            self.block(stmt.orelse, body, scopes, inner)
            outs = [body]
            for handler in stmt.handlers:
                branch = _merge(env, body)
                self.block(handler.body, branch, scopes, inner)
                outs.append(branch)
            env.clear()
            env.update(_merge(*outs))
            self.block(stmt.finalbody, env, scopes, inner)
        else:
            # Simple statements and match: children in order.
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    self.stmt(child, env, scopes, inner)
                elif isinstance(child, ast.AST):
                    self.expr(child, env, scopes)


def dangerous_symlinks(source, filename="<snippet>"):
    """[(filename, line, role, reason)] for every unsafe symlink call."""
    tree = ast.parse(source, filename)
    module_scope = _assignments(ast.Module(body=[
        n for n in tree.body if not isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))],
        type_ignores=[]))
    scan = _Scan(filename)
    scan.block(tree.body, {}, [module_scope], [module_scope])
    return scan.findings


# (file, literal): a dangling link shaped like another user's home venv,
# which the code under test classifies; nothing deletes through it. A stale
# entry fails test_every_exemption_is_still_needed.
KNOWN_DANGLING_HOST_LINKS = (
    ("test_dedicated_env_plan.py", "/home/alice/.venv"),
)


def _exempt(finding):
    filename, _line, _role, reason = finding
    return any(filename == name and reason.startswith(
        "host path literal %r" % literal)
        for name, literal in KNOWN_DANGLING_HOST_LINKS)


def _scan_tests():
    files = sorted(TESTS.glob("test_*.py"))
    findings = []
    for path in files:
        findings.extend(dangerous_symlinks(
            path.read_text(encoding="utf-8"), path.name))
    return files, findings


class TestEveryTestSymlinkStaysInATemporaryDirectory(unittest.TestCase):
    def test_no_test_file_links_to_a_host_root(self):
        files, findings = _scan_tests()
        self.assertGreater(len(files), 50)
        findings = [f for f in findings if not _exempt(f)]
        self.assertEqual(findings, [], "\n".join(
            "%s:%d %s %s" % f for f in findings))

    def test_every_exemption_is_still_needed(self):
        _files, findings = _scan_tests()
        for name, literal in KNOWN_DANGLING_HOST_LINKS:
            with self.subTest(name=name, literal=literal):
                self.assertTrue([f for f in findings
                                 if f[0] == name and _exempt(f)
                                 and literal in f[3]])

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
        'os.symlink(os.environ["HO" + "ME"], dst)',
        "os.symlink('/us' + 'r', dst)",
        'os.symlink(os.sep, dst)',
        'os.symlink(Path(tmp).anchor, dst)',
        'os.symlink(str(self.outside), "/usr/local/bin/x")',
        'Path("/opt/link").symlink_to(self.outside)',
        'def f():\n    target = Path("/")\n    os.symlink(target, dst)',
        'def f():\n    t = Path.home()\n    u = t\n    p.symlink_to(u)',
        'ROOT = "/"\ndef f():\n    os.symlink(ROOT, dst)',
        # f-strings: the leading literal and every formatted expression.
        'os.symlink(f"/Applications/{app}", dst)',
        'os.symlink(f"/etc/{f}", dst)',
        'os.symlink(f"/{name}", dst)',
        'os.symlink(f"{Path.home()}/x", dst)',
        'os.symlink(f"{os.environ[\'HOME\']}/x", dst)',
        # System trees added in round 2.
        'os.symlink("/var/log", dst)',
        'os.symlink("/var/log/system.log", dst)',
        'os.symlink("/lib", dst)',
        'os.symlink("/dev", dst)',
        'os.symlink("/proc/self", dst)',
        'os.symlink("/sys", dst)',
        'os.symlink("/boot", dst)',
        # A link is never created anywhere below a host directory.
        'os.symlink("x", "/bin/evil")',
        'os.symlink("x", "/sbin/evil")',
        'os.symlink("x", "/var/log/x")',
        'os.symlink("x", "/var/tmp/x")',
        'os.symlink("x", "/tmp/x")',
        'os.symlink("x", "/lib/foo")',
        'Path("/bin/evil").symlink_to(self.tmp / "t")',
        # Sequential tracking: the value at the call is what counts.
        'def f():\n    target = self.tmp / "t"\n    target = Path("/")\n'
        '    os.symlink(target, dst)',
        'def f():\n    t = Path.home()\n    u = t\n    t = self.tmp\n'
        '    p.symlink_to(u)',
        'def f():\n    t = self.tmp\n    if c:\n        t = Path("/")\n'
        '    os.symlink(t, dst)',
        'def f():\n    t = self.tmp\n    for x in y:\n'
        '        t = Path("/")\n    os.symlink(t, dst)',
        'def f():\n    for t in (self.tmp, "/"):\n        os.symlink(t, d)',
        'def f():\n    t = self.tmp\n    t += "/"\n    os.symlink("x", t)',
        'def f():\n    try:\n        t = Path("/")\n    except E:\n'
        '        t = self.tmp\n    os.symlink(t, dst)',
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
        "os.symlink(self.tmp / 'HOME', self.tmp / 'link')",
        'path.is_symlink()',
        # An f-string's "/" separators are not paths.
        'os.symlink(f"{self.tmp}/{name}", dst)',
        'os.symlink(f"{self.tmp}/a/b", f"{self.tmp}/link")',
        # A read-only executable target is allowed; its location is not.
        'os.symlink("/bin/sh", str(self.bin / "sh"))',
        '(self.bin / "sleep").symlink_to("/bin/sleep")',
        # A reassignment replaces the earlier value.
        "def f():\n    target = Path('/')\n"
        "    target = self.tmp / 'sentinel'\n"
        "    os.symlink(target, self.tmp / 'link')",
        'def f():\n    t = Path.home()\n    t = self.tmp\n    u = t\n'
        '    p.symlink_to(u)',
    )

    def test_rejects_every_host_root_form(self):
        for snippet in self.REJECTED:
            with self.subTest(snippet=snippet):
                self.assertTrue(dangerous_symlinks(snippet), snippet)

    def test_accepts_temporary_sentinels(self):
        for snippet in self.ACCEPTED:
            with self.subTest(snippet=snippet):
                self.assertEqual(dangerous_symlinks(snippet), [], snippet)

    def test_fstring_separator_is_not_a_finding(self):
        self.assertEqual(
            dangerous_symlinks('os.symlink(f"{self.tmp}/{name}", dst)'), [])
        self.assertTrue(
            dangerous_symlinks('os.symlink(f"/Applications/{app}", dst)'))

    def test_link_role_bans_more_than_target_role(self):
        self.assertEqual(dangerous_symlinks('os.symlink("/bin/sh", d)'), [])
        found = dangerous_symlinks('os.symlink("x", "/bin/evil")')
        self.assertEqual([role for _f, _l, role, _r in found], ["link"])
        found = dangerous_symlinks('os.symlink("/var/log", d)')
        self.assertEqual([role for _f, _l, role, _r in found], ["target"])
        found = dangerous_symlinks('os.symlink("x", "/lib/foo")')
        self.assertEqual([role for _f, _l, role, _r in found], ["link"])

    def test_overwritten_assignment_is_not_a_finding(self):
        self.assertEqual(dangerous_symlinks(
            "def f():\n    target = Path('/')\n"
            "    target = self.tmp / 'sentinel'\n"
            "    os.symlink(target, self.tmp / 'link')\n"), [])

    def test_reports_role_and_line(self):
        found = dangerous_symlinks('x = 1\nos.symlink("/", dst)\n')
        self.assertEqual([(line, role) for _f, line, role, _r in found],
                         [(2, "target")])


if __name__ == "__main__":
    unittest.main()
