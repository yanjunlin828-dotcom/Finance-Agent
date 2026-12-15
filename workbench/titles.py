"""Short display names only. The original question always identifies the research brief."""
import re

_TOPICS = (
    (r'分产品|产品.{0,8}(?:营收|收入)', '分产品收入'),
    (r'主营|产品|做什么|干什么|业务', '主营业务'),
    (r'净利|利润|盈利', '盈利'),
    (r'收入|营收', '营收'),
    (r'现金|回款', '现金流'),
    (r'竞争|对手|同行', '竞争格局'),
    (r'股价|收盘价|涨跌幅|回报', '股价表现'),
    (r'汇率', '汇率'),
)


def suggested_title(value):
    if not isinstance(value, str):
        return ''
    value = ' '.join(value.split()).strip('《》“” 。？?')
    if not 4 <= len(value) <= 32 or re.search(r'[{}<>：\n]|https?://|暴涨|暴跌|买入|卖出', value):
        return ''
    return value


def short_title(question):
    text = re.sub(r'^(?:请|能否|可以|帮我|为我|分析一下|研究一下|看看|关于|\s)+', '', question.strip())
    text = re.split(r'[？?。！!]', text, 1)[0].strip() or question.strip()
    subject = re.split(r'\s*(?:20\d{2}|去年|今年|最近|过去|[近这][几一二两三\d]|是[做干什一]|'
                       r'的?(?:主要|主营|盈利|股价|营收|利润|竞争|分产品)|[，,])', text, 1)[0].rstrip(' 的')
    years = list(dict.fromkeys(re.findall(r'(?<!\d)20\d{2}(?!\d)', text)))
    dates = '–'.join(years[:2])+' 年' if years else ''
    if not dates and (relative := re.search(r'去年|今年|(?:最近|过去|近|这)[几一二两三\d]+[年月]', text)):
        dates = relative[0]
    topics = [label for pattern,label in _TOPICS if re.search(pattern,text)]
    if '分产品收入' in topics:
        topics = ['分产品收入']+[t for t in topics if t not in ('分产品收入','主营业务','营收')]
    if '竞争格局' in topics and '主营业务' in topics:
        topics = ['业务','竞争格局']
    if subject and len(subject) <= 14 and subject != text and topics:
        title = ' '.join(filter(None,[subject,dates,'与'.join(topics[:2])]))
        if len(title) <= 32:
            return title
    compact = re.sub(r'(情况|表现)?(如何|怎么样|有哪些|是什么|了吗|吗|呢)$','', text)
    return (compact[:27]+'…' if len(compact)>28 else compact) or '研究记录'
