    function _attachSvgCrosshair(svg, ptsData, onHover) {
      if (!svg || !ptsData || ptsData.length === 0) return;
      svg.onmousemove = (ev) => {
        const rect = svg.getBoundingClientRect();
        if (!rect.width) return;
        const relX = ev.clientX - rect.left;
        let best = ptsData[0];
        let bestDist = Infinity;
        for (const p of ptsData) {
          const d = Math.abs(p.x - relX);
          if (d < bestDist) {
            bestDist = d;
            best = p;
          }
        }
        onHover(best, rect);
      };
      svg.onmouseleave = () => onHover(null);
    }

    function _setSvgViewBox(svg, w, h) {
      svg.setAttribute('viewBox', `0 0 ${Math.round(w)} ${Math.round(h)}`);
      svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
    }

    async function refreshMarketCandlesChart(event) {
      const btn = event ? event.target : null;
      let orig = '';
      if (btn) {
        orig = btn.textContent;
        btn.textContent = '⏳ Loading...';
        btn.disabled = true;
      }
      const sel = document.getElementById('market-chart-symbol');
      const sym = sel ? sel.value : 'TATASTEEL';
      const svg = document.getElementById('market-price-svg');
      const tip = document.getElementById('market-chart-tooltip');
      try {
        const data = await fetchJson(`/market/candles/${encodeURIComponent(sym)}?limit=120`);
        if (!svg) return;
        const candles = (data && Array.isArray(data.candles)) ? data.candles : [];
        if (candles.length < 2) {
          svg.safeContent = `<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">No 1m candles stored yet for ${escapeHtml(sym)}.</text>`;
          setElText('market-chart-summary', `${sym}: 0 bars cached`);
          return;
        }
        const closes = candles.map(c => Number(c.close));
        const orbHigh = data.orb_high !== null && data.orb_high !== undefined ? Number(data.orb_high) : null;
        const orbLow = data.orb_low !== null && data.orb_low !== undefined ? Number(data.orb_low) : null;
        let minVal = Math.min(...closes);
        let maxVal = Math.max(...closes);
        if (orbHigh !== null) maxVal = Math.max(maxVal, orbHigh);
        if (orbLow !== null) minVal = Math.min(minVal, orbLow);
        const pad = (maxVal - minVal) * 0.08 || 1;
        minVal -= pad;
        maxVal += pad;
        const range = (maxVal - minVal) || 1;

        const w = svg.clientWidth || 800;
        const h = svg.clientHeight || 180;
        _setSvgViewBox(svg, w, h);
        const padTop = 14, padBottom = 22, padLeft = 56, padRight = 18;
        const chartW = Math.max(10, w - padLeft - padRight);
        const chartH = Math.max(10, h - padTop - padBottom);

        const pts = candles.map((c, idx) => {
          const x = padLeft + (idx / (candles.length - 1)) * chartW;
          const y = padTop + chartH - ((Number(c.close) - minVal) / range) * chartH;
          return { x, y, c };
        });
        const polyStr = pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ');
        const areaPts = `${padLeft},${padTop + chartH} ${polyStr} ${padLeft + chartW},${padTop + chartH}`;
        const last = candles[candles.length - 1];
        const first = candles[0];
        const isUp = Number(last.close) >= Number(first.close);
        const strokeCol = isUp ? '#0d9488' : '#dc2626';

        let orbMarkup = '';
        if (orbHigh !== null) {
          const oy = padTop + chartH - ((orbHigh - minVal) / range) * chartH;
          orbMarkup += `<line x1="${padLeft}" y1="${oy.toFixed(1)}" x2="${padLeft + chartW}" y2="${oy.toFixed(1)}" stroke="#16a34a" stroke-dasharray="4,4" stroke-width="1.2"/><text x="${padLeft + 4}" y="${(oy - 3).toFixed(1)}" fill="#16a34a" font-size="10">ORB High ₹${orbHigh.toFixed(2)}</text>`;
        }
        if (orbLow !== null) {
          const oy = padTop + chartH - ((orbLow - minVal) / range) * chartH;
          orbMarkup += `<line x1="${padLeft}" y1="${oy.toFixed(1)}" x2="${padLeft + chartW}" y2="${oy.toFixed(1)}" stroke="#dc2626" stroke-dasharray="4,4" stroke-width="1.2"/><text x="${padLeft + 4}" y="${(oy + 11).toFixed(1)}" fill="#dc2626" font-size="10">ORB Low ₹${orbLow.toFixed(2)}</text>`;
        }

        const lastPt = pts[pts.length - 1];
        setElText('market-chart-summary', `${sym}: ${candles.length} bars • Last ₹${Number(last.close).toFixed(2)} (${isUp ? '+' : ''}${((Number(last.close) - Number(first.close)) / (Number(first.close) || 1) * 100).toFixed(2)}%)`);

        svg.safeContent = `
          <defs>
            <linearGradient id="mktGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="${strokeCol}" stop-opacity="0.28"/>
              <stop offset="100%" stop-color="${strokeCol}" stop-opacity="0.02"/>
            </linearGradient>
          </defs>
          <text x="${padLeft - 6}" y="${padTop + 6}" text-anchor="end" fill="#64748b" font-size="10">₹${maxVal.toFixed(1)}</text>
          <text x="${padLeft - 6}" y="${padTop + chartH}" text-anchor="end" fill="#64748b" font-size="10">₹${minVal.toFixed(1)}</text>
          ${orbMarkup}
          <polygon class="chart-fade-in" points="${areaPts}" fill="url(#mktGrad)" />
          <polyline class="chart-draw-line" points="${polyStr}" fill="none" stroke="${strokeCol}" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
          <circle class="chart-pulse-dot" cx="${lastPt.x.toFixed(1)}" cy="${lastPt.y.toFixed(1)}" r="4" fill="${strokeCol}" stroke="#fff" stroke-width="2"/>
          <line id="mkt-crosshair" x1="0" y1="${padTop}" x2="0" y2="${padTop + chartH}" stroke="#94a3b8" stroke-dasharray="3,3" stroke-width="1" opacity="0"/>
          <circle id="mkt-hover-dot" cx="0" cy="0" r="4" fill="${strokeCol}" stroke="#fff" stroke-width="2" opacity="0"/>
        `;

        _attachSvgCrosshair(svg, pts, (best, rect) => {
          const ch = document.getElementById('mkt-crosshair');
          const hd = document.getElementById('mkt-hover-dot');
          if (!best) {
            if (ch) ch.setAttribute('opacity', '0');
            if (hd) hd.setAttribute('opacity', '0');
            if (tip) tip.style.display = 'none';
            return;
          }
          if (ch) {
            ch.setAttribute('x1', best.x.toFixed(1));
            ch.setAttribute('x2', best.x.toFixed(1));
            ch.setAttribute('opacity', '1');
          }
          if (hd) {
            hd.setAttribute('cx', best.x.toFixed(1));
            hd.setAttribute('cy', best.y.toFixed(1));
            hd.setAttribute('opacity', '1');
          }
          if (tip) {
            const ts = new Date(best.c.timestamp_utc).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit' });
            tip.textContent = `${sym} @ ${ts} IST • ₹${Number(best.c.close).toFixed(2)} (Vol ${Number(best.c.volume || 0).toLocaleString('en-IN')})`;
            tip.style.display = 'block';
            tip.style.left = Math.min(Math.max(8, best.x + 12), Math.max(8, rect.width - 210)) + 'px';
            tip.style.top = Math.max(6, best.y - 28) + 'px';
          }
        });
      } catch (e) {
        console.warn('Market candles chart error:', e);
      } finally {
        if (btn) {
          btn.textContent = orig;
          btn.disabled = false;
        }
      }
    }

    function renderRegimeBars(data) {
      const svg = document.getElementById('regime-bars-svg');
      if (!svg || !data) return;
      const w = svg.clientWidth || 600;
      const h = svg.clientHeight || 96;
      _setSvgViewBox(svg, w, h);
      const items = [
        { label: 'BULL', val: Number(data.bull_prob || 0) * 100, col: '#16a34a' },
        { label: 'NEUTRAL', val: Number(data.neutral_prob || 0) * 100, col: '#64748b' },
        { label: 'BEAR', val: Number(data.bear_prob || 0) * 100, col: '#dc2626' },
      ];
      if (items.every(item => item.val === 0)) {
        const emptyMessage = data.is_stale
          ? 'No live regime probabilities'
          : data.data_status === 'INSUFFICIENT_DATA'
            ? 'Insufficient candles for HMM'
            : 'No regime probabilities available';
        svg.safeContent = `<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">${emptyMessage}</text>`;
        return;
      }
      const padLeft = 72, padRight = 54, barW = Math.max(40, w - padLeft - padRight);
      svg.safeContent = items.map((it, idx) => {
        const y = 8 + idx * 28;
        const fillW = Math.max(2, (Math.min(100, Math.max(0, it.val)) / 100) * barW);
        return `
          <text x="0" y="${y + 13}" fill="#64748b" font-size="11" class="svg-bold">${it.label}</text>
          <rect x="${padLeft}" y="${y}" width="${barW}" height="16" rx="4" fill="#e2e8f0" opacity="0.45"/>
          <rect class="chart-bar-anim" x="${padLeft}" y="${y}" width="${fillW.toFixed(1)}" height="16" rx="4" fill="${it.col}"/>
          <text x="${padLeft + barW + 8}" y="${y + 12}" fill="${it.col}" font-size="11" class="svg-bold">${it.val.toFixed(1)}%</text>
        `;
      }).join('');
    }

    function renderStreamingDepthBars(book) {
      const svg = document.getElementById('streaming-depth-svg');
      if (!svg || !book) return;
      const w = svg.clientWidth || 700;
      const h = svg.clientHeight || 120;
      _setSvgViewBox(svg, w, h);
      const bids = Array.isArray(book.bids) ? book.bids.slice(0, 5) : [];
      const asks = Array.isArray(book.asks) ? book.asks.slice(0, 5) : [];
      if (bids.length === 0 && asks.length === 0) {
        svg.safeContent = '<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">Awaiting Level-2 depth levels...</text>';
        return;
      }
      const midX = w / 2;
      const halfW = Math.max(40, midX - 75);
      const maxQty = Math.max(
        1,
        ...bids.map(b => Number(b.quantity || 0)),
        ...asks.map(a => Number(a.quantity || 0))
      );
      let rows = `<line x1="${midX}" y1="4" x2="${midX}" y2="116" stroke="#cbd5e1" stroke-width="1"/>`;
      const n = Math.max(bids.length, asks.length, 5);
      for (let i = 0; i < n; i++) {
        const y = 8 + i * 22;
        const b = bids[i];
        const a = asks[i];
        if (b) {
          const bw = Math.max(2, (Number(b.quantity || 0) / maxQty) * halfW);
          rows += `<rect class="chart-bar-anim" x="${(midX - 6 - bw).toFixed(1)}" y="${y}" width="${bw.toFixed(1)}" height="14" rx="3" fill="#16a34a" opacity="0.82"/>`;
          rows += `<text x="${(midX - 10 - bw).toFixed(1)}" y="${y + 11}" text-anchor="end" fill="#16a34a" font-size="10">₹${Number(b.price).toFixed(1)} (${b.quantity})</text>`;
        }
        if (a) {
          const aw = Math.max(2, (Number(a.quantity || 0) / maxQty) * halfW);
          rows += `<rect class="chart-bar-anim" x="${(midX + 6).toFixed(1)}" y="${y}" width="${aw.toFixed(1)}" height="14" rx="3" fill="#dc2626" opacity="0.82"/>`;
          rows += `<text x="${(midX + 10 + aw).toFixed(1)}" y="${y + 11}" text-anchor="start" fill="#dc2626" font-size="10">₹${Number(a.price).toFixed(1)} (${a.quantity})</text>`;
        }
      }
      svg.safeContent = rows;
    }

    function renderEquityCurve(snapshots, startingCapital) {
      const svg = document.getElementById('equity-svg');
      const tip = document.getElementById('equity-chart-tooltip');
      if (!svg) return;
      if (!snapshots || snapshots.length === 0) {
        _setSvgViewBox(svg, 800, 160);
        svg.safeContent = '<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">No live MTM equity snapshots yet.</text>';
        return;
      }
      if (snapshots.length === 1) {
        snapshots = [snapshots[0], snapshots[0]];
      }
      const configuredCapital = Number(startingCapital ?? window._startingCapitalInr);
      const hasBaseCap = Number.isFinite(configuredCapital) && configuredCapital > 0;
      const baseCap = hasBaseCap ? configuredCapital : null;
      const vals = snapshots.map(s => Number(s.net_equity_inr));
      const minVal = Math.min(...vals, ...(hasBaseCap ? [baseCap * 0.99] : []));
      const maxVal = Math.max(...vals, ...(hasBaseCap ? [baseCap * 1.01] : []));
      const range = (maxVal - minVal) || 1;

      const w = svg.clientWidth || 800;
      const h = svg.clientHeight || 160;
      _setSvgViewBox(svg, w, h);
      const padTop = 15, padBottom = 25, padLeft = 52, padRight = 20;
      const chartW = Math.max(10, w - padLeft - padRight);
      const chartH = Math.max(10, h - padTop - padBottom);

      const pts = snapshots.map((s, idx) => {
        const x = padLeft + (idx / (snapshots.length - 1)) * chartW;
        const y = padTop + chartH - ((Number(s.net_equity_inr) - minVal) / range) * chartH;
        return { x, y, s };
      });

      const polylineStr = pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ');
      const areaPts = `${padLeft},${padTop + chartH} ${polylineStr} ${padLeft + chartW},${padTop + chartH}`;
      const baseY = hasBaseCap ? padTop + chartH - ((baseCap - minVal) / range) * chartH : null;
      const latestEq = Number(snapshots[snapshots.length - 1].net_equity_inr);
      const latestPnl = hasBaseCap ? latestEq - baseCap : null;
      const isPositive = latestPnl === null || latestPnl >= 0;
      const strokeColor = isPositive ? 'var(--teal)' : 'var(--amber)';
      const lastPt = pts[pts.length - 1];

      const pnlSummary = hasBaseCap
        ? ` • P&L vs starting capital: ${latestPnl >= 0 ? '+' : ''}₹${latestPnl.toFixed(2)}`
        : ' • Starting capital unavailable';
      setElText('equity-curve-summary', `Min: ₹${minVal.toLocaleString('en-IN', { maximumFractionDigits: 0 })} • Max: ₹${maxVal.toLocaleString('en-IN', { maximumFractionDigits: 0 })} • Current: ₹${latestEq.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${pnlSummary}`);

      svg.safeContent = `
        <defs>
          <linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${isPositive ? '#0d9488' : '#d97706'}" stop-opacity="0.3"/>
            <stop offset="100%" stop-color="${isPositive ? '#0d9488' : '#d97706'}" stop-opacity="0.02"/>
          </linearGradient>
        </defs>
        ${hasBaseCap ? `<line x1="${padLeft}" y1="${baseY.toFixed(1)}" x2="${padLeft + chartW}" y2="${baseY.toFixed(1)}" stroke="#cbd5e1" stroke-dasharray="4,4" stroke-width="1.2"/>
        <text x="${padLeft + 5}" y="${(baseY - 4).toFixed(1)}" fill="#64748b" font-size="10">₹${baseCap.toLocaleString('en-IN', { maximumFractionDigits: 0 })} Base</text>` : ''}
        <polygon class="chart-fade-in" points="${areaPts}" fill="url(#eqGrad)" />
        <polyline class="chart-draw-line" points="${polylineStr}" fill="none" stroke="${strokeColor}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
        <circle class="chart-pulse-dot" cx="${lastPt.x.toFixed(1)}" cy="${lastPt.y.toFixed(1)}" r="4" fill="${strokeColor}" stroke="#fff" stroke-width="2"/>
        <line id="eq-crosshair" x1="0" y1="${padTop}" x2="0" y2="${padTop + chartH}" stroke="#94a3b8" stroke-dasharray="3,3" stroke-width="1" opacity="0"/>
        <circle id="eq-hover-dot" cx="0" cy="0" r="4" fill="${strokeColor}" stroke="#fff" stroke-width="2" opacity="0"/>
      `;

      _attachSvgCrosshair(svg, pts, (best, rect) => {
        const ch = document.getElementById('eq-crosshair');
        const hd = document.getElementById('eq-hover-dot');
        if (!best) {
          if (ch) ch.setAttribute('opacity', '0');
          if (hd) hd.setAttribute('opacity', '0');
          if (tip) tip.style.display = 'none';
          return;
        }
        if (ch) {
          ch.setAttribute('x1', best.x.toFixed(1));
          ch.setAttribute('x2', best.x.toFixed(1));
          ch.setAttribute('opacity', '1');
        }
        if (hd) {
          hd.setAttribute('cx', best.x.toFixed(1));
          hd.setAttribute('cy', best.y.toFixed(1));
          hd.setAttribute('opacity', '1');
        }
        if (tip) {
          const eqVal = Number(best.s.net_equity_inr);
          const diff = hasBaseCap ? eqVal - baseCap : null;
          const ts = best.s.timestamp_utc ? new Date(best.s.timestamp_utc).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit' }) : '';
          const pnlText = hasBaseCap ? ` (${diff >= 0 ? '+' : ''}₹${diff.toFixed(2)})` : '';
          tip.textContent = `${ts ? ts + ' IST • ' : ''}₹${eqVal.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${pnlText}`;
          tip.style.display = 'block';
          tip.style.left = Math.min(Math.max(8, best.x + 12), Math.max(8, rect.width - 200)) + 'px';
          tip.style.top = Math.max(6, best.y - 28) + 'px';
        }
      });
    }

    function renderSectorPnlChart(sectors) {
      const svg = document.getElementById('sector-pnl-svg');
      if (!svg) return;
      if (!sectors || sectors.length === 0) {
        svg.safeContent = '<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">No sector attribution data recorded yet.</text>';
        return;
      }
      const w = svg.clientWidth || 720;
      const h = svg.clientHeight || 134;
      _setSvgViewBox(svg, w, h);
      const topSectors = sectors.slice(0, 8);
      const maxAbs = Math.max(1, ...topSectors.map(s => Math.abs(Number(s.net_pnl_inr || 0))));
      const midY = h / 2;
      const maxBarH = Math.max(16, (h / 2) - 24);
      const padLeft = 24, padRight = 24;
      const slotW = Math.max(30, (w - padLeft - padRight) / topSectors.length);
      const barW = Math.min(44, slotW * 0.58);

      let out = `<line x1="${padLeft}" y1="${midY}" x2="${w - padRight}" y2="${midY}" stroke="#cbd5e1" stroke-width="1"/>`;
      topSectors.forEach((s, idx) => {
        const pnl = Number(s.net_pnl_inr || 0);
        const barH = Math.max(3, (Math.abs(pnl) / maxAbs) * maxBarH);
        const cx = padLeft + idx * slotW + slotW / 2;
        const x = cx - barW / 2;
        const y = pnl >= 0 ? midY - barH : midY;
        const col = pnl >= 0 ? '#16a34a' : '#dc2626';
        const valY = pnl >= 0 ? y - 4 : y + barH + 11;
        out += `<rect class="chart-bar-v" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="3" fill="${col}" opacity="0.88"/>`;
        out += `<text x="${cx.toFixed(1)}" y="${valY.toFixed(1)}" text-anchor="middle" fill="${col}" font-size="10" class="svg-bold">${pnl >= 0 ? '+' : ''}₹${pnl.toFixed(0)}</text>`;
        out += `<text x="${cx.toFixed(1)}" y="${h - 4}" text-anchor="middle" fill="#64748b" font-size="10">${escapeHtml(String(s.sector || '').slice(0, 10))}</text>`;
      });
      svg.safeContent = out;
    }

    function renderRiskAllocationChart(allocations) {
      const svg = document.getElementById('risk-alloc-svg');
      if (!svg) return;
      if (!allocations || allocations.length === 0) {
        svg.safeContent = '<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">No current market data; allocation not calculated.</text>';
        return;
      }
      const w = svg.clientWidth || 380;
      const h = svg.clientHeight || 144;
      _setSvgViewBox(svg, w, h);
      const items = allocations.slice(0, 5);
      const padLeft = 82, padRight = 52, barW = Math.max(40, w - padLeft - padRight);
      const palette = ['#0d9488', '#2563eb', '#7c3aed', '#d97706', '#059669'];
      svg.safeContent = items.map((a, idx) => {
        const wt = Number(a.weight || 0) * 100;
        const y = 8 + idx * 26;
        const fillW = Math.max(3, (Math.min(100, Math.max(0, wt)) / 100) * barW);
        const col = palette[idx % palette.length];
        return `
          <text x="0" y="${y + 13}" fill="#334155" font-size="11" class="svg-bold">${escapeHtml(a.symbol)}</text>
          <rect x="${padLeft}" y="${y}" width="${barW}" height="15" rx="4" fill="#e2e8f0" opacity="0.45"/>
          <rect class="chart-bar-anim" x="${padLeft}" y="${y}" width="${fillW.toFixed(1)}" height="15" rx="4" fill="${col}"/>
          <text x="${padLeft + barW + 8}" y="${y + 12}" fill="${col}" font-size="11" class="svg-bold">${wt.toFixed(1)}%</text>
        `;
      }).join('');
    }

    function renderMarginStressGauge(stressRes) {
      const svg = document.getElementById('margin-stress-gauge-svg');
      if (!svg || !stressRes) return;
      const util = Math.min(100, Math.max(0, Number(stressRes.composite_utilization_pct || 0)));
      const w = svg.clientWidth || 320;
      const h = svg.clientHeight || 140;
      _setSvgViewBox(svg, w, h);
      const cx = w / 2, cy = 112, r = 74;
      const circumference = Math.PI * r;
      const offset = circumference * (1 - util / 100);
      const col = util <= 70 ? '#16a34a' : (util <= 85 ? '#d97706' : '#dc2626');
      const capAngle = Math.PI * (1 - 0.85);
      const capX = cx + r * Math.cos(capAngle);
      const capY = cy - r * Math.sin(capAngle);
      svg.safeContent = `
        <path d="M ${(cx - r).toFixed(1)} ${cy} A ${r} ${r} 0 0 1 ${(cx + r).toFixed(1)} ${cy}" fill="none" stroke="#e2e8f0" stroke-width="14" stroke-linecap="round"/>
        <path class="chart-arc-anim" d="M ${(cx - r).toFixed(1)} ${cy} A ${r} ${r} 0 0 1 ${(cx + r).toFixed(1)} ${cy}" fill="none" stroke="${col}" stroke-width="14" stroke-linecap="round" stroke-dasharray="${circumference.toFixed(1)}" stroke-dashoffset="${offset.toFixed(1)}"/>
        <circle cx="${capX.toFixed(1)}" cy="${capY.toFixed(1)}" r="3.5" fill="#0f172a"/>
        <text x="${cx}" y="${cy - 22}" text-anchor="middle" fill="${col}" font-size="22" class="svg-bold">${util.toFixed(1)}%</text>
        <text x="${cx}" y="${cy - 4}" text-anchor="middle" fill="#64748b" font-size="11">${stressRes.passed ? 'PASS (Cap 85%)' : 'BREACH (> 85%)'}</text>
      `;
    }

    function renderTickLatencySparkline(latencies) {
      const svg = document.getElementById('tick-latency-svg');
      if (!svg) return;
      const w = svg.clientWidth || 720;
      const h = svg.clientHeight || 88;
      _setSvgViewBox(svg, w, h);
      const vals = Array.isArray(latencies)
        ? latencies.map(v => (typeof v === 'object' && v !== null ? Number(v.latency_ms) : Number(v))).filter(Number.isFinite)
        : [];
        const computeVals = Array.isArray(latencies)
          ? latencies.map(v => (typeof v === 'object' && v !== null ? Number(v.compute_ms) : NaN)).filter(Number.isFinite)
          : [];
        const brokerVals = Array.isArray(latencies)
          ? latencies.map(v => (typeof v === 'object' && v !== null ? Number(v.broker_fetch_ms) : NaN)).filter(Number.isFinite)
          : [];
      if (vals.length === 0) {
        setElText('tick-latency-summary', 'No latency samples • SLA not evaluated');
        svg.safeContent = '<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">No tick latency samples yet.</text>';
        return;
      }
      const maxVal = Math.max(550, ...vals, ...computeVals, ...brokerVals);
      const padLeft = 42, padRight = 18, padTop = 10, padBottom = 14;
      const chartW = Math.max(10, w - padLeft - padRight);
      const chartH = Math.max(10, h - padTop - padBottom);
      const slaY = padTop + chartH - (500 / maxVal) * chartH;

      const pts = vals.map((v, i) => {
        const x = vals.length === 1 ? padLeft + chartW / 2 : padLeft + (i / (vals.length - 1)) * chartW;
        const y = padTop + chartH - (v / maxVal) * chartH;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      });
      const computePts = computeVals.map((v, i) => {
        const x = computeVals.length === 1 ? padLeft + chartW / 2 : padLeft + (i / (computeVals.length - 1)) * chartW;
        const y = padTop + chartH - (v / maxVal) * chartH;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      });
      const brokerPts = brokerVals.map((v, i) => {
        const x = brokerVals.length === 1 ? padLeft + chartW / 2 : padLeft + (i / (brokerVals.length - 1)) * chartW;
        const y = padTop + chartH - (v / maxVal) * chartH;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      });
      const latest = vals[vals.length - 1];
      const col = latest <= 500 ? '#0d9488' : '#dc2626';
      const latestCompute = computeVals.length ? computeVals[computeVals.length - 1] : null;
      const latestBroker = brokerVals.length ? brokerVals[brokerVals.length - 1] : null;
      setElText(
        'tick-latency-summary',
        `Samples: ${vals.length} • Total latest: ${latest.toFixed(1)} ms` +
        (latestCompute !== null ? ` • Compute: ${latestCompute.toFixed(1)} ms` : '') +
        (latestBroker !== null ? ` • Broker: ${latestBroker.toFixed(1)} ms` : '') +
        ` • Peak: ${Math.max(...vals).toFixed(1)} ms`
      );

      svg.safeContent = `
        <line x1="${padLeft}" y1="${slaY.toFixed(1)}" x2="${padLeft + chartW}" y2="${slaY.toFixed(1)}" stroke="#dc2626" stroke-dasharray="4,4" stroke-width="1.2"/>
        <text x="${padLeft - 4}" y="${(slaY + 4).toFixed(1)}" text-anchor="end" fill="#dc2626" font-size="9">500ms</text>
        <polyline class="chart-draw-line" points="${pts.join(' ')}" fill="none" stroke="${col}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
        ${computePts.length ? `<polyline points="${computePts.join(' ')}" fill="none" stroke="#f59e0b" stroke-width="1.4" stroke-dasharray="3,3"/>` : ''}
        ${brokerPts.length ? `<polyline points="${brokerPts.join(' ')}" fill="none" stroke="#38bdf8" stroke-width="1.2" stroke-dasharray="2,3"/>` : ''}
      `;
    }

    function renderBacktestCurve(trades, runId) {
      const svg = document.getElementById('bt-curve-svg');
      if (!svg) return;
      const w = svg.clientWidth || 720;
      const h = svg.clientHeight || 126;
      _setSvgViewBox(svg, w, h);
      if (!trades || trades.length === 0) {
        svg.safeContent = `<text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#64748b" font-size="12">${runId ? `No trades in run ${escapeHtml(runId)} to plot.` : 'No backtest trades to plot yet.'}</text>`;
        return;
      }
      let cum = 0;
      const ptsVal = [0, ...trades.map(t => (cum += Number(t.net_pnl_inr || 0)))];
      const minVal = Math.min(...ptsVal, 0);
      const maxVal = Math.max(...ptsVal, 0);
      const range = (maxVal - minVal) || 1;
      const padLeft = 52, padRight = 18, padTop = 14, padBottom = 18;
      const chartW = Math.max(10, w - padLeft - padRight);
      const chartH = Math.max(10, h - padTop - padBottom);
      const zeroY = padTop + chartH - ((0 - minVal) / range) * chartH;

      const pts = ptsVal.map((v, i) => {
        const x = padLeft + (i / (ptsVal.length - 1)) * chartW;
        const y = padTop + chartH - ((v - minVal) / range) * chartH;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      });
      const polyStr = pts.join(' ');
      const areaPts = `${padLeft},${zeroY.toFixed(1)} ${polyStr} ${padLeft + chartW},${zeroY.toFixed(1)}`;
      const isPos = cum >= 0;
      const col = isPos ? '#16a34a' : '#dc2626';

      svg.safeContent = `
        <defs>
          <linearGradient id="btGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${col}" stop-opacity="0.28"/>
            <stop offset="100%" stop-color="${col}" stop-opacity="0.02"/>
          </linearGradient>
        </defs>
        <line x1="${padLeft}" y1="${zeroY.toFixed(1)}" x2="${padLeft + chartW}" y2="${zeroY.toFixed(1)}" stroke="#cbd5e1" stroke-dasharray="4,4" stroke-width="1.2"/>
        <text x="${padLeft - 6}" y="${(zeroY + 4).toFixed(1)}" text-anchor="end" fill="#64748b" font-size="10">₹0</text>
        <polygon class="chart-fade-in" points="${areaPts}" fill="url(#btGrad)" />
        <polyline class="chart-draw-line" points="${polyStr}" fill="none" stroke="${col}" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
        <text x="${padLeft + chartW}" y="${padTop + 4}" text-anchor="end" fill="${col}" font-size="11" class="svg-bold">Cumulative: ${cum >= 0 ? '+' : ''}₹${cum.toFixed(2)}</text>
      `;
    }

    function renderOptionsRatchetGauge(p) {
      const svg = document.getElementById('options-ratchet-svg');
      if (!svg || !p) return;
      const entry = Number(p.entry_price || 0);
      const stop = Number(p.current_stop_price || entry * 0.75);
      const peak = Number(p.highest_price || entry);
      const target = Number(p.target_price_1 || entry * 1.25);
      const minP = Math.min(stop, entry * 0.75);
      const maxP = Math.max(target, peak);
      const range = (maxP - minP) || 1;
      const w = svg.clientWidth || 720;
      const h = svg.clientHeight || 84;
      _setSvgViewBox(svg, w, h);
      const padLeft = 24, padRight = 24, trackW = Math.max(80, w - padLeft - padRight);
      const posX = (val) => padLeft + ((val - minP) / range) * trackW;
      const stopX = posX(stop), entryX = posX(entry), peakX = posX(peak), tgtX = posX(target);

      svg.safeContent = `
        <rect x="${padLeft}" y="36" width="${trackW}" height="12" rx="6" fill="#e2e8f0"/>
        <rect class="chart-bar-anim" x="${stopX.toFixed(1)}" y="36" width="${Math.max(4, peakX - stopX).toFixed(1)}" height="12" rx="6" fill="#0d9488"/>
        <circle cx="${stopX.toFixed(1)}" cy="42" r="5" fill="#dc2626"/>
        <text x="${stopX.toFixed(1)}" y="24" text-anchor="middle" fill="#dc2626" font-size="10" class="svg-bold">Stop ₹${stop.toFixed(1)}</text>
        <circle cx="${entryX.toFixed(1)}" cy="42" r="5" fill="#334155"/>
        <text x="${entryX.toFixed(1)}" y="66" text-anchor="middle" fill="#334155" font-size="10">Entry ₹${entry.toFixed(1)}</text>
        <circle class="chart-pulse-dot" cx="${peakX.toFixed(1)}" cy="42" r="5.5" fill="#0d9488" stroke="#fff" stroke-width="1.5"/>
        <text x="${peakX.toFixed(1)}" y="24" text-anchor="middle" fill="#0d9488" font-size="10" class="svg-bold">Peak ₹${peak.toFixed(1)}</text>
        <circle cx="${tgtX.toFixed(1)}" cy="42" r="5" fill="#16a34a"/>
        <text x="${tgtX.toFixed(1)}" y="66" text-anchor="middle" fill="#16a34a" font-size="10" class="svg-bold">+25% ₹${target.toFixed(1)}</text>
      `;
    }

function _expEmptySvg(svg, msg) {
  svg.setAttribute('viewBox', '0 0 600 190');
  svg.safeContent = `<rect x="8" y="8" width="584" height="174" rx="6" fill="rgba(148,163,184,0.06)" stroke="#334155" stroke-dasharray="4 4"/>`
    + `<text x="300" y="99" text-anchor="middle" fill="#94a3b8" font-size="13">${escapeHtml(msg)}</text>`;
}

function renderExp2500PremiumChart(exp) {
  const svg = document.getElementById('exp2500-premium-svg');
  if (!svg) return;
  const trade = exp && exp.active_trade;
  const samples = (exp && Array.isArray(exp.trade_samples)) ? exp.trade_samples : [];
  if (!trade && samples.length === 0) {
    _expEmptySvg(svg, 'No active trade — waiting for ORB breakout');
    return;
  }
  const ref = trade || (exp.trades && exp.trades[0]) || {};
  const entry = Number(ref.entry_ask || 0);
  const sl = Number(ref.sl_price || entry * 0.65);
  const tp = Number(ref.tp_price || entry * 1.60);
  const bids = samples.map(s => Number(s.bid)).filter(Number.isFinite);
  if (bids.length === 0 && Number.isFinite(Number(ref.live_bid))) bids.push(Number(ref.live_bid));
  const allVals = [entry, sl, tp, ...bids].filter(v => Number.isFinite(v) && v > 0);
  const minV = Math.min(...allVals) * 0.96;
  const maxV = Math.max(...allVals) * 1.04;
  const span = (maxV - minV) || 1;
  const pL = 52, pR = 18, pT = 18, pB = 26;
  const cw = 600 - pL - pR, ch = 190 - pT - pB;
  const yOf = v => pT + (1 - (v - minV) / span) * ch;
  const xOf = i => bids.length <= 1 ? pL + cw / 2 : pL + (i / (bids.length - 1)) * cw;
  const pts = bids.map((v, i) => `${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(' ');
  const yE = yOf(entry), ySL = yOf(sl), yTP = yOf(tp);
  svg.setAttribute('viewBox', '0 0 600 190');
  svg.safeContent = `
    <line x1="${pL}" y1="${yTP.toFixed(1)}" x2="${600 - pR}" y2="${yTP.toFixed(1)}" stroke="#16a34a" stroke-dasharray="5 3" stroke-width="1.2"/>
    <text x="${pL - 6}" y="${(yTP + 4).toFixed(1)}" text-anchor="end" fill="#16a34a" font-size="10">TP ${tp.toFixed(1)}</text>
    <line x1="${pL}" y1="${yE.toFixed(1)}" x2="${600 - pR}" y2="${yE.toFixed(1)}" stroke="#94a3b8" stroke-dasharray="4 3" stroke-width="1.2"/>
    <text x="${pL - 6}" y="${(yE + 4).toFixed(1)}" text-anchor="end" fill="#94a3b8" font-size="10">E ${entry.toFixed(1)}</text>
    <line x1="${pL}" y1="${ySL.toFixed(1)}" x2="${600 - pR}" y2="${ySL.toFixed(1)}" stroke="#dc2626" stroke-dasharray="5 3" stroke-width="1.2"/>
    <text x="${pL - 6}" y="${(ySL + 4).toFixed(1)}" text-anchor="end" fill="#dc2626" font-size="10">SL ${sl.toFixed(1)}</text>
    ${bids.length >= 2 ? `<polyline fill="none" stroke="#14b8a6" stroke-width="2.2" points="${pts}"/>` : ''}
    ${bids.length >= 1 ? `<circle cx="${xOf(bids.length - 1).toFixed(1)}" cy="${yOf(bids[bids.length - 1]).toFixed(1)}" r="4" fill="#14b8a6"/>` : ''}
    <text x="300" y="182" text-anchor="middle" fill="#94a3b8" font-size="10">${escapeHtml(String(ref.symbol || ''))} • Live Bid ₹${bids.length ? bids[bids.length - 1].toFixed(2) : '—'}</text>
  `;
}

function renderExp2500NiftyChart(exp) {
  const svg = document.getElementById('exp2500-nifty-svg');
  if (!svg) return;
  const series = (exp && Array.isArray(exp.nifty_series)) ? exp.nifty_series : [];
  if (series.length < 2) {
    _expEmptySvg(svg, 'Awaiting session NIFTY 1m bars');
    return;
  }
  const closes = series.map(p => Number(p.close)).filter(Number.isFinite);
  const vwaps = series.map(p => Number(p.vwap)).filter(Number.isFinite);
  const orbH = exp.orb_high != null ? Number(exp.orb_high) : null;
  const orbL = exp.orb_low != null ? Number(exp.orb_low) : null;
  const allVals = [...closes, ...vwaps];
  if (orbH !== null) allVals.push(orbH);
  if (orbL !== null) allVals.push(orbL);
  const minV = Math.min(...allVals) * 0.9996;
  const maxV = Math.max(...allVals) * 1.0004;
  const span = (maxV - minV) || 1;
  const pL = 56, pR = 14, pT = 16, pB = 26;
  const cw = 600 - pL - pR, ch = 190 - pT - pB;
  const yOf = v => pT + (1 - (v - minV) / span) * ch;
  const xOf = i => pL + (i / (series.length - 1)) * cw;
  const spotPts = series.map((p, i) => `${xOf(i).toFixed(1)},${yOf(Number(p.close)).toFixed(1)}`).join(' ');
  const vwapPts = series.map((p, i) => `${xOf(i).toFixed(1)},${yOf(Number(p.vwap)).toFixed(1)}`).join(' ');
  let orbBand = '';
  if (orbH !== null && orbL !== null) {
    const yH = yOf(orbH), yL = yOf(orbL);
    orbBand = `<rect x="${pL}" y="${yH.toFixed(1)}" width="${cw}" height="${Math.max(2, yL - yH).toFixed(1)}" fill="rgba(56,189,248,0.12)"/>`
      + `<line x1="${pL}" y1="${yH.toFixed(1)}" x2="${600 - pR}" y2="${yH.toFixed(1)}" stroke="#38bdf8" stroke-dasharray="4 3" stroke-width="1"/>`
      + `<line x1="${pL}" y1="${yL.toFixed(1)}" x2="${600 - pR}" y2="${yL.toFixed(1)}" stroke="#38bdf8" stroke-dasharray="4 3" stroke-width="1"/>`;
  }
  const firstTs = series[0].ts_ist || '';
  const lastTs = series[series.length - 1].ts_ist || '';
  svg.setAttribute('viewBox', '0 0 600 190');
  svg.safeContent = `
    ${orbBand}
    <polyline fill="none" stroke="#f59e0b" stroke-width="1.4" stroke-dasharray="3 2" points="${vwapPts}"/>
    <polyline fill="none" stroke="#14b8a6" stroke-width="2" points="${spotPts}"/>
    <text x="${pL - 6}" y="${(pT + 6).toFixed(1)}" text-anchor="end" fill="#94a3b8" font-size="10">${maxV.toFixed(0)}</text>
    <text x="${pL - 6}" y="${(pT + ch).toFixed(1)}" text-anchor="end" fill="#94a3b8" font-size="10">${minV.toFixed(0)}</text>
    <text x="${pL}" y="182" text-anchor="start" fill="#94a3b8" font-size="10">${escapeHtml(firstTs)}</text>
    <text x="300" y="182" text-anchor="middle" fill="#94a3b8" font-size="10">NIFTY ${closes[closes.length - 1].toFixed(1)} • VWAP ${vwaps[vwaps.length - 1].toFixed(1)}</text>
    <text x="${600 - pR}" y="182" text-anchor="end" fill="#94a3b8" font-size="10">${escapeHtml(lastTs)}</text>
  `;
}

function renderExp2500WalletChart(exp) {
  const svg = document.getElementById('exp2500-wallet-svg');
  if (!svg) return;
  const curve = (exp && Array.isArray(exp.wallet_curve)) ? exp.wallet_curve : [];
  const floor = Number((exp && exp.wallet_floor_inr) || 4000);
  if (curve.length === 0) {
    _expEmptySvg(svg, 'Wallet equity unavailable');
    return;
  }
  const vals = curve.map(p => Number(p.wallet_inr)).filter(Number.isFinite);
  const minV = Math.min(floor * 0.96, ...vals) - 40;
  const maxV = Math.max(floor * 1.05, ...vals) + 40;
  const span = (maxV - minV) || 1;
  const pL = 58, pR = 16, pT = 18, pB = 26;
  const cw = 600 - pL - pR, ch = 190 - pT - pB;
  const yOf = v => pT + (1 - (v - minV) / span) * ch;
  const xOf = i => curve.length <= 1 ? pL + cw / 2 : pL + (i / (curve.length - 1)) * cw;
  const yF = yOf(floor);
  const pts = vals.map((v, i) => `${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(' ');
  const lastW = vals[vals.length - 1];
  const color = lastW > floor ? '#10b981' : '#ef4444';
  svg.setAttribute('viewBox', '0 0 600 190');
  svg.safeContent = `
    <line x1="${pL}" y1="${yF.toFixed(1)}" x2="${600 - pR}" y2="${yF.toFixed(1)}" stroke="#ef4444" stroke-dasharray="6 4" stroke-width="1.6"/>
    <text x="${600 - pR - 4}" y="${(yF - 5).toFixed(1)}" text-anchor="end" fill="#ef4444" font-size="10" class="svg-bold">STOP FLOOR ₹${floor.toFixed(0)}</text>
    ${vals.length >= 2 ? `<polyline fill="none" stroke="${color}" stroke-width="2.4" points="${pts}"/>` : ''}
    ${vals.map((v, i) => `<circle cx="${xOf(i).toFixed(1)}" cy="${yOf(v).toFixed(1)}" r="3.5" fill="${color}"/>`).join('')}
    <text x="${pL - 6}" y="${(pT + 6).toFixed(1)}" text-anchor="end" fill="#94a3b8" font-size="10">₹${maxV.toFixed(0)}</text>
    <text x="${pL - 6}" y="${(pT + ch).toFixed(1)}" text-anchor="end" fill="#94a3b8" font-size="10">₹${minV.toFixed(0)}</text>
    <text x="300" y="182" text-anchor="middle" fill="${color}" font-size="10" class="svg-bold">Wallet ₹${lastW.toFixed(2)} (${lastW > floor ? 'ABOVE FLOOR' : 'FLOOR BLOCKED'})</text>
  `;
}

