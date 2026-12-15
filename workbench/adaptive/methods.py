"""Short, versioned research guidance. Selection never grants access to a source."""
import re

VERSION=2
GENERAL={
    'compare':'比较时先对齐对象、时间与分母，再看总量和分布。检查换基准、剔除异常项后是否仍成立。',
    'explain':'针对变化先提出能相互区分的解释。给每种解释写明能削弱它的观察，先查区分度高的数据。把可复算的构成变化与未经验证的外部原因分开。',
    'outlook':'区分历史事实和展望。找支持与反对方向的不同证据。交付基准情景、反向情景和会改变判断的条件。缺少校准依据不报概率。'
}
# Names correspond to the product's research-method catalogue. Keep tools in the permissioned catalogue.
DOMAIN={
    'statements':('利润|盈利|现金流|营收|财报|收入|毛利','区分归母与合并、单季与累计。利润与经营现金流背离时查营运资本和一次性损益。基数非正只列差额。'),
    'products':('产品|主营|收入构成|业务','按同口径产品明细对比，合计不能再加明细。收入不能替代产品用途，分类变化查附注。'),
    'returns':('回报|分红|复权|涨跌|股价|收盘','用实际交易日。未复权价格、复权价格、现金分配和含息回报分开，避免重复计息。'),
    'valuation':('估值|市盈|市净|贵不贵','区分盈利、估值倍数和同期基准。亏损时不套市盈率，市场预期只取当时可见资料。'),
    'credit':('偿付|违约|偿债|还本|兑付','按到期和回售日对齐发行人可用资金、受限资金、现金流和已确认融资。静态缺口不能证明违约。'),
    'curve':('利率|国债|利差|收益率曲线|债券|转债','同期限比较首末收益率，再看长短端是否分化。信用利差需要匹配期限和币种的基准。到期收益率变化不等于持有回报。'),
    'macro':('宏观|通胀|物价|CPI|PMI|经济增长|利率|国债','实际需求与价格压力是不同判断。涉及两者时在基本面下分开查订单与物价，多期比较后汇总它们是否相互印证。按发布日期判断当时可知信息。同步变化不能证明因果。'),
    'fx':('汇率|币种|美元|人民币计价','对齐同一资产、共同交易日和报价方向，拆分标的与汇率作用，保留交互项。'),
    'tracking':('黄金|金价|基金|期货|ETF','先分现货、期货、基金和基准。核对净值、交易价和换月，跟踪偏差不能全部归于费用。'),
    'industry':('竞争|同行|对手|行业|板块','先核实可比范围，再看合计、中位数和贡献集中度。分类仅是线索，不能单独证明直接竞争关系。'),
    'event':('事件|发布后|公布后|公告后|政策影响','按公开时间重建先后顺序，对照同期基准和其他事件。只有同期变动时保留其他解释。')
}
EXPLAIN=re.compile('为什么|怎么回事|为何|怎么会|原因|归因|如何解释|解释|驱动|影响|反映了什么|反映怎样|是否合理|合理吗|背离|拖累|贡献|各方面|表现怎么样|表现咋样|质量如何|是否持续|能否持续|怎么分析|深入分析')
OUTLOOK=re.compile('大概率|展望|未来|接下来|后续|预测|会不会|可能性|如果|假如|情景|前景|可持续')
COMPARE=re.compile('比较|对比|同比|环比|相比|变化|差距|走势|增长|下降|下滑|上升|降低|提高|增加|涨跌|哪家|差异|改善|还是')
RATIO=re.compile('率|比例|比重|占比|平均|均值|单价|人均')


def select(study,state):
    """Refresh only with the current questions. Quoted documents cannot select methods."""
    q=study['question']
    r=state['resolution']
    active=' '.join(n['title'] for n in state['nodes'].values() if not n['adopted'] and not n.get('gap'))
    text=q+' '+active
    rate=r.get('rate',{})
    forecast=rate.get('forecast',bool(OUTLOOK.search(q)))
    explain=bool(EXPLAIN.search(text) or forecast)
    compare=bool(COMPARE.search(text) or explain or r['kind']=='INDUSTRY')
    used={}
    for name,applies in [('compare',compare),('explain',explain),('outlook',forecast)]:
        if applies:
            used[name]=GENERAL[name]
    if explain and r['kind']=='GENERAL' and study.get('materials') and RATIO.search(text):
        used['mix']='首轮先读总表和分组明细，保留两期分子、分母和总体比率，核对分组能否加回总体。比较构成占比与组内表现。拿到结果后再针对实际变化方向补子节点、读取相关的下一层资料。只有两期总体百分比时，用 compute 做差，说明变化了多少个百分点，以及缺哪些明细。'
    if r['kind']=='BOND' and rate.get('terms'):
        text+=' 国债'
    if r['kind']=='GENERAL' and study.get('materials') and re.search('指南|版本|修订|条款|政策',text):
        used['versions']='对齐文件版本、生效时间、适用人群和例外条款，区分文字调整和实质改变。'
    for name,(pattern,guide) in DOMAIN.items():
        if (r['kind']!='GENERAL' or name=='event') and re.search(pattern,text,re.I):
            if name=='macro' and not explain and not re.search('通胀|CPI|PMI|宏观|物价',text,re.I):
                continue
            used[name]=guide
    return used


DIRECT='事实查询直接取材和回答。只需要一个数字时不扩展背景分析。'
RESEARCH="""复杂题用一棵树，母题给出总判断。先想清哪些证据会改变结论，再从母题拆到解释，再把需要独立核对的前提放在该解释下面。不能只把原问分句列成兄弟节点。
如果一个分支包含可独立成立或相互矛盾的条件，首轮就继续拆到能分别判断的子问题。标题用中性问句，不预设方向。相同口径的多期数值、取数和计算过程留在同一个判断里。
例如 root 下有现象和解释，解释下有相互独立的前提 a、b。a、b 的 parent 填解释的 id，取证动作绑到 a、b。用本题具体问题替代这些示意名称。若展望依赖前面的解释，把综合展望放在母题，避免另挂一个没有依据的预测叶子。
每个解释写出可观察的反证 weakens，以及它如何影响上级判断 impact。按先父后子输出 nodes，示意
{"id":"cause","parent":"root","title":"能通过资料区分的具体判断？","check":"核对口径和预期差异","weakens":"什么结果会削弱这一解释","impact":"改变哪个判断"}。
首轮同时提出有用的取证动作。关键维度须落实为动作或说明缺什么，切勿挂许多空节点。不同判断的动作合批给出，共用原始材料只取一次。
每个动作须在 actions 中写 op 和 node，或在节点的 needs 中提供带 op 的动作，二选一。先核实最关键的差异，后续调查随结果展开，不提前穷举全部材料。
发现矛盾、关键差异或替代解释时，在同一轮用 nodes 增加追问，写 parent、reason 和 basedOn（触发它的 S 编号），同时在 actions 提交针对性动作。
证据足够就收束。优先查会改变答案且能查到的内容。找不到就给对应节点 gap，已知部分继续写。无需为树的深度新增问题。"""
REVIEW="""先处理 agenda 里的新证据、冲突和可汇总节点。必要时可在一批 actions 内从叶到根依次 conclude。
等待子项时父级 refs 中的汇总数仍可核对，先对照 facts，勿误报缺项。使用 childResults 的结论、限制和 adopted 编号即可汇总，不重查原文。可直接引用父级总表和同级已核对表格或时间序列的数字。父级只继承逐级已采纳的子判断及引用，补查节点须写 basedOn。需要在独立分支引用同一证据可用 {"op":"reuse","node":"n","refs":["S1"]}。
同一父问题下重复的两个叶问题可用 {"op":"merge","node":"保留的节点","from":"合并的节点"}。已有问题保留原 id。
compute 只允许函数内一行 return 返回单个四则运算结果。禁用赋值、循环、列表和字典。已有计算结果直接引用编号，不重算。新取得的材料先看结果再判断。完成各分支后，用子判断说明支持和反对的因素如何权衡。可在本轮继续 conclude 父节点和母题。依赖尚未满足时 next=review，完成可答的汇总后 next=write。"""


# Fallback for a compound leaf. Split independent tests, never dates, tickers or individual cells.
CHECKS={
    'prices':('物价低迷是短期扰动还是持续现象？','对照多期居民消费价格同比和发布日期。','区分暂时的价格波动与持续的通胀压力。'),
    'demand':('新订单和生产景气度是否指向相同的需求变化？','比较新订单与制造业景气度的变化和持续性。','检验需求变化能否支持对经济的判断。'),
    'profit':('利润的变化与经营表现是否一致？','按相同利润口径比较可比期间。','判断账面盈利的方向和幅度。'),
    'cash':('经营现金流能否印证盈利变化？','比较可比期间的经营现金流量净额。','判断盈利是否有经营现金流支持。'),
}


def separate_checks(nodes,actions):
    """Route already requested evidence to independent premises before executing it."""
    parents={n.get('parent') for n in nodes.values()}
    groups={}
    for action in actions:
        key=str(action.get('node',''))
        if key not in nodes or key in parents or action.get('op') not in ('series','query'):
            continue
        api=str(action.get('api',''))
        fields=str(action.get('fields',''))
        test={'cn_cpi':'prices','cn_pmi':'demand'}.get(api)
        if api=='income' and 'n_income' in fields:
            test='profit'
        if api=='cashflow' and 'n_cashflow_act' in fields:
            test='cash'
        if test:
            groups.setdefault(key,{}).setdefault(test,[]).append(action)
    for parent,tests in groups.items():
        for pair in [('prices','demand'),('profit','cash')]:
            if not all(t in tests for t in pair) or len(nodes)+2>16:
                continue
            for test in pair:
                key=f'check_{test}_{len(nodes)}'
                while key in nodes:
                    key+='_'
                title,check,impact=CHECKS[test]
                nodes[key]=dict(parent=parent,title=title,check=check,impact=impact,position=len(nodes),
                                introduced=1,refs=[],issues=[],conclusion='',adopted=[])
                for action in tests[test]:
                    action['node']=key


def instruction(methods,role):
    guide=RESEARCH if 'explain' in methods else DIRECT
    if role=='ANALYSIS':
        guide+='\n'+REVIEW
    return guide
