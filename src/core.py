import base64
import hashlib
import ipaddress
import os
import re
import socket
import subprocess
import sys
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlparse

MAX_HTML = 1_000_000
MAX_HEIGHT = 10000
MAX_IMAGE_BYTES = 6_000_000


class _NoBrowser(Exception):
    pass


@lru_cache(maxsize=512)
def _blocked_host(host):
    h = (host or '').strip('[]').lower()
    if not h or h == 'localhost' or h.endswith('.localhost') or h.endswith('.internal'):
        return True
    try:
        infos = socket.getaddrinfo(h, None)
    except OSError:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split('%')[0])
        except ValueError:
            continue
        if not ip.is_global:
            return True
    return False


def _int(data, key, default, lo, hi):
    v = data.get(key, default)
    if v is None:
        v = default
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f'"{key}" must be an integer')
    if v < lo or v > hi:
        raise ValueError(f'"{key}" must be between {lo} and {hi}')
    return v


def _bool(data, key, default):
    v = data.get(key, default)
    if v is None:
        return default
    if not isinstance(v, bool):
        raise ValueError(f'"{key}" must be true or false')
    return v


def _row(source, url, fmt, width, height):
    return {
        'status': 'ok',
        'source': source,
        'url': url,
        'finalUrl': '',
        'httpStatus': None,
        'title': '',
        'format': fmt,
        'width': width,
        'height': height,
        'imageBytes': 0,
        'imageSha256': '',
        'changed': None,
        'imageBase64': '',
        'capturedAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'message': '',
    }


def _install_browser():
    # Fallback only: the production image already ships Chromium. Installs into /tmp.
    path = '/tmp/pw-browsers'
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = path
    try:
        res = subprocess.run([sys.executable, '-m', 'playwright', 'install', 'chromium'],
                             capture_output=True, timeout=600, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def _capture(row, url, html, width, height, full_page, fmt, quality, wait_ms, timeout_s):
    from playwright.sync_api import Error as PwError
    from playwright.sync_api import TimeoutError as PwTimeout
    from playwright.sync_api import sync_playwright

    def handler(route):
        u = route.request.url
        p = urlparse(u)
        if p.scheme in ('http', 'https'):
            if _blocked_host(p.hostname):
                route.abort()
                return
        elif p.scheme in ('file', 'ftp'):
            route.abort()
            return
        route.continue_()

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=['--no-sandbox'])
        except PwError as e:
            msg = str(e)
            if 'Executable' in msg and 'exist' in msg:
                raise _NoBrowser()
            row['status'] = 'fetch_failed'
            row['message'] = 'could not start browser: ' + (msg.splitlines()[0][:200] if msg else 'unknown error')
            return None
        try:
            ctx = browser.new_context(viewport={'width': width, 'height': height}, device_scale_factor=1)
            page = ctx.new_page()
            page.route('**/*', handler)
            try:
                if url:
                    resp = page.goto(url, wait_until='load', timeout=timeout_s * 1000)
                    if resp is not None:
                        row['httpStatus'] = resp.status
                else:
                    page.set_content(html, wait_until='load', timeout=timeout_s * 1000)
                if wait_ms:
                    page.wait_for_timeout(wait_ms)
                row['title'] = page.title()
                row['finalUrl'] = page.url if url else ''
                kwargs = {'type': fmt}
                if fmt == 'jpeg':
                    kwargs['quality'] = quality
                if full_page:
                    scroll_h = page.evaluate(
                        'Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)')
                    h = max(height, min(int(scroll_h), MAX_HEIGHT))
                    kwargs['full_page'] = True
                    kwargs['clip'] = {'x': 0, 'y': 0, 'width': width, 'height': h}
                    row['height'] = h
                return page.screenshot(**kwargs)
            except PwTimeout:
                row['status'] = 'timeout'
                row['message'] = 'page did not load within timeoutSecs'
                return None
            except PwError as e:
                row['status'] = 'fetch_failed'
                row['message'] = str(e).splitlines()[0][:300] if str(e) else 'browser error'
                return None
        finally:
            browser.close()


def run(data: dict) -> list[dict]:
    if not isinstance(data, dict):
        raise ValueError('input must be an object')
    url = data.get('url')
    html = data.get('html')
    if url is not None and not isinstance(url, str):
        raise ValueError('"url" must be a string')
    if html is not None and not isinstance(html, str):
        raise ValueError('"html" must be a string')
    has_url = isinstance(url, str) and url.strip() != ''
    has_html = isinstance(html, str) and html.strip() != ''
    if has_url == has_html:
        raise ValueError('provide exactly one of "url" or "html"')
    if has_url:
        url = url.strip()
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError('"url" must start with http:// or https:// and contain a host name')
        if _blocked_host(parsed.hostname):
            raise ValueError('"url" points to localhost or a private network address, which is not allowed')
    else:
        url = ''
        if len(html) > MAX_HTML:
            raise ValueError(f'"html" is longer than {MAX_HTML} characters')

    width = _int(data, 'width', 1280, 200, 3840)
    height = _int(data, 'height', 720, 200, 2160)
    wait_ms = _int(data, 'waitMs', 0, 0, 30000)
    timeout_s = _int(data, 'timeoutSecs', 30, 5, 120)
    quality = _int(data, 'jpegQuality', 80, 1, 100)
    full_page = _bool(data, 'fullPage', False)
    include_image = _bool(data, 'includeImage', True)
    fmt = data.get('format', 'png')
    if fmt is None:
        fmt = 'png'
    if fmt not in ('png', 'jpeg'):
        raise ValueError('"format" must be png or jpeg')
    prev = data.get('previousHash')
    if prev is not None and prev != '':
        if not isinstance(prev, str) or not re.fullmatch(r'[0-9a-f]{64}', prev):
            raise ValueError('"previousHash" must be a 64-character lowercase hex SHA-256')
    else:
        prev = None

    source = 'url' if url else 'html'
    row = _row(source, url, fmt, width, height)
    args = (row, url, html, width, height, full_page, fmt, quality, wait_ms, timeout_s)

    try:
        img = _capture(*args)
    except _NoBrowser:
        if not _install_browser():
            row['status'] = 'browser_unavailable'
            row['message'] = 'Chromium is not installed and could not be downloaded'
            return [row]
        try:
            img = _capture(*args)
        except _NoBrowser:
            row['status'] = 'browser_unavailable'
            row['message'] = 'Chromium is not installed and could not be downloaded'
            return [row]
    if img is None:
        return [row]

    digest = hashlib.sha256(img).hexdigest()
    row['imageBytes'] = len(img)
    row['imageSha256'] = digest
    if prev is not None:
        row['changed'] = digest != prev
    if row['httpStatus'] is not None and row['httpStatus'] >= 400:
        row['status'] = 'http_error'
        row['message'] = f'server answered HTTP {row["httpStatus"]}; screenshot of the response page is included'
    if include_image:
        if len(img) <= MAX_IMAGE_BYTES:
            row['imageBase64'] = base64.b64encode(img).decode('ascii')
        else:
            row['message'] = (row['message'] + ' ' if row['message'] else '') + 'image too large to embed; imageBase64 omitted'
    return [row]
