/**
 * Formula Watch -> Google Sheet receiver (Google Apps Script).
 *
 * Setup (once):
 *   1. Create a Google Sheet. Extensions > Apps Script. Replace everything there with this file.
 *   2. Set SECRET below to the SHEET_SECRET value from household-mcp's .env. Save.
 *   3. Deploy > New deployment > type "Web app". Execute as: Me. Who has access: Anyone. Deploy, authorize.
 *   4. Copy the web app URL (ends in /exec) into .env as SHEET_WEBHOOK_URL.
 *
 * Each daily run rewrites the "Latest" tab and adds one row to "History".
 */
const SECRET = 'PASTE_SHEET_SECRET_HERE';

// Fallback only: each run sends its own column list (data.headers), so new columns need no redeploy.
const LATEST_HEADERS = ['Status', 'Store', 'Retailer', 'Address', 'Phone', 'Price', 'Aisle', 'Link'];
const HISTORY_HEADERS = ['Checked at', 'Places in stock', 'In stock at', 'Out of stock', 'Check failed'];

function doPost(e) {
  let data;
  try {
    data = JSON.parse(e.postData.contents);
  } catch (err) {
    return reply({ ok: false, error: 'bad json' });
  }
  if (data.secret !== SECRET) return reply({ ok: false, error: 'bad secret' });

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  writeLatest(sheet(ss, 'Latest'), data);
  const history = sheet(ss, 'History');
  if (history.getLastRow() === 0) header(history, HISTORY_HEADERS);
  history.appendRow([
    new Date(data.checked_at), data.in_stock_count, data.in_stock_at, data.out_count, data.error_count,
  ]);
  return reply({ ok: true });
}

function writeLatest(sh, data) {
  sh.clear();
  const headers = data.headers || LATEST_HEADERS;
  sh.getRange(1, 1).setValue(data.headline).setFontWeight('bold').setFontSize(14);
  sh.getRange(2, 1).setValue('Checked ' + data.checked_label + ' | ' + data.scope).setFontColor('#666666');
  sh.getRange(4, 1, 1, headers.length).setValues([headers]).setFontWeight('bold');
  const rows = data.rows || [];
  if (rows.length) {
    sh.getRange(5, 1, rows.length, headers.length).setValues(rows);
    rows.forEach((r, i) => {
      const range = sh.getRange(5 + i, 1, 1, headers.length);
      if (r[0].indexOf('IN STOCK') === 0 || r[0].indexOf('LOW') === 0) range.setBackground('#d9f2df').setFontWeight('bold');
      else if (r[0] === 'Check failed') range.setFontColor('#999999');
    });
  }
  const note = 5 + rows.length + 1;
  sh.getRange(note, 1).setValue(data.note || 'Store stock can lag the shelf; call before driving over.')
    .setFontColor('#666666');
  sh.setFrozenRows(4);
  sh.autoResizeColumns(1, headers.length);
}

function sheet(ss, name) {
  return ss.getSheetByName(name) || ss.insertSheet(name);
}

function header(sh, cols) {
  sh.getRange(1, 1, 1, cols.length).setValues([cols]).setFontWeight('bold');
  sh.setFrozenRows(1);
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
