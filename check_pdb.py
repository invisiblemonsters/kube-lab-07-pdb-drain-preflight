"""Offline preflight for healthy Pod evictions at the minimum Deployment scale."""

import argparse
import json
import re
import sys
from pathlib import Path


class InputError(ValueError):
    """Malformed or unsupported input."""


def obj(value, field):
    if not isinstance(value, dict):
        raise InputError(f"{field} must be an object")
    return value


def string(value, field):
    if not isinstance(value, str) or not value:
        raise InputError(f"{field} must be a nonempty string")
    return value


def count(value, field, minimum=0):
    if type(value) is not int or not minimum <= value <= 2_147_483_647:
        raise InputError(f"{field} must be an integer from {minimum} to 2147483647")
    return value


def manifest(value, version, kind):
    value = obj(value, kind)
    if (value.get("apiVersion"), value.get("kind")) != (version, kind):
        raise InputError(f"expected {version} {kind}")
    meta = obj(value.get("metadata"), f"{kind}.metadata")
    name = string(meta.get("name"), f"{kind}.metadata.name")
    ns = string(meta.get("namespace", "default"), f"{kind}.metadata.namespace")
    return name, ns, obj(value.get("spec"), f"{kind}.spec")


def labels(value, field):
    value = obj(value, field)
    if any(not isinstance(k, str) or not k or not isinstance(v, str)
           for k, v in value.items()):
        raise InputError(f"{field} must map nonempty label keys to strings")
    return value


def selector(value, field):
    value = obj(value, field)
    if set(value) - {"matchLabels", "matchExpressions"}:
        raise InputError(f"{field} contains unsupported selector fields")
    if value.get("matchExpressions", []) != []:
        raise InputError(f"{field} supports matchLabels only")
    return labels(value.get("matchLabels", {}), f"{field}.matchLabels")


def budget_value(spec):
    fields = {"minAvailable", "maxUnavailable"} & spec.keys()
    if len(fields) != 1:
        raise InputError("PDB must specify exactly one of minAvailable or maxUnavailable")
    field = fields.pop()
    value = spec[field]
    if type(value) is int:
        count(value, f"PDB.spec.{field}")
    elif not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,2}|100)%", value):
        raise InputError(f"PDB.spec.{field} must be a nonnegative integer or 0%-100%")
    return field, value


def scenario(replicas, field, value):
    threshold = ((replicas * int(value[:-1]) + 99) // 100
                 if isinstance(value, str) else value)
    desired = threshold if field == "minAvailable" else max(0, replicas - threshold)
    allowed = max(0, replicas - desired)
    return {
        "replicas": replicas,
        "desired_healthy": desired,
        "healthy_evictions_allowed": allowed,
        "ready_after_spending_budget": replicas - allowed,
    }


def preflight(deployment, pdb, hpa=None, min_survivors=1):
    min_survivors = count(min_survivors, "min_survivors")
    name, ns, deploy = manifest(deployment, "apps/v1", "Deployment")
    _, pdb_ns, budget = manifest(pdb, "policy/v1", "PodDisruptionBudget")
    field, value = budget_value(budget)
    nominal = count(deploy.get("replicas", 1), "Deployment.spec.replicas")
    target = selector(deploy.get("selector"), "Deployment.spec.selector")
    template = obj(deploy.get("template"), "Deployment.spec.template")
    meta = obj(template.get("metadata"), "Deployment.spec.template.metadata")
    pod_labels = labels(meta.get("labels"), "Deployment.spec.template.metadata.labels")
    if not target or any(pod_labels.get(k) != v for k, v in target.items()):
        raise InputError("Deployment selector must be nonempty and match its Pod template")

    problems = []
    if pdb_ns != ns:
        problems.append("pdb_namespace_mismatch")
    sel = budget.get("selector")
    if sel is None:
        problems.append("pdb_selector_selects_nothing")
    else:
        selected = selector(sel, "PDB.spec.selector")
        if not selected:
            problems.append("pdb_selector_selects_entire_namespace")
        elif selected != target:
            problems.append("pdb_selector_not_exact")

    low = high = nominal
    if hpa is not None:
        _, hpa_ns, autoscaler = manifest(hpa, "autoscaling/v2", "HorizontalPodAutoscaler")
        ref = obj(autoscaler.get("scaleTargetRef"), "HPA.spec.scaleTargetRef")
        if (hpa_ns, ref.get("apiVersion"), ref.get("kind"), ref.get("name")) != (
                ns, "apps/v1", "Deployment", name):
            problems.append("hpa_target_mismatch")
        low = count(autoscaler.get("minReplicas", 1), "HPA.spec.minReplicas", 1)
        high = count(autoscaler.get("maxReplicas"), "HPA.spec.maxReplicas", low)

    report = {
        "deployment": f"{ns}/{name}",
        "scale_source": "hpa_bounds" if hpa is not None else "deployment_replicas",
        "budget": {field: value},
        "min_survivors": min_survivors,
        "observed_health": "not_checked",
        "scenarios": [],
        "problems": problems,
    }
    if not problems:
        floor = scenario(low, field, value)
        report["scenarios"] = [floor] + ([scenario(high, field, value)] if high != low else [])
        if not floor["healthy_evictions_allowed"]:
            problems.append("no_healthy_eviction_at_min_scale")
        if floor["ready_after_spending_budget"] < min_survivors:
            problems.append("survivor_floor_breached_at_min_scale")
    return report


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment", type=Path)
    parser.add_argument("pdb", type=Path)
    parser.add_argument("--hpa", type=Path, help="evaluate HPA min/max instead of spec.replicas")
    parser.add_argument("--min-survivors", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        hpa = load(args.hpa) if args.hpa else None
        if args.hpa and hpa is None:
            raise InputError("expected an HPA object, got null")
        report = preflight(load(args.deployment), load(args.pdb), hpa, args.min_survivors)
    except (OSError, ValueError) as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
