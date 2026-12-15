"""Short, versioned research guidance. Selection never grants access to a source."""
import re

VERSION=4
GENERAL={
    'compare':'比较时先对齐对象、时间与分母，再看总量和分布。检查换基准、剔除异常项后是否仍成立。',
    'explain':'先核对变化，再找能区分竞争解释的证据。区分可复算的构成变化和外部原因。判断预期是否合理时，先核对证据覆盖的样本、时期和口径。',
    'outlook':'区分历史事实和展望。按预测期寻找新条件与反证。分别评估方向、幅度和相对变化的把握，不能用对方向的信心替代对幅度的把握。缺少校准依据不报概率。'
}
# Names correspond to the product's research-method catalogue. Keep tools in the permissioned catalogue.
DOMAIN={
    'statements':('利润|盈利|现金流|营收|财报|收入|毛利','区分归母与合并、单季与累计。利润与经营现金流背离时查营运资本和一次性损益，核对各项能解释多少差额。应收增加不等于坏账，结合账龄、期后回款等判断。基数非正只列差额。'),
    'products':('产品|主营|收入构成|业务','按同口径产品明细对比，合计不能再加明细。收入不能替代产品用途，分类变化查附注。'),
    'returns':('回报|分红|复权|涨跌|股价|收盘','用实际交易日。未复权价格、复权价格、现金分配和含息回报分开，避免重复计息。'),
    'valuation':('估值|市盈|市净|贵不贵','区分盈利、估值倍数和同期基准。亏损时不套市盈率，市场预期只取当时可见资料。'),
    'credit':('偿付|违约|偿债|还本|兑付','按到期和回售日对齐发行人可用资金、受限资金、现金流和已确认融资。静态缺口不能证明违约。'),
    'curve':('利率|国债|利差|收益率曲线|债券|转债','同期限比较首末收益率，再看长短端是否分化。信用利差需要匹配期限和币种的基准。到期收益率变化不等于持有回报。'),
    'macro':('宏观|通胀|物价|CPI|PMI|经济增长|利率|国债','实际需求与价格压力分开核查。制造业调查只覆盖对应样本，不能替代全社会消费和投资。区分价格水平与涨幅的变化。按发布日期判断当时可知信息。同步变化不能证明因果。'),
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
逐个分支判断。若两项条件可能给出相反答案、依据不同、各自能改变上级判断，首轮就分开，确保一项缺失不妨碍另一项成立。标题用中性问句，不预设方向。相同口径的多期数值、取数和计算过程留在同一个判断里。
例如 root 下有现象和解释，解释下有相互独立的前提 a、b。a、b 的 parent 填解释的 id，取证动作绑到 a、b。用本题具体问题替代这些示意名称。若展望依赖前面的解释，把综合展望放在母题，避免另挂一个没有依据的预测叶子。
每个解释写出可观察的反证 weakens，以及它如何影响上级判断 impact。按先父后子输出 nodes，示意
{"id":"cause","parent":"root","title":"能通过资料区分的具体判断？","check":"核对口径和预期差异","weakens":"什么结果会削弱这一解释","impact":"改变哪个判断"}。
首轮同时提出有用的取证动作。关键维度须落实为动作或说明缺什么，切勿挂许多空节点。不同判断的动作合批给出，共用原始材料只取一次。
每个动作须在 actions 中写 op 和 node，或在节点的 needs 中提供带 op 的动作，二选一。先用主资料核实变化与分布，只有看到实际差异才能判断是否相关的解释及辅助材料留到分析轮再选。未发现对应现象前不挂猜测性分支。
证据足够就收束。优先查会改变答案且能查到的内容。找不到就给对应节点 gap，已知部分继续写。无需为树的深度新增问题。"""
INVESTIGATE="""逐个检查 investigation.inspect 的新发现，含原文和已采纳的子判断。用最有力的依据对照 weakens，判断哪些差异仍未解释。无需输出思考过程。
同一判断能用现有资料解释时，直接在 conclude 中对照，注明支持和限制。只缺数字或计算就在原 node 补，已有资料先复核，不新建取数节点。
若差异引出了能独立检验、会改变上级判断的解释，优先选能区分不同解释、渠道可用、成本低的一项。用 nodes 新增具体追问，填原分支 parent、触发差异 reason、已见证据 basedOn 数组、核实办法 check、反证 weakens 和影响 impact。同时提交针对性动作，next=review。已有疑点沿用原编号。
unreadMaterials 是还没尝试过的文件号。canRead 和 canSearch 仅表示剩余轮次可容纳取回后复核、或先搜索再打开后复核，实际按已授权目录执行。没有可靠来源或轮次不足就把缺口和影响写到对应节点，保留已核实的事实，继续完成其他判断。"""
WEIGH="""在实际汇总每个解释和母题时，先说可核实的变化和范围，再权衡最有力的解释、竞争解释及各自反证。把 childResults 里的限制、weakens 和 impact 与实际观察对照。只有伴随变化时说相符，不把假设当作已经发生的原因。若用户问预期是否合理，分别说哪些证据能支持、哪些不能外推，以及什么观察会改变判断。只有一项解释缺材料时限定该项，保留其余判断。"""
FORECAST="""展望必须连接过去和预测期。优先复用历史对照，区分影响整体的因素与能解释相对强弱的因素。若预测相对走势反转，说明新条件、支持和反对的证据、什么现象会推翻判断。只有历史水平或变动时，把反转写成有前提的情景，不将其作为更可能的方向。
若题目要求比较未来强弱、利差或相对方向，在汇总的 conclude 中将这部分单列为 relative。text 写已知事实、解释和各自的方向与把握；另填 "relative":{"view":"有依据时的相对判断及权衡","basis":["S编号"],"scenario":"若什么条件出现会怎样，什么会推翻判断"}。basis 只选本次 refs 中能区分两者的额外依据。无此依据时 view 留空、basis 用空数组，只写条件情景。不要把相对预测再写入 text。"""
CURVE_OUTLOOK="""长减短的利差变化等于长端变动减短端变动。curveHistory 若存在，仅表示同一窗口的历史变化，引用原始编号。先比较过去两端谁变化更大，再判断预测期需要哪些条件才能延续或反转。区分政策取向、实际资金价格、供需及可比历史区间。优先检验能区分两端的条件，单个时点利差小不能证明将反转。"""
REVIEW="""先处理 agenda 里的新证据、冲突和可汇总节点。必要时可在一批 actions 内从叶到根依次 conclude。
父节点和母题的每个 conclude 都必须填写非空 refs。synthesis 按父节点列出可选依据 available 和待完成的子节点 awaiting。先逐个核对这些子节点，再从本轮子判断选定的 refs 和已有 childResults 的 adopted 里，选取实际支持父判断的编号。不能复制整张清单。只缺依据的分支用 gap。selectAgain 表示上次选引失败，依据已有子结论修正该节点，不重查原文。
等待子项时先核对父级已有的总表。可对照同级已核对表格或时间序列的数字。补查节点须写 basedOn。需要在独立分支引用同一证据可用 {"op":"reuse","node":"n","refs":["S1"]}。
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
        if 'explain' in methods:
            guide+='\n'+INVESTIGATE+'\n'+WEIGH
        if 'outlook' in methods:
            guide+='\n'+FORECAST
            if 'curve' in methods:
                guide+='\n'+CURVE_OUTLOOK
    return guide
