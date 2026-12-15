/**
 * バーコードスキャン一括受信 Webアプリ (Google Apps Script)
 * - 「アクセスできるユーザー: 自分のみ」でのブラウザ経由フォームPOST送信に対応
 * - セル単位アクセスを避け、2次元配列 + setValues() で一括書き込みを行います
 */

const SHEET_NAME = 'ScanLog';
const HEADERS = ['読み取り日時', 'バーコード', '担当者', 'ロケーション', '在庫場所(G列)', 'メモ', '送信日時'];
const CALLBACK_URL_PATTERN = /^http:\/\/127\.0\.0\.1:\d+\/callback\?token=[A-Za-z0-9_-]+$/;

/**
 * POSTリクエストを受け取り、スプレッドシートへ一括追記する。
 * @param {GoogleAppsScript.Events.DoPost} e
 */
function doPost(e) {
  const isFormPost = Boolean(e && e.parameter && e.parameter.payload);
  const callbackUrl = (e && e.parameter && e.parameter.callback_url) ? String(e.parameter.callback_url) : '';
  const lock = LockService.getScriptLock();

  try {
    if (!lock.tryLock(15000)) {
      return buildResponse(isFormPost, callbackUrl, false, 0, '', '他処理の実行中です。再度送信してください。');
    }

    const rawJson = isFormPost
      ? String(e.parameter.payload)
      : (e && e.postData && e.postData.contents ? String(e.postData.contents) : '');

    if (!rawJson) {
      return buildResponse(isFormPost, callbackUrl, false, 0, '', '送信データが空です。');
    }

    const payload = JSON.parse(rawJson);
    const records = payload.records;
    if (!Array.isArray(records) || records.length === 0) {
      return buildResponse(isFormPost, callbackUrl, false, 0, '', 'records配列が空または不正です。');
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    let sheet = ss.getSheetByName(SHEET_NAME);
    if (!sheet) {
      sheet = ss.insertSheet(SHEET_NAME);
      sheet.getRange(1, 1, 1, HEADERS.length).setValues([HEADERS]);
      sheet.setFrozenRows(1);
    } else if (sheet.getLastRow() === 0) {
      sheet.getRange(1, 1, 1, HEADERS.length).setValues([HEADERS]);
      sheet.setFrozenRows(1);
    }

    const sentAt = Utilities.formatDate(new Date(), Session.getScriptTimeZone(), 'yyyy-MM-dd HH:mm:ss');

    const rows = records.map(function (rec) {
      return [
        String(rec.scanned_at || ''),
        String(rec.barcode || ''),
        String(rec.operator || ''),
        String(rec.location || ''),
        String(rec.inventory_location || ''),
        String(rec.memo || ''),
        sentAt
      ];
    });

    const startRow = sheet.getLastRow() + 1;
    const targetRange = sheet.getRange(startRow, 1, rows.length, HEADERS.length);
    // バーコード列（2列目）の先頭ゼロ欠落を防止
    sheet.getRange(startRow, 2, rows.length, 1).setNumberFormat('@');
    targetRange.setValues(rows);

    return buildResponse(isFormPost, callbackUrl, true, rows.length, sentAt, '');
  } catch (err) {
    const errMsg = String(err && err.message ? err.message : err);
    return buildResponse(isFormPost, callbackUrl, false, 0, '', errMsg);
  } finally {
    lock.releaseLock();
  }
}

/**
 * 疎通確認用
 */
function doGet() {
  return createJsonResponse({ status: 'ok', message: 'BarcodeScanner GAS endpoint is active.' });
}

/**
 * ブラウザ経由POSTならHTML完了画面、API直叩きならJSONを返す。
 */
function buildResponse(isFormPost, callbackUrl, isOk, inserted, sentAt, errorMessage) {
  if (!isFormPost) {
    if (isOk) {
      return createJsonResponse({ status: 'ok', inserted: inserted, sent_at: sentAt });
    }
    return createJsonResponse({ status: 'error', message: errorMessage });
  }

  const safeCallback = CALLBACK_URL_PATTERN.test(callbackUrl) ? callbackUrl : '';
  const notifyUrl = safeCallback
    ? safeCallback +
      '&status=' + (isOk ? 'ok' : 'error') +
      '&inserted=' + encodeURIComponent(String(inserted)) +
      '&message=' + encodeURIComponent(errorMessage || '')
    : '';

  const title = isOk ? '送信完了' : '送信エラー';
  const headingColor = isOk ? '#15803d' : '#b91c1c';
  const summary = isOk
    ? 'スプレッドシートへ ' + inserted + ' 件の一括登録が完了しました。（' + escapeHtml(sentAt) + '）'
    : 'エラーが発生しました: ' + escapeHtml(errorMessage);

  const html = [
    '<!DOCTYPE html>',
    '<html lang="ja">',
    '<head>',
    '<meta charset="utf-8">',
    '<title>' + title + '</title>',
    '<style>',
    'body{font-family:"Yu Gothic UI",sans-serif;background:#f8fafc;color:#1e293b;padding:32px;}',
    '.card{max-width:520px;margin:40px auto;background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:24px;}',
    'h2{margin-top:0;color:' + headingColor + ';}',
    '.note{color:#475569;font-size:14px;margin-top:14px;}',
    '</style>',
    '</head>',
    '<body>',
    '<div class="card">',
    '<h2>' + title + '</h2>',
    '<p>' + summary + '</p>',
    '<p class="note">デスクトップアプリへ結果を通知しています。このタブは閉じて構いません。</p>',
    '</div>',
    notifyUrl
      ? '<script>try{fetch(' + JSON.stringify(notifyUrl) + ',{mode:"no-cors"}).catch(function(){});}catch(e){}</script>'
      : '',
    '</body>',
    '</html>'
  ].join('\n');

  return HtmlService.createHtmlOutput(html).setTitle(title);
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function createJsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
