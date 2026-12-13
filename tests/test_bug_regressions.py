import json
import os
import re
import io
import runpy
import tempfile
import unittest
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from contextlib import redirect_stdout

from flask import Flask

from app import create_app
from app.app_config import DevelopmentConfig, ProductionConfig
from app.routes.utils_routes import utils_bp, validate_scan_ports
from app.services.text_service import get_all_text_posts, get_text_post, render_content


class ScanRegressionTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config['TESTING'] = True
        self.app.register_blueprint(utils_bp)
        self.client = self.app.test_client()
        resolver = patch('app.routes.utils_routes.resolve_public_scan_target', return_value='93.184.216.34')
        self.resolver = resolver.start()
        self.addCleanup(resolver.stop)
        scanner = patch('app.routes.utils_routes.scan_port', side_effect=lambda host, port: {
            'port': port, 'status': 'Open' if port == 80 else 'Closed', 'error': False,
        })
        self.scanner = scanner.start()
        self.addCleanup(scanner.stop)

    def test_all_requested_ports_are_returned(self):
        response = self.client.get('/api/utils/port_scan?host=example.com&ports=1-101')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['open'], [80])
        self.assertEqual(len(response.json['closed']), 100)
        self.assertEqual(self.scanner.call_count, 101)

    def test_invalid_ports_are_rejected_before_dns_or_network(self):
        for ports in ('0', '65536', '1-65536', ''):
            response = self.client.get('/api/utils/port_scan', query_string={'host': 'example.com', 'ports': ports})
            self.assertEqual(response.status_code, 400, ports)
        self.resolver.assert_not_called()
        self.scanner.assert_not_called()
        for ports in ([True], [1.5], [-1], [], list(range(1, 2002))):
            with self.assertRaises(ValueError):
                validate_scan_ports(ports)

    def test_rate_limit_is_shared_between_both_endpoints(self):
        for _ in range(4):
            response = self.client.get('/api/utils/port_scan?host=example.com&ports=80')
            self.assertEqual(response.status_code, 200)
        response = self.client.post('/start_portscan', data={'host': 'example.com', 'ports': '[80]'})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['Retry-After'], '60')
        self.assertEqual(self.scanner.call_count, 4)

    def test_concurrent_limit_rejects_before_dns(self):
        slots = self.app.extensions['port_scan_guard'].slots
        slots.acquire()
        slots.acquire()
        try:
            response = self.client.get('/api/utils/port_scan?host=example.com&ports=80')
            self.assertEqual(response.status_code, 429)
            self.resolver.assert_not_called()
        finally:
            slots.release()
            slots.release()

    def test_stream_keeps_events_and_releases_slot_on_disconnect(self):
        response = self.client.post('/start_portscan', data={'host': 'example.com', 'ports': '[80,443]'}, buffered=True)
        events = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith('data: ')]
        self.assertEqual(events[0]['status'], 'start')
        self.assertEqual(events[-1], {'status': 'finished', 'total_scanned': 2})
        self.assertEqual({event['port'] for event in events if 'port' in event}, {80, 443})
        response.close()
        response = self.client.post('/start_portscan', data={'host': 'example.com', 'ports': '[80]'}, buffered=False)
        response.close()
        slots = self.app.extensions['port_scan_guard'].slots
        self.assertTrue(slots.acquire(blocking=False))
        self.assertTrue(slots.acquire(blocking=False))
        slots.release()
        slots.release()

    def test_rate_limit_expires_and_global_limit_bounds_multiple_clients(self):
        guard = self.app.extensions['port_scan_guard']
        with patch('app.routes.utils_routes.time.monotonic', return_value=100):
            for peer in range(12):
                self.assertTrue(guard.allow_request(str(peer)))
            self.assertFalse(guard.allow_request('another-peer'))
        with patch('app.routes.utils_routes.time.monotonic', return_value=161):
            self.assertTrue(guard.allow_request('another-peer'))


class PostRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.posts = self.root / 'posts'
        self.posts.mkdir()
        self.app = create_app('testing')
        self.app.config['POSTS_DIR'] = str(self.posts)

    def test_sibling_directory_symlink_is_not_published(self):
        sibling = self.root / 'posts_private'
        sibling.mkdir()
        (sibling / 'secret.txt').write_text('private fixture', encoding='utf-8')
        (self.posts / 'linked.txt').symlink_to(sibling / 'secret.txt')
        with self.app.app_context():
            self.assertEqual(get_all_text_posts(), [])

    def test_missing_and_invalid_dates_use_stable_file_timestamp(self):
        for metadata in ('', '[date: 2026-08-020]\n'):
            path = self.posts / 'sample.txt'
            path.write_text(metadata + 'body', encoding='utf-8')
            os.utime(path, (1700000000, 1700000000))
            with self.app.app_context():
                first = get_text_post(self.posts, path.name)
                second = get_text_post(self.posts, path.name)
                self.assertEqual(first.date, datetime.fromtimestamp(1700000000))
                self.assertEqual(first.date, second.date)
        path.write_text('[date: 2025-01-02]\nbody', encoding='utf-8')
        with self.app.app_context():
            self.assertEqual(get_text_post(self.posts, path.name).date, datetime(2025, 1, 2))

    def test_underscore_tag_link_stays_accessible(self):
        (self.posts / 'sample.txt').write_text('[title: Tag fixture]\n[tags: python_flask]\nbody', encoding='utf-8')
        response = self.app.test_client().get('/posts/tag/python_flask')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Tag fixture', response.get_data(as_text=True))

    def test_missing_sanitizer_cannot_enable_raw_html(self):
        with self.app.app_context(), patch('app.services.text_service.BLEACH_AVAILABLE', False):
            rendered = str(render_content('<img src="x" onerror="alert(1)">'))
            self.assertNotIn('<img', rendered)


class PageScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script':
            self.scripts.append(attrs)
        if tag == 'link' and attrs.get('rel') == 'stylesheet':
            self.styles.append(attrs['href'])


class CspRegressionTests(unittest.TestCase):
    def test_lan_launcher_never_enables_the_web_debugger(self):
        with patch.dict(os.environ, {'FLASK_CONFIG': 'testing', 'FLASK_DEBUG': '1'}), patch('flask.Flask.run') as run, redirect_stdout(io.StringIO()):
            runpy.run_path(str(Path(__file__).resolve().parents[1] / 'run.py'), run_name='__main__')
        self.assertFalse(run.call_args.kwargs['debug'])
        self.assertFalse(run.call_args.kwargs['use_debugger'])
        self.assertEqual(run.call_args.kwargs['host'], '0.0.0.0')

    def test_development_policy_does_not_modify_production(self):
        self.assertNotIn('upgrade-insecure-requests', DevelopmentConfig.CSP)
        self.assertIn('upgrade-insecure-requests', ProductionConfig.CSP)
        self.assertNotIn('http://0.0.0.0:4000', ProductionConfig.CSP['connect-src'])

    def test_pages_keep_scripts_authorized_and_styles_available(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'sample.txt').write_text('[title: CSP fixture]\nhello', encoding='utf-8')
            app = create_app('development')
            app.config.update(POSTS_DIR=str(root), GALLERY_PHOTOS_DIR=str(root / 'empty-gallery'))
            client = app.test_client()
            for path in ('/', '/about', '/posts/', '/posts/sample', '/gallery/', '/speedtest/', '/simulation/particles', '/missing'):
                with self.subTest(path=path):
                    response = client.get(path, base_url='http://10.12.2.15:4000')
                    self.assertEqual(response.status_code, 404 if path == '/missing' else 200)
                    csp = response.headers['Content-Security-Policy']
                    script_policy = next(part.strip() for part in csp.split(';') if part.strip().startswith('script-src '))
                    nonce = re.search(r"'nonce-([^']+)'", script_policy).group(1)
                    self.assertNotIn("'unsafe-inline'", script_policy)
                    self.assertNotIn('upgrade-insecure-requests', csp)
                    parsed = PageScripts()
                    parsed.feed(response.get_data(as_text=True))
                    for script in parsed.scripts:
                        if not script.get('src', '').startswith('/'):
                            self.assertEqual(script.get('nonce'), nonce)
                    for url in parsed.styles:
                        if url.startswith('/'):
                            css = client.get(url)
                            self.assertEqual(css.status_code, 200, url)
                            self.assertEqual(css.mimetype, 'text/css')
                            css.close()
            self.assertNotEqual(client.get('/').headers['Content-Security-Policy'], client.get('/').headers['Content-Security-Policy'])


if __name__ == '__main__':
    unittest.main()
