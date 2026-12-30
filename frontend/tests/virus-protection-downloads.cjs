// Synthetische Virenschutz-Fehlerfaelle fuer den vorhandenen Browser-Download.
// Es werden keine echten Mails, Zugänge oder Netzwerkdienste benutzt.
//
// Seit 1.103.0 gibt es keinen "Ungeprüft laden"-Weg mehr: download() wirft bei
// 403/503 einen ApiError MIT dem konkreten Servergrund und laedt nie erneut.
const assert = require('node:assert/strict');
const test = require('node:test');
const { loader } = require('./support/dom.cjs');

const { download } = loader()('src/lib/api');
const ANHANG = '/mail/1/messages/106/attachments/0?folder=INBOX';
const EXPORT = '/mail/1/export.mbox?folder=INBOX';

// Die Texte sind absichtlich als TEST markiert und leicht von echten
// Servermeldungen zu unterscheiden.
const FALL = {
  scanner: {
    status: 503,
    detail: 'TEST: Virenscanner nicht erreichbar – Download gesperrt',
    reason: 'scanner_unreachable',
  },
  gross: {
    status: 503,
    detail: 'TEST: Datei zu gross zum Virenscan – Download gesperrt',
    reason: 'too_large',
  },
  virus: {
    status: 403,
    detail: 'TEST: Virus gefunden (synthetische Signatur) – Download gesperrt',
    reason: 'infected',
  },
  grossHttp: {
    status: 413,
    detail: 'TEST: Anhang zu gross (> 100 MB)',
    reason: '',
  },
};

function jsonAntwort(status, detail, reason = '') {
  // So bildet der Test den neuen Server Aufbau ab: detail plus scan_reason/
  // scan_status auf der obersten JSON-Ebene.
  const body = { detail };
  if (reason) {
    body.scan_reason = reason;
    body.scan_status = reason === 'infected' ? 'infected' : 'error';
  }
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function dateiAntwort() {
  return new Response(new Blob(['synthetischer Anhang']), {
    status: 200,
    headers: {
      'content-type': 'application/octet-stream',
      'content-disposition': "attachment; filename*=UTF-8''Test-Anhang.pdf",
    },
  });
}

async function mitFetch(antworten, ausfuehren) {
  const altesFetch = globalThis.fetch;
  const alterClick = window.HTMLAnchorElement.prototype.click;
  const aufrufe = [];
  const downloads = [];
  const warteschlange = [...antworten];
  globalThis.fetch = async (url) => {
    aufrufe.push(String(url));
    assert.ok(warteschlange.length > 0, `Unerwarteter zusätzlicher Aufruf: ${url}`);
    return warteschlange.shift();
  };
  window.HTMLAnchorElement.prototype.click = function () {
    downloads.push(this.download);
  };
  try {
    await ausfuehren({ aufrufe, downloads });
    assert.equal(warteschlange.length, 0, 'Nicht alle synthetischen Antworten wurden verbraucht');
  } finally {
    globalThis.fetch = altesFetch;
    window.HTMLAnchorElement.prototype.click = alterClick;
  }
}

async function fehlerPruefen(promise, fall) {
  await assert.rejects(promise, (fehler) => {
    assert.equal(fehler.name, 'ApiError');
    assert.equal(fehler.status, fall.status);
    assert.equal(fehler.message, fall.detail);
    return true;
  });
}

// Gemeinsam fuer alle drei Sperrgruende: GENAU ein Request, kein zweiter
// ungepruefter Request, keine Rueckfrage, kein Download.
async function pruefeSperre(fall, url = ANHANG) {
  await mitFetch([jsonAntwort(fall.status, fall.detail, fall.reason)], async ({ aufrufe, downloads }) => {
    await fehlerPruefen(download(url), fall);
    assert.deepEqual(aufrufe, [`/api/v1${url}`]);
    assert.ok(aufrufe.every((u) => !u.includes('ungeprueft') && !u.includes('unchecked')),
      'Kein Request darf den entfernten Parameter enthalten');
    assert.deepEqual(downloads, [], 'Bei einer Sperre darf nichts heruntergeladen werden');
  });
}

test('Fall 1: Scanner nicht erreichbar – Grund sichtbar, kein zweiter Request', async () => {
  await pruefeSperre(FALL.scanner);
});

test('Fall 2: Datei zu gross zum Pruefen – Grund sichtbar, kein zweiter Request', async () => {
  await pruefeSperre(FALL.gross);
});

test('Fall 3: Virus gefunden – Grund sichtbar, kein ungepruefter Fallback', async () => {
  await pruefeSperre(FALL.virus);
});

test('413-Pfad wird unveraendert weitergereicht, ohne Scanner-Rueckfrage', async () => {
  await mitFetch([jsonAntwort(FALL.grossHttp.status, FALL.grossHttp.detail)], async ({ aufrufe }) => {
    await fehlerPruefen(download(ANHANG), FALL.grossHttp);
    assert.deepEqual(aufrufe, [`/api/v1${ANHANG}`]);
  });
});

test('mbox-Export: Serverfehler mit Betreff+UID wird direkt angezeigt', async () => {
  const detail = 'TEST: Virus gefunden (synthetische Signatur) – Download gesperrt'
    + ' — Betreff: Synthetischer Test, UID: 106, Ordner: INBOX, Absender: sender@example.com';
  await mitFetch([jsonAntwort(403, detail, 'infected')], async ({ aufrufe, downloads }) => {
    await assert.rejects(download(EXPORT), (fehler) => {
      assert.equal(fehler.name, 'ApiError');
      assert.equal(fehler.status, 403);
      // Der Browser zeigt den Servertext ungefiltert: Betreff und UID sind darin.
      assert.equal(fehler.message, detail);
      assert.ok(fehler.message.includes('Betreff: Synthetischer Test'));
      assert.ok(fehler.message.includes('UID: 106'));
      return true;
    });
    assert.deepEqual(aufrufe, [`/api/v1${EXPORT}`]);
    assert.deepEqual(downloads, []);
  });
});

test('Normaler Download ohne Sperre funktioniert weiterhin', async () => {
  await mitFetch([dateiAntwort()], async ({ aufrufe, downloads }) => {
    await download(ANHANG);
    assert.deepEqual(aufrufe, [`/api/v1${ANHANG}`]);
    assert.deepEqual(downloads, ['Test-Anhang.pdf']);
  });
});
