import datetime as dt
import unittest

from etaroute import engine
from etaroute.engine import make_job, place, plan_shards

NOW = dt.datetime(2026, 3, 2, 9, 0, tzinfo=dt.timezone.utc)


def ago(**kw):
    return NOW - dt.timedelta(**kw)


def runs(machine, key, seconds, rc=0, start_days=3):
    """One row per value, an hour apart, oldest first."""
    values = seconds if isinstance(seconds, list) else [seconds]
    rcs = rc if isinstance(rc, list) else [rc] * len(values)
    return [{'machine': machine, 'job_key': key, 'seconds': s, 'rc': r, 'ended_at': ago(days=start_days, hours=-i)}
            for i, (s, r) in enumerate(zip(values, rcs))]


def fleet(**machines):
    local = next((h for h, m in machines.items() if m.get('local')), None)
    defaults = {'os': 'linux', 'cpus': 8}
    return {'machines': {h: {**defaults, **m} for h, m in machines.items()}, 'local': local, 'prefer': []}


def decide(f, history, key='job', **kw):
    status = kw.pop('status', None)
    load = kw.pop('load', None)
    return place(f, history, make_job(key, **kw), load=load, status=status, now=NOW)


class Ewma(unittest.TestCase):
    def test_newest_run_weighs_alpha(self):
        self.assertAlmostEqual(engine.ewma([100, 200]), 130)          # 0.3*200 + 0.7*100
        self.assertAlmostEqual(engine.ewma([100, 200, 300]), 181)     # 0.3*300 + 0.7*130
        self.assertIsNone(engine.ewma([]))


class Priors(unittest.TestCase):
    def setUp(self):
        self.f = fleet(a={'local': True}, b={'cpus': 16, 'setup_s': 0}, c={'cpus': 32, 'setup_s': 0})

    def test_three_runs_are_measured(self):
        d = decide(self.f, runs('a', 'job', [100, 100, 100]))
        self.assertEqual(d['machines']['a']['source'], 'measured')
        self.assertEqual(d['machines']['a']['run_s'], 100)

    def test_cpu_prior_scaled_from_measured_machine_and_floored(self):
        d = decide(self.f, runs('a', 'job', [100, 100, 100]))
        self.assertEqual(d['machines']['b']['run_s'], 50)   # 100 x 8/16
        self.assertEqual(d['machines']['c']['run_s'], 50)   # 100 x 8/32 = 25, floored at half
        self.assertEqual(d['machines']['c']['source'], 'prior')

    def test_fewer_than_min_runs_use_the_prior(self):
        d = decide(self.f, runs('a', 'job', [100, 100, 100]) + runs('b', 'job', [10, 10]))
        self.assertEqual(d['machines']['b']['run_s'], 50)
        self.assertEqual(d['machines']['b']['runs'], 2)

    def test_speed_learned_from_shared_jobs_beats_cpu_count(self):
        history = runs('a', 'job', [100] * 3) + runs('a', 'lint', [100] * 3) + runs('b', 'lint', [300] * 3)
        d = decide(self.f, history)
        self.assertEqual(d['machines']['b']['run_s'], 300)
        self.assertIn('1 shared job', d['machines']['b']['basis'])

    def test_estimate_scaled_by_cpus_when_nothing_measured(self):
        d = decide(self.f, [], est_s=120)
        self.assertEqual(d['machines']['a']['run_s'], 120)
        self.assertEqual(d['machines']['b']['run_s'], 60)
        self.assertEqual(d['machines']['a']['source'], 'estimate')

    def test_failed_and_dropped_runs_are_not_timings(self):
        d = decide(self.f, runs('a', 'job', [100, 5, 100, 100, 1], rc=[0, 1, 0, 0, 255]))
        self.assertEqual(d['machines']['a']['run_s'], 100)


class Load(unittest.TestCase):
    def test_load_factor_caps_then_grows_when_swamped(self):
        self.assertEqual(engine.load_factor(4, 8), 1)
        self.assertEqual(engine.load_factor(16, 8), 2)
        self.assertEqual(engine.load_factor(40, 8), 2)    # 5 per CPU: capped
        self.assertEqual(engine.load_factor(80, 8), 4)    # 10 per CPU: 2 + (10 - 8)

    def test_stale_or_missing_sample_gets_no_load_adjustment(self):
        f = fleet(a={'local': True})
        history = runs('a', 'job', [100] * 3)
        fresh = decide(f, history, load={'a': {'load': 64, 'sampled_at': ago(minutes=5).isoformat()}})
        stale = decide(f, history, load={'a': {'load': 64, 'sampled_at': ago(minutes=11).isoformat()}})
        missing = decide(f, history)
        self.assertEqual(fresh['machines']['a']['run_s'], 200)
        for d in (stale, missing):
            self.assertEqual((d['machines']['a']['run_s'], d['machines']['a']['slowdown']), (100, 1))
            self.assertIsNone(d['machines']['a']['load'])
        self.assertEqual(stale['machines']['a']['load_note'], 'no fresh sample (11 min old)')
        self.assertEqual(missing['machines']['a']['load_note'], 'no fresh sample')

    def test_recorded_slowdown_is_divided_out(self):
        history = [{**r, 'slowdown': 2.0} for r in runs('a', 'job', [200] * 3)]
        self.assertEqual(decide(fleet(a={'local': True}), history)['machines']['a']['run_s'], 100)


class Drops(unittest.TestCase):
    def setUp(self):
        self.f = fleet(a={'local': True}, b={})

    def history(self, rcs, days=3):
        return runs('a', 'job', [100] * len(rcs), rc=rcs, start_days=days) + runs('b', 'job', [60] * 3)

    def test_drops_cost_the_expected_rerun(self):
        d = decide(self.f, self.history([124, 255, 124] + [0] * 7))
        a = d['machines']['a']
        self.assertEqual(a['drops'], '3/10')
        self.assertEqual(a['drop_s'], 54)            # 3/10 x (a's 100 + b's 60 + 20 setup)
        self.assertEqual(d['winner'], 'b')

    def test_rerun_is_priced_on_a_machine_that_can_take_the_job(self):
        f = fleet(a={'local': True}, b={}, w={'os': 'windows', 'setup_s': 0})
        history = self.history([124, 255, 124] + [0] * 7) + runs('w', 'job', [1] * 3)
        self.assertEqual(decide(f, history, needs=('posix',))['machines']['a']['drop_s'], 54)   # b's 80 s, not w's 1 s

    def test_clean_runs_bring_a_machine_back(self):
        d = decide(self.f, self.history([124, 255, 124] + [0] * 10))
        self.assertNotIn('drops', d['machines']['a'])
        self.assertEqual(d['winner'], 'a')           # 100 s is within the 30 s band of b's 80 s: local wins

    def test_old_drops_and_test_failures_are_not_drops(self):
        old = decide(self.f, self.history([124, 255, 124] + [0] * 7, days=8))
        failing = decide(self.f, self.history([1, 1, 1] + [0] * 7))
        self.assertNotIn('drops', old['machines']['a'])
        self.assertNotIn('drops', failing['machines']['a'])
        self.assertEqual(old['winner'], 'a')


class Gpu(unittest.TestCase):
    def setUp(self):
        self.f = fleet(a={'local': True}, g={'gpu': True, 'setup_s': 15, 'os': 'windows'})
        self.history = runs('a', 'embed', [400] * 3)

    def test_gpu_kind_gets_speedup_prior_on_gpu_machine(self):
        d = decide(self.f, self.history, key='embed', kind='embed')
        self.assertEqual(d['machines']['g']['total_s'], 95)    # 400 x 0.2 + 15
        self.assertEqual(d['winner'], 'g')

    def test_cpu_work_gets_no_gpu_prior(self):
        self.assertEqual(decide(self.f, self.history, key='embed')['machines']['g']['total_s'], 415)
        self.assertEqual(decide(self.f, self.history, key='embed', kind='embed', gpu='no')['winner'], 'a')

    def test_no_history_gpu_job_leaves_a_cpu_only_local_machine(self):
        d = decide(self.f, [], key='train', kind='train')
        self.assertEqual(d['winner'], 'g')


class Needs(unittest.TestCase):
    def test_named_reason_per_need(self):
        win = {'os': 'windows', 'cpus': 8, 'gpu': True, 'vram_gb': 8}
        self.assertEqual(engine.needs_reasons(win, ['posix', 'docker']), ['needs posix (os is windows)', 'needs tag docker'])
        self.assertEqual(engine.needs_reasons(win, ['gpu'], vram_gb=12), ['needs 12 GB VRAM (has 8)'])
        self.assertEqual(engine.needs_reasons({'os': 'linux', 'tags': ['docker']}, ['mac', 'docker', 'gpu']),
                         ['needs darwin (os is linux)', 'needs gpu'])

    def test_excluded_machines_carry_reasons_and_no_prediction(self):
        f = fleet(a={'local': True}, w={'os': 'windows'})
        d = decide(f, runs('w', 'job', [10] * 3), needs=('linux',))
        self.assertEqual(d['machines']['w'], {'excluded': ['needs linux (os is windows)']})
        self.assertEqual(d['winner'], 'a')

    def test_no_capable_machine(self):
        d = decide(fleet(a={'local': True}), [], needs=('gpu',))
        self.assertIsNone(d['winner'])
        self.assertEqual(d['ranking'], [])


class Availability(unittest.TestCase):
    def setUp(self):
        self.f = fleet(a={'local': True}, lap={'exclude_when': {'on_battery': True}})

    def test_on_battery_excludes(self):
        d = decide(self.f, [], est_s=60, status={'lap': {'on_battery': True}})
        self.assertEqual(d['machines']['lap'], {'excluded': ['on_battery is true (exclude_when)']})

    def test_plugged_in_is_a_candidate(self):
        d = decide(self.f, [], est_s=60, status={'lap': {'on_battery': False}})
        self.assertIn('lap', d['ranking'])

    def test_unreadable_status_excludes_with_the_error(self):
        d = decide(self.f, [], est_s=60, status={'lap': {'error': 'status_cmd exited 255'}})
        self.assertEqual(d['machines']['lap'], {'excluded': ['status unknown: status_cmd exited 255']})


class Ties(unittest.TestCase):
    def test_local_machine_wins_within_the_band(self):
        f = fleet(a={'local': True}, b={'setup_s': 0})
        d = decide(f, runs('a', 'job', [100] * 3) + runs('b', 'job', [90] * 3))
        self.assertEqual((d['winner'], d['by'], d['tie_band_s']), ('a', 'tie', 30))

    def test_preference_order_breaks_a_remote_tie(self):
        f = fleet(b={'setup_s': 0}, c={'setup_s': 0})
        f['prefer'] = ['c']
        d = decide(f, runs('b', 'job', [200] * 3) + runs('c', 'job', [210] * 3))
        self.assertEqual((d['winner'], d['by']), ('c', 'tie'))

    def test_band_is_ten_percent_of_long_jobs(self):
        f = fleet(b={'setup_s': 0}, c={'setup_s': 0})
        f['prefer'] = ['c']
        d = decide(f, runs('b', 'job', [1000] * 3) + runs('c', 'job', [1150] * 3))
        self.assertEqual((d['winner'], d['by'], d['tie_band_s']), ('b', 'score', 100))

    def test_no_history_runs_locally_to_measure(self):
        d = decide(fleet(a={'local': True, 'cpus': 2}, b={'cpus': 64}), [])
        self.assertEqual((d['winner'], d['by'], d['why']), ('a', 'no-history', engine.NO_HISTORY))
        self.assertEqual(decide(fleet(a={'local': True, 'cpus': 2}, b={'cpus': 64}), [], est_s=600)['winner'], 'b')


class Shards(unittest.TestCase):
    DURATIONS = {'t1': 30, 't2': 30, 't3': 20, 't4': 10, 't5': 5, 't6': 5}

    def plan(self, b_setup=0, **kw):
        f = fleet(a={'local': True}, b={'setup_s': b_setup})
        history = runs('a', 'suite', [100] * 3) + runs('b', 'suite', [50] * 3)
        return plan_shards(f, history, make_job('suite'), list(self.DURATIONS), self.DURATIONS, now=NOW, **kw)

    def test_weighted_by_speed_largest_first(self):
        p = self.plan()
        self.assertEqual(p['shards']['a']['tests'], ['t2', 't6'])
        self.assertEqual(p['shards']['b']['tests'], ['t1', 't3', 't4', 't5'])
        self.assertEqual(p['makespan_s'], 35)    # a: 35 s of work at 1x, b: 70 s at 2x

    def test_fixed_cost_that_does_not_pay_drops_the_machine(self):
        p = self.plan(b_setup=100)
        self.assertEqual(p['dropped'], ['b'])
        self.assertEqual(p['makespan_s'], 100)

    def test_max_shards_keeps_the_best_machines(self):
        p = self.plan(max_shards=1)
        self.assertEqual(list(p['shards']), ['b'])
        self.assertEqual(p['makespan_s'], 50)

    def test_unknown_duration_costs_the_median(self):
        f = fleet(a={'local': True})
        p = plan_shards(f, [], make_job('suite', est_s=10), ['x', 'y', 'z'], {'x': 2, 'y': 4}, now=NOW)
        self.assertEqual(p['shards']['a']['work_s'], 9)    # 2 + 4 + median 3
        self.assertEqual(p['unknown_durations'], ['z'])

    def test_every_test_exactly_once(self):
        f = fleet(a={'local': True}, b={}, c={'cpus': 4})
        tests = [f't{i}' for i in range(50)]
        p = plan_shards(f, [], make_job('suite', est_s=500), tests, {t: i % 7 + 1 for i, t in enumerate(tests)}, now=NOW)
        placed = [t for s in p['shards'].values() for t in s['tests']]
        self.assertEqual(sorted(placed), sorted(tests))


if __name__ == '__main__':
    unittest.main()
