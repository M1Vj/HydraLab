"""Offline synthetic controls for the installed-wheel smoke harness."""
from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import smoke_installed_wheel as smoke


class SmokeEnvironmentTests(unittest.TestCase):
    def test_console_help_is_confined_to_owned_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ambient = {
                'PATH': '/synthetic/bin', 'HYDRA_HOME': '/synthetic/outside',
                'HYDRALAB_SECRET_STORE': 'system', 'PYTHONPATH': '/synthetic/source',
                'HTTP_PROXY': 'http://127.0.0.1:1', 'FAKE_PROVIDER_KEY': 'fictional',
                'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:1',
            }
            fake = subprocess.CompletedProcess([], 0, '--project-root --app-data-root', '')
            with patch.dict(os.environ, ambient, clear=True), patch.object(smoke.subprocess, 'run', return_value=fake) as run:
                smoke.verify_console_help(root)
                env = run.call_args.kwargs['env']
                self.assertEqual(env.get('HYDRA_HOME'), str(root / 'db'))
                self.assertEqual(env.get('HYDRALAB_SECRET_STORE'), 'memory')
                self.assertEqual(env.get('HOME'), str(root / 'home'))
                for key in ('PYTHONPATH', 'HTTP_PROXY', 'FAKE_PROVIDER_KEY', 'OTEL_EXPORTER_OTLP_ENDPOINT'):
                    self.assertNotIn(key, env)
                self.assertEqual(os.environ['HYDRA_HOME'], '/synthetic/outside')


class SmokeHealthTests(unittest.TestCase):
    def test_checks_loopback_health_and_readiness(self):
        expected = [
            {"status": "ok", "host": "127.0.0.1"},
            {"status": "ok", "phase": "1"},
            {"status": "ready", "subsystems": {"sqlite": "ready", "migrations": "ready", "bind_host": "127.0.0.1"}},
        ]
        responses = [Mock(status=200) for _ in expected]
        for response, body in zip(responses, expected):
            response.read.return_value = json.dumps(body).encode()
        with patch.object(smoke.http.client, 'HTTPConnection') as connect:
            conn = connect.return_value
            conn.getresponse.side_effect = responses
            smoke.verify_health(8765)
            connect.assert_called_once_with('127.0.0.1', 8765, timeout=1)
            self.assertEqual([c.args for c in conn.request.call_args_list], [('GET','/healthz'),('GET','/api/health'),('GET','/readyz')])
            conn.close.assert_called_once()

    def test_rejects_error_status_before_reading_a_stalled_body(self):
        with patch.object(smoke.http.client, 'HTTPConnection') as connect:
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 503
            response.read.side_effect = TimeoutError("stalled body")
            with self.assertRaisesRegex(ValueError, 'health response did not match'):
                smoke.verify_health(8765)
            response.read.assert_not_called()
            conn.close.assert_called_once()

    def test_non_success_and_wrong_body_fail_closed(self):
        for status, body in ((503, b'{"status":"ok","host":"127.0.0.1"}'), (302, b''), (200, b'{"status":"ok","host":"other"}'), (200, b'x'*4097)):
            with self.subTest(status=status, length=len(body)), patch.object(smoke.http.client, 'HTTPConnection') as connect:
                conn = connect.return_value
                conn.getresponse.return_value.status = status
                conn.getresponse.return_value.read.return_value = body
                with self.assertRaisesRegex(ValueError, 'health response did not match'):
                    smoke.verify_health(8765)
                conn.close.assert_called_once()


class SmokeChildTests(unittest.TestCase):
    def test_graceful_stop_closes_only_owned_child(self):
        proc = Mock()
        proc.is_alive.side_effect = [True, False, False]
        smoke.stop_child(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_not_called()
        proc.join.assert_called_once_with(timeout=5)
        proc.close.assert_called_once()

    def test_stubborn_child_retains_scratch_and_does_not_close(self):
        proc = Mock()
        proc.is_alive.side_effect = [True, True, True]
        with self.assertRaisesRegex(RuntimeError, 'scratch retained'):
            smoke.stop_child(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.join.call_count, 2)
        proc.close.assert_not_called()

    def test_killed_child_closes_after_confirmed_stop(self):
        proc = Mock()
        proc.is_alive.side_effect = [True, True, False]
        smoke.stop_child(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.join.call_count, 2)
        proc.close.assert_called_once()


class SmokeOrchestrationTests(unittest.TestCase):
    def test_partial_descriptor_then_valid_and_restored_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = Mock(pid=123, exitcode=None)
            child.is_alive.side_effect = [True, True, False, False]
            seen = {}
            child.start.side_effect = lambda: seen.update(os.environ)
            valid = json.dumps({'pid':123,'host':'127.0.0.1','port':8765})
            ambient = {'PATH':'/synthetic/bin','HYDRA_HOME':'/synthetic/outside','FAKE_PROVIDER_KEY':'fictional'}
            with patch.dict(os.environ, ambient, clear=True), patch.object(smoke.sys,'prefix','/fixture'), patch.object(smoke.sys,'base_prefix','/base'), patch.object(smoke,'expected_ui',return_value={'/':b'html'}), patch.object(smoke.tempfile,'mkdtemp',return_value=str(root)), patch.object(smoke,'verify_console_help'), patch.object(smoke.multiprocessing,'get_context') as ctx, patch.object(Path,'read_text',side_effect=['{',valid]) as read, patch.object(smoke.time,'sleep') as sleep, patch.object(smoke,'verify_health') as health, patch.object(smoke,'verify_ui') as ui, patch.object(smoke.shutil,'rmtree') as remove:
                ctx.return_value.Process.return_value = child
                smoke.smoke(Path('fixture.whl'))
                self.assertEqual(dict(os.environ),ambient)
            self.assertEqual(seen['HYDRA_HOME'],str(root/'db'))
            self.assertEqual(seen['HYDRALAB_SECRET_STORE'],'memory')
            self.assertNotIn('FAKE_PROVIDER_KEY',seen)
            self.assertEqual(read.call_count,2)
            sleep.assert_called_once_with(0.2)
            health.assert_called_once_with(8765)
            ui.assert_called_once_with(8765,{'/':b'html'})
            remove.assert_called_once_with(root)
            child.close.assert_called_once()

    def test_invalid_complete_descriptor_fails_without_health_poll(self):
        for value in ({'pid':999,'host':'127.0.0.1','port':8765},{'pid':123,'host':'127.0.0.1','port':9000}):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                root=Path(directory);child=Mock(pid=123,exitcode=None);child.is_alive.return_value=False
                with patch.object(smoke.sys,'prefix','/fixture'), patch.object(smoke.sys,'base_prefix','/base'), patch.object(smoke,'expected_ui',return_value={'/':b''}), patch.object(smoke.tempfile,'mkdtemp',return_value=str(root)), patch.object(smoke,'verify_console_help'), patch.object(smoke.multiprocessing,'get_context') as ctx, patch.object(Path,'read_text',return_value=json.dumps(value)), patch.object(smoke,'verify_health') as health, patch.object(smoke.shutil,'rmtree') as remove:
                    ctx.return_value.Process.return_value=child
                    with self.assertRaises(ValueError): smoke.smoke(Path('fixture.whl'))
                health.assert_not_called();remove.assert_called_once_with(root)

    def test_unconfirmed_process_stop_retains_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);child=Mock(pid=123,exitcode=None);child.is_alive.return_value=True
            with patch.object(smoke.sys,'prefix','/fixture'), patch.object(smoke.sys,'base_prefix','/base'), patch.object(smoke,'expected_ui',return_value={'/':b''}), patch.object(smoke.tempfile,'mkdtemp',return_value=str(root)), patch.object(smoke,'verify_console_help'), patch.object(smoke.multiprocessing,'get_context') as ctx, patch.object(Path,'read_text',return_value=json.dumps({'pid':123,'host':'127.0.0.1','port':8765})), patch.object(smoke,'verify_health',side_effect=ValueError('health invalid')), patch.object(smoke.shutil,'rmtree') as remove:
                ctx.return_value.Process.return_value=child
                with self.assertRaisesRegex(RuntimeError,'scratch retained'): smoke.smoke(Path('fixture.whl'))
            remove.assert_not_called();child.close.assert_not_called()

    def test_uncertain_start_retains_scratch_and_restores_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);child=Mock(pid=None);child.start.side_effect=RuntimeError('synthetic start error')
            ambient={'PATH':'/synthetic/bin','HYDRA_HOME':'/synthetic/outside'}
            with patch.dict(os.environ,ambient,clear=True), patch.object(smoke.sys,'prefix','/fixture'), patch.object(smoke.sys,'base_prefix','/base'), patch.object(smoke,'expected_ui',return_value={'/':b''}), patch.object(smoke.tempfile,'mkdtemp',return_value=str(root)), patch.object(smoke,'verify_console_help'), patch.object(smoke.multiprocessing,'get_context') as ctx, patch.object(smoke.shutil,'rmtree') as remove:
                ctx.return_value.Process.return_value=child
                with self.assertRaisesRegex(RuntimeError,'start uncertain'): smoke.smoke(Path('fixture.whl'))
                self.assertEqual(dict(os.environ),ambient)
            remove.assert_not_called();child.close.assert_not_called()


if __name__ == '__main__':
    unittest.main()
