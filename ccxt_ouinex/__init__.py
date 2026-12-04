"""Connector for the Ouinex exchange, published by Ouinex. Not part of the CCXT project."""
import os

import ccxt
import ccxt.async_support as ccxt_async

from .ouinex import ouinex

__version__ = '0.9.4'
# Capability markers: callers that depend on a behavior check for the marker, not for the version number alone.
#   attached_stop_objects  params.stopLoss / params.takeProfit = {'triggerPrice': p} are the legs attached to an entry
#   entry_leg_check        the side / level of those legs is checked before the entry is sent (a leg on the wrong side is refused before the send)
#   position_stops         stopLossPrice / takeProfitPrice / trailing on the closing side of an open position are the stop CARRIED BY the position
#   closing_side_guard     TWAP, iceberg, scaled and either leg of an OTO on the closing side of an open position are refused unless params.allowClosingSide
#   history_tiles          every history read with a `since` is cut into 3-day windows (options.historyTileDays, options.maxHistoryDays): a wide window can come back incomplete without an error
FEATURES = frozenset({'attached_stop_objects', 'entry_leg_check', 'position_stops', 'closing_side_guard', 'history_tiles'})
__all__ = ['ouinex', 'register', 'FEATURES']


def register():
    """expose the classes as ccxt.ouinex (sync) and ccxt.async_support.ouinex (async), and list the id in both
    `exchanges` lists, so tools that resolve exchanges by name (getattr(ccxt, 'ouinex')) find them.
    ccxt.pro is deliberately left alone: Ouinex has no ccxt.pro (websocket) class."""
    from .async_support.ouinex import ouinex as ouinex_async
    ccxt.ouinex = ouinex
    ccxt_async.ouinex = ouinex_async
    for module in (ccxt, ccxt_async):
        if 'ouinex' not in module.exchanges:
            module.exchanges.append('ouinex')
    return ouinex


def _autoregister_disabled():
    return os.environ.get('CCXT_OUINEX_NO_AUTOREGISTER', '').strip().lower() not in ('', '0', 'false', 'no')


# importing the package registers it as well: when `import ccxt_ouinex` comes BEFORE `import ccxt`, the autoload import
# hook (ccxt_ouinex_autoload) sees this package loading and steps aside, so without this line ccxt.ouinex would not exist
if not _autoregister_disabled():
    register()
