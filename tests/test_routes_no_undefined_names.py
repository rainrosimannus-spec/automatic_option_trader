"""2026-12-05: c87b019 added `get_settings()` to the dashboard route without importing it; the
process was not restarted for a day, so the page 500'd only at the next restart. Static check:
every global name a function in src/web/routes/*.py loads must be a module global, a builtin,
or bound by an import inside that function."""
import ast, builtins, pathlib

ROUTES = sorted(pathlib.Path("src/web/routes").glob("*.py"))
BUILTINS = set(dir(builtins)) | {"__file__", "__name__"}


def _module_globals(tree):
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        names.add(n.id)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            for sub in ast.walk(node):
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    for a in sub.names:
                        names.add((a.asname or a.name).split(".")[0])
                elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.add(sub.id)
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(sub.name)
    return names


def _bound_in_function(fn):
    bound = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}
    if fn.args.vararg: bound.add(fn.args.vararg.arg)
    if fn.args.kwarg: bound.add(fn.args.kwarg.arg)
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            bound.add(n.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                bound.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not fn:
            bound.add(n.name)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            bound.add(n.name)
        elif isinstance(n, (ast.comprehension,)):
            for t in ast.walk(n.target):
                if isinstance(t, ast.Name): bound.add(t.id)
        elif isinstance(n, ast.arg):
            bound.add(n.arg)
    return bound


def _check(fn, enclosing, path, problems):
    """Nested functions see the enclosing function's bindings (closures) — carry them down."""
    bound = _bound_in_function(fn) | enclosing
    inner = [n for n in ast.walk(fn) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and n is not fn]
    inner_nodes = set()
    for i in inner:
        for n in ast.walk(i):
            inner_nodes.add(id(n))
    for n in ast.walk(fn):
        if id(n) in inner_nodes:
            continue
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in bound:
            problems.append(f"{path}:{n.lineno} {fn.name}() uses undefined `{n.id}`")
    for i in inner:
        if isinstance(i, ast.Lambda):
            continue
        _check(i, bound, path, problems)


def test_route_functions_reference_only_defined_names():
    problems = []
    for path in ROUTES:
        tree = ast.parse(path.read_text())
        mod = _module_globals(tree) | BUILTINS
        for fn in [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            _check(fn, mod, path, problems)
        for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
            for fn in [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                _check(fn, mod, path, problems)
    assert not problems, "\n".join(problems)
