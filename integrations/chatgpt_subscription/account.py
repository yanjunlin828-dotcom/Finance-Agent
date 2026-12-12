"""Application-owned SIWC login. Never reads Codex auth or API-key variables."""
import base64
import ctypes
from ctypes import wintypes
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid
import webbrowser

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
import httpx
import portalocker

from .contracts import IntegrationError, RESOURCE, encoded, registration_fingerprint, read_json, write_json

AUTH = 'https://auth.openai.com'
AUTHORIZE = AUTH + '/api/accounts/authorize'
TOKEN = AUTH + '/api/accounts/oauth/token'
SCOPES = frozenset(('openid', 'profile', 'email', 'offline_access', 'resource.invoke', 'chatgpt.tokens.use.direct'))


def b64encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


def b64decode(value):
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def validate_id_token(token, *, client_id, nonce, jwks, issuer, algorithms, now=None):
    """Validate a compact signed JWT using locked cryptographic primitives."""
    now = time.time() if now is None else now
    try:
        header_part, payload_part, signature_part = token.split('.')
        header, claims = json.loads(b64decode(header_part)), json.loads(b64decode(payload_part))
        alg = header['alg']
        if alg not in ('RS256', 'ES256') or alg not in algorithms or header.get('crit'):
            raise ValueError()
        keys = [k for k in jwks['keys'] if k.get('kid') == header.get('kid')
                and k.get('use', 'sig') == 'sig' and k.get('alg', alg) == alg]
        if len(keys) != 1 or not isinstance(header.get('kid'), str):
            raise ValueError()
        key = keys[0]
        signature = b64decode(signature_part)
        signed = (header_part + '.' + payload_part).encode('ascii')
        if alg == 'RS256' and key['kty'] == 'RSA':
            public = rsa.RSAPublicNumbers(int.from_bytes(b64decode(key['e']), 'big'),
                int.from_bytes(b64decode(key['n']), 'big')).public_key()
            if public.key_size < 2048:
                raise ValueError()
            public.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        elif alg == 'ES256' and key['kty'] == 'EC' and key['crv'] == 'P-256' and len(signature) == 64:
            public = ec.EllipticCurvePublicNumbers(int.from_bytes(b64decode(key['x']), 'big'),
                int.from_bytes(b64decode(key['y']), 'big'), ec.SECP256R1()).public_key()
            der = utils.encode_dss_signature(int.from_bytes(signature[:32], 'big'),int.from_bytes(signature[32:], 'big'))
            public.verify(der, signed, ec.ECDSA(hashes.SHA256()))
        else:
            raise ValueError()
        aud = claims['aud']
        if (claims['iss'] != issuer or type(claims['exp']) not in (int,float)
                or not math.isfinite(claims['exp']) or not now < claims['exp'] or not isinstance(claims.get('sub'),str) or not claims['sub']
                or client_id not in ([aud] if isinstance(aud,str) else aud)):
            raise ValueError()
        if isinstance(aud,list) and len(aud)>1 and claims.get('azp')!=client_id:
            raise ValueError()
        if 'nbf' in claims and (type(claims['nbf']) not in (int,float) or claims['nbf'] > now):
            raise ValueError()
        if nonce is not None and (type(claims.get('nonce')) is not str or not secrets.compare_digest(claims['nonce'],nonce)):
            raise ValueError()
        return claims
    except Exception:
        raise IntegrationError('ID_TOKEN_VALIDATION_FAILED') from None


def _dpapi(data, *, decrypt=False):
    if os.name != 'nt':
        raise IntegrationError('WINDOWS_DPAPI_REQUIRED_NO_PLAINTEXT_FALLBACK')
    class Blob(ctypes.Structure):
        _fields_ = [('length',wintypes.DWORD),('data',ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    incoming=Blob(len(data),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_ubyte)))
    outgoing=Blob()
    crypt=ctypes.WinDLL('crypt32',use_last_error=True)
    method=crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    method.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    method.restype=wintypes.BOOL
    if not method(ctypes.byref(incoming),None,None,None,None,1,ctypes.byref(outgoing)):
        raise IntegrationError('WINDOWS_CREDENTIAL_PROTECTION_FAILED')
    try:
        return ctypes.string_at(outgoing.data,outgoing.length)
    finally:
        free=ctypes.WinDLL('kernel32',use_last_error=True).LocalFree
        free.argtypes=[ctypes.c_void_p];free.restype=ctypes.c_void_p
        free(outgoing.data)


def protect_directory(path):
    path.mkdir(parents=True,exist_ok=True)
    if os.name != 'nt':
        raise IntegrationError('WINDOWS_CREDENTIAL_STORAGE_REQUIRED')
    who=subprocess.run(['whoami','/user','/fo','csv','/nh'],capture_output=True,check=True)
    sid=re.search(rb'S-1-5-(?:\d+-)*\d+',who.stdout)
    if not sid:
        raise IntegrationError('WINDOWS_ACCOUNT_SID_UNAVAILABLE')
    current=sid.group().decode('ascii')
    result=subprocess.run(['icacls',str(path),'/inheritance:r','/grant:r',
        '*'+current+':(OI)(CI)F','*S-1-5-18:(OI)(CI)F'],capture_output=True)
    if result.returncode:
        raise IntegrationError('WINDOWS_CREDENTIAL_ACL_FAILED')


def _official_auth_url(url):
    parsed=urlsplit(url)
    if parsed.scheme!='https' or parsed.netloc!='auth.openai.com' or parsed.username or parsed.fragment:
        raise IntegrationError('UNEXPECTED_OIDC_ENDPOINT')
    return url


def _json_http(method,url, *, token=None, form=None):
    # Auth/token diagnostics never include a URL, body, raw exception or token.
    try:
        headers={'Authorization':'Bearer '+token} if token else {}
        with httpx.Client(timeout=30,follow_redirects=False) as client:
            result=client.request(method,url,headers=headers,data=form)
        if len(result.content)>4*1024*1024:
            raise IntegrationError('ACCOUNT_RESPONSE_TOO_LARGE')
        value=result.json()
        if result.status_code!=200:
            code=value.get('error')
            if isinstance(code,dict):code=code.get('code')
            safe=code if isinstance(code,str) and re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}',code) else 'HTTP_'+str(result.status_code)
            raise IntegrationError('ACCOUNT_'+safe)
        if not isinstance(value,dict):raise IntegrationError('ACCOUNT_RESPONSE_INVALID')
        return value
    except IntegrationError:
        raise
    except Exception:
        raise IntegrationError('ACCOUNT_HTTP_FAILED_NO_AUTOMATIC_RETRY') from None


class AccountStore:
    def __init__(self, directory=None):
        self.directory=Path(directory or Path(os.environ.get('LOCALAPPDATA',''))/'FinResearchAgent'/'ChatGPT').resolve()
        if directory is None and (os.name!='nt' or not os.environ.get('LOCALAPPDATA')):
            raise IntegrationError('LOCAL_WINDOWS_ACCOUNT_DIRECTORY_UNAVAILABLE')

    @staticmethod
    def alias(value):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',value):raise IntegrationError('INVALID_ACCOUNT_ALIAS')
        return value

    def _path(self,alias):return self.directory/(self.alias(alias)+'.dpapi')

    def _save(self,alias,value):
        protected=_dpapi(encoded(value).encode('utf8'))
        path=self._path(alias); temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with temporary.open('xb') as stream:
                stream.write(protected);stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,path)
        finally:
            if temporary.exists():temporary.unlink()
        with portalocker.Lock(str(self.directory/'index.lock'),timeout=10):
            public_path=self.directory/'accounts.json'
            public=read_json(public_path) if public_path.exists() else {}
            public[alias]={'registration_sha256':registration_fingerprint(value),'signed_in':bool(value.get('access_token'))}
            write_json(public_path,public)

    def _load(self,alias):
        if not self._path(alias).is_file():raise IntegrationError('ACCOUNT_NOT_SIGNED_IN')
        try:return json.loads(_dpapi(self._path(alias).read_bytes(),decrypt=True))
        except IntegrationError:raise
        except Exception:raise IntegrationError('ACCOUNT_STORAGE_INVALID') from None

    def accounts(self):
        path=self.directory/'accounts.json'
        return read_json(path) if path.is_file() else {}

    def cached_models(self,alias):
        path=self.directory/(self.alias(alias)+'.models.json')
        if not path.is_file():raise IntegrationError('RUN_MODELS_COMMAND_FIRST')
        value=read_json(path)
        if self.accounts().get(alias,{}).get('registration_sha256')!=value['registration_sha256']:
            raise IntegrationError('MODEL_DIRECTORY_ACCOUNT_CHANGED')
        return value

    def _oidc(self):
        config=_json_http('GET',AUTH+'/.well-known/openid-configuration')
        if config.get('issuer')!=AUTH:raise IntegrationError('UNEXPECTED_OIDC_ISSUER')
        jwks=_json_http('GET',_official_auth_url(config['jwks_uri']))
        return config,jwks

    def _tokens(self,response, *, client_id, host_id, nonce, expected_subject=None,previous=None):
        scopes=response.get('scope','').split()
        if not SCOPES<=set(scopes):raise IntegrationError('CHATGPT_PLAN_PERMISSION_NOT_GRANTED')
        if response.get('token_type','').lower()!='bearer' or not all(isinstance(response.get(k),str) and response[k]
                for k in ('access_token','refresh_token','id_token')):
            raise IntegrationError('INCOMPLETE_OAUTH_TOKEN_SET')
        expiry=response.get('expires_in')
        if type(expiry) is not int or expiry<=0:raise IntegrationError('INVALID_ACCESS_TOKEN_EXPIRY')
        config,jwks=self._oidc()
        if previous is not None and response['id_token']==previous['id_token']:
            # Refresh can omit a new ID token. The retained, previously validated
            # token may now be expired; it is a sign-in hint, not fresh identity.
            claims={'sub':previous['subject']}
        else:
            claims=validate_id_token(response['id_token'],client_id=client_id,nonce=nonce,jwks=jwks,
                issuer=config['issuer'],algorithms=config['id_token_signing_alg_values_supported'])
        if expected_subject is not None and claims['sub']!=expected_subject:
            raise IntegrationError('RETURNING_ACCOUNT_IDENTITY_CHANGED')
        return {'issuer':config['issuer'],'subject':claims['sub'],'client_id':client_id,
            'ext_agent_host_id':host_id, **{k:response[k] for k in ('access_token','refresh_token','id_token')},
            'scopes':sorted(scopes),'expires_at':time.time()+expiry,'refresh_pending':False}

    def access_token(self,alias,expected_fingerprint):
        if not self.directory.is_dir():raise IntegrationError('ACCOUNT_NOT_SIGNED_IN')
        with portalocker.Lock(str(self.directory/(self.alias(alias)+'.refresh.lock')),timeout=10):
            account=self._load(alias)
            if registration_fingerprint(account)!=expected_fingerprint:
                raise IntegrationError('ACCOUNT_REGISTRATION_CHANGED')
            if account.get('refresh_pending'):raise IntegrationError('REFRESH_OUTCOME_UNKNOWN_SIGN_IN_REQUIRED')
            if not account.get('access_token'):raise IntegrationError('ACCOUNT_SIGNED_OUT')
            if account['expires_at']>time.time()+30:return account['access_token']
            # Persist before attempting rotation: a lost refresh result must not loop.
            account['refresh_pending']=True;self._save(alias,account)
            response=_json_http('POST',TOKEN,form={'grant_type':'refresh_token','client_id':account['client_id'],
                'refresh_token':account['refresh_token'],'resource':RESOURCE})
            # OAuth may retain scope or omit an unchanged ID/refresh token.
            response={**{k:account[k] for k in ('refresh_token','id_token')},
                      'scope':' '.join(account['scopes']),**response}
            updated=self._tokens(response,client_id=account['client_id'],host_id=account['ext_agent_host_id'],
                nonce=None,expected_subject=account['subject'],previous=account)
            self._save(alias,updated)
            return updated['access_token']

    def models(self,alias):
        fingerprint=self.accounts().get(alias,{}).get('registration_sha256')
        if not fingerprint:raise IntegrationError('ACCOUNT_NOT_SIGNED_IN')
        token=self.access_token(alias,fingerprint)
        value=_json_http('GET',RESOURCE+'/models',token=token)
        rows=value.get('models')
        if not isinstance(rows,list):raise IntegrationError('SUBSCRIPTION_MODEL_DIRECTORY_INVALID')
        models=[]
        for row in rows:
            if row.get('visibility')=='list':
                if not isinstance(row.get('slug'),str) or not isinstance(row.get('display_name'),str):
                    raise IntegrationError('SUBSCRIPTION_MODEL_DIRECTORY_INVALID')
                models.append({'slug':row['slug'],'display_name':row['display_name']})
        if len({r['slug'] for r in models})!=len(models):raise IntegrationError('DUPLICATE_MODEL_SLUG')
        result={'registration_sha256':fingerprint,'models':models,'checked_epoch':time.time()}
        write_json(self.directory/(self.alias(alias)+'.models.json'),result)
        return result

    def login(self,alias='main', *, timeout_seconds=600, browser_open=webbrowser.open, on_wait=None):
        alias=self.alias(alias);protect_directory(self.directory)
        with portalocker.Lock(str(self.directory/'account-store.lock'),timeout=10):
            host_path=self.directory/'host.json'
            if not host_path.exists():write_json(host_path,{'ext_agent_host_id':'urn:uuid:'+str(uuid.uuid4())},immutable=True)
            host=read_json(host_path)['ext_agent_host_id']
            old=self._load(alias) if self._path(alias).exists() else None
            state,nonce,verifier=(secrets.token_urlsafe(40) for _ in range(3))
            result={}
            class Callback(BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def do_GET(self):
                    parsed=urlsplit(self.path)
                    if parsed.path!='/auth/callback':self.send_error(404);return
                    values=parse_qs(parsed.query,keep_blank_values=True)
                    valid=all(len(v)==1 for v in values.values()) and secrets.compare_digest(values.get('state',[''])[0],state)
                    if not valid:self.send_error(400);return
                    result.update({k:v[0] for k,v in values.items()})
                    self.send_response(200);self.send_header('Content-Type','text/plain; charset=utf-8');self.end_headers()
                    self.wfile.write(b'FinResearch Agent received the callback. You can return to the app.')
            with HTTPServer(('127.0.0.1',0),Callback) as server:
                server.timeout=1
                redirect=f'http://127.0.0.1:{server.server_port}/auth/callback'
                params={'client_id':old['client_id'] if old else 'dynamic_agent_client',
                    'ext_agent_host_id':host,'response_type':'code','redirect_uri':redirect,
                    'scope':' '.join(sorted(SCOPES)),'resource':RESOURCE,'state':state,'nonce':nonce,
                    'code_challenge_method':'S256','code_challenge':b64encode(hashlib.sha256(verifier.encode('ascii')).digest())}
                if not old:params['agent_name_hint']='FinResearch Agent'
                url=AUTHORIZE+'?'+urlencode(params)
                if on_wait:on_wait({'status':'WAITING_FOR_BROWSER_AUTHORIZATION','account_alias':alias,
                    'authorization_url':url,'expires_in_seconds':timeout_seconds})
                browser_open(url)
                deadline=time.monotonic()+timeout_seconds
                while not result and time.monotonic()<deadline:server.handle_request()
            if not result:raise IntegrationError('BROWSER_AUTHORIZATION_TIMED_OUT')
            if result.get('error'):raise IntegrationError('BROWSER_AUTHORIZATION_DECLINED')
            client=result.get('client_id',old['client_id'] if old else None)
            if not client or client=='dynamic_agent_client' or old and client!=old['client_id'] or not result.get('code'):
                raise IntegrationError('OAUTH_CALLBACK_CLIENT_OR_CODE_INVALID')
            response=_json_http('POST',TOKEN,form={'grant_type':'authorization_code','client_id':client,
                'code':result['code'],'code_verifier':verifier,'redirect_uri':redirect,'resource':RESOURCE})
            account=self._tokens(response,client_id=client,host_id=host,nonce=nonce,
                expected_subject=old['subject'] if old else None)
            self._save(alias,account)
            return {'status':'SIGNED_IN','account_alias':alias,'registration_sha256':registration_fingerprint(account),
                'model_generation_calls':0}

    def logout(self,alias):
        with portalocker.Lock(str(self.directory/(self.alias(alias)+'.refresh.lock')),timeout=10):
            account=self._load(alias)
            confirmed=False
            try:
                discovery=_json_http('GET',AUTH+'/.well-known/openid-configuration')
                endpoint=_official_auth_url(discovery['revocation_endpoint'])
                with httpx.Client(timeout=30,follow_redirects=False) as client:
                    response=client.post(endpoint,data={'token':account['refresh_token'],
                        'token_type_hint':'refresh_token','client_id':account['client_id']})
                confirmed=response.status_code==200
            except Exception:
                pass
            account.update(access_token='',refresh_token='',id_token='',refresh_pending=False,expires_at=0)
            self._save(alias,account)
            return {'status':'SIGNED_OUT','remote_revocation_confirmed':confirmed,'account_alias':alias}
