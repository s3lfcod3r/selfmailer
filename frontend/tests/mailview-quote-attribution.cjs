// Zitat-Kopfzeile "Am ... schrieb ..." - Recognition-Fix vom 24.12.2026.
// Laeuft ohne Browser und ohne Netz (Loader aus support/dom.cjs + jsdom).
// Alle Texte sind erfunden.
const assert = require('node:assert/strict');
const test = require('node:test');
const { loader } = require('./support/dom.cjs');

const mv = loader()('src/lib/mailview');

test('zweistellige Jahreszahl wird erkannt', () => {
  const html = '<p>Hallo zusammen,<br>hier meine neue Antwort.</p>' +
    'Am 22.12.26 um 13:23 schrieb Mona:<br>Altes';
  const out = mv.trimQuotedHtml(html);
  assert.equal(out.trimmed, true);
  assert.match(out.html, /neue Antwort/);
  assert.doesNotMatch(out.html, /Altes/);
});

test('"hat ... geschrieben" wird erkannt', () => {
  const html = '<p>Neu.</p>Am 22. Dezember 2026 um 10:00 hat Mona geschrieben:<br>Alt';
  const out = mv.trimQuotedHtml(html);
  assert.equal(out.trimmed, true);
  assert.doesNotMatch(out.html, /Alt</);
});

test('normaler Text mit "Am" ohne Jahr wird NICHT abgeschnitten', () => {
  const html = '<p>Am Montag treffen wir uns um 10 Uhr im Kino.</p>';
  const out = mv.trimQuotedHtml(html);
  assert.equal(out.trimmed, false);
  assert.match(out.html, /Kino/);
});

test('Jahr ohne Attributionsverb schneidet nicht', () => {
  const html = '<p>Am 01.01.2026 wurde das Projekt gestartet. Viele Gruesse.</p>';
  const out = mv.trimQuotedHtml(html);
  assert.equal(out.trimmed, false);
  assert.match(out.html, /gestartet/);
});