"""Small, versioned read-only subset of tushare-data. Credentials never enter a request plan."""
from datetime import datetime, timezone
import json
import os
from threading import Lock
import time

import requests

from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text

INDEX = 'tushare-data/1.1.12-cn-1'
STATEMENTS = ('income', 'cashflow', 'balancesheet')
META = 'ts_code,end_date,ann_date,f_ann_date,report_type,update_flag'
KEYS = dict.fromkeys(STATEMENTS, META)
KEYS.update(stock_basic='ts_code,name,fullname,list_date,delist_date,industry',
            daily='ts_code,trade_date', fina_mainbz='ts_code,end_date,bz_code,bz_item,curr_type,update_flag',
            index_member_all='ts_code,l1_name,l2_name,l3_code,l3_name,in_date,out_date')
METRICS = {
    'income': dict(n_income_attr_p='归母净利润', n_income='合并净利润', revenue='营业收入',
                   total_revenue='营业总收入', operate_profit='营业利润', oper_cost='营业成本'),
    'cashflow': dict(n_cashflow_act='经营活动现金流量净额', n_cashflow_inv_act='投资活动现金流量净额',
                     n_cash_flows_fnc_act='筹资活动现金流量净额'),
    'balancesheet': dict(total_assets='期末总资产', total_liab='期末总负债', money_cap='期末货币资金',
                         accounts_receiv='期末应收账款', inventories='期末存货'),
    'daily': dict(close='未复权收盘价', open='未复权开盘价', high='最高价', low='最低价', vol='成交量', amount='成交额'),
    'fina_mainbz': dict(bz_sales='主营收入', bz_cost='主营成本', bz_profit='主营利润'),
    'index_member_all': dict(l3_name='申万三级行业（同行线索）')
}
REASONS = dict(GAP='关键资料不足',AWAIT_CHILD='子问题还没有可用判断', DENIED='接口未获授权', NO_KEY='本机没有配置 Tushare', EMPTY='没有检索到记录',
               RATE_LIMIT='接口限流', TIMEOUT='取数超时', NETWORK='连接失败', BAD_QUERY='参数或字段无效',
               INVALID='回包无法核对', WRONG_SCOPE='公司、期间或口径不匹配', LATE='版本晚于资料截止日',
               UNDATED='缺少可核对的披露日期', CONFLICT='同一行有冲突版本', LOCAL='仅允许本地资料',
               LIMIT='本题取数达到上限', UNSUPPORTED='该来源尚未接入', STOP='任务已停止',
               NO_VINTAGE='没有可核对的历史发布版本，无法还原当时可见数据',
               UNRELEASED='截至研究日，未找到这一期当时已经发布的原文',
               INCOMPLETE_RELEASE='部分月份没有找到截止日前可核对的发布原文',
               UNREVIEWED='补充资料尚未核对，不能据此扩大判断范围',
               NO_FX='缺少同一时点的国际金价和汇率，不能分解价差',
               NO_BOND='未能唯一匹配转债，请在问题里提供转债简称或完整代码',
               NO_COUPON='尚未核实适用计息期的票面利率',
               NO_BOND_PAIR='可核对的首末报价不完整，未计算区间价格涨跌幅',
               NO_CASHFLOWS='缺少债券两端全价或期间现金流，不能推断持有回报',
               NO_SETTLEMENT='缺少发行人可用资金或到期安排，无法判断偿付压力')
_locks = [Lock() for _ in range(37)]


def fetch(api, params, fields):
    token = os.environ.get('TUSHARE_TOKEN')
    if not token:
        return 'NO_KEY', []
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.post('https://api.tushare.pro', timeout=(6, 16), allow_redirects=False,
                                    json=dict(api_name=api, params=params, fields=fields, token=token))
            if response.status_code == 429:
                return 'RATE_LIMIT', []
            response.raise_for_status()
            packet = response.json()
            if packet['code'] != 0:
                reason = 'DENIED' if packet['code'] in (40203, 2002) else 'BAD_QUERY'
                if any(x in str(packet.get('msg')) for x in ('频率', '每分钟', '每小时', '访问次数')):
                    reason = 'RATE_LIMIT'
                return reason, []
            data = packet['data']
            rows = [dict(zip(data['fields'], row, strict=True)) for row in data['items']]
            return ('OK' if rows else 'EMPTY'), rows
        except requests.Timeout:
            return 'TIMEOUT', []
        except (ValueError, KeyError, TypeError):
            return 'INVALID', []
        except requests.RequestException:
            return 'NETWORK', []


class Market:
    def __init__(self, path, study, state, *, sender=fetch, stopped=lambda: False):
        self.path, self.study, self.state = path, study, state
        self.sender, self.stopped = sender, stopped
        self.lock = Lock()
        self.calls = state.setdefault('calls', [])
        self.denied = {c['api'] for c in self.calls if c['status'] == 'DENIED'}

    def read(self, api, params, fields, node):
        scope = self.study
        requested=fields
        if api in METRICS:
            # A later node often needs one column from an already archived wider row.
            columns=set(fields.split(','))
            fields=next((c['fields'] for c in self.calls if c['status']=='OK' and c['api']==api
                         and c.get('params')==params and columns.issubset(c['fields'].split(','))),fields)
        req = dict(api=api, params=params, fields=fields, version=INDEX)
        # Only public identifiers are shared between tasks. Financial snapshots stay with their mandate.
        directory = api == 'stock_basic'
        key = stable_sha256([req, 'listed-cn' if directory else scope])
        folder = self.path.parent / 'catalog' if directory and self.sender is fetch else self.path / 'data'
        target = folder / ((date_key() if directory else '') + key + '.json')
        start = time.monotonic()
        with _locks[int(key[:8], 16) % len(_locks)]:
            hit = False
            with self.lock:
                if scope['sourceMode'] != 'public':
                    return dict(status='LOCAL', rows=[])
                if self.stopped():
                    return dict(status='STOP', rows=[])
                if api in self.denied:
                    return dict(status='DENIED', rows=[])
                prior=next((x for x in self.calls if x.get('api')==api and x.get('params')==params
                            and x.get('fields')==fields and x['status'] in ('NETWORK','TIMEOUT','RATE_LIMIT','INVALID')),None)
                if prior:
                    return dict(status=prior['status'],rows=[])
                if target.is_file():
                    saved = json.loads(target.read_text('utf-8'))
                    hit = saved['request'] == req and stable_sha256(saved['rows']) == saved['sha256']
                if not hit and sum(not c['cached'] for c in self.calls) >= scope['discovery']['maximumRequests']:
                    return dict(status='LIMIT', rows=[])
                event = dict(**req, node=node, cached=hit, status='READING')
                if requested!=fields:
                    event['requestedFields']=requested
                self.calls.append(event)
            if not hit:
                try:
                    status, rows = self.sender(api, params, fields)
                except (OSError,requests.RequestException):
                    status,rows='NETWORK',[]
                if status == 'DENIED':
                    self.denied.add(api)
                if len(rows) > scope['discovery']['maximumRows']:
                    status, rows = 'LIMIT', []
                saved = dict(request=req, rows=rows, sha256=stable_sha256(rows), status=status,
                             obtained=datetime.now(timezone.utc).isoformat())
                if status in ('OK', 'EMPTY'):
                    atomic_artifact(target, json_text(saved))
            event.update(status=saved['status'], count=len(saved['rows']), obtained=saved['obtained'],
                         sha256=saved['sha256'], milliseconds=round(1000*(time.monotonic()-start)))
            return saved

    def directory(self):
        return self.read('stock_basic', {'list_status':'L'}, KEYS['stock_basic'], 'scope')

    def prepare(self, api, ts_code, fields, period=None, **kw):
        """Resolve a query to the exact permitted fields and period before executing it."""
        approved = {s['code'] for s in self.state['resolution']['companies']}
        if ts_code not in approved:
            raise ValueError('WRONG_SCOPE')
        if api not in METRICS:
            raise ValueError('UNSUPPORTED')
        names = set(fields.replace(' ', '').split(',') if isinstance(fields, str) else fields)
        metrics = sorted(names & METRICS[api].keys())
        if not metrics or names - set(KEYS[api].split(',')) - set(metrics):
            raise ValueError('BAD_QUERY')
        params = dict(ts_code=ts_code)
        timing = self.study['time']
        if api in STATEMENTS or api == 'fina_mainbz':
            window=timing.get('statements')
            allowed = (set(window['periods']+window['comparables']) if window else
                       {str(y-offset)+'1231' for y in timing['fiscalYears'] for offset in (0, 1)})
            if period is None and window and len(window['periods'])==1:
                period=window['periods'][0]
            period = str(period)
            if len(period) == 4:
                period += window['periods'][0][4:] if window else '1231'
            if period not in allowed or period > self.study['asOf'].replace('-', ''):
                raise ValueError('WRONG_SCOPE')
            params.update(period=period)
            if api in STATEMENTS:
                report_type='2' if window and window['basis']=='单季' and api!='balancesheet' else '1'
                if str(kw.pop('report_type',report_type))!=report_type:
                    raise ValueError('WRONG_SCOPE')
                params.update(report_type=report_type)
            else:
                if window and window['basis']=='单季':
                    raise ValueError('WRONG_SCOPE')
                params['type'] = kw.pop('type', 'P')
                if params['type'] not in ('P','D','I'):
                    raise ValueError('BAD_QUERY')
        elif api == 'daily':
            low = timing.get('start','').replace('-','')
            high = timing.get('end','').replace('-','')
            day = kw.pop('trade_date', None) or period
            start, end = (day,day) if day else (kw.pop('start_date', low), kw.pop('end_date', high))
            if not low or not low <= start <= end <= high:
                raise ValueError('WRONG_SCOPE')
            for d in (start,end):
                datetime.strptime(d, '%Y%m%d')
            params.update(start_date=start, end_date=end)
        else:
            params['is_new'] = kw.pop('is_new', 'Y')
            if params['is_new'] != 'Y' or self.study['historical']:
                raise ValueError('UNDATED')
        if kw:
            raise ValueError('BAD_QUERY')
        fields = ','.join(dict.fromkeys(KEYS[api].split(',') + metrics))
        return (api, params, fields, metrics)

    def execute(self, prepared, node, *, annual_periods=None):
        api, params, fields, metrics = prepared
        data = self.read(api, params, fields, node)
        if data['status'] != 'OK':
            return [], [data['status']]
        selected, issues = {}, []
        cutoff = self.study['asOf'].replace('-', '')
        for pos, row in enumerate(data['rows']):
            if annual_periods and row.get('end_date') not in annual_periods:
                continue
            issue = reject(api, row, params, cutoff, self.study['historical'])
            if issue:
                issues.append(issue)
                continue
            period = row.get('end_date') or row.get('trade_date') or row.get('in_date')
            label = row.get('bz_item') or ''
            version = max(row.get('ann_date') or '', row.get('f_ann_date') or '')
            key = (period, label)
            if key in selected:
                old_date, _, old = selected[key]
                if version < old_date or row == old:
                    continue
                if version == old_date:
                    # Some issuers have both flags on the same publication. A flag alone
                    # does not change the cells requested by this node.
                    if old and all(row.get(k)==old.get(k) for k in row.keys()|old.keys() if k!='update_flag'):
                        if str(row.get('update_flag'))=='1':
                            selected[key]=version,pos,row
                        continue
                    issues.append('CONFLICT')
                    selected[key] = version, pos, None
                    continue
            selected[key] = version, pos, row
        proofs = []
        for (period, label), (version, pos, row) in sorted(selected.items()):
            if not row:
                continue
            for field in metrics:
                raw = row.get(field)
                if raw is None or (field != 'l3_name' and not isinstance(raw, (float, int))):
                    issues.append('EMPTY')
                    continue
                unit = {'vol':'手', 'amount':'千元', 'l3_name':''}.get(field, '元')
                kind = '合计' if label in ('产品','合计','小计','总计','地区','行业') or label.endswith(('合计','小计')) else (
                    '其他业务' if label == '其他业务' else '明细')
                proof = dict(api=api, params=params, field=field, label=METRICS[api][field], company=params['ts_code'],
                             period=period, value=str(raw), unit=unit, versionDate=version,
                             rowKey={k:row.get(k) for k in KEYS[api].split(',')}, row=pos,
                             sha256=data['sha256'], obtained=data['obtained'], version=INDEX)
                if label:
                    proof.update(item=label, group=kind, category=params['type'])
                if api in (*STATEMENTS,'fina_mainbz') and self.study['time'].get('statements'):
                    proof['basis']='期末' if api=='balancesheet' else self.study['time']['statements']['basis']
                    if proof['basis']!='期末':
                        proof['label']=proof['basis']+proof['label']
                proofs.append(proof)
        return proofs, list(dict.fromkeys(issues))


def date_key():
    return datetime.now().strftime('%Y%m%d-')


def reject(api, row, p, cutoff, historical):
    if row.get('ts_code') != p['ts_code'] or ('period' in p and row.get('end_date') != p['period']):
        return 'WRONG_SCOPE'
    if api in STATEMENTS:
        if str(row.get('report_type')) != p.get('report_type','1'):
            return 'WRONG_SCOPE'
        dates = [d for d in (row.get('ann_date'), row.get('f_ann_date')) if d]
        if not dates or any(not isinstance(d, str) or len(d) != 8 or not d.isdigit() for d in dates):
            return 'UNDATED'
        try:
            for d in dates:
                datetime.strptime(d,'%Y%m%d')
        except ValueError:
            return 'UNDATED'
        if min(dates) < row['end_date']:
            return 'WRONG_SCOPE'
        if max(dates) > cutoff:
            return 'LATE'
    if api == 'daily' and not p['start_date'] <= str(row.get('trade_date')) <= p['end_date']:
        return 'WRONG_SCOPE'
    if api == 'fina_mainbz':
        if row.get('bz_code') != p['type'] or row.get('curr_type') not in ('CNY','人民币') or not row.get('bz_item'):
            return 'WRONG_SCOPE'
        if historical:
            return 'UNDATED'
    if api == 'index_member_all' and (not row.get('in_date') or row['in_date'] > cutoff or
                                      row.get('out_date') and row['out_date'] <= cutoff):
        return 'WRONG_SCOPE'
