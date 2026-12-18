# Kubernetes Lab 07: PDB Drain Preflight

Catch two common mistakes before planning a node drain: a PodDisruptionBudget
(PDB) that permits no healthy Pod evictions, and one whose rounding lets you
spend the entire budget without leaving the intended number of ready replicas.
This is a manifest check, not a drain simulator or a live readiness check.

[Lab 06](https://github.com/invisiblemonsters/kube-lab-06-hpa-request-gate)
showed why the HPA can make a Deployment's declared `spec.replicas` a poor
proxy for scale. This lab uses the HPA's **minimum**, not that replica count,
to ask if your eviction policy works at the low end of the scaling range.
It does not re-check the HPA's CPU configuration.

## Try it offline

From this repository with Python 3.10+ (no dependencies):

```sh
python check_pdb.py examples/deployment.json examples/pdb.json --hpa examples/hpa.json
```

At three ready replicas, `maxUnavailable: "25%"` rounds up to one, leaving
two ready after that eviction. At seven it allows two, leaving five.
Without `--hpa`, the check uses `spec.replicas` (default: 1). To require a
quorum-size survivor floor, pass `--min-survivors N` (default: 1).

```sh
python check_pdb.py examples/deployment.json examples/pdb.json --hpa examples/hpa-singleton.json
python check_pdb.py examples/deployment.json examples/pdb-blocked.json
```

The first command fails because 25% of one rounds up to one: the only ready
Pod could be evicted. The second fails because `minAvailable: "100%"` leaves
no healthy eviction headroom at all. They fail for opposite reasons.

## What the gate checks

- Supply individual JSON manifests: one `apps/v1` Deployment, one `policy/v1`
  PDB, and optionally one `autoscaling/v2` HPA. Omitted namespaces are `default`.
  The HPA must reference this Deployment in the same namespace and have positive
  replica bounds. Its `minReplicas` defaults to 1.
- The PDB must be in the same namespace and match the Deployment's selector
  exactly. A null or omitted selector selects nothing; an empty `policy/v1`
  selector selects every Pod in the namespace. Both fail this check.
- The budget takes one nonnegative integer or a percentage from `0%` to `100%`.
  For each reported scale it assumes all replicas are ready and no evictions
  are in flight. It rounds up either percentage as Kubernetes does, reports
  the budget's desired healthy count, and subtracts the permitted healthy
  evictions to find the hypothetical ready count if the budget is exhausted.
- As replica count grows, neither the healthy eviction allowance nor that
  hypothetical ready count decreases for these budget forms: an integer
  threshold is constant and a rounded percentage moves up by at most one per
  added replica. The minimum scale is therefore the binding check; the maximum
  is shown for comparison. A mismatch in budget wiring suppresses all scenarios.

Exit **0** if the checked policy allows at least one healthy eviction and meets
both the selector/target contract and the survivor floor. Exit **1** for a
failed contract, **2** for malformed or unsupported input. `observed_health`
is always `not_checked`; manifest status does not affect the verdict.

## Tests

```sh
python -m unittest discover -s tests -v
```

Tests run offline on synthetic fixtures. Nothing is submitted to Kubernetes.

## Limits

This models one PDB covering one Deployment with `matchLabels`; it does not
find overlapping PDBs elsewhere, handle `matchExpressions`, validate entire
API schemas, or model unhealthy Pod eviction policy. It does not check current
PDB status, in-flight disruptions, node placement, admission, forced deletion,
rollout availability, controller lag, or drain duration. The survivor floor
is not an availability guarantee. See the [Kubernetes PDB guide](https://kubernetes.io/docs/tasks/run-application/configure-pdb/)
for the real Eviction API behavior.

MIT licensed.
