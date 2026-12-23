/* Titan OS · PM Brain graph. One renderer for the Mac panel, the console and the phone. No dependencies.
   BrainGraph.mount(el, data, {onSelect, compact}) -> {search(q), select(id), fit(), resize(), destroy(), counts}   */
(function (W) {
  const COLORS = {playbook: '#4dd0ff', decision: '#ffb454', meeting: '#7ee787', insight: '#c792ea', metric: '#ff7b72', template: '#8b98a8',
    postmortem: '#ff9e64', glossary: '#79c0ff', person: '#f2cc60', hypothesis: '#d2a8ff', skill: '#56d4dd', project: '#a5d6ff',
    inbox: '#ffffff', note: '#9aa7b8', tag: '#6e7bff'};
  const hue = s => { let h = 0; for (const c of s) h = (h * 31 + c.charCodeAt(0)) % 360; return 'hsl(' + h + ',70%,64%)'; };
  const colorOf = n => COLORS[n.type] && n.group === n.type ? COLORS[n.type] : (COLORS[n.group] || (n.group && n.group !== n.type ? hue(n.group) : COLORS.note));
  const EDGE = {link: [255, 196, 98, .75], topic: [120, 140, 255, .42], similar: [150, 190, 255, .22]};
  const LEN = {link: 55, topic: 80, similar: 100};

  function mount(el, data, opt) {
    opt = opt || {};
    const cv = document.createElement('canvas');
    cv.style.cssText = 'width:100%;height:100%;display:block;touch-action:none;cursor:grab;background:radial-gradient(ellipse at 50% 40%,#0d1530 0%,#05070f 70%)';
    el.innerHTML = '';
    el.style.position = el.style.position || 'relative';
    el.appendChild(cv);
    const tip = document.createElement('div');
    tip.style.cssText = 'position:absolute;pointer-events:none;display:none;background:rgba(8,12,24,.92);border:1px solid #2b3c66;border-radius:8px;padding:6px 9px;font:12px -apple-system,system-ui,sans-serif;color:#dfe8ff;max-width:240px;z-index:3';
    el.appendChild(tip);
    const ctx = cv.getContext('2d');
    let w = 0, h = 0, dpr = Math.min(2, W.devicePixelRatio || 1);
    const N = (data.nodes || []).map(n => Object.assign({x: 0, y: 0, vx: 0, vy: 0, fx: false}, n));
    const byId = new Map(N.map(n => [n.id, n]));
    const E = (data.edges || []).map(e => ({a: byId.get(e.s), b: byId.get(e.t), k: e.k})).filter(e => e.a && e.b);
    const adj = new Map(N.map(n => [n.id, new Set()]));
    E.forEach(e => { adj.get(e.a.id).add(e.b.id); adj.get(e.b.id).add(e.a.id); });
    const groups = [...new Set(N.map(n => n.group))];
    const gc = {};
    groups.forEach((g, i) => { const a = i / groups.length * Math.PI * 2, r = 120 + Math.sqrt(N.length) * 14; gc[g] = {x: Math.cos(a) * r, y: Math.sin(a) * r}; });
    N.forEach(n => { const c = gc[n.group]; n.x = c.x + (Math.random() - .5) * 120; n.y = c.y + (Math.random() - .5) * 120; n.r = (n.kind === 'topic' ? 5 : 3.2) + Math.sqrt(n.d || 0) * 1.5; n.col = colorOf(n); });
    const stars = Array.from({length: 90}, () => ({x: Math.random(), y: Math.random(), s: Math.random() * 1.1 + .2, a: Math.random() * .5 + .1}));
    let moved0 = false, cam = {x: 0, y: 0, k: 1}, alpha = 1, sel = null, hov = null, hit = new Set(), q = '', raf = 0, dead = false, t0 = performance.now();
    const pulses = [];

    function size() {
      const r = el.getBoundingClientRect(); w = Math.max(200, r.width); h = Math.max(200, r.height);
      cv.width = w * dpr; cv.height = h * dpr;
    }
    const sx = x => (x - cam.x) * cam.k + w / 2, sy = y => (y - cam.y) * cam.k + h / 2;
    const wx = x => (x - w / 2) / cam.k + cam.x, wy = y => (y - h / 2) / cam.k + cam.y;

    function fit() {
      if (!N.length) return;
      let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
      N.forEach(n => { x0 = Math.min(x0, n.x); x1 = Math.max(x1, n.x); y0 = Math.min(y0, n.y); y1 = Math.max(y1, n.y); });
      cam.x = (x0 + x1) / 2; cam.y = (y0 + y1) / 2;
      cam.k = Math.max(.2, Math.min(2.2, Math.min(w / (x1 - x0 + 160), h / (y1 - y0 + 160))));
    }

    function tick() {
      if (alpha < .004) return;
      const cell = 90, grid = new Map();
      N.forEach(n => { const key = Math.floor(n.x / cell) + ',' + Math.floor(n.y / cell); (grid.get(key) || grid.set(key, []).get(key)).push(n); });
      N.forEach(n => {
        const gx = Math.floor(n.x / cell), gy = Math.floor(n.y / cell);
        for (let i = -1; i <= 1; i++) for (let j = -1; j <= 1; j++) {
          const arr = grid.get((gx + i) + ',' + (gy + j)); if (!arr) continue;
          for (const m of arr) {
            if (m === n) continue;
            let dx = n.x - m.x, dy = n.y - m.y, d2 = dx * dx + dy * dy || .01;
            if (d2 > cell * cell * 2.2) continue;
            const f = 1700 / d2 * alpha, d = Math.sqrt(d2);
            n.vx += dx / d * f; n.vy += dy / d * f;
          }
        }
        const c = gc[n.group]; n.vx += (c.x - n.x) * .0016 * alpha; n.vy += (c.y - n.y) * .0016 * alpha;
        n.vx -= n.x * .0004 * alpha; n.vy -= n.y * .0004 * alpha;
      });
      E.forEach(e => {
        const dx = e.b.x - e.a.x, dy = e.b.y - e.a.y, d = Math.sqrt(dx * dx + dy * dy) || .01;
        const f = (d - LEN[e.k]) * (e.k === 'similar' ? .004 : .02) * alpha, fx = dx / d * f, fy = dy / d * f;
        e.a.vx += fx; e.a.vy += fy; e.b.vx -= fx; e.b.vy -= fy;
      });
      N.forEach(n => { if (n.fx) { n.vx = n.vy = 0; return; } n.vx *= .82; n.vy *= .82; n.x += n.vx; n.y += n.vy; });
      alpha *= .985;
    }

    const lit = n => !sel || n === sel || adj.get(sel.id).has(n.id);
    const matched = n => !q || hit.has(n.id);
    function draw(now) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      stars.forEach(s => { ctx.fillStyle = 'rgba(190,210,255,' + s.a + ')'; ctx.fillRect(s.x * w, s.y * h, s.s, s.s); });
      const t = (now - t0) / 1000;
      // links
      E.forEach(e => {
        const on = (!sel || e.a === sel || e.b === sel) && (!q || hit.has(e.a.id) || hit.has(e.b.id));
        const c = EDGE[e.k];
        ctx.strokeStyle = 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + (on ? Math.min(.9, c[3] * (sel ? 2.2 : 1)) : c[3] * .25) + ')';
        ctx.lineWidth = (e.k === 'link' ? 1.1 : .7) * (sel && on ? 1.5 : 1);
        ctx.beginPath(); ctx.moveTo(sx(e.a.x), sy(e.a.y)); ctx.lineTo(sx(e.b.x), sy(e.b.y)); ctx.stroke();
      });
      // pulses travelling along your own links (new connections forming)
      if (!opt.compact && E.length && pulses.length < 14 && Math.random() < .08) {
        const lk = E.filter(e => e.k === 'link'); const e = lk.length ? lk[Math.floor(Math.random() * lk.length)] : E[Math.floor(Math.random() * E.length)];
        pulses.push({e, p: 0, v: .006 + Math.random() * .008});
      }
      for (let i = pulses.length - 1; i >= 0; i--) {
        const p = pulses[i]; p.p += p.v; if (p.p >= 1) { pulses.splice(i, 1); continue; }
        const x = sx(p.e.a.x + (p.e.b.x - p.e.a.x) * p.p), y = sy(p.e.a.y + (p.e.b.y - p.e.a.y) * p.p);
        const g = ctx.createRadialGradient(x, y, 0, x, y, 7); g.addColorStop(0, 'rgba(255,214,130,.95)'); g.addColorStop(1, 'rgba(255,170,60,0)');
        ctx.fillStyle = g; ctx.fillRect(x - 7, y - 7, 14, 14);
      }
      // cluster names when zoomed out
      if (cam.k < 2.6) {
        ctx.textAlign = 'center'; ctx.font = '600 ' + Math.round(15 * Math.max(.8, cam.k)) + 'px -apple-system,system-ui,sans-serif';
        groups.forEach(g => {
          const m = N.filter(n => n.group === g && n.kind === 'note'); if (!m.length) return;
          const cx = m.reduce((a, n) => a + n.x, 0) / m.length, cy = m.reduce((a, n) => a + n.y, 0) / m.length;
          ctx.fillStyle = 'rgba(200,215,255,' + (sel || q ? .12 : .3) + ')'; ctx.fillText(g.toUpperCase(), sx(cx), sy(cy) - 22 * cam.k - 10);
        });
      }
      // nodes
      N.forEach(n => {
        const on = lit(n) && matched(n), R = n.r * Math.max(.7, Math.min(1.8, cam.k)), x = sx(n.x), y = sy(n.y);
        if (x < -30 || y < -30 || x > w + 30 || y > h + 30) return;
        const pulse = 1 + .08 * Math.sin(t * 1.4 + n.x);
        const glow = R * (n === sel || n === hov ? 6 : 4) * pulse;
        const g = ctx.createRadialGradient(x, y, 0, x, y, glow);
        g.addColorStop(0, n.col); g.addColorStop(.18, n.col); g.addColorStop(1, 'rgba(0,0,0,0)');
        ctx.globalAlpha = on ? (n.kind === 'topic' ? .55 : .9) : .12;
        ctx.fillStyle = g; ctx.beginPath(); ctx.arc(x, y, glow, 0, 6.3); ctx.fill();
        ctx.globalAlpha = on ? 1 : .2; ctx.fillStyle = '#fff'; ctx.beginPath(); ctx.arc(x, y, Math.max(1.2, R * .45), 0, 6.3); ctx.fill();
        if (n.stale) { ctx.strokeStyle = '#ffb454'; ctx.lineWidth = 1.3; ctx.beginPath(); ctx.arc(x, y, R + 3, 0, 6.3); ctx.stroke(); }
        ctx.globalAlpha = 1;
      });
      // labels
      ctx.textAlign = 'center'; ctx.font = '12px -apple-system,system-ui,sans-serif';
      N.forEach(n => {
        const show = n === sel || n === hov || (sel && adj.get(sel.id).has(n.id)) || (q && hit.has(n.id)) || (!sel && !q && ((cam.k > 1.15 && (n.d >= 5 || cam.k > 1.9)) || (n.d >= 8 && cam.k > .6)));
        if (!show || !(lit(n) && matched(n))) return;
        const x = sx(n.x), y = sy(n.y) + n.r * cam.k + 14;
        if (x < 0 || y < 0 || x > w || y > h) return;
        const s = n.title.length > 30 ? n.title.slice(0, 29) + '…' : n.title;
        ctx.fillStyle = 'rgba(5,8,18,.75)'; const tw = ctx.measureText(s).width; ctx.fillRect(x - tw / 2 - 3, y - 11, tw + 6, 15);
        ctx.fillStyle = n === sel ? '#fff' : '#cfe0ff'; ctx.fillText(s, x, y);
      });
    }

    function loop(now) {
      if (dead) return;
      raf = requestAnimationFrame(loop);
      if (!cv.offsetParent) return;
      tick(); draw(now);
    }

    function pick(px, py) {
      const x = wx(px), y = wy(py); let best = null, bd = 1e9;
      N.forEach(n => { const d = Math.hypot(n.x - x, n.y - y), rr = Math.max(n.r + 6, 14 / cam.k); if (d < rr && d < bd) { best = n; bd = d; } });
      return best;
    }
    const pt = e => { const r = cv.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    const ptr = new Map(); let drag = null, moved = 0, pinch = 0;
    cv.addEventListener('pointerdown', e => {
      cv.setPointerCapture(e.pointerId); ptr.set(e.pointerId, pt(e)); moved = 0; moved0 = true;
      if (ptr.size === 2) { const [a, b] = [...ptr.values()]; pinch = Math.hypot(a[0] - b[0], a[1] - b[1]); drag = null; return; }
      const [x, y] = pt(e), n = pick(x, y);
      drag = n ? {n} : {pan: true, x, y, cx: cam.x, cy: cam.y};
      if (n) n.fx = true;
      cv.style.cursor = 'grabbing';
    });
    cv.addEventListener('pointermove', e => {
      const p = pt(e);
      if (ptr.has(e.pointerId)) ptr.set(e.pointerId, p);
      if (ptr.size === 2) {
        const [a, b] = [...ptr.values()], d = Math.hypot(a[0] - b[0], a[1] - b[1]);
        if (pinch) cam.k = Math.max(.15, Math.min(5, cam.k * d / pinch)); pinch = d; moved = 99; return;
      }
      if (drag) {
        moved += Math.abs(e.movementX || 0) + Math.abs(e.movementY || 0);
        if (drag.n) { drag.n.x = wx(p[0]); drag.n.y = wy(p[1]); alpha = Math.max(alpha, .25); }
        else { cam.x = drag.cx - (p[0] - drag.x) / cam.k; cam.y = drag.cy - (p[1] - drag.y) / cam.k; }
      } else {
        const n = pick(p[0], p[1]); hov = n;
        cv.style.cursor = n ? 'pointer' : 'grab';
        if (n) { tip.style.display = 'block'; tip.innerHTML = '<b>' + esc(n.title) + '</b><br><span style="color:#8fa3d6">' + esc(n.kind === 'topic' ? 'topic · ' + n.d + ' notes' : n.type + (n.stale ? ' · review overdue' : '')) + '</span>'; tip.style.left = Math.min(p[0] + 12, w - 250) + 'px'; tip.style.top = (p[1] + 12) + 'px'; }
        else tip.style.display = 'none';
      }
    });
    const up = e => {
      ptr.delete(e.pointerId); pinch = 0; cv.style.cursor = 'grab';
      if (drag && moved < 6) { const [x, y] = pt(e), n = pick(x, y); select(n ? n.id : null, true); }
      if (drag && drag.n) drag.n.fx = false;
      drag = null;
    };
    cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', up);
    cv.addEventListener('pointerleave', () => { hov = null; tip.style.display = 'none'; });
    cv.addEventListener('wheel', e => {
      e.preventDefault(); const [x, y] = pt(e), bx = wx(x), by = wy(y);
      cam.k = Math.max(.15, Math.min(5, cam.k * Math.exp(-e.deltaY * .0015)));
      cam.x = bx - (x - w / 2) / cam.k; cam.y = by - (y - h / 2) / cam.k;
    }, {passive: false});

    function esc(s) { return String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c])); }
    function select(id, fromUser) {
      sel = id ? byId.get(id) : null;
      if (sel && !fromUser) { cam.x = sel.x; cam.y = sel.y; cam.k = Math.max(cam.k, 1.3); }
      if (opt.onSelect) opt.onSelect(sel ? Object.assign({}, sel, {links: [...adj.get(sel.id)].map(i => byId.get(i)).filter(Boolean).map(n => ({id: n.id, title: n.title, type: n.type, kind: n.kind}))}) : null);
    }
    function search(s) {
      q = (s || '').trim().toLowerCase(); hit = new Set();
      if (q) N.forEach(n => { if (n.title.toLowerCase().includes(q) || n.id.toLowerCase().includes(q)) hit.add(n.id); });
      if (q && hit.size) { const f = byId.get([...hit][0]); cam.x = f.x; cam.y = f.y; }
      return hit.size;
    }
    function resize() { size(); }
    size(); fit();
    for (let i = 0; i < 260; i++) tick();
    fit(); alpha = .35;
    const ro = W.ResizeObserver ? new ResizeObserver(() => { const ow = w, oh = h; size(); if (!moved0 && (Math.abs(ow - w) > 40 || Math.abs(oh - h) > 40)) fit(); }) : null;
    if (ro) ro.observe(el);
    raf = requestAnimationFrame(loop);
    return {search, select, fit, resize, counts: {nodes: N.length, edges: E.length},
      destroy() { dead = true; cancelAnimationFrame(raf); if (ro) ro.disconnect(); el.innerHTML = ''; }};
  }
  W.BrainGraph = {mount, COLORS, colorOf};
})(window);
