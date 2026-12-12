/* All research movements use the replay clock. Reading controls run independently. */
(() => {
  'use strict';
  if (['127.0.0.1', 'localhost'].includes(location.hostname) && location.protocol === 'http:') {
    const archive = document.querySelector('.mast-end .archive-link');
    if (archive) {
      const research = document.createElement('a');
      research.className = 'archive-link';
      research.href = '/research';
      research.textContent = '研究白板';
      archive.before(research);
    }
  }
  const { question, duration, blocked, nodes, byId, status, turns, phases, answers, revenue, moments, at } = window.DemoTree;
  const element = id => document.getElementById(id);
  const tree = element('tree');
  const scroller = element('tree-scroll');
  const detail = element('detail');
  const inspector = element('inspector');
  const input = element('question-input');
  const progress = element('progress');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const mobile = matchMedia('(max-width: 767px)');
  const refs = new Map();
  const collapsed = new Map();
  const movements = new Set();
  const readingMovements = new Set();
  const layoutMoves = new Set();
  const modalBackground = new Map();
  const easing = 'cubic-bezier(.22,1,.36,1)';
  const settle = 'cubic-bezier(.40,.02,.23,1)';
  let waitingMark = null;
  let started = false, playing = false, following = true, source = false;
  let time = 0, priorFrame = 0, frame = 0, nextMoment = 0, lastTenth = -1;
  let latest = 'root', selected = 'root', focusId = 'root', drawerOpener = null;
  let sourceOrigin = null, composing = false, justComposed = false;
  let answerCount = 0, drawer = false, phraseReduced = reduced.matches;

  function tag(name, className, text = '') {
    const node = document.createElement(name);
    node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function icon(className, path, box = '0 0 16 16') {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    const stroke = document.createElementNS(ns, 'path');
    svg.setAttribute('class', className);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('viewBox', box);
    svg.setAttribute('fill', 'none');
    stroke.setAttribute('d', path);
    stroke.setAttribute('stroke', 'currentColor');
    stroke.setAttribute('stroke-width', '1.5');
    stroke.setAttribute('stroke-linejoin', 'round');
    stroke.setAttribute('stroke-linecap', 'round');
    svg.append(stroke);
    return svg;
  }

  function formatClock(value) {
    return '00:' + String(Math.floor(value / 1000)).padStart(2, '0');
  }

  function motion(target, frames, start, length, done = null, ease = easing) {
    if (reduced.matches || time >= start + length || !target.animate) {
      done?.();
      return;
    }
    const animation = target.animate(frames, { duration: length, easing: ease, fill: 'both' });
    animation.pause();
    animation.currentTime = Math.max(0, time - start);
    const item = { animation, start, length, done };
    movements.add(item);
    return item;
  }

  function clearMovement(item) {
    item.animation.cancel();
    item.done?.();
    movements.delete(item);
    layoutMoves.delete(item);
  }

  function syncMovements(instant = false) {
    for (const item of movements) {
      if (reduced.matches || time >= item.start + item.length) clearMovement(item);
      else item.animation.currentTime = Math.max(0, time - item.start);
    }
    if (waitingMark) {
      const staticMarks = instant || reduced.matches;
      const phase = ((time - waitingMark.start) % 1500) / 1500;
      waitingMark.strokes.forEach((stroke, i) => {
        // A light travelling over three fixed ticks signals activity without implying a percentage.
        const distance = Math.abs(((phase - i * .17 + 1.5) % 1) - .5);
        const light = Math.max(0, 1 - distance / .30);
        const opacity = staticMarks ? '' : (.30 + .70 * light * light * (3 - 2 * light)).toFixed(3);
        if (stroke.style.opacity !== opacity) stroke.style.opacity = opacity;
      });
    }
  }

  function announce(text) {
    element('announce').textContent = text;
  }
  function isWithin(id, ancestor) {
    for (let node = byId.get(id); node; node = byId.get(node.parent)) {
      if (node.id === ancestor) return true;
    }
    return false;
  }
  function visibleParent(id) {
    let visible = id;
    for (let node = byId.get(id); node?.parent; node = byId.get(node.parent)) {
      if (collapsed.has(node.parent)) visible = node.parent;
    }
    return visible;
  }
  function currentRows() {
    return Array.from(tree.querySelectorAll('.tree-row')).filter(row => !row.closest('[hidden]'));
  }
  function anchor() {
    const clip = scroller.getBoundingClientRect();
    for (const row of currentRows()) {
      const y = row.getBoundingClientRect();
      if (y.bottom > clip.top && y.top < clip.bottom) return { row, offset: y.top - clip.top };
    }
    return null;
  }
  function holdAnchor(saved) {
    if (!saved?.row.isConnected || saved.row.closest('[hidden]')) return;
    const delta = saved.row.getBoundingClientRect().top - scroller.getBoundingClientRect().top - saved.offset;
    if (Math.abs(delta) > 0.5) scroller.scrollTop += delta;
  }
  function bringIntoView(id, smooth = false) {
    const row = refs.get(id)?.row;
    if (!row || row.closest('[hidden]')) return;
    const box = scroller.getBoundingClientRect();
    const bounds = row.getBoundingClientRect();
    const delta = bounds.top < box.top ? bounds.top - box.top :
      Math.max(0, bounds.bottom - box.bottom);
    if (delta) scroller.scrollBy({ top: delta, behavior: smooth && !reduced.matches ? 'smooth' : 'instant' });
  }

  function makeRoom(before, start, pinned) {
    // Measure all final positions first. An ancestor's movement already carries its children.
    const deltas = new Map();
    const applied = new Map();
    const pinnedId = pinned?.row.parentElement.dataset.id;
    for (const [id, top] of before) {
      const row = refs.get(id).row;
      if (!row.closest('[hidden]')) deltas.set(id, top - row.getBoundingClientRect().top);
    }
    for (const [id, delta] of deltas) {
      const ref = refs.get(id);
      const inherited = applied.get(byId.get(id).parent) || 0;
      applied.set(id, inherited);
      // Moving the pinned row's ancestor would also move the anchored reading line.
      if (pinnedId && isWithin(pinnedId, id)) continue;
      const shift = delta - inherited;
      if (Math.abs(shift) < 1) continue;
      const move = motion(ref.wrap, [{ transform: 'translateY(' + shift + 'px)' }, { transform: 'translateY(0)' }],
        start, 700, null, settle);
      if (move) { layoutMoves.add(move); applied.set(id, delta); }
    }
  }

  function newNode(node, animate) {
    const wrap = tag('div', 'tree-node');
    wrap.dataset.id = node.id;
    wrap.dataset.kind = node.kind;
    wrap.setAttribute('role', 'treeitem');
    wrap.setAttribute('aria-level', node.depth);
    wrap.tabIndex = -1;
    const row = tag('div', 'tree-row');
    const isBranch = nodes.some(item => item.parent === node.id);
    let toggle = null, group = null;
    if (isBranch) {
      toggle = tag('button', 'tree-toggle');
      toggle.type = 'button';
      toggle.tabIndex = -1;
      toggle.append(icon('fold-chevron', 'm6 4 4 4-4 4'));
      row.append(toggle);
    } else {
      row.append(icon('tree-leaf-icon', 'M4 2.5h5l3 3v8H4zm5 0v3h3M6.5 8h3m-3 2.5h3'));
    }
    const copy = tag('span', 'tree-copy');
    const title = tag('span', 'tree-title');
    title.setAttribute('aria-hidden', 'true');
    const words = node.words.map(word => {
      const part = tag('span', 'tree-word', word);
      part.style.visibility = 'hidden';
      title.append(part);
      return part;
    });
    const state = tag('span', 'tree-status');
    state.setAttribute('aria-hidden', 'true');
    const mark = tag('span', 'status-icon');
    const label = tag('span', 'status-label');
    state.append(mark, label);
    copy.append(title, state);
    const unseen = tag('span', 'tree-unread');
    unseen.hidden = true;
    row.append(copy, unseen);
    let edge;
    if (node.parent) {
      edge = icon('tree-edge', 'M1 0 V10 Q1 19 10 19 H24', '0 0 24 26');
      edge.firstElementChild.setAttribute('pathLength', '1');
      wrap.append(edge);
    }
    wrap.append(row);
    if (isBranch) {
      group = tag('div', 'tree-children');
      group.setAttribute('role', 'group');
      group.id = 'children-' + node.id;
      toggle.setAttribute('aria-controls', group.id);
      wrap.append(group);
    }
    const parent = node.parent ? refs.get(node.parent).group : tree;
    parent.append(wrap);
    const ref = { wrap, row, title, words, mark, label, unseen, toggle, group, seen: 0, revealedFloor: 0, state: '', roll: [] };
    refs.set(node.id, ref);
    if (edge && animate && !wrap.closest('[hidden]')) {
      motion(edge.firstElementChild, [{ strokeDasharray: '1', strokeDashoffset: 1, stroke: '#356abd' },
        { strokeDasharray: '1', strokeDashoffset: 0, stroke: 'currentColor' }], node.born, 620, null, settle);
      motion(row, [{ opacity: 0, transform: 'translateY(8px)' },
        { opacity: 1, transform: 'translateY(0)' }], node.born + 120, 900, null, settle);
    }
    return ref;
  }

  function statusMark(code) {
    if (code === 'verified' || code === 'ready') return icon('check-icon', 'm3.5 8 3 3 6-7');
    if (code === 'blocked') return icon('blocked-icon', 'M8 2.5 14 13H2zM8 6v3m0 1.8v.2');
    if (code === 'active' || code === 'writing') {
      const ticks = icon('loading-marks', 'm1.5 10.4 3.2-4.8');
      for (const offset of [5, 10]) {
        const tick = ticks.firstElementChild.cloneNode();
        tick.setAttribute('transform', 'translate(' + offset + ' 0)');
        ticks.append(tick);
      }
      return ticks;
    }
    return icon('waiting-icon', 'M12.2 8a4.2 4.2 0 1 1-8.4 0 4.2 4.2 0 0 1 8.4 0');
  }

  function syncWaitingMark() {
    const ref = refs.get(latest);
    const glyph = ref?.mark.querySelector('.loading-marks');
    const visibleGlyph = glyph && !ref.wrap.closest('[hidden]') ? glyph : null;
    if (visibleGlyph === (waitingMark?.glyph || null)) return;
    waitingMark?.strokes.forEach(stroke => { stroke.style.opacity = ''; });
    waitingMark = visibleGlyph ? {
      glyph, strokes: [...glyph.children], start: at(status[latest], time)[0]
    } : null;
  }

  function stopRoll(ref) {
    for (const item of ref.roll) if (movements.has(item)) clearMovement(item);
    ref.roll.length = 0;
  }

  function setStatusLabel(ref, label, since, roll) {
    stopRoll(ref);
    const previous = ref.label.firstElementChild;
    const current = tag('span', 'status-current', label);
    if (!previous || !roll || reduced.matches || time >= since + 580) {
      ref.label.replaceChildren(current);
      return;
    }
    previous.className = 'status-previous';
    ref.label.append(current);
    ref.roll.push(motion(previous, [{ transform: 'translateY(0)', opacity: 1 },
      { transform: 'translateY(-105%)', opacity: .16 }], since, 580, () => previous.remove(), settle));
    ref.roll.push(motion(current, [{ transform: 'translateY(105%)', opacity: .22 },
      { transform: 'translateY(0)', opacity: 1 }], since, 580, null, settle));
  }

  function paintNode(node, animate) {
    const ref = refs.get(node.id) || newNode(node, animate);
    if (phraseReduced) ref.revealedFloor = node.words.length;
    const shown = Math.max(ref.revealedFloor, node.reveals.filter(t => t <= time).length);
    for (let i = 0; i < ref.words.length; i++) {
      if ((i < ref.seen) === (i < shown)) continue;
      ref.words[i].style.visibility = i < shown ? 'visible' : 'hidden';
      if (animate && i < shown && node.kind !== 'root' && !ref.wrap.closest('[hidden]')) {
        motion(ref.words[i], [{ opacity: 0 }, { opacity: 1 }], node.reveals[i], 440, null, settle);
      }
    }
    ref.seen = shown;
    const [since, code, label] = at(status[node.id], time);
    if (node.id !== latest && ref.roll.length) stopRoll(ref);
    if (ref.state !== label) {
      ref.state = label;
      ref.wrap.dataset.status = code;
      setStatusLabel(ref, label, since, animate && node.id === latest && time < duration && !ref.wrap.closest('[hidden]'));
      const glyph = statusMark(code);
      ref.mark.replaceChildren(glyph);
      if (animate && (code === 'ready' || code === 'verified') && !ref.wrap.closest('[hidden]')) {
        glyph.firstElementChild.setAttribute('pathLength', '1');
        motion(glyph.firstElementChild, [{ strokeDasharray: '1', strokeDashoffset: 1 },
          { strokeDasharray: '1', strokeDashoffset: 0 }], since, 180);
      }
      if (animate && following && ref.wrap.dataset.id === latest && code !== 'writing' && playing) {
        announce(node.title + '，' + label);
      }
    }
    ref.wrap.setAttribute('aria-label', (shown < node.words.length ? '正在生成子问题' : node.title) + '，' + label);
    ref.wrap.setAttribute('aria-selected', node.id === selected);
    ref.wrap.dataset.live = String(node.id === latest);
    ref.wrap.tabIndex = node.id === focusId ? 0 : -1;
    if (!ref.group) return;
    const sinceFold = collapsed.get(node.id);
    const folded = collapsed.has(node.id);
    ref.group.hidden = folded;
    ref.wrap.setAttribute('aria-expanded', !folded);
    ref.toggle.setAttribute('aria-expanded', !folded);
    ref.toggle.setAttribute('aria-label', (folded ? '展开' : '收起') + node.title);
    const count = folded ? nodes.filter(child => child.id !== node.id && child.born > sinceFold &&
      child.born <= time && isWithin(child.id, node.id)).length : 0;
    ref.unseen.hidden = !count;
    ref.unseen.textContent = count ? '新增 ' + count + ' 项' : '';
  }

  function revenueComparison(start, animate) {
    const chart = tag('figure', 'result-comparison');
    // The adjacent answer and linked financial table already expose both amounts.
    chart.setAttribute('aria-hidden', 'true');
    chart.append(tag('figcaption', 'comparison-caption', '合并营收 · 亿元'));
    const max = Math.max(...revenue.map(year => year.yuan));
    for (const year of revenue) {
      const row = tag('div', 'comparison-row');
      row.dataset.year = year.year;
      const track = tag('span', 'comparison-track');
      const bar = tag('i', 'comparison-bar');
      bar.style.width = (100 * year.yuan / max) + '%';
      bar.style.transformOrigin = 'left center';
      track.append(bar);
      row.append(tag('span', 'comparison-year', year.year), track,
        tag('span', 'comparison-value', (year.yuan / 1e8).toFixed(2)));
      chart.append(row);
      if (animate) motion(bar, [{ transform: 'scaleX(0)' }, { transform: 'scaleX(1)' }], start + 180, 650, null, settle);
    }
    return chart;
  }

  function renderAnswers(animate) {
    const panel = element('answer');
    const visible = answers.filter(answer => time >= answer.time);
    if (answerCount === visible.length) return;
    if (!visible.length || visible.length < answerCount) {
      panel.replaceChildren();
      answerCount = 0;
    }
    panel.hidden = !visible.length;
    if (!visible.length) return;
    if (!answerCount) panel.append(tag('h3', 'answer-heading', '研究反馈'));
    for (const answer of visible.slice(answerCount)) {
      const line = tag('p', 'answer-line');
      line.append(document.createTextNode(answer.text));
      const link = tag('button', 'answer-source', answer.link);
      link.type = 'button';
      link.setAttribute('aria-label', answer.link + '，查看第 ' + answer.page + ' 页依据');
      link.addEventListener('click', () => openSource(answer.id, link));
      line.append(link);
      if (answer.id === 'growth') line.append('。');
      panel.append(line);
      if (answer.id === 'growth') panel.append(revenueComparison(answer.time, animate));
      if (animate) motion(line, [{ opacity: 0, transform: 'translateY(4px)' },
        { opacity: 1, transform: 'none' }], answer.time, 730, null, settle);
    }
    answerCount = visible.length;
  }

  function renderDetail(animate = false, user = false) {
    window.DemoDetail.render({ id: selected, time, blocked, source, live: selected === latest && !source,
      motion: animate && time < duration ? motion : null, user, onSource: openSource, onBack: backFromSource });
  }

  function paint(animate, user = false) {
    const saved = !following && !user ? anchor() : null;
    const newNodes = animate && !reduced.matches ? nodes.filter(node => node.born <= time && !refs.has(node.id)) : [];
    const before = newNodes.length ? new Map(currentRows().map(row =>
      [row.parentElement.dataset.id, row.getBoundingClientRect().top])) : null;
    const next = at(turns, time)[1];
    const changed = next !== latest;
    latest = next;
    if (following) selected = visibleParent(latest);
    if (!byId.has(selected) || byId.get(selected).born > time) selected = latest;
    if (byId.get(focusId).born > time) focusId = selected;
    for (const node of nodes) {
      if (node.born <= time) paintNode(node, animate);
      else if (refs.has(node.id)) {
        refs.get(node.id).wrap.remove();
        refs.delete(node.id);
      }
    }
    renderAnswers(animate);
    element('phase').textContent = at(phases, time)[1];
    element('follow').hidden = following;
    document.body.dataset.follow = String(following);
    holdAnchor(saved);
    if (before) makeRoom(before, newNodes.at(-1).born, saved);
    if (changed && following) bringIntoView(selected, true);
    syncWaitingMark();
    renderDetail(animate, user);
  }

  function openSource(id = selected, opener = document.activeElement) {
    if (!byId.has(id)) return;
    if (!source) sourceOrigin = { id: selected, scroll: detail.scrollTop, opener };
    takeOver();
    selected = id;
    source = true;
    paint(false, true);
    showDrawer(opener);
    detail.scrollTop = 0;
    const back = detail.querySelector('button');
    if (back && !drawer) back.focus({ preventScroll: true });
  }

  function backFromSource() {
    const origin = sourceOrigin;
    const evidenceId = selected;
    source = false;
    selected = origin?.id || selected;
    sourceOrigin = null;
    paint(false, true);
    if (!origin) return;
    detail.scrollTop = origin.scroll;
    const fallback = detail.querySelector('[data-dr-source="' + evidenceId + '"]') || detail.querySelector('button');
    const target = origin.opener?.isConnected ? origin.opener : fallback;
    target?.focus({ preventScroll: true });
  }

  function takeOver() {
    if (!following) return;
    following = false;
    document.body.dataset.follow = 'false';
    element('follow').hidden = false;
    scroller.scrollTo({ top: scroller.scrollTop, behavior: 'instant' });
  }

  function focusNode(id) {
    focusId = visibleParent(id);
    refs.forEach((ref, key) => { ref.wrap.tabIndex = key === focusId ? 0 : -1; });
    refs.get(focusId)?.wrap.focus({ preventScroll: true });
    bringIntoView(focusId);
  }

  function pick(id, opener) {
    takeOver();
    focusId = id;
    if (id !== selected || source) {
      selected = id;
      source = false;
      sourceOrigin = null;
      paint(false, true);
    } else focusNode(id);
    showDrawer(opener || refs.get(id).wrap);
  }

  function readingMotion(target, frames, length, done = null) {
    const animation = target.animate(frames, { duration: length, easing });
    readingMovements.add(animation);
    animation.onfinish = animation.oncancel = () => {
      readingMovements.delete(animation);
      done?.();
    };
  }

  function fadeBranchOut(group) {
    const rect = group.getBoundingClientRect();
    if (!rect.height) return;
    // The decorative layer can fade while the real collapsed group leaves the accessibility tree immediately.
    const image = group.cloneNode(true);
    image.inert = true;
    image.setAttribute('aria-hidden', 'true');
    image.removeAttribute('id');
    image.removeAttribute('role');
    image.querySelectorAll('[id],[role],[data-id]').forEach(item => {
      item.removeAttribute('id'); item.removeAttribute('role'); item.removeAttribute('data-id');
    });
    const clip = scroller.getBoundingClientRect();
    Object.assign(image.style, { position: 'fixed', left: rect.left + 'px', top: rect.top + 'px',
      margin: '0', width: rect.width + 'px', pointerEvents: 'none', zIndex: '1',
      clipPath: 'inset(' + Math.max(0, clip.top - rect.top) + 'px 0 ' + Math.max(0, rect.bottom - clip.bottom) + 'px 0)' });
    scroller.append(image);
    readingMotion(image, [{ opacity: 1 }, { opacity: 0 }], 100, () => image.remove());
  }

  function toggleBranch(id) {
    const ref = refs.get(id);
    if (!ref?.group) return;
    takeOver();
    const before = !reduced.matches ? new Map(currentRows().map(row => [row, row.getBoundingClientRect().top])) : null;
    for (const item of layoutMoves) clearMovement(item);
    for (const animation of readingMovements) animation.cancel();
    if (collapsed.has(id)) collapsed.delete(id);
    else {
      if (before) fadeBranchOut(ref.group);
      collapsed.set(id, time);
      if (selected !== id && isWithin(selected, id)) {
        selected = id;
        source = false;
        sourceOrigin = null;
      }
      if (isWithin(focusId, id)) focusId = id;
    }
    paint(false, true);
    if (before) {
      for (const row of currentRows()) {
        const was = before.get(row);
        const dy = was === undefined ? 0 : was - row.getBoundingClientRect().top;
        if (Math.abs(dy) > 1) readingMotion(row.parentElement, [{ transform: 'translateY(' + dy + 'px)' }, { transform: 'none' }], 180);
        else if (was === undefined) readingMotion(row.parentElement, [{ opacity: 0 }, { opacity: 1 }], 125);
      }
    }
    focusNode(id);
  }

  function followLatest() {
    following = true;
    source = false;
    sourceOrigin = null;
    for (let node = byId.get(latest); node?.parent; node = byId.get(node.parent)) collapsed.delete(node.parent);
    paint(false, true);
    bringIntoView(selected, true);
    // The button disappears after activation; give keyboard users a stable return point.
    if (drawer) element('drawer-close').focus({ preventScroll: true });
    else focusNode(selected);
  }

  function showDrawer(opener) {
    if (!mobile.matches || drawer) return;
    drawer = true;
    drawerOpener = opener;
    document.body.dataset.drawer = 'open';
    inspector.setAttribute('role', 'dialog');
    inspector.setAttribute('aria-modal', 'true');
    inspector.inert = false;
    // Isolate the drawer while leaving the backdrop and live status available.
    for (let branch = inspector; branch !== document.body; branch = branch.parentElement) {
      for (const sibling of branch.parentElement.children) {
        if (sibling === branch || sibling.id === 'backdrop' || sibling.id === 'announce') continue;
        modalBackground.set(sibling, sibling.inert);
        sibling.inert = true;
      }
    }
    element('drawer-close').focus({ preventScroll: true });
  }

  function closeDrawer(restore = true) {
    drawer = false;
    delete document.body.dataset.drawer;
    inspector.removeAttribute('role');
    inspector.removeAttribute('aria-modal');
    inspector.inert = mobile.matches;
    for (const [sibling, wasInert] of modalBackground) sibling.inert = wasInert;
    modalBackground.clear();
    if (restore) {
      if (drawerOpener?.isConnected && !drawerOpener.closest('[hidden]')) drawerOpener.focus({ preventScroll: true });
      else focusNode(visibleParent(focusId));
    }
    drawerOpener = null;
  }

  function resetRuntime() {
    cancelAnimationFrame(frame);
    frame = 0;
    for (const item of movements) clearMovement(item);
    for (const animation of readingMovements) animation.cancel();
    tree.replaceChildren();
    refs.clear();
    waitingMark = null;
    collapsed.clear();
    element('answer').replaceChildren();
    element('answer').hidden = true;
    answerCount = 0;
    latest = selected = focusId = 'root';
    following = true;
    source = false;
    sourceOrigin = null;
    closeDrawer(false);
    window.DemoDetail.reset?.();
    nextMoment = 0;
    lastTenth = -1;
    time = 0;
    scroller.scrollTop = detail.scrollTop = 0;
    announce('');
  }

  function animateQuestion(from) {
    if (!from || reduced.matches) return;
    const target = refs.get('root').title;
    const to = target.getBoundingClientRect();
    const ghost = tag('span', 'travelling-question', question);
    ghost.setAttribute('aria-hidden', 'true');
    Object.assign(ghost.style, { position: 'fixed', zIndex: '5', pointerEvents: 'none',
      top: from.y + 'px', left: from.x + 'px', width: from.width + 'px',
      fontFamily: from.font, fontSize: from.size, fontWeight: from.weight, lineHeight: from.lineHeight,
      letterSpacing: from.spacing, color: from.color, whiteSpace: 'pre-wrap' });
    document.body.append(ghost);
    target.style.opacity = '0';
    const shift = 'translate(' + (to.left - from.x) + 'px,' + (to.top - from.y) + 'px)';
    motion(ghost, [{ transform: 'translate(0,0)', opacity: 1 }, { transform: shift, opacity: 1, offset: .8 },
      { transform: shift, opacity: 0 }], 0, 520, () => { ghost.remove(); target.style.opacity = ''; }, settle);
    motion(target, [{ opacity: 0 }, { opacity: 1 }], 390, 130, null, settle);
    // Keep the controls responsive throughout the root handoff.
    const shell = [element('player'), element('tree-heading').parentElement];
    if (!mobile.matches) shell.push(inspector);
    for (const surface of shell) motion(surface, [{ opacity: .22 }, { opacity: 1 }], 30, 570, null, settle);
  }

  function inputPosition() {
    const box = input.getBoundingClientRect();
    const style = getComputedStyle(input);
    const left = parseFloat(style.paddingLeft) + input.clientLeft;
    const top = parseFloat(style.paddingTop) + input.clientTop;
    return { x: box.left + left, y: box.top + top, width: input.clientWidth - left - parseFloat(style.paddingRight),
      font: style.fontFamily, size: style.fontSize, weight: style.fontWeight, lineHeight: style.lineHeight,
      spacing: style.letterSpacing, color: style.color };
  }

  function playerState() {
    const button = element('pause');
    const label = time >= duration ? (blocked ? '待补资料' : '播放完毕') : playing ? '暂停' : '继续';
    button.dataset.action = playing ? 'pause' : 'play';
    button.disabled = time >= duration;
    button.querySelector('[data-control-label]').textContent = label;
    button.setAttribute('aria-label', label);
    document.body.dataset.playback = playing && !document.hidden ? 'playing' : 'paused';
    element('clock').textContent = formatClock(time);
  }

  function renderTime(force = false) {
    if (force || (nextMoment < moments.length && time >= moments[nextMoment])) {
      while (nextMoment < moments.length && moments[nextMoment] <= time) nextMoment++;
      paint(!force);
    }
    const tenth = Math.floor(time / 100);
    if (lastTenth !== tenth || force) {
      lastTenth = tenth;
      progress.value = String(time / 1000);
      progress.style.setProperty('--progress', (100 * time / duration) + '%');
      progress.setAttribute('aria-valuetext', formatClock(time) + '，共 ' + duration / 1000 + ' 秒');
      if (element('clock').textContent !== formatClock(time)) element('clock').textContent = formatClock(time);
      if (!source) renderDetail(!force);
    }
    syncMovements(force);
  }

  function step(now) {
    frame = 0;
    if (!playing || document.hidden) return;
    time = Math.min(duration, time + Math.max(0, now - priorFrame));
    priorFrame = now;
    renderTime();
    if (time >= duration) {
      playing = false;
      playerState();
      if (!following) announce(blocked ? '缺少年度报告，等待补充资料' : '演示已完成，当前阅读位置已保留');
    } else frame = requestAnimationFrame(step);
  }

  function schedule() {
    cancelAnimationFrame(frame);
    priorFrame = performance.now();
    frame = playing && !document.hidden ? requestAnimationFrame(step) : 0;
    playerState();
  }

  function start() {
    // Remeasure the composer before every run, including replay after a resize.
    element('intro').hidden = false;
    document.body.dataset.view = 'intro';
    const from = inputPosition();
    started = true;
    resetRuntime();
    document.body.dataset.view = 'run';
    element('intro').hidden = true;
    element('workspace').hidden = false;
    playing = true;
    renderTime(true);
    animateQuestion(from);
    focusNode('root');
    schedule();
  }

  function seek(value) {
    if (!started) return;
    playing = false;
    for (const item of movements) clearMovement(item);
    time = Math.max(0, Math.min(duration, value));
    refs.forEach(ref => { ref.revealedFloor = 0; });
    nextMoment = 0;
    if (byId.get(selected).born > time || source) {
      sourceOrigin = null;
      source = false;
      following = true;
    }
    renderTime(true);
    schedule();
  }

  function validate() {
    const empty = !input.value.trim();
    element('start').disabled = empty;
    element('reset-input').hidden = !empty;
    element('input-error').textContent = '';
    input.removeAttribute('aria-invalid');
  }
  input.addEventListener('input', validate);
  input.addEventListener('compositionstart', () => { composing = true; });
  input.addEventListener('compositionend', () => {
    composing = false;
    justComposed = true;
    setTimeout(() => { justComposed = false; }, 0);
  });
  input.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229 || composing || justComposed) return;
    event.preventDefault();
    if (!event.repeat) element('composer').requestSubmit();
  });
  element('composer').addEventListener('submit', event => {
    event.preventDefault();
    if (started || composing || justComposed) return;
    if (input.value.trim() !== question) {
      element('input-error').textContent = '此演示使用固定问题。';
      element('reset-input').hidden = false;
      input.setAttribute('aria-invalid', 'true');
      input.focus();
      return;
    }
    start();
  });
  element('reset-input').addEventListener('click', () => { input.value = question; validate(); input.focus(); });
  element('pause').addEventListener('click', () => { playing = !playing; schedule(); });
  element('replay').addEventListener('click', start);
  progress.addEventListener('input', () => seek(Number(progress.value) * 1000));
  element('follow').addEventListener('click', followLatest);
  element('drawer-close').addEventListener('click', () => closeDrawer());
  element('backdrop').addEventListener('click', () => closeDrawer());
  document.addEventListener('pointerdown', () => { document.body.dataset.input = 'pointer'; }, true);
  document.addEventListener('keydown', event => {
    if (['Tab','Enter',' ','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End','Escape'].includes(event.key)) {
      document.body.dataset.input = 'keyboard';
    }
  }, true);

  tree.addEventListener('click', event => {
    const row = event.target.closest('.tree-row');
    if (!row) return;
    const wrap = row.closest('[role=treeitem]');
    if (event.target.closest('.tree-toggle')) toggleBranch(wrap.dataset.id);
    else { wrap.focus({ preventScroll: true }); pick(wrap.dataset.id, wrap); }
  });

  tree.addEventListener('keydown', event => {
    const wrapper = event.target.closest('[role=treeitem]');
    if (!wrapper) return;
    const id = wrapper.dataset.id;
    const list = currentRows().map(row => row.parentElement.dataset.id);
    const index = list.indexOf(id);
    const ref = refs.get(id);
    switch (event.key) {
      case 'ArrowDown': focusNode(list[Math.min(list.length - 1, index + 1)]); break;
      case 'ArrowUp': focusNode(list[Math.max(0, index - 1)]); break;
      case 'Home': focusNode(list[0]); break;
      case 'End': focusNode(list[list.length - 1]); break;
      case 'ArrowLeft':
        if (ref.group && !collapsed.has(id)) toggleBranch(id);
        else if (byId.get(id).parent) focusNode(byId.get(id).parent);
        break;
      case 'ArrowRight':
        if (ref.group && collapsed.has(id)) toggleBranch(id);
        else if (ref.group?.firstElementChild) focusNode(ref.group.firstElementChild.dataset.id);
        break;
      case ' ':
      case 'Enter': pick(id, wrapper); break;
      default: return;
    }
    event.preventDefault();
    if (event.key.startsWith('Arrow') || ['Home','End'].includes(event.key)) takeOver();
  });

  for (const area of [scroller, detail]) {
    let userScroll = false;
    const expectScroll = () => { userScroll = true; };
    area.addEventListener('wheel', expectScroll, { passive: true });
    area.addEventListener('touchmove', expectScroll, { passive: true });
    area.addEventListener('pointerdown', event => {
      if (event.offsetX >= area.clientWidth - 10) userScroll = true;
    });
    area.addEventListener('scroll', () => {
      if (!userScroll) return;
      userScroll = false;
      takeOver();
    }, { passive: true });
    area.addEventListener('pointerleave', () => { userScroll = false; });
  }

  document.addEventListener('keydown', event => {
    if (!drawer) return;
    if (event.key === 'Escape') { event.preventDefault(); closeDrawer(); return; }
    if (event.key !== 'Tab') return;
    const controls = [...inspector.querySelectorAll('button:not(:disabled),a[href],[tabindex="0"]')]
      .filter(item => item.getClientRects().length && !item.closest('[hidden]'));
    if (!controls.length) return;
    if (event.shiftKey && document.activeElement === controls[0]) {
      event.preventDefault(); controls.at(-1).focus();
    } else if (!event.shiftKey && document.activeElement === controls.at(-1)) {
      event.preventDefault(); controls[0].focus();
    }
  });

  mobile.addEventListener('change', () => { if (!mobile.matches || !drawer) closeDrawer(false); });
  reduced.addEventListener('change', () => {
    phraseReduced = reduced.matches;
    if (phraseReduced) for (const animation of readingMovements) animation.cancel();
    if (started) { syncMovements(); paint(false); }
  });
  document.addEventListener('visibilitychange', () => { if (started) schedule(); });
  window.addEventListener('resize', () => {
    if (document.querySelector('.travelling-question')) {
      for (const item of Array.from(movements)) clearMovement(item);
    }
  });
  closeDrawer(false);
  progress.max = String(duration / 1000);
  if (element('total-clock')) element('total-clock').textContent = formatClock(duration);
  validate();
})();
