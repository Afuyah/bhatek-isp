"""Operator pages that need a router to exist.

The router detail page crashed in production with
``'Router' object has no attribute 'network_id'`` because the network layer was
removed from the model while the view still referenced it. These tests render the
pages that depend on a Router row, so that class of straggler is caught here.
"""

from uuid import UUID, uuid4

import pytest


def _make_router(app, org_id, **overrides):
    from app.core.database.session import db
    from app.models.router import Router

    # wireguard_ip and radius_secret are unique columns
    suffix = uuid4().hex[:6]
    address = f'10.0.99.{int(suffix, 16) % 200 + 20}'
    data = {
        'organization_id': UUID(str(org_id)),
        'name': f'Page Test Router {suffix}',
        'ip_address': address,
        'local_ip': address,
        'username': f'bhatek-{suffix}',
        'password_encrypted': 'not-a-real-ciphertext',
        'wireguard_ip': address,
        'status': 'online',
        'radius_secret': f'testsecret-{suffix}',
    }
    data.update(overrides)

    with app.app_context():
        router = Router(**data)
        db.session.add(router)
        db.session.commit()
        return str(router.id)


def test_router_detail_page_renders(auth_client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    response = auth_client.get(
        f"/organization/{ids['org_id']}/routers/{router_id}",
        headers={'Accept': 'text/html'},
    )
    assert response.status_code == 200, response.get_data(as_text=True)[:500]
    body = response.get_data(as_text=True)
    assert 'Page Test Router' in body


def test_router_configure_page_renders(auth_client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    response = auth_client.get(
        f"/organization/{ids['org_id']}/routers/{router_id}/configure",
        headers={'Accept': 'text/html'},
    )
    assert response.status_code == 200, response.get_data(as_text=True)[:500]
    body = response.get_data(as_text=True)
    # the port checkboxes and the WLAN toggle are the point of this page
    assert 'name="lan_ports"' in body
    assert 'name="use_wlan"' in body


def test_router_edit_page_renders(auth_client, app, ids):
    """The edit form used to contain a network <select> that no longer exists."""
    router_id = _make_router(app, ids['org_id'])
    response = auth_client.get(
        f"/organization/{ids['org_id']}/routers/{router_id}/edit",
        headers={'Accept': 'text/html'},
    )
    assert response.status_code == 200, response.get_data(as_text=True)[:500]


def test_router_list_api_has_no_network_filter(client, app, ids):
    """The list endpoint used to accept network_id and pass it to the service."""
    login = client.post('/api/v1/auth/login',
                        json={'email': 'admin@acme.test', 'password': 'Passw0rd!x'})
    assert login.status_code == 200
    headers = {'Authorization': f"Bearer {login.get_json()['access_token']}"}

    ok = client.get('/api/v1/routers?status=online', headers=headers)
    assert ok.status_code == 200, ok.get_data(as_text=True)[:300]

    # an unknown query parameter must be ignored, not blow up
    ignored = client.get('/api/v1/routers?network_id=nonsense', headers=headers)
    assert ignored.status_code == 200, ignored.get_data(as_text=True)[:300]


def test_router_wizard_page_renders(auth_client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    response = auth_client.get(
        f"/organization/{ids['org_id']}/routers/{router_id}/wizard",
        headers={'Accept': 'text/html'},
    )
    assert response.status_code == 200, response.get_data(as_text=True)[:500]
    body = response.get_data(as_text=True)
    # the four steps and the port/service controls the operator uses
    for marker in ('Identity', 'Provision', 'Services', 'Done',
                   'name="services"', 'name="lan_ports"', 'name="anti_sharing"',
                   'name="subnet"'):
        assert marker in body, f"wizard is missing {marker!r}"


def test_interfaces_endpoint_returns_json(client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    login = client.post('/api/v1/auth/login',
                        json={'email': 'admin@acme.test', 'password': 'Passw0rd!x'})
    headers = {'Authorization': f"Bearer {login.get_json()['access_token']}"}

    response = client.get(f'/api/v1/routers/{router_id}/interfaces', headers=headers)
    assert response.status_code == 200, response.get_data(as_text=True)[:300]
    payload = response.get_json()
    assert 'interfaces' in payload
    # this router is not reachable in tests, so the list is empty with a reason
    assert payload['interfaces'] == []
    assert payload.get('error')


def _signed_portal_path(client, headers, router_id):
    """Ask the API for the router's provisioning link and return its path."""
    import urllib.parse

    link = client.post(f'/api/v1/routers/{router_id}/onboarding-link', headers=headers)
    assert link.status_code == 200, link.get_data(as_text=True)[:300]
    url = link.get_json()['onboarding']['url']
    return urllib.parse.urlparse(url).path


def test_portal_files_are_served_from_the_signed_link(client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    login = client.post('/api/v1/auth/login',
                        json={'email': 'admin@acme.test', 'password': 'Passw0rd!x'})
    headers = {'Authorization': f"Bearer {login.get_json()['access_token']}"}

    base = _signed_portal_path(client, headers, router_id)

    page = client.get(base + '/hotspot/login.html')
    assert page.status_code == 200, page.get_data(as_text=True)[:300]
    assert page.mimetype == 'text/html'
    assert b'$(link-login-only)' in page.data
    assert 'no-store' in page.headers.get('Cache-Control', '')

    # unknown file names are refused (the bundle is a fixed set)
    assert client.get(base + '/hotspot/secret.html').status_code == 404

    cert = client.get(base + '/cert/cert.pem')
    assert cert.status_code == 200
    assert cert.data.startswith(b'-----BEGIN CERTIFICATE-----')

    key = client.get(base + '/cert/key.pem')
    assert key.status_code == 200
    assert b'PRIVATE KEY' in key.data
    assert client.get(base + '/cert/other.pem').status_code == 404

    install = client.get(base + '/install.rsc')
    assert install.status_code == 200
    body = install.get_data(as_text=True)
    assert 'hotspot/login.html' in body
    assert 'cert.pem' in body and 'key.pem' in body
    assert '/certificate import' in body
    assert 'ssl-certificate' in body


def test_wizard_identity_saves_the_router(auth_client, app, ids):
    from uuid import UUID
    from app.models.router import Router
    from app.core.database.session import db

    router_id = _make_router(app, ids['org_id'])

    response = auth_client.post(
        f"/organization/{ids['org_id']}/routers/{router_id}/wizard",
        data={'action': 'identity', 'name': 'Renamed MK', 'description': 'Main street'},
        headers={'Accept': 'text/html'},
    )
    assert response.status_code in (302, 303), response.get_data(as_text=True)[:300]

    with app.app_context():
        router = Router.query.filter_by(id=UUID(router_id)).first()
        assert router.name == 'Renamed MK'
        assert router.description == 'Main street'


def test_wizard_shows_the_portal_install_command(auth_client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    response = auth_client.get(
        f"/organization/{ids['org_id']}/routers/{router_id}/wizard",
        headers={'Accept': 'text/html'},
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'install.rsc' in body
    assert 'Copy portal command' in body


def test_apply_creates_hotspot_and_pppoe_records(app, ids):
    """The system creates both servers; the operator never adds them by hand."""
    from uuid import UUID
    from app.models.router import HotspotServer, PPPoeServer
    from app.modules.router.service import RouterService

    router_id = _make_router(app, ids['org_id'])
    with app.app_context():
        service = RouterService()
        service._execute_via_vps = lambda *a, **k: [{'ret': 'ok'}]

        result = service.provision_config(
            router_id, ids['org_id'],
            config={'services': ['hotspot', 'pppoe']}, dry_run=False)
        assert result['success'], result

        hotspots = HotspotServer.query.filter_by(router_id=UUID(router_id)).all()
        pppoes = PPPoeServer.query.filter_by(router_id=UUID(router_id)).all()
        assert len(hotspots) == 1, hotspots
        assert hotspots[0].hotspot_id == 'hs-bhatek'
        assert hotspots[0].interface == 'bridge-hotspot'
        assert len(pppoes) == 1, pppoes
        assert pppoes[0].service_name == 'bhatek'

        # re-applying converges instead of duplicating the records
        service.provision_config(
            router_id, ids['org_id'],
            config={'services': ['hotspot', 'pppoe']}, dry_run=False)
        assert HotspotServer.query.filter_by(router_id=UUID(router_id)).count() == 1
        assert PPPoeServer.query.filter_by(router_id=UUID(router_id)).count() == 1


def test_pppoe_only_apply_creates_only_the_pppoe_record(app, ids):
    from uuid import UUID
    from app.models.router import HotspotServer, PPPoeServer
    from app.modules.router.service import RouterService

    router_id = _make_router(app, ids['org_id'])
    with app.app_context():
        service = RouterService()
        service._execute_via_vps = lambda *a, **k: [{'ret': 'ok'}]
        service.provision_config(router_id, ids['org_id'],
                                 config={'services': ['pppoe']}, dry_run=False)

        assert HotspotServer.query.filter_by(router_id=UUID(router_id)).count() == 0
        assert PPPoeServer.query.filter_by(router_id=UUID(router_id)).count() == 1


def test_router_page_has_no_manual_server_creation(auth_client, app, ids):
    router_id = _make_router(app, ids['org_id'])
    body = auth_client.get(
        f"/organization/{ids['org_id']}/routers/{router_id}",
        headers={'Accept': 'text/html'},
    ).get_data(as_text=True)

    assert 'hotspot-servers/create' not in body
    assert 'pppoe-servers/create' not in body
    assert 'Configure in Link a MikroTik' in body
