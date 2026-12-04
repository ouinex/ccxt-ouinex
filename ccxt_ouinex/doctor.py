"""`python -m ccxt_ouinex doctor [--demo] [--write-probes] [--wallet NAME_OR_ID] [--report FILE]`: is my setup right, does my key have the right permissions,
which wallet, live or demo. One line per check (OK, WARN or FAIL), each WARN / FAIL followed by one line saying what to do.

Tooling that sits NEXT to the exchange class: it only uses the public methods of `ccxt_ouinex.ouinex` and never changes how the class behaves.

  * public checks need no key; the private part runs only when OUINEX_API_KEY and OUINEX_API_SECRET are set (the standard variable names);
  * nothing is ever created, cancelled, closed or changed: the permission probes are reads and writes aimed at an
    instrument or an id that does not exist. The write probes go out on the demo platform (--demo), or on the live platform only with --write-probes;
  * the number of requests is counted and printed (the connector paces itself);
  * --report writes the same lines plus versions, OS, timings and the masked error texts: no key, no secret, no token.

Exit code: 0 when nothing FAILs, 1 otherwise.
"""
import argparse
import importlib.metadata
import importlib.util
import os
import platform
import re
import sys
import time
from datetime import datetime, timezone

from ccxt_ouinex import keycheck
from ccxt_ouinex.base import IP_REFUSED_PATTERN, KEY_REFUSED_PATTERN

OK, WARN, FAIL = 'OK', 'WARN', 'FAIL'
KEY_VARIABLE, SECRET_VARIABLE = 'OUINEX_API_KEY', 'OUINEX_API_SECRET'  # the standard variable names
CLOCK_WARN_MS = 5000          # a few seconds: the platform's time has a resolution of one second, and a session token needs a close clock
REQUESTS_WARN = 30            # a full run with a key stays well under this
WS_TIMEOUT_MS = 10000         # the public order-book read of the WebSocket check
SEND_THE_REPORT = "run it again with --report report.txt and send report.txt to desk@ouinex.com (it shows the wallet balance and the number of open positions, and holds no key, secret or token)"


# ---------------------------------------------------------------------- versions and ranges

def version_tuple(text):
    """'4.5.89' -> (4, 5, 89); non-numeric tails are ignored ('2026.9rc1' -> (2026, 9))"""
    numbers = []
    for part in str(text).split('.'):
        found = re.match(r'\d+', part)
        if not found:
            break
        numbers.append(int(found.group(0)))
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def satisfies(version, specifier):
    """True when `version` meets every clause of a specifier such as '>=4.5.66,<4.6' or '==2026.9' (>=, <=, >, <, ==, !=)"""
    have = version_tuple(version)
    for clause in [c.strip() for c in specifier.split(',') if c.strip()]:
        found = re.match(r'(>=|<=|==|!=|>|<)\s*(.+)$', clause)
        if not found:
            continue
        operator, wanted = found.group(1), version_tuple(found.group(2))
        if not {'>=': have >= wanted, '<=': have <= wanted, '==': have == wanted, '!=': have != wanted, '>': have > wanted, '<': have < wanted}[operator]:
            return False
    return True


# ccxt versions the connector was actually run against (the range of pyproject.toml is wider on purpose: other tools pin their own ccxt).
# PINNED_CCXT is the one to install on a fresh machine. ONE place: the doctor, the docs and the doc checks all read this.
TESTED_CCXT = ('4.5.89', '4.5.84', '4.5.66')
PINNED_CCXT = TESTED_CCXT[0]
TESTED_CCXT_NOTE = '4.5.89 with orders, 4.5.84 in the Freqtrade image, 4.5.66 read-only'


def declared_ranges():
    """{'python': '>=3.10', 'ccxt': '>=4.5.66,<4.6', 'freqtrade': '==2026.9'} from pyproject.toml when this is a source tree, else from the installed
    package's metadata. A name that cannot be found is simply absent."""
    texts = []
    pyproject = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'pyproject.toml')
    if os.path.isfile(pyproject):
        with open(pyproject, encoding='utf-8') as f:
            text = f.read()
        if re.search(r'^name\s*=\s*"ccxt-ouinex"', text, re.MULTILINE):
            texts.append(text)
    ranges = {}
    for text in texts:
        for name, pattern in (('python', r'^requires-python\s*=\s*"([^"]*)"'), ('ccxt', r'^dependencies\s*=\s*\[[^\]]*?"ccxt([^"]*)"'),
                              ('freqtrade', r'^freqtrade\s*=\s*\[[^\]]*?"freqtrade([^"]*)"')):
            found = re.search(pattern, text, re.MULTILINE)
            if found:
                ranges[name] = found.group(1).strip()
    if 'ccxt' not in ranges:
        try:
            meta = importlib.metadata.metadata('ccxt-ouinex')
            if meta.get('Requires-Python'):
                ranges.setdefault('python', meta['Requires-Python'])
            for line in importlib.metadata.requires('ccxt-ouinex') or []:
                found = re.match(r'(ccxt|freqtrade)\s*\(?([<>=!][^;)]*)\)?\s*(;.*)?$', line)
                if found and not (found.group(1) == 'ccxt' and found.group(3) and 'freqtrade' in found.group(3)):
                    ranges.setdefault(found.group(1), found.group(2).replace(' ', ''))
        except importlib.metadata.PackageNotFoundError:
            pass
    return ranges


def installed_version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


# ---------------------------------------------------------------------- the doctor

class Doctor(object):
    def __init__(self, out=print, clock=time.time):
        self.out = out
        self.clock = clock
        self.results = []     # (status, text, fix, error text)
        self.timings = []     # (label, seconds)
        self.requests = 0
        self.ex = None
        self.demo = False
        self.verdict = ''

    def add(self, status, text, fix=None, error=None):
        self.results.append((status, text, fix, error))
        self.out('%-5s %s' % (status, text))
        if fix and status != OK:
            self.out('      -> ' + fix)

    def timed(self, label, function):
        started = self.clock()
        try:
            return function()
        finally:
            self.timings.append((label, self.clock() - started))

    def masked(self, error):
        text = '%s: %s' % (type(error).__name__, error)
        return self.ex.redact(text) if self.ex is not None else text

    def failed(self):
        return any(r[0] == FAIL for r in self.results)

    # -- a. versions and registration
    def check_versions(self):
        import ccxt
        import ccxt_ouinex
        ranges = declared_ranges()
        python = platform.python_version()
        need = ranges.get('python')
        if need and not satisfies(python, need):
            self.add(FAIL, 'Python %s (the connector needs %s)' % (python, need), 'install a newer Python and reinstall the connector in a virtual environment built with it.')
        else:
            self.add(OK, 'Python %s' % python)
        have = getattr(ccxt, '__version__', '?')
        wanted = ranges.get('ccxt')
        if wanted is None:
            self.add(OK, 'ccxt %s (supported range not found)' % have)
        elif satisfies(have, wanted) and have not in TESTED_CCXT:
            self.add(WARN, 'ccxt %s: inside the supported range but not a tested version (tested: %s); the connector overrides CCXT internals' % (have, TESTED_CCXT_NOTE),
                     "pip install 'ccxt==%s'" % PINNED_CCXT)
        elif satisfies(have, wanted):
            self.add(OK, 'ccxt %s (supported: %s)' % (have, wanted))
        else:
            self.add(WARN, 'ccxt %s is outside the supported range %s' % (have, wanted),
                     "install a supported version: pip install 'ccxt%s'. Other versions were not tested and the connector overrides CCXT internals." % wanted)
        self.add(OK, 'ccxt-ouinex (the connector) %s' % ccxt_ouinex.__version__)
        freqtrade = installed_version('freqtrade')
        pin = ranges.get('freqtrade')
        if freqtrade is None:
            self.add(OK, 'Freqtrade: not installed (only the Freqtrade adapter needs it)')
        elif pin and not satisfies(freqtrade, pin):
            self.add(WARN, 'Freqtrade %s (tested: %s)' % (freqtrade, pin.lstrip('=')),
                     "install the tested version: pip install 'ccxt-ouinex[freqtrade]'. Another version may work but was not tested.")
        else:
            self.add(OK, 'Freqtrade %s (tested: %s)' % (freqtrade, pin.lstrip('=') if pin else '?'))
        import ccxt.async_support as ccxt_async
        sync_ok = getattr(ccxt, 'ouinex', None) is not None and not isinstance(getattr(ccxt, 'ouinex'), type(sys))
        async_ok = getattr(ccxt_async, 'ouinex', None) is not None and not isinstance(getattr(ccxt_async, 'ouinex'), type(sys))
        hook = 'ccxt_ouinex_autoload' in sys.modules
        if sync_ok and async_ok:
            if freqtrade is not None and not hook:
                self.add(WARN, 'ccxt.ouinex and ccxt.async_support.ouinex resolve, but the start-up hook is not active',
                         "the bare 'freqtrade' command will not know Ouinex: reinstall with 'pip install .' (not editable) in the environment Freqtrade runs in, "
                         "or use the 'freqtrade-ouinex' command.")
            else:
                self.add(OK, 'ccxt.ouinex and ccxt.async_support.ouinex resolve (start-up hook %s)' % ('active' if hook else 'not active, not needed for your own scripts'))
        else:
            self.add(WARN, 'ccxt.ouinex does not resolve (sync: %s, async: %s)' % ('yes' if sync_ok else 'no', 'yes' if async_ok else 'no'),
                     "the automatic registration is off (CCXT_OUINEX_NO_AUTOREGISTER is set?): unset it, or call ccxt_ouinex.register() before using ccxt.ouinex.")

    # -- b. the way out to official CCXT
    def check_exit_path(self):
        import ccxt
        native = []
        for name in ('ccxt.ouinex', 'ccxt.async_support.ouinex'):
            try:
                spec = importlib.util.find_spec(name)
            except (ImportError, ValueError, AttributeError):
                spec = None
            origin = getattr(spec, 'origin', None) or ''
            if spec is not None and 'ccxt_ouinex' not in origin.replace('\\', '/').split('/') and 'ccxt_ouinex' not in origin:
                native.append(name)
        current = getattr(ccxt, 'ouinex', None)
        foreign = isinstance(current, type) and not str(getattr(current, '__module__', '')).startswith('ccxt_ouinex')
        if native or foreign:
            self.add(WARN, 'your ccxt includes Ouinex natively; ccxt-ouinex may no longer be needed',
                     'to use the official CCXT class, uninstall ccxt-ouinex (pip uninstall ccxt-ouinex) or set CCXT_OUINEX_NO_AUTOREGISTER=1; nothing was changed here (ccxt-ouinex still takes the name ccxt.ouinex while it is installed).')
        else:
            self.add(OK, 'official CCXT has no Ouinex class of its own (ccxt-ouinex provides it)')

    # -- c. the platform
    def check_platform(self, demo):
        ex = self.ex
        hosts = ', '.join(sorted({re.sub(r'^https?://', '', str(u)).split('/')[0] for u in ex.urls['api'].values()}))
        try:
            markets = self.timed('load_markets', ex.load_markets)
        except Exception as e:  # noqa: BLE001 every failure of the first request is reported, never raised
            self.add(FAIL, 'platform (%s): the public markets could not be loaded' % ('demo' if demo else 'live'), self.network_fix(e, demo), self.masked(e))
            return False
        seconds = dict(self.timings)['load_markets']
        self.add(OK, 'platform %s (%s): %d markets loaded in %.1f s' % ('demo' if demo else 'live', hosts, len(markets), seconds))
        return True

    # -- c2. the WebSocket path of fetch_order_book (public, no key: nothing private is ever sent)
    def check_websocket(self):
        import ccxt
        from urllib.parse import urlsplit
        ex = self.ex
        markets = ex.markets or {}
        symbol = 'BTC/USD:USD' if 'BTC/USD:USD' in markets else next((k for k, m in markets.items() if m.get('swap')), None) or next(iter(markets), None)
        if symbol is None:
            return
        api = ex.order_book_request(ex.market(symbol))[0]
        parts = urlsplit(ex.ws_url(api))
        where = '%s:%s' % (parts.hostname, parts.port or (443 if parts.scheme == 'wss' else 80))
        previous = ex.options.get('wsTimeout')
        ex.options['wsTimeout'] = WS_TIMEOUT_MS
        try:
            self.timed('websocket order book', lambda: ex.fetch_order_book(symbol, 1))
        except ccxt.NotSupported as e:
            self.add(FAIL, 'WebSocket: the order book needs the websockets package', "pip install 'websockets>=12'", self.masked(e))
            return
        except ccxt.BaseError as e:
            self.add(FAIL, 'WebSocket (wss) to %s failed: no order book read (waited up to %d s)' % (where, WS_TIMEOUT_MS // 1000),
                     'the network or a proxy blocks WebSocket (wss) to %s; fetch_order_book and the Freqtrade order book need it: allow it, or use another network.' % where,
                     self.masked(e))
            return
        finally:
            if previous is None:
                ex.options.pop('wsTimeout', None)
            else:
                ex.options['wsTimeout'] = previous
        seconds = dict(self.timings)['websocket order book']
        self.add(OK, 'WebSocket (wss) to %s: public order book of %s read in %.1f s' % (where, symbol, seconds))

    def network_fix(self, error, demo):
        import ccxt
        if isinstance(error, ccxt.RateLimitExceeded):
            return 'the platform asked to slow down: wait one minute and run the doctor again.'
        if isinstance(error, ccxt.ExchangeNotAvailable):
            return 'the platform answered with a server error (maintenance?): try again in a few minutes.'
        if isinstance(error, ccxt.NetworkError):
            return 'no answer from the platform: check your internet connection, proxy or firewall (HTTPS to the platform hosts), then try again.'
        return SEND_THE_REPORT + '.'

    # -- d. clock
    def check_clock(self):
        import ccxt
        ex = self.ex
        if not ex.has.get('fetchTime'):
            return
        before = self.clock()
        try:
            server = ex.fetch_time()
        except ccxt.BaseError as e:
            self.add(WARN, 'clock: the platform time could not be read', self.network_fix(e, False), self.masked(e))
            return
        after = self.clock()
        # the platform's time is the HTTP Date header, truncated to the second: the middle of that second is the best estimate
        skew = (before + after) / 2 * 1000 - (server + 500)
        shown = '%+.1f s' % (skew / 1000)
        if abs(skew) > CLOCK_WARN_MS:
            self.add(WARN, 'clock: your computer is %s away from the platform' % shown,
                     'turn on automatic time (NTP) in your system settings: a wrong clock makes sessions and time windows fail.')
        else:
            self.add(OK, 'clock: %s from the platform (its time has a resolution of one second)' % shown)

    # -- e, f. credentials and permissions
    def check_key(self, environ, injected):
        import ccxt
        ex = self.ex
        if injected:
            have_key = bool(ex.apiKey) and bool(ex.secret)
            partial = False
        else:
            key, secret = environ.get(KEY_VARIABLE), environ.get(SECRET_VARIABLE)
            have_key, partial = bool(key and secret), bool(key) != bool(secret)
            if have_key:
                ex.apiKey, ex.secret = key, secret
        if partial:
            self.add(WARN, 'only one of %s and %s is set' % (KEY_VARIABLE, SECRET_VARIABLE),
                     'set both (the key and its secret), then run the doctor again. Private checks skipped.')
            return False
        if not have_key:
            self.add(OK, 'no key: public checks only (set %s and %s to check a key; the values are never printed)' % (KEY_VARIABLE, SECRET_VARIABLE))
            return False
        self.add(OK, 'a key and its secret are set (%s, %s); their values are never printed or written' % (KEY_VARIABLE, SECRET_VARIABLE))
        try:
            self.timed('sign-in', ex.signin)
        except ccxt.BaseError as e:
            self.add(FAIL, 'sign-in refused (%s)' % type(e).__name__, self.signin_fix(e), self.masked(e))
            return False
        self.add(OK, 'sign-in accepted')
        return True

    def signin_fix(self, error):
        text = str(error).split('Platform answer: ', 1)[-1]  # the platform's own words: the fix the connector put in front of them also says 'expired'
        other = 'A key only works on the platform it was created for: check whether you created it on the live or on the demo platform'
        if IP_REFUSED_PATTERN.search(text):
            return 'the platform refuses this IP address: add the public address of this machine to the IP allow-list of the key (Ouinex account settings; a key holds 1 to 3 addresses).'
        if KEY_REFUSED_PATTERN.search(text) and 'expired' in text.lower():
            return 'the key has expired: create a new key in the API key settings of your Ouinex account, with an expiry date far enough ahead.'
        import ccxt
        if isinstance(error, ccxt.AuthenticationError):
            return ('the key or the secret is wrong, disabled or expired (check for a missing character or a space), or it was created on the other platform. %s. '
                    'Otherwise create a new key in the API key settings of your Ouinex account.' % other)
        return self.network_fix(error, self.demo)

    def check_permissions(self, write_probes=True):
        ex = self.ex
        skipped = False
        for feature, api, op, permission, level, query, variables in keycheck.PROBES:
            if keycheck.is_write(op) and not write_probes:
                skipped = True
                continue
            status, detail = keycheck.probe(ex, api, op, query, variables)
            label = '%s: %s (%s)' % (op, feature, level)
            if status == keycheck.GRANTED:
                self.add(OK, 'permission for %s' % label)
            elif status == keycheck.MISSING:
                name = detail or permission
                fix = "tick '%s' in the API key settings of your Ouinex account, or create a new key with it." % name
                if op == 'update_open_margin_position':
                    fix += ' Without it the platform refuses every position stop (stopLossPrice, takeProfitPrice, Freqtrade stop on the exchange).'
                self.add(FAIL if level == keycheck.REQUIRED else WARN, 'MISSING permission for %s' % label, fix)
            else:
                self.add(WARN, 'permission for %s could not be checked (%s)' % (label, detail), 'run the doctor again (network, rate limit or session trouble); if it persists, send the report.')
        if skipped:
            self.add(WARN, keycheck.WRITES_NOT_CHECKED, 'the read permissions above are checked; nothing was sent that writes.')

    # -- g. wallet
    def check_wallet(self, wallet):
        import ccxt
        ex = self.ex
        params = {'walletId': wallet}
        try:
            balance = ex.fetch_balance(params)
        except ccxt.BaseError as e:
            self.add(FAIL, 'wallet %s: the balance could not be read (%s)' % (wallet, type(e).__name__), self.wallet_fix(e, wallet), self.masked(e))
            return
        totals = {k: v for k, v in (balance.get('total') or {}).items() if v}
        free = balance.get('free') or {}
        shown = ', '.join('%s %s (free %s)' % (code, totals[code], free.get(code)) for code in sorted(totals)[:6]) or 'empty'
        self.add(OK, 'wallet %s: balance %s' % (wallet, shown))
        try:
            positions = ex.fetch_positions(None, params)
        except ccxt.BaseError as e:
            self.add(FAIL, 'wallet %s: the open positions could not be read (%s)' % (wallet, type(e).__name__), self.wallet_fix(e, wallet), self.masked(e))
            return
        self.add(OK, 'wallet %s: %d open position%s' % (wallet, len(positions), '' if len(positions) == 1 else 's'))

    def wallet_fix(self, error, wallet):
        import ccxt
        text = str(error)
        if isinstance(error, ccxt.PermissionDenied) or 'PERMS_GUARD' in text:
            named = re.search(r'PERMS_GUARD_\w+\s+([A-Za-z_]+)', text)
            return ("tick '%s' in the API key settings of your Ouinex account, or create a new key with it." % named.group(1) if named
                    else 'the key may not read this: tick the missing permission in the API key settings, or create a new key.')
        if isinstance(error, ccxt.BadRequest) and 'wallet' in text.lower():
            return ('use the exact name or the id of one of the wallets of this account (the connector method fetch_wallets() lists them), '
                    'or drop --wallet to use MAIN. A name needs the permission "wallets" on the key; without it, give the id.')
        return self.network_fix(error, self.demo)

    # -- h. requests
    def check_requests(self, started):
        elapsed = max(self.clock() - started, 0.001)
        text = 'requests made by the doctor: %d in %.0f s (the connector paces itself at 4 a second)' % (self.requests, elapsed)
        if self.requests > REQUESTS_WARN:
            self.add(WARN, text, 'unexpected: more requests than planned. ' + SEND_THE_REPORT + '.')
        else:
            self.add(OK, text)

    # -- the report
    def report_text(self, args):
        lines = ['ccxt-ouinex doctor report', 'generated (UTC): ' + datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'), '']
        import ccxt
        import ccxt_ouinex
        lines += ['== environment',
                  'connector: ' + ccxt_ouinex.__version__,
                  'python: ' + platform.python_version() + ' (' + platform.python_implementation() + ')',
                  'os: ' + platform.system() + ' ' + platform.release() + ' ' + platform.machine(),
                  'ccxt: ' + str(getattr(ccxt, '__version__', '?')),
                  'websockets: ' + str(installed_version('websockets')),
                  'freqtrade: ' + str(installed_version('freqtrade')),
                  'platform: ' + ('demo' if args.demo else 'live'),
                  'wallet asked: ' + (args.wallet or 'MAIN (default)'),
                  'key given: ' + ('yes' if self.ex is not None and self.ex.apiKey and self.ex.secret else 'no'), '']
        lines.append('== results')
        for status, text, fix, error in self.results:
            lines.append('%-5s %s' % (status, text))
            if fix and status != OK:
                lines.append('      -> ' + fix)
            if error:
                lines.append('      platform said: ' + error)
        lines += ['', 'result: ' + self.verdict, '', '== timings']
        lines += ['%s: %.2f s' % (label, seconds) for label, seconds in self.timings]
        lines += ['requests: %d' % self.requests, '', 'No key, no secret and no token is written in this file.']
        text = '\n'.join(lines) + '\n'
        return self.ex.redact(text) if self.ex is not None else text


def write_report(path, text, out):
    """whole or not at all: written next to the report, then renamed over it (a process killed during the write leaves no half report to send).
    The temporary file is created exclusively, without following a link, with rights 0600 (the owner only); a leftover temporary file is removed first,
    unless it is a symbolic link: then nothing is written. -> True when the report is written"""
    partial = path + '.part'
    if os.path.islink(partial):
        out('report NOT written: %s is a symbolic link; remove it or choose another report file' % partial)
        return False
    try:
        if os.path.lexists(partial):
            os.remove(partial)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        with os.fdopen(os.open(partial, flags, 0o600), 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(partial, path)
    finally:
        if os.path.lexists(partial) and not os.path.islink(partial):
            os.remove(partial)
    out('report written: ' + path + ' (no key, no secret, no token inside)')
    return True


def build_exchange(demo):
    import ccxt_ouinex
    ex = ccxt_ouinex.ouinex({'options': {'maxRetriesOnFailure': 0}})
    if demo:
        ex.set_sandbox_mode(True)
    return ex


def count_requests(doctor, ex):
    """every HTTP request of the exchange goes through `fetch`: count them (the wrapper only counts, it changes nothing)"""
    original = ex.fetch

    def counting(*args, **kwargs):
        doctor.requests += 1
        return original(*args, **kwargs)
    ex.fetch = counting


def build_parser():
    parser = argparse.ArgumentParser(prog='python -m ccxt_ouinex doctor', description='check the setup, the platform, the API key and a wallet (nothing is ever created, changed or cancelled)')
    parser.add_argument('--demo', action='store_true', help='use the demo platform (set_sandbox_mode(True)) instead of the live one')
    parser.add_argument('--write-probes', action='store_true', help='send the write probes to the LIVE platform too (they aim at a target that does not exist; nothing is created or changed). On the demo platform they always run')
    parser.add_argument('--wallet', default=None, metavar='NAME_OR_ID', help='wallet to read (default MAIN)')
    parser.add_argument('--report', default=None, metavar='FILE', help='also write the results as plain text, without any secret')
    return parser


def main(argv=None, ex=None, environ=None, out=print, clock=time.time):
    args = build_parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    injected = ex is not None
    doctor = Doctor(out, clock)
    doctor.demo = args.demo
    started = clock()
    doctor.out('ccxt-ouinex doctor (%s platform)' % ('demo' if args.demo else 'live'))
    doctor.check_versions()
    doctor.check_exit_path()
    doctor.ex = ex or build_exchange(args.demo)
    if injected and args.demo:
        doctor.ex.set_sandbox_mode(True)
    count_requests(doctor, doctor.ex)
    if doctor.check_platform(args.demo):
        doctor.check_clock()
        doctor.check_websocket()
        if doctor.check_key(environ, injected):
            doctor.check_permissions(args.demo or args.write_probes)
            doctor.check_wallet((args.wallet or 'MAIN').strip())
    doctor.check_requests(started)
    verdict = 'FAIL: something needs your attention (see the lines above)' if doctor.failed() else 'nothing FAILs'
    doctor.verdict = verdict
    doctor.out('result: ' + verdict)
    if args.report:
        if not write_report(args.report, doctor.report_text(args), doctor.out):
            return 1
    return 1 if doctor.failed() else 0


if __name__ == '__main__':
    sys.exit(main())
