import collections
import datetime
import sys
import subprocess
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
from managed_pool import capacity_reservations, gh, launch_order, matching_profiles, pages, plan_launches, refresh_registration, target_jobs
from managed_pool import BATCH_SIZE, launch, pool_members, pool_runs
from managed_profiles import LIMITS, PROFILES, identify, labels, validate
from managed_runner import validate_namespace_shape


def job(ident, label='ubuntu-24.04', **extra):
    return {'id': ident, 'labels': [label], 'status': 'queued', **extra}


def name(key, number):
    return PROFILES[key]['prefix'] + f'20261121-080000-{number:08x}'


class ManagedPoolTests(unittest.TestCase):
    def test_batch_members_match_the_dispatched_job_names(self):
        base = name('blacksmith-u24-arm64', 0xffffffff)
        members = pool_members(base + '-batch-3')
        self.assertEqual(members, [base, name('blacksmith-u24-arm64', 0), name('blacksmith-u24-arm64', 1)])
        self.assertEqual(pool_members(base), [base])
        self.assertEqual(pool_members(base + '-batch-1'), [])
        self.assertEqual(pool_members(base + f'-batch-{BATCH_SIZE+1}'), [])
        self.assertEqual(pool_members('unrelated-batch-3'), [])
        now = datetime.datetime(2026, 11, 21, 8, tzinfo=datetime.timezone.utc)
        with patch('managed_pool.secrets.token_hex', return_value='ffffffff'), \
                patch('managed_pool.create_environment') as create, patch('managed_pool.refresh_registration') as token, \
                patch('managed_pool.gh') as api, patch('builtins.print'):
            launch(now, 'blacksmith-u24-arm64', 3)
            create.assert_called_once_with(base + '-batch-3')
            token.assert_called_once_with(base + '-batch-3')
            self.assertEqual(json.loads(api.call_args.args[2]['inputs']['runners']), members)

    def test_batch_capacity_tracks_each_host_and_reserves_jobs_not_visible_yet(self):
        base = name('github-u24-x64', 0)
        members = pool_members(base + '-batch-3')
        run = {'id': 100, 'display_title': 'Managed runner ' + base + '-batch-3', 'status': 'queued'}
        jobs = [{'name': members[0], 'status': 'completed'}, {'name': members[1], 'status': 'in_progress'}]
        with patch('managed_pool.pages', return_value=jobs) as read:
            known = pool_runs([run])
            self.assertEqual([known[n]['status'] for n in members], ['completed', 'in_progress', 'queued'])
            read.assert_called_once()
        with patch('managed_pool.pages') as read:
            known = pool_runs([dict(run, status='completed')])
            self.assertTrue(all(known[n]['status'] == 'completed' for n in members))
            read.assert_not_called()

    def test_fresh_target_inventory_is_reused_but_wrong_run_is_refetched(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.dict('os.environ', {'TARGET_RUN_IDS': '1', 'TARGET_JOB_CACHE_DIR': root}), \
                patch('managed_pool.pages', return_value=[job(3, run_id=1)]) as api:
            cached = Path(root) / '1-jobs.json'
            cached.write_text(json.dumps([job(2, run_id=1)]))
            self.assertEqual(target_jobs(), [job(2, run_id=1)])
            api.assert_not_called()
            cached.write_text(json.dumps([job(2, run_id=9)]))
            self.assertEqual(target_jobs(), [job(3, run_id=1)])
            self.assertEqual(api.call_count, 1)
            cached.write_text(json.dumps([job(2, run_id=1)]))
            with patch('managed_pool.time.time', return_value=cached.stat().st_mtime + 91):
                self.assertEqual(target_jobs(), [job(3, run_id=1)])
            self.assertEqual(api.call_count, 2)

    def test_installation_tokens_follow_the_repository_for_reads_and_writes(self):
        success = subprocess.CompletedProcess([], 0, b'{}', b'')
        with patch.dict('os.environ', {'GH_TARGET_TOKEN': 'target-token', 'GH_HOST_TOKEN': 'host-token'}), \
                patch('managed_pool.subprocess.run', return_value=success) as command:
            for repo, token in [('shivammathur/php-builder', 'target-token'), ('setup-php/php-builder', 'host-token')]:
                for method in ['GET', 'POST', 'PUT', 'DELETE']:
                    gh(f'repos/{repo}/actions/runners', method)
                    self.assertEqual(command.call_args.kwargs['env']['GH_TOKEN'], token)
            gh('repos/setup-php/php-builder-other/actions/runs')
            self.assertIsNone(command.call_args.kwargs['env'])

    def test_registration_secret_uses_host_token_and_stdin(self):
        with patch.dict('os.environ', {'GH_HOST_TOKEN': 'host-token'}), \
                patch('managed_pool.gh', return_value={'token': 'registration-secret'}), \
                patch('managed_pool.subprocess.run') as command:
            refresh_registration('test-environment')
            self.assertEqual(command.call_args.kwargs['env']['GH_TOKEN'], 'host-token')
            self.assertEqual(command.call_args.kwargs['input'], b'registration-secret')
            self.assertNotIn('registration-secret', command.call_args.args[0])

    def test_api_headers_record_rate_reset_and_stop_further_writes(self):
        response = subprocess.CompletedProcess([], 1,
            b'HTTP/2.0 403 Forbidden\r\nX-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 2000000000\r\n\r\n{"message":"rate limit exceeded"}', b'HTTP 403')
        with tempfile.TemporaryDirectory() as root, \
                patch.dict('os.environ', {'GH_RATE_LIMIT_STATE': root + '/rate.json'}), \
                patch('managed_pool.subprocess.run', return_value=response) as command:
            with self.assertRaisesRegex(RuntimeError, 'quota exhausted'):
                gh('repos/example/php-builder/environments/test', 'PUT', {})
            self.assertEqual(json.loads(Path(root + '/rate.json').read_text())['resume_after'], 2000000010)
            with self.assertRaisesRegex(RuntimeError, 'recorded reset'):
                gh('repos/example/php-builder/environments/test', 'DELETE')
            self.assertEqual(command.call_count, 1)
        with patch('managed_pool.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, b'HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n{"ok":true}', b'')):
            self.assertEqual(gh('repos/example/php-builder'), {'ok': True})

    def test_secondary_rate_limit_pauses_reads_for_retry_after(self):
        response = subprocess.CompletedProcess([], 1, b'HTTP/2.0 429\r\nRetry-After: 120\r\n\r\n{}', b'HTTP 429')
        with tempfile.TemporaryDirectory() as root, patch('managed_pool.time.time', return_value=1000), \
                patch.dict('os.environ', {'GH_RATE_LIMIT_STATE': root + '/rate.json'}), \
                patch('managed_pool.subprocess.run', return_value=response) as command:
            with self.assertRaisesRegex(RuntimeError, 'quota exhausted'):
                gh('repos/example/php-builder')
            self.assertEqual(json.loads(Path(root + '/rate.json').read_text())['resume_after'], 1130)
            with self.assertRaisesRegex(RuntimeError, 'recorded reset'):
                gh('repos/example/php-builder')
            self.assertEqual(command.call_count, 1)

    def test_read_token_is_scoped_to_workflow_reads_and_can_fall_back(self):
        success = subprocess.CompletedProcess([], 0, b'{}', b'')
        denied = subprocess.CompletedProcess([], 1, b'', b'HTTP 403')
        with patch.dict('os.environ', {'GH_TARGET_READ_TOKEN': 'test-read-token'}), \
                patch('managed_pool.subprocess.run', return_value=success) as command:
            gh('repos/shivammathur/php-builder/actions/runs/1/jobs')
            self.assertEqual(command.call_args.kwargs['env']['GH_TOKEN'], 'test-read-token')
            gh('repos/shivammathur/php-builder/actions/runners')
            self.assertIsNone(command.call_args.kwargs['env'])
            gh('repos/shivammathur/php-builder/actions/runs/1/rerun', 'POST')
            self.assertIsNone(command.call_args.kwargs['env'])
        with patch.dict('os.environ', {'GH_TARGET_READ_TOKEN': 'test-read-token'}), \
                patch('managed_pool.subprocess.run', side_effect=[denied, success]) as command:
            self.assertEqual(gh('repos/shivammathur/php-builder/actions/runs/1/jobs'), {})
            self.assertIsNone(command.call_args.kwargs['env'])

    def test_slow_api_reads_are_bounded_and_leave_other_runs_available(self):
        with patch('managed_pool.subprocess.run', side_effect=subprocess.TimeoutExpired('gh', 15)) as command:
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                gh('repos/example/php-builder/actions/runs/1/jobs')
            self.assertEqual(command.call_args.kwargs['timeout'], 15)

    def test_job_inventory_uses_smaller_pages_until_complete(self):
        with patch('managed_pool.gh', side_effect=[{'jobs': list(range(50))}, {'jobs': [50]}]) as api:
            self.assertEqual(pages('jobs?filter=latest', 'jobs'), list(range(51)))
        self.assertEqual([call.args[0] for call in api.call_args_list],
                         ['jobs?filter=latest&per_page=50&page=1', 'jobs?filter=latest&per_page=50&page=2'])

    def test_unavailable_run_does_not_block_other_queued_work(self):
        def read(route, key):
            if '/runs/1/' in route:
                raise RuntimeError('temporary API failure')
            return [job(2)]
        with patch.dict('os.environ', {'TARGET_RUN_IDS': '1 2'}), \
                patch('managed_pool.pages', side_effect=read), patch('builtins.print'):
            self.assertEqual(target_jobs(), [job(2)])

    def test_both_providers_start_replenishing_without_waiting_for_each_other(self):
        planned = ['namespace-u24-x64'] * 80 + ['github-u24-arm64'] * 60
        ordered = launch_order(planned)
        self.assertEqual(collections.Counter(ordered), collections.Counter(planned))
        self.assertEqual(ordered[:4], ['namespace-u24-x64', 'github-u24-arm64'] * 2)
        self.assertEqual(launch_order([]), [])

    def test_stopped_hosts_release_capacity_but_keep_busy_cleanup_guard(self):
        stopped, live, unknown = [name('namespace-u24-x64', i) for i in range(3)]
        protected = {stopped, live, unknown}
        runners = [{'name': stopped, 'status': 'offline', 'busy': True},
                   {'name': live, 'status': 'online', 'busy': True},
                   {'name': unknown, 'status': 'offline', 'busy': True}]
        reservations = capacity_reservations(protected, runners, {
            stopped: {'status': 'completed'}, live: {'status': 'in_progress'}})
        self.assertEqual(reservations, {live, unknown})
        self.assertIn(stopped, protected)
        planned, _, _, _ = plan_launches(reservations, runners, [job(1)], {'namespace': 3, 'github': 0})
        self.assertEqual(planned, ['namespace-u24-x64'])

    def test_every_provider_name_fits_github_limit_and_old_hosts_remain_owned(self):
        for key in PROFILES:
            current = name(key, 1)
            self.assertLessEqual(len(current), 64)
            self.assertEqual(identify(current), key)
            self.assertEqual(identify(current.replace('runner-pool-php-', 'runner-pool-phpbuild-')), key)

    def test_shared_provider_limits_and_both_architectures(self):
        jobs = [job(i) for i in range(300)] + [job(1000 + i, 'ubuntu-24.04-arm') for i in range(300)]
        planned, _, _, _ = plan_launches(set(), [], jobs, LIMITS)
        self.assertEqual(collections.Counter(PROFILES[key]['provider'] for key in planned), LIMITS)
        self.assertEqual(collections.Counter(PROFILES[key]['arch'] for key in planned), {'x64': 70, 'arm64': 70})
        self.assertEqual(PROFILES['blacksmith-u24-arm64']['image'], 'blacksmith-4vcpu-ubuntu-2404-arm')
        self.assertEqual(PROFILES['blacksmith-u22-x64']['image'], 'blacksmith-2vcpu-ubuntu-2204')
        for version in ('22.04', '24.04'):
            self.assertEqual(PROFILES[f'namespace-u{version[:2]}-x64']['image'],
                             f'nscloud-ubuntu-{version}-amd64-4x8')
            self.assertEqual(PROFILES[f'namespace-u{version[:2]}-arm64']['image'],
                             f'nscloud-ubuntu-{version}-arm64-8x32')

    def test_busy_hosts_use_capacity_and_idle_hosts_cover_one_job(self):
        key = 'namespace-u24-x64'
        busy, idle = name(key, 1), name(key, 2)
        runners = [{'name': busy, 'status': 'online', 'busy': True},
                   {'name': idle, 'status': 'online', 'busy': False}]
        jobs = [job(1, status='in_progress', runner_name=busy), job(2), job(3), job(4)]
        planned, _, covered, deferred = plan_launches({busy, idle}, runners, jobs, {'namespace': 2, 'github': 1})
        self.assertEqual(planned, ['github-u24-x64'])
        self.assertEqual(sum(covered.values()), 1)
        self.assertEqual(sum(deferred.values()), 1)

    def test_native_baselines_and_architectures_cannot_mix(self):
        candidates = matching_profiles(job(1, 'ubuntu-22.04-arm'))
        self.assertEqual(candidates, ['namespace-u22-arm64', 'github-u22-arm64', 'blacksmith-u22-arm64'])
        self.assertEqual(matching_profiles(job(2, 'Linux')), [])
        self.assertEqual(matching_profiles(job(3, 'macos-15')), [])
        for key in candidates:
            self.assertNotIn('ubuntu-24.04-arm', labels(key))
            validate(key, 'Linux', 'aarch64', '22.04')
            with self.assertRaises(ValueError):
                validate(key, 'Linux', 'aarch64', '24.04')

    def test_booting_hosts_reserve_capacity_without_duplicate_launches(self):
        protected = {name('namespace-u24-x64', i) for i in range(80)}
        planned, _, covered, _ = plan_launches(protected, [], [job(i) for i in range(80)], LIMITS)
        self.assertEqual(planned, [])
        self.assertEqual(sum(covered.values()), 80)
        self.assertTrue(all(identify(value) == 'namespace-u24-x64' for value in protected))

    def test_namespace_shape_is_enforced_for_each_architecture(self):
        for arch, cpus, memory_gb in [('x64', 4, 8), ('arm64', 8, 32)]:
            with self.subTest(arch=arch):
                minimum_memory = (memory_gb - 1) * 1_000_000_000
                maximum_memory = memory_gb * 1024 ** 3
                for memory in (minimum_memory, maximum_memory - 200_000_000, maximum_memory):
                    validate_namespace_shape(arch, cpus, memory)
                for cpu, memory in [(cpus // 2, maximum_memory), (cpus * 2, maximum_memory),
                                    (cpus, minimum_memory - 1), (cpus, maximum_memory + 1),
                                    (cpus, maximum_memory // 2)]:
                    with self.subTest(cpu=cpu, memory=memory), self.assertRaises(ValueError):
                        validate_namespace_shape(arch, cpu, memory)


if __name__ == '__main__':
    unittest.main()
