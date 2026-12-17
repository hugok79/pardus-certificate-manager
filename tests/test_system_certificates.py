"""
Unit tests for system certificate helpers, store loading, and the admin helper.
"""

import io
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

# so we can import the app modules the same way the app does
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from system.certificate_info import (
    cert_info,
    fingerprint_sha256,
    is_ca,
    is_duplicate,
    is_self_signed,
    validity_status,
)
import system.system_cert_admin as admin
from system.system_cert_store import (
    UndoIncomplete,
    _display_name,
    install_certificate,
    load_certificate,
)


@pytest.fixture(autouse=True)
def no_real_system_cert_dir(tmp_path_factory, monkeypatch):
    """Keep the admin helper away from the real /etc/ssl/certs."""
    monkeypatch.setattr(admin, "SYSTEM_CERT_DIR", tmp_path_factory.mktemp("etc"))


def make_cert(common_name="Test CA", is_ca_flag=True, days_before=-1, days_after=30):
    """Small throwaway certificate for tests."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + timedelta(days=days_before))
        .not_valid_after(now + timedelta(days=days_after))
        .add_extension(x509.BasicConstraints(ca=is_ca_flag, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )


def test_fingerprint_looks_like_sha256():
    cert = make_cert()
    fp = fingerprint_sha256(cert)
    assert len(fp) == 64
    assert fp == fingerprint_sha256(cert)


def test_ca_and_self_signed_flags():
    ca = make_cert(is_ca_flag=True)
    leaf = make_cert(common_name="Leaf", is_ca_flag=False)

    assert is_ca(ca) is True
    assert is_ca(leaf) is False
    assert is_self_signed(ca) is True


def test_validity_status():
    assert validity_status(make_cert()) == "valid"
    assert validity_status(make_cert(days_before=-60, days_after=-1)) == "expired"
    assert validity_status(make_cert(days_before=1, days_after=60)) == "not_yet_valid"


def test_duplicate_detection():
    a = make_cert(common_name="A")
    b = make_cert(common_name="B")
    assert is_duplicate(a, [a, b]) is True
    assert is_duplicate(a, [b]) is False


def test_cert_info_preview_fields():
    cert = make_cert(common_name="Pardus Test CA")
    info = cert_info(cert)

    assert "Pardus Test CA" in info["subject"]
    assert info["fingerprint"] == fingerprint_sha256(cert)
    assert info["status"] == "valid"
    assert info["is_ca"] is True


def test_load_certificate_from_pem(tmp_path):
    cert = make_cert(common_name="From File")
    path = tmp_path / "ca.crt"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    loaded = load_certificate(path)
    assert loaded is not None
    assert _display_name(loaded, "fallback") == "From File"
    assert load_certificate(tmp_path / "missing.crt") is None


def test_admin_destination_name_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)

    assert admin._destination("my-ca.crt") == tmp_path / "my-ca.crt"
    # path tricks should collapse to basename only
    assert admin._destination("../../evil.crt") == tmp_path / "evil.crt"

    with pytest.raises(SystemExit):
        admin._destination("not-a-crt")


def pem_of(cert):
    return cert.public_bytes(serialization.Encoding.PEM)


def run_admin_install(monkeypatch, name, stdin_bytes):
    """Run the helper's install branch with the given bytes on stdin."""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_bytes)))
    with patch("system.system_cert_admin.subprocess.run"):
        admin.main(["system_cert_admin.py", "install", name])


def test_admin_install_and_remove(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"

    run_admin_install(monkeypatch, name, pem_of(cert))
    assert (tmp_path / name).read_bytes() == pem_of(cert)
    assert (tmp_path / name).stat().st_mode & 0o777 == 0o644

    # same certificate cannot be installed twice
    with pytest.raises(SystemExit):
        run_admin_install(monkeypatch, name, pem_of(cert))

    with patch("system.system_cert_admin.subprocess.run"):
        admin.main(["system_cert_admin.py", "remove", name])
    assert not (tmp_path / name).exists()


def test_admin_install_rejects_other_certificate(tmp_path, monkeypatch):
    """The name is the approved fingerprint, a swapped certificate must fail."""
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    approved = make_cert(common_name="Approved")
    swapped = make_cert(common_name="Swapped")
    name = fingerprint_sha256(approved) + ".crt"

    with pytest.raises(SystemExit):
        run_admin_install(monkeypatch, name, pem_of(swapped))
    assert list(tmp_path.iterdir()) == []


def test_admin_install_rejects_bad_input(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"

    for data in (
        b"",
        b"not a certificate",
        pem_of(cert) + pem_of(make_cert(common_name="Second")),
        pem_of(cert) + b"#" * admin._MAX_PEM_SIZE,
    ):
        with pytest.raises(SystemExit):
            run_admin_install(monkeypatch, name, data)
    assert list(tmp_path.iterdir()) == []


def test_admin_install_writes_only_the_certificate(tmp_path, monkeypatch):
    """Anything next to the certificate (e.g. a private key) is not copied."""
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    key = b"-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n"

    run_admin_install(monkeypatch, name, key + pem_of(cert))
    assert (tmp_path / name).read_bytes() == pem_of(cert)


def test_admin_install_refuses_symlink_destination(tmp_path, monkeypatch):
    """An existing symlink is left in place and its target is not written."""
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    secret = tmp_path / "secret"
    secret.write_bytes(b"ORIGINAL")
    (tmp_path / name).symlink_to(secret)

    with pytest.raises(SystemExit, match="already exists"):
        run_admin_install(monkeypatch, name, pem_of(cert))

    assert secret.read_bytes() == b"ORIGINAL"
    assert (tmp_path / name).is_symlink()
    assert sorted(path.name for path in tmp_path.iterdir()) == [name, "secret"]


def test_admin_install_removes_certificate_when_update_fails(tmp_path, monkeypatch):
    """A failed trust update deletes the certificate it just published."""
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(pem_of(cert))))

    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    # every refresh fails here, also the one of the undo, so the helper
    # exits with its own code instead of the first error
    with patch("system.system_cert_admin.subprocess.run", side_effect=fail):
        with pytest.raises(SystemExit):
            admin.main(["system_cert_admin.py", "install", name])

    assert list(tmp_path.iterdir()) == []


def test_admin_failed_install_is_undone(tmp_path, monkeypatch, capsys):
    """If the trust store update fails, nothing of the certificate is left."""
    local, etc = tmp_path / "local", tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", local)
    monkeypatch.setattr(admin, "SYSTEM_CERT_DIR", etc)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    # links of another certificate must survive
    other = tmp_path / "other.crt"
    other.write_bytes(pem_of(make_cert(common_name="Other")))
    (etc / "other.pem").symlink_to(other)
    (etc / "11111111.0").symlink_to("other.pem")
    calls = []

    def update(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if len(calls) == 1:
            # what update-ca-certificates may have done before it failed
            pem = etc / (fingerprint_sha256(cert) + ".pem")
            pem.symlink_to(local / name)
            (etc / "22222222.0").symlink_to(pem.name)
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(pem_of(cert))))
    with patch("system.system_cert_admin.subprocess.run", side_effect=update):
        with pytest.raises(subprocess.CalledProcessError):
            admin.main(["system_cert_admin.py", "install", name])

    assert list(local.iterdir()) == []
    assert sorted(p.name for p in etc.iterdir()) == ["11111111.0", "other.pem"]
    # the bundle is rebuilt by a second, normal refresh (never --fresh), and
    # the output is kept away from the caller's pipe
    assert [cmd for cmd, _ in calls] == [["update-ca-certificates"]] * 2
    assert all(kw["stdout"] == subprocess.DEVNULL for _, kw in calls)
    assert "could not be undone" not in capsys.readouterr().err

    # and the same certificate can be installed again
    run_admin_install(monkeypatch, name, pem_of(cert))
    assert (local / name).read_bytes() == pem_of(cert)


def test_admin_reports_incomplete_undo(tmp_path, monkeypatch, capsys):
    """If the refresh after the undo fails too, this is said clearly."""
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path / "local")
    monkeypatch.setattr(admin, "SYSTEM_CERT_DIR", tmp_path / "etc")
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    error = subprocess.CalledProcessError(1, "update-ca-certificates")

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(pem_of(cert))))
    with patch("system.system_cert_admin.subprocess.run", side_effect=error) as run:
        with pytest.raises(SystemExit) as exit_info:
            admin.main(["system_cert_admin.py", "install", name])

    # its own exit code, so the caller can tell it from a plain failure
    assert exit_info.value.code == admin.EXIT_NOT_UNDONE
    assert run.call_count == 2
    assert "could not be undone completely" in capsys.readouterr().err
    assert list((tmp_path / "local").iterdir()) == []


@pytest.mark.parametrize("unmanaged_link", [False, True])
def test_admin_undo_cleans_stale_bundle(tmp_path, monkeypatch, unmanaged_link):
    """
    update-ca-certificates keeps the old bundle when no certificate is left,
    the undo must take the failed one out of it.
    """
    local, etc = tmp_path / "local", tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", local)
    monkeypatch.setattr(admin, "SYSTEM_CERT_DIR", etc)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    bundle = etc / "ca-certificates.crt"
    calls = []
    if unmanaged_link:
        unmanaged = tmp_path / "unmanaged.crt"
        unmanaged.write_bytes(pem_of(make_cert(common_name="Unmanaged")))
        (etc / "unmanaged.pem").symlink_to(unmanaged)

    def update(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            # the bundle was already written when it failed
            bundle.write_bytes(pem_of(cert))
            raise subprocess.CalledProcessError(1, cmd)
        # second run: nothing to write, the bundle is left as it is

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(pem_of(cert))))
    with patch("system.system_cert_admin.subprocess.run", side_effect=update):
        with pytest.raises(subprocess.CalledProcessError):
            admin.main(["system_cert_admin.py", "install", name])

    assert list(local.iterdir()) == []
    assert bundle.read_bytes() == b""
    if unmanaged_link:
        assert (etc / "unmanaged.pem").resolve(strict=True) == unmanaged


@pytest.mark.parametrize("bundle_rebuilt", [False, True])
def test_admin_remove_uses_bundle_identity(tmp_path, monkeypatch, bundle_rebuilt):
    local, etc = tmp_path / "local", tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", local)
    monkeypatch.setattr(admin, "SYSTEM_CERT_DIR", etc)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"
    pem = pem_of(cert)
    bundle = etc / "ca-certificates.crt"
    unmanaged = tmp_path / "unmanaged.crt"
    unmanaged.write_bytes(pem_of(make_cert(common_name="Unmanaged")))
    (etc / "unmanaged.pem").symlink_to(unmanaged)

    run_admin_install(monkeypatch, name, pem)
    bundle.write_bytes(pem)

    def update(cmd, **kwargs):
        assert cmd == ["update-ca-certificates", "--fresh"]
        if bundle_rebuilt:
            # Another configured source for the same CA keeps it trusted.
            refreshed_bundle = etc / "ca-certificates.crt.new"
            refreshed_bundle.write_bytes(pem)
            refreshed_bundle.replace(bundle)

    with patch("system.system_cert_admin.subprocess.run", side_effect=update):
        admin.main(["system_cert_admin.py", "remove", name])

    assert not (local / name).exists()
    assert bundle.read_bytes() == (pem if bundle_rebuilt else b"")
    assert (etc / "unmanaged.pem").resolve(strict=True) == unmanaged


def test_admin_install_start_failure_removes_certificate(tmp_path, monkeypatch, capsys):
    """If update-ca-certificates cannot even start, only the file is removed."""
    monkeypatch.setattr(admin, "LOCAL_CA_DIR", tmp_path)
    cert = make_cert()
    name = fingerprint_sha256(cert) + ".crt"

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(pem_of(cert))))
    with patch(
        "system.system_cert_admin.subprocess.run", side_effect=FileNotFoundError()
    ) as run:
        with pytest.raises(FileNotFoundError):
            admin.main(["system_cert_admin.py", "install", name])

    assert run.call_count == 1
    assert list(tmp_path.iterdir()) == []
    assert "could not be undone" not in capsys.readouterr().err


def test_store_install_sends_previewed_certificate_on_stdin():
    """No source path reaches the helper, only the loaded certificate."""
    cert = make_cert()
    with patch("system.system_cert_store.subprocess.run") as run:
        run.return_value.returncode = 0
        assert install_certificate(cert) is True

    args, kwargs = run.call_args
    assert args[0][0] == "pkexec"
    assert args[0][2:] == ["install", fingerprint_sha256(cert) + ".crt"]
    assert kwargs["input"] == pem_of(cert)


def test_store_install_tells_incomplete_undo_from_failure():
    cert = make_cert()
    with patch("system.system_cert_store.subprocess.run") as run:
        run.return_value.returncode = 1
        assert install_certificate(cert) is False

        # the helper and the store must agree on this exit code
        run.return_value.returncode = admin.EXIT_NOT_UNDONE
        with pytest.raises(UndoIncomplete):
            install_certificate(cert)
