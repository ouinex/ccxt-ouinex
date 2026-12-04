"""`python -m ccxt_ouinex docs [NAME | --path]`: the guides shipped inside the package. Read only: no network, nothing is written."""
import argparse
import re
import sys
from importlib import resources

GUIDE_LINE = re.compile(r'^- `([a-z0-9-]+)\.md`: (read this when .*)$')


def guides_folder():
    return resources.files('ccxt_ouinex').joinpath('docs')


def read_guide(name):
    return guides_folder().joinpath(name + '.md').read_text(encoding='utf-8')


def available():
    return sorted(item.name[:-3] for item in guides_folder().iterdir() if item.name.endswith('.md'))


def listing():
    """(name, 'read this when ...') of the guides, in the order of index.md"""
    found = []
    for line in read_guide('index').splitlines():
        match = GUIDE_LINE.match(line)
        if match:
            found.append((match.group(1), match.group(2)))
    return found


def print_listing(out):
    for name, when in listing():
        out.write('%-16s %s\n' % (name, when))


def build_parser():
    parser = argparse.ArgumentParser(prog='python -m ccxt_ouinex docs', description='the guides shipped with the package')
    parser.add_argument('name', nargs='?', help='a guide, with or without .md (none: the list of the guides)')
    parser.add_argument('--path', action='store_true', help='print the folder that holds the guides')
    return parser


def main(argv):
    args = build_parser().parse_args(argv)
    if args.path:
        sys.stdout.write(str(guides_folder()) + '\n')
        return 0
    if args.name is None:
        print_listing(sys.stdout)
        return 0
    name = args.name[:-3] if args.name.endswith('.md') else args.name
    if name in available():  # only a shipped guide: a path or any other name is refused
        sys.stdout.write(read_guide(name))
        return 0
    sys.stderr.write('unknown guide: %s\n' % args.name)
    print_listing(sys.stdout)
    return 2
