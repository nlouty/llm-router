"""Architecture guard (design doc §4.4 / §6.4): the dependency direction is
asserted from the AST so the layering cannot silently regress.

Allowed edges (design §2.2 rule 1):

    views  →  admission, forwarding.facade (the kernel's public facade)
    api    →  admission (checks / cmdb), repositories, models, governance, reporting, utils, observability
    forwarding.paths.*  →  forwarding.{shared, contexts, attempt}, repositories, observability, utils
    forwarding.* →  config, models, repositories, observability, utils, load, governance  (leaf)
    governance/  →  config, models, repositories, observability, route_algorithm, utils  (leaf)
    repositories / route_algorithm / observability / utils / load  →  never ``services``, ``api``,
                                 ``admission`` or ``governance``

plus: nothing below ``views`` imports the facade (``router.forwarding.facade``),
``route_algorithm`` never imports ``forwarding`` beyond its leaf ``shared``
package, and the retired ``router/services/`` package stays gone.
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

# The facade's home; the lower layers and the paths never import it.
FACADE_MODULES = ("router.forwarding.facade",)


def _is_facade_module(m: str) -> bool:
    return any(m == name or m.startswith(name + ".") for name in FACADE_MODULES)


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
    files = [ROOT / "load.py"] + _py_files("governance")
    assert files
    bad = _violations(files, lambda m: m.startswith(FORBIDDEN_IN_LOWER_LAYERS))
    assert bad == [], "\n".join(bad)


# --------------------------------------------------------------------------
# governance package (design §2.3: server-pool runtime state — health probe,
# VIP pool, circuit breaker)
# --------------------------------------------------------------------------

def test_governance_never_imports_the_kernel_or_admission():
    """``governance/`` sits beside the forwarding kernel, never above it: it
    may not import the kernel (beyond ``contracts``) or the admission stage."""
    files = _py_files("governance")
    assert files
    bad = _violations(
        files,
        lambda m: (m.startswith("router.forwarding.") and not m.startswith("router.forwarding.contracts"))
        or m.startswith("router.admission"),
    )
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
    bad = _violations(files, lambda m: _is_facade_module(m) or m.startswith("router.api"))
    assert bad == [], "\n".join(bad)


def test_forwarding_kernel_modules_do_not_import_api():
    files = [ROOT / "forwarding" / f"{name}.py" for name in ("dispatch", "proxy", "attempt", "rewrite", "contexts")]
    bad = _violations(files, lambda m: m.startswith("router.api"))
    assert bad == [], "\n".join(bad)


def test_retired_services_package_stays_gone():
    """Phase D: ``router/services/`` was dissolved (facade → ``forwarding/facade.py``,
    event helpers → ``observability/events.py``, terminal writes → ``RequestLedger``,
    health / VIP / breaker → ``governance/``). No shim may creep back."""
    assert not (ROOT / "services").exists()
    files = _py_files("forwarding") + _py_files("admission") + _py_files("governance") + _py_files("observability")
    files += [ROOT / "views.py", ROOT / "middleware.py", ROOT / "apps.py"]
    bad = _violations(files, lambda m: m.startswith("router.services"))
    assert bad == [], "\n".join(bad)


# --------------------------------------------------------------------------
# admin / stats API (api/): a consumer of repositories and admission policies,
# never of the forwarding kernel or the routing algorithms
# --------------------------------------------------------------------------

API_ALLOWED = (
    "router.admission.checks", "router.admission.cmdb", "router.repositories", "router.models",
    "router.reporting", "router.utils", "router.observability", "router.config", "router.governance", "router.api",
)


def test_admin_api_stays_out_of_the_forwarding_kernel():
    files = _py_files("api")
    assert files
    bad = []
    for path in files:
        for module in _imports(path):
            if not module.startswith("router."):
                continue
            allowed = module in API_ALLOWED or any(module.startswith(p + ".") for p in API_ALLOWED)
            # ``api/urls.py`` wires the non-/v1 endpoints that live in ``views.py``.
            allowed = allowed or (module == "router.views" and path.name == "urls.py")
            if not allowed:
                bad.append(f"{path.relative_to(ROOT)} -> {module}")
    assert bad == [], "\n".join(bad)


# Facade → Dispatch is the normal direction; the only reverse references are
# the routing-probe re-entry (design D11 / plan R5) and the embeddings
# workload chooser that lives on the auto router.
DISPATCH_OWNER_REFERENCES = {"forward_admitted", "auto_router"}


def test_dispatch_reaches_back_to_the_facade_only_for_the_probe_and_chooser():
    tree = ast.parse((ROOT / "forwarding" / "dispatch.py").read_text(encoding="utf-8"))
    seen = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name) and node.value.value.id == "self" and node.value.attr == "owner"
    }
    assert seen <= DISPATCH_OWNER_REFERENCES, seen - DISPATCH_OWNER_REFERENCES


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
    return _is_facade_module(m)


def test_admission_never_imports_the_forwarding_kernel_or_api():
    files = _py_files("admission")
    assert files
    bad = _violations(
        files,
        lambda m: m.startswith("router.api")
        or m.startswith("router.services")
        or m.startswith(ADMISSION_FORBIDDEN_FORWARDING)
        or _is_proxy_facade(m),
    )
    assert bad == [], "\n".join(bad)


# --------------------------------------------------------------------------
# observability package (design §2.3: leaf — request-id context, per-request
# log files, handlers, event helpers, redaction)
# --------------------------------------------------------------------------

def test_observability_never_imports_forwarding_or_persistence():
    """``observability/`` is a leaf: it may not import the forwarding kernel,
    the governance package, repositories, services, api or admission."""
    files = _py_files("observability")
    assert files
    bad = _violations(
        files,
        lambda m: m.startswith("router.forwarding")
        or m.startswith("router.governance")
        or m.startswith("router.repositories")
        or m.startswith("router.services")
        or m.startswith("router.api")
        or m.startswith("router.admission"),
    )
    assert bad == [], "\n".join(bad)


def test_lower_layers_never_import_admission_or_governance():
    files = _py_files("repositories") + _py_files("observability") + _py_files("utils") + _py_files("route_algorithm")
    files += [ROOT / "load.py"]
    bad = _violations(files, lambda m: m.startswith("router.admission") or m.startswith("router.governance"))
    assert bad == [], "\n".join(bad)
