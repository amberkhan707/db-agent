import { request } from '../api/client.js';

let plotlyReady;
function loadPlotly() {
  if (window.Plotly) return Promise.resolve();
  if (!plotlyReady) plotlyReady = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = '/assets/plotly.min.js';
    script.onload = resolve;
    script.onerror = () => { plotlyReady = null; script.remove(); reject(new Error('The chart library could not be loaded.')); };
    document.head.append(script);
  });
  return plotlyReady;
}

export function chartSection(query) {
  const section = document.createElement('section');
  section.className = 'report-section';
  section.innerHTML = `<div class="section-heading"><h2></h2><select class="chart-selector" aria-label="Chart measurement" hidden></select></div><div class="chart-frame"><div class="plot" aria-label="Interactive data chart"></div><p class="chart-caption" role="status">Loading chart…</p></div>`;
  section.querySelector('h2').textContent = query.chart_type || 'Chart';
  const selector = section.querySelector('select');
  const plot = section.querySelector('.plot');
  const caption = section.querySelector('.chart-caption');
  let requestNumber = 0;
  let controller;
  let disposed = false;
  let drawing = false;
  let listening = false;
  let debounce;

  async function draw(range) {
    const number = ++requestNumber;
    controller?.abort();
    controller = new AbortController();
    caption.textContent = 'Loading chart…';
    try {
      const parameters = new URLSearchParams({ series: selector.value || '0' });
      if (range) { parameters.set('start', range[0]); parameters.set('end', range[1]); }
      const data = await request(`/api/queries/${query.id}/chart?${parameters}`, undefined, { signal: controller.signal });
      await loadPlotly();
      if (disposed || number !== requestNumber) return;
      if (!selector.options.length) {
        data.series.forEach((name, index) => { const option = document.createElement('option'); option.value = index; option.textContent = name; selector.append(option); });
        selector.hidden = data.series.length <= 1;
      }
      const bars = data.kind === 'Bar Chart';
      const timeline = data.kind === 'Timeline Chart';
      // Explicit UTC calendar strings prevent the browser's timezone shifting labels.
      const calendarTime = value => typeof value === 'number' ? new Date(value).toISOString().slice(0, -1) : value;
      const trace = { x: bars ? data.x : data.x.map(calendarTime), y: data.y, type: bars ? 'bar' : 'scatter',
        mode: timeline || data.x.length === 1 ? 'markers' : 'lines',
        line: { color: '#386d67', width: 1.8 },
        marker: { color: bars ? ['#386d67', '#b4c4c0'] : '#386d67', size: 7 },
        hovertemplate: bars ? '%{x}<br>%{y:,} records<extra></extra>' : '%{x|%d %b %Y, %H:%M:%S}<br>%{y}<extra></extra>' };
      const layout = { autosize: true, height: window.innerWidth < 760 ? 290 : 320,
        margin: { t: 30, r: 24, b: 62, l: 72 }, paper_bgcolor: '#fff', plot_bgcolor: '#fff',
        font: { family: 'Segoe UI, Arial, sans-serif', size: 11, color: '#687675' },
        showlegend: false, dragmode: 'zoom', hovermode: 'closest', bargap: .55,
        xaxis: { title: { text: data.x_label, font: { size: 10 }, standoff: 15 }, type: bars ? 'category' : 'date',
          showgrid: false, showline: true, linecolor: '#dfe6e4', automargin: true },
        yaxis: { title: { text: data.y_label, font: { size: 11 }, standoff: 12 },
          gridcolor: '#edf1f0', zerolinecolor: '#dfe6e4', automargin: true,
          ...(bars ? { rangemode: 'tozero', tickformat: ',d', dtick: Math.max(1, Math.ceil(Math.max(0, ...data.y) / 6)) } : {}), ...(timeline ? { type: 'category' } : {}) } };
      if (range) layout.xaxis.range = range.map(calendarTime);
      drawing = true;
      await window.Plotly.react(plot, [trace], layout, { responsive: true, displaylogo: false, scrollZoom: false,
        modeBarButtonsToRemove: ['select2d', 'lasso2d', 'toImage'], displayModeBar: true });
      drawing = false;
      caption.textContent = data.x.length === 0 ? 'No chart points are available in this range. Use Reset axes to return.'
        : data.sampled ? `Overview of ${Number(data.total_points).toLocaleString()} points; peaks retained. Zoom in for more detail.`
        : bars ? 'Matching record counts by state. Hover over a bar to see its value.'
        : 'Hover to inspect values. Drag to zoom; double-click to reset.';
      if (!listening) {
        listening = true;
        plot.on('plotly_relayout', event => {
          if (drawing || bars || timeline || disposed) return;
          const rangeValue = event['xaxis.range'] || [event['xaxis.range[0]'], event['xaxis.range[1]']];
          if (!event['xaxis.autorange'] && rangeValue[0] === undefined) return;
          const time = value => typeof value === 'number' ? value : Date.parse(value.replace(' ', 'T').replace(/Z$/, '') + 'Z');
          const next = event['xaxis.autorange'] ? null : rangeValue.map(time);
          if (next && next.some(value => !Number.isFinite(value))) return;
          clearTimeout(debounce);
          debounce = setTimeout(() => draw(next), 200);
        });
      }
    } catch (error) {
      drawing = false;
      if (error.name !== 'AbortError' && !disposed && number === requestNumber) caption.textContent = error.message;
    }
  }
  selector.addEventListener('change', () => draw());
  const observer = new ResizeObserver(() => { if (window.Plotly && plot.data && !disposed) window.Plotly.Plots.resize(plot); });
  observer.observe(plot);
  if (query.has_chart) draw();
  else { plot.hidden = true; caption.textContent = 'No chart is available for this result.'; selector.hidden = true; }
  return { element: section, dispose() { disposed = true; controller?.abort(); clearTimeout(debounce); observer.disconnect(); if (window.Plotly && plot.data) window.Plotly.purge(plot); } };
}
