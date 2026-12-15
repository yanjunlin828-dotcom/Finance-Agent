"""Bounded retrieval for public disclosures and search results; the model receives only handles."""
from datetime import datetime, timezone
from hashlib import sha256
import http.client
from ipaddress import ip_address
import json
import os
import socket
import ssl
import time
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from finresearch.contracts.metrics import stable_sha256
from integrations.chatgpt_subscription.contracts import read_json, write_json
from .market import REASONS

REASONS.update(NO_RESULTS='检索已完成，没有匹配的公开资料',SEARCH_DISABLED='未能执行网页搜索，未配置通用搜索服务',
               NO_ORIGINAL='网页原文无法读取', AMBIGUOUS_VERSION='存在更正或版本冲突，尚未确认可用正文',
               NO_MATCH='未找到匹配的披露原文', DUPLICATE='原文内容重复，未增加独立证据',
               UNVERIFIED='原文主体或报告期未通过核对', BAD_LINK='链接不属于可读的公开来源',
               NO_SITE='暂未取得公司官网', SUMMARY_ONLY='只取得了摘要，尚无原文可引用')
PDF_LIMIT=42*1024*1024
WEB_LIMIT=3*1024*1024
SEARCH='https://api.tavily.com/search'


def public_url(url):
    u=urlsplit(url)
    if (u.scheme!='https' or not u.hostname or u.port not in (None,443) or u.username is not None
            or u.password is not None or '\\' in url or any(ord(c)<32 for c in url)):
        raise ValueError('BAD_LINK')
    return urlunsplit(('https',u.hostname,u.path or '/',u.query,''))


def retrieve(url, data=None, *, limit=WEB_LIMIT):
    """Resolve once and connect only to a public address. Use the original host for TLS."""
    url=public_url(url)
    u=urlsplit(url)
    headers={'User-Agent':'FinResearch/1.0 (public financial research)', 'Accept-Encoding':'identity'}
    payload=None
    if data is not None:
        if url==SEARCH:
            payload=json.dumps(data).encode()
            headers.update(Authorization='Bearer '+os.environ['TAVILY_API_KEY'])
            headers['Content-Type']='application/json'
        else:
            payload=urlencode(data).encode()
            headers['Content-Type']='application/x-www-form-urlencoded'
    addresses=socket.getaddrinfo(u.hostname,443,type=socket.SOCK_STREAM)
    ips=[row[4][0] for row in addresses]
    if not ips or any(not ip_address(a).is_global or ip_address(a).is_multicast for a in ips):
        raise ValueError('BAD_LINK')
    ip=next((i for i in ips if ':' not in i),ips[0])
    context=ssl.create_default_context()
    conn=http.client.HTTPSConnection(u.hostname,timeout=10,context=context)
    try:
        with socket.create_connection((ip,443),timeout=7) as sock:
            conn.sock=context.wrap_socket(sock,server_hostname=u.hostname)
            conn.request('GET' if data is None else 'POST',u.path+('?'+u.query if u.query else ''),body=payload,headers=headers)
            response=conn.getresponse()
            if response.status in (301,302,303,307,308) and data is None:
                return public_url(urljoin(url,response.getheader('Location',''))),b''
            if response.status in (401,403):
                raise ValueError('DENIED')
            if response.status==429:
                raise ValueError('RATE_LIMIT')
            if response.status!=200:
                raise ValueError('NO_ORIGINAL')
            result=bytearray()
            deadline=time.monotonic()+25
            while chunk:=response.read(65536):
                if len(result)+len(chunk)>limit or time.monotonic()>deadline:
                    raise ValueError('LIMIT')
                result.extend(chunk)
            if not result:
                raise ValueError('EMPTY')
            return url,bytes(result)
    finally:
        conn.close()


class PublicRead:
    def __init__(self,book,transport=retrieve):
        self.book=book
        self.transport=transport
        self.base=book.path/'sources'
        self.state=book.state
        self.pages={}
        self.filings=None

    def get(self,channel,node,url,data=None,*,limit=WEB_LIMIT):
        if self.book.study['sourceMode']!='public':
            raise ValueError('LOCAL')
        seen=set()
        for _ in range(4):
            if self.book.stopped():
                raise ValueError('STOP')
            url=public_url(url)
            if url in seen:
                raise ValueError('BAD_LINK')
            seen.add(url)
            # Anonymous GETs share immutable bytes in this task. Each reader still
            # verifies the returned document under its own scope and date rules.
            key=stable_sha256(['GET',url,limit] if data is None else [channel,url,data,limit])
            meta=self.base/(key+'.json')
            body=self.base/(key+'.bin')
            prior=next((x for x in self.book.calls if x.get('sourceKey')==key),None)
            if prior and prior['status'] not in ('OK','REDIRECT'):
                raise ValueError(prior['status'])
            cached=meta.is_file() and body.is_file()
            if not cached and sum(not c['cached'] for c in self.book.calls)>=self.book.study['discovery']['maximumRequests']:
                raise ValueError('LIMIT')
            log=dict(node=node,api=channel,sourceKey=key,cached=cached,url=url,count=0,status='READING')
            self.book.calls.append(log)
            start=time.monotonic()
            try:
                if cached:
                    info=read_json(meta)
                    blob=body.read_bytes()
                    if sha256(blob).hexdigest()!=info['sha256']:
                        raise ValueError('INVALID')
                else:
                    final,blob=self.transport(url,data,limit=limit)
                    info=dict(source=public_url(final),obtained=datetime.now(timezone.utc).isoformat(),
                              sha256=sha256(blob).hexdigest())
                    self.base.mkdir(parents=True,exist_ok=True)
                    body.write_bytes(blob)
                    write_json(meta,info,immutable=True)
                log.update(**info,status='OK' if blob else 'REDIRECT',count=int(bool(blob)))
                if blob:
                    return blob,info
                if data is not None:
                    raise ValueError('BAD_LINK')
                url=info['source']
            except (OSError,ValueError,http.client.HTTPException) as exc:
                log['status']=('TIMEOUT' if isinstance(exc,TimeoutError) else
                               str(exc) if str(exc) in REASONS else 'NO_ORIGINAL')
                raise ValueError(log['status']) from None
            finally:
                log['milliseconds']=round((time.monotonic()-start)*1000)
        raise ValueError('BAD_LINK')
