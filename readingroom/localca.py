"""The room's own local certificate authority, so every `https://<name>.local` the room serves has a certificate
the browser trusts (docs/desktop-app-plan.md §4, R1).

    ~/.mnem-reading-room/tls/
        ca.pem            the authority's certificate: what the person trusts, once
        ca-key.pem        its private key (0600; never leaves this computer)
        leaves/<host>.pem one certificate + key per name, issued here when a name is first asked for

WHY ITS OWN AUTHORITY, AND WHY IT IS NAME-CONSTRAINED. mkcert needs Homebrew and a re-run (and a restart) for every
new name. The room instead issues a certificate per name itself, when the browser first asks for that name, so
joining an archive or installing an app adds an https name with no restart and no step. The authority carries a
CRITICAL `nameConstraints` extension: it can vouch only for names under `.local` and `.localhost` (and loopback
addresses). Trusting it therefore cannot let anyone who steals its key impersonate a real website; browsers and
OpenSSL enforce the constraint on a locally trusted root.

WHAT IS THE PERSON'S STEP. Trusting the authority changes their trust store, so the room never does it by itself:
`trust_command()` is the one command (macOS: `security add-trusted-cert` into the login keychain, which asks for
their password; Windows: `certutil -user -addstore Root`, which shows Windows' own dialog). The room's terminal
face prints it (`readingroom tls trust-command`); the desktop app runs it behind a button so the system's own
prompt is what the person sees.

HOW A NAME IS PICKED. `sni_context(names)` returns one server `SSLContext` whose `sni_callback` looks at the name
the browser asked for: a name in `names()` (asked fresh on every handshake, so a new archive or app is served at
within a few seconds, NameWatch) gets its own certificate, issued on first use and re-issued 30 days before it lapses; any other name, and a
handshake with no name at all (someone dialling the bare IP), is refused: the connection is closed.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterable, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

#: the only suffixes the authority may vouch for (its nameConstraints) and the only names a leaf is issued for
SUFFIXES = ("local", "localhost")
CA_DAYS = 3650
LEAF_DAYS = 90
#: a leaf this close to lapsing is re-issued on its next handshake
RENEW_BEFORE = _dt.timedelta(days=30)
#: leaves are backdated a little so a clock a few minutes behind still accepts a fresh one
BACKDATE = _dt.timedelta(hours=1)
#: a key left with no certificate beside it for this many seconds is a dead maker's, and is remade
STALE_HALF = 10.0
#: how often the served names are re-read off the event loop (NameWatch): a joined archive is served within this
NAMES_EVERY = 5.0

_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class LocalCAError(ValueError):
    """A name the authority will not issue for, or a CA folder it cannot use. The message says which."""


def valid_host(host: str) -> bool:
    """True for `localhost`, or a lower-case DNS name under `.local` or `.localhost` whose every label is a plain
    slug (no wildcard, no IDN, no trailing dot): the only names a leaf is issued for."""
    if not isinstance(host, str) or not host or len(host) > 253 or host != host.lower():
        return False
    if host == "localhost":
        return True
    labels = host.split(".")
    if len(labels) < 2 or labels[-1] not in SUFFIXES:
        return False
    return all(_LABEL.match(lab) for lab in labels[:-1])


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _write_private(path: str, data: bytes) -> None:
    """Write `data` to `path` readable by this user only, replacing it atomically (no moment where another user
    could read a key, and no half-written file if the room is killed)."""
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _key_pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _not_after(cert: x509.Certificate) -> _dt.datetime:
    return cert.not_valid_after_utc


class LocalCA:
    """The authority in one folder. `ensure()` makes it once; `leaf(host)` issues (or reuses) a name's
    certificate; `sni_context(names)` is what the https listener serves with."""

    def __init__(self, folder: str):
        self.folder = os.path.abspath(os.path.expanduser(folder))
        self.ca_path = os.path.join(self.folder, "ca.pem")
        self.key_path = os.path.join(self.folder, "ca-key.pem")
        self.leaf_dir = os.path.join(self.folder, "leaves")
        self._lock = threading.RLock()
        self._ca: Optional[x509.Certificate] = None
        self._ca_key = None
        self._contexts: dict = {}           # host -> (SSLContext, not_after)

    @classmethod
    def for_data_dir(cls, data_dir: str) -> "LocalCA":
        return cls(os.path.join(os.path.expanduser(data_dir), "tls"))

    # ── the authority ──────────────────────────────────────────────────────────────────────────────────────

    def exists(self) -> bool:
        return os.path.isfile(self.ca_path) and os.path.isfile(self.key_path)

    def ensure(self) -> x509.Certificate:
        """The authority's certificate, made now if this folder has none. Idempotent: an existing authority is
        never replaced (the person may have trusted THAT one).

        Two processes may make it at once (`tls init` while a room starts): each builds its own pair in temp files
        and the KEY is claimed with a hard link, which only one can win; the loser discards its pair and waits for
        the winner's certificate. A key with no certificate beside it, left by a maker that died, is remade once it
        is older than `STALE_HALF` seconds: no certificate ever existed, so nothing can have been trusted. A
        certificate with no key IS refused: that authority may be trusted, and only the person may replace it."""
        with self._lock:
            if self._ca is not None:
                return self._ca
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            os.makedirs(self.leaf_dir, mode=0o700, exist_ok=True)
            deadline = time.monotonic() + STALE_HALF
            while not self.exists():
                # ca.pem FIRST, then the key: a maker links its key before its ca.pem, so a ca.pem seen here with
                # the key still absent afterwards really has no key (checked the other way round, a maker finishing
                # between the two looks like a lost key)
                if os.path.exists(self.ca_path) and not os.path.exists(self.key_path):
                    raise LocalCAError(f"{self.folder} holds a certificate (ca.pem) with no key (ca-key.pem); it may "
                                       "be trusted, so it is not replaced: move the folder aside to make a new one")
                if os.path.exists(self.key_path):
                    age = time.time() - os.stat(self.key_path).st_mtime
                    if age > STALE_HALF or age < -1:      # old, or from a clock that has since gone back
                        os.unlink(self.key_path)          # a dead maker's key: no certificate, never trusted
                        continue
                    if time.monotonic() > deadline:
                        raise LocalCAError(f"{self.folder}: another process is making the authority; try again")
                    time.sleep(0.05)                      # another process is between its two links
                    continue
                self._make()
            self._load()
            return self._ca

    def _make(self) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        tag = secrets.token_hex(3)
        name = x509.Name([
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Reading Room (this computer only)"),
            x509.NameAttribute(NameOID.COMMON_NAME, f"Reading Room local authority {tag}"),
        ])
        now = _now()
        constraints = x509.NameConstraints(
            permitted_subtrees=[x509.DNSName(s) for s in SUFFIXES]
            + [x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")), x509.IPAddress(ipaddress.ip_network("::1/128"))],
            excluded_subtrees=None)
        cert = (x509.CertificateBuilder()
                .subject_name(name).issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - BACKDATE)
                .not_valid_after(now + _dt.timedelta(days=CA_DAYS))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
                                             key_encipherment=False, data_encipherment=False, key_agreement=False,
                                             key_cert_sign=True, crl_sign=True, encipher_only=False,
                                             decipher_only=False), critical=True)
                .add_extension(constraints, critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .sign(key, hashes.SHA256()))
        suffix = secrets.token_hex(4)
        tmp_key, tmp_ca = f"{self.key_path}.{suffix}.tmp", f"{self.ca_path}.{suffix}.tmp"
        _write_private(tmp_key, _key_pem(key))
        _write_private(tmp_ca, cert.public_bytes(serialization.Encoding.PEM))
        os.chmod(tmp_ca, 0o644)
        try:
            # the KEY is claimed first, by a link that fails if one exists: only one maker wins, and a ca.pem never
            # appears beside a key that is not its own
            try:
                os.link(tmp_key, self.key_path)
            except FileExistsError:
                return                                    # another maker won; ensure() waits for its ca.pem
            except OSError:
                # a filesystem with no hard links (exFAT, some synced folders): claim the key by exclusive create
                try:
                    fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    return
                with os.fdopen(fd, "wb") as f, open(tmp_key, "rb") as g:
                    f.write(g.read())
                os.replace(tmp_ca, self.ca_path)
                return
            os.link(tmp_ca, self.ca_path)
        finally:
            for p in (tmp_key, tmp_ca):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass

    def _load(self) -> None:
        if sys.platform != "win32":
            mode = os.stat(self.key_path).st_mode & 0o077
            if mode:
                os.chmod(self.key_path, 0o600)       # someone loosened it; tighten rather than serve with it
        with open(self.ca_path, "rb") as f:
            self._ca = x509.load_pem_x509_certificate(f.read())
        with open(self.key_path, "rb") as f:
            self._ca_key = serialization.load_pem_private_key(f.read(), password=None)
        if self._ca_key.public_key().public_numbers() != self._ca.public_key().public_numbers():
            raise LocalCAError(f"{self.key_path} is not the key of {self.ca_path}")
        if _not_after(self._ca) <= _now():
            lapsed = _not_after(self._ca).date().isoformat()
            self._ca = self._ca_key = None
            raise LocalCAError(f"the room's authority lapsed on {lapsed}: move {self.folder} aside, run "
                               "`readingroom tls init`, and trust the new one")

    def fingerprint(self) -> str:
        """SHA-256 of the authority's certificate (DER), as `AB:CD:…`: what the trust prompt shows."""
        der = self.ensure().public_bytes(serialization.Encoding.DER)
        h = hashlib.sha256(der).hexdigest().upper()
        return ":".join(h[i:i + 2] for i in range(0, len(h), 2))

    # ── leaves ─────────────────────────────────────────────────────────────────────────────────────────────

    def _leaf_path(self, host: str) -> str:
        return os.path.join(self.leaf_dir, f"{host}.pem")

    def leaf(self, host: str) -> str:
        """The path of a PEM holding `host`'s certificate then its key, issued now when there is none, it lapses
        within RENEW_BEFORE, or it was not issued by this authority. Raises LocalCAError for a name outside
        `.local`/`.localhost`."""
        if not valid_host(host):
            raise LocalCAError(f"{host!r} is not a name under .local or .localhost")
        with self._lock:
            ca = self.ensure()
            path = self._leaf_path(host)
            cert = self._read_leaf(path)
            if cert is not None and cert.issuer == ca.subject and self._fresh(_not_after(cert)):
                try:
                    cert.verify_directly_issued_by(ca)
                    return path
                except Exception:  # noqa: BLE001 — signed by an earlier authority of the same name: re-issue
                    pass
            self._issue(host, path)
            return path

    def _fresh(self, not_after: _dt.datetime) -> bool:
        """Whether a leaf lapsing at `not_after` is still served. It is renewed RENEW_BEFORE its end, except in the
        authority's own last days, where every leaf is capped at the authority's end and re-issuing cannot help."""
        now = _now()
        if not_after <= now:
            return False
        return not_after - now > RENEW_BEFORE or not_after >= _not_after(self._ca)

    @staticmethod
    def _read_leaf(path: str) -> Optional[x509.Certificate]:
        try:
            with open(path, "rb") as f:
                return x509.load_pem_x509_certificate(f.read())
        except (FileNotFoundError, ValueError):
            return None

    def _issue(self, host: str, path: str) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        now = _now()
        ca = self._ca
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
                .issuer_name(ca.subject)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - BACKDATE)
                .not_valid_after(min(now + _dt.timedelta(days=LEAF_DAYS), _not_after(ca)))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                             key_encipherment=False, data_encipherment=False, key_agreement=False,
                                             key_cert_sign=False, crl_sign=False, encipher_only=False,
                                             decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False)
                .sign(self._ca_key, hashes.SHA256()))
        _write_private(path, cert.public_bytes(serialization.Encoding.PEM) + _key_pem(key))
        self._contexts.pop(host, None)

    def leaves(self) -> list:
        """[{host, not_after}] for every leaf on disk, by name."""
        out = []
        if os.path.isdir(self.leaf_dir):
            for fn in sorted(os.listdir(self.leaf_dir)):
                if fn.endswith(".pem"):
                    cert = self._read_leaf(os.path.join(self.leaf_dir, fn))
                    if cert is not None:
                        out.append({"host": fn[:-4], "not_after": _not_after(cert).isoformat()})
        return out

    # ── serving ────────────────────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _server_context(pem: str) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(pem)
        return ctx

    def context_for(self, host: str) -> ssl.SSLContext:
        """A server context presenting `host`'s certificate, cached until its leaf needs renewing."""
        with self._lock:
            self.ensure()
            hit = self._contexts.get(host)
            if hit is not None and self._fresh(hit[1]):
                return hit[0]
            pem = self.leaf(host)
            try:
                ctx = self._server_context(pem)
            except (ssl.SSLError, ValueError, OSError):
                self._issue(host, pem)                     # a damaged leaf (its key unreadable): issue it afresh
                ctx = self._server_context(pem)
            self._contexts[host] = (ctx, _not_after(self._read_leaf(pem)))
            return ctx

    def sni_context(self, names: Callable[[], Iterable[str]], *, on_error: Callable = None) -> ssl.SSLContext:
        """The ONE context the https listener is given. `names()` returns the hosts being served right now
        (`family.local`, …) and is asked on every handshake, so a name added while the room runs is served at
        once. `names()` must be cheap and must not block: it runs inside the handshake on the event loop (give it
        `NameWatch(...).current`, which re-reads every few seconds off the loop). A handshake for any other name, or with no name, is refused (the callback answers
        `unrecognized_name`; asyncio's TLS transport then closes the connection, so a browser shows a closed
        connection rather than a name error)."""
        self.ensure()
        # the base context needs a certificate of its own to be a valid server context; it is never presented,
        # because every handshake is either switched to a name's context or refused
        base = self.context_for("localhost")

        def pick(sslobj, server_name, _ctx):
            try:
                host = (server_name or "").lower()
                if not host or host not in names():
                    return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
                sslobj.context = self.context_for(host)
                return None
            except Exception as e:  # noqa: BLE001 — a failure here must refuse the handshake, not crash the loop
                if on_error is not None:
                    on_error(e)
                return ssl.ALERT_DESCRIPTION_INTERNAL_ERROR

        base.sni_callback = pick
        return base

    # ── trust (the person's step) ──────────────────────────────────────────────────────────────────────────

    def trust_command(self) -> Optional[list]:
        """The command that trusts this authority for the current user, or None where there is no single one
        (Linux: distribution-specific; `trust_hint()` says what to do)."""
        if sys.platform == "darwin":
            return ["security", "add-trusted-cert", "-r", "trustRoot", "-p", "ssl", "-k",
                    os.path.expanduser("~/Library/Keychains/login.keychain-db"), self.ca_path]
        if sys.platform == "win32":
            return ["certutil", "-user", "-addstore", "Root", self.ca_path]
        return None

    def trust_hint(self) -> str:
        if self.trust_command() is not None:
            return "run the trust command once; your system asks you to confirm"
        return (f"add {self.ca_path} to your system's trust store (Debian/Ubuntu: copy it to "
                "/usr/local/share/ca-certificates/ as a .crt and run update-ca-certificates), and to Firefox's "
                "certificate manager if you use Firefox")

    def is_trusted(self) -> Optional[bool]:
        """Whether this computer trusts the authority: True, False, or None when the room cannot tell."""
        if not self.exists():
            return False
        try:
            if sys.platform == "darwin" and shutil.which("security"):
                # verify a LEAF, not the authority itself: the authority is no TLS server certificate (no SAN, no
                # serverAuth), so `-c ca.pem -p ssl` fails even once it is trusted. The leaf's file also holds its
                # key, so a certificate-only copy is handed over.
                leaf = self._read_leaf(self.leaf("localhost"))
                with tempfile.TemporaryDirectory() as d:
                    cert_only = os.path.join(d, "leaf.pem")
                    with open(cert_only, "wb") as f:
                        f.write(leaf.public_bytes(serialization.Encoding.PEM))
                    r = subprocess.run(["security", "verify-cert", "-c", cert_only, "-c", self.ca_path, "-p", "ssl",
                                        "-n", "localhost", "-L", "-q"], capture_output=True, timeout=10)
                return r.returncode == 0
            if sys.platform == "win32" and shutil.which("certutil"):
                der = self.ensure().public_bytes(serialization.Encoding.DER)
                thumb = hashlib.sha1(der).hexdigest()  # noqa: S324 — certutil names a certificate by its SHA-1
                r = subprocess.run(["certutil", "-user", "-verifystore", "Root", thumb],
                                   capture_output=True, timeout=10)
                return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return None
        return None

    def status(self) -> dict:
        """What `readingroom tls status` and the Services panel show. Never creates the authority."""
        out = {"folder": self.folder, "ca": self.ca_path, "exists": self.exists()}
        if out["exists"]:
            try:
                ca = self.ensure()
            except LocalCAError as e:
                out.update(error=str(e), trust_command=self.trust_command(), trust_hint=self.trust_hint())
                return out
            out.update(fingerprint=self.fingerprint(), not_after=_not_after(ca).isoformat(),
                       trusted=self.is_trusted(), leaves=self.leaves())
            if _not_after(ca) - _now() < _dt.timedelta(days=180):
                out["warning"] = ("the authority lapses on " + _not_after(ca).date().isoformat() + ": move the "
                                  "folder aside, run `readingroom tls init` and trust the new one before then")
        out["trust_command"] = self.trust_command()
        out["trust_hint"] = self.trust_hint()
        return out


class NameWatch:
    """The hosts being served, re-read OFF the event loop every `every` seconds, so the TLS handshake (which asks
    for them inside asyncio's loop) only reads a set. Reading the archives touches several files per archive; doing
    that on every connection would stall the http listener too. A failed read keeps the last good set (one broken
    archive must not take every name down) and is reported through `on_error`."""

    def __init__(self, names: Callable[[], Iterable[str]], *, every: float = NAMES_EVERY, on_error: Callable = None):
        self._names = names
        self.every = every
        self._on_error = on_error
        self.current: frozenset = frozenset()
        self._last_error: Optional[str] = None
        self._stop = threading.Event()

    def refresh(self) -> frozenset:
        try:
            self.current = frozenset(h for h in self._names() if valid_host(h))
            self._last_error = None
        except Exception as e:  # noqa: BLE001 — keep serving what was served
            if self._on_error is not None and str(e) != self._last_error:
                self._on_error(e)                          # once per distinct failure, not every few seconds
            self._last_error = str(e)
        return self.current

    def start(self) -> "NameWatch":
        self.refresh()

        def loop():
            while not self._stop.wait(self.every):
                self.refresh()

        threading.Thread(target=loop, name="tls-names", daemon=True).start()
        return self

    def stop(self) -> None:
        self._stop.set()
