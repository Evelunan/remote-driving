"""Generate a self-signed server certificate for an IP address or DNS name."""

import argparse
import datetime
import ipaddress
import os
import re
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = ROOT / "configs" / "tls"


def host_identity(value: str) -> tuple[str, x509.GeneralName]:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        labels = value.rstrip(".").split(".")
        if not value or any(
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in labels
        ):
            raise ValueError("host must be an IP address or DNS name") from None
        return value, x509.DNSName(value.rstrip("."))
    return str(address), x509.IPAddress(address)


def certificate_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise argparse.ArgumentTypeError(
            "name must contain only letters, digits, dot, underscore or hyphen"
        )
    return value


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate a named self-signed server certificate and private key."
    )
    parser.add_argument("--host", required=True, help="IP address or DNS SAN")
    parser.add_argument(
        "--name",
        required=True,
        type=certificate_name,
        help="output basename, producing NAME.pem and NAME.key",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="output directory (default: configs/tls)",
    )
    args = parser.parse_args()

    try:
        common_name, san = host_identity(args.host)
    except ValueError as exc:
        parser.error(str(exc))

    output_dir = args.output_dir.expanduser().resolve()
    certificate = output_dir / f"{args.name}.pem"
    private_key_path = output_dir / f"{args.name}.key"
    if certificate.exists() or private_key_path.exists():
        parser.error(
            f"refusing to overwrite existing files: {certificate} or {private_key_path}"
        )
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.TemporaryDirectory(
            prefix=f"{args.name}-", dir=output_dir
        ) as temp:
            temp_dir = Path(temp)
            temp_cert = temp_dir / certificate.name
            temp_key = temp_dir / private_key_path.name
            private_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            now = datetime.datetime.now(datetime.timezone.utc)
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
            generated_certificate = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(subject)
                .public_key(private_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(minutes=1))
                .not_valid_after(now + datetime.timedelta(days=825))
                .add_extension(x509.SubjectAlternativeName([san]), critical=False)
                .add_extension(
                    x509.BasicConstraints(ca=False, path_length=None), critical=True
                )
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True,
                        content_commitment=False,
                        key_encipherment=True,
                        data_encipherment=False,
                        key_agreement=False,
                        key_cert_sign=False,
                        crl_sign=False,
                        encipher_only=None,
                        decipher_only=None,
                    ),
                    critical=True,
                )
                .add_extension(
                    x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                    critical=False,
                )
                .sign(private_key, hashes.SHA256())
            )
            temp_cert.write_bytes(
                generated_certificate.public_bytes(serialization.Encoding.PEM)
            )
            temp_key.write_bytes(
                private_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            if os.name == "posix":
                temp_key.chmod(0o600)
            # Hard links make publication fail safely if either destination appeared meanwhile.
            os.link(temp_cert, certificate)
            try:
                os.link(temp_key, private_key_path)
            except Exception:
                certificate.unlink(missing_ok=True)
                raise
    except OSError as exc:
        parser.error(f"certificate generation failed: {exc}")

    if os.name == "posix":
        private_key_path.chmod(0o600)
    print(f"Certificate: {certificate}")
    print(f"Private key: {private_key_path}")
    print(
        "Copy the certificate to client hosts manually; keep the private key on the server."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
