"""Direct HTTPS requests for sources that work without the browser (see AGENTS.md).

Every request is booked in the same page budget as a browser visit and fails the same way: a refusal
(401/403/429) is browser.Blocked and pauses the site, anything else retries this one query.
"""

import asyncio
import json
import re
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener, urlopen

from . import cadence
from .browser import BLOCK, REFUSAL_STATUSES, Blocked, NotFound, Unreadable, note

BROWSER_UA = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/140.0.0.0 Safari/537.36'
)
TIMEOUT = 20
MAX_BYTES = 3_000_000


def ssl_context():
    """The system's certificates; certifi's where installed (Python from python.org on macOS has none)."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


_SSL = ssl_context()


def _http_error(error: HTTPError):
    if error.code in REFUSAL_STATUSES:
        return Blocked(
            f'Anbieter blockiert den Abruf (HTTP {error.code}). Kein Verbindungsfehler; später erneut versuchen.'
        )
    if error.code in (404, 410):
        return NotFound(f'Anbieter antwortet mit HTTP {error.code}.')
    return RuntimeError(f'Anbieter antwortet mit HTTP {error.code}.')


def _download(url, headers, data):
    request = Request(url, data=data, headers=headers, method='POST' if data is not None else 'GET')
    try:
        with urlopen(request, timeout=TIMEOUT, context=_SSL) as response:
            note(status=response.status)
            raw = response.read(MAX_BYTES + 1)
    except HTTPError as error:
        note(status=error.code)
        raise _http_error(error) from None
    except (URLError, TimeoutError, OSError) as error:
        note(text=f'{type(error).__name__}: {getattr(error, "reason", error)}'[:300])  # shown under "Details"
        raise RuntimeError('Anbieter derzeit nicht erreichbar.') from None
    if len(raw) > MAX_BYTES:
        raise RuntimeError('Antwort des Anbieters ist zu groß.')
    return raw


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _redirect(url, headers):
    opener = build_opener(HTTPSHandler(context=_SSL), _NoRedirect())
    request = Request(url, headers=headers)
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            note(status=response.status, final_url=response.url)
            return response.url
    except HTTPError as error:
        note(status=error.code)
        location = error.headers.get('Location') if error.headers else None
        if error.code in (301, 302, 303, 307, 308) and location:
            target = urljoin(url, location)
            note(final_url=target)
            return target
        raise _http_error(error) from None
    except (URLError, TimeoutError, OSError) as error:
        note(text=f'{type(error).__name__}: {getattr(error, "reason", error)}'[:300])  # shown under "Details"
        raise RuntimeError('Anbieter derzeit nicht erreichbar.') from None


async def get(source, url, headers=None, data=None, follow=False, kind='page'):
    """The body of one booked request to SOURCE's site, from its KIND of budget. FOLLOW marks a further
    request of the same fetch."""
    try:
        cadence.book(source, kind)
    except cadence.Deferred as exc:
        raise cadence.Deferred(exc.until, continuation=follow) from None
    note(stage='Seite laden', url=url, status=None, final_url=None, title=None, text=None, cards=None)
    return await asyncio.to_thread(_download, url, {'User-Agent': BROWSER_UA, **(headers or {})}, data)


async def redirect_url(source, url, follow=False):
    """The redirect target (or final URL on 2xx) of one booked request, without following redirects or
    reading the response body."""
    try:
        cadence.book(source, 'page')
    except cadence.Deferred as exc:
        raise cadence.Deferred(exc.until, continuation=follow) from None
    note(stage='Seite laden', url=url, status=None, final_url=None, title=None, text=None, cards=None)
    headers = {
        'User-Agent': BROWSER_UA,
        'Accept': 'text/html,application/xhtml+xml',
        'Accept-Language': 'de-DE,de;q=0.9',
    }
    return await asyncio.to_thread(_redirect, url, headers)


async def get_json(source, url, headers=None, data=None, follow=False, kind='page'):
    raw = await get(source, url, {'Accept': 'application/json', **(headers or {})}, data, follow, kind)
    try:
        return json.loads(raw)
    except ValueError:
        raise Unreadable('Antwort des Anbieters nicht lesbar (Schnittstelle geändert?).') from None


async def get_html(source, url, follow=False):
    headers = {'Accept': 'text/html,application/xhtml+xml', 'Accept-Language': 'de-DE,de;q=0.9'}
    html = (await get(source, url, headers, None, follow)).decode('utf-8', errors='replace')
    # A security check answered with 200 must not read as a page: only its headings, scripts may name a captcha.
    headings = ' '.join(re.findall(r'<(?:title|h1)\b[^>]*>(.*?)</(?:title|h1)>', html, re.S | re.I))
    if BLOCK.search(re.sub(r'<[^>]+>', ' ', headings)):
        raise Blocked('Anbieter verlangt eine Sicherheitsprüfung. Später erneut versuchen.')
    return html
