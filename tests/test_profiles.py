import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def cli(*args, input=None):
    return subprocess.run([sys.executable, '-m', 'apploop.cli', *args], cwd=ROOT,
                          input=input, text=True, capture_output=True, check=True).stdout


class ProfileTests(unittest.TestCase):
    def test_stdio_restricted(self):
        requests = [
            {'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}},
            {'method': 'notifications/initialized'},
            {'id': 2, 'method': 'tools/list'},
            {'id': 3, 'method': 'tools/call', 'params': {'name': 'apploop_describe'}},
            {'id': 4, 'method': 'tools/call', 'params': {'name': 'apploop_android_build'}},
        ]
        wire = ''.join(json.dumps(dict(r, jsonrpc='2.0')) + '\n' for r in requests)
        replies = [json.loads(line) for line in cli('mcp', 'serve', '--profile', 'core', input=wire).splitlines()]
        self.assertEqual([r['id'] for r in replies], [1, 2, 3, 4])
        names = {t['name'] for t in replies[1]['result']['tools']}
        self.assertEqual(len(names), 14)
        self.assertTrue({"apploop_review_list", "apploop_review_show", "apploop_review_image", "apploop_review_wait"} <= names)
        self.assertNotIn("apploop_review_gesture", names)
        self.assertIn("apploop_project_state", names)
        described = replies[2]['result']['structuredContent']['tools']
        self.assertEqual(names, {t['name'] for t in described})
        self.assertTrue(replies[3]['result']['isError'])

    def test_cli_profiles_and_setup(self):
        for profile, included, excluded in (
            ('ios', 'apploop_session_runtime', 'apploop_android_build'),
            ('android', 'apploop_android_build', 'apploop_session_runtime'),
            ('runner', 'apploop_pool_list', 'apploop_delivery_plan'),
            ('delivery', 'apploop_delivery_plan', 'apploop_runner_submit'),
        ):
            payload = json.loads(cli('--json', 'describe', '--profile', profile))
            names = {t['name'] for t in payload['tools']}
            self.assertIn(included, names)
            self.assertNotIn(excluded, names)
        config = json.loads(cli('--json', 'setup', '--target', 'mcp', '--profile', 'runner'))
        self.assertEqual(config['mcpConfig']['mcpServers']['apploop']['args'][-2:], ['--profile', 'runner'])

    def test_profile_rejected_for_install(self):
        result = subprocess.run([sys.executable, '-m', 'apploop.cli', '--json', 'setup',
                                 '--target', 'codex', '--profile', 'core'], cwd=ROOT,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['error']['code'], 'INVALID_ARGS')
