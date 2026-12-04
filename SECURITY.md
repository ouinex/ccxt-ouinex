# Security policy

## Reporting a vulnerability

Report it **in private**, by e-mail to **desk@ouinex.com**.
Suggested subject: `ccxt-ouinex security report`.

Do not open a public issue or pull request for a vulnerability, and do not post it anywhere public before we have answered.
You can also use the "Report a vulnerability" button of the Security tab of this project, if it is shown.

Please include:

- the version (`pip show ccxt-ouinex`) and the Python version;
- what you did, what you expected and what happened, with the smallest example that shows it;
- the impact as you see it (for instance: leaked credentials, a wrong order, a signature that can be forged).

**Never send an API key, a secret or a wallet address of yours.** If an example needs one, replace it with a made-up value.
If you believe you have exposed a key, revoke it on the platform first, then write to us.

We read every report, answer as soon as we can, and tell you when a fix is published.

## Supported versions

Only the latest release published on PyPI receives fixes.

## What this package installs

- The Python package `ccxt_ouinex`.
- Two small files at the top of `site-packages`: `ccxt_ouinex_autoload.py` and `ccxt_ouinex_autoload.pth`.
  The `.pth` file contains one line that imports the hook module when Python starts. The hook only registers the exchange once `ccxt`
  or `freqtrade.exchange` is imported, and it can be turned off. The README of the package describes it in detail.
- It sends requests to the Ouinex platform only, and only when code calls it. Once installed, `ouinex` is in the list of exchanges of `ccxt`,
  so a tool that goes through every exchange of `ccxt` will contact Ouinex as well. It sends nothing anywhere else.

## Checking a download

The files published on PyPI carry a provenance attestation that ties each file to the workflow run of this project
that built it. On the PyPI page of a file, the "Provenance" section shows the repository, the workflow and the commit.
If a file has no attestation, or the attestation names another repository, do not use it and write to us.
