"""
Router Service Module
=====================
Business logic for router management with WireGuard VPN and RADIUS integration.
All MikroTik API calls proxied through VPS via SSH.

Flow:
    1. Admin pastes setup script → WireGuard + RADIUS + Walled Garden configured
    2. Test Connection → verifies API reachable
    3. Check RADIUS → verifies auth working AND updates database status
    4. Retry RADIUS → only if check fails, re-runs config
"""

from datetime import timedelta
import os

from typing import Dict, Any, List, Optional
from uuid import UUID

import json as _json
import os as _os
import tempfile as _tempfile
import base64 as _b64
import secrets
import re

from flask import current_app

from app.core.database.identifiers import as_uuid

from app.modules.router.repository import (
    RouterRepository, HotspotServerRepository, PPPoeServerRepository,
)
from app.models.router import Router
from app.models.nas import NAS
from app.models.organization import Organization
from app.core.security.encryption import EncryptionService
from app.core.logging.logger import logger
from app.core.exceptions.handlers import NotFoundError, BusinessError, ValidationError
from app.integrations.mikrotik.client import MikroTikClient
from app.integrations.wireguard.manager import WireGuardManager
from app.core.database.session import db
from app.core.time import utcnow


class RouterService:
    """Router management with WireGuard VPN and RADIUS integration."""

    DEFAULT_RADIUS_SERVER = '10.0.0.1'
    VPS_ENDPOINT = '163.245.217.16:51820'

    def __init__(self):
        self.repository = RouterRepository()
        self.hotspot_repo = HotspotServerRepository()
        self.pppoe_repo = PPPoeServerRepository()
        self.encryption = EncryptionService()
        self.mikrotik_client = MikroTikClient()
        self.wireguard = WireGuardManager()

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _generate_radius_secret(self) -> str:
        return secrets.token_urlsafe(32)

    def _get_radius_server(self) -> str:
        server = _os.environ.get('RADIUS_SERVER_IP', '')
        if not server:
            try: server = current_app.config.get('RADIUS_SERVER_IP', '')
            except RuntimeError: pass
        return server or self.DEFAULT_RADIUS_SERVER

    def _get_vps_public_key(self) -> str:
        key = _os.environ.get('VPS_WIREGUARD_PUBLIC_KEY', '')
        if not key:
            try: key = current_app.config.get('VPS_WIREGUARD_PUBLIC_KEY', '')
            except RuntimeError: pass
        return key or '274kTJCdNISjJEBMLP9SuqaMyQ8GkDSqjXLttDgNsz4='

    def _parse_uptime(self, uptime_str: str) -> int:
        if not uptime_str: return 0
        seconds = 0
        for pat, mul in [('w', 604800), ('d', 86400), ('h', 3600), ('m', 60), ('s', 1)]:
            m = re.search(rf'(\d+){pat}', uptime_str)
            if m: seconds += int(m.group(1)) * mul
        return seconds

    def _get_effective_ip(self, router: Router) -> str:
        """Get the effective IP for this router (WireGuard IP takes priority)."""
        return router.wireguard_ip or str(router.ip_address)

    def _allocate_wireguard_ip(self, organization_id: UUID) -> tuple:
        import hashlib
        from app.models.router import Router
        all_routers = Router.query.with_entities(Router.wireguard_ip).filter(Router.wireguard_ip != None).all()
        all_used_ips = {r.wireguard_ip for r in all_routers if r.wireguard_ip}
        org_existing = self.repository.get_by_organization(organization_id, limit=10000)
        org_used = {r.wireguard_ip for r in org_existing if r.wireguard_ip}
        org_index = None
        for ip in org_used:
            parts = ip.split('.')
            if len(parts) == 4 and parts[0] == '10' and parts[1] == '0':
                org_index = int(parts[2]); break
        if org_index is None:
            org_hash = hashlib.md5(str(organization_id).encode()).hexdigest()
            org_index = int(org_hash[:4], 16) % 200 + 1
        for attempt in range(10):
            current_index = ((org_index - 1 + attempt) % 254) + 1
            for host in range(10, 254):
                candidate = f"10.0.{current_index}.{host}"
                if candidate not in all_used_ips:
                    return candidate, f"10.0.{current_index}.0/24", current_index
        raise BusinessError("No available WireGuard IPs")

    # =========================================================================
    # SSH HELPERS
    # =========================================================================

    def _get_ssh_credentials(self) -> tuple:
        key = _os.environ.get('VPS_SSH_PRIVATE_KEY', '')
        host = _os.environ.get('VPS_HOST', '')
        user = _os.environ.get('VPS_SSH_USER', '')
        if not key:
            try:
                key = current_app.config.get('VPS_SSH_PRIVATE_KEY', '')
                host = current_app.config.get('VPS_HOST', '163.245.217.16')
                user = current_app.config.get('VPS_SSH_USER', 'root')
            except RuntimeError: pass
        if not host: host = '163.245.217.16'
        if not user: user = 'root'
        return key, host, user

    def _ssh_execute(self, script: str, timeout: int = 25) -> tuple:
        key, host, user = self._get_ssh_credentials()
        if not key: raise BusinessError("VPS SSH key not configured")
        if '\\n' in key: key = key.replace('\\n', '\n')
        key_path = None
        client = None
        try:
            import paramiko
            with _tempfile.NamedTemporaryFile(mode='w', suffix='.key', delete=False) as f:
                f.write(key); key_path = f.name
            _os.chmod(key_path, 0o600)
            pkey = paramiko.Ed25519Key.from_private_key_file(key_path)
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(hostname=host, username=user, pkey=pkey, timeout=timeout)
            stdin, stdout, stderr = client.exec_command(script)
            out = stdout.read().decode('utf-8', errors='ignore').strip()
            err = stderr.read().decode('utf-8', errors='ignore').strip()
            exit_code = stdout.channel.recv_exit_status()
            return exit_code == 0, out, err
        except Exception as e:
            logger.error(f"SSH failed: {e}"); return False, '', str(e)
        finally:
            # Close the transport on every path: one leaked SSH connection per
            # router call would exhaust file descriptors on the worker.
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            if key_path and _os.path.exists(key_path): _os.unlink(key_path)

    # =========================================================================
    # VPS PROXY
    # =========================================================================

    def _execute_via_vps(self, router: Router, command: str, **kwargs) -> List[Dict[str, Any]]:
        """Execute a MikroTik API command via VPS SSH tunnel. Base64-encoded."""
        password = self.encryption.decrypt(router.password_encrypted)
        host = self._get_effective_ip(router)
        port = router.api_port or 8728
        username = router.username
        kwargs_b64 = _b64.b64encode(_json.dumps(kwargs).encode()).decode()
        password_b64 = _b64.b64encode(password.encode()).decode()
        username_b64 = _b64.b64encode(username.encode()).decode()
        command_b64 = _b64.b64encode(command.encode()).decode()
        host_b64 = _b64.b64encode(host.encode()).decode()

        script = '\n'.join([
            "import socket,struct,hashlib,binascii,json,base64,sys",
            f"host=base64.b64decode('{host_b64}').decode()",
            f"port={port}",
            f"username=base64.b64decode('{username_b64}').decode()",
            f"password=base64.b64decode('{password_b64}')",
            f"command=base64.b64decode('{command_b64}').decode()",
            f"kwargs=json.loads(base64.b64decode('{kwargs_b64}').decode())",
            "",
            "# Variable-length word encoding",
            "def el(l):",
            " if l<0x80:return bytes([l])",
            " if l<0x4000:l|=0x8000;return bytes([(l>>8)&0xFF,l&0xFF])",
            " if l<0x200000:l|=0xC00000;return bytes([(l>>16)&0xFF,(l>>8)&0xFF,l&0xFF])",
            " if l<0x10000000:l|=0xE0000000;return bytes([(l>>24)&0xFF,(l>>16)&0xFF,(l>>8)&0xFF,l&0xFF])",
            " return bytes([0xF0,(l>>24)&0xFF,(l>>16)&0xFF,(l>>8)&0xFF,l&0xFF])",
            "def ew(w):",
            " wb=w.encode()",
            " return el(len(wb))+wb",
            "",
            "# Read variable-length integer from socket",
            "def rl(s):",
            " b=s.recv(1)",
            " if not b:return -1",
            " b=b[0]",
            " if b&0x80==0:return b",
            " if b&0xC0==0x80:",
            "  r=s.recv(1)",
            "  if r:return((b&0x3F)<<8)|r[0]",
            "  return -1",
            " if b&0xE0==0xC0:",
            "  r=s.recv(2)",
            "  if len(r)==2:return((b&0x1F)<<16)|(r[0]<<8)|r[1]",
            "  return -1",
            " if b&0xF0==0xE0:",
            "  r=s.recv(3)",
            "  if len(r)==3:return((b&0x0F)<<24)|(r[0]<<16)|(r[1]<<8)|r[2]",
            "  return -1",
            " if b&0xF8==0xF0:",
            "  r=s.recv(4)",
            "  if len(r)==4:return((b&0x07)<<32)|(r[0]<<24)|(r[1]<<16)|(r[2]<<8)|r[3]",
            "  return -1",
            " return -1",
            "",
            "# Read exact bytes from socket",
            "def re(s,n):",
            " d=b''",
            " while len(d)<n:",
            "  c=s.recv(n-len(d))",
            "  if not c:return d",
            "  d+=c",
            " return d",
            "",
            "# Connect to MikroTik",
            "sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)",
            "sock.settimeout(20)",
            "sock.connect((host,port))",
            "",
            "# Send a sentence",
            "def ss(*w):",
            " for x in w:",
            "  if x:sock.sendall(ew(x))",
            " sock.sendall(el(0))",
            "",
            "# Read a sentence (until !done/!trap/!fatal)",
            "def rs():",
            " replies=[]",
            " cur={}",
            " done=False",
            " while not done:",
            "  l=rl(sock)",
            "  if l<0:break",
            "  if l==0:",
            "   if cur:replies.append(cur);cur={}",
            "   continue",
            "  word=re(sock,l).decode('utf-8',errors='ignore')",
            "  if word=='!done':done=True",
            "  elif word=='!trap':cur['_trap']=True",
            "  elif word=='!fatal':cur['_fatal']=True;done=True",
            "  elif word=='!re':",
            "   if cur:replies.append(cur);cur={}",
            "  elif word.startswith('='):",
            "   inner=word[1:];parts=inner.split('=',1)",
            "   if len(parts)==2:cur[parts[0]]=parts[1]",
            "   else:cur[parts[0]]=''",
            " if cur:replies.append(cur)",
            " return replies",
            "",
            "# AUTHENTICATION — Modern login with legacy fallback",
            "ss('/login','=name='+username,'=password='+password.decode())",
            "replies=rs()",
            "has_trap=any(r.get('_trap')for r in replies)",
            "if has_trap:",
            " ss('/login')",
            " replies=rs()",
            " challenge=None",
            " for r in replies:",
            "  ret=r.get('ret','')",
            "  if len(ret)==32:challenge=ret;break",
            " if challenge:",
            "  cb=binascii.unhexlify(challenge)",
            "  md=hashlib.md5()",
            "  md.update(b'\\x00')",
            "  md.update(password)",
            "  md.update(cb)",
            "  ss('/login','=name='+username,'=response='+md.hexdigest().upper())",
            "  replies=rs()",
            "",
            "# Check for login errors",
            "for r in replies:",
            " if r.get('_trap'):",
            "  print(json.dumps([{'error':r.get('message','Login failed')}]))",
            "  sock.close()",
            "  sys.exit(0)",
            "",
            "# EXECUTE COMMAND",
            "words=[command]",
            "for k,v in kwargs.items():",
            " if v is not None:words.append('='+k.replace('_','-')+'='+str(v))",
            "ss(*words)",
            "replies=rs()",
            "",
            "# Check for command errors",
            "for r in replies:",
            " if r.get('_trap'):",
            "  print(json.dumps([{'error':r.get('message','Command failed')}]))",
            "  sock.close()",
            "  sys.exit(0)",
            "",
            "# Return clean results",
            "clean=[{k:v for k,v in r.items()if not k.startswith('_')}for r in replies]",
            "print(json.dumps(clean))",
            "sock.close()",
        ])

        success, stdout, stderr = self._ssh_execute(f"python3 << 'PYEOF'\n{script}\nPYEOF")
        if success and stdout:
            try:
                result = _json.loads(stdout)
                if result and len(result) == 1 and 'error' in result[0]:
                    raise BusinessError(result[0]['error'])
                return result
            except _json.JSONDecodeError:
                logger.error(f"VPS parse error: {stdout[:300]}")
                raise BusinessError("VPS returned invalid response")
        logger.error(f"VPS SSH failed (stderr: {stderr[:300]})")
        raise BusinessError(f"Failed via VPS: {stderr[:200]}")

    def _execute_client_method_via_vps(self, router: Router, method_name: str, **kwargs) -> Any:
        if method_name == 'get_router_info':
            r = self._execute_via_vps(router, '/system/resource/print')
            i = self._execute_via_vps(router, '/system/identity/print')
            r0, i0 = r[0] if r else {}, i[0] if i else {}
            return {'hostname': i0.get('name'), 'version': r0.get('version'), 'uptime': r0.get('uptime'),
                    'cpu_load': r0.get('cpu-load'), 'free_memory': r0.get('free-memory'),
                    'total_memory': r0.get('total-memory'), 'board_name': r0.get('board-name'),
                    'architecture_name': r0.get('architecture-name')}
        elif method_name == 'get_hotspot_servers': return self._execute_via_vps(router, '/ip/hotspot/print')
        elif method_name == 'get_pppoe_servers': return self._execute_via_vps(router, '/interface/pppoe-server/server/print')
        elif method_name == 'configure_radius':
            rs = kwargs.get('radius_server', self._get_radius_server())
            secret = kwargs.get('radius_secret', router.radius_secret)
            try:
                existing = self._execute_via_vps(router, '/radius/print')
                already_ok = any(
                    e.get('address') == rs and 'hotspot' in str(e.get('service',''))
                    for e in existing
                )
                if already_ok:
                    logger.info(f"RADIUS already configured on {router.name} — skipping")
                    self.repository.update_radius_config_status(router.id, router.organization_id, 'configured')
                    return {'success': True, 'message': 'RADIUS already configured', 'radius_server': rs, 'skipped': True}
            except Exception:
                pass
            try: self._execute_via_vps(router, '/ip/service/enable', numbers='api')
            except: pass
            try: self._execute_via_vps(router, '/ip/service/set', numbers='api', address='0.0.0.0/0')
            except: pass
            existing = self._execute_via_vps(router, '/radius/print'); found = False
            for item in existing:
                if item.get('address') == rs:
                    self._execute_via_vps(router, '/radius/set', numbers=item.get('.id'),
                        secret=secret, service='hotspot,ppp', authentication_port='1812',
                        accounting_port='1813', timeout='3s')
                    found = True; break
            if not found:
                self._execute_via_vps(router, '/radius/add', address=rs, secret=secret,
                    service='hotspot,ppp', authentication_port='1812',
                    accounting_port='1813', timeout='3s')
            for pid_data in (self._execute_via_vps(router, '/ip/hotspot/user/profile/print') or []):
                pid = pid_data.get('.id')
                if pid:
                    try: self._execute_via_vps(router, '/ip/hotspot/user/profile/set', numbers=pid, **{'use-radius': 'yes'})
                    except: pass
            try: self._execute_via_vps(router, '/ppp/aaa/set', **{'use-radius': 'yes'})
            except: pass
            try: self._execute_via_vps(router, '/radius/incoming/set', accept='yes')
            except: pass
            self.repository.update_radius_config_status(router.id, router.organization_id, 'configured')
            return {'success': True, 'message': 'RADIUS configured', 'radius_server': rs}
        elif method_name == 'configure_walled_garden':
            domain = kwargs.get('platform_domain', 'isp.bhatek.space')
            results = {'success': True, 'dns_added': False, 'domains_added': 0, 'errors': []}
            try:
                ex = self._execute_via_vps(router, '/ip/hotspot/walled-garden/ip/print')
                if not any(e.get('dst-port') == '53' and e.get('protocol') == 'udp' for e in ex):
                    self._execute_via_vps(router, '/ip/hotspot/walled-garden/ip/add',
                        dst_port='53', protocol='udp', action='accept', comment='DNS')
                results['dns_added'] = True
            except Exception as e: results['errors'].append(str(e))
            for d in [{'host': domain, 'comment': 'ISP Portal'}, {'host': '*.safaricom.co.ke', 'comment': 'M-Pesa'},
                       {'host': '*.googleapis.com', 'comment': 'Fonts'}, {'host': '*.gstatic.com', 'comment': 'CDN'}]:
                try:
                    ex = self._execute_via_vps(router, '/ip/hotspot/walled-garden/ip/print')
                    if not any(e.get('dst-host') == d['host'] for e in ex):
                        self._execute_via_vps(router, '/ip/hotspot/walled-garden/ip/add',
                            **{'dst-host': d['host']}, action='accept', comment=d['comment'])
                        results['domains_added'] += 1
                except Exception as e: results['errors'].append(str(e))
            return results
        raise ValueError(f"Unknown method: {method_name}")

    # =========================================================================
    # NAS ENTRY — Always uses the effective WireGuard IP
    # =========================================================================

    def _create_nas_entry(self, router: Router, radius_secret: str) -> NAS:
        """Create a NAS entry for FreeRADIUS using the router's effective IP."""
        try:
            nas_ip = self._get_effective_ip(router)
            nas = NAS(
                organization_id=router.organization_id,
                nasname=nas_ip,
                shortname=router.name,
                type='mikrotik',
                secret=radius_secret,
                description=f"Auto-created for {router.name}",
                router_id=router.id,
                is_active=True,
            )
            db.session.add(nas)
            db.session.flush()
            router.nas_entry_id = nas.id
            logger.info(f"NAS entry created: {nas_ip} for router {router.name}")
            return nas
        except Exception as e:
            db.session.rollback()
            raise BusinessError(f"NAS entry failed: {e}")

    def _sync_nas_ip(self, router: Router) -> None:
        """Update NAS entry nasname when router's effective IP changes."""
        if not router.nas_entry_id:
            return
        nas = NAS.query.filter_by(id=router.nas_entry_id).first()
        if nas:
            effective_ip = self._get_effective_ip(router)
            if nas.nasname != effective_ip:
                nas.nasname = effective_ip
                db.session.commit()
                logger.info(f"NAS {nas.id} nasname synced to {effective_ip}")

    # =========================================================================
    # SETUP SCRIPT
    # =========================================================================

    def _generate_mikrotik_setup_script(self, wireguard_ip: str, mikrotik_private_key: str,
                                        radius_secret: str, router_name: str = "Router",
                                        organization_name: str = "ISP",
                                        api_username: str = None,
                                        api_password: str = None) -> str:
        """Build the onboarding script for a MikroTik.

        The platform address and portal host come from configuration, so the
        script never carries a stale IP.
        """
        endpoint = (os.environ.get('WIREGUARD_ENDPOINT') or '').strip()
        if endpoint:
            host, _, port = endpoint.partition(':')
        else:
            host, port = (os.environ.get('VPS_HOST') or '10.0.0.1'), '51820'
        port = port or '51820'
        pk = self._get_vps_public_key()
        try:
            portal = current_app.config.get('BASE_DOMAIN') or 'bhatek-isp.fly.dev'
        except Exception:
            portal = 'bhatek-isp.fly.dev'

        lines = [
            f"# {organization_name} - {router_name}",
            f"# WireGuard address: {wireguard_ip}    Portal: {portal}",
            "",
            "# 1. WireGuard tunnel to the platform",
            f'/interface wireguard add listen-port=51820 private-key="{mikrotik_private_key}" name=wg-to-vps',
            f'/interface wireguard peers add allowed-address=10.0.0.1/32 endpoint-address={host} '
            f'endpoint-port={port} interface=wg-to-vps persistent-keepalive=25 public-key="{pk}"',
            f"/ip address add address={wireguard_ip}/16 interface=wg-to-vps network=10.0.0.0",
            "/ip route add dst-address=10.0.0.1/32 gateway=wg-to-vps",
            "",
            "# 2. Firewall: trust the platform tunnel",
            '/ip firewall filter add chain=input src-address=10.0.0.0/16 action=accept '
            'comment="ISP Platform" place-before=0',
            "/interface list member add interface=wg-to-vps list=LAN",
            "",
            "# 3. Management services - reachable only over the tunnel",
            "/ip service enable api",
            "/ip service set api address=10.0.0.0/16",
            "/ip service enable winbox",
            "/ip service set winbox address=10.0.0.0/16",
            "/ip service enable ssh",
            "/ip service set ssh address=10.0.0.0/16",
        ]
        if api_username and api_password:
            lines += [
                "",
                "# 4. Dedicated API user for the platform",
                f'/user add name="{api_username}" password="{api_password}" group=full '
                f'comment="ISP Platform"',
            ]
        lines += [
            "",
            "# 5. RADIUS (AAA) served by the platform",
            "/radius remove [find]",
            f'/radius add address=10.0.0.1 secret="{radius_secret}" service=hotspot,ppp '
            f'authentication-port=1812 accounting-port=1813 timeout=3s',
            "/ppp aaa set use-radius=yes",
            "/ppp aaa set accounting=yes",
            "/radius incoming set accept=yes",
            "/ip hotspot profile set [find] use-radius=yes",
            "/ip hotspot profile set [find] radius-accounting=yes",
            "",
            "# 6. Verify the tunnel",
            "/ping 10.0.0.1 count=3",
        ]
        return "\n".join(lines)

    # =========================================================================
    # CREATE ROUTER
    # =========================================================================

    #: How long an onboarding link stays valid.
    ONBOARDING_TTL_HOURS = 24
    #: Re-fetch window, so a failed import can be retried.
    ONBOARDING_GRACE_MINUTES = 15

    def _onboarding_base_url(self) -> str:
        base = (current_app.config.get('BASE_URL')
                or current_app.config.get('BASE_DOMAIN')
                or 'bhatek-isp.fly.dev')
        base = str(base).rstrip('/')
        return base if base.startswith('http') else f'https://{base}'

    def _issue_onboarding_token(self, router) -> Dict[str, Any]:
        """Create a fresh single-use token for this router."""
        token = secrets.token_urlsafe(32)
        expires = utcnow() + timedelta(hours=self.ONBOARDING_TTL_HOURS)
        router.onboarding_token = token
        router.onboarding_token_expires_at = expires
        router.onboarding_used_at = None
        db.session.commit()
        return {'token': token, 'expires_at': expires}

    def _provision_serializer(self):
        from itsdangerous import URLSafeTimedSerializer

        return URLSafeTimedSerializer(current_app.config['SECRET_KEY'],
                                      salt='router-provision')

    def onboarding_link(self, router) -> Dict[str, Any]:
        """Return the one-line command that provisions this router.

        The URL is signed and time-limited; it carries the router id and the
        revocable token, so regenerating it invalidates the previous link.
        """
        if not router.onboarding_token:
            self._issue_onboarding_token(router)
        payload = self._provision_serializer().dumps(
            {'r': str(router.id), 'n': router.onboarding_token}
        )
        url = f"{self._onboarding_base_url()}/provision/{payload}"
        command = (f'/tool fetch mode=https url="{url}" dst-path=bhatek.rsc;'
                   f':delay 2s;/import bhatek.rsc')
        return {
            'url': url,
            'command': command,
            'expires_at': (router.onboarding_token_expires_at.isoformat()
                           if router.onboarding_token_expires_at else None),
            'note': 'Single-use and time-limited. Run it once in the MikroTik '
                    'terminal; regenerate if it expires or the import fails.',
        }

    def redeem_provision_payload(self, payload: str, consume: bool = True):
        """Validate a signed provisioning payload and return (router, error).

        ``consume=False`` is used by the portal/certificate fetches: they belong
        to the same signed link but must stay reachable after the router has
        already redeemed it, so the used-at check is skipped.
        """
        from itsdangerous import BadSignature, SignatureExpired

        from app.core.time import utcnow

        if not payload or len(payload) < 16:
            return None, 'not_found'
        try:
            data = self._provision_serializer().loads(
                payload, max_age=current_app.config.get('PROVISION_LINK_TTL_SECONDS', 86400)
            )
        except SignatureExpired:
            return None, 'expired'
        except BadSignature:
            return None, 'not_found'
        except Exception as exc:
            logger.warning("Unreadable provisioning payload: %s", exc)
            return None, 'not_found'

        router = Router.query.filter_by(id=as_uuid(data.get('r'))).first()
        if router is None or not router.onboarding_token:
            return None, 'not_found'
        if data.get('n') != router.onboarding_token:
            return None, 'used'
        if router.onboarding_token_expires_at and router.onboarding_token_expires_at < utcnow():
            return None, 'expired'
        if consume:
            if (router.onboarding_used_at
                    and utcnow() - router.onboarding_used_at
                    > timedelta(minutes=self.ONBOARDING_GRACE_MINUTES)):
                return None, 'used'
            if router.onboarding_used_at is None:
                router.onboarding_used_at = utcnow()
                db.session.commit()
        return router, None

    def hotspot_bundle(self, router):
        """Render the branded hotspot files for this router's organization."""
        from app.integrations.mikrotik.hotspot_bundle import portal_files

        org = Organization.query.get(router.organization_id)
        return portal_files(org, router)

    def hotspot_certificate(self, router):
        """Self-signed certificate/key for the hotspot login page."""
        from app.integrations.mikrotik.hotspot_bundle import generate_certificate

        topo = (router.settings or {}).get('topology', {}) if isinstance(router.settings, dict) else {}
        common_name = topo.get('dns_name') or f'hotspot-{router.wireguard_ip or router.id}'
        return generate_certificate(str(common_name))

    def portal_install_script(self, router, payload: str) -> str:
        """A RouterOS script that copies the portal files and certificate down.

        Served as ``/provision/<payload>/install.rsc`` and run by the operator
        (or chained from the onboarding script) with one fetch + import.
        """
        from app.integrations.mikrotik.hotspot_bundle import BUNDLE_FILES

        base = self._onboarding_base_url()
        topo = (router.settings or {}).get('topology', {}) if isinstance(router.settings, dict) else {}
        cn = str(topo.get('dns_name') or f'hotspot-{router.wireguard_ip or router.id}')
        lines = [
            f'# {router.name} - hotspot portal',
            f'# files: {len(BUNDLE_FILES)} html + certificate',
            '',
            '# 1. Portal files',
        ]
        for name in BUNDLE_FILES:
            lines.append(
                f'/tool fetch mode=https url="{base}/provision/{payload}/hotspot/{name}" '
                f'dst-path=hotspot/{name}'
            )
        lines += [
            '',
            '# 2. Certificate for the login page',
            f'/tool fetch mode=https url="{base}/provision/{payload}/cert/cert.pem" dst-path=bhatek-cert.pem',
            f'/tool fetch mode=https url="{base}/provision/{payload}/cert/key.pem" dst-path=bhatek-key.pem',
            '/certificate import file-name=bhatek-key.pem passphrase=""',
            '/certificate import file-name=bhatek-cert.pem passphrase=""',
            '',
            '# 3. Point the hotspot profile at the certificate',
            f'/ip hotspot profile set [find name="hs-bhatek"] ssl-certificate="{cn}"',
            '',
            '# 4. Done',
            ':log info "Bhatek portal installed"',
        ]
        return "\n".join(lines)

    def redeem_onboarding_token(self, token: str):
        """Validate a token and return (router, error_reason)."""
        if not token or len(token) < 20:
            return None, 'not_found'
        router = Router.query.filter_by(onboarding_token=token).first()
        if router is None:
            return None, 'not_found'
        now = utcnow()
        if router.onboarding_token_expires_at and router.onboarding_token_expires_at < now:
            return None, 'expired'
        if (router.onboarding_used_at
                and now - router.onboarding_used_at > timedelta(minutes=self.ONBOARDING_GRACE_MINUTES)):
            return None, 'used'
        if router.onboarding_used_at is None:
            router.onboarding_used_at = now
            db.session.commit()
        return router, None

    def regenerate_onboarding_link(self, router_id, organization_id) -> Dict[str, Any]:
        router = self.repository.get_by_id(as_uuid(router_id), as_uuid(organization_id))
        if not router:
            raise ValidationError('Router not found')
        self._issue_onboarding_token(router)
        return self.onboarding_link(router)

    def render_onboarding_script(self, router, payload: str = None) -> str:
        """Rebuild the script for a router, decrypting its stored credentials."""
        wg_private_key = ''
        if router.wireguard_private_key_encrypted:
            try:
                wg_private_key = self.encryption.decrypt(router.wireguard_private_key_encrypted)
            except Exception as exc:
                logger.error("Cannot decrypt WireGuard key for %s: %s", router.id, exc)
        api_password = ''
        if router.password_encrypted:
            try:
                api_password = self.encryption.decrypt(router.password_encrypted)
            except Exception as exc:
                logger.error("Cannot decrypt API password for %s: %s", router.id, exc)
        org = Organization.query.get(router.organization_id)
        script = self._generate_mikrotik_setup_script(
            wireguard_ip=router.wireguard_ip or '10.0.0.0',
            mikrotik_private_key=wg_private_key or 'KEY_NOT_AVAILABLE',
            radius_secret=router.radius_secret or 'SECRET_NOT_AVAILABLE',
            router_name=router.name,
            organization_name=org.name if org else 'ISP',
            api_username=router.username,
            api_password=api_password or None,
        )

        # Hotspot selected? pull the branded portal + certificate down too. The
        # install script is idempotent, so it can be re-run after a rebrand.
        topo = (router.settings or {}).get('topology', {}) if isinstance(router.settings, dict) else {}
        if payload and 'hotspot' in (topo.get('services') or ['hotspot']):
            base = self._onboarding_base_url()
            script += (
                f'\n\n# 7. Captive portal files + certificate\n'
                f'/tool fetch mode=https url="{base}/provision/{payload}/install.rsc" '
                f'dst-path=bhatek-portal.rsc\n'
                f'/import file-name=bhatek-portal.rsc'
            )
        return script

    def _router_name_from(self, description: str) -> str:
        """Derive a stable, readable name from the description."""
        base = re.sub(r'[^A-Za-z0-9]+', '-', description).strip('-').lower()[:40]
        return f"{base or 'router'}-{secrets.token_hex(2)}"

    def create_router(self, organization_id: UUID, data: Dict[str, Any] = None) -> Dict[str, Any]:
        """Provision a router from a description alone.

        Generates the VPN address, API credentials and RADIUS secret, creates the
        Router + NAS records, adds the WireGuard peer, and returns the onboarding
        script for the MikroTik.
        """
        data = data or {}
        description = (data.get('description') or '').strip()
        if not description:
            raise ValidationError("'description' is required")

        org = Organization.query.get(organization_id)
        if not org:
            raise ValidationError("Organization not found")

        name = (data.get('name') or '').strip() or self._router_name_from(description)

        api_username = f"bhatek-{secrets.token_hex(3)}"
        api_password = secrets.token_urlsafe(18)
        wg_priv, wg_pub = self.wireguard.generate_peer_keypair()
        wg_ip, subnet, idx = self._allocate_wireguard_ip(organization_id)
        radius_secret = self._generate_radius_secret()

        router = self.repository.create({
            'organization_id': organization_id,
            'name': name,
            'model': data.get('model'),
            'ip_address': wg_ip,
            'local_ip': wg_ip,
            'api_port': data.get('api_port', 8728),
            'username': api_username,
            'password_encrypted': self.encryption.encrypt(api_password),
            'location': data.get('location'),
            'description': description,
            'is_active': True,
            'status': 'pending_onboarding',
            'radius_secret': radius_secret,
            'radius_config_status': 'pending',
            'auto_config_attempts': 0,
            'wireguard_ip': wg_ip,
            'wireguard_public_key': wg_pub,
            'wireguard_private_key_encrypted': self.encryption.encrypt(wg_priv),
        })
        self._create_nas_entry(router, radius_secret)
        db.session.commit()

        wg_ok = self.wireguard.add_peer(wg_pub, f"{wg_ip}/32")
        self._issue_onboarding_token(router)
        onboarding = self.onboarding_link(router)
        logger.info(
            "Router provisioned: %s (WG %s, api user %s, peer %s)",
            router.name, wg_ip, api_username, 'OK' if wg_ok else 'FAILED',
        )
        return {
            'success': True,
            'router': router,
            'wireguard': {'ip': wg_ip, 'public_key': wg_pub, 'private_key': wg_priv,
                          'peer_added_to_vps': wg_ok},
            'api_access': {'username': api_username, 'password': api_password},
            'radius': {'secret': radius_secret, 'server': self._get_radius_server(),
                       'auth_port': 1812, 'acct_port': 1813},
            'onboarding': onboarding,
            'next_step': 'Run the onboarding command in the MikroTik terminal.',
        }

    # =========================================================================
    # POST-ONBOARDING PROVISIONING (hardening + topology + hotspot)
    # =========================================================================

    def _topology_for(self, router, overrides=None):
        from app.integrations.mikrotik.provisioner import Topology

        saved = (router.settings or {}).get('topology', {}) if isinstance(router.settings, dict) else {}
        org = Organization.query.get(router.organization_id)
        defaults = {
            'ssid': (org.name[:32] if org and org.name else 'Bhatek WiFi'),
            'portal_url': self._onboarding_base_url(),
        }
        merged = {**defaults, **saved, **(overrides or {})}
        return Topology.from_config(merged)

    def check_connection(self, router_id, organization_id) -> Dict[str, Any]:
        """Ask the router who it is. Replaces the old RADIUS check: one call,
        one answer, and the status/last_seen fields are updated from it."""
        router = self.repository.get_by_id(as_uuid(router_id), as_uuid(organization_id))
        if not router:
            raise ValidationError('Router not found')
        if not router.wireguard_ip:
            return {'online': False, 'status': router.status,
                    'error': 'Router has no tunnel address yet'}

        try:
            reply = self._execute_via_vps(router, '/system/resource/print') or []
        except Exception as exc:
            logger.warning("Router check failed for %s: %s", router.id, exc)
            reply = [{'error': str(exc)}]

        problem = next((r for r in reply if r.get('_trap') or r.get('error')), None)
        online = problem is None and bool(reply)
        router.status = 'online' if online else 'offline'
        if online:
            router.last_seen_at = utcnow()
        db.session.commit()

        first = reply[0] if online and reply else {}
        return {
            'online': online,
            'status': router.status,
            'identity': first.get('board-name') or first.get('architecture-name'),
            'version': first.get('version'),
            'uptime': first.get('uptime'),
            'error': (problem.get('message') or problem.get('error')) if problem else None,
        }

    def list_interfaces(self, router_id, organization_id) -> Dict[str, Any]:
        """Ask the router for its interfaces (the wizard's Refresh button).

        Returns names with type/running state so the port picker can show real
        hardware instead of a guessed ether1..ether5 list.
        """
        router = self.repository.get_by_id(as_uuid(router_id), as_uuid(organization_id))
        if not router:
            raise ValidationError('Router not found')
        if not router.wireguard_ip:
            return {'interfaces': [], 'error': 'Router has no tunnel address yet'}

        try:
            reply = self._execute_via_vps(router, '/interface/print') or []
        except Exception as exc:
            logger.warning("Interface listing failed for %s: %s", router.id, exc)
            return {'interfaces': [], 'error': str(exc)}

        problem = next((r for r in reply if isinstance(r, dict) and (r.get('_trap') or r.get('error'))), None)
        if problem:
            return {'interfaces': [], 'error': problem.get('message') or problem.get('error')}

        usable_types = {'ether', 'wlan', 'wifi', 'sfp', 'bridge', 'vlan', 'bonding'}
        interfaces = []
        for row in reply:
            if not isinstance(row, dict) or not row.get('name'):
                continue
            kind = (row.get('type') or '').lower()
            interfaces.append({
                'name': row['name'],
                'type': kind,
                'running': str(row.get('running', '')).lower() in ('true', 'yes'),
                'disabled': str(row.get('disabled', '')).lower() in ('true', 'yes'),
                'comment': row.get('comment') or '',
                'is_bridgeable': kind in usable_types,
            })

        interfaces.sort(key=lambda i: (not i['is_bridgeable'], i['name']))
        return {'interfaces': interfaces, 'count': len(interfaces)}

    def _sync_service_records(self, router, topo) -> None:
        """Mirror the services we just configured into the database.

        Hotspot and PPPoE servers are created on the router by the plan; the
        platform still needs its own row for each (sessions reference them).
        The operator should never have to create these by hand.
        """
        from app.models.router import HotspotServer, PPPoeServer

        if 'hotspot' in topo.services:
            hotspot = (HotspotServer.query
                       .filter_by(router_id=router.id, hotspot_id='hs-bhatek').first()
                       or HotspotServer.query.filter_by(router_id=router.id).first())
            if hotspot is None:
                hotspot = HotspotServer(
                    organization_id=router.organization_id, router_id=router.id,
                    name='hs-bhatek', hotspot_id='hs-bhatek',
                    interface='bridge-hotspot', address_pool='hs-pool',
                    dns_name=topo.dns_name, is_active=True,
                )
                db.session.add(hotspot)
            else:
                hotspot.is_active = True
                hotspot.interface = 'bridge-hotspot'
                hotspot.address_pool = 'hs-pool'
                hotspot.dns_name = topo.dns_name or hotspot.dns_name

        if 'pppoe' in topo.services:
            pppoe = (PPPoeServer.query
                     .filter_by(router_id=router.id, service_name='bhatek').first()
                     or PPPoeServer.query.filter_by(router_id=router.id).first())
            if pppoe is None:
                pppoe = PPPoeServer(
                    organization_id=router.organization_id, router_id=router.id,
                    name='pppoe-bhatek', interface='bridge-hotspot',
                    service_name='bhatek', is_active=True,
                )
                db.session.add(pppoe)
            else:
                pppoe.is_active = True
                pppoe.interface = 'bridge-hotspot'
                pppoe.service_name = 'bhatek'

        db.session.commit()

    def provision_config(self, router_id, organization_id, config=None,
                         roles=None, dry_run=False) -> Dict[str, Any]:
        """Preview (dry_run) or apply the hardening/topology/hotspot plan."""
        from app.integrations.mikrotik.provisioner import RouterProvisioner

        router = self.repository.get_by_id(as_uuid(router_id), as_uuid(organization_id))
        if not router:
            raise ValidationError('Router not found')
        if not router.wireguard_ip:
            raise ValidationError('Router has no tunnel address yet - onboard it first')

        topo = self._topology_for(router, config)
        provisioner = RouterProvisioner(
            lambda r, path, **attrs: self._execute_via_vps(r, path, **attrs)
        )
        result = provisioner.apply(router, topo, roles=roles, dry_run=dry_run)
        result['topology'] = {
            'uplink': topo.uplink,
            'lan_ports': topo.lan_ports,
            'use_wlan': topo.use_wlan,
            'ssid': topo.ssid,
            'services': topo.services,
            'anti_sharing': topo.anti_sharing,
            'subnet': topo.subnet,
            'network': topo.network,
            'gateway': topo.gateway,
        }

        if not dry_run:
            settings = dict(router.settings or {})
            settings['topology'] = result['topology']
            settings['provisioned_at'] = utcnow().isoformat()
            router.settings = settings
            if result['success']:
                router.status = 'online'
                self._sync_service_records(router, topo)
            db.session.commit()
        return result

    # =========================================================================
    # TEST CONNECTION
    # =========================================================================

    def test_connection(self, router_id: UUID, organization_id: UUID, method: str = 'api') -> Dict[str, Any]:
        router = self.get_router(router_id, organization_id)
        if method != 'api': raise ValidationError(f"Unsupported: {method}")
        try:
            result = self._execute_via_vps(router, '/system/resource/print')
            if result and len(result) > 0:
                r = result[0]; self.repository.update_status(router_id, organization_id, 'online')
                return {'success': True, 'connected': True, 'router_info': {
                    'version': r.get('version','?'), 'board_name': r.get('board-name','?'),
                    'cpu_load': r.get('cpu-load','?'), 'uptime': r.get('uptime','?'),
                    'free_memory': r.get('free-memory','?'), 'total_memory': r.get('total-memory','?')}}
            self.repository.update_status(router_id, organization_id, 'offline')
            return {'success': False, 'connected': False, 'error': 'No response'}
        except Exception as e:
            self.repository.update_status(router_id, organization_id, 'error', error_message=str(e))
            raise BusinessError(f"Connection test failed: {e}")

    # =========================================================================
    # CHECK RADIUS — Verifies AND updates database status
    # =========================================================================

    def check_radius_status(self, router_id: UUID, organization_id: UUID) -> Dict[str, Any]:
        """Check if RADIUS is working and update the database status."""
        router = self.get_router(router_id, organization_id)
        result = {
            'success': True,
            'nas_exists': False,
            'api_reachable': False,
            'radius_entries': 0,
            'nas_matches_router': False,
            'radius_configured': False,
            'status_updated': False,
        }

        # Check NAS entry
        nas = NAS.query.filter_by(router_id=router_id, is_active=True).first()
        result['nas_exists'] = nas is not None

        if nas:
            effective_ip = self._get_effective_ip(router)
            result['nas_matches_router'] = nas.nasname == effective_ip
            result['nas_ip'] = nas.nasname
            result['router_ip'] = effective_ip

        # Check RADIUS on MikroTik via API
        try:
            radius_entries = self._execute_via_vps(router, '/radius/print')
            result['api_reachable'] = True
            result['radius_entries'] = len(radius_entries)
            has_correct = any(
                e.get('address') == '10.0.0.1' and 'hotspot' in str(e.get('service',''))
                for e in radius_entries
            )
            result['radius_configured'] = has_correct

            # UPDATE DATABASE: If RADIUS is configured and NAS matches, set status to configured
            if has_correct and result['nas_matches_router']:
                self.repository.update_radius_config_status(router_id, organization_id, 'configured')
                result['status_updated'] = True
                logger.info(f"RADIUS config status updated to 'configured' for router {router.name}")

            # UPDATE DATABASE: If RADIUS configured but NAS doesn't match, sync NAS then update
            elif has_correct and not result['nas_matches_router']:
                self._sync_nas_ip(router)
                nas = NAS.query.filter_by(router_id=router_id, is_active=True).first()
                if nas:
                    effective_ip = self._get_effective_ip(router)
                    result['nas_matches_router'] = nas.nasname == effective_ip
                    result['nas_ip'] = nas.nasname
                    if result['nas_matches_router']:
                        self.repository.update_radius_config_status(router_id, organization_id, 'configured')
                        result['status_updated'] = True
                        logger.info(f"NAS synced and RADIUS status updated to 'configured' for {router.name}")

            # UPDATE DATABASE: If API reachable but no RADIUS entry, mark as pending
            elif not has_correct:
                self.repository.update_radius_config_status(router_id, organization_id, 'pending')
                result['status_updated'] = True

        except Exception:
            result['api_reachable'] = False
            result['radius_configured'] = False

        return result

    # =========================================================================
    # RETRY RADIUS — Only if check fails
    # =========================================================================

    def retry_radius_configuration(self, router_id: UUID, organization_id: UUID) -> Dict[str, Any]:
        r = self.get_router(router_id, organization_id)
        if not r.radius_secret: raise BusinessError("No RADIUS secret")

        # Sync NAS IP before configuring
        self._sync_nas_ip(r)

        # Check current status
        check = self.check_radius_status(router_id, organization_id)
        if check.get('radius_configured') and check.get('nas_matches_router'):
            self.repository.update_radius_config_status(r.id, organization_id, 'configured')
            return {'success': True, 'message': 'RADIUS is already configured and working', 'skipped': True}

        # Run configuration
        try:
            self._execute_client_method_via_vps(r, 'configure_radius', radius_secret=r.radius_secret)
            self.repository.update_radius_config_status(r.id, organization_id, 'configured')
            return {'success': True, 'message': 'RADIUS configured successfully'}
        except Exception as e:
            self.repository.update_radius_config_status(r.id, organization_id, 'failed', error=str(e))
            return {'success': False, 'message': str(e)}

    def configure_radius_manual(self, router_id: UUID, organization_id: UUID, radius_server: str, radius_secret: str) -> Dict[str, Any]:
        r = self.get_router(router_id, organization_id)
        self._sync_nas_ip(r)
        try:
            self._execute_client_method_via_vps(r, 'configure_radius', radius_server=radius_server, radius_secret=radius_secret)
            self.repository.update_radius_config_status(router_id, organization_id, 'configured')
            return {'success': True, 'message': 'RADIUS configured'}
        except Exception as e: raise BusinessError(str(e))

    # =========================================================================
    # DISCOVERY
    # =========================================================================

    def discover_router(self, router_id: UUID, organization_id: UUID) -> Dict[str, Any]:
        r = self.get_router(router_id, organization_id)
        try:
            info = self._execute_client_method_via_vps(r, 'get_router_info'); caps = ['api']
            try:
                if self._execute_client_method_via_vps(r, 'get_hotspot_servers'): caps.append('hotspot')
            except: pass
            try:
                if self._execute_client_method_via_vps(r, 'get_pppoe_servers'): caps.append('pppoe')
            except: pass
            self.repository.update_discovery(router_id, organization_id, model=info.get('board_name'),
                firmware_version=info.get('version'), capabilities=caps, discovery_method='api')
            self.repository.update_status(router_id, organization_id, 'online')
            return {'success': True, 'method': 'api', 'info': info}
        except Exception as e:
            self.repository.update_status(router_id, organization_id, 'offline')
            return {'success': False, 'message': str(e)}

    def update_health(self, router_id: UUID, organization_id: UUID) -> Dict[str, Any]:
        r = self.get_router(router_id, organization_id)
        try:
            info = self._execute_client_method_via_vps(r, 'get_router_info')
            cpu = int(info['cpu_load']) if info.get('cpu_load') else None
            fm = int(info['free_memory']) if info.get('free_memory') else None
            tm = int(info['total_memory']) if info.get('total_memory') else None
            ut = info.get('uptime', '0s'); us = self._parse_uptime(ut)
            self.repository.update_health(router_id, organization_id, cpu_load=cpu, free_memory=fm, total_memory=tm, uptime=ut)
            self.repository.update_status(router_id, organization_id, 'online')
            return {'cpu_load': cpu, 'free_memory': fm, 'total_memory': tm, 'uptime_seconds': us, 'uptime_display': ut,
                    'version': info.get('version'), 'board_name': info.get('board_name')}
        except Exception as e:
            self.repository.update_status(router_id, organization_id, 'error', error_message=str(e))
            raise BusinessError(f"Health check failed: {e}")

    def sync_router(self, router_id: UUID, organization_id: UUID) -> Dict[str, Any]:
        r = self.get_router(router_id, organization_id)
        results = {'success': True, 'hotspot_synced': 0, 'pppoe_synced': 0, 'errors': []}
        try:
            for hs in (self._execute_client_method_via_vps(r, 'get_hotspot_servers') or []):
                n = hs.get('name', '')
                if not n: continue
                ex = self.hotspot_repo.get_by_router_and_hotspot_id(r.id, r.organization_id, n)
                d = {'organization_id': r.organization_id, 'router_id': r.id, 'name': n, 'hotspot_id': n,
                     'interface': hs.get('interface'), 'is_active': hs.get('disabled') != 'true'}
                if ex: self.hotspot_repo.update(ex.id, r.organization_id, d)
                else: self.hotspot_repo.create(d)
                results['hotspot_synced'] += 1
        except Exception as e: results['errors'].append(f"Hotspot: {e}")
        try:
            for ps in (self._execute_client_method_via_vps(r, 'get_pppoe_servers') or []):
                n = ps.get('name', '')
                if not n: continue
                ex = self.pppoe_repo.get_by_router_and_name(r.id, r.organization_id, n)
                d = {'organization_id': r.organization_id, 'router_id': r.id, 'name': n,
                     'interface': ps.get('interface'), 'service_name': ps.get('service-name'),
                     'mtu': int(ps.get('mtu', 1492)), 'is_active': ps.get('disabled') != 'true'}
                if ex: self.pppoe_repo.update(ex.id, r.organization_id, d)
                else: self.pppoe_repo.create(d)
                results['pppoe_synced'] += 1
        except Exception as e: results['errors'].append(f"PPPoE: {e}")
        self.repository.update(router_id, organization_id, {'last_sync_at': utcnow(), 'status': 'online'})
        return results

    # =========================================================================
    # CRUD
    # =========================================================================

    def get_router(self, router_id: UUID, organization_id: UUID) -> Router:
        r = self.repository.get_by_id(router_id, organization_id)
        if not r: raise NotFoundError("Router not found")
        return r

    def get_routers_by_organization(self, organization_id: UUID, skip=0, limit=100, status=None, radius_config_status=None) -> List[Router]:
        return self.repository.get_by_organization(organization_id, skip, limit, status, radius_config_status)

    def get_routers_pending_radius_config(self, organization_id: UUID) -> List[Router]:
        return self.repository.get_routers_pending_radius_config(organization_id)

    def get_router_by_ip(self, ip_address: str, organization_id: UUID) -> Optional[Router]:
        return self.repository.get_by_ip(ip_address, organization_id)

    def update_router(self, router_id: UUID, organization_id: UUID, data: Dict[str, Any]) -> Router:
        if data.get("password"): data["password_encrypted"] = self.encryption.encrypt(data.pop("password"))
        elif "password" in data: data.pop("password")
        r = self.repository.update(router_id, organization_id, data)
        if not r: raise NotFoundError("Router not found")
        if data.get('ip_address') or data.get('wireguard_ip'):
            self._sync_nas_ip(r)
        return r

    def delete_router(self, router_id: UUID, organization_id: UUID, soft_delete: bool = True) -> None:
        r = self.repository.get_by_id(router_id, organization_id, include_inactive=True)
        if not r: raise NotFoundError("Router not found")
        if r.wireguard_public_key:
            try: self.wireguard.remove_peer(r.wireguard_public_key)
            except Exception as e: logger.warning(f"WG peer remove failed: {e}")
        if not soft_delete:
            if len(self.hotspot_repo.get_by_router(router_id, organization_id)) > 0 or len(self.pppoe_repo.get_by_router(router_id, organization_id)) > 0:
                raise BusinessError("Router has active services")
        self.repository.delete(router_id, organization_id, soft_delete)

    def configure_walled_garden(self, router_id: UUID, organization_id: UUID, **kwargs) -> Dict[str, Any]:
        return self._execute_client_method_via_vps(self.get_router(router_id, organization_id), 'configure_walled_garden', **kwargs)

    # =========================================================================
    # HOTSPOT SERVER CREATION
    # =========================================================================

    def create_hotspot_server(self, router_id: UUID, organization_id: UUID, data: Dict[str, Any]) -> Dict[str, Any]:
        """Create a hotspot server on the MikroTik via VPS proxy."""
        r = self.get_router(router_id, organization_id)
        name = data.get('name', 'hotspot1')
        interface = data.get('interface', 'bridge')
        address_pool = data.get('address_pool', 'dhcp_pool1')

        try:
            params = {'name': name, 'interface': interface}
            if address_pool:
                params['address-pool'] = address_pool
            self._execute_via_vps(r, '/ip/hotspot/add', **params)

            hs = self.hotspot_repo.create({
                'organization_id': organization_id, 'router_id': router_id,
                'name': name, 'hotspot_id': name, 'interface': interface,
                'address_pool': address_pool, 'is_active': True,
            })
            logger.info(f"Hotspot server created: {name} on {r.name}")
            return {'success': True, 'hotspot': hs}
        except Exception as e:
            logger.error(f"Failed to create hotspot server: {e}")
            raise BusinessError(f"Failed to create hotspot server: {e}")

    # =========================================================================
    # PPPoE SERVER CREATION
    # =========================================================================

    def create_pppoe_server(self, router_id: UUID, organization_id: UUID, data: Dict[str, Any]) -> Dict[str, Any]:
        """Create and enable a PPPoE server on MikroTik."""
        router = self.get_router(router_id, organization_id)
        interface = (data.get("interface") or "bridge").strip()
        service_name = (data.get("service_name") or "pppoe-service").strip()
        max_sessions = int(data.get("max_sessions", 100))

        try:
            existing = self._execute_via_vps(router, "/interface/pppoe-server/server/print")
            for server in existing:
                if server.get("interface") == interface:
                    raise BusinessError(f"PPPoE server already exists on interface '{interface}'")

            params = {
                "interface": interface,
                "service-name": service_name,
                "max-sessions": str(max_sessions),
            }

            self._execute_via_vps(router, "/interface/pppoe-server/server/add", **params)

            try:
                servers = self._execute_via_vps(router, "/interface/pppoe-server/server/print")
                for s in servers:
                    if s.get("interface") == interface:
                        self._execute_via_vps(router, "/interface/pppoe-server/server/set",
                            numbers=s.get(".id"), disabled="no")
                        break
            except Exception as enable_error:
                logger.warning(f"PPPoE server created but could not be auto-enabled: {enable_error}")

            pppoe = self.pppoe_repo.create({
                "organization_id": organization_id, "router_id": router_id,
                "name": service_name, "interface": interface,
                "service_name": service_name, "mtu": 1492,
                "max_sessions": max_sessions, "is_active": True,
            })

            logger.info(f"PPPoE server '{service_name}' created and enabled on {router.name}")
            return {"success": True, "message": "PPPoE server created and enabled successfully.", "pppoe": pppoe}

        except Exception as exc:
            logger.exception(f"Failed PPPoE creation on router {router.name}")
            raise BusinessError(f"Unable to create PPPoE server: {exc}")

    def delete_pppoe_server(self, router_id: UUID, organization_id: UUID, pppoe_id: UUID) -> Dict[str, Any]:
        """Remove a PPPoE server from MikroTik and database."""
        router = self.get_router(router_id, organization_id)
        pppoe = self.pppoe_repo.get_by_id(pppoe_id, organization_id)
        if not pppoe:
            raise NotFoundError("PPPoE server not found")

        try:
            servers = self._execute_via_vps(router, "/interface/pppoe-server/server/print")
            target_id = None
            for s in servers:
                if s.get("interface") == pppoe.interface or s.get("service-name") == pppoe.service_name:
                    target_id = s.get(".id")
                    break

            if target_id:
                self._execute_via_vps(router, "/interface/pppoe-server/server/remove", numbers=target_id)
                logger.info(f"PPPoE server removed from MikroTik: {pppoe.service_name}")
            else:
                logger.warning(f"PPPoE server not found on MikroTik: {pppoe.service_name}")

            self.pppoe_repo.delete(pppoe_id, organization_id)
            logger.info(f"PPPoE server deleted from DB: {pppoe.service_name}")
            return {"success": True, "message": "PPPoE server deleted successfully", "pppoe_id": str(pppoe_id)}

        except Exception as exc:
            logger.exception("Failed to delete PPPoE server")
            raise BusinessError(f"Unable to delete PPPoE server: {exc}")

    def get_connection_status(self, router_id: UUID, organization_id: UUID) -> Dict[str, Any]:
        r = self.get_router(router_id, organization_id); s = r.settings or {}; h = s.get('health', {})
        return {'router_id': str(r.id), 'name': r.name, 'ip_address': str(r.ip_address),
                'local_ip': r.local_ip, 'wireguard_ip': r.wireguard_ip, 'status': r.status,
                'radius_config_status': r.radius_config_status, 'auto_config_attempts': r.auto_config_attempts or 0,
                'last_seen_at': r.last_seen_at.isoformat() if r.last_seen_at else None,
                'last_sync_at': r.last_sync_at.isoformat() if r.last_sync_at else None,
                'is_active': r.is_active, 'health': h, 'has_error': bool(r.last_config_error), 'last_error': r.last_config_error}
