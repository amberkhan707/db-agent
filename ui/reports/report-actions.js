export function reportActions(query, onDecision) {
  const section = document.createElement('section');
  section.className = 'decision-panel';
  section.setAttribute('aria-label', 'Report actions');
  if (query.status === 'working') {
    section.innerHTML = '<div><h2 role="status"></h2><p></p></div>';
    section.querySelector('h2').textContent = query.progress || 'Preparing Results...';
    section.querySelector('p').textContent = query.generate_report === true ? 'Preparing your PDF report and complete CSV export.' : 'Your analysis will remain available here.';
  } else if (query.can_download_pdf) {
    section.classList.add('report-complete');
    section.innerHTML = `<div><h2><svg aria-hidden="true"><use href="/ui/assets/icons.svg#check"></use></svg>Your report is ready</h2><p>Download your analysis report or the complete dataset.</p></div><div class="action-buttons"><a class="button primary" download><svg aria-hidden="true"><use href="/ui/assets/icons.svg#file"></use></svg>Download PDF</a><a class="button secondary" download><svg aria-hidden="true"><use href="/ui/assets/icons.svg#download"></use></svg>Download CSV</a></div>`;
    const links = section.querySelectorAll('a');
    links[0].href = query.downloads.pdf.url;
    links[1].href = query.downloads.csv.url;
  } else if (query.decision?.type === 'report_decision') {
    section.innerHTML = `<div><h2>Generate Report?</h2><p>Create a PDF of this analysis and a full CSV export.</p><p class="action-error" role="alert"></p></div><div class="action-buttons"><button type="button" class="button primary" data-decision="YES">Yes</button><button type="button" class="button secondary" data-decision="NO">No</button></div>`;
    section.querySelector('.action-error').textContent = query.decision.validation_error || '';
    section.querySelectorAll('button').forEach(button => button.addEventListener('click', async () => {
      section.querySelectorAll('button').forEach(item => { item.disabled = true; });
      try { await onDecision(query, button.dataset.decision); }
      catch (error) {
        section.querySelector('.action-error').textContent = error.message;
        section.querySelectorAll('button').forEach(item => { item.disabled = false; });
      }
    }));
  } else {
    section.className = 'report-declined';
    section.innerHTML = '<svg aria-hidden="true"><use href="/ui/assets/icons.svg#check"></use></svg><span></span>';
    section.querySelector('span').textContent = query.generate_report === false
      ? 'Report skipped. Your analysis and data remain available here.'
      : 'Your analysis remains available above.';
  }
  return section;
}
