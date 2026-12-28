export async function loadBranding() {
  try {
    const response = await fetch('/ui/config.json');
    if (!response.ok) return;
    const config = await response.json();
    for (const [id, source] of [['energy-logo', config.digital_energy_logo], ['neural-logo', config.neuralgrid_logo]]) {
      if (!source?.startsWith('/ui/')) continue;
      const image = document.getElementById(id);
      image.onload = () => { image.hidden = false; image.nextElementSibling.hidden = true; };
      image.onerror = () => { image.hidden = true; image.nextElementSibling.hidden = false; };
      image.src = source;
    }
  } catch { /* Keep the readable branding until logo files are provided. */ }
}
