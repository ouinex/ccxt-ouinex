"""console script `freqtrade-ouinex`: fallback launcher. The plain `freqtrade` command works too (ccxt_ouinex_autoload.pth)"""


def main():
    try:
        from ccxt_ouinex.freqtrade_ouinex import main as run
    except ImportError as e:
        raise SystemExit("freqtrade-ouinex needs Freqtrade (Python 3.11 or newer): pip install 'ccxt-ouinex[freqtrade]'\n(" + str(e) + ")")
    run()
