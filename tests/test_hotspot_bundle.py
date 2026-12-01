"""Hotspot portal bundle: pages, certificate and the install script.

MikroTik serves the login page from its own /hotspot directory, so the platform
renders those files, serves them over the signed provisioning link, and the
router fetches them. These tests cover the rendered content without a router.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.integrations.mikrotik.hotspot_bundle import (  # noqa: E402
    BUNDLE_FILES, generate_certificate, portal_files,
)


class _Org:
    name = "Bhatek <ISP>"
    slug = "bhatek"


class _Router:
    name = "Ruiru MK"
    wireguard_ip = "10.0.116.12"
    id = 42


def test_bundle_has_the_files_a_hotspot_profile_needs():
    files = portal_files(_Org(), _Router())
    assert set(files) == set(BUNDLE_FILES)
    for name, body in files.items():
        assert body.lstrip().startswith('<!DOCTYPE html>'), name
        # every page relies on RouterOS template substitution
        assert '$(' in body, name


def test_login_page_uses_routeros_variables_and_branding():
    body = portal_files(_Org(), _Router())['login.html']
    # RouterOS substitutes these at serve time
    assert '$(link-login-only)' in body
    assert '$(username)' in body
    assert '$(error)' in body
    # organisation name is escaped, not injected raw
    assert 'Bhatek &lt;ISP&gt;' in body
    assert '<ISP>' not in body
    # the phone field posts the M-Pesa code
    assert 'name="password"' in body
    assert 'M-Pesa' in body


def test_already_logged_in_and_error_pages_exist():
    files = portal_files(_Org(), _Router())
    assert '$(link-logout)' in files['rlogin.html']
    assert '$(error)' in files['error.html']
    assert '$(link-redirect)' in files['alogin.html']


def test_certificate_is_a_valid_self_signed_pair():
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert_pem, key_pem = generate_certificate('wifi.bhalinks.com')
    assert cert_pem.startswith('-----BEGIN CERTIFICATE-----')
    assert 'BEGIN' in key_pem and 'PRIVATE KEY' in key_pem

    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    assert cert.subject.get_attributes_for_oid(
        x509.oid.NameOID.COMMON_NAME)[0].value == 'wifi.bhalinks.com'
    # it must be usable as a server certificate
    assert cert.extensions.get_extension_for_class(
        x509.BasicConstraints).value.ca is False

    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    assert key.key_size >= 2048
