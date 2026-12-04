"""
App Store IPA helpers for the iOS outreach pipeline.

  lookup()        iTunes lookup in one storefront (availability, price, size, version, bundleId)
  auth_info()     is the ipatool session still valid?
  download_ipa()  ipatool download --purchase (free apps only; obtains the license if needed)
  ipa_cryptid()   FairPlay cryptid of the main executable inside an .ipa

ipatool must have been logged in once interactively (scripts/ipatool_login.sh) because
Apple ID login needs the password and a 2FA code. Afterwards everything here runs with
--non-interactive and the keychain passphrase from IPATOOL_KEYCHAIN_PASS.
"""
from __future__ import annotations

import io
import json
import os
import plistlib
import re
import subprocess
import zipfile

import requests

import config  # noqa: F401  (loads .env)
from crawlers.macho_crypt import cryptid_of_fileobj

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IPATOOL = os.environ.get("IPATOOL_BIN", os.path.expanduser("~/.local/bin/ipatool"))
IPA_DIR = os.environ.get("IPA_DIR", "downloads/ipas")
if not os.path.isabs(IPA_DIR):
    IPA_DIR = os.path.join(_ROOT, IPA_DIR)
LOOKUP_URL = "https://itunes.apple.com/lookup"

# Messages that mean the stored Apple ID session is unusable -> stop the whole batch.
_AUTH_HINTS = ("login", "log in", "sign in", "password token", "unauthorized",
               "authenticat", "expired", "keychain", "credentials", "2fa")


class IpatoolAuthError(RuntimeError):
    """The ipatool session is missing/expired; a human must run scripts/ipatool_login.sh."""


class IpatoolAccountActionError(RuntimeError):
    """The Apple ID needs a human action on a real device (e.g. accept new App Store terms)."""


# ipatool issue #665: a pending Terms & Conditions page makes the purchase emulator crash
# with 'unsupported import dyld_lazy_load' inside AMSOpenURL.
_ACCOUNT_ACTION_HINTS = ("dyld_lazy_load", "termspage", "terms & conditions", "terms and conditions")


class IpatoolError(RuntimeError):
    """Per-app failure (license, not available, network...)."""


def lookup(track_id: str | int, country: str = "tw", timeout: int = 20) -> dict | None:
    """Returns the iTunes lookup record for this storefront, or None if the app is not sold there."""
    r = requests.get(LOOKUP_URL, params={"id": str(track_id), "country": country, "entity": "software"},
                     timeout=timeout)
    if r.status_code == 400:
        return None
    r.raise_for_status()
    data = r.json()
    results = [x for x in data.get("results", []) if str(x.get("trackId")) == str(track_id)]
    return results[0] if results else None


def lookup_many(track_ids: list, country: str = "tw", chunk: int = 100, timeout: int = 30) -> dict:
    """Batch iTunes lookup: {trackId(str): record} for the apps sold in this storefront.
    Apps missing from the result are not sold there. One request per `chunk` ids."""
    out: dict = {}
    ids = [str(t) for t in track_ids]
    for i in range(0, len(ids), chunk):
        r = requests.get(LOOKUP_URL, params={"id": ",".join(ids[i:i + chunk]), "country": country,
                                             "entity": "software"}, timeout=timeout)
        r.raise_for_status()
        for x in r.json().get("results", []):
            if x.get("trackId") is not None:
                out[str(x["trackId"])] = x
    return out


def _run_ipatool(args: list[str], timeout: int) -> list[dict]:
    cmd = [IPATOOL, *args, "--format", "json", "--non-interactive"]
    passphrase = os.environ.get("IPATOOL_KEYCHAIN_PASS")
    if passphrase:
        cmd += ["--keychain-passphrase", passphrase]
    # Hide D-Bus so ipatool uses its encrypted file keyring (~/.ipatool) instead of
    # gnome-keyring, which has no unlocked collection in SSH / cron sessions.
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="disabled:")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise IpatoolError(f"ipatool not found at {IPATOOL}")
    except subprocess.TimeoutExpired:
        raise IpatoolError(f"ipatool {args[0]} timed out after {timeout}s")

    events = []
    for line in (proc.stdout + "\n" + proc.stderr).splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    errors = [e for e in events if e.get("level") == "error" or e.get("error")]
    if proc.returncode != 0 or errors:
        msg = "; ".join(str(e.get("error") or e.get("message") or e) for e in errors) \
              or (proc.stderr or proc.stdout).strip()[-400:] or f"exit code {proc.returncode}"
        if any(h in msg.lower() for h in _ACCOUNT_ACTION_HINTS):
            raise IpatoolAccountActionError(
                "Apple ID must accept the latest App Store Terms & Conditions on an iPhone/iPad/Mac "
                "(open App Store, tap Get on any free app, accept). ipatool detail: " + msg[:200])
        if any(h in msg.lower() for h in _AUTH_HINTS):
            raise IpatoolAuthError(msg)
        raise IpatoolError(msg)
    return events


def auth_info() -> dict:
    """Returns {'email': ..., ...} for the logged-in Apple ID, raises IpatoolAuthError otherwise."""
    try:
        events = _run_ipatool(["auth", "info"], timeout=60)
    except IpatoolError as e:  # 'auth info' fails with a generic message when nobody is logged in
        raise IpatoolAuthError(str(e))
    for e in events:
        if e.get("email") or e.get("success"):
            return e
    raise IpatoolAuthError("ipatool auth info returned no account")


def _safe(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]", "_", s or "unknown")


def download_ipa(track_id: str | int, version: str, timeout: int = 1800) -> str:
    """Downloads (and licenses, if needed) a free app. Returns the local .ipa path."""
    os.makedirs(IPA_DIR, exist_ok=True)
    out = os.path.join(IPA_DIR, f"{_safe(str(track_id))}_{_safe(version)}.ipa")
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    events = _run_ipatool(["download", "-i", str(track_id), "--purchase", "--platform", "iphone", "-o", out],
                          timeout=timeout)
    for e in events:  # ipatool may normalise the file name
        p = e.get("output")
        if isinstance(p, str) and p.endswith(".ipa") and os.path.exists(p):
            if p != out:
                os.replace(p, out)
            break
    if not os.path.exists(out):
        raise IpatoolError(f"download reported success but {out} is missing")
    return out


def ipa_cryptid(ipa_path: str) -> int | None:
    """cryptid of the app's main executable (Payload/<X>.app/<CFBundleExecutable>)."""
    with zipfile.ZipFile(ipa_path) as z:
        plists = [n for n in z.namelist()
                  if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
        if not plists:
            return None
        app_dir = plists[0].rsplit("/", 1)[0]
        exe = plistlib.loads(z.read(plists[0])).get("CFBundleExecutable")
        if not exe:
            return None
        data = z.read(f"{app_dir}/{exe}")
    return cryptid_of_fileobj(io.BytesIO(data))
