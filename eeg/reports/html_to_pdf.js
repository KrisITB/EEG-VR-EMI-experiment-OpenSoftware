const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');
const { chromium } = require('playwright');

function escapeHtml(value) {
  return String(value || '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

async function main() {
  const [htmlPath, pdfPath, reportId] = process.argv.slice(2);
  if (!htmlPath || !pdfPath || !/^[A-Za-z0-9_.-]+$/.test(reportId || '')) {
    throw new Error('usage: html_to_pdf.js <document.html> <document.pdf> <document_id>');
  }
  const resolvedHtml = path.resolve(htmlPath);
  const resolvedPdf = path.resolve(pdfPath);
  if (!fs.statSync(resolvedHtml).isFile() || path.dirname(resolvedHtml) !== path.dirname(resolvedPdf)) {
    throw new Error('HTML and PDF must be files in the same report directory');
  }
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1240, height: 1754 }, deviceScaleFactor: 1 });
    await page.goto(pathToFileURL(resolvedHtml).href, { waitUntil: 'load' });
    await page.emulateMedia({ media: 'print' });
    const diagnostics = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
      figureCount: document.querySelectorAll('figure').length,
      tableCount: document.querySelectorAll('table').length,
      printWarningText: document.querySelector('.print-warning')?.textContent?.trim() || '',
    }));
    await page.pdf({
      path: resolvedPdf,
      format: 'A4',
      landscape: false,
      printBackground: true,
      preferCSSPageSize: true,
      displayHeaderFooter: true,
      headerTemplate: `<div style="width:100%;font:9px Arial;color:#9f2424;text-align:center;padding:0 13mm;border-bottom:.5px solid #efcaca">${escapeHtml(diagnostics.printWarningText)}</div>`,
      footerTemplate: `<div style="width:100%;font:8px Arial;color:#5c677d;padding:0 13mm;display:flex;justify-content:space-between"><span>${reportId}</span><span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>`,
      margin: { top: '14mm', right: '13mm', bottom: '17mm', left: '13mm' },
      tagged: true,
      outline: true,
    });
    process.stdout.write(JSON.stringify({
      chromiumVersion: browser.version(),
      playwrightVersion: require('playwright/package.json').version,
      nodeVersion: process.version,
      diagnostics,
    }));
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  process.stderr.write(String(error && error.stack ? error.stack : error));
  process.exit(1);
});
