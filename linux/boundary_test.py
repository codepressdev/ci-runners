"""No file of this package loads anything from outside the package.

The package is mirrored to its own public repository, so it must build and run with nothing beside it. Every Python
file under packages/ci-runners is read (never run) and each way it can load code is checked:

- `import x` / `from x import y`: x is the standard library or a module of this package. A missing-module guard does
  not excuse an import: a module that is not here is not used here.
- `importlib.import_module("x")` and `__import__("x")` with a literal name: the same rule.
- `importlib.util.spec_from_file_location(name, path)`, `SourceFileLoader(name, path)` and `runpy.run_path(path)`:
  the path is worked out from the source (`__file__`, `Path(...)`, `.parent`, `.parents[n]`, `.with_name`, `/`,
  `os.path.join/dirname/abspath`, string literals and `+`, names assigned once, a loop over literal candidates, and a
  helper's parameter filled in from the helper's calls in the same file). A path relative to the file must stay
  inside the package and name a file that is there; an absolute install path (a copy of a package file installed
  elsewhere, such as an image payload) must name a file of the package. A path that cannot be worked out is refused.
- `sys.path.insert(...)` / `sys.path.append(...)`: the directory must resolve inside the package.

The one dynamic load is the provider plugin seam (providers.py): it imports a module named in config.json, from a
directory named there. That is listed in DYNAMIC with its reason; everything else must be provable from the source.

The image builders (IMAGE_BUILDER: firecracker_image*.py, build_image.py, image_profile.py, ec2_spot/build_ami.py)
are held to more: they load neither the serving pool's core (firecracker.py) nor its root helper (firecracker_host.py),
by any of the ways above. The Firecracker builder builds its VMs' config itself, and runs the root helper only as a
separate process (`--helper`).

Each finding names the file, line and what it loads; the planted cases below show each rule fails.
"""

import ast
import functools
import os
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent
LOADERS = {"spec_from_file_location": 1, "SourceFileLoader": 1, "run_path": 0}
IMPORTERS = {"import_module", "__import__"}
# (file relative to the package, the call's function name): why that load may come from config at run time.
DYNAMIC = {
    ("linux/providers.py", "import_module"): "the provider plugin seam: config.json's providers.plugins names the module",
    ("linux/providers.py", "sys.path"): "the provider plugin seam: config.json's providers.plugins names the directory",
}
# Files of the image builder, by glob under the package, and the modules they must never load.
IMAGE_BUILDER = ("linux/firecracker_image*.py", "linux/build_image.py", "linux/image_profile.py",
                 "linux/ec2_spot/build_ami.py")
POOL_ONLY = ("firecracker", "firecracker_host")
UNKNOWN = object()
TAIL = "tail:"  # an env key holding the file names a parameter's argument can end in


@functools.cache
def package_files(package=PACKAGE):
    """Every Python file of the package (node_modules left out)."""
    return tuple(path for path in Path(package).rglob("*.py") if "node_modules" not in path.parts)


@functools.cache
def package_modules(package=PACKAGE):
    files = package_files(package)
    return frozenset({path.stem for path in files} | {parent.name for path in files for parent in path.parents})


def _call_name(node):
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _dotted(node):
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return inner and f"{inner}.{node.attr}"
    if isinstance(node, ast.Name):
        return node.id
    return None


class Resolver:
    """Works a path expression out to the set of concrete strings it can be, or UNKNOWN. `env` binds a helper's
    parameters to what one of its calls passes."""

    def __init__(self, tree, file):
        self.file = str(file)
        self.assigned = {}  # (function or None, name) -> [value nodes]
        self.loops = {}  # (function or None, name) -> iterable node of `for name in (...)`
        self.params = {}  # function name -> parameter names
        self.calls = {}  # function name -> [call nodes]
        self.scope = None  # the function whose names are looked up first (module names after)

        def visit(node, function):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.params[node.name] = [arg.arg for arg in node.args.args]
                function = node.name
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                self.assigned.setdefault((function, node.targets[0].id), []).append(node.value)
            elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                self.loops[(function, node.target.id)] = node.iter
            elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                self.calls.setdefault(_call_name(node), []).append((node, function))
            for child in ast.iter_child_nodes(node):
                visit(child, function)

        visit(tree, None)

    def lookup(self, table, name):
        for key in ((self.scope, name), (None, name)):
            if key in table:
                return table[key]
        return None

    def values(self, node, env=None, depth=0):
        """A set of strings, or UNKNOWN."""
        env = env or {}
        if node is None or depth > 12:
            return UNKNOWN

        def recurse(child):
            return self.values(child, env, depth + 1)

        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id == "__file__":
                return {self.file}
            loop = self.lookup(self.loops, node.id)
            if loop is not None:
                return self.union([recurse(e) for e in getattr(loop, "elts", [None])])
            assigned = self.lookup(self.assigned, node.id)
            if assigned is not None:
                return self.union([recurse(value) for value in assigned])
            return UNKNOWN
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            left, right = recurse(node.left), recurse(node.right)
            if left is UNKNOWN or right is UNKNOWN:
                return UNKNOWN
            if isinstance(node.op, ast.Add):
                return {a + b for a in left for b in right}
            return {os.path.join(a, b) for a in left for b in right}
        if isinstance(node, ast.JoinedStr):
            out = {""}
            for part in node.values:
                piece = recurse(part.value) if isinstance(part, ast.FormattedValue) else recurse(part)
                if piece is UNKNOWN:
                    return UNKNOWN
                out = {a + b for a in out for b in piece}
            return out
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return self.map(recurse(node.value), os.path.dirname)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            index = node.slice.value if isinstance(node.slice, ast.Constant) else None
            if not isinstance(index, int):
                return UNKNOWN
            return self.map(recurse(node.value.value), lambda p: self.up(p, index + 1))
        if isinstance(node, ast.Call):
            name, args = _call_name(node), node.args
            dotted = _dotted(node.func) or ""
            if name in ("Path", "PurePath", "PosixPath") and len(args) == 1:
                return recurse(args[0])
            if name in ("resolve", "absolute", "expanduser") and isinstance(node.func, ast.Attribute):
                return recurse(node.func.value)
            if name in ("str", "fspath") and len(args) == 1:
                return recurse(args[0])
            if name == "with_name" and isinstance(node.func, ast.Attribute) and len(args) == 1:
                base, new = recurse(node.func.value), recurse(args[0])
                if base is UNKNOWN or new is UNKNOWN:
                    return UNKNOWN
                return {os.path.join(os.path.dirname(b), n) for b in base for n in new}
            if dotted.endswith("path.dirname") and len(args) == 1:
                return self.map(recurse(args[0]), os.path.dirname)
            if dotted.endswith(("path.abspath", "path.realpath", "path.normpath")) and len(args) == 1:
                return recurse(args[0])
            if dotted.endswith("path.join") and args:
                parts = [recurse(arg) for arg in args]
                if any(part is UNKNOWN for part in parts):
                    return UNKNOWN
                out = parts[0]
                for part in parts[1:]:
                    out = {os.path.join(a, b) for a in out for b in part}
                return out
            # A helper of this file that checks a path (trusted(path), for example) passes its first argument through.
            if isinstance(node.func, ast.Name) and node.func.id in self.params and args:
                return recurse(args[0])
        return UNKNOWN

    def bindings(self, function, path_node):
        """[env] to evaluate a load in `function` with: one per call of the function when the path uses one of its
        parameters (each call must load something that is here), else one empty env. None: a parameter with no call
        in this file to fill it in."""
        params = set(self.params.get(function, ())) if function else set()
        used = {n.id for n in ast.walk(path_node) if isinstance(n, ast.Name)} | self.indirect(path_node)
        if not params & used:
            return [{}]
        envs = []
        method = self.params[function][:1] in (["self"], ["cls"])
        for call, caller in self.calls.get(function, []):
            env, params = {}, self.params[function]
            if isinstance(call.func, ast.Attribute) != method:
                continue  # json.load(f) is not this file's load(name); self.load_copy(...) is its method
            if method:
                params = params[1:]
            for position, name in enumerate(params):
                if position < len(call.args):
                    scope, self.scope = self.scope, caller  # a call's arguments are read in the caller's scope
                    env[name] = self.values(call.args[position])
                    env[TAIL + name] = self.tail(call.args[position])
                    self.scope = scope
            envs.append(env)
        return envs or None

    def indirect(self, node, depth=0):
        """Names a path reaches through local assignments and loops (here = dirname(__file__); candidate in (...))."""
        found = set()
        if depth > 6:
            return found
        for name in {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}:
            loop = self.lookup(self.loops, name)
            for value in (self.lookup(self.assigned, name) or []) + ([loop] if loop is not None else []):
                inner = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
                found |= inner | self.indirect(value, depth + 1)
        return found

    def tail(self, node, env=None, depth=0):
        """The file names a path can end in, or UNKNOWN: `directory / "x.py"` ends in x.py even when the directory
        is a temporary one the source cannot name."""
        env = env or {}
        if node is None or depth > 12:
            return UNKNOWN
        known = self.values(node, env)
        if known is not UNKNOWN:
            return {os.path.basename(os.path.normpath(value)) for value in known}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.map(self.values(node.right, env), os.path.basename)
        if isinstance(node, ast.Call) and _call_name(node) == "with_name" and len(node.args) == 1:
            return self.values(node.args[0], env)
        if isinstance(node, ast.Call) and _call_name(node) in ("Path", "str", "fspath") and len(node.args) == 1:
            return self.tail(node.args[0], env, depth + 1)
        if isinstance(node, ast.Call) and (_dotted(node.func) or "").endswith("path.join") and node.args:
            return self.map(self.values(node.args[-1], env), os.path.basename)
        if isinstance(node, ast.Name) and TAIL + node.id in env:
            return env[TAIL + node.id]
        if isinstance(node, ast.Name) and node.id not in env:
            assigned = self.lookup(self.assigned, node.id)
            if assigned is not None:
                return self.union([self.tail(value, env, depth + 1) for value in assigned])
        return UNKNOWN

    @staticmethod
    def up(path, levels):
        for _ in range(levels):
            path = os.path.dirname(path)
        return path

    @staticmethod
    def map(values, function):
        return UNKNOWN if values is UNKNOWN else {function(value) for value in values}

    @staticmethod
    def union(sets):
        out = set()
        for values in sets:
            if values is UNKNOWN or values is None:
                return UNKNOWN
            out |= values
        return out


def problems(path, source, package=PACKAGE, local=None):
    """Every load in one file's source that reaches outside the package: ["<file>:<line>: <what>"]."""
    package = Path(package).resolve()
    repository = package.parents[1]
    local = package_modules(package) if local is None else local
    file = Path(path) if Path(path).is_absolute() else package / path
    relative = file.relative_to(package).as_posix() if file.is_relative_to(package) else str(path)
    tree = ast.parse(source)
    resolver = Resolver(tree, file)
    names = {p.name for p in package_files(package)}
    out = []

    def module_ok(name):
        top = name.split(".")[0]
        return top in sys.stdlib_module_names or top in local

    def inside(value):
        return Path(value).is_relative_to(package)

    def check(node, function, what, must_exist):
        """Findings for one load: each way it can be called is worked out on its own."""
        resolver.scope = function
        envs = resolver.bindings(function, node)
        if envs is None:
            return [f"cannot tell where {what} from"]
        found = []
        for env in envs:
            values = resolver.values(node, env)
            if values is UNKNOWN:
                # A directory the source cannot name (a temporary copy, say) is fine when the file is one of ours.
                tails = resolver.tail(node, env) if must_exist else UNKNOWN
                if tails is UNKNOWN or not tails or not tails <= names:
                    found.append(f"cannot tell where {what} from")
                continue
            values = {os.path.normpath(value) for value in values}
            here = sorted(value for value in values if inside(value))
            for value in sorted(values - set(here)):
                installed = os.path.isabs(value) and not Path(value).is_relative_to(repository) and Path(value).name in names
                if not installed:  # an installed copy of a package file (an image payload or libexec) is fine
                    found.append(f"{what} {value}, outside the package")
            if must_exist and here and not any(Path(value).exists() for value in here):
                found += [f"{what} {Path(value).relative_to(package)}, which is not in the package" for value in here]
        return list(dict.fromkeys(found))

    def visit(node, function):
        line = getattr(node, "lineno", 0)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Import):
            out.extend(f"{relative}:{line}: imports {alias.name}, which is not in the package"
                       for alias in node.names if not module_ok(alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and not module_ok(node.module):
            out.append(f"{relative}:{line}: imports {node.module}, which is not in the package")
        elif isinstance(node, ast.Call):
            name, dotted = _call_name(node), _dotted(node.func) or ""
            if name in IMPORTERS and (relative, name) not in DYNAMIC:
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    if not module_ok(node.args[0].value):
                        out.append(f"{relative}:{line}: imports {node.args[0].value}, which is not in the package")
                else:
                    out.append(f"{relative}:{line}: imports a module whose name is not in the source")
            elif name in LOADERS and (name != "run_path" or "runpy" in dotted):
                position = LOADERS[name]
                argument = node.args[position] if len(node.args) > position else None
                out.extend(f"{relative}:{line}: {finding}" for finding in check(argument, function, f"{name} loads", True))
            elif dotted in ("sys.path.insert", "sys.path.append") and (relative, "sys.path") not in DYNAMIC:
                argument = node.args[-1] if node.args else None
                out.extend(f"{relative}:{line}: {finding}" for finding in check(argument, function, "sys.path adds", False))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return out


def pool_loads(path, source, package=PACKAGE):
    """Every load of a POOL_ONLY module in one file's source, by import, importlib or a file path, as
    ["<file>:<line>: <what>"]. A file path that cannot be worked out down to its file name is a finding too."""
    package = Path(package).resolve()
    file = Path(path) if Path(path).is_absolute() else package / path
    relative = file.relative_to(package).as_posix() if file.is_relative_to(package) else str(path)
    tree = ast.parse(source)
    resolver = Resolver(tree, file)
    banned = {name + ".py" for name in POOL_ONLY}
    out = []

    def file_names(node, function):
        resolver.scope = function
        names = set()
        for env in resolver.bindings(function, node) or [{}]:
            values = resolver.values(node, env)
            tails = resolver.tail(node, env) if values is UNKNOWN else {os.path.basename(os.path.normpath(v)) for v in values}
            if tails is UNKNOWN:
                return UNKNOWN
            names |= tails
        return names

    def visit(node, function):
        line = getattr(node, "lineno", 0)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules = [node.module]
        elif isinstance(node, ast.Call):
            name, dotted = _call_name(node), _dotted(node.func) or ""
            if name in IMPORTERS and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                modules = [node.args[0].value]
            elif name in LOADERS and (name != "run_path" or "runpy" in dotted):
                position = LOADERS[name]
                names = file_names(node.args[position] if len(node.args) > position else None, function)
                if names is UNKNOWN:
                    out.append(f"{relative}:{line}: {name} loads a file whose name is not in the source")
                else:
                    out.extend(f"{relative}:{line}: {name} loads {found}" for found in sorted(names & banned))
        out.extend(f"{relative}:{line}: imports {module}" for module in modules if module.split(".")[0] in POOL_ONLY)
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return out


def image_builder_files(package=PACKAGE):
    return sorted({path for pattern in IMAGE_BUILDER for path in Path(package).glob(pattern)})


class BoundaryTests(unittest.TestCase):
    def test_no_package_file_loads_anything_from_outside_the_package(self):
        local = package_modules()
        found = []
        for path in sorted(package_files()):
            found += problems(path, path.read_text(), PACKAGE, local)
        self.assertEqual(found, [])

    def test_the_image_builder_loads_neither_the_pool_core_nor_its_root_helper(self):
        files = image_builder_files()
        self.assertTrue({"firecracker_image.py", "firecracker_image_vm.py", "build_image.py", "build_ami.py"} <= {path.name for path in files})
        found = []
        for path in files:
            found += pool_loads(path, path.read_text())
        self.assertEqual(found, [])

    def test_every_dynamic_load_is_still_there(self):
        for file, _what in DYNAMIC:
            self.assertTrue((PACKAGE / file).is_file(), f"DYNAMIC names a missing file: {file}")


class PlantedTests(unittest.TestCase):
    """Each rule, shown failing on a planted source in a file of this package."""

    FILE = HERE / "planted.py"  # never written: only its place in the tree matters

    def check(self, source):
        return problems(self.FILE, source)

    def test_an_import_of_a_module_that_is_not_here_fails_even_behind_a_guard(self):
        self.assertEqual(self.check("import json\nimport remote_hosts\n"),
                         ["linux/planted.py:2: imports remote_hosts, which is not in the package"])
        guarded = "try:\n    import scorecard\nexcept ModuleNotFoundError:\n    scorecard = None\n"
        self.assertEqual(self.check(guarded), ["linux/planted.py:2: imports scorecard, which is not in the package"])
        self.assertEqual(self.check("from pool import Pool\n"), ["linux/planted.py:1: imports pool, which is not in the package"])
        self.assertEqual(self.check("import importlib\nimportlib.import_module('remote_hosts_test')\n"),
                         ["linux/planted.py:2: imports remote_hosts_test, which is not in the package"])

    def test_a_file_load_outside_the_package_fails(self):
        source = ("import importlib.util\nfrom pathlib import Path\n"
                  "spec = importlib.util.spec_from_file_location('s', Path(__file__).parents[3] / 'scripts' / 'x.py')\n")
        found = self.check(source)
        self.assertEqual(len(found), 1)
        self.assertRegex(found[0], r"^linux/planted.py:3: spec_from_file_location loads .*scripts/x.py, outside the package$")

    def test_a_sibling_that_is_not_in_the_package_fails(self):
        source = ("import importlib.util\nfrom pathlib import Path\n"
                  "def module(name):\n"
                  "    return importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))\n"
                  "core = module('scheduler')\npool = module('firecracker_pool_host')\n")
        self.assertEqual(self.check(source), [
            "linux/planted.py:4: spec_from_file_location loads linux/firecracker_pool_host.py, which is not in the package"])

    def test_a_path_that_cannot_be_worked_out_fails(self):
        source = "import importlib.util, os\nimportlib.util.spec_from_file_location('s', os.environ['WHERE'])\n"
        self.assertEqual(self.check(source), ["linux/planted.py:2: cannot tell where spec_from_file_location loads from"])

    def test_a_copy_in_a_temporary_directory_must_be_a_package_file(self):
        source = ("import importlib.util, tempfile\nfrom pathlib import Path\n"
                  "class T:\n"
                  "    def load_copy(self, name):\n"
                  "        directory = Path(tempfile.mkdtemp())\n"
                  "        return importlib.util.spec_from_file_location(name, directory / (name + '.py'))\n"
                  "    def test(self):\n"
                  "        self.load_copy('scheduler')\n")
        self.assertEqual(self.check(source), [])
        self.assertEqual(self.check(source.replace("'scheduler'", "'remote_hosts'")),
                         ["linux/planted.py:6: cannot tell where spec_from_file_location loads from"])

    def test_a_sys_path_outside_the_package_fails(self):
        source = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parents[3] / 'scripts'))\n"
        self.assertEqual(len(self.check(source)), 1)
        self.assertEqual(self.check("import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n"), [])

    def test_an_image_builder_load_of_the_pool_core_or_its_helper_fails_however_it_is_written(self):
        source = ("import importlib.util\nfrom pathlib import Path\n"
                  "import firecracker\n"
                  "from firecracker_host import trusted\n"
                  "def load_core():\n"
                  "    spec = importlib.util.spec_from_file_location('c', Path(__file__).with_name('firecracker.py'))\n"
                  "def module(name):\n"
                  "    return importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))\n"
                  "module('ci_names')\nmodule('firecracker_host')\n"
                  "importlib.import_module('firecracker')\n")
        self.assertEqual(pool_loads(self.FILE, source), [
            "linux/planted.py:3: imports firecracker", "linux/planted.py:4: imports firecracker_host",
            "linux/planted.py:6: spec_from_file_location loads firecracker.py",
            "linux/planted.py:8: spec_from_file_location loads firecracker_host.py",
            "linux/planted.py:11: imports firecracker"])
        unknown = "import importlib.util, os\nimportlib.util.spec_from_file_location('s', os.environ['WHERE'])\n"
        self.assertEqual(pool_loads(self.FILE, unknown),
                         ["linux/planted.py:2: spec_from_file_location loads a file whose name is not in the source"])
        self.assertEqual(pool_loads(self.FILE, "import importlib.util\nfrom pathlib import Path\n"
                                    "importlib.util.spec_from_file_location('n', Path(__file__).with_name('ci_names.py'))\n"), [])

    def test_loads_inside_the_package_and_installed_copies_pass(self):
        source = ("import importlib.util, os\nfrom pathlib import Path\n"
                  "HERE = Path(__file__).resolve().parent\n"
                  "a = importlib.util.spec_from_file_location('a', HERE / 'scheduler.py')\n"
                  "b = importlib.util.spec_from_file_location('b', Path('/usr/local/lib/x') / 'ci_names.py')\n"
                  "def sibling(name):\n"
                  "    here = os.path.dirname(os.path.abspath(__file__))\n"
                  "    for candidate in (os.path.join(here, name + '.py'), os.path.join(os.path.dirname(here), name + '.py')):\n"
                  "        if os.path.exists(candidate):\n            break\n"
                  "    return importlib.util.spec_from_file_location(name, candidate)\n"
                  "sibling('ci_runtime_config')\n")
        self.assertEqual(self.check(source), [])


if __name__ == "__main__":
    unittest.main()
