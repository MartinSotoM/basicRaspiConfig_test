from __future__ import annotations

import ipaddress
import logging
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("sqc.tls")


def _generate_with_cryptography(cert_path: Path, key_path: Path) -> bool:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except Exception:
        return False

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "LabSens PUCV"),
            x509.NameAttribute(NameOID.COMMON_NAME, "sqc.local"),
        ]
    )

    now = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
    )
    if hasattr(builder, "not_valid_before_utc"):
        builder = builder.not_valid_before_utc(now - timedelta(days=1)).not_valid_after_utc(
            now + timedelta(days=3650)
        )
    else:
        naive_now = now.replace(tzinfo=None)
        builder = builder.not_valid_before(naive_now - timedelta(days=1)).not_valid_after(
            naive_now + timedelta(days=3650)
        )

    san = x509.SubjectAlternativeName(
        [
            x509.DNSName("sqc.local"),
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.IPv4Address("192.168.50.1")),
            x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
        ]
    )
    cert = builder.add_extension(san, critical=False).sign(key, hashes.SHA256())

    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return True


def _generate_with_openssl(cert_path: Path, key_path: Path) -> bool:
    if not shutil.which("openssl"):
        return False
    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-sha256",
        "-days",
        "3650",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-subj",
        "/O=LabSens PUCV/CN=sqc.local",
        "-addext",
        "subjectAltName=DNS:sqc.local,DNS:localhost,IP:192.168.50.1,IP:127.0.0.1",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    return proc.returncode == 0 and cert_path.exists() and key_path.exists()


def ensure_tls_cert(cert_dir: Path) -> Optional[tuple[str, str]]:
    """Asegura certs/sqc.crt y certs/sqc.key; devuelve (cert, key) o None si no hay soporte."""
    cert_dir = Path(cert_dir)
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / "sqc.crt"
    key_path = cert_dir / "sqc.key"

    if cert_path.exists() and key_path.exists():
        return str(cert_path), str(key_path)

    try:
        if _generate_with_cryptography(cert_path, key_path):
            logger.info("Certificado HTTPS local generado con cryptography en %s", cert_dir)
            return str(cert_path), str(key_path)
        if _generate_with_openssl(cert_path, key_path):
            logger.info("Certificado HTTPS local generado con openssl en %s", cert_dir)
            return str(cert_path), str(key_path)
    except Exception as exc:
        logger.warning("No se pudo generar certificado HTTPS: %s", exc)

    logger.warning("HTTPS no disponible (falta cryptography/openssl). Se usara HTTP.")
    return None