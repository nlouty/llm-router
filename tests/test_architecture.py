"""Architecture guard (design doc §4.4 / §6.4): the dependency direction is
asserted from the AST so the layering cannot silently regress.

Allowed edges (design §2.2 rule 1):

    views / api  →  forwarding.{entrance, dispatch, proxy, attempt, rewrite, contexts}
                                 and services.* (facades / policies)
    forwarding.paths.*  →  forwarding.{shared, contexts, attempt}, repositories, observability, utils
    forwarding.* →  config, models, repositories, observability, utils, load, breaker  (leaf)
    repositories / route_algorithm / observability / utils / load / breaker  →  never ``services`` or ``api``

plus: nothing below ``views`` imports ``router.services.proxy`` (the facade)
except the paths' legacy test shims, and ``route_algorithm`` never imports
``forwarding`` beyond its leaf ``shared`` package.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent / "router"


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            # ``from a.b import c`` is recorded as ``a.b.c`` so a rule can
            # allow single names inside a package (``import a.b`` stays bare).
            names = [alias.name for alias in node.names if alias.name != "*"]
            if names:
                found.extend(f"{node.module}.{name}" for name in names)
            else:
                found.append(node.module)
    return found


def _py_files(*parts: str) -> list[Path]:
    base = ROOT.joinpath(*parts)
    return [p for p in base.rglob("*.py") if "__pycache__" not in p.parts]


def _violations(files: list[Path], predicate) -> list[str]:
    out = []
    for path in files:
        for module in _imports(path):
            if predicate(module):
                out.append(f"{path.relative_to(ROOT)} -> {module}")
    return out


FORBIDDEN_IN_LOWER_LAYERS = ("router.services", "router.api", "router.views")


@pytest.mark.parametrize(
    "layer",
    ["repositories", "route_algorithm", "observability", "utils"],
)
def test_lower_layers_never_import_services_or_api(layer):
    files = _py_files(layer)
    assert files, layer
    bad = _violations(files, lambda m: m == FORBIDDEN_IN_LOWER_LAYERS or m.startswith(FORBIDDEN_IN_LOWER_LAYERS))
    # ``route_algorithm.auto`` imports the forwarding domain helpers only (asserted separately).
    assert bad == [], "\n".join(bad)


def test_leaf_modules_never_import_services():
    files = [ROOT / "load.py", ROOT / "breaker.py"]
    bad = _violations(files, lambda m: m.startswith(FORBIDDEN_IN_LOWER_LAYERS))
    assert bad == [], "\n".join(bad)


KERNEL_MODULES = (
    "router.forwarding.dispatch",
    "router.forwarding.proxy",
    "router.forwarding.attempt",
    "router.forwarding.rewrite",
    "router.forwarding.contexts",
    "router.forwarding.paths",
)


def test_forwarding_domain_is_pure():
    """domain/* encodes rules only: contracts + stdlib/third-party, no Django,
    no I/O, no repositories, no transport."""
    files = _py_files("forwarding", "domain")
    assert files
    bad = _violations(
        files,
        lambda m: (m.startswith("router.")
                   and not (m.startswith("router.forwarding.contracts") or m.startswith("router.forwarding.domain")))
        or m.startswith("django"),
    )
    assert bad == [], "\n".join(bad)


def test_forwarding_transport_never_reaches_persistence_or_kernel():
    files = _py_files("forwarding", "transport")
    assert files
    bad = _violations(
        files,
        lambda m: m.startswith("router.repositories")
        or m == "router.forwarding.ledger"
        or m.startswith("router.forwarding.ledger.")
        or m.startswith(KERNEL_MODULES)
        or m.startswith("router.services")
        or m.startswith("router.api")
        or m.startswith("router.admission"),
    )
    assert bad == [], "\n".join(bad)


def test_forwarding_ledger_is_the_kernel_repository_gateway():
    """ledger.py is the only kernel module allowed to import repositories;
    it must not depend on transport or on the kernel modules above it."""
    ledger = ROOT / "forwarding" / "ledger.py"
    bad = _violations(
        [ledger],
        lambda m: m.startswith("router.forwarding.transport")
        or m.startswith(KERNEL_MODULES)
        or m.startswith("router.services")
        or m.startswith("router.api"),
    )
    assert bad == [], "\n".join(bad)
    kernel_files = [ROOT / "forwarding" / f"{n}.py" for n in ("attempt", "dispatch", "proxy", "rewrite", "contexts")]
    kernel_files += _py_files("forwarding", "paths")
    bad = _violations(kernel_files, lambda m: m.startswith("router.repositories"))
    assert bad == [], "\n".join(bad)


def test_route_algorithm_only_touches_the_forwarding_domain():
    files = _py_files("route_algorithm")
    bad = _violations(
        files,
        lambda m: m.startswith("router.forwarding.")
        and not (m.startswith("router.forwarding.contracts") or m.startswith("router.forwarding.domain")),
    )
    assert bad == [], "\n".join(bad)


def test_paths_never_import_the_facade_or_api():
    files = _py_files("forwarding", "paths")
    assert files
    def is_facade(m: str) -> bool:
        return m == "router.services.proxy" or m.startswith("router.services.proxy.")

    bad = _violations(files, lambda m: is_facade(m) or m.startswith("router.api"))
    assert bad == [], "\n".join(bad)


def test_forwarding_kernel_modules_do_not_import_api():
    files = [ROOT / "forwarding" / f"{name}.py" for name in ("dispatch", "proxy", "attempt", "rewrite", "contexts")]
    bad = _violations(files, lambda m: m.startswith("router.api"))
    assert bad == [], "\n".join(bad)


def test_views_is_a_thin_shell():
    """``views.proxy`` must only admit + forward: no ORM, no proxy internals."""
    source = (ROOT / "views.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    proxy_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "proxy")
    calls = {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(proxy_fn)
        if isinstance(node, ast.Call)
    }
    assert {"admit", "forward_admitted", "isinstance"} <= calls
    assert not any(name.startswith("objects") for name in calls)
    assert "RequestRepository" not in source and "ServerRepository" not in source


# --------------------------------------------------------------------------
# admission package (design: the whole pre-dispatch stage + identity)
# --------------------------------------------------------------------------

ADMISSION_FORBIDDEN_FORWARDING = (
    "router.forwarding.dispatch",
    "router.forwarding.proxy",
    "router.forwarding.attempt",
    "router.forwarding.rewrite",
    "router.forwarding.paths",
    "router.forwarding.facade",
)


def _is_proxy_facade(m: str) -> bool:
    return m == "router.services.proxy" or m.startswith("router.services.proxy.")


def test_admission_never_imports_the_forwarding_kernel_or_api():
    files = _py_files("admission")
    assert files
    bad = _violations(
        files,
        lambda m: m.startswith("router.api")
        # proxy_logging moves to observability/ in Phase C; until then the
        # gate's catch-all uses its request-context logger.
        or (m.startswith("router.services") and m != "router.services.proxy_logging" and not _is_proxy_facade(m))
        or m.startswith(ADMISSION_FORBIDDEN_FORWARDING)
        or _is_proxy_facade(m),
    )
    assert bad == [], "\n".join(bad)


def test_lower_layers_never_import_admission():
    files = _py_files("repositories") + _py_files("observability") + _py_files("utils") + _py_files("route_algorithm")
    files += [ROOT / "load.py", ROOT / "breaker.py"]
    bad = _violations(files, lambda m: m.startswith("router.admission"))
    assert bad == [], "\n".join(bad)
