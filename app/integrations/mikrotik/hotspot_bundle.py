"""Hotspot portal bundle: the files a MikroTik needs to show our captive portal.

MikroTik serves the login page from its own `/hotspot` directory, so the portal
has to live on the router. Rather than hand-editing RouterOS files, the platform
renders them here (branded per organization), serves them over the same signed
provisioning link that installs the router, and the onboarding script fetches
each one.

It also renders a self-signed certificate so the login page can be served over
HTTPS (`/ip hotspot profile ssl-certificate`). A self-signed certificate does
not encrypt anything an attacker could not already read from the signed link,
and it removes the browser "not secure" warning for the portal's own origin.

Files use MikroTik's template variables: `$(link-login-only)`, `$(username)`,
`$(error)`, `$(mac)`, `$(ip)`, `$(link-orig)`, `$(link-redirect)`.
"""

from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from typing import Dict, Tuple

#: The files the hotspot profile needs. `html-directory=hotspot` is set by the
#: provisioner, so these names map to /hotspot/<name> on the router.
PORTAL_FILES = (
    'login.html',
    'alogin.html',
    'rlogin.html',
    'error.html',
    'redirect.html',
    'status.html',
)


def _brand(organization, router) -> Dict[str, str]:
    name = getattr(organization, 'name', None) or 'Internet'
    slug = (getattr(organization, 'slug', None) or 'portal').strip().lower()
    accent = '#2d6a4f'
    return {
        'name': html.escape(name),
        'slug': html.escape(slug),
        'accent': accent,
        'router': html.escape(getattr(router, 'name', '') or ''),
        'gateway': html.escape(str(getattr(router, 'wireguard_ip', '') or '')),
    }


def _page(title: str, body: str, brand: Dict[str, str], *, auto: bool = False) -> str:
    redirect = ('<meta http-equiv="refresh" content="1; url=$(link-redirect)">'
                if auto else '')
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · {brand['name']}</title>
{redirect}
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
         background: #f4f6f9; color: #101828; padding: 20px; }}
  .card {{ width: 100%; max-width: 380px; background: #fff; border: 1px solid #e4e8ef;
           border-radius: 16px; padding: 26px 22px; box-shadow: 0 8px 30px rgba(16,24,40,.08); }}
  .brand {{ font-size: 12px; font-weight: 800; letter-spacing: .06em;
            text-transform: uppercase; color: {brand['accent']}; margin-bottom: 6px; }}
  h1 {{ margin: 0 0 6px; font-size: 19px; }}
  p  {{ margin: 0 0 16px; font-size: 13px; color: #667085; line-height: 1.5; }}
  label {{ display: block; font-size: 11px; font-weight: 700; color: #667085; margin: 0 0 5px; }}
  input {{ width: 100%; padding: 11px 12px; border: 1px solid #d0d5dd; border-radius: 10px;
           font-size: 14px; margin-bottom: 12px; background: #fff; color: #101828; }}
  input:focus {{ outline: 0; border-color: {brand['accent']};
                 box-shadow: 0 0 0 3px rgba(45,106,79,.15); }}
  button {{ width: 100%; padding: 12px; border: 0; border-radius: 10px; cursor: pointer;
            background: {brand['accent']}; color: #fff; font-size: 14px; font-weight: 700; }}
  .err {{ background: #fef3f2; border: 1px solid #fecdca; color: #b42318;
          border-radius: 10px; padding: 10px 12px; font-size: 12px; margin-bottom: 14px; }}
  .muted {{ font-size: 11px; color: #98a2b3; text-align: center; margin-top: 14px; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def login_page(brand: Dict[str, str]) -> str:
    body = f"""
<div class="card">
  <div class="brand">{brand['name']}</div>
  <h1>Connect to the internet</h1>
  <p>Enter the phone number you paid with and the M-Pesa receipt code.</p>
  $(if error)<div class="err">$(error)</div>$(endif)
  <form name="login" action="$(link-login-only)" method="post"
        onSubmit="return doLogin()">
    <input type="hidden" name="dst" value="$(link-orig)">
    <input type="hidden" name="popup" value="true">
    <label for="username">Phone number</label>
    <input id="username" name="username" type="tel" inputmode="tel"
           value="$(username)" placeholder="07XX XXX XXX" autocomplete="tel" required>
    <label for="password">M-Pesa receipt code</label>
    <input id="password" name="password" type="text" placeholder="e.g. QK8H3X9P"
           autocomplete="one-time-code" required>
    <button type="submit">Connect</button>
  </form>
  <div class="muted">Not paid yet? Buy a plan from the shop, then return here.</div>
</div>
<script>
function doLogin() {{
  var u = document.getElementById('username').value.trim();
  var p = document.getElementById('password').value.trim();
  if (!u || !p) {{ return false; }}
  /* A phone typed as 07.. is normalised to 2547.. to match the platform. */
  if (/^0\\d{{9}}$/.test(u)) {{ document.getElementById('username').value = '254' + u.slice(1); }}
  return true;
}}
</script>
"""
    return _page('Connect', body, brand)


def alogin_page(brand: Dict[str, str]) -> str:
    body = f"""
<div class="card">
  <div class="brand">{brand['name']}</div>
  <h1>You're connected</h1>
  <p>Welcome, $(username). Taking you to your page…</p>
  <div class="muted">If nothing happens, <a href="$(link-redirect)">tap here</a>.</div>
</div>
"""
    return _page('Connected', body, brand, auto=True)


def rlogin_page(brand: Dict[str, str]) -> str:
    body = f"""
<div class="card">
  <div class="brand">{brand['name']}</div>
  <h1>Already signed in</h1>
  <p>$(username) is connected on this device.</p>
  <div class="muted"><a href="$(link-logout)">Sign out</a></div>
</div>
"""
    return _page('Signed in', body, brand)


def error_page(brand: Dict[str, str]) -> str:
    body = f"""
<div class="card">
  <div class="brand">{brand['name']}</div>
  <h1>Could not connect</h1>
  <div class="err">$(error)</div>
  <p>Check your phone number and the M-Pesa receipt code, then try again.</p>
  <button onclick="history.back()">Try again</button>
</div>
"""
    return _page('Error', body, brand)


def redirect_page(brand: Dict[str, str]) -> str:
    body = f"""
<div class="card">
  <div class="brand">{brand['name']}</div>
  <h1>Redirecting</h1>
  <p>Opening $(link-orig)…</p>
</div>
"""
    return _page('Redirecting', body, brand, auto=True)


def status_page(brand: Dict[str, str]) -> str:
    body = f"""
<div class="card">
  <div class="brand">{brand['name']}</div>
  <h1>Connection status</h1>
  <p>Device: $(mac)<br>Address: $(ip)<br>Uptime: $(uptime)</p>
  <p>Downloaded $(bytes-in-nice) · Uploaded $(bytes-out-nice)</p>
  <div class="muted"><a href="$(link-logout)">Sign out</a></div>
</div>
"""
    return _page('Status', body, brand)


def portal_files(organization, router) -> Dict[str, str]:
    """Render every hotspot file for this organization/router."""
    brand = _brand(organization, router)
    return {
        'login.html': login_page(brand),
        'alogin.html': alogin_page(brand),
        'rlogin.html': rlogin_page(brand),
        'error.html': error_page(brand),
        'redirect.html': redirect_page(brand),
        'status.html': status_page(brand),
    }


BUNDLE_FILES = PORTAL_FILES


def generate_certificate(common_name: str, days: int = 825) -> Tuple[str, str]:
    """Create a self-signed certificate/key pair for the hotspot login page.

    Returns (certificate_pem, private_key_pem) as text. The private key is only
    ever handed to the router over the signed provisioning channel.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name[:64])])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(common_name[:64])]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode('ascii')
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode('ascii')
    return cert_pem, key_pem
