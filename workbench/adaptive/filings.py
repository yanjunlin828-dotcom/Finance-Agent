"""Small cross-task catalogue of verified public CNINFO annual reports only."""
from hashlib import sha256
import re
from uuid import uuid4

from integrations.chatgpt_subscription.contracts import read_json, write_json


def directory(root):
    return root/'storage/workbench_adaptive/filings'


def register(root, company, doc, blob, pages, as_of):
    digest=sha256(blob).hexdigest()
    if (digest!=doc['sha256'] or company['code']!=doc['ts_code'] or
            not re.fullmatch(r'https://static\.cninfo\.com\.cn/finalpage/\d{4}-\d\d-\d\d/\d+\.(?i:pdf)',doc['source_url'])):
        raise ValueError('UNVERIFIED')
    base=directory(root)
    base.mkdir(parents=True,exist_ok=True)
    pdf=base/(digest+'.pdf')
    if not pdf.exists() or sha256(pdf.read_bytes()).hexdigest()!=digest:
        temporary=pdf.with_suffix('.'+uuid4().hex+'.tmp')
        temporary.write_bytes(blob)
        temporary.replace(pdf)
    index=base/(digest+'.pages.json')
    write_json(index,{str(k):v for k,v in pages.items()})
    # Publish metadata last. Do not copy questions, credentials or task records.
    restated=any('调整前' in pages[i] and '调整后' in pages[i] for i in sorted(pages)[:30])
    write_json(base/(digest+'.meta.json'),dict(name=company['name'],issuer=company['issuer'],
               checkedThrough=as_of,manifest=doc,restated=restated,indexHash=sha256(index.read_bytes()).hexdigest()))


def available(root, as_of):
    base=directory(root)
    for path in base.glob('*.meta.json'):
        try:
            item=read_json(path)
            doc=item['manifest']
            digest=doc['sha256']
            if (re.fullmatch('[a-f0-9]{64}',digest) and path.name==digest+'.meta.json'
                    and doc['published_on'][:10]<=as_of and (base/(digest+'.pdf')).is_file()):
                yield dict(item,id=doc['ts_code'],year=int(doc['reporting_period']),name=item['name'])
        except (OSError,KeyError,TypeError,ValueError):
            continue


def companies(registered, entries):
    rows={row['id']:dict(row) for row in registered}
    for item in entries:
        code=item['id']
        row=rows.setdefault(code,dict(id=code,name=item['name'],aliases=[item.get('issuer')]))
        row['localYears']=sorted(set(row.get('localYears',()))|{item['year']})
    return list(rows.values())


def read(root, entry, parse):
    base=directory(root)
    digest=entry['manifest']['sha256']
    blob=(base/(digest+'.pdf')).read_bytes()
    if sha256(blob).hexdigest()!=digest:
        raise ValueError('UNVERIFIED')
    index=base/(digest+'.pages.json')
    if index.exists() and sha256(index.read_bytes()).hexdigest()==entry['indexHash']:
        return {int(k):v for k,v in read_json(index).items()}
    pages=parse(blob)
    write_json(index,{str(k):v for k,v in pages.items()})
    return pages
