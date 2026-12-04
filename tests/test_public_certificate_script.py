import subprocess
import sys
from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import ExtensionOID

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "generate_server_certificate.py"


def test_requires_host_and_output_name():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "--host" in result.stderr
    assert "--name" in result.stderr


def test_generates_server_public_certificate_with_ip_san_and_refuses_overwrite(
    tmp_path,
):
    output = tmp_path / "tls"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--host",
            "8.153.81.13",
            "--name",
            "server-public",
            "--output-dir",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    certificate = output / "server-public.pem"
    private_key = output / "server-public.key"
    cert = x509.load_pem_x509_certificate(certificate.read_bytes())
    san = cert.extensions.get_extension_for_oid(
        ExtensionOID.SUBJECT_ALTERNATIVE_NAME
    ).value
    assert any(
        str(address) == "8.153.81.13"
        for address in san.get_values_for_type(x509.IPAddress)
    )
    assert private_key.is_file()
    original_certificate = certificate.read_bytes()

    refused = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--host",
            "8.153.81.13",
            "--name",
            "server-public",
            "--output-dir",
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert certificate.read_bytes() == original_certificate
