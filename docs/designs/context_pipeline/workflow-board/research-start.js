(() => {
  'use strict';
  const normalize = text => text.normalize('NFKC').toLowerCase().replace(/\s+/g, ' ');

  // Search the whole library, then bind only matches to this task's grant.
  function discover(settings, text, localOnly = false) {
    const query = normalize(text);
    const codes = query.match(/(?<![\d.])\d{6}(?:\.(?:sz|sh|bj))?(?!\d|\.\d|\s*[元股万亿%])/g) || [];
    const matches = (row, code) => normalize(row.id) === code || row.id.split('.')[0] === code;
    const unknown = codes.find(code => !settings.companies.some(row => matches(row, code)));
    if (unknown) return {companies:[], error:'资料库暂未收录 ' + unknown.toUpperCase() + '，请查看当前覆盖的公司。'};
    let companies = settings.companies.filter(row =>
      codes.some(code => matches(row, code)) ||
      [row.name, ...(row.aliases || [])].some(name => name && query.includes(normalize(name))));
    if (!companies.length) {
      const groups = (settings.groups || []).filter(g => g.terms.some(term => query.includes(normalize(term))));
      companies = settings.companies.filter(c => groups.some(g => g.companies.includes(c.id)));
    }
    if (!companies.length) return {companies, error:'请在问题中写出公司名、股票代码或已收录的行业。'};
    if (companies.length > 3) return {companies, error:'一次最多研究三家公司，请缩小问题范围。'};
    if (localOnly && companies.some(c => c.publicOnly || !c.localYears?.length)) {
      return {companies, error:'本地资料未覆盖所问公司，请在资料库中取消“仅用本地资料”。'};
    }
    return {companies};
  }

  async function readFiles(files, dates, authorized) {
    if (!files.length) return {};
    if (!authorized) throw new Error('请在资料库中确认允许本题使用所选文件。');
    if (files.length>6 || files.reduce((sum,f)=>sum+f.size,0)>256*1024)
      throw new Error('最多选择 6 个文件，合计不超过 256 KB。');
    const contents=[], materials=[];
    for (const [index,file] of files.entries()) {
      if (!/\.(csv|tsv|txt|md)$/i.test(file.name)) throw new Error('请选择 CSV、TSV、TXT 或 Markdown 文件。');
      const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
      if (!text.trim() || text.includes('\0')) throw new Error('请检查文件是否为非空的 UTF-8 文本。');
      const bytes=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text));
      const sha256=Array.from(new Uint8Array(bytes),b=>b.toString(16).padStart(2,'0')).join('');
      contents.push(text);
      materials.push({name:file.name,sha256,publishedOn:dates[index] || ''});
    }
    return {contents,materials};
  }

  function prepare(settings, text, localOnly = false, materials = []) {
    const question = text.trim();
    if (question.length < 2) return {error:'请先写下你想研究的问题。'};
    const terms = settings.candidateSubscription?.fastTerms;
    if (!terms) return {error:'本机暂时无法使用订阅 Fast 档，请检查启动方式和模型目录。'};
    if (settings.discovery?.version === 3) {
      const scope = {question, sourceMode:localOnly ? 'local' : 'public', discovery:settings.discovery};
      if (materials.length) Object.assign(scope,{materials,shareMaterials:true});
      return {payload:{mode:'adaptive', ...scope,
        grant:{...terms, scopeVersion:3, scope, confirmed:true}}};
    }
    const {companies, error} = discover(settings, question, localOnly);
    if (error) return {error};
    const scope = {question, companies:companies.map(row => row.id), years:settings.years,
      asOf:settings.asOf, sourceMode:localOnly ? 'local' : 'public'};
    const payload = {mode:'candidate-subscription', ...scope,
      grant:{...terms, scope, confirmed:true}};
    return {companies, payload};
  }
  function needsRefresh(settings, now = new Date()) {
    const stamp = settings.discovery?.createdOn;
    if (!stamp) return false;
    const local = [now.getFullYear(), now.getMonth()+1, now.getDate()].map(n=>String(n).padStart(2,'0')).join('-');
    return stamp !== local;
  }

  function pendingId(stored, payload) {
    if (!stored?.id) return;
    if (stored.bodyKey === JSON.stringify(payload)) return stored.id;
    // A new day must not turn an unacknowledged submission into a second paid task.
    try {
      const previous=JSON.parse(stored.bodyKey);
      if (payload.mode==='adaptive' && previous.mode===payload.mode &&
          previous.question===payload.question && previous.sourceMode===payload.sourceMode &&
          JSON.stringify(previous.materials)===JSON.stringify(payload.materials)) return stored.id;
    } catch {}
  }
  window.ResearchStart = {discover, prepare, needsRefresh, pendingId, readFiles};
})();
