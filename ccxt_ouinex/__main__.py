"""python -m ccxt_ouinex <command>: tools that sit next to the exchange class (the class itself is untouched)"""
import sys


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == 'doctor':
        from ccxt_ouinex.doctor import main as doctor
        return doctor(argv[1:])
    if argv and argv[0] == 'docs':
        from ccxt_ouinex.docs_cli import main as docs
        return docs(argv[1:])
    print('usage: python -m ccxt_ouinex <command>\n'
          '  doctor [--demo] [--write-probes] [--wallet NAME_OR_ID] [--report FILE]   check the setup, the platform, the API key and a wallet (nothing is created, changed or cancelled)\n'
          '  docs [NAME | --path]   list the guides shipped with the package, print one (python -m ccxt_ouinex docs orders), or print their folder')
    return 0 if argv and argv[0] in ('-h', '--help') else 2


if __name__ == '__main__':
    sys.exit(main())
