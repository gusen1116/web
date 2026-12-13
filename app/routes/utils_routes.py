"""
app/routes/utils_routes.py
-------------------------

Utility routes for port scanning and DNS lookups. The DNS lookup route
now declares the domain name as a route parameter instead of relying on
trailing whitespace. Additional comments explain the CSRF validation logic.
"""

from flask import Blueprint, request, Response, stream_with_context, jsonify, current_app, redirect, url_for
import socket
import ipaddress
import concurrent.futures
import json
import threading
import time
from collections import deque
from flask_wtf.csrf import validate_csrf

# Create the blueprint
utils_bp = Blueprint('utils_bp', __name__)

MAX_SCAN_PORTS = 2000
SCAN_WORKERS = 32


class ScanGuard:
    """Bound public scan traffic and simultaneous work within each app worker."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = deque()
        self.slots = threading.BoundedSemaphore(2)

    def allow_request(self, peer):
        now = time.monotonic()
        with self.lock:
            while self.requests and self.requests[0][0] <= now - 60:
                self.requests.popleft()
            if len(self.requests) >= 12 or sum(address == peer for _, address in self.requests) >= 4:
                return False
            self.requests.append((now, peer))
            return True


@utils_bp.record_once
def register_scan_guard(state):
    state.app.extensions['port_scan_guard'] = ScanGuard()


def scan_busy_response():
    response = jsonify({'error': '스캔 요청이 많습니다. 잠시 후 다시 시도해 주세요.'})
    response.status_code = 429
    response.headers['Retry-After'] = '60'
    return response


@utils_bp.before_request
def limit_scan_requests():
    if request.method == 'OPTIONS':
        return
    if request.endpoint in {'utils_bp.start_portscan', 'utils_bp.api_port_scan'}:
        if not current_app.extensions['port_scan_guard'].allow_request(request.remote_addr):
            return scan_busy_response()


def validate_scan_ports(ports):
    if not isinstance(ports, list) or not ports or len(ports) > MAX_SCAN_PORTS:
        raise ValueError('포트는 1개 이상 2000개 이하로 지정해주세요.')
    if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        raise ValueError('포트는 1부터 65535 사이의 정수여야 합니다.')
    return sorted(set(ports))


def acquire_scan_slot():
    slots = current_app.extensions['port_scan_guard'].slots
    if not slots.acquire(blocking=False):
        return None
    lock = threading.Lock()
    released = False

    def release():
        nonlocal released
        with lock:
            if not released:
                released = True
                slots.release()
    return release


def iter_scan_results(target_ip, ports):
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=SCAN_WORKERS)
    try:
        futures = {executor.submit(scan_port, target_ip, port): port for port in ports}
        for future in concurrent.futures.as_completed(futures):
            try:
                yield future.result()
            except Exception:
                yield {'port': futures[future], 'status': '스캔 실패', 'error': True}
    finally:
        # A disconnected stream must not continue all of its queued probes.
        executor.shutdown(wait=True, cancel_futures=True)

def is_valid_host(host: str) -> bool:
    """Return True if the given host is a valid hostname or IP address."""
    try:
        socket.gethostbyname(host)
        return True
    except (socket.gaierror, ValueError):
        return False

def resolve_public_scan_target(host: str) -> str:
    """Resolve *host* once and return a globally routable IPv4 address.

    Every returned address is checked so a hostname with mixed public/private
    DNS records cannot be used to reach an internal service.  Callers must pass
    the returned numeric address to ``scan_port`` to avoid a second DNS lookup.
    """
    if not isinstance(host, str) or not host.strip() or len(host) > 253:
        raise ValueError('유효하지 않거나 비어있는 호스트 이름/IP 주소입니다.')

    try:
        address_info = socket.getaddrinfo(
            host.strip(),
            None,
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
        )
    except (socket.gaierror, UnicodeError, ValueError, OSError) as exc:
        raise ValueError(f"호스트 이름 '{host}'을(를) 확인할 수 없습니다.") from exc

    addresses = {item[4][0] for item in address_info if item[4]}
    if not addresses:
        raise ValueError(f"호스트 이름 '{host}'을(를) 확인할 수 없습니다.")

    parsed_addresses = []
    for address in addresses:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError as exc:
            raise ValueError('호스트가 유효한 공개 IP 주소로 확인되지 않았습니다.') from exc
        if (
            parsed.version != 4
            or not parsed.is_global
            or parsed.is_private
            or parsed.is_loopback
            or parsed.is_link_local
            or parsed.is_multicast
            or parsed.is_reserved
            or parsed.is_unspecified
        ):
            raise ValueError('사설, 로컬 또는 비공개 IP 주소는 스캔할 수 없습니다.')
        parsed_addresses.append(parsed)

    return str(min(parsed_addresses, key=lambda address: int(address)))

def scan_port(host: str, port: int) -> dict:
    """Scan a single port and return its status."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            result = sock.connect_ex((host, port))
        if result == 0:
            return {'port': port, 'status': 'Open', 'error': False}
        else:
            return {'port': port, 'status': 'Closed', 'error': False}
    except Exception as e:
        return {'port': port, 'status': str(e), 'error': True}

@utils_bp.route('/portscanner', methods=['GET'])
def port_scanner_page():
    """Redirect the legacy page to the integrated diagnostics page."""
    return redirect(url_for('speedtest.speedtest_page'), code=302)

@utils_bp.route('/start_portscan', methods=['POST'])
def start_portscan():
    """Begin a port scan and stream results back to the client.

    CSRF validation is performed either via headers or form data depending on
    the content type. JSON requests must provide the token in headers.
    """
    try:
        csrf_token = request.headers.get('X-CSRFToken') or request.headers.get('X-CSRF-Token')
        if csrf_token:
            validate_csrf(csrf_token)
        elif request.form.get('csrf_token'):
            validate_csrf(request.form.get('csrf_token'))
        elif request.is_json:
            if not csrf_token:
                return Response(json.dumps({'error': 'CSRF 토큰이 필요합니다'}), status=403, mimetype='application/json')
    except Exception:
        return Response(json.dumps({'error': 'CSRF 검증 실패'}), status=403, mimetype='application/json')
    if request.is_json:
        data = request.get_json()
        if not isinstance(data, dict):
            return jsonify({'error': 'JSON 객체가 필요합니다.'}), 400
        host = data.get('host')
        ports_to_scan = data.get('ports', [])
        if isinstance(ports_to_scan, str):
            try:
                ports_to_scan = json.loads(ports_to_scan)
            except json.JSONDecodeError:
                return Response(json.dumps({'error': '유효하지 않은 포트 형식입니다.'}), status=400, mimetype='application/json')
    else:
        host = request.form.get('host')
        ports_json_str = request.form.get('ports')
        try:
            if not ports_json_str:
                return Response(json.dumps({'error': '포트 목록이 비어있습니다.'}), status=400, mimetype='application/json')
            ports_to_scan = json.loads(ports_json_str)
        except (json.JSONDecodeError, ValueError) as e:
            return Response(json.dumps({'error': f'유효하지 않은 포트 형식입니다: {e}'}), status=400, mimetype='application/json')
    if not host:
        return Response(json.dumps({'error': '유효하지 않거나 비어있는 호스트 이름/IP 주소입니다.'}), status=400, mimetype='application/json')
    try:
        ports_to_scan = validate_scan_ports(ports_to_scan)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    release = acquire_scan_slot()
    if release is None:
        return scan_busy_response()
    try:
        target_ip = resolve_public_scan_target(host)
    except ValueError as exc:
        release()
        return jsonify({'error': str(exc)}), 400
    except Exception:
        release()
        raise
    def generate_results():
        iterator = None
        try:
            total_ports = len(ports_to_scan)
            yield f"data: {json.dumps({'status': 'start', 'total': total_ports, 'host': host, 'ip': target_ip})}\n\n"
            iterator = iter_scan_results(target_ip, ports_to_scan)
            for scanned_count, data in enumerate(iterator, 1):
                data['progress'] = {
                    'current': scanned_count, 'total': total_ports,
                    'percentage': round(scanned_count / total_ports * 100, 1),
                }
                yield f"data: {json.dumps(data)}\n\n"
            yield f"data: {json.dumps({'status': 'finished', 'total_scanned': total_ports})}\n\n"
        finally:
            if iterator is not None:
                iterator.close()
            release()
    response = Response(stream_with_context(generate_results()), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['X-Accel-Buffering'] = 'no'
    response.call_on_close(release)
    return response

@utils_bp.route('/api/dns-lookup/<domain_name>')
def dns_lookup(domain_name: str):
    """Perform a DNS lookup for the given domain and return its IP addresses."""
    if not domain_name or not is_valid_host(domain_name):
        return jsonify({'error': '유효하지 않거나 비어있는 도메인 이름입니다.'}), 400
    try:
        results = socket.getaddrinfo(domain_name, None)
        ip_addresses = sorted(list({res[4][0] for res in results}))
        if not ip_addresses:
            return jsonify({'error': f"'{domain_name}'에 대한 IP 주소를 찾을 수 없습니다."}), 404
        return jsonify({'domain': domain_name, 'ip_addresses': ip_addresses})
    except socket.gaierror:
        return jsonify({'error': f"호스트 이름 '{domain_name}'을(를) 확인할 수 없습니다."}), 404
    except Exception as e:
        current_app.logger.error(f"DNS 조회 중 오류 발생: {e}")
        return jsonify({'error': 'DNS 조회 중 서버 오류가 발생했습니다.'}), 500

@utils_bp.route('/api/utils/port_scan', methods=['GET'])
def api_port_scan():
    """Perform a simple port scan via the API (non-streaming)."""
    host = request.args.get('host')
    ports_str = request.args.get('ports', '')
    if len(ports_str) > 16000:
        return jsonify({'error': '포트 목록이 너무 깁니다.'}), 400
    if not host:
        return jsonify({'error': '호스트를 지정해주세요.'}), 400
    ports_to_scan: list[int] = []
    try:
        for port_part in ports_str.split(','):
            port_part = port_part.strip()
            if '-' in port_part:
                start, end = map(int, port_part.split('-'))
                if start > end:
                    start, end = end, start
                if end - start + 1 > MAX_SCAN_PORTS or not 1 <= start <= end <= 65535:
                    return jsonify({'error': '포트 범위가 너무 큽니다. 최대 2000개까지 가능합니다.'}), 400
                ports_to_scan.extend(range(start, end + 1))
            elif port_part:
                ports_to_scan.append(int(port_part))
            if len(ports_to_scan) > MAX_SCAN_PORTS:
                return jsonify({'error': '최대 2000개까지 가능합니다.'}), 400
    except ValueError:
        return jsonify({'error': '잘못된 포트 형식입니다.'}), 400
    try:
        ports_to_scan = validate_scan_ports(ports_to_scan)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    release = acquire_scan_slot()
    if release is None:
        return scan_busy_response()
    try:
        target_ip = resolve_public_scan_target(host)
        results = {'host': host, 'ip': target_ip, 'open': [], 'closed': [], 'errors': []}
        for result in iter_scan_results(target_ip, ports_to_scan):
            key = 'errors' if result['error'] else ('open' if result['status'] == 'Open' else 'closed')
            results[key].append(result['port'])
        for key in ('open', 'closed', 'errors'):
            results[key].sort()
        return jsonify(results)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    finally:
        release()
