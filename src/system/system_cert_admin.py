#!/usr/bin/python3
"""
Privileged helper for the system trust store.

Runs as root via pkexec
It writes one CA certificate into /usr/local/share/ca-certificates (or removes)
refreshes the trust store.

    system_cert_admin.py install <sha256>.crt   (PEM certificate on stdin)
    system_cert_admin.py remove  <name.crt>
"""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

LOCAL_CA_DIR = Path("/usr/local/share/ca-certificates")
SYSTEM_CERT_DIR = Path("/etc/ssl/certs")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.crt$")
_MAX_PEM_SIZE = 64 * 1024
# The install failed and could not be undone completely. system_cert_store.py
# knows this value too, it cannot import this file when installed
EXIT_NOT_UNDONE = 3


def _destination(name):
    safe = Path(name).name
    if not _NAME_RE.fullmatch(safe):
        sys.exit(f"invalid certificate name: {name}")
    return LOCAL_CA_DIR / safe


def _refresh_store(*args):
    # The output is not used. It must not go to the caller's pipe: if the
    # caller is gone, update-ca-certificates dies half way on a write to it
    subprocess.run(
        ["update-ca-certificates", *args], check=True, stdout=subprocess.DEVNULL
    )


def _publish(data, dest, replace=False):
    """
    Write data completely, then put it in place.
    Without replace, an existing file or symlink is left unchanged.
    """
    fd, tmp = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(fd, 0o644)
            out.write(data)
        if replace:
            os.replace(tmp, dest)
        else:
            os.link(tmp, dest)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _refresh_after_removal(pem, *args):
    """Refresh the store and remove the certificate from any stale bundle."""
    bundle = SYSTEM_CERT_DIR / "ca-certificates.crt"
    try:
        previous = bundle.stat() if pem else None
    except FileNotFoundError:
        previous = None

    _refresh_store(*args)
    if previous is None:
        return

    # A normal rebuild replaces the bundle. If there is nothing to write,
    # update-ca-certificates leaves the old file in place.
    try:
        if not os.path.samestat(previous, bundle.stat()):
            return
        data = bundle.read_bytes()
    except FileNotFoundError:
        return
    if pem in data:
        _publish(data.replace(pem, b""), bundle, replace=True)


def _undo_install(dest, pem):
    """
    Remove this certificate's file, trust links and bundle entry.
    Returns False when the cleanup itself fails.
    A normal refresh is used. --fresh would delete every trust link first.
    """
    try:
        dest.unlink(missing_ok=True)
        link = SYSTEM_CERT_DIR / (dest.stem + ".pem")
        if link.is_symlink() and os.readlink(link) == str(dest):
            # hash links (e.g. 0a1b2c3d.0) point to the .pem link by name
            for other in SYSTEM_CERT_DIR.iterdir():
                if other.is_symlink() and os.readlink(other) == link.name:
                    other.unlink()
            link.unlink()
        _refresh_after_removal(pem)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def main(argv):
    # system_cert_admin.py - install - <sha256>.crt, PEM comes from stdin
    # No path from the caller is opened as root, and the name must be the
    # fingerprint of what we got, so only the approved certificate is installed
    if len(argv) == 3 and argv[1] == "install":
        LOCAL_CA_DIR.mkdir(parents=True, exist_ok=True)
        dest = _destination(argv[2])
        data = sys.stdin.buffer.read(_MAX_PEM_SIZE + 1)
        if len(data) > _MAX_PEM_SIZE:
            sys.exit("certificate is too large")
        if data.count(b"-----BEGIN CERTIFICATE-----") != 1:
            sys.exit("expected exactly one PEM certificate")
        try:
            cert = x509.load_pem_x509_certificate(data)
        except ValueError:
            sys.exit("not a valid PEM certificate")
        if dest.name != cert.fingerprint(hashes.SHA256()).hex() + ".crt":
            sys.exit("certificate does not match the requested name")
        # Only the parsed certificate is written, never the raw input. The
        # temporary file has no .crt suffix, update-ca-certificates ignores it
        pem = cert.public_bytes(serialization.Encoding.PEM)
        try:
            _publish(pem, dest)
        except FileExistsError:
            sys.exit(f"certificate already exists: {dest.name}")
        # Do not leave behind a certificate that is reported as failed
        try:
            _refresh_store()
        except OSError:
            # It did not even start, only the file has to go
            dest.unlink(missing_ok=True)
            raise
        except subprocess.CalledProcessError as error:
            if _undo_install(dest, pem):
                raise
            print(
                f"install failed ({error}) and could not be undone completely, "
                "the certificate may still be trusted until "
                "update-ca-certificates runs successfully",
                file=sys.stderr,
            )
            sys.exit(EXIT_NOT_UNDONE)
    # system_cert_admin.py - remove - destination.crt
    elif len(argv) == 3 and argv[1] == "remove":
        dest = _destination(argv[2])
        # read it while it is there, to find it in the bundle afterwards
        pem = dest.read_bytes() if dest.is_file() else b""
        dest.unlink(missing_ok=True)
        _refresh_after_removal(pem, "--fresh")
    else:
        sys.exit("usage: system_cert_admin.py install <name> < cert.pem | remove <name>")


if __name__ == "__main__":
    main(sys.argv)
