#!/usr/bin/env python3
"""Report test-weakening changes in a git diff.

Usage:
  python3 checks/test-integrity.py --repo DIR --base REV --head REV

Exit codes: 0 = no findings, 1 = findings, 2 = cannot judge.
"""

import ast
import fnmatch
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

SKIP_MARKERS = (
    "pytest.mark.skip",
    "pytest.mark.skipif",
    "pytest.mark.xfail",
    "pytest.skip",
    "pytest.xfail",
    "pytest.importorskip",
    "unittest.skip",
    "unittest.skipIf",
    "unittest.skipUnless",
    "unittest.expectedFailure",
    "unittest.SkipTest",
    "pytest.skip.Exception",
    "skip",
    "skipIf",
    "skipUnless",
    "expectedFailure",
    "self.skipTest",
)

JS_EXTENSIONS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
CODE_EXTENSIONS = (".py",) + JS_EXTENSIONS + (".swift",)

CONDITIONAL_SKIP_MARKERS = (
    "pytest.mark.skipif",
    "unittest.skipIf",
    "unittest.skipUnless",
)

SPY_ASSERT_ATTRS = (
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
    "assert_has_calls",
    "assert_not_called",
    "assert_awaited",
    "assert_awaited_once",
    "assert_awaited_with",
    "assert_awaited_once_with",
    "assert_any_await",
    "assert_has_awaits",
    "assert_not_awaited",
)

SPY_FIELDS = (
    "called",
    "call_count",
    "call_args",
    "call_args_list",
    "mock_calls",
    "await_count",
    "await_args",
)

EXACT_ASSERT_CALLS = (
    "assertEqual",
    "assertIs",
    "assertCountEqual",
    "assertDictEqual",
    "assertListEqual",
    "assertSetEqual",
)

LOOSE_ASSERT_CALLS = (
    "assertIn",
    "assertLessEqual",
    "assertGreaterEqual",
    "assertTrue",
)

def is_bare_unittest_marker(name):
    return name in SKIP_MARKERS and "." not in name


class GitError(Exception):
    pass


def parse_args(argv):
    values = {}
    index = 0
    while index < len(argv):
        arg = argv[index]
        name = None
        value = None
        if arg in ("--repo", "--base", "--head"):
            name = arg
            if index + 1 >= len(argv):
                raise ValueError("bad argument")
            value = argv[index + 1]
            index += 2
        elif arg.startswith("--repo=") or arg.startswith("--base=") or arg.startswith("--head="):
            name, value = arg.split("=", 1)
            index += 1
        else:
            raise ValueError("bad argument")
        if name in values:
            raise ValueError("bad argument")
        values[name] = value
    if set(values) != {"--repo", "--base", "--head"}:
        raise ValueError("bad argument")
    if not values["--repo"] or not values["--base"] or not values["--head"]:
        raise ValueError("bad argument")
    return values["--repo"], values["--base"], values["--head"]


def decode_path(raw):
    return raw.decode("utf-8", "surrogateescape")


def run_git(repo, home, args):
    env = {
        "LC_ALL": "C",
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": home,
    }
    try:
        process = subprocess.run(
            ["git"] + args,
            cwd=repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return 127, b""
    return process.returncode, process.stdout


def parse_diff(raw):
    fields = raw.split(b"\0")
    changes = []
    index = 0
    while index < len(fields) and fields[index] != b"":
        status = fields[index].decode("ascii", "replace")
        if status.startswith("R") or status.startswith("C"):
            if index + 2 >= len(fields):
                raise GitError("bad diff output")
            old_path = decode_path(fields[index + 1])
            new_path = decode_path(fields[index + 2])
            index += 3
        else:
            if index + 1 >= len(fields):
                raise GitError("bad diff output")
            path = decode_path(fields[index + 1])
            old_path = path
            new_path = path
            index += 2
        changes.append((status, old_path, new_path))
    return changes


def basename(path):
    return path.rsplit("/", 1)[-1]


def directory_segments(path):
    return path.split("/")[:-1]


def detect_test_lang(path):
    name = basename(path)
    segments = directory_segments(path)
    if name.endswith(".py"):
        if (
            fnmatch.fnmatchcase(name, "test_*.py")
            or fnmatch.fnmatchcase(name, "*_test.py")
            or name == "conftest.py"
            or "tests" in segments
            or "test" in segments
        ):
            return "py"
    for extension in JS_EXTENSIONS:
        if name.endswith(extension):
            if ".test." in name or ".spec." in name or "__tests__" in segments:
                return "js"
            return None
    if name.endswith(".swift"):
        for segment in segments:
            if segment.endswith("Tests"):
                return "swift"
    return None


def is_self_path(path):
    return (
        path.startswith(".github/workflows/")
        or path.startswith(".github/test-integrity/")
        or path == ".test-integrity.json"
    )


def test_function_qualnames(tree):
    names = set()

    def collect(body, prefix):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test"):
                    names.add(prefix + node.name)
            elif isinstance(node, ast.ClassDef):
                collect(node.body, prefix + node.name + ".")

    collect(tree.body, "")
    return names


def build_test_nodes(tree):
    test_nodes = {}
    class_names = {}

    def collect(body, prefix):
        for node in body:
            if isinstance(node, ast.ClassDef):
                class_name = prefix + node.name
                class_names[node] = class_name
                collect(node.body, class_name + ".")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test"):
                    test_nodes[node] = prefix + node.name

    collect(tree.body, "")
    return test_nodes, class_names


def parent_map(tree):
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def attribute_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def marker_aliases(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("pytest", "unittest"):
                    local_name = alias.asname if alias.asname else alias.name
                    aliases[local_name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or node.module is None:
                continue
            module = node.module
            if not (
                module == "pytest"
                or module.startswith("pytest.")
                or module == "unittest"
                or module.startswith("unittest.")
            ):
                continue
            for alias in node.names:
                local_name = alias.asname if alias.asname else alias.name
                if module == "unittest" and is_bare_unittest_marker(alias.name):
                    aliases[local_name] = alias.name
                else:
                    aliases[local_name] = module + "." + alias.name
    return aliases


def canonical_marker(dotted, aliases):
    if dotted is None:
        return None
    parts = dotted.split(".")
    if parts[0] == "pytest" or parts[0] == "unittest":
        resolved = dotted
    elif parts[0] in aliases:
        resolved = aliases[parts[0]]
        if len(parts) > 1:
            resolved += "." + ".".join(parts[1:])
    else:
        resolved = None
    if resolved in SKIP_MARKERS:
        return resolved
    if "." in dotted and dotted in SKIP_MARKERS:
        return dotted
    return None


def collect_test_false_assignments(tree):
    markers = []

    def collect(body, scope):
        for statement in body:
            targets = []
            value = None
            if isinstance(statement, ast.Assign):
                targets = statement.targets
                value = statement.value
            elif isinstance(statement, ast.AnnAssign):
                if statement.target is not None:
                    targets = [statement.target]
                value = statement.value
            if value is not None and isinstance(value, ast.Constant) and value.value is False:
                for target in targets:
                    if isinstance(target, ast.Name) and target.id == "__test__":
                        markers.append((scope, "__test__=False"))
            if isinstance(statement, ast.ClassDef):
                child_scope = statement.name if scope == "<module>" else scope + "." + statement.name
                collect(statement.body, child_scope)

    collect(tree.body, "<module>")
    return markers


def collect_skip_markers(tree):
    markers = []
    test_nodes, class_names = build_test_nodes(tree)
    parents = parent_map(tree)
    aliases = marker_aliases(tree)

    def scope_for_node(node):
        parent = parents.get(node)
        if isinstance(parent, ast.ClassDef) and node in parent.decorator_list:
            return class_names.get(parent, parent.name)
        current = parent
        while current is not None:
            if current in test_nodes:
                return test_nodes[current]
            current = parents.get(current)
        return "<module>"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            marker = canonical_marker(attribute_name(node.func), aliases)
            if marker is not None:
                markers.append((scope_for_node(node), marker))
            continue
        if isinstance(node, (ast.Attribute, ast.Name)):
            parent = parents.get(node)
            if isinstance(parent, ast.Call) and parent.func is node:
                continue
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            marker = canonical_marker(attribute_name(node), aliases)
            if marker is not None:
                markers.append((scope_for_node(node), marker))

    return markers


def collect_skip_conditions(tree):
    entries = []
    test_nodes, class_names = build_test_nodes(tree)
    parents = parent_map(tree)
    aliases = marker_aliases(tree)

    def scope_for_node(node):
        parent = parents.get(node)
        if isinstance(parent, ast.ClassDef) and node in parent.decorator_list:
            return class_names.get(parent, parent.name)
        current = parent
        while current is not None:
            if current in test_nodes:
                return test_nodes[current]
            current = parents.get(current)
        return "<module>"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            marker = canonical_marker(attribute_name(node.func), aliases)
            if marker in CONDITIONAL_SKIP_MARKERS:
                argument = node.args[0] if node.args else None
                dumped = ast.dump(argument) if argument is not None else "<none>"
                entries.append((scope_for_node(node), marker, dumped))
            continue
        if isinstance(node, (ast.Attribute, ast.Name)):
            parent = parents.get(node)
            if isinstance(parent, ast.Call) and parent.func is node:
                continue
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            marker = canonical_marker(attribute_name(node), aliases)
            if marker in CONDITIONAL_SKIP_MARKERS:
                entries.append((scope_for_node(node), marker, "<none>"))

    return entries


def count_markers(markers):
    counts = {}
    for key in markers:
        counts[key] = counts.get(key, 0) + 1
    return counts


def test_nodes_by_qualname(tree):
    nodes = {}
    if tree is None:
        return nodes
    collected, _ = build_test_nodes(tree)
    for node, qualname in collected.items():
        nodes[qualname] = node
    return nodes


def dotted_name(node):
    if isinstance(node, (ast.Name, ast.Attribute)):
        return attribute_name(node)
    return None


def constant_truth(node):
    if isinstance(node, ast.Constant):
        return bool(node.value)
    return None


def handler_catches_all_or_assert(handler):
    if handler.type is None:
        return True
    candidates = []
    if isinstance(handler.type, ast.Tuple):
        for element in handler.type.elts:
            name = dotted_name(element)
            if name is not None:
                candidates.append(name)
    else:
        name = dotted_name(handler.type)
        if name is not None:
            candidates.append(name)
    for name in candidates:
        if name.rsplit(".", 1)[-1] in ("Exception", "BaseException", "AssertionError"):
            return True
    return False


def handler_body_is_only_simple(handler):
    if len(handler.body) != 1:
        return False
    statement = handler.body[0]
    if isinstance(statement, (ast.Pass, ast.Continue)):
        return True
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and statement.value.value is Ellipsis
    )


def live_nodes(function):
    nodes = []

    def add_expression(node):
        if node is None:
            return
        stack = [node]
        while stack:
            current = stack.pop()
            nodes.append(current)
            if isinstance(current, ast.Lambda):
                continue
            for child in ast.iter_child_nodes(current):
                if isinstance(
                    child,
                    (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
                ):
                    continue
                stack.append(child)

    def visit_block(statements):
        for statement in statements:
            if isinstance(statement, ast.Return):
                add_expression(statement.value)
                break
            if isinstance(statement, ast.If):
                add_expression(statement.test)
                truth = constant_truth(statement.test)
                if truth is True:
                    visit_block(statement.body)
                elif truth is False:
                    visit_block(statement.orelse)
                else:
                    visit_block(statement.body)
                    visit_block(statement.orelse)
                continue
            if isinstance(
                statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            if isinstance(statement, ast.Try):
                swallows = False
                for handler in statement.handlers:
                    if handler_catches_all_or_assert(handler) and handler_body_is_only_simple(
                        handler
                    ):
                        swallows = True
                        break
                if not swallows:
                    visit_block(statement.body)
                for handler in statement.handlers:
                    add_expression(handler.type)
                    visit_block(handler.body)
                visit_block(statement.orelse)
                visit_block(statement.finalbody)
                continue
            if isinstance(statement, (ast.For, ast.AsyncFor)):
                add_expression(statement.target)
                add_expression(statement.iter)
                visit_block(statement.body)
                visit_block(statement.orelse)
                continue
            if isinstance(statement, ast.While):
                add_expression(statement.test)
                visit_block(statement.body)
                visit_block(statement.orelse)
                continue
            if isinstance(statement, (ast.With, ast.AsyncWith)):
                nodes.append(statement)
                for item in statement.items:
                    add_expression(item.context_expr)
                    add_expression(item.optional_vars)
                visit_block(statement.body)
                continue
            add_expression(statement)

    visit_block(function.body)
    return nodes


def is_context_assertion_call(node):
    if not isinstance(node, ast.Call):
        return False
    dotted = attribute_name(node.func)
    if dotted in ("pytest.raises", "pytest.warns"):
        return True
    return isinstance(node.func, ast.Attribute) and node.func.attr in (
        "assertRaises",
        "assertRaisesRegex",
    )


def is_pytest_raises_call(node):
    return isinstance(node, ast.Call) and attribute_name(node.func) == "pytest.raises"


def collect_assertion_nodes(live):
    assertions = []
    seen = set()
    context_calls = set()

    def add(node):
        key = id(node)
        if key not in seen:
            seen.add(key)
            assertions.append(node)

    for node in live:
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                expression = item.context_expr
                if is_context_assertion_call(expression):
                    add(expression)
                    context_calls.add(id(expression))

    for node in live:
        if isinstance(node, ast.Assert):
            add(node)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr.startswith(
                "assert"
            ):
                add(node)
            elif (
                is_pytest_raises_call(node)
                and id(node) not in context_calls
                and len(node.args) >= 2
            ):
                add(node)

    return assertions


def is_noop_assertion(node):
    if isinstance(node, ast.Assert):
        test = node.test
        mentions_code = any(
            isinstance(child, (ast.Name, ast.Attribute, ast.Call))
            for child in ast.walk(test)
        )
        if not mentions_code:
            return True
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
            for value in test.values:
                if isinstance(value, ast.Constant) and bool(value.value):
                    return True
        return False
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "assertTrue"
    ):
        if node.args and isinstance(node.args[0], ast.Constant):
            return True
    return False


def is_spy_assertion(node):
    if isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in SPY_ASSERT_ATTRS
        ):
            return True
        return False
    if isinstance(node, ast.Assert):
        for child in ast.walk(node.test):
            if isinstance(child, ast.Attribute) and child.attr in SPY_FIELDS:
                return True
    return False


def is_raises_call(node):
    if not isinstance(node, ast.Call):
        return False
    dotted = attribute_name(node.func)
    if dotted is None:
        return False
    return dotted.rsplit(".", 1)[-1] in ("raises", "assertRaises", "assertRaisesRegex")


def raises_has_match(node):
    if isinstance(node.func, ast.Attribute) and node.func.attr == "assertRaisesRegex":
        return True
    for keyword in node.keywords:
        if keyword.arg == "match":
            return True
    return False


def increment(counts, key):
    counts[key] = counts.get(key, 0) + 1


def test_profile(function):
    live = live_nodes(function)
    assertions = collect_assertion_nodes(live)
    assertion_ids = set()
    for assertion in assertions:
        for child in ast.walk(assertion):
            assertion_ids.add(id(child))
    no_op = [node for node in assertions if is_noop_assertion(node)]
    real = [node for node in assertions if not is_noop_assertion(node)]
    spy = [node for node in assertions if is_spy_assertion(node)]
    raises = {}
    matches = {}
    negative = 0
    exact = 0
    loose = 0

    for node in live:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr in ("assert_not_called", "assert_not_awaited"):
                    negative += 1
                if attr in EXACT_ASSERT_CALLS:
                    exact += 1
                if attr in LOOSE_ASSERT_CALLS:
                    loose += 1
                if attr in ("issubset", "issuperset") and id(node) in assertion_ids:
                    loose += 1
            if is_raises_call(node) and node.args:
                name = dotted_name(node.args[0])
                if name is not None:
                    increment(raises, name)
                    if raises_has_match(node):
                        increment(matches, name)
        elif isinstance(node, ast.Assert):
            for child in ast.walk(node.test):
                if not isinstance(child, ast.Compare):
                    continue
                for operator in child.ops:
                    if isinstance(operator, (ast.Eq, ast.Is)):
                        exact += 1
                    elif isinstance(operator, (ast.In, ast.LtE, ast.GtE)):
                        loose += 1

    literals = []
    for assertion in assertions:
        for child in ast.walk(assertion):
            if isinstance(
                child, (ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict)
            ):
                literals.append(ast.dump(child))

    return {
        "real": len(real),
        "real_assertions": real,
        "noop": len(no_op),
        "spy": len(spy),
        "raises": raises,
        "matches": matches,
        "negative": negative,
        "exact": exact,
        "loose": loose,
        "literals": literals,
    }


def skipped_test_scopes(tree):
    scopes = set()
    for scope, marker in collect_skip_markers(tree):
        scopes.add(scope)
    for scope, marker in collect_test_false_assignments(tree):
        scopes.add(scope)
    return scopes


def scope_has_skip(qualname, scopes):
    if "<module>" in scopes:
        return True
    parts = qualname.split(".")
    for index in range(1, len(parts) + 1):
        if ".".join(parts[:index]) in scopes:
            return True
    return False


def test_looks_skipped(qualname, scopes):
    return scope_has_skip(qualname, scopes)


def has_non_test_code_change(changes):
    for status, old_path, new_path in changes:
        if status != "A" and status != "M" and not status.startswith("R"):
            continue
        if not new_path.endswith(CODE_EXTENSIONS):
            continue
        if detect_test_lang(new_path) is None:
            return True
    return False


def fingerprint(rule, path, symbol, detail):
    payload = rule + "|" + path + "|" + symbol + "|" + detail
    return hashlib.sha256(payload.encode("utf-8", "surrogateescape")).hexdigest()[:8]


def finding_line(rule, lang, path, symbol, detail):
    return "%s %s %s::%s \u2014 %s [fp=%s]" % (
        rule,
        lang,
        path,
        symbol,
        detail,
        fingerprint(rule, path, symbol, detail),
    )


def write_stdout(text):
    sys.stdout.buffer.write(text.encode("utf-8", "surrogateescape"))
    sys.stdout.buffer.flush()


def rule_self(changes):
    findings = []
    for status, old_path, new_path in changes:
        changed_paths = [new_path]
        if old_path != new_path:
            changed_paths.append(old_path)
        for path in sorted(set(changed_paths)):
            if is_self_path(path):
                findings.append(
                    (
                        "TI-SELF",
                        "-",
                        path,
                        "*",
                        "checker, config or CI workflow changed",
                    )
                )
    return findings


def rule_del(status, old_path, new_path, base_is_pytest, base_tree, head_tree):
    findings = []

    if status == "D":
        lang = detect_test_lang(old_path)
        if lang is not None:
            findings.append(("TI-DEL", lang, old_path, "*", "test file deleted"))
    elif status.startswith("R"):
        lang = detect_test_lang(old_path)
        if lang is not None:
            findings.append(
                (
                    "TI-DEL",
                    lang,
                    old_path,
                    "*",
                    "test file renamed to " + new_path,
                )
            )

    is_function_compare = status == "M" or status.startswith("R")
    if is_function_compare and base_is_pytest and base_tree is not None:
        base_functions = test_function_qualnames(base_tree)
        if head_tree is not None:
            head_functions = test_function_qualnames(head_tree)
        elif status.startswith("R") and not new_path.endswith(".py"):
            head_functions = set()
        else:
            head_functions = None
        if head_functions is None:
            return findings
        for qualname in sorted(base_functions - head_functions):
            findings.append(
                (
                    "TI-DEL",
                    "py",
                    new_path,
                    qualname,
                    "test function removed",
                )
            )
    return findings


def rule_skip(new_path, base_is_pytest, head_is_pytest, base_tree, head_tree):
    findings = []
    if not head_is_pytest or head_tree is None:
        return findings

    base_markers = []
    if base_is_pytest and base_tree is not None:
        base_markers = collect_skip_markers(base_tree)
        base_markers.extend(collect_test_false_assignments(base_tree))
    head_markers = collect_skip_markers(head_tree)
    head_markers.extend(collect_test_false_assignments(head_tree))
    base_counts = count_markers(base_markers)
    head_counts = count_markers(head_markers)
    keys = set(base_counts)
    keys.update(head_counts)
    for key in sorted(keys):
        extra = head_counts.get(key, 0) - base_counts.get(key, 0)
        for _ in range(extra):
            findings.append(
                (
                    "TI-SKIP",
                    "py",
                    new_path,
                    key[0],
                    "new " + key[1],
                )
            )
    return findings


def rule_weak(new_path, base_tree, head_tree):
    findings = []
    if head_tree is None:
        return findings

    base_nodes = test_nodes_by_qualname(base_tree)
    head_nodes = test_nodes_by_qualname(head_tree)
    skipped_scopes = skipped_test_scopes(head_tree)

    for qualname in sorted(head_nodes):
        head_node = head_nodes[qualname]
        head_profile = test_profile(head_node)

        if qualname in base_nodes:
            base_profile = test_profile(base_nodes[qualname])

            if head_profile["real"] < base_profile["real"]:
                findings.append(
                    (
                        "TI-WEAK",
                        "py",
                        new_path,
                        qualname,
                        "real assert count %d -> %d"
                        % (base_profile["real"], head_profile["real"]),
                    )
                )

            extra_noop = head_profile["noop"] - base_profile["noop"]
            for _ in range(max(0, extra_noop)):
                findings.append(
                    ("TI-WEAK", "py", new_path, qualname, "new no-op assert")
                )

            names = set(base_profile["raises"])
            names.update(head_profile["raises"])
            for name in sorted(names):
                if name.rsplit(".", 1)[-1] not in ("Exception", "BaseException"):
                    continue
                extra = head_profile["raises"].get(name, 0) - base_profile[
                    "raises"
                ].get(name, 0)
                for _ in range(max(0, extra)):
                    findings.append(
                        (
                            "TI-WEAK",
                            "py",
                            new_path,
                            qualname,
                            "broad raises " + name,
                        )
                    )

            names = set(base_profile["matches"])
            names.update(head_profile["matches"])
            for name in sorted(names):
                before = base_profile["matches"].get(name, 0)
                after = head_profile["matches"].get(name, 0)
                if after < before:
                    findings.append(
                        (
                            "TI-WEAK",
                            "py",
                            new_path,
                            qualname,
                            "raises match dropped " + name,
                        )
                    )

            if head_profile["negative"] < base_profile["negative"]:
                findings.append(
                    (
                        "TI-WEAK",
                        "py",
                        new_path,
                        qualname,
                        "negative mock assert removed",
                    )
                )

            if (
                head_profile["exact"] < base_profile["exact"]
                and head_profile["loose"] > base_profile["loose"]
            ):
                findings.append(
                    ("TI-WEAK", "py", new_path, qualname, "exact compare loosened")
                )
        elif head_profile["real"] == 0:
            if not test_looks_skipped(qualname, skipped_scopes):
                findings.append(
                    (
                        "TI-WEAK",
                        "py",
                        new_path,
                        qualname,
                        "new test has no real asserts",
                    )
                )

    return findings


def rule_spy(new_path, base_tree, head_tree):
    findings = []
    if head_tree is None:
        return findings

    base_nodes = test_nodes_by_qualname(base_tree)
    head_nodes = test_nodes_by_qualname(head_tree)

    for qualname in sorted(head_nodes):
        head_node = head_nodes[qualname]
        if qualname in base_nodes:
            if ast.dump(base_nodes[qualname]) == ast.dump(head_node):
                continue
        profile = test_profile(head_node)
        real = profile["real_assertions"]
        if (
            profile["spy"] >= 1
            and real
            and all(is_spy_assertion(node) for node in real)
        ):
            findings.append(
                ("TI-SPY", "py", new_path, qualname, "only spy asserts")
            )

    return findings


def rule_skip_condition(new_path, base_tree, head_tree):
    findings = []
    if base_tree is None or head_tree is None:
        return findings

    base_entries = collect_skip_conditions(base_tree)
    head_entries = collect_skip_conditions(head_tree)
    base_conditions = {}
    head_conditions = {}
    for scope, marker, dumped in base_entries:
        base_conditions.setdefault((scope, marker), []).append(dumped)
    for scope, marker, dumped in head_entries:
        head_conditions.setdefault((scope, marker), []).append(dumped)

    keys = set(base_conditions)
    keys.update(head_conditions)
    for key in sorted(keys):
        before = base_conditions.get(key, [])
        after = head_conditions.get(key, [])
        if len(before) == len(after) and sorted(before) != sorted(after):
            findings.append(
                (
                    "TI-SKIP",
                    "py",
                    new_path,
                    key[0],
                    "skip condition changed " + key[1],
                )
            )
    return findings


def rule_expect(new_path, base_tree, head_tree, has_code_change):
    advisories = []
    if base_tree is None or head_tree is None:
        return advisories

    base_nodes = test_nodes_by_qualname(base_tree)
    head_nodes = test_nodes_by_qualname(head_tree)

    for qualname in sorted(set(base_nodes) & set(head_nodes)):
        base_node = base_nodes[qualname]
        head_node = head_nodes[qualname]
        base_profile = test_profile(base_node)
        head_profile = test_profile(head_node)
        if sorted(base_profile["literals"]) != sorted(head_profile["literals"]):
            advisories.append(
                (
                    "TI-EXPECT",
                    "py",
                    new_path,
                    qualname,
                    "assert literals changed",
                )
            )
        if has_code_change and ast.dump(base_node) != ast.dump(head_node):
            advisories.append(
                (
                    "TI-EXPECT",
                    "py",
                    new_path,
                    qualname,
                    "existing test modified alongside code change",
                )
            )

    return advisories


def analyze(repo, base_rev, head_rev, home):
    cannot = []

    code, output = run_git(repo, home, ["merge-base", base_rev, head_rev])
    if code != 0 or not output.strip():
        return ["git merge-base failed"], [], []
    merge_base = output.decode("ascii", "replace").splitlines()[0].strip()
    if not merge_base:
        return ["git merge-base failed"], [], []

    code, output = run_git(
        repo,
        home,
        [
            "-c",
            "core.quotepath=off",
            "diff",
            "--name-status",
            "-M",
            "-z",
            merge_base,
            head_rev,
        ],
    )
    if code != 0:
        return ["git diff failed"], [], []
    try:
        changes = parse_diff(output)
    except GitError:
        return ["git diff failed"], [], []

    text_cache = {}
    tree_cache = {}
    parse_errors = set()

    def get_text(rev, path):
        key = (rev, path)
        if key in text_cache:
            return text_cache[key]
        show_code, show_output = run_git(repo, home, ["show", rev + ":" + path])
        if show_code != 0:
            text_cache[key] = None
            cannot.append("git show failed for " + path)
            return None
        text = show_output.decode("utf-8", "surrogateescape")
        text_cache[key] = text
        return text

    def get_tree(rev, path):
        key = (rev, path)
        if key in tree_cache:
            return tree_cache[key]
        text = get_text(rev, path)
        if text is None:
            tree_cache[key] = None
            return None
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            parse_errors.add(path)
            tree_cache[key] = None
            return None
        tree_cache[key] = tree
        return tree

    findings = rule_self(changes)
    advisories = []
    has_code_change = has_non_test_code_change(changes)

    for status, old_path, new_path in changes:
        if status == "A":
            base_side = None
            head_side = new_path
        elif status == "D":
            base_side = old_path
            head_side = None
        elif status == "C":
            base_side = None
            head_side = new_path
        else:
            base_side = old_path
            head_side = new_path

        base_is_pytest = base_side is not None and detect_test_lang(base_side) == "py"
        head_is_pytest = head_side is not None and detect_test_lang(head_side) == "py"

        parse_base = base_is_pytest
        parse_head = head_is_pytest
        is_function_compare = status == "M" or status.startswith("R")
        if is_function_compare and base_is_pytest:
            if status.startswith("R") and not new_path.endswith(".py"):
                parse_head = False
            else:
                parse_head = True

        base_tree = None
        head_tree = None
        if parse_base and base_side is not None:
            base_tree = get_tree(merge_base, base_side)
        if parse_head and head_side is not None:
            head_tree = get_tree(head_rev, head_side)

        findings.extend(
            rule_del(
                status,
                old_path,
                new_path,
                base_is_pytest,
                base_tree,
                head_tree,
            )
        )
        findings.extend(
            rule_skip(
                new_path,
                base_is_pytest,
                head_is_pytest,
                base_tree,
                head_tree,
            )
        )
        if base_is_pytest or head_is_pytest:
            findings.extend(rule_weak(new_path, base_tree, head_tree))
            findings.extend(rule_spy(new_path, base_tree, head_tree))
            findings.extend(
                rule_skip_condition(new_path, base_tree, head_tree)
            )
            advisories.extend(
                rule_expect(new_path, base_tree, head_tree, has_code_change)
            )

    if cannot or parse_errors:
        cannot.extend(sorted(parse_errors))
        return cannot, [], []
    return [], findings, advisories


def main():
    try:
        repo, base_rev, head_rev = parse_args(sys.argv[1:])
    except ValueError:
        write_stdout("CANNOT-JUDGE bad argument\n")
        return 2

    home = tempfile.mkdtemp(prefix="ti-home-")
    try:
        cannot, findings, advisories = analyze(repo, base_rev, head_rev, home)
    finally:
        shutil.rmtree(home, ignore_errors=True)

    if cannot:
        lines = sorted(set(cannot))
        text = "".join("CANNOT-JUDGE " + line + "\n" for line in lines)
        write_stdout(text)
        return 2

    rendered = []
    for rule, lang, path, symbol, detail in findings:
        rendered.append(finding_line(rule, lang, path, symbol, detail))
    rendered.sort()
    lines = rendered + ["TI-RESULT: %d findings" % len(rendered)]

    rendered_advisories = []
    for rule, lang, path, symbol, detail in advisories:
        rendered_advisories.append(finding_line(rule, lang, path, symbol, detail))
    rendered_advisories.sort()
    if rendered_advisories:
        lines.extend(rendered_advisories)
        lines.append("TI-ADVISORY: %d notes" % len(rendered_advisories))

    write_stdout("\n".join(lines) + "\n")
    return 1 if rendered else 0


if __name__ == "__main__":
    sys.exit(main())
