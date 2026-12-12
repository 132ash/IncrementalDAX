"""Check the maintained tree without importing or executing platform modules.

Counts include nested scripts, so moving files into a package does not hide them.
The 80-file consolidation target and 100-file development ceiling are warnings;
syntax, unresolved imports, broken local source paths, legacy names and oversized
tracked non-code assets are errors. Workload-only libraries are explicitly named
below because their imports run inside the pinned guest images.
"""
import argparse
import ast
import importlib.machinery
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
CODE_SUFFIXES = {'.py', '.sh', '.c', '.h', '.cc', '.cpp', '.cjs', '.js', '.mjs',
                 '.ts', '.tsx', '.jsx', '.rs', '.go', '.s', '.S', '.bt'}
EXTERNAL_MODULES = {'matplotlib', 'numpy', 'sphinx', 'xarray', 'poly_bench_evaluation',
                    'pandas', 'fasttext', 'transformers', 'safetensors'}
LEGACY_NAME = re.compile(r'trenv[x]?|(?:^|[-_])exp[12](?:[-_.]|$)', re.IGNORECASE)
MAINTAINED = ('scripts', 'configs', 'backend', 'patches', 'tests')


def source_files(root):
    """Actual files, excluding interpreter caches rather than whole subfolders."""
    return sorted(p for p in (root / 'scripts').rglob('*')
                  if p.is_file() and '__pycache__' not in p.parts
                  and p.suffix not in ('.pyc', '.pyo'))


def git_index(root):
    result = subprocess.run(['git', '-C', str(root), 'ls-files', '--stage', '-z', '--', '.'],
                            check=True, capture_output=True)
    rows = []
    for record in result.stdout.split(b'\0'):
        if record:
            metadata, filename = record.split(b'\t', 1)
            mode, oid, stage = metadata.decode().split()
            rows.append((Path(filename.decode()), mode, oid, stage))
    return rows


class SourceReferences(ast.NodeVisitor):
    """Resolve literal repository paths, including source-copy loops.

    This deliberately does not treat every *.py string as a local source: guest
    uploads, generated scripts and upstream repositories also use such names.
    Dynamic paths remain visible in the dependency graph when they name an
    existing local file, but cannot all be proven by a static check.
    """
    def __init__(self, root, path):
        self.root, self.path = root, path
        self.env = {'ROOT': root, '__file__': path}
        self.references = set()

    def value(self, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int)):
            return node.value
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return tuple(self.value(item) for item in node.elts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = self.value(node.left), self.value(node.right)
            if isinstance(left, Path) and isinstance(right, (str, Path)):
                return left / right
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == 'Path':
                parts = [self.value(arg) for arg in node.args]
                if parts and all(isinstance(p, (str, Path)) for p in parts):
                    return Path(*parts)
            if isinstance(node.func, ast.Attribute) and not node.args:
                owner = self.value(node.func.value)
                if isinstance(owner, Path) and node.func.attr in ('resolve', 'absolute'):
                    return owner.resolve()
        if isinstance(node, ast.Attribute) and node.attr == 'parent':
            owner = self.value(node.value)
            if isinstance(owner, Path):
                return owner.parent
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
                and node.value.attr == 'parents'):
            owner, offset = self.value(node.value.value), self.value(node.slice)
            if isinstance(owner, Path) and isinstance(offset, int):
                try:
                    return owner.parents[offset]
                except IndexError:
                    pass
        return None

    def visit(self, node):
        value = self.value(node)
        if isinstance(value, Path) and value.suffix in CODE_SUFFIXES:
            value = value.resolve()
            if value.is_relative_to(self.root / 'scripts'):
                self.references.add((value, getattr(node, 'lineno', 0)))
        return super().visit(node)

    def visit_Assign(self, node):
        self.generic_visit(node)
        value = self.value(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                if value is None:
                    self.env.pop(target.id, None)
                else:
                    self.env[target.id] = value

    def visit_For(self, node):
        values = self.value(node.iter)
        if isinstance(node.target, ast.Name) and isinstance(values, tuple):
            previous = dict(self.env)
            for value in values:
                self.env = dict(previous)
                self.env[node.target.id] = value
                for statement in node.body:
                    self.visit(statement)
            self.env = previous
            for statement in node.orelse:
                self.visit(statement)
        else:
            self.generic_visit(node)

    def visit_FunctionDef(self, node):
        previous = dict(self.env)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self.env.pop(arg.arg, None)
        self.generic_visit(node)
        self.env = previous

    visit_AsyncFunctionDef = visit_FunctionDef


def inspect_repository(root, *, max_noncode_bytes=1024 * 1024,
                       script_target=80, script_ceiling=100):
    root = Path(root).resolve()
    errors, warnings = [], []
    scripts = source_files(root)
    tests = sorted((root / 'tests').rglob('test_*.py'))
    try:
        index = git_index(root)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        index = []
        errors.append('git index unavailable: ' + type(exc).__name__)
    indexed_modules = {p.stem for p, _, _, _ in index
                       if p.parts[0] == 'scripts' and p.suffix == '.py'}
    modules = {p.stem: p for p in scripts if p.suffix == '.py'}
    test_modules = {p.stem: p for p in tests}
    graph = {p: set() for p in scripts + tests}
    entrypoints = set(tests)
    stdlib = set(sys.stdlib_module_names) | set(sys.builtin_module_names)
    external = set()

    maintained_files = set()
    for directory in MAINTAINED:
        maintained_files.update(p for p in (root / directory).rglob('*')
                                if p.is_file() and '__pycache__' not in p.parts)
    for path in sorted(maintained_files):
        if any(LEGACY_NAME.search(part) for part in path.relative_to(root).parts):
            errors.append('legacy file: ' + str(path.relative_to(root)))

    for path in scripts + tests:
        relative = str(path.relative_to(root))
        if path.suffix not in CODE_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeError) as exc:
            errors.append(f'{relative}: unreadable source: {exc}')
            continue
        # Existing filename mentions also capture guest uploads and copy lists.
        for filename in set(re.findall(r'(?<![\w.-])([\w.-]+\.(?:py|sh|c|cjs|bt))(?![\w.-])', text)):
            target = root / 'scripts' / filename
            if target in graph and target != path:
                graph[path].add(target)
        if path.suffix != '.py':
            if path.suffix == '.sh':
                entrypoints.add(path)
                for match in re.finditer(r'\$(?:ROOT|\{ROOT\})/scripts/([\w.-]+\.(?:py|sh|c|cjs))', text):
                    target = root / 'scripts' / match.group(1)
                    if not target.is_file():
                        errors.append(f'{relative}: missing local source: scripts/{match.group(1)}')
            continue
        try:
            tree = ast.parse(text, filename=relative)
        except SyntaxError as exc:
            errors.append(f'{relative}:{exc.lineno}: syntax error: {exc.msg}')
            continue
        references = SourceReferences(root, path)
        references.visit(tree)
        for target, line in sorted(references.references):
            if not target.is_file():
                errors.append(f'{relative}:{line}: missing local source: {target.relative_to(root)}')
            elif target in graph and target != path:
                graph[path].add(target)
        for node in ast.walk(tree):
            if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                    and any(isinstance(n, ast.Name) and n.id == '__name__'
                            for n in ast.walk(node.test))):
                entrypoints.add(path)
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    package = path.parent
                    for _ in range(node.level - 1):
                        package = package.parent
                    names = [node.module] if node.module else [a.name for a in node.names]
                    for name in names:
                        target = package.joinpath(*(name or '').split('.'))
                        if not (target.with_suffix('.py').is_file() or (target / '__init__.py').is_file()):
                            errors.append(f'{relative}:{node.lineno}: missing relative import: {name}')
                    continue
                names = [node.module] if node.module else []
            else:
                continue
            for name in names:
                top = name.split('.')[0]
                if top in modules or top in test_modules:
                    target = modules.get(top, test_modules.get(top))
                    if target != path:
                        graph[path].add(target)
                elif top in indexed_modules:
                    errors.append(f'{relative}:{node.lineno}: missing local import: {name}')
                elif top not in stdlib:
                    external.add(top)
                    if top in EXTERNAL_MODULES:
                        continue
                    # PathFinder does not import the module or execute its code.
                    search = [str(root / 'scripts'), str(root / 'tests'), str(root), str(root.parent.parent), *sys.path]
                    if importlib.machinery.PathFinder.find_spec(top, search) is None:
                        errors.append(f'{relative}:{node.lineno}: unresolved import: {name}')

    blob_ids = sorted({oid for _, mode, oid, stage in index if mode != '160000' and stage == '0'})
    sizes = {}
    if blob_ids:
        result = subprocess.run(['git', '-C', str(root), 'cat-file', '--batch-check=%(objectname) %(objectsize)'],
                                input='\n'.join(blob_ids) + '\n', text=True,
                                capture_output=True, check=True)
        sizes = {oid: int(size) for oid, size in (row.split() for row in result.stdout.splitlines())}
    for path, mode, oid, stage in index:
        if stage != '0':
            errors.append('unmerged index entry: ' + str(path))
            continue
        if mode == '160000' or path.suffix in CODE_SUFFIXES:
            continue
        working = root / path
        actual = working.stat().st_size if working.is_file() else 0
        size = max(actual, sizes.get(oid, 0))
        if size > max_noncode_bytes:
            errors.append(f'oversized non-code file: {path} ({size} bytes; limit {max_noncode_bytes})')

    reached = set(entrypoints)
    pending = list(reached)
    while pending:
        for target in graph.get(pending.pop(), ()):
            if target not in reached:
                reached.add(target)
                pending.append(target)
    isolated = sorted(str(path.relative_to(root)) for path in scripts if path not in reached)
    if len(scripts) > script_target:
        warnings.append(f'script count {len(scripts)} exceeds consolidation target {script_target}')
    if len(scripts) > script_ceiling:
        warnings.append(f'script count {len(scripts)} exceeds development ceiling {script_ceiling}')
    if isolated:
        warnings.append(f'{len(isolated)} scripts are unreachable from a CLI entrypoint or test')
    return dict(status='FAIL' if errors else 'PASS', script_count=len(scripts),
                script_target=script_target, script_ceiling=script_ceiling,
                python_files_checked=sum(p.suffix == '.py' for p in scripts + tests),
                tracked_files_checked=len(index), errors=sorted(set(errors)),
                warnings=warnings, isolated_scripts=isolated,
                external_modules=sorted(external),
                scope='static local dependencies and tracked assets; no guest or service execution')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--json', action='store_true', help='Emit the complete machine-readable report')
    args = parser.parse_args(argv)
    report = inspect_repository(args.root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for error in report['errors']:
            print('ERROR ' + error)
        for warning in report['warnings']:
            print('WARN ' + warning)
        for filename in report['isolated_scripts']:
            print('ORPHAN ' + filename)
        print(f"status={report['status']} scope=repo-hygiene scripts={report['script_count']} "
              f"python={report['python_files_checked']} tracked={report['tracked_files_checked']}")
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
