"""Automatic registration of the Ouinex connector (stdlib only, imported at interpreter start by ccxt_ouinex_autoload.pth).

Nothing heavy is imported here: ccxt and freqtrade are NOT imported at start. A tiny import hook (a `sys.meta_path` finder)
waits for two modules to finish importing, then registers Ouinex, so Freqtrade and CCXT stay untouched and updatable:

  * `ccxt`               -> ccxt_ouinex.register():                  ccxt.ouinex, ccxt.async_support.ouinex, both `exchanges` lists
  * `freqtrade.exchange` -> ccxt_ouinex.freqtrade_ouinex.register(): freqtrade.exchange.Ouinex (where ExchangeResolver looks)

`freqtrade.exchange` is fully imported long before Freqtrade validates the exchange name (check_exchange, ExchangeResolver),
so the registration is always done before the name is checked.

The hook changes nothing for any other import, is idempotent, never raises into an unrelated import (a failure is a warning),
and is disabled by the environment variable CCXT_OUINEX_NO_AUTOREGISTER=1.
"""
import os
import sys
import warnings

DISABLE_VARIABLE = "CCXT_OUINEX_NO_AUTOREGISTER"


def _disabled():
    return os.environ.get(DISABLE_VARIABLE, "").strip().lower() not in ("", "0", "false", "no")


def _register_ccxt(module):
    # ccxt_ouinex itself imports ccxt: when that import is what triggered us, ccxt_ouinex is already being loaded
    if "ccxt_ouinex" in sys.modules:
        return
    import ccxt_ouinex
    ccxt_ouinex.register()


def _register_freqtrade(module):
    from ccxt_ouinex.freqtrade_ouinex import register
    register()


# module name -> function called once that module has finished importing
_CALLBACKS = {"ccxt": _register_ccxt, "freqtrade.exchange": _register_freqtrade}


def _run(name, module):
    if _disabled():
        return
    try:
        _CALLBACKS[name](module)
    except Exception as e:  # never break an unrelated import
        message = ("ccxt_ouinex: automatic registration for %r failed: %s: %s (set %s=1 to silence)"
                   % (name, type(e).__name__, e, DISABLE_VARIABLE))
        try:
            warnings.warn(message, RuntimeWarning, stacklevel=2)
        except Exception:  # warnings turned into errors (python -W error, PYTHONWARNINGS=error): the message goes to stderr, the import goes on
            sys.stderr.write(message + "\n")


class _AutoloadFinder:
    """Finds the real spec through the other finders, then runs a callback right after the module has been executed."""

    def __init__(self):
        self._busy = set()

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in _CALLBACKS or fullname in self._busy or _disabled():
            return None
        self._busy.add(fullname)
        try:
            spec = None
            for finder in sys.meta_path:
                if finder is self or not hasattr(finder, "find_spec"):
                    continue
                spec = finder.find_spec(fullname, path, target)
                if spec is not None:
                    break
        finally:
            self._busy.discard(fullname)
        loader = getattr(spec, "loader", None)
        original = getattr(loader, "exec_module", None)
        if original is None:
            return spec
        try:
            def exec_module(module, _original=original, _name=fullname):
                _original(module)
                _run(_name, module)
            loader.exec_module = exec_module
        except Exception:  # exotic loader that refuses attributes: leave the import alone
            pass
        return spec


def install():
    """put the finder first on sys.meta_path (once). Returns it, or None when disabled."""
    if _disabled():
        return None
    for finder in sys.meta_path:
        if isinstance(finder, _AutoloadFinder) or type(finder).__name__ == "_AutoloadFinder":
            return finder
    finder = _AutoloadFinder()
    sys.meta_path.insert(0, finder)
    return finder


install()
