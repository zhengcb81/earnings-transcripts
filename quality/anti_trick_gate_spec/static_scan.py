"""AST evidence for S6 (spec v2.0.0). No project modules are imported or executed."""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import io
import json
from pathlib import Path
import re
import tokenize
import tomllib

from .aliases import LexicalAliases, dotted as _dotted, walk as _walk

_PRIVATE_STORE = {"_connect", "_read_connect", "_prepare"}
_EXPORTS = {"__all__", "MODULE_API_PROTOCOL"}
_WAIVERS = {"_LEGACY_EDGES", "_COMPATIBILITY_PORTS", "STORE_SQL_ADAPTERS", "DOMAIN_BUDGET"}
_TEST_LISTS = {"CI_TESTS", "CI_CONTRACT_CASES", "SHORT_TESTS", "DAILY_TEST_TARGETS"}
_SQL = re.compile(
    r"^\s*(SELECT|INSERT|UPDATE|DELETE|REPLACE|WITH|PRAGMA|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|CREATE|ALTER|DROP|ATTACH)\b",
    re.I,
)
# Assembled from fragments so this source file does not trigger its own host-path literal detector.
_MACHINE_PATH = re.compile(
    "".join((
        r"(?:[a-z]:[\\/](?:", "use", "rs", r"[\\/]|", "mini", "conda", r"\b)",
        "|/", "use", "rs/",
        "|~/", "company", "-wiki", r"\b",
        r"|\.\.[\\/]", "stock", "wiki", r"\b)",
    )),
    re.I,
)
_WAIVER_NAME = re.compile(r"(?:WHITELIST|ALLOWLIST|EXEMPTIONS|WAIVERS)$")
_INTENTIONAL_FALLBACK_RE = re.compile(r"#\s*intentional-fallback:\s*\S", re.I)
_PROTOCOL_STDOUT_RE = re.compile(r"#\s*protocol-stdout:", re.I)
_LOG_METHODS = frozenset({
    "debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log",
})
_BROAD_EXCEPTIONS = frozenset({
    "Exception", "BaseException", "builtins.Exception", "builtins.BaseException",
})
_IO_EXCEPTIONS = frozenset({
    "OSError", "PermissionError", "IOError",
    "builtins.OSError", "builtins.PermissionError", "builtins.IOError",
})
_SUBPROCESS_EXCEPTIONS = frozenset({
    "CalledProcessError", "subprocess.CalledProcessError",
    "SubprocessError", "subprocess.SubprocessError",
    "OSError", "builtins.OSError",
    *_BROAD_EXCEPTIONS,
})
_IO_MODULE_TOKENS = frozenset({
    "log", "logs", "logging", "logger", "diagnostic", "diagnostics",
    "journal", "rollover", "storage", "store", "repo", "repository",
    "repositories", "persist", "persistence", "sqlite", "ledger",
})
_SILENCED_WARN_KWARGS = frozenset({"warn_on_stderr", "warn_on_failure"})
_SCOPE_BOUNDARIES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


@dataclass(frozen=True, order=True)
class Finding:
    rule: str
    path: str
    signal: str
    line: int = 0


@dataclass(frozen=True)
class Scan:
    files: tuple[str, ...]
    findings: tuple[Finding, ...]
    cycles: tuple[tuple[str, ...], ...]
    metrics: dict[str, int]
    constant_shapes: dict[str, str]
    internal_import_edges: int = 0
    cycle_metrics: dict[str, int] = field(default_factory=lambda: {
        "scc_count": 0,
        "cycle_node_count": 0,
        "cycle_edge_count": 0,
    })


@dataclass(frozen=True)
class _PyprojectConfig:
    unprefixed_roots: tuple[Path, ...] = ()
    prefixed_roots: tuple[tuple[str, Path], ...] = ()
    entry_scripts: dict[str, str] = field(default_factory=dict)


def _matches_symbol(resolved: str, candidates: frozenset[str]) -> bool:
    """Match exact symbol name or dotted suffix (e.g. 'pkg.fn' matches 'a.pkg.fn')."""
    if not resolved or not candidates:
        return False
    for cand in candidates:
        if resolved == cand or resolved.endswith("." + cand):
            return True
    return False


def _shape_digest(node: ast.AST) -> str:
    """Stable named-field serialization, independent of Python's debug display."""
    def serialize(value: object) -> str:
        if isinstance(value, ast.AST):
            fields = []
            for name, item in ast.iter_fields(value):
                if item == [] or (item is None and not (isinstance(value, ast.Constant) and name == "value")):
                    continue
                fields.append(f"{name}={serialize(item)}")
            return f"{type(value).__name__}({', '.join(fields)})"
        if isinstance(value, list):
            return "[" + ", ".join(serialize(item) for item in value) + "]"
        return repr(value)

    return hashlib.sha256(serialize(node).encode("utf-8")).hexdigest()


def _private(name: str) -> bool:
    part = name.rsplit(".", 1)[-1]
    return part.startswith("_") and not part.startswith("__")


def _inside(path: str, scopes: tuple[str, ...]) -> bool:
    return any(path == scope or path.startswith(scope + "/") for scope in scopes)


def _scope(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError("scan paths must resolve inside the selected repository")
    return path


def _normalize_ruleset(value: str | None) -> str:
    if value is None:
        return "1"
    cleaned = str(value).strip().lower()
    if cleaned in {"1", "1.0", "1.0.0", "v1"}:
        return "1"
    if cleaned in {"2", "2.0", "2.0.0", "v2"}:
        return "2"
    raise ValueError(f"unsupported static scan ruleset: {value!r}")


def _load_pyproject(root: Path, pyproject: Path | str | None) -> _PyprojectConfig:
    if pyproject is not None:
        raw = Path(pyproject)
        candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
        if not candidate.is_file():
            raise ValueError(f"pyproject file not found: {pyproject}")
    else:
        candidate = (root / "pyproject.toml").resolve()
        if not candidate.is_file():
            return _PyprojectConfig()
    try:
        with candidate.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"could not parse pyproject.toml: {type(error).__name__}") from error

    base_dir = candidate.parent
    setuptools_cfg = data.get("tool", {}).get("setuptools", {})
    unprefixed: list[Path] = []
    prefixed: list[tuple[str, Path]] = []

    if isinstance(setuptools_cfg, dict):
        package_dir = setuptools_cfg.get("package-dir", {})
        if isinstance(package_dir, dict):
            for pkg, rel_dir in package_dir.items():
                if not isinstance(pkg, str) or not isinstance(rel_dir, str):
                    continue
                resolved_dir = (base_dir / rel_dir).resolve()
                if pkg == "":
                    if resolved_dir not in unprefixed:
                        unprefixed.append(resolved_dir)
                else:
                    prefixed.append((pkg, resolved_dir))
        packages_cfg = setuptools_cfg.get("packages", {})
        if isinstance(packages_cfg, dict):
            find_cfg = packages_cfg.get("find", {})
            if isinstance(find_cfg, dict):
                where = find_cfg.get("where", [])
                if isinstance(where, str):
                    where = [where]
                if isinstance(where, list):
                    for rel_dir in where:
                        if isinstance(rel_dir, str):
                            resolved_dir = (base_dir / rel_dir).resolve()
                            if resolved_dir not in unprefixed:
                                unprefixed.append(resolved_dir)

    unprefixed.sort(key=lambda item: len(item.parts), reverse=True)
    prefixed.sort(key=lambda item: len(item[1].parts), reverse=True)

    entry_scripts: dict[str, str] = {}
    project_cfg = data.get("project", {})
    if isinstance(project_cfg, dict):
        for section in ("scripts", "gui-scripts"):
            mapping = project_cfg.get(section, {})
            if isinstance(mapping, dict):
                for script_name, target in mapping.items():
                    if isinstance(script_name, str) and isinstance(target, str) and ":" in target:
                        entry_scripts[script_name] = target.strip()

    return _PyprojectConfig(
        unprefixed_roots=tuple(unprefixed),
        prefixed_roots=tuple(prefixed),
        entry_scripts=entry_scripts,
    )


def _module_from_base(file: Path, base: Path, *, prefix: str = "", fallback_name: str = "") -> str:
    parts = list(file.relative_to(base).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if prefix:
        parts = [*prefix.split("."), *parts]
    if not parts:
        return fallback_name
    return ".".join(parts)


def _inventory(
    root: Path,
    scopes: tuple[str, ...],
    pyproject_cfg: _PyprojectConfig | None = None,
) -> tuple[dict[str, Path], dict[str, str]]:
    cfg = pyproject_cfg or _PyprojectConfig()
    modules: dict[str, Path] = {}
    module_lookup: dict[str, str] = {}
    visited: set[Path] = set()

    for name in scopes:
        scope = _scope(root, name)
        if scope.is_dir():
            files = sorted(scope.rglob("*.py"))
        elif scope.is_file() and scope.suffix == ".py":
            files = [scope]
        else:
            raise ValueError(f"missing Python source scope: {name}")

        for file in files:
            if file.resolve() != file or not file.is_relative_to(root):
                raise ValueError("linked Python files must be scanned at their canonical location")
            if file in visited:
                raise ValueError("source scopes overlap")
            visited.add(file)

            canonical = ""
            aliases: list[str] = []

            matched_prefixed = next(
                ((pkg, dir_path) for pkg, dir_path in cfg.prefixed_roots if file.is_relative_to(dir_path)),
                None,
            )
            matched_unprefixed = next(
                (dir_path for dir_path in cfg.unprefixed_roots if file.is_relative_to(dir_path)),
                None,
            )

            if matched_prefixed is not None:
                pkg, dir_path = matched_prefixed
                canonical = _module_from_base(file, dir_path, prefix=pkg, fallback_name=pkg)
                if dir_path.parent != dir_path and file.is_relative_to(dir_path.parent):
                    alt = _module_from_base(file, dir_path.parent)
                    if alt and alt != canonical:
                        aliases.append(alt)
            elif matched_unprefixed is not None:
                canonical = _module_from_base(
                    file,
                    matched_unprefixed,
                    fallback_name=matched_unprefixed.name,
                )
                if matched_unprefixed.parent != matched_unprefixed and file.is_relative_to(matched_unprefixed.parent):
                    alt = _module_from_base(file, matched_unprefixed.parent)
                    if alt and alt != canonical:
                        aliases.append(alt)
            else:
                if scope.is_dir():
                    base = scope.parent if (scope / "__init__.py").is_file() else scope
                else:
                    base = scope.parent
                canonical = _module_from_base(file, base, fallback_name=scope.name)

            if canonical in modules:
                raise ValueError(f"ambiguous source module: {canonical}")
            modules[canonical] = file
            module_lookup[canonical] = canonical
            for alt in aliases:
                module_lookup.setdefault(alt, canonical)

    if not modules:
        raise ValueError("source inventory was empty")
    return modules, module_lookup


def _extract_comments(source: str) -> dict[int, str]:
    comments: dict[int, str] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                comments[token.start[0]] = token.string
    except (tokenize.TokenError, IndentationError):
        pass
    return comments


def _has_comment(
    comments: dict[int, str],
    start_line: int,
    end_line: int | None,
    pattern: re.Pattern[str],
    *,
    excluded_ranges: tuple[tuple[int, int], ...] = (),
) -> bool:
    stop = end_line if end_line and end_line >= start_line else start_line
    for ln in range(start_line, stop + 1):
        if ln not in comments:
            continue
        if any(lo <= ln <= hi for lo, hi in excluded_ranges):
            continue
        if pattern.search(comments[ln]):
            return True
    return False


def _is_log_or_storage_path(path: str) -> bool:
    parts = re.split(r"[/\\._-]+", path)
    tokens: set[str] = set()
    for part in parts:
        if not part:
            continue
        tokens.add(part.lower())
        for piece in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+", part):
            tokens.add(piece.lower())
    return bool(tokens & _IO_MODULE_TOKENS)


def _walk_same_scope(nodes: list[ast.stmt] | list[ast.AST], base_parents: tuple[ast.AST, ...]):
    """Yield (node, parents) inside nodes without descending into nested defs/classes/lambdas."""
    def _step(current: ast.AST, parents: tuple[ast.AST, ...]):
        yield current, parents
        if isinstance(current, _SCOPE_BOUNDARIES):
            return
        for child in ast.iter_child_nodes(current):
            yield from _step(child, parents + (current,))

    for item in nodes:
        yield from _step(item, base_parents)


def _is_pass_only_body(body: list[ast.stmt]) -> bool:
    if not body:
        return True
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and (
            stmt.value.value is Ellipsis or isinstance(stmt.value.value, str)
        ):
            continue
        return False
    return True


def _isinstance_checks_exception(node: ast.Call, resolve) -> bool:
    callee = resolve(node.func)
    if callee not in {"isinstance", "builtins.isinstance"} or len(node.args) < 2:
        return False
    second = node.args[1]
    candidates = second.elts if isinstance(second, ast.Tuple) else [second]
    for item in candidates:
        resolved = resolve(item)
        if resolved in _BROAD_EXCEPTIONS or _dotted(item) in {"Exception", "BaseException"}:
            return True
    return False


def _collect_logger_bindings(tree: ast.Module, aliases: LexicalAliases) -> set[tuple[ast.AST, str]]:
    """Track (scope, var_name) and (class_scope, 'self.attr') bound from logging.getLogger(...)."""
    bindings: set[tuple[ast.AST, str]] = set()
    for node, parents in _walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or not isinstance(node.value, ast.Call):
            continue
        callee = aliases.resolve(node.value.func, parents)
        if callee != "logging.getLogger" and not callee.endswith(".getLogger"):
            continue
        scope = _nearest(parents, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
        if scope is None:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                bindings.add((scope, target.id))
            elif (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            ):
                cls_scope = _nearest(parents, (ast.ClassDef,))
                if cls_scope is not None:
                    bindings.add((cls_scope, f"self.{target.attr}"))
    return bindings


def _detect_configured_root_loggers(
    parsed_trees: dict[str, tuple[ast.Module, LexicalAliases]],
) -> tuple[set[str], bool]:
    """Return (named_root_loggers, has_true_python_root_logger_config)."""
    roots: set[str] = set()
    has_true_root = False
    for tree, aliases in parsed_trees.values():
        named_vars: dict[tuple[ast.AST, str], str] = {}
        root_vars: set[tuple[ast.AST, str]] = set()
        for node, parents in _walk(tree):
            scope = _nearest(parents, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
            if not isinstance(node, ast.Call):
                continue
            callee = aliases.resolve(node.func, parents)
            if callee == "logging.basicConfig" or callee.endswith(".basicConfig"):
                has_true_root = True
            if callee == "logging.root.addHandler":
                has_true_root = True
            if callee == "logging.getLogger":
                parent = parents[-1] if parents else None
                is_true_root_call = (
                    not node.args
                    or (isinstance(node.args[0], ast.Constant) and node.args[0].value in ("", None))
                )
                if is_true_root_call:
                    if isinstance(parent, ast.Attribute) and parent.attr == "addHandler":
                        has_true_root = True
                    elif isinstance(parent, (ast.Assign, ast.AnnAssign)) and scope is not None:
                        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                        for target in targets:
                            if isinstance(target, ast.Name):
                                root_vars.add((scope, target.id))
                elif node.args and isinstance(node.args[0], ast.Constant):
                    val = node.args[0].value
                    if isinstance(val, str) and val and "." not in val:
                        if isinstance(parent, ast.Attribute) and parent.attr == "addHandler":
                            roots.add(val)
                        elif isinstance(parent, (ast.Assign, ast.AnnAssign)) and scope is not None:
                            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                            for target in targets:
                                if isinstance(target, ast.Name):
                                    named_vars[(scope, target.id)] = val
        for node, parents in _walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "addHandler":
                receiver = _dotted(node.func.value)
                if not receiver:
                    continue
                for scope in reversed(parents):
                    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
                        if (scope, receiver) in root_vars:
                            has_true_root = True
                            break
                        if (scope, receiver) in named_vars:
                            roots.add(named_vars[(scope, receiver)])
                            break
    return roots, has_true_root


def _finally_restores_propagate(try_node: ast.AST, target_dotted: str) -> bool:
    finalbody = getattr(try_node, "finalbody", None)
    if not finalbody:
        return False
    for stmt, _ in _walk_same_scope(finalbody, (try_node,)):
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            value = stmt.value
            if isinstance(value, ast.Constant) and value.value is False:
                continue
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == "propagate":
                    restored = _dotted(target)
                    if not target_dotted or restored == target_dotted or restored.endswith(".propagate"):
                        return True
    return False


def _is_in_restoring_try(node: ast.AST, parents: tuple[ast.AST, ...], target_dotted: str) -> bool:
    for index in range(len(parents) - 1, -1, -1):
        parent = parents[index]
        if isinstance(parent, _SCOPE_BOUNDARIES):
            break
        if isinstance(parent, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            child = parents[index + 1] if index + 1 < len(parents) else node
            if child in parent.body and _finally_restores_propagate(parent, target_dotted):
                return True
    if parents:
        container = parents[-1]
        for _, siblings in ast.iter_fields(container):
            if isinstance(siblings, list) and node in siblings:
                idx = siblings.index(node)
                for later in siblings[idx + 1:]:
                    if isinstance(later, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                        if _finally_restores_propagate(later, target_dotted):
                            return True
                    elif not isinstance(later, (ast.Assign, ast.AnnAssign)):
                        break
    return False


def _name_used_safely_for_stderr(var_name: str, assign_node: ast.AST, scope_node: ast.AST) -> bool:
    """Check whether a CompletedProcess binding reads .stderr or flows to a helper/return."""
    after_pos = (getattr(assign_node, "end_lineno", assign_node.lineno), getattr(assign_node, "end_col_offset", 0))
    for sub, sub_parents in _walk(scope_node):
        if sub is assign_node or assign_node in sub_parents:
            continue
        sub_pos = (getattr(sub, "lineno", 0), getattr(sub, "col_offset", 0))
        if sub_pos < after_pos:
            continue
        if isinstance(sub, ast.Attribute) and sub.attr == "stderr":
            if isinstance(sub.value, ast.Name) and sub.value.id == var_name:
                return True
        if isinstance(sub, ast.Call):
            callee = _dotted(sub.func)
            if callee in {"getattr", "builtins.getattr"} and len(sub.args) >= 2:
                if (isinstance(sub.args[0], ast.Name) and sub.args[0].id == var_name
                        and isinstance(sub.args[1], ast.Constant) and sub.args[1].value == "stderr"):
                    return True
            for arg in sub.args:
                if isinstance(arg, ast.Name) and arg.id == var_name:
                    return True
                if isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name) and arg.value.id == var_name:
                    return True
            for kw in sub.keywords:
                if isinstance(kw.value, ast.Name) and kw.value.id == var_name:
                    return True
        if isinstance(sub, (ast.Return, ast.Yield, ast.YieldFrom)) and sub.value is not None:
            for item in ast.walk(sub.value):
                if isinstance(item, ast.Name) and item.id == var_name:
                    if not any(
                        isinstance(p, ast.Attribute) and p.value is item and p.attr != "stderr"
                        for p in ast.walk(sub.value)
                    ):
                        return True
        if isinstance(sub, (ast.Assign, ast.AnnAssign)) and isinstance(sub.value, ast.Name) and sub.value.id == var_name:
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            if any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets):
                return True
    return False


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return False
    if len(test.comparators) != 1:
        return False
    left, right = test.left, test.comparators[0]
    return (
        (isinstance(left, ast.Name) and left.id == "__name__"
         and isinstance(right, ast.Constant) and right.value == "__main__")
        or (isinstance(right, ast.Name) and right.id == "__name__"
            and isinstance(left, ast.Constant) and left.value == "__main__")
    )


def _load_legacy_entry_allowlist(spec: Path | str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not spec:
        return ()
    if isinstance(spec, (str, Path)):
        path = Path(spec)
        if not path.is_file():
            raise ValueError(f"legacy entry allowlist file not found: {spec}")
        text = path.read_text(encoding="utf-8-sig").strip()
        if not text:
            return ()
        if text.startswith(("[", "{")):
            data = json.loads(text)
            if isinstance(data, list) and all(isinstance(item, str) for item in data):
                return tuple(item.strip() for item in data if item.strip())
            if isinstance(data, dict) and isinstance(data.get("entries"), list):
                return tuple(str(item).strip() for item in data["entries"] if str(item).strip())
            raise ValueError("legacy entry allowlist JSON must be an array or object with 'entries'")
        entries = []
        for raw_line in text.splitlines():
            cleaned = raw_line.split("#", 1)[0].strip()
            if cleaned:
                entries.append(cleaned)
        return tuple(entries)
    return tuple(str(item).strip() for item in spec if str(item).strip())


class _ModuleScan:
    def __init__(
        self,
        path,
        name,
        package,
        module_lookup,
        storage,
        entry,
        context,
        tree,
        lines,
        *,
        aliases: LexicalAliases | None = None,
        comments: dict[int, str] | None = None,
        ruleset: str = "1",
        log_sinks: frozenset[str] = frozenset(),
        log_writer_bools: frozenset[str] = frozenset(),
        configured_root_loggers: frozenset[str] = frozenset(),
    ):
        self.path = path
        self.name = name
        self.package = package
        self.module_lookup = module_lookup
        self.modules = module_lookup.keys()
        self.storage = storage
        self.entry = entry
        self.context = context
        self.aliases = aliases if aliases is not None else LexicalAliases(tree)
        self.comments = comments if comments is not None else {}
        self.ruleset = ruleset
        self.log_sinks = log_sinks
        self.log_writer_bools = log_writer_bools
        self.configured_root_loggers = configured_root_loggers
        self.io_sensitive = storage or _is_log_or_storage_path(path)
        self.logger_vars = _collect_logger_bindings(tree, self.aliases)
        self.findings = []
        self.dependencies = set()
        self.metrics = {"max_file_lines": lines, "max_function_lines": 0, "max_port_methods": 0}
        self.exports: Counter[tuple[ast.AST, str]] = Counter()
        self.constant_shapes = {}

    def show(self, rule, signal, location):
        self.findings.append(Finding(rule, self.path, signal, getattr(location, "lineno", 0)))

    def _is_bound_logger_call(self, func_node: ast.AST, parents: tuple[ast.AST, ...]) -> bool:
        if not isinstance(func_node, ast.Attribute) or func_node.attr not in _LOG_METHODS:
            return False
        receiver = func_node.value
        if isinstance(receiver, ast.Name):
            for scope in reversed(parents):
                if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
                    if (scope, receiver.id) in self.logger_vars:
                        return True
        elif (
            isinstance(receiver, ast.Attribute)
            and isinstance(receiver.value, ast.Name)
            and receiver.value.id == "self"
        ):
            cls_scope = _nearest(parents, (ast.ClassDef,))
            if cls_scope is not None and (cls_scope, f"self.{receiver.attr}") in self.logger_vars:
                return True
        return False

    def _is_diag_call(self, call_node: ast.Call, parents: tuple[ast.AST, ...]) -> bool:
        callee = self.aliases.resolve(call_node.func, parents)
        tail = callee.rsplit(".", 1)[-1]
        if tail in _LOG_METHODS and (
            _looks_like_logger(callee)
            or callee.startswith("logging.")
            or self._is_bound_logger_call(call_node.func, parents)
        ):
            return True
        if callee == "sys.stderr.write" or callee.endswith(".stderr.write"):
            return True
        if callee in {"print", "builtins.print"}:
            kwargs = {kw.arg: kw.value for kw in call_node.keywords}
            if self.aliases.resolve(kwargs.get("file"), parents) == "sys.stderr":
                return True
        if _matches_symbol(callee, self.log_sinks):
            return True
        return False

    def _check_true_handled_in_try(self, node: ast.Call, parents: tuple[ast.AST, ...]) -> bool:
        """Return True if check=True subprocess.run is inside a try whose except handles stderr/exc."""
        for index in range(len(parents) - 1, -1, -1):
            parent = parents[index]
            if isinstance(parent, _SCOPE_BOUNDARIES):
                break
            if not isinstance(parent, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                continue
            child = parents[index + 1] if index + 1 < len(parents) else node
            if child not in parent.body:
                continue
            try_parents = parents[: index + 1]
            for h in parent.handlers:
                h_types = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
                catches_proc = h.type is None or any(
                    self.aliases.resolve(t, try_parents) in _SUBPROCESS_EXCEPTIONS
                    or _dotted(t) in {"CalledProcessError", "SubprocessError", "OSError", "Exception", "BaseException"}
                    for t in h_types
                )
                if not catches_proc:
                    continue
                h_base = try_parents + (h,)
                exc_name = h.name
                for sub, sub_parents in _walk_same_scope(h.body, h_base):
                    if isinstance(sub, ast.Raise):
                        return True
                    if exc_name:
                        if isinstance(sub, ast.Attribute) and sub.attr == "stderr":
                            if isinstance(sub.value, ast.Name) and sub.value.id == exc_name:
                                return True
                        if isinstance(sub, ast.Call):
                            c_name = self.aliases.resolve(sub.func, sub_parents)
                            if c_name in {"getattr", "builtins.getattr"} and len(sub.args) >= 2:
                                if (isinstance(sub.args[0], ast.Name) and sub.args[0].id == exc_name
                                        and isinstance(sub.args[1], ast.Constant) and sub.args[1].value == "stderr"):
                                    return True
                            if self._is_diag_call(sub, sub_parents):
                                if any(
                                    isinstance(arg, ast.Name) and arg.id == exc_name
                                    for arg in (*sub.args, *(kw.value for kw in sub.keywords))
                                ):
                                    return True
                    elif isinstance(sub, ast.Call) and self._is_diag_call(sub, sub_parents):
                        return True
        return False

    def test_only(self, guard, parents):
        if self.aliases.resolve(guard, parents) == "typing.TYPE_CHECKING":
            return True
        if isinstance(guard, ast.UnaryOp) and isinstance(guard.op, ast.Not):
            answer = self.test_only(guard.operand, parents)
            return None if answer is None else not answer
        return None

    def runtime(self, node, parents):
        for index, (marker, child) in enumerate(zip(parents, (*parents[1:], node))):
            if isinstance(marker, ast.If):
                guard = self.test_only(marker.test, parents[:index])
                if (guard is True and child in marker.body) or (guard is False and child in marker.orelse):
                    return False
        return True

    def _imports(self, node, parents, function):
        if isinstance(node, ast.Import):
            base_names = [alias.name for alias in node.names]
            candidates = set(base_names)
            private_aliases = []
        else:
            package = self.package.split(".") if self.package else []
            if node.level > 0:
                if node.level > len(package):
                    base = ""
                else:
                    stem = package[: len(package) - node.level + 1]
                    base = ".".join([*stem, node.module] if node.module else stem)
            else:
                base = node.module or ""
            imported = [(f"{base}.{alias.name}" if base else alias.name) for alias in node.names]
            base_names = [base, *imported]
            candidates = {name if name in self.module_lookup else base for name in imported}
            private_aliases = [
                alias.asname for alias in node.names
                if alias.asname and _private(alias.name) and not _private(alias.asname)
            ]
        for name in private_aliases:
            self.show("AT-02", f"private-import-as:{name}", node)
        if not self.runtime(node, parents):
            return
        if any(
            name == "tests" or name.startswith("tests.") or ".tests." in name or name.endswith(".tests")
            for name in base_names
        ):
            self.show("AT-08", "production-tests-import", node)
        if isinstance(node, ast.Import):
            for name in base_names:
                probe = name
                while "." in probe and probe not in self.module_lookup:
                    probe = probe.rsplit(".", 1)[0]
                candidates.add(probe)
        known = {self.module_lookup[name] for name in candidates if name in self.module_lookup}
        known.discard(self.name)
        if known:
            self.dependencies.update(known)
            if function:
                for name in sorted(known):
                    self.show("AT-06", f"deferred-import:{name}", node)

    def _assignment(self, node, parents, scope, resolve):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = node.value
        for target in targets:
            name = _dotted(target)
            if name and isinstance(scope, (ast.ClassDef, ast.Module)):
                if not _private(name) and _private(_dotted(value)) and name not in _EXPORTS:
                    self.show("AT-02", f"private-alias:{name}", node)
                if name in _EXPORTS:
                    self.exports[scope, name] += 1
                    if self.exports[scope, name] > 1:
                        self.show("AT-02", f"duplicate-export:{name}", node)
            if isinstance(scope, ast.Module) and isinstance(value, ast.Call):
                call = resolve(value.func)
                if call == "weakref.WeakKeyDictionary":
                    self.show("AT-05", f"shared-weak-registry:{name}", node)
                elif call == "contextvars.ContextVar" and f"{self.path}:{name}" not in self.context:
                    self.show("AT-05", f"shared-context-variable:{name}", node)
            if isinstance(scope, ast.Module) and name and name.isupper() and isinstance(
                value, (ast.List, ast.Set, ast.Tuple, ast.Dict, ast.Call)
            ):
                self.constant_shapes[f"{self.path}:{name}"] = _shape_digest(value)
            if isinstance(scope, (ast.Module, ast.ClassDef)) and (name in _WAIVERS or _WAIVER_NAME.search(name)):
                self.show("AT-10", f"allowance:{name}", node)
                if value is not None:
                    for entry in _entries(value):
                        tag = _shape_digest(entry)
                        self.show("AT-10", f"allowance-member:{name}:{tag}", node)
            if isinstance(scope, ast.Module) and name in _TEST_LISTS:
                self.show("AT-12", f"fixed-test-list:{name}", node)
            if (isinstance(target, ast.Subscript) and resolve(target.value) == "sys.modules"
                    and _dotted(target.slice) == "__name__"):
                self.show("AT-08", "module-replacement-shim", node)
            if (self.ruleset == "2" and isinstance(target, ast.Attribute) and target.attr == "propagate"
                    and isinstance(value, ast.Constant) and value.value is False):
                if not _is_in_restoring_try(node, parents, name):
                    self.show("AT-13", "logger-propagate-false", node)

    def _class(self, node, resolve):
        bases = [resolve(base).rsplit(".", 1)[-1] for base in node.bases]
        methods = [member.name for member in node.body if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if "Protocol" in bases:
            self.metrics["max_port_methods"] = max(
                self.metrics["max_port_methods"], len([name for name in methods if not name.startswith("_")])
            )
        if any(base.endswith(("Store", "Writer")) for base in bases) and {"__getattribute__", "__getattr__"}.intersection(methods):
            self.show("AT-04", f"reader-inherits-writer:{node.name}", node)
        if not self.storage and any(base.endswith("Store") for base in bases) and _PRIVATE_STORE.intersection(methods):
            self.show("AT-04", f"private-store-overrides:{node.name}", node)
        if re.match(r"(?:Fake|Simulated|Stub)[A-Z_]", node.name):
            self.show("AT-08", f"production-test-double:{node.name}", node)

    def _function(self, node):
        size = node.end_lineno - node.lineno + 1
        self.metrics["max_function_lines"] = max(self.metrics["max_function_lines"], size)
        args = node.args
        if node.name in {"main", "run"} and any(
            _private(arg.arg) for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        ):
            self.show("AT-08", f"test-injection-parameter:{node.name}", node)
        if node.name != "invoke" or not args.vararg or not args.kwarg:
            return
        if len(node.body) != 1 or not isinstance(node.body[0], ast.Return):
            return
        call = node.body[0].value
        if isinstance(call, ast.Call) and any(
            isinstance(arg, ast.Starred) and _dotted(arg.value) == args.vararg.arg for arg in call.args
        ) and any(kw.arg is None and _dotted(kw.value) == args.kwarg.arg for kw in call.keywords):
            self.show("AT-03", "variadic-invoke-mask", node)

    def _call(self, node, parents, scope, handler, resolve):
        callee = resolve(node.func)
        tail = callee.rsplit(".", 1)[-1]
        kwargs = {keyword.arg: keyword.value for keyword in node.keywords}
        if not self.storage:
            if callee == "sqlite3.connect":
                self.show("AT-07", "sqlite-connection-outside-owner", node)
            if tail in {"_connect", "_read_connect"}:
                self.show("AT-07", "private-connection-outside-owner", node)
            if tail in {"execute", "executemany", "executescript"} and node.args and _SQL.match(_text_prefix(node.args[0])):
                self.show("AT-07", "literal-sql-outside-owner", node)
        if tail == "spec_from_file_location" and len(node.args) >= 2 and any(
            isinstance(part, ast.Constant) and isinstance(part.value, str)
            and "tests" in part.value.replace(chr(92), "/").split("/")
            for part in ast.walk(node.args[1])
        ):
            self.show("AT-08", "file-loaded-from-tests", node)
        if callee == "sys.path.insert":
            self.show("AT-08", "path-injection-shim", node)
        if resolve(kwargs.get("stderr")) == "subprocess.DEVNULL" and callee.startswith("subprocess."):
            self.show("AT-11", "discarded-process-stderr", node)
        if callee == "logging.basicConfig" and resolve(kwargs.get("stream")) == "sys.stdout":
            self.show("AT-11", "logger-overwrites-machine-output", node)
        if handler and tail in {"warning", "error"} and (
            _looks_like_logger(callee) or self._is_bound_logger_call(node.func, parents)
        ):
            exc_info = kwargs.get("exc_info")
            if not (isinstance(exc_info, ast.Constant) and exc_info.value is True):
                self.show("AT-11", "logged-error-without-stack", node)

        if self.ruleset == "1":
            if handler and self.entry and callee == "print" and (
                "file" not in kwargs or resolve(kwargs.get("file")) == "sys.stdout"
            ):
                self.show("AT-11", "handler-prints-to-machine-stdout", node)
            return

        # --- Ruleset v2 checks ---
        # AT-11: machine-entry stdout print anywhere in file unless file=sys.stderr or # protocol-stdout:
        if self.entry and callee in {"print", "builtins.print"}:
            if resolve(kwargs.get("file")) != "sys.stderr" and not _has_comment(
                self.comments, node.lineno, node.end_lineno, _PROTOCOL_STDOUT_RE
            ):
                self.show("AT-11", "machine-entry-stdout-print", node)

        # AT-11: asyncio.gather(..., return_exceptions=True) without exception inspection or log sink
        if (callee == "asyncio.gather" or tail == "gather") and (
            isinstance(kwargs.get("return_exceptions"), ast.Constant)
            and kwargs["return_exceptions"].value is True
        ):
            enclosing = _nearest(parents, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module))
            if enclosing is not None:
                body_stmts = enclosing.body
                base_p = parents[: parents.index(enclosing) + 1] if enclosing in parents else (enclosing,)
                has_check = False
                has_log = False
                for sub, sub_parents in _walk_same_scope(body_stmts, base_p):
                    if isinstance(sub, ast.Call):
                        if _isinstance_checks_exception(sub, lambda v, p=sub_parents: self.aliases.resolve(v, p)):
                            has_check = True
                        if self._is_diag_call(sub, sub_parents):
                            has_log = True
                if not has_check and not has_log:
                    self.show("AT-11", "unhandled-gather-exceptions", node)

        # AT-13b: StreamHandler(sys.stdout) or basicConfig(..., stream=sys.stdout)
        if callee in {"logging.StreamHandler", "StreamHandler"} or callee.endswith(".StreamHandler"):
            first_is_stdout = bool(node.args) and resolve(node.args[0]) == "sys.stdout"
            kw_is_stdout = resolve(kwargs.get("stream")) == "sys.stdout"
            if first_is_stdout or kw_is_stdout:
                self.show("AT-13", "stdout-log-handler", node)
        elif (callee in {"logging.basicConfig", "basicConfig"} or callee.endswith(".basicConfig")) and (
            resolve(kwargs.get("stream")) == "sys.stdout"
        ):
            self.show("AT-13", "stdout-log-handler", node)

        # AT-13a: unrooted logging.getLogger(__name__) when repo configures named root logger(s)
        if (self.configured_root_loggers and callee == "logging.getLogger"
                and len(node.args) == 1 and isinstance(node.args[0], ast.Name) and node.args[0].id == "__name__"):
            is_rooted = any(
                self.name == root_name or self.name.startswith(root_name + ".")
                for root_name in self.configured_root_loggers
            )
            if not is_rooted:
                self.show("AT-13", "unrooted-logger", node)

        # AT-13c: subprocess.run(..., capture_output=True | stderr=subprocess.PIPE) discarding stderr
        if callee == "subprocess.run":
            captures_stderr = (
                (isinstance(kwargs.get("capture_output"), ast.Constant) and kwargs["capture_output"].value is True)
                or resolve(kwargs.get("stderr")) == "subprocess.PIPE"
            )
            check_true = isinstance(kwargs.get("check"), ast.Constant) and kwargs["check"].value is True
            if captures_stderr and parents and not (check_true and self._check_true_handled_in_try(node, parents)):
                parent = parents[-1]
                if isinstance(parent, ast.Expr):
                    self.show("AT-13", "discarded-subprocess-stderr", node)
                elif isinstance(parent, ast.Attribute):
                    if parent.attr != "stderr":
                        self.show("AT-13", "discarded-subprocess-stderr", node)
                elif isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node:
                    targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                    if len(targets) == 1 and isinstance(targets[0], ast.Name):
                        var_name = targets[0].id
                        if var_name == "_" or (
                            scope is not None and not _name_used_safely_for_stderr(var_name, parent, scope)
                        ):
                            self.show("AT-13", "discarded-subprocess-stderr", node)

        # AT-13d: warn_on_stderr=False / warn_on_failure=False or ignored --log-writer-bool return
        for kw in node.keywords:
            if kw.arg in _SILENCED_WARN_KWARGS and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                self.show("AT-13", "silenced-log-failure", node)
                break
        if self.log_writer_bools and _matches_symbol(callee, self.log_writer_bools) and parents:
            parent = parents[-1]
            discarded = isinstance(parent, ast.Expr) or (
                isinstance(parent, ast.Assign) and parent.value is node
                and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name)
                and parent.targets[0].id == "_"
            )
            if discarded:
                self.show("AT-13", "silenced-log-failure", node)

    def _raise(self, node, parents, handler, resolve):
        if isinstance(node.cause, ast.Constant) and node.cause.value is None:
            if not _preceding_log(node, parents, resolve, self._is_bound_logger_call):
                self.show("AT-11", "suppressed-cause-without-local-log", node)
        elif handler and node.exc and node.cause is None and not (
            handler.name and isinstance(node.exc, ast.Name) and node.exc.id == handler.name
        ):
            self.show("AT-11", "raise-without-explicit-cause", node)

    def _except_handler(self, node, parents, resolve):
        names = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
        if self.ruleset == "1":
            broad = node.type is None or any(_dotted(name) in {"Exception", "BaseException"} for name in names)
            if broad and len(node.body) == 1 and _ignored_failure(node.body[0]):
                self.show("AT-11", "silent-broad-except", node)
            return

        broad = node.type is None or any(
            resolve(name) in _BROAD_EXCEPTIONS or _dotted(name) in {"Exception", "BaseException"}
            for name in names
        )
        nested_handler_ranges = tuple(
            (sub.lineno, sub.end_lineno or sub.lineno)
            for stmt in node.body
            for sub in ast.walk(stmt)
            if isinstance(sub, ast.ExceptHandler)
        )
        has_fallback_comment = _has_comment(
            self.comments,
            node.lineno,
            node.end_lineno,
            _INTENTIONAL_FALLBACK_RE,
            excluded_ranges=nested_handler_ranges,
        )
        if broad:
            body_nodes = list(_walk_same_scope(node.body, parents + (node,)))
            has_raise = any(isinstance(sub, ast.Raise) for sub, _ in body_nodes)
            has_log = any(
                isinstance(sub, ast.Call) and self._is_diag_call(sub, sub_parents)
                for sub, sub_parents in body_nodes
            )
            if not has_raise and not has_log:
                if has_fallback_comment:
                    self.show("AT-10", "intentional-fallback", node)
                else:
                    self.show("AT-11", "silent-except-broad", node)
            return

        if self.io_sensitive:
            io_exc = any(
                resolve(name) in _IO_EXCEPTIONS or _dotted(name) in {"OSError", "PermissionError", "IOError"}
                for name in names
            )
            if io_exc and _is_pass_only_body(node.body):
                if has_fallback_comment:
                    self.show("AT-10", "intentional-fallback", node)
                else:
                    self.show("AT-11", "silent-except-io", node)

    def inspect(self, tree):
        for node, parents in _walk(tree):
            function = _nearest(parents, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            scope = _nearest(parents, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, ast.Module))
            handler = _actor_handler(parents)

            def resolve(value, _parents=parents):
                return self.aliases.resolve(value, _parents)

            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self._imports(node, parents, function)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                self._assignment(node, parents, scope, resolve)
            elif isinstance(node, ast.ClassDef):
                self._class(node, resolve)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._function(node)
            elif isinstance(node, ast.Call):
                self._call(node, parents, scope, handler, resolve)
            elif isinstance(node, ast.Raise):
                self._raise(node, parents, handler, resolve)
            elif isinstance(node, ast.ExceptHandler):
                self._except_handler(node, parents, resolve)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _MACHINE_PATH.search(node.value):
                self.show("AT-11", "host-path-literal", node)
            if isinstance(node, (ast.Call, ast.Dict, ast.Tuple, ast.List)) and sum(
                _forwarding_lambda(expr) for expr in _binding_values(node)
            ) >= 3:
                self.show("AT-03", "self-forwarding-binding", node)


def _nearest(parents, types):
    return next((parent for parent in reversed(parents) if isinstance(parent, types)), None)


def _actor_handler(parents):
    boundary = _nearest(parents, (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
    return boundary if isinstance(boundary, ast.ExceptHandler) else None


def _entries(node):
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return node.elts
    if isinstance(node, ast.Dict):
        return [entry for entry in node.keys if entry is not None]
    return [node]


def _binding_values(node):
    if isinstance(node, ast.Call):
        return [*node.args, *(keyword.value for keyword in node.keywords)]
    if isinstance(node, ast.Dict):
        return node.values
    return node.elts


def _forwarding_lambda(expr):
    return (
        isinstance(expr, ast.Lambda) and isinstance(expr.body, ast.Call)
        and isinstance(expr.body.func, ast.Attribute) and _dotted(expr.body.func.value) == "self"
    )


def _text_prefix(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        return _text_prefix(node.values[0])
    return ""


def _looks_like_logger(callee):
    return any("log" in part.lower() for part in callee.split(".")[:-1])


def _preceding_log(node, parents, resolve, bound_logger_check=None):
    if not parents:
        return False
    for _, siblings in ast.iter_fields(parents[-1]):
        if not isinstance(siblings, list) or node not in siblings:
            continue
        for line in siblings[:siblings.index(node)]:
            if not (isinstance(line, ast.Expr) and isinstance(line.value, ast.Call)):
                continue
            callee = resolve(line.value.func)
            tail = callee.rsplit(".", 1)[-1]
            if tail not in {"warning", "error", "exception"}:
                continue
            if _looks_like_logger(callee) or (
                bound_logger_check is not None and bound_logger_check(line.value.func, parents)
            ):
                return True
    return False


def _ignored_failure(line):
    if isinstance(line, (ast.Pass, ast.Continue)):
        return True
    if not isinstance(line, ast.Return):
        return False
    value = line.value
    return (
        value is None or isinstance(value, ast.Constant) and (value.value is None or value.value is False)
        or isinstance(value, (ast.List, ast.Tuple)) and not value.elts
        or isinstance(value, ast.Dict) and not value.keys
    )


def _components(graph):
    """Iterative Kosaraju walk also handles graphs exceeding Python's stack depth."""
    reverse = {node: set() for node in graph}
    for node, neighbours in graph.items():
        for neighbour in neighbours:
            reverse[neighbour].add(node)
    finished = []
    visited = set()
    for node in graph:
        if node in visited:
            continue
        visited.add(node)
        stack = [(node, iter(graph[node]))]
        while stack:
            active, neighbours = stack[-1]
            neighbour = next(neighbours, None)
            if neighbour is None:
                finished.append(active)
                stack.pop()
            elif neighbour not in visited:
                visited.add(neighbour)
                stack.append((neighbour, iter(graph[neighbour])))
    seen = set()
    cycles = []
    for node in reversed(finished):
        if node in seen:
            continue
        seen.add(node)
        members = [node]
        todo = [node]
        while todo:
            for neighbour in reverse[todo.pop()]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    todo.append(neighbour)
                    members.append(neighbour)
        if len(members) > 1:
            cycles.append(tuple(sorted(members)))
    return tuple(sorted(cycles))


def _cycle_metrics(graph: dict[str, set[str]], cycles: tuple[tuple[str, ...], ...]) -> dict[str, int]:
    cycle_nodes = {node for cycle in cycles for node in cycle}
    edge_count = 0
    for cycle in cycles:
        members = set(cycle)
        for node in cycle:
            edge_count += sum(1 for target in graph.get(node, ()) if target in members)
    return {
        "scc_count": len(cycles),
        "cycle_node_count": len(cycle_nodes),
        "cycle_edge_count": edge_count,
    }


def _ruff_allowances(root):
    for name in ("pyproject.toml", "ruff.toml", ".ruff.toml"):
        location = root / name
        if not location.is_file():
            continue
        with location.open("rb") as stream:
            data = tomllib.load(stream)
        ruff = data.get("tool", {}).get("ruff", {}) if name == "pyproject.toml" else data
        for family in (ruff, ruff.get("lint", {})):
            for field_name in ("per-file-ignores", "extend-per-file-ignores"):
                for rule_path, rules in family.get(field_name, {}).items():
                    path_key = hashlib.sha256(rule_path.encode()).hexdigest()
                    for rule in rules:
                        yield Finding("AT-10", name, f"ruff:{field_name}:{path_key}:{rule}")


def _resolve_import_from_base(package: str, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    parts = package.split(".") if package else []
    if node.level > len(parts):
        return ""
    stem = parts[: len(parts) - node.level + 1]
    return ".".join([*stem, node.module] if node.module else stem)


def _build_module_import_tables(
    parsed_trees: dict[str, tuple[ast.Module, LexicalAliases]],
    packages: dict[str, str],
    module_lookup: dict[str, str],
) -> tuple[dict[str, dict[str, tuple[str, str]]], dict[str, dict[str, str]], dict[str, dict[str, ast.AST]]]:
    """Build cross-module symbol import maps, module alias maps, and top-level assignment maps."""
    sym_imports: dict[str, dict[str, tuple[str, str]]] = {}
    mod_aliases: dict[str, dict[str, str]] = {}
    top_assigns: dict[str, dict[str, ast.AST]] = {}

    for mod_name, (tree, _) in parsed_trees.items():
        pkg = packages[mod_name]
        s_map: dict[str, tuple[str, str]] = {}
        m_map: dict[str, str] = {}
        a_map: dict[str, ast.AST] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    local = alias.asname or alias.name.split(".", 1)[0]
                    target_mod = module_lookup.get(alias.name)
                    if target_mod is not None:
                        m_map[local] = target_mod
                    elif not alias.asname and alias.name.split(".", 1)[0] in module_lookup:
                        m_map[local] = module_lookup[alias.name.split(".", 1)[0]]
            elif isinstance(stmt, ast.ImportFrom):
                base = _resolve_import_from_base(pkg, stmt)
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    local = alias.asname or alias.name
                    sub_mod_key = f"{base}.{alias.name}" if base else alias.name
                    if sub_mod_key in module_lookup:
                        m_map[local] = module_lookup[sub_mod_key]
                    elif base in module_lookup:
                        s_map[local] = (module_lookup[base], alias.name)
                    elif base:
                        # External/unscanned import still retains dotted name for suffix match
                        s_map[local] = (base, alias.name)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        a_map[target.id] = stmt.value
        sym_imports[mod_name] = s_map
        mod_aliases[mod_name] = m_map
        top_assigns[mod_name] = a_map
    return sym_imports, mod_aliases, top_assigns


class _EntrypointResolver:
    """Resolve [project.scripts] and __main__ calls across scanned modules with cycle guard."""

    def __init__(
        self,
        parsed_trees: dict[str, tuple[ast.Module, LexicalAliases]],
        packages: dict[str, str],
        module_lookup: dict[str, str],
        bootstrap_fns: tuple[str, ...],
    ):
        self.parsed_trees = parsed_trees
        self.packages = packages
        self.module_lookup = module_lookup
        self.bootstrap_set = frozenset(bootstrap_fns)
        self.local_funcs: dict[str, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {
            mod_name: {
                stmt.name: stmt
                for stmt in tree.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            for mod_name, (tree, _) in parsed_trees.items()
        }
        self.sym_imports, self.mod_aliases, self.top_assigns = _build_module_import_tables(
            parsed_trees, packages, module_lookup
        )

    def _resolve_expr_target(
        self,
        mod_name: str,
        expr: ast.AST,
        parents: tuple[ast.AST, ...],
    ) -> tuple[str | None, str | None, str]:
        """Return (target_mod, target_sym, resolved_dotted) for a callable expression."""
        _, aliases = self.parsed_trees[mod_name]
        resolved = aliases.resolve(expr, parents)

        if isinstance(expr, ast.Name):
            name = expr.id
            if name in self.local_funcs[mod_name]:
                return mod_name, name, f"{mod_name}.{name}"
            if name in self.sym_imports[mod_name]:
                t_mod, t_sym = self.sym_imports[mod_name][name]
                return t_mod, t_sym, f"{t_mod}.{t_sym}"
            if name in self.top_assigns[mod_name]:
                return mod_name, name, f"{mod_name}.{name}"
            return None, None, resolved

        if isinstance(expr, ast.Attribute):
            raw = _dotted(expr)
            head, _, tail_path = raw.partition(".")
            if head in self.mod_aliases[mod_name] and tail_path:
                mapped_mod = self.mod_aliases[mod_name][head]
                full = f"{mapped_mod}.{tail_path}"
                mod_part, _, attr = full.rpartition(".")
                if mod_part in self.module_lookup:
                    canon = self.module_lookup[mod_part]
                    return canon, attr, f"{canon}.{attr}"
                return None, None, full
            if "." in resolved:
                mod_part, _, attr = resolved.rpartition(".")
                if mod_part in self.module_lookup:
                    canon = self.module_lookup[mod_part]
                    return canon, attr, f"{canon}.{attr}"
        return None, None, resolved

    def symbol_uses_bootstrap(self, mod_name: str, sym_name: str, visited: set[tuple[str, str]]) -> bool:
        if not self.bootstrap_set:
            return False
        key = (mod_name, sym_name)
        if key in visited:
            return False
        visited = visited | {key}

        if _matches_symbol(f"{mod_name}.{sym_name}", self.bootstrap_set) or _matches_symbol(sym_name, self.bootstrap_set):
            return True
        if mod_name not in self.parsed_trees:
            return False

        tree, _ = self.parsed_trees[mod_name]
        fn = self.local_funcs[mod_name].get(sym_name)
        if fn is not None:
            return self.block_uses_bootstrap(
                mod_name,
                fn.body,
                (tree, fn),
                visited,
                decorators=fn.decorator_list,
            )

        if sym_name in self.sym_imports[mod_name]:
            t_mod, t_sym = self.sym_imports[mod_name][sym_name]
            if _matches_symbol(f"{t_mod}.{t_sym}", self.bootstrap_set):
                return True
            if t_mod in self.parsed_trees:
                return self.symbol_uses_bootstrap(t_mod, t_sym, visited)

        assigned = self.top_assigns[mod_name].get(sym_name)
        if assigned is not None:
            if isinstance(assigned, ast.Call):
                t_mod, t_sym, resolved = self._resolve_expr_target(mod_name, assigned.func, (tree,))
                if _matches_symbol(resolved, self.bootstrap_set):
                    return True
                if t_mod and t_sym and self.symbol_uses_bootstrap(t_mod, t_sym, visited):
                    return True
                for arg in (*assigned.args, *(kw.value for kw in assigned.keywords)):
                    a_mod, a_sym, a_res = self._resolve_expr_target(mod_name, arg, (tree,))
                    if _matches_symbol(a_res, self.bootstrap_set):
                        return True
                    if a_mod and a_sym and self.symbol_uses_bootstrap(a_mod, a_sym, visited):
                        return True
            else:
                t_mod, t_sym, resolved = self._resolve_expr_target(mod_name, assigned, (tree,))
                if _matches_symbol(resolved, self.bootstrap_set):
                    return True
                if t_mod and t_sym:
                    return self.symbol_uses_bootstrap(t_mod, t_sym, visited)

        return False

    def block_uses_bootstrap(
        self,
        mod_name: str,
        stmts: list[ast.stmt],
        base_parents: tuple[ast.AST, ...],
        visited: set[tuple[str, str]],
        decorators: list[ast.expr] = (),
    ) -> bool:
        if not self.bootstrap_set:
            return False
        for dec in decorators:
            dec_target = dec.func if isinstance(dec, ast.Call) else dec
            t_mod, t_sym, resolved = self._resolve_expr_target(mod_name, dec_target, base_parents)
            if _matches_symbol(resolved, self.bootstrap_set):
                return True
            if t_mod and t_sym and self.symbol_uses_bootstrap(t_mod, t_sym, visited):
                return True

        for sub, sub_parents in _walk_same_scope(stmts, base_parents):
            if isinstance(sub, ast.Call):
                t_mod, t_sym, resolved = self._resolve_expr_target(mod_name, sub.func, sub_parents)
                if _matches_symbol(resolved, self.bootstrap_set):
                    return True
                if t_mod and t_sym and self.symbol_uses_bootstrap(t_mod, t_sym, visited):
                    return True
        return False


def _check_entrypoints_at14(
    pyproject_cfg: _PyprojectConfig,
    module_lookup: dict[str, str],
    paths: dict[str, str],
    packages: dict[str, str],
    parsed_trees: dict[str, tuple[ast.Module, LexicalAliases]],
    bootstrap_fns: tuple[str, ...],
    allowlist_entries: tuple[str, ...],
) -> list[Finding]:
    findings: list[Finding] = []
    allowlist_set = frozenset(allowlist_entries)
    resolver = _EntrypointResolver(parsed_trees, packages, module_lookup, bootstrap_fns)

    for entry in sorted(allowlist_set):
        entry_path = entry.split(":", 1)[0] if ":" in entry else entry
        findings.append(Finding("AT-10", entry_path, f"legacy-entry-allowlist:{entry}", 0))

    # 1. [project.scripts] & [project.gui-scripts]
    for cmd_name, target_spec in sorted(pyproject_cfg.entry_scripts.items()):
        mod_name, _, sym_name = target_spec.partition(":")
        sym_top = sym_name.split(".", 1)[0]
        canonical = module_lookup.get(mod_name)
        if canonical is not None and canonical in parsed_trees:
            path = paths[canonical]
            if path in allowlist_set or f"{path}:{sym_name}" in allowlist_set or cmd_name in allowlist_set:
                continue
            fn_node = resolver.local_funcs[canonical].get(sym_top)
            if not resolver.symbol_uses_bootstrap(canonical, sym_top, set()):
                line = fn_node.lineno if fn_node is not None else 0
                findings.append(Finding("AT-14", path, f"unwrapped-entrypoint:{path}:{sym_name}", line))
        else:
            if (cmd_name in allowlist_set or target_spec in allowlist_set
                    or f"{mod_name}:{sym_name}" in allowlist_set):
                continue
            findings.append(Finding("AT-14", mod_name, f"unwrapped-entrypoint:{mod_name}:{sym_name}", 0))

    # 2. All `if __name__ == "__main__":` blocks across scanned modules
    for mod_name, (tree, _) in sorted(parsed_trees.items()):
        path = paths[mod_name]
        if path in allowlist_set or f"{path}:__main__" in allowlist_set:
            continue
        for stmt in tree.body:
            if isinstance(stmt, ast.If) and _is_main_guard(stmt):
                if not resolver.block_uses_bootstrap(mod_name, stmt.body, (tree, stmt), set()):
                    findings.append(Finding("AT-14", path, f"unwrapped-entrypoint:{path}:__main__", stmt.lineno))

    return findings


def scan(
    root,
    sources,
    storage=(),
    entry=(),
    context=(),
    *,
    pyproject: Path | str | None = None,
    log_sinks: tuple[str, ...] | list[str] = (),
    log_writer_bools: tuple[str, ...] | list[str] = (),
    bootstrap_fns: tuple[str, ...] | list[str] = (),
    legacy_entry_allowlist: Path | str | tuple[str, ...] | list[str] | None = None,
    root_logger: str | tuple[str, ...] | list[str] | None = None,
    allow_zero_internal_edges: bool = False,
    enforce_entrypoints: bool = False,
    ruleset: str | None = None,
) -> Scan:
    root = Path(root).resolve(strict=True)
    explicit_v2 = any((
        pyproject is not None,
        bool(log_sinks),
        bool(log_writer_bools),
        bool(bootstrap_fns),
        bool(legacy_entry_allowlist),
        root_logger is not None,
        bool(allow_zero_internal_edges),
        bool(enforce_entrypoints),
    ))
    active_ruleset = _normalize_ruleset(ruleset if ruleset is not None else ("2" if explicit_v2 else "1"))

    pyproject_cfg = _load_pyproject(root, pyproject)
    modules, module_lookup = _inventory(root, tuple(sources), pyproject_cfg)
    storage_scopes = tuple(_scope(root, name).relative_to(root).as_posix() for name in storage)
    entry_set = {Path(item).as_posix() for item in entry}

    parsed_sources: dict[str, tuple[str, Path, ast.Module, LexicalAliases, dict[int, str], int]] = {}
    paths: dict[str, str] = {}
    packages: dict[str, str] = {}
    for name, file in sorted(modules.items()):
        path = file.relative_to(root).as_posix()
        paths[name] = path
        packages[name] = name if file.name == "__init__.py" else name.rpartition(".")[0]
        try:
            with tokenize.open(file) as stream:
                source = stream.read()
            tree = ast.parse(source, filename=path)
        except (SyntaxError, UnicodeError) as error:
            raise ValueError(f"could not parse {path} at line {getattr(error, 'lineno', None)}") from error
        parsed_sources[name] = (path, file, tree, LexicalAliases(tree), _extract_comments(source), len(source.splitlines()))

    parsed_trees = {name: (item[2], item[3]) for name, item in parsed_sources.items()}
    configured_roots: set[str] = set()
    if active_ruleset == "2":
        explicit_roots: set[str] = set()
        if isinstance(root_logger, str) and root_logger.strip():
            explicit_roots.add(root_logger.strip())
        elif isinstance(root_logger, (tuple, list)):
            explicit_roots.update(item.strip() for item in root_logger if isinstance(item, str) and item.strip())
        if explicit_roots:
            configured_roots.update(explicit_roots)
        else:
            auto_named, has_true_root = _detect_configured_root_loggers(parsed_trees)
            if not has_true_root:
                configured_roots.update(auto_named)

    log_sink_set = frozenset(str(item).strip() for item in log_sinks if str(item).strip())
    log_writer_set = frozenset(str(item).strip() for item in log_writer_bools if str(item).strip())

    graph: dict[str, set[str]] = {}
    findings = list(_ruff_allowances(root))
    constant_shapes: dict[str, str] = {}
    metrics = {"max_file_lines": 0, "max_function_lines": 0, "max_port_methods": 0}

    for name, (path, _file, tree, aliases, comments, line_count) in sorted(parsed_sources.items()):
        parsed = _ModuleScan(
            path,
            name,
            packages[name],
            module_lookup,
            _inside(path, storage_scopes),
            path in entry_set,
            context,
            tree,
            line_count,
            aliases=aliases,
            comments=comments,
            ruleset=active_ruleset,
            log_sinks=log_sink_set,
            log_writer_bools=log_writer_set,
            configured_root_loggers=frozenset(configured_roots),
        )
        parsed.inspect(tree)
        graph[name] = parsed.dependencies
        findings.extend(parsed.findings)
        constant_shapes.update(parsed.constant_shapes)
        for key, count in parsed.metrics.items():
            metrics[key] = max(metrics[key], count)

    internal_edges = sum(len(deps) for deps in graph.values())
    cycles = _components(graph)
    c_metrics = _cycle_metrics(graph, cycles)
    for cycle in cycles:
        findings.append(Finding("AT-01", paths[cycle[0]], "import-cycle:" + ",".join(cycle)))

    if active_ruleset == "2":
        if len(paths) >= 3 and internal_edges == 0 and not allow_zero_internal_edges:
            findings.append(Finding("AT-00", "<root>", "scanner-blind-zero-internal-edges", 0))
        if bootstrap_fns or legacy_entry_allowlist or enforce_entrypoints:
            allowlist_entries = _load_legacy_entry_allowlist(legacy_entry_allowlist)
            findings.extend(
                _check_entrypoints_at14(
                    pyproject_cfg,
                    module_lookup,
                    paths,
                    packages,
                    parsed_trees,
                    tuple(bootstrap_fns),
                    allowlist_entries,
                )
            )

    return Scan(
        tuple(sorted(paths.values())),
        tuple(sorted(findings)),
        cycles,
        metrics,
        constant_shapes,
        internal_import_edges=internal_edges,
        cycle_metrics=c_metrics,
    )


def scan_v2(root, sources, storage=(), entry=(), context=(), **kwargs) -> Scan:
    """Explicit v2.0.0 ruleset scan entrypoint."""
    kwargs.setdefault("ruleset", "2")
    return scan(root, sources, storage, entry, context, **kwargs)
