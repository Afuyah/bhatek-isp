"""
Router Web Routes
=================
Web interface routes for router management.
All routes are scoped to an organization via the URL prefix.

Route prefix: /organization/<org_id>/routers
"""

from flask import (
    Blueprint, render_template, redirect, url_for,
    flash, session, request, abort, jsonify,
)
from functools import wraps
from uuid import UUID
import secrets

from app.core.logging.logger import logger
from app.modules.router.service import RouterService
from app.modules.router.repository import (
    RouterRepository,
    HotspotServerRepository,
    PPPoeServerRepository,
)
from app.modules.organization.service import OrganizationService
from app.modules.auth.repository import UserRepository
from app.core.database.session import db
from app.models.nas import NAS


router_web_bp = Blueprint(
    'router_web', __name__,
    url_prefix='/organization/<org_id>/routers'
)

router_service = RouterService()
router_repo = RouterRepository()
hotspot_repo = HotspotServerRepository()
pppoe_repo = PPPoeServerRepository()
organization_service = OrganizationService()
user_repo = UserRepository()


# =============================================================================
# DECORATOR
# =============================================================================

def web_router_access_required(f):
    """Validate organization access and load user/org context."""
    @wraps(f)
    def decorated_function(org_id, *args, **kwargs):
        user_id = session.get('user_id')
        if not user_id:
            flash('Please login to continue', 'warning')
            session['next_url'] = request.url
            return redirect(url_for('web.login'))

        user = user_repo.get_by_id(user_id)
        if not user or not user.is_active:
            session.clear()
            flash('User account not found or inactive', 'danger')
            return redirect(url_for('web.login'))

        try:
            org_uuid = UUID(org_id)
        except (ValueError, AttributeError):
            logger.warning(f"Invalid org_id format in URL: {org_id}")
            abort(404)

        user_orgs = organization_service.get_organizations_by_user(user.id)
        if org_uuid not in [org.id for org in user_orgs]:
            logger.warning(f"User {user.id} attempted to access organization {org_id} without permission")
            flash('You do not have access to this organization', 'danger')
            return redirect(url_for('web.dashboard'))

        organization = organization_service.get_organization(org_uuid)
        if not organization:
            flash('Organization not found', 'danger')
            return redirect(url_for('web.dashboard'))

        kwargs['current_user'] = user
        kwargs['current_organization'] = organization
        return f(org_id, *args, **kwargs)
    return decorated_function


def _get_router_context(organization_id):
    return {
        'total': router_repo.count_by_organization(organization_id),
        'online': router_repo.count_by_organization(organization_id, status='online'),
        'offline': router_repo.count_by_organization(organization_id, status='offline'),
        'radius_pending': router_repo.count_radius_pending(organization_id),
        'radius_failed': router_repo.count_radius_failed(organization_id),
    }


# =============================================================================
# LIST ROUTERS
# =============================================================================

@router_web_bp.route('/')
@web_router_access_required
def index(org_id, current_user=None, current_organization=None):
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 20, type=int), 100)
    skip = (page - 1) * per_page

    status_filter = request.args.get('status')
    radius_config_status = request.args.get('radius_config_status')

    routers = router_service.get_routers_by_organization(
        organization_id=current_organization.id, skip=skip, limit=per_page,
        status=status_filter, radius_config_status=radius_config_status,
    )

    total = router_repo.count_by_organization(current_organization.id, status=status_filter, radius_config_status=radius_config_status)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0

    return render_template(
        'web/router/index.html',
        organization=current_organization, user=current_user,
        routers=routers,
        pagination={'total': total, 'page': page, 'per_page': per_page, 'pages': total_pages, 'has_next': page < total_pages, 'has_prev': page > 1},
        context=_get_router_context(current_organization.id),
        filters={'status': status_filter, 'radius_config_status': radius_config_status},
        new_secret=session.pop('new_radius_secret', None),
        radius_instructions=session.pop('radius_instructions', None),
    )


# =============================================================================
# CREATE ROUTER
# =============================================================================

@router_web_bp.route('/create', methods=['GET', 'POST'])
@web_router_access_required
def create(org_id, current_user=None, current_organization=None):
    if request.method == 'GET':
        return render_template('web/router/create.html', organization=current_organization, user=current_user, form_data=None)

    form_data = {
        'description': request.form.get('description', '').strip(),
        'name': request.form.get('name', '').strip(),
    }

    if not form_data['description'] or len(form_data['description']) < 3:
        flash('A short description is required (at least 3 characters).', 'danger')
        return render_template('web/router/create.html', organization=current_organization,
                               user=current_user, form_data=form_data)

    try:
        result = router_service.create_router(
            organization_id=current_organization.id,
            data=form_data,
        )
        router = result.get('router')
        flash(f'Router "{router.name}" created successfully! Copy the setup script below into your MikroTik terminal.', 'success')
        return redirect(url_for('router_web.show', org_id=org_id, router_id=router.id))
    except Exception as e:
        logger.error(f"Error creating router: {e}", exc_info=True)
        flash(f'Error creating router: {str(e)}', 'danger')
        return render_template('web/router/create.html', organization=current_organization, user=current_user, form_data=form_data)


# =============================================================================
# SHOW ROUTER DETAIL
# =============================================================================

@router_web_bp.route('/<router_id>')
@web_router_access_required
def show(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)

        hotspot_servers = hotspot_repo.get_by_router(router_uuid, current_organization.id)
        pppoe_servers = pppoe_repo.get_by_router(router_uuid, current_organization.id)
        connection_status = router_service.get_connection_status(router_uuid, current_organization.id)

        # Onboarding is delivered as a single-use link the router fetches and
        # imports; the script itself is never rendered in the UI.
        onboarding_command = None
        onboarding_expires = None
        if not router.wireguard_ip or router.status in ['pending_onboarding', 'pending_wireguard',
                                                        'unknown', 'offline', 'error']:
            try:
                link = router_service.onboarding_link(router)
                onboarding_command = link.get('command')
                onboarding_expires = link.get('expires_at')
            except Exception as e:
                logger.error(f"Could not build onboarding link for {router.id}: {e}")

        return render_template(
            'web/router/show.html',
            organization=current_organization, user=current_user,
            router=router,
            hotspot_servers=hotspot_servers, pppoe_servers=pppoe_servers,
            connection_status=connection_status,
            context=_get_router_context(current_organization.id),
            onboarding_command=onboarding_command,
            onboarding_expires=onboarding_expires,
            new_secret=session.pop('new_radius_secret', None),
            radius_instructions=session.pop('radius_instructions', None),
        )
    except ValueError:
        flash('Invalid router ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))
    except Exception as e:
        logger.error(f"Error fetching router {router_id}: {e}", exc_info=True)
        flash('Router not found', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))


# =============================================================================
# EDIT ROUTER
# =============================================================================

@router_web_bp.route('/<router_id>/edit', methods=['GET', 'POST'])
@web_router_access_required
def edit(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)
    except ValueError:
        flash('Invalid router ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))

    if request.method == 'GET':
        return render_template('web/router/edit.html', organization=current_organization,
                               user=current_user, router=router,
                               new_secret=session.pop('new_radius_secret', None))

    data = {}
    if request.form.get('name', '').strip():
        data['name'] = request.form.get('name', '').strip()
    if request.form.get('username', '').strip():
        data['username'] = request.form.get('username', '').strip()
    if request.form.get('password'):
        data['password'] = request.form.get('password')
    if request.form.get('api_port', type=int):
        data['api_port'] = request.form.get('api_port', type=int)
    data['location'] = request.form.get('location', '').strip() or None
    data['description'] = request.form.get('description', '').strip() or None
    data['is_active'] = request.form.get('is_active') == 'true'

    try:
        if data:
            updated = router_service.update_router(router_uuid, current_organization.id, data)
            flash(f'Router "{updated.name}" updated successfully!', 'success')
        else:
            flash('No changes submitted', 'info')
        return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))
    except Exception as e:
        logger.error(f"Error updating router {router_id}: {e}", exc_info=True)
        flash(f'Error updating router: {str(e)}', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))


# =============================================================================
# CONFIGURE ROUTER (hardening + ports + hotspot)
# =============================================================================

@router_web_bp.route('/<router_id>/configure', methods=['GET', 'POST'])
@web_router_access_required
def configure(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)
    except ValueError:
        flash('Invalid router ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))

    saved = dict((router.settings or {}).get('topology', {}))
    form = {**saved, 'provisioned_at': (router.settings or {}).get('provisioned_at')}
    result = None

    if request.method == 'POST':
        cfg = {
            'uplink': request.form.get('uplink') or 'ether1',
            'lan_ports': request.form.getlist('lan_ports'),
            'use_wlan': request.form.get('use_wlan') == 'on',
            'ssid': (request.form.get('ssid') or '').strip() or None,
        }
        preview = request.form.get('action') == 'preview'
        try:
            result = router_service.provision_config(
                router_uuid, current_organization.id, config=cfg, dry_run=preview)
            form = {**cfg, 'provisioned_at': form.get('provisioned_at')}
            if not preview:
                if result.get('success'):
                    flash('Configuration applied - the router is serving customers.', 'success')
                else:
                    flash(f"Applied with failures: {', '.join(result.get('failed', []))}", 'danger')
                return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))
        except Exception as e:
            logger.error(f"Configure router failed: {e}", exc_info=True)
            flash(f'Could not configure the router: {e}', 'danger')

    return render_template('web/router/configure.html', organization=current_organization,
                           user=current_user, router=router, form=form, result=result)


@router_web_bp.route('/<router_id>/check', methods=['POST'])
@web_router_access_required
def check_connection(org_id, router_id, current_user=None, current_organization=None):
    """One call that answers 'is this router online?' and refreshes its state."""
    try:
        result = router_service.check_connection(UUID(router_id), current_organization.id)
        if result.get('online'):
            label = ' '.join(x for x in [result.get('identity'), result.get('version')] if x)
            flash(f"Router online{(' - ' + label) if label else ''}", 'success')
        else:
            flash(f"Router unreachable: {result.get('error') or 'no response'}", 'warning')
    except Exception as e:
        logger.error(f"Router check failed: {e}", exc_info=True)
        flash(f'Check failed: {e}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


# =============================================================================
# ONBOARDING WIZARD  (Identity -> Provision -> Services -> Done)
# =============================================================================

def _portal_command_for(router):
    """One-liner that (re)installs the branded portal + certificate."""
    try:
        link = router_service.onboarding_link(router)
        url = (link.get('url') or '').rstrip('/')
        if not url:
            return None
        return (f'/tool fetch mode=https url="{url}/install.rsc" '
                f'dst-path=bhatek-portal.rsc; /import file-name=bhatek-portal.rsc')
    except Exception as exc:
        logger.warning(f"Could not build the portal command for {router.id}: {exc}")
        return None


def _wizard_config_from_form(form):
    """Translate the wizard form into the provisioner's config shape."""
    services = [s for s in form.getlist('services') if s in ('hotspot', 'pppoe')]
    ports = form.getlist('lan_ports')
    return {
        'uplink': (form.get('uplink') or 'ether1').strip(),
        'lan_ports': [p for p in ports if p.strip()],
        'use_wlan': bool(form.getlist('lan_ports') and
                         any(p.startswith('wlan') or p.startswith('wifi') for p in ports)),
        'ssid': (form.get('ssid') or '').strip() or None,
        'services': services or ['hotspot'],
        'anti_sharing': form.get('anti_sharing') == 'on',
        'subnet': (form.get('subnet') or '').strip(),
        'wlan_driver': (form.get('wlan_driver') or 'wifi').strip(),
    }


@router_web_bp.route('/<router_id>/wizard', methods=['GET', 'POST'])
@web_router_access_required
def wizard(org_id, router_id, current_user=None, current_organization=None):
    """Step-by-step onboarding: identity, provisioning link, services, done."""
    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)
    except ValueError:
        flash('Invalid router ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))

    saved = dict((router.settings or {}).get('topology', {}))
    config = {
        'uplink': saved.get('uplink', 'ether1'),
        'lan_ports': saved.get('lan_ports') or ['ether2', 'ether3', 'ether4', 'ether5'],
        'ssid': saved.get('ssid') or '',
        'services': saved.get('services') or ['hotspot'],
        'anti_sharing': saved.get('anti_sharing', False),
        'subnet': saved.get('subnet') or '',
        'use_wlan': saved.get('use_wlan', True),
    }

    onboarding_command = None
    onboarding_expires = None
    if not router.wireguard_ip or router.status not in ('online', 'pending_services'):
        try:
            link = router_service.onboarding_link(router)
            onboarding_command = link.get('command')
            onboarding_expires = link.get('expires_at')
        except Exception as exc:
            logger.error(f"Could not build onboarding link for {router.id}: {exc}")

    result = None
    if request.method == 'POST' and request.form.get('action') == 'identity':
        name = (request.form.get('name') or '').strip()
        description = (request.form.get('description') or '').strip()
        updates = {}
        if name and name != router.name:
            updates['name'] = name
        if description != (router.description or ''):
            updates['description'] = description
        if updates:
            try:
                router_service.update_router(router_uuid, current_organization.id, updates)
                flash('Router details saved.', 'success')
            except Exception as exc:
                logger.error(f"Identity update failed for {router.id}: {exc}", exc_info=True)
                flash(f'Could not save the router details: {exc}', 'danger')
        return redirect(url_for('router_web.wizard', org_id=org_id, router_id=router_id))

    if request.method == 'POST':
        config = _wizard_config_from_form(request.form)
        action = request.form.get('action', 'apply')
        try:
            result = router_service.provision_config(
                router_uuid, current_organization.id, config=config,
                dry_run=(action == 'preview'))
            if action == 'apply':
                if result.get('success'):
                    router.status = 'online'
                    db.session.commit()
                    flash('Configuration applied - the router is serving subscribers.', 'success')
                else:
                    flash(f"Applied with failures: {', '.join(result.get('failed', []))}", 'danger')
                return redirect(url_for('router_web.wizard', org_id=org_id, router_id=router_id))
        except Exception as exc:
            logger.error(f"Wizard apply failed for {router.id}: {exc}", exc_info=True)
            flash(f'Could not apply the configuration: {exc}', 'danger')

    return render_template(
        'web/router/wizard.html',
        organization=current_organization, user=current_user, router=router,
        config=config, result=result,
        onboarding_command=onboarding_command, onboarding_expires=onboarding_expires,
        portal_command=_portal_command_for(router),
        provisioned_at=(router.settings or {}).get('provisioned_at'),
        context=_get_router_context(current_organization.id),
    )


@router_web_bp.route('/<router_id>/interfaces.json')
@web_router_access_required
def router_interfaces(org_id, router_id, current_user=None, current_organization=None):
    """Live interface list for the wizard's port picker."""
    try:
        payload = router_service.list_interfaces(UUID(router_id), current_organization.id)
    except Exception as exc:
        logger.warning(f"Interface refresh failed for {router_id}: {exc}")
        payload = {'interfaces': [], 'error': str(exc)}
    return jsonify(payload)


# =============================================================================
# DELETE ROUTER
# =============================================================================

@router_web_bp.route('/<router_id>/delete', methods=['POST'])
@web_router_access_required
def delete(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        soft = request.form.get('soft', 'true') == 'true'
        router_service.delete_router(router_uuid, current_organization.id, soft_delete=soft)
        flash('Router deactivated successfully!' if soft else 'Router permanently deleted!', 'success')
    except ValueError: flash('Invalid router ID format', 'danger')
    except Exception as e:
        logger.error(f"Error deleting router {router_id}: {e}", exc_info=True)
        flash(f'Error deleting router: {str(e)}', 'danger')
    return redirect(url_for('router_web.index', org_id=org_id))


# =============================================================================
# CONNECTION TEST
# =============================================================================

@router_web_bp.route('/<router_id>/onboarding-link', methods=['POST'])
@web_router_access_required
def regenerate_onboarding(org_id, router_id, current_user=None, current_organization=None):
    """Issue a fresh onboarding link, invalidating the previous one."""
    try:
        router_service.regenerate_onboarding_link(router_id, current_organization.id)
        flash('New onboarding link generated. The previous link no longer works.', 'success')
    except Exception as e:
        logger.error(f"Regenerate onboarding link failed: {e}", exc_info=True)
        flash(f'Could not generate a new link: {e}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


@router_web_bp.route('/<router_id>/test', methods=['POST'])
@web_router_access_required
def test_connection(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        result = router_service.test_connection(router_uuid, current_organization.id)
        if result.get('success'):
            flash(f'Connection test successful! Router is online.', 'success')
        else:
            flash(f'Connection test failed: {result.get("error", "Unknown error")}', 'danger')
    except ValueError: flash('Invalid router ID format', 'danger')
    except Exception as e:
        logger.error(f"Error testing router {router_id}: {e}", exc_info=True)
        flash(f'Connection test failed: {str(e)}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


# =============================================================================
# DISCOVERY
# =============================================================================

@router_web_bp.route('/<router_id>/discover', methods=['POST'])
@web_router_access_required
def discover(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        result = router_service.discover_router(router_uuid, current_organization.id)
        if result.get('success'):
            flash(f'Discovery successful!', 'success')
        else:
            flash('Discovery failed. Router may be offline.', 'warning')
    except ValueError: flash('Invalid router ID format', 'danger')
    except Exception as e:
        logger.error(f"Error discovering router {router_id}: {e}", exc_info=True)
        flash(f'Discovery failed: {str(e)}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


# =============================================================================
# SYNC
# =============================================================================

@router_web_bp.route('/<router_id>/sync', methods=['POST'])
@web_router_access_required
def sync(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        result = router_service.sync_router(router_uuid, current_organization.id)
        flash(f'Sync successful! {result.get("hotspot_synced", 0)} hotspot(s) and {result.get("pppoe_synced", 0)} PPPoE server(s).', 'success')
    except ValueError: flash('Invalid router ID format', 'danger')
    except Exception as e:
        logger.error(f"Error syncing router {router_id}: {e}", exc_info=True)
        flash(f'Sync failed: {str(e)}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


# =============================================================================
# RADIUS — REGENERATE SECRET
# =============================================================================

@router_web_bp.route('/<router_id>/radius/regenerate', methods=['POST'])
@web_router_access_required
def regenerate_radius_secret(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)
        new_secret = secrets.token_urlsafe(32)
        router_service.update_router(router_uuid, current_organization.id, {
            'radius_secret': new_secret, 'radius_config_status': 'pending',
            'radius_configured_at': None, 'auto_config_attempts': 0, 'last_config_error': None,
        })
        if router.nas_entry_id:
            nas = NAS.query.filter_by(id=router.nas_entry_id, organization_id=current_organization.id).first()
            if nas: nas.secret = new_secret; db.session.commit()
        session['new_radius_secret'] = new_secret
        flash('New RADIUS secret generated successfully!', 'success')
        logger.warning(f"RADIUS secret regenerated for router {router_id} by user {current_user.id}")
    except ValueError: flash('Invalid router ID format', 'danger')
    except Exception as e:
        logger.error(f"Error regenerating RADIUS secret: {e}", exc_info=True)
        flash(f'Failed to regenerate RADIUS secret: {str(e)}', 'danger')
    return redirect(url_for('router_web.edit', org_id=org_id, router_id=router_id))


# =============================================================================
# RADIUS — RETRY CONFIGURATION
# =============================================================================

@router_web_bp.route('/<router_id>/radius/retry', methods=['POST'])
@web_router_access_required
def retry_radius_config(org_id, router_id, current_user=None, current_organization=None):
    try:
        router_uuid = UUID(router_id)
        result = router_service.retry_radius_configuration(router_uuid, current_organization.id)
        if result.get('success'): flash('RADIUS configuration successful!', 'success')
        else: flash(f'RADIUS configuration failed: {result.get("message")}.', 'warning')
    except ValueError: flash('Invalid router ID format', 'danger')
    except Exception as e:
        logger.error(f"Error retrying RADIUS config: {e}", exc_info=True)
        flash(f'Failed to configure RADIUS: {str(e)}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


# =============================================================================
# RADIUS — CHECK STATUS
# =============================================================================

# =============================================================================
# HOTSPOT SERVER — CREATE (on MikroTik via VPS + database)
# =============================================================================

@router_web_bp.route('/hotspot-servers/create', methods=['GET', 'POST'])
@web_router_access_required
def create_hotspot(org_id, current_user=None, current_organization=None):
    """GET/POST — Create hotspot server on router + database."""
    router_id = request.args.get('router_id')
    if not router_id:
        flash('Router ID is required', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))

    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)

        if request.method == 'GET':
            return render_template('web/router/hotspot_create.html',
                                   organization=current_organization, user=current_user, router=router)

        # Build data from form
        data = {
            'name': request.form.get('name', '').strip(),
            'interface': request.form.get('interface', 'bridge'),
            'address_pool': request.form.get('address_pool', 'dhcp_pool1'),
        }

        if not data['name']:
            flash('Hotspot server name is required', 'danger')
            return render_template('web/router/hotspot_create.html',
                                   organization=current_organization, user=current_user, router=router)

        # Create on MikroTik via VPS + save to database
        result = router_service.create_hotspot_server(
            router_id=router_uuid,
            organization_id=current_organization.id,
            data=data,
        )
        flash('Hotspot server created on router!', 'success')

    except ValueError:
        flash('Invalid router ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))
    except Exception as e:
        logger.error(f"Error creating hotspot server: {e}", exc_info=True)
        flash(f'Error: {str(e)}', 'danger')

    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


@router_web_bp.route('/hotspot-servers/<hotspot_id>/edit', methods=['GET', 'POST'])
@web_router_access_required
def edit_hotspot(org_id, hotspot_id, current_user=None, current_organization=None):
    try:
        hotspot_uuid = UUID(hotspot_id)
        hotspot = hotspot_repo.get_by_id(hotspot_uuid, current_organization.id)
        if not hotspot:
            flash('Hotspot server not found', 'danger')
            return redirect(url_for('router_web.index', org_id=org_id))
        router = router_service.get_router(hotspot.router_id, current_organization.id)
        if request.method == 'GET':
            return render_template('web/router/hotspot_edit.html',
                                   organization=current_organization, user=current_user,
                                   router=router, hotspot=hotspot)
        update_data = {
            'name': request.form.get('name', '').strip(),
            'hotspot_id': request.form.get('hotspot_id', '').strip(),
            'interface': request.form.get('interface', '').strip() or None,
            'address_pool': request.form.get('address_pool', '').strip() or None,
            'dns_name': request.form.get('dns_name', '').strip() or None,
            'idle_timeout': request.form.get('idle_timeout', 300, type=int),
            'session_timeout': request.form.get('session_timeout', 86400, type=int),
            'keepalive_timeout': request.form.get('keepalive_timeout', 120, type=int),
            'is_active': request.form.get('is_active') == 'true',
        }
        hotspot_repo.update(hotspot_uuid, current_organization.id, update_data)
        flash('Hotspot server updated!', 'success')
    except ValueError:
        flash('Invalid ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))
    except Exception as e:
        logger.error(f"Error editing hotspot: {e}", exc_info=True)
        flash(f'Error: {str(e)}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=hotspot.router_id))


# =============================================================================
# PPPoE SERVER — CREATE (on MikroTik via VPS + database)
# =============================================================================

@router_web_bp.route('/pppoe-servers/create', methods=['GET', 'POST'])
@web_router_access_required
def create_pppoe(org_id, current_user=None, current_organization=None):
    """GET/POST — Create PPPoE server on router + database."""
    router_id = request.args.get('router_id')
    if not router_id:
        flash('Router ID is required', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))

    try:
        router_uuid = UUID(router_id)
        router = router_service.get_router(router_uuid, current_organization.id)

        if request.method == 'GET':
            return render_template('web/router/pppoe_create.html',
                                   organization=current_organization, user=current_user, router=router)

        # Build data from form
        data = {
            'name': request.form.get('name', '').strip(),
            'interface': request.form.get('interface', 'ether1'),
            'service_name': request.form.get('service_name', 'pppoe-service'),
            'mtu': request.form.get('mtu', 1492, type=int),
            'max_sessions': request.form.get('max_sessions', 100, type=int),
        }

        if not data['name']:
            flash('PPPoE server name is required', 'danger')
            return render_template('web/router/pppoe_create.html',
                                   organization=current_organization, user=current_user, router=router)

        # Create on MikroTik via VPS + save to database
        result = router_service.create_pppoe_server(
            router_id=router_uuid,
            organization_id=current_organization.id,
            data=data,
        )
        flash('PPPoE server created on router!', 'success')

    except ValueError:
        flash('Invalid router ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))
    except Exception as e:
        logger.error(f"Error creating PPPoE server: {e}", exc_info=True)
        flash(f'Error: {str(e)}', 'danger')

    return redirect(url_for('router_web.show', org_id=org_id, router_id=router_id))


@router_web_bp.route('/pppoe-servers/<pppoe_id>/edit', methods=['GET', 'POST'])
@web_router_access_required
def edit_pppoe(org_id, pppoe_id, current_user=None, current_organization=None):
    try:
        pppoe_uuid = UUID(pppoe_id)
        pppoe = pppoe_repo.get_by_id(pppoe_uuid, current_organization.id)
        if not pppoe:
            flash('PPPoE server not found', 'danger')
            return redirect(url_for('router_web.index', org_id=org_id))
        router = router_service.get_router(pppoe.router_id, current_organization.id)
        if request.method == 'GET':
            return render_template('web/router/pppoe_edit.html',
                                   organization=current_organization, user=current_user,
                                   router=router, pppoe=pppoe)
        update_data = {
            'name': request.form.get('name', '').strip(),
            'interface': request.form.get('interface', '').strip(),
            'service_name': request.form.get('service_name', '').strip(),
            'mtu': request.form.get('mtu', 1492, type=int),
            'max_sessions': request.form.get('max_sessions', 100, type=int),
            'is_active': request.form.get('is_active') == 'true',
        }
        pppoe_repo.update(pppoe_uuid, current_organization.id, update_data)
        flash('PPPoE server updated!', 'success')
    except ValueError:
        flash('Invalid ID format', 'danger')
        return redirect(url_for('router_web.index', org_id=org_id))
    except Exception as e:
        logger.error(f"Error editing PPPoE: {e}", exc_info=True)
        flash(f'Error: {str(e)}', 'danger')
    return redirect(url_for('router_web.show', org_id=org_id, router_id=pppoe.router_id))


# =============================================================================
# ROUTER HEALTH
# =============================================================================

@router_web_bp.route('/health/stream')
@web_router_access_required
def health_stream(org_id, current_user=None, current_organization=None):
    """Push router health counters over SSE.

    Replaces the 60-second page poll, which called the JWT-protected
    ``/api/v1/routers/stats`` from a browser session and therefore could only
    ever receive a 401.
    """
    from sqlalchemy import func

    from app.core.realtime import poll_stream, sse_response
    from app.models.router import Router

    org_uuid = current_organization.id

    def counts():
        rows = (
            db.session.query(Router.status, func.count(Router.id))
            .filter(Router.organization_id == org_uuid)
            .group_by(Router.status)
            .all()
        )
        data = {'total': 0, 'online': 0, 'offline': 0, 'error': 0, 'unknown': 0}
        for status, count in rows:
            key = (status or 'unknown').lower()
            data[key] = data.get(key, 0) + count
            data['total'] += count
        return data

    return sse_response(poll_stream(counts, interval=15, timeout=300))


@router_web_bp.route('/health')
@web_router_access_required
def health(org_id, current_user=None, current_organization=None):
    """Router health overview page."""
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 50, type=int), 100)
    skip = (page - 1) * per_page

    routers = router_service.get_routers_by_organization(
        organization_id=current_organization.id,
        skip=skip,
        limit=per_page,
    )

    total = router_repo.count_by_organization(current_organization.id)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0

    return render_template(
        'web/router/health.html',
        organization=current_organization,
        user=current_user,
        routers=routers,
        pagination={
            'total': total,
            'page': page,
            'per_page': per_page,
            'pages': total_pages,
            'has_next': page < total_pages,
            'has_prev': page > 1,
        },
        context=_get_router_context(current_organization.id),
    )
