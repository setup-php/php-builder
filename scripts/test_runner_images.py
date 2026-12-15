import unittest
from runner_pool import matrix


class RunnerImages(unittest.TestCase):
    def test_blacksmith_native_images(self):
        for major in (22, 24, 26):
            jobs = matrix('runner-pool-test', 1, 1, f'ubuntu-{major}.04', 'blacksmith')['include']
            base = f'blacksmith-4vcpu-ubuntu-{major}04'
            self.assertEqual([(j['arch'], j['os']) for j in jobs], [('x64', base), ('arm64', base + '-arm')])

    def test_namespace_shapes(self):
        jobs = matrix('runner-pool-test', 1, 1, 'ubuntu-24.04', 'namespace')['include']
        self.assertEqual([j['os'] for j in jobs], [f'nscloud-ubuntu-24.04-{cpu}-16x32' for cpu in ('amd64', 'arm64')])

    def test_no_cross_platform_fallback(self):
        with self.assertRaises(ValueError):
            matrix('runner-pool-test', 1, 0, 'macos-15', 'blacksmith')
