// Globale Suche (Strg+K) und Fehlermeldungen bei Sammelaktionen (1.100.0).
// Echte Komponenten, synthetische APIs; kein Browser, kein Backend.
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript-api');
const vm = require('node:vm');
const { React, loader, mount, settle, click, input, deferred } = require('./support/dom.cjs');
const h = React.createElement;

const root = path.resolve(__dirname, '..');

const ACCOUNTS = [
  { id: 1, label: 'Privat', email: 'a@example.com' },
  { id: 2, label: 'Arbeit', email: 'b@example.com' },
];

function msg(uid, extra = {}) {
  return {
    uid, folder: 'Archiv/2024', account_id: 1, seen: true,
    subject: `Betreff ${uid}`, from: `absender${uid}@example.com`,
    date: '2024-06-20T17:24:00Z', snippet: '', has_attachments: false, ...extra,
  };
}

function setup(apiGet, mocks = {}) {
  localStorage.clear(); localStorage.setItem('selfmailer.lang', 'de');
  const load = loader({ 'src/lib/api.ts': { api: { get: apiGet }, fetchHealth: async () => ({ version: 'test' }) }, ...mocks });
  const { LangProvider } = load('src/lib/i18n');
  const { DialogHost } = load('src/lib/dialog');
  return { load, wrap: (component) => h(LangProvider, null, component, h(DialogHost)) };
}

function rows() {
  return [...document.querySelectorAll('button.mail-row')];
}

// --- Punkt 4: GlobalSearch ----------------------------------------------------

test('global search shows real server-shaped hits per account as clickable buttons', async () => {
  const opened = [];
  const { load, wrap } = setup(async (url) => {
    if (url.startsWith('/mail/1/search')) {
      return { items: [msg('11'), msg('12')], folders_searched: 3, folders_total: 3, timed_out: false, truncated: false };
    }
    return { items: [], folders_searched: 1, folders_total: 1, timed_out: false, truncated: false };
  });
  const { GlobalSearch } = load('src/components/GlobalSearch');
  const stop = await mount(wrap(h(GlobalSearch, {
    accounts: ACCOUNTS, onClose() {}, onOpen: (acc, m) => opened.push([acc, m.uid, m.folder]),
  })));
  try {
    await input(document.querySelector('input'), 'rechnung');
    await settle(700);
    // Serverform mit `items` (nicht `results`): Treffer muessen sichtbar sein.
    const found = rows();
    assert.equal(found.length, 2);
    assert.ok(found[0].textContent.includes('Betreff 11'));
    assert.ok(found[0].textContent.includes('absender11@example.com'));
    assert.ok(found[0].textContent.includes('24'));               // listDate (Tag/Monat/Jahr)
    assert.equal(found[0].querySelectorAll('.mail-folder-tag').length, 1);
    assert.ok(found[0].querySelector('.mail-folder-tag').textContent.includes('2024'));
    // Klick meldet Konto, UID und Ordner.
    await click(found[1]);
    assert.deepEqual(opened, [[1, '12', 'Archiv/2024']]);
    // Rahmen wie die anderen Fenster.
    assert.ok(document.querySelector('.modal.card.stack'));
  } finally { await stop(); }
});

test('global search names failed accounts and reports timeouts as incomplete', async () => {
  const { load, wrap } = setup(async (url) => {
    if (url.startsWith('/mail/2/search')) throw new Error('offline');
    return { items: [], folders_searched: 1, folders_total: 4, timed_out: true, truncated: false };
  });
  const { GlobalSearch } = load('src/components/GlobalSearch');
  const stop = await mount(wrap(h(GlobalSearch, { accounts: ACCOUNTS, onClose() {}, onOpen() {} })));
  try {
    await input(document.querySelector('input'), 'test');
    await settle(700);
    const text = document.body.textContent;
    assert.ok(text.includes('Nicht durchsucht: Arbeit'), 'fehlendes Konto soll genannt werden');
    assert.ok(text.includes('Suche abgebrochen, Treffer unvollständig: Privat'), 'timed_out soll gemeldet werden');
    // „Keine Treffer“ darf nicht erscheinen, obwohl ein Konto fehlgeschlagen ist.
    assert.ok(!text.includes('Keine Ergebnisse gefunden.'));
  } finally { await stop(); }
});

test('a stale search response never replaces a newer one', async () => {
  const gates = {};
  const { load, wrap } = setup((url) => {
    const key = url.match(/\/mail\/(\d+)\//)[1];
    const d = deferred();
    (gates[key] ||= []).push(d);
    return d.promise;
  });
  const { GlobalSearch } = load('src/components/GlobalSearch');
  const stop = await mount(wrap(h(GlobalSearch, { accounts: ACCOUNTS, onClose() {}, onOpen() {} })));
  try {
    // Erste Suche "alt": Antworten bleiben offen, bis die zweite Suche laeuft.
    await input(document.querySelector('input'), 'alt');
    await settle(50);
    while (!(gates['1']&&gates['2'])) await settle(20);
    await settle(60);
    // Zweite Suche "neu": sofort mit Treffern beantworten.
    await input(document.querySelector('input'), 'neu');
    while (!(gates['1']&&gates['1'].length >= 2)) await settle(20);
    gates['1'][1].resolve({ items: [msg('99')], folders_searched: 1, folders_total: 1, timed_out: false, truncated: false });
    gates['2'][1].resolve({ items: [], folders_searched: 1, folders_total: 1, timed_out: false, truncated: false });
    await settle(50);
    // Alte Antwort (fruehere Suche) erst JETZT liefern — darf nicht zeigen kommen.
    gates['1'][0].resolve({ items: [msg('77')], folders_searched: 1, folders_total: 1, timed_out: false, truncated: false });
    gates['2'][0].resolve({ items: [], folders_searched: 1, folders_total: 1, timed_out: false, truncated: false });
    await settle(50);
    const found = rows();
    assert.equal(found.length, 1);
    assert.ok(found[0].textContent.includes('Betreff 99'));
    assert.ok(!document.body.textContent.includes('Betreff 77'));
  } finally { await stop(); }
});

test('global search waits for two characters and debounces', async () => {
  const calls = [];
  const { load, wrap } = setup(async (url) => {
    calls.push(url);
    return { items: [], folders_searched: 1, folders_total: 1, timed_out: false, truncated: false };
  });
  const { GlobalSearch } = load('src/components/GlobalSearch');
  const stop = await mount(wrap(h(GlobalSearch, { accounts: ACCOUNTS, onClose() {}, onOpen() {} })));
  try {
    await input(document.querySelector('input'), 'a');
    await settle(700);
    assert.equal(calls.length, 0, 'ein Zeichen darf nicht suchen');
    await input(document.querySelector('input'), 'ab');
    await settle(200);
    assert.equal(calls.length, 0, 'innerhalb des Debounces nicht suchen');
    await settle(600);
    assert.equal(calls.length, 2, 'zwei Konten je Suche');
    assert.ok(calls[0].includes('q=ab'));
  } finally { await stop(); }
});

test('same uid in two accounts opens the clicked account', async () => {
  const opened = [];
  const { load, wrap } = setup(async (url) => ({
    items: [msg('5', { folder: 'INBOX', account_id: undefined, subject: url.startsWith('/mail/1/') ? 'Aus Privat' : 'Aus Arbeit' })],
    folders_searched: 1, folders_total: 1, timed_out: false, truncated: false,
  }));
  const { GlobalSearch } = load('src/components/GlobalSearch');
  const stop = await mount(wrap(h(GlobalSearch, {
    accounts: ACCOUNTS, onClose() {}, onOpen: (acc, m) => opened.push([acc, m.subject]),
  })));
  try {
    await input(document.querySelector('input'), 'test');
    await settle(700);
    const found = rows();
    assert.equal(found.length, 2);
    assert.ok(found[1].textContent.includes('Arbeit'));
    await click(found[1]);
    assert.deepEqual(opened, [[2, 'Aus Arbeit']]);
  } finally { await stop(); }
});

// --- Punkt 5: Fehler bei Sammelaktionen bleiben sichtbar ----------------------

function original(relative, name, env) {
  const file = path.join(root, relative);
  const tree = ts.createSourceFile(file, fs.readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let found;
  function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name?.text === name) found = node;
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.ok(found, name);
  const source = found.getText(tree).replace(/^export /, '');
  const code = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
  return vm.runInNewContext(`${code}\n${name}`, env);
}

function batchHarness(post, run) {
  const state = { err: '', calls: [], reloads: 0 };
  const env = {
    activeId: 1, folder: 'INBOX', folderGeneration: 77, selected: new Set(['1', '2']),
    selectAllFolder: false, Set, Map, open: null,
    selRef: { current: { acc: 1, folder: 'INBOX' } },
    t: (k) => k,
    askConfirm: () => Promise.resolve(true),
    setMessages: () => {}, setOpen: () => {}, setSelected: () => {}, setSelectAllFolder: () => {},
    refreshCounts: () => {},
    setErr: (v) => { state.err = v; },
    reload: () => { state.reloads++; env.setErr(''); },  // wie im Original: leert die Fehlerzeile
    api: { post: (url, body) => { state.calls.push({ url, body }); return post(); } },
  };
  return { env, state, run: original('src/pages/Mail.tsx', run, env) };
}

test('failed bulk delete reloads first and keeps the error visible', async () => {
  const { state, run } = batchHarness(() => Promise.reject(new Error('abgelehnt')), 'delSelected');
  await run();
  assert.equal(state.reloads, 1);
  assert.equal(state.err, 'abgelehnt');
});

test('failed bulk seen-flag reloads first and keeps the error visible', async () => {
  const { state, run } = batchHarness(() => Promise.reject(new Error('abgelehnt')), 'markSelectedSeen');
  await run(true);
  assert.equal(state.reloads, 1);
  assert.equal(state.err, 'abgelehnt');
});

test('failed bulk move reloads first and keeps the error visible', async () => {
  const { state, run } = batchHarness(() => Promise.reject(new Error('abgelehnt')), 'moveUids');
  await run('Archiv', ['1', '2']);
  assert.equal(state.reloads, 1);
  assert.equal(state.err, 'abgelehnt');
});