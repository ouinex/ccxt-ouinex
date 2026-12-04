"""WHAT AN API KEY MAY DO, checked without being able to do anything (shared with `python -m ccxt_ouinex doctor`).

Signs in, then tries every operation the connector (and Freqtrade) needs, in a way that CANNOT have an effect:

  * reads are real reads (balances, wallets, positions, orders, funding), and the estimate is a query about an instrument that does not exist;
  * the four write operations are real requests aimed at something that does not exist: an instrument called KEYCHECK_NOT_A_MARKET
    (order of quantity 0, leverage 1) or the all-zero id 00000000-0000-0000-0000-000000000000. Nothing is created or changed. The answer is read:
    an answer that names the missing permission (PERMS_GUARD_RESTRICT_ABSENT <name>) gives its exact name; a "not found" answer
    (NOT_FOUND_PATTERN) means the permission is present; any other answer means the permission could not be checked.
  * the write probes go out on the demo platform (--demo), or on the live platform only with --write-probes. Without either, a live check reads only.

It never touches a withdrawal, a transfer, a conversion or a key.
"""
import argparse
import json
import os
import re
import sys

from ccxt_ouinex.advanced_base import ESTIMATE_ICEBERG_ARGS, ESTIMATE_ICEBERG_FIELDS, graphql_read

EXIT_OK, EXIT_UNKNOWN, EXIT_MISSING, EXIT_CONFIG = 0, 1, 2, 4
NO_SUCH_MARKET = "KEYCHECK_NOT_A_MARKET"
NO_SUCH_ID = "00000000-0000-0000-0000-000000000000"
REQUIRED, RECOMMENDED, UNUSED = "REQUIRED", "RECOMMENDED", "not used"
GRANTED, MISSING, UNKNOWN = "GRANTED", "MISSING", "UNKNOWN"
# the "not found" answers the code recognises (each form is one the connector already maps to OrderNotFound / BadSymbol); nothing else counts as "present"
NOT_FOUND_PATTERN = re.compile(r"not found|failed to find|NOT_FOUND|FIND_\w+_FAILED", re.IGNORECASE)
WRITE_ROOTS = ("create_margin_order", "cancel_margin_order", "close_margin_position", "update_open_margin_position")
WRITES_NOT_CHECKED = ("write permissions were NOT checked (create_order, cancel_order, close_position, position stop): run with --demo on a demo key, "
                      "or with --write-probes to send the write probes to the live platform (they aim at a target that does not exist; nothing is created or changed)")

# the estimate probe sends the connector's own estimate_iceberg_order query (a QUERY: it changes nothing) about an instrument that does not exist
ESTIMATE_VARIABLES = {"instrument_id": NO_SUCH_MARKET, "total_quantity": 0, "number_of_orders": 1}
PAGER = "pager: {offset: 0, limit: 1}"
# the lists are asked WITH wallet_id, as the connector does (without it the platform only returns MAIN rows)
# (connector feature, host, operation, permission to look for in the key screen, level, query, variables)
# the READ probes are ordinary queries; the WRITE probes (create / cancel / close / update) target nothing that exists
PROBES = [
    ("fetch_balance, fetch_wallets (balances)", "spot", "accounts_balances", "accounts_balances", REQUIRED,
     "query { accounts_balances(hide_zero_balances: on) { currency_id wallet_id } }", None),
    ("wallet NAMES (walletId: 'my-bot')", "spot", "wallets", "wallets", RECOMMENDED,
     "query { wallets { wallets { wallet_id name } } }", None),
    ("fetch_positions, reduceOnly, close_position", "margin", "open_margin_positions", "open_derivatives_positions", REQUIRED,
     "query { open_margin_positions(wallet_id: \"MAIN\", " + PAGER + ") { margin_position_id } }", None),
    ("funding history (finished positions)", "margin", "closed_margin_positions", "closed_derivatives_positions", RECOMMENDED,
     "query { closed_margin_positions(wallet_id: \"MAIN\", " + PAGER + ") { margin_position_id } }", None),
    ("fetch_open_orders, fetch_order, order recovery", "margin", "open_margin_orders", "open_derivatives_orders", REQUIRED,
     "query { open_margin_orders(wallet_id: \"MAIN\", " + PAGER + ") { margin_order_id } }", None),
    ("fetch_closed_orders, fetch_order, trades", "margin", "closed_margin_orders", "closed_derivatives_orders", REQUIRED,
     "query { closed_margin_orders(wallet_id: \"MAIN\", " + PAGER + ") { margin_order_id } }", None),
    ("funding history (Freqtrade funding)", "margin", "margin_funding_fees", "derivatives_funding_history", RECOMMENDED,
     "query { margin_funding_fees(wallet_id: \"MAIN\", " + PAGER + ") { margin_position_id } }", None),
    ("markets read with the key (optional)", "margin", "margin_instruments", "derivatives_instruments", RECOMMENDED,
     "query { margin_instruments(" + PAGER + ") { margin_instrument_id } }", None),
    ("estimate_iceberg_order, estimate_scaled_order (estimates)", "margin", "estimate_iceberg_order", "estimate_derivatives_order", RECOMMENDED,
     graphql_read("estimate_iceberg_order", ESTIMATE_ICEBERG_ARGS, ESTIMATE_VARIABLES, {}, ESTIMATE_ICEBERG_FIELDS), ESTIMATE_VARIABLES),
    ("create_order (entries and exits)", "margin", "create_margin_order", "create_derivatives_order", REQUIRED,
     "mutation($i: String!, $s: MarginPositionSide!, $l: Int!, $q: Float!) { create_margin_order(instrument_id: $i, "
     "side: $s, type: market, leverage: $l, quantity: $q) { margin_order_id } }",
     {"i": NO_SUCH_MARKET, "s": "buy", "l": 1, "q": 0}),
    ("cancel_order", "margin", "cancel_margin_order", "cancel_derivatives_order", REQUIRED,
     "mutation($i: String!) { cancel_margin_order(margin_order_id: $i) }", {"i": NO_SUCH_ID}),
    ("close_position", "margin", "close_margin_position", "create_derivatives_order", RECOMMENDED,
     "mutation($p: String!) { close_margin_position(margin_position_id: $p) }", {"p": NO_SUCH_ID}),
    ("stopLossPrice / takeProfitPrice (position stop)", "margin", "update_open_margin_position", "update_open_derivatives_position", RECOMMENDED,
     "mutation($p: String!, $l: Int!) { update_open_margin_position(margin_position_id: $p, leverage: $l) { margin_position_id } }",
     {"p": NO_SUCH_ID, "l": 1}),
]
SELECTION_RETRY = {"cancel_margin_order": "mutation($i: String!) { cancel_margin_order(margin_order_id: $i) { margin_order_id status } }"}


def classify(error):
    """exception or None -> (status, detail).
    PERMS_GUARD_* / FORBIDDEN = MISSING (and it names what is missing); a "not found" answer (NOT_FOUND_PATTERN) = GRANTED;
    anything else = UNKNOWN: it could not be checked, never "present" by default."""
    import ccxt
    if error is None:
        return GRANTED, "answered"
    text = str(error)
    if isinstance(error, ccxt.PermissionDenied) or "PERMS_GUARD" in text or "FORBIDDEN" in text:
        named = re.search(r"PERMS_GUARD_\w+\s+([A-Za-z_]+)", text)
        return MISSING, named.group(1) if named else None
    if isinstance(error, (ccxt.NetworkError, ccxt.AuthenticationError)):
        return UNKNOWN, type(error).__name__ + ": " + text[:80]
    if "GRAPHQL_VALIDATION_FAILED" in text or "Cannot query field" in text:
        return UNKNOWN, "rejected by the schema"
    if NOT_FOUND_PATTERN.search(text):
        return GRANTED, "answered 'not found' (" + type(error).__name__ + "): the permission is present"
    return UNKNOWN, "answered with an error this check does not recognise (" + type(error).__name__ + ")"


def probe(ex, api, op, query, variables):
    import ccxt
    mutation = query.startswith("mutation")
    args = dict(variables or {})
    try:
        ex.private_graphql(api, query, args or None, mutation)
        return classify(None)
    except ccxt.BadRequest as e:
        retry = SELECTION_RETRY.get(op)
        if retry and "selection" in str(e):
            try:
                ex.private_graphql(api, retry, args or None, True)
                return classify(None)
            except ccxt.BaseError as e2:
                return classify(e2)
        return classify(e)
    except ccxt.BaseError as e:
        return classify(e)


def is_write(op):
    return op in WRITE_ROOTS


def probe_rows(ex, write_probes=True):
    """sign in must have been done. -> [(feature, operation, permission, level, status, detail)], one per probe, in order; the write probes only when `write_probes`"""
    rows = []
    for feature, api, op, permission, level, query, variables in PROBES:
        if is_write(op) and not write_probes:
            continue
        status, detail = probe(ex, api, op, query, variables)
        rows.append((feature, op, permission, level, status, detail))
    return rows


def run(ex, write_probes=True):
    import ccxt
    try:
        ex.signin()
    except ccxt.BaseError as e:
        print("SIGN-IN FAILED: %s: %s" % (type(e).__name__, e))
        print("The key or the secret is wrong, expired, disabled, or blocked by the IP allow-list. Nothing else was tried.")
        return EXIT_UNKNOWN
    count = len(PROBES) if write_probes else len([p for p in PROBES if not is_write(p[2])])
    print("Signed in. Probing %d operations (nothing can be created, cancelled, closed or changed by these probes).\n" % count)
    rows = probe_rows(ex, write_probes)
    print("%-52s %-28s %-34s %-12s %s" % ("connector feature", "operation", "permission", "need", "result"))
    for feature, op, permission, level, status, detail in rows:
        shown = status
        if status == MISSING:
            shown = "MISSING -> look for %s in the key screen" % (detail or permission)
        elif status == UNKNOWN:
            shown = "UNKNOWN (%s)" % detail
        print("%-52s %-28s %-34s %-12s %s" % (feature[:52], op, permission, level, shown))
    missing_required = [r for r in rows if r[3] == REQUIRED and r[4] == MISSING]
    unknown_required = [r for r in rows if r[3] == REQUIRED and r[4] == UNKNOWN]
    missing_other = [r for r in rows if r[3] != REQUIRED and r[4] == MISSING and r[3] == RECOMMENDED]
    print()
    if missing_required:
        print("MISSING and REQUIRED: " + ", ".join(r[5] or r[2] for r in missing_required) + ". Add it to the key (Ouinex account settings), then run this again.")
    if missing_other:
        print("MISSING but only recommended: " + ", ".join(r[5] or r[2] for r in missing_other))
    if any(r[1] == "update_open_margin_position" for r in missing_other):
        print("WARNING: without update_open_derivatives_position the platform refuses every position stop (stopLossPrice / "
              "takeProfitPrice), and so Freqtrade's stop on the exchange when your strategy sets stoploss_on_exchange. "
              "Add it if your bot protects its positions with a stop.")
    if unknown_required:
        print("UNKNOWN for a required operation: it could not be checked: run again (network, rate limit or session); if it persists, the platform answered something this check does not recognise.")
    if not write_probes:
        print("NOTE: " + WRITES_NOT_CHECKED + ".")
    if missing_required:
        return EXIT_MISSING
    if unknown_required:
        return EXIT_UNKNOWN
    print("Everything the connector REQUIRES is granted." if write_probes else "Every read permission the connector REQUIRES is granted.")
    return EXIT_OK


def build_exchange(args):
    import ccxt_ouinex
    if args.config:
        with open(args.config) as f:
            cfg = json.load(f)
        key, secret = cfg.get("apiKey"), cfg.get("secret")
    else:
        key, secret = os.environ.get("OUINEX_API_KEY"), os.environ.get("OUINEX_API_SECRET")
    if not key or not secret:
        return None
    ex = ccxt_ouinex.ouinex({"apiKey": key, "secret": secret, "options": {"maxRetriesOnFailure": 0}})
    if args.demo:
        ex.set_sandbox_mode(True)
    return ex


def main(argv=None, ex=None):
    ap = argparse.ArgumentParser(description="check what an Ouinex API key may do (no side effect possible)")
    ap.add_argument("--config", help='JSON file {"apiKey", "secret"} kept outside the repository')
    ap.add_argument("--demo", action="store_true", help="use the demo platform; the write probes then run")
    ap.add_argument("--write-probes", action="store_true", help="send the write probes to the LIVE platform too (they aim at a target that does not exist; nothing is created or changed)")
    args = ap.parse_args(argv)
    if ex is not None and args.demo:
        ex.set_sandbox_mode(True)
    ex = ex or build_exchange(args)
    if ex is None:
        print("no credentials: set OUINEX_API_KEY and OUINEX_API_SECRET, or give --config")
        return EXIT_CONFIG
    return run(ex, args.demo or args.write_probes)
