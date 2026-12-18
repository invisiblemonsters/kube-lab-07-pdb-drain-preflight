import json
import math
import subprocess
import sys
import unittest
from fractions import Fraction
from pathlib import Path

from check_pdb import InputError, preflight, scenario


ROOT = Path(__file__).resolve().parents[1]


def fixture(name):
    return json.loads((ROOT / 'examples' / f'{name}.json').read_text(encoding='utf-8'))


def cli(*args):
    return subprocess.run([sys.executable, 'check_pdb.py', *args], cwd=ROOT,
                          capture_output=True, text=True, encoding='utf-8', timeout=10)


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.deploy = fixture('deployment')
        self.pdb = fixture('pdb')
        self.hpa = fixture('hpa')

    def test_hpa_floor_and_ceiling(self):
        self.deploy['spec']['replicas'] = 20
        report = preflight(self.deploy, self.pdb, self.hpa, min_survivors=2)
        self.assertEqual(report['problems'], [])
        self.assertEqual(report['scale_source'], 'hpa_bounds')
        self.assertEqual(report['scenarios'], [
            {'replicas': 3, 'desired_healthy': 2, 'healthy_evictions_allowed': 1,
             'ready_after_spending_budget': 2},
            {'replicas': 7, 'desired_healthy': 5, 'healthy_evictions_allowed': 2,
             'ready_after_spending_budget': 5},
        ])

    def test_singleton_rounding_has_no_survivors(self):
        self.hpa['spec'].pop('minReplicas')
        report = preflight(self.deploy, self.pdb, self.hpa)
        self.assertEqual(report['problems'], ['survivor_floor_breached_at_min_scale'])
        self.assertEqual(report['scenarios'][0]['healthy_evictions_allowed'], 1)
        self.assertEqual(report['scenarios'][0]['ready_after_spending_budget'], 0)

    def test_blocked_budget_even_though_all_pods_ready(self):
        report = preflight(self.deploy, fixture('pdb-blocked'))
        self.assertEqual(report['problems'], ['no_healthy_eviction_at_min_scale'])
        self.assertEqual(report['scenarios'][0]['ready_after_spending_budget'], 3)

    def test_zero_scale_fails_both_criteria(self):
        self.deploy['spec']['replicas'] = 0
        report = preflight(self.deploy, self.pdb)
        self.assertEqual(report['problems'], ['no_healthy_eviction_at_min_scale',
                                              'survivor_floor_breached_at_min_scale'])
        self.assertEqual(report['scenarios'], [scenario(0, 'maxUnavailable', '25%')])

    def test_equal_hpa_bounds_yield_one_scenario(self):
        self.hpa['spec']['maxReplicas'] = 3
        self.assertEqual(len(preflight(self.deploy, self.pdb, self.hpa)['scenarios']), 1)

    def test_declared_replica_default(self):
        self.deploy['spec'].pop('replicas')
        report = preflight(self.deploy, self.pdb)
        self.assertEqual(report['scale_source'], 'deployment_replicas')
        self.assertEqual(report['scenarios'][0]['replicas'], 1)
        self.assertEqual(report['problems'], ['survivor_floor_breached_at_min_scale'])

    def test_absent_namespaces_default(self):
        for item in (self.deploy, self.pdb, self.hpa):
            item['metadata'].pop('namespace')
        report = preflight(self.deploy, self.pdb, self.hpa)
        self.assertEqual(report['deployment'], 'default/catalog')
        self.assertFalse(report['problems'])

    def test_null_empty_and_narrow_selectors(self):
        variants = [
            (None, 'pdb_selector_selects_nothing'),
            ({}, 'pdb_selector_selects_entire_namespace'),
            ({'matchLabels': {}, 'matchExpressions': []}, 'pdb_selector_selects_entire_namespace'),
            ({'matchLabels': {'app': 'catalog', 'tier': 'frontend'}}, 'pdb_selector_not_exact'),
            ({'matchLabels': {'app': 'other'}}, 'pdb_selector_not_exact'),
        ]
        for sel, code in variants:
            with self.subTest(sel=sel):
                self.pdb['spec']['selector'] = sel
                report = preflight(self.deploy, self.pdb)
                self.assertEqual(report['problems'], [code])
                self.assertEqual(report['scenarios'], [])

    def test_namespace_and_target_contract(self):
        self.pdb['metadata']['namespace'] = 'other'
        self.hpa['spec']['scaleTargetRef']['name'] = 'other'
        report = preflight(self.deploy, self.pdb, self.hpa)
        self.assertEqual(report['problems'], ['pdb_namespace_mismatch', 'hpa_target_mismatch'])
        self.assertEqual(report['scenarios'], [])
        self.hpa['spec']['scaleTargetRef']['name'] = 'catalog'
        self.hpa['metadata']['namespace'] = 'other'
        self.assertIn('hpa_target_mismatch', preflight(self.deploy, self.pdb, self.hpa)['problems'])

    def test_status_is_not_used(self):
        self.pdb['status'] = {'currentHealthy': 0, 'disruptionsAllowed': 0}
        self.deploy['status'] = {'readyReplicas': 0}
        report = preflight(self.deploy, self.pdb)
        self.assertEqual(report['problems'], [])
        self.assertEqual(report['observed_health'], 'not_checked')
        self.assertEqual(report['scenarios'][0]['healthy_evictions_allowed'], 1)

    def test_reject_invalid_budget(self):
        for invalid in (True, -1, '101%', '3', '10.5%', None, 1.0, 2**31):
            with self.subTest(invalid=invalid), self.assertRaises(InputError):
                self.pdb['spec']['maxUnavailable'] = invalid
                preflight(self.deploy, self.pdb)
        self.pdb['spec']['maxUnavailable'] = 1
        self.pdb['spec']['minAvailable'] = 2
        with self.assertRaisesRegex(InputError, 'exactly one'):
            preflight(self.deploy, self.pdb)

    def test_reject_bad_range_or_selector(self):
        self.hpa['spec']['maxReplicas'] = 2
        with self.assertRaisesRegex(InputError, 'maxReplicas'):
            preflight(self.deploy, self.pdb, self.hpa)
        self.pdb['spec']['selector']['matchExpressions'] = [{'key': 'app', 'operator': 'Exists'}]
        with self.assertRaisesRegex(InputError, 'matchLabels only'):
            preflight(self.deploy, self.pdb)
        self.deploy['spec']['template']['metadata']['labels']['app'] = 'other'
        with self.assertRaisesRegex(InputError, 'Pod template'):
            preflight(self.deploy, fixture('pdb'))

    def test_absolute_budgets(self):
        self.pdb['spec']['maxUnavailable'] = 10
        report = preflight(self.deploy, self.pdb)
        self.assertEqual(report['scenarios'][0]['desired_healthy'], 0)
        self.assertEqual(report['scenarios'][0]['healthy_evictions_allowed'], 3)
        self.pdb['spec'].pop('maxUnavailable')
        self.pdb['spec']['minAvailable'] = 10
        only = preflight(self.deploy, self.pdb)['scenarios'][0]
        self.assertEqual(only['desired_healthy'], 10)
        self.assertEqual(only['ready_after_spending_budget'], 3)

    def test_thresholds_bruteforce_and_monotonicity(self):
        for field in ('minAvailable', 'maxUnavailable'):
            for value in [*range(11), *(f'{n}%' for n in range(101))]:
                previous = (0, 0)
                for replicas in range(26):
                    rounded = (math.ceil(Fraction(value[:-1]) * replicas / 100)
                               if isinstance(value, str) else value)
                    candidates = [n for n in range(1, replicas + 1)
                                  if (replicas - n >= rounded if field == 'minAvailable'
                                      else n <= rounded)]
                    allowed = max(candidates, default=0)
                    got = scenario(replicas, field, value)
                    pair = (got['healthy_evictions_allowed'], got['ready_after_spending_budget'])
                    where = (field, value, replicas)
                    self.assertEqual(pair, (allowed, replicas - allowed), where)
                    self.assertTrue(all(a >= b for a, b in zip(pair, previous)), where)
                    previous = pair

    def test_cli_pass_fail_and_input_error(self):
        args = ('examples/deployment.json', 'examples/pdb.json')
        good = cli(*args, '--hpa', 'examples/hpa.json')
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(json.loads(good.stdout)['problems'], [])
        bad = cli(*args, '--hpa', 'examples/hpa-singleton.json')
        self.assertEqual(bad.returncode, 1, bad.stderr)
        self.assertEqual(json.loads(bad.stdout)['problems'],
                         ['survivor_floor_breached_at_min_scale'])
        stricter = cli(*args, '--min-survivors', '3')
        self.assertEqual(stricter.returncode, 1, stricter.stderr)
        error = cli(*args, '--hpa', 'examples/deployment.json')
        self.assertEqual(error.returncode, 2)
        self.assertEqual(error.stdout, '')
        self.assertIn('expected autoscaling/v2', error.stderr)


if __name__ == '__main__':
    unittest.main()
