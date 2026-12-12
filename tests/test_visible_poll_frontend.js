// VisiblePoll (static/modules/core/visible_poll.js) with a fake clock and a fake
// document: pause while hidden, one immediate call on resume, a hung request
// does not stall the poller for ever, and it is safe where there is no document.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'static', 'modules', 'core', 'visible_poll.js'), 'utf8');

function makeRoot(withDocument) {
    let now = 0;
    let seq = 0;
    const timers = new Map();
    const listeners = {};
    const fakeDoc = withDocument ? {
        hidden: false,
        readyState: 'complete',
        addEventListener: (type, fn) => { (listeners[type] = listeners[type] || []).push(fn); },
        removeEventListener: () => {},
        getElementById: () => null,
    } : undefined;
    const root = {
        document: fakeDoc,
        Date: { now: () => now },
        setTimeout: (fn, ms) => { seq += 1; timers.set(seq, { at: now + ms, fn }); return seq; },
        clearTimeout: id => { timers.delete(id); },
    };
    root.advance = ms => {
        const end = now + ms;
        for (;;) {
            let nextId = null;
            for (const [id, t] of timers) if (t.at <= end && (nextId === null || t.at < timers.get(nextId).at)) nextId = id;
            if (nextId === null) break;
            const t = timers.get(nextId);
            timers.delete(nextId);
            now = t.at;
            t.fn();
        }
        now = end;
    };
    root.setHidden = value => { fakeDoc.hidden = value; (listeners.visibilitychange || []).forEach(fn => fn()); };
    const sandbox = { window: root, globalThis: root };
    vm.runInNewContext(source, sandbox);
    return root;
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test('pauses while hidden, one immediate call on resume, then the cadence', () => {
    const root = makeRoot(true);
    let calls = 0;
    root.VisiblePoll.start(() => { calls += 1; }, 1000);
    root.advance(3500);
    assert.equal(calls, 3);
    root.setHidden(true);
    const atHide = calls;
    root.advance(60000);
    assert.equal(calls, atHide);
    root.setHidden(false);
    assert.equal(calls, atHide + 1);
    root.advance(2000);
    assert.equal(calls, atHide + 3);
});

test('a hung request stalls the poller only until the stale threshold, then polling resumes', async () => {
    const root = makeRoot(true);
    let calls = 0;
    const resolvers = [];
    root.VisiblePoll.start(() => { calls += 1; return new Promise(r => resolvers.push(r)); }, 1000);
    root.advance(29000);
    assert.equal(calls, 1, 'no second call while the first is within the threshold');
    root.advance(3000); // first call started at 1 s; at 32 s it is older than max(30 s, 3 x 1 s)
    assert.equal(calls, 2, 'the stale call is replaced');
    root.advance(5000);
    assert.equal(calls, 2, 'the replacement is itself in flight');
    // The late answer of the stale call must not clear the replacement's flag.
    resolvers[0]();
    await flush();
    root.advance(2000);
    assert.equal(calls, 2);
    resolvers[1]();
    await flush();
    root.advance(1000);
    assert.equal(calls, 3);
});

test('the stale threshold scales with a long period (3 x period)', () => {
    const root = makeRoot(true);
    let calls = 0;
    root.VisiblePoll.start(() => { calls += 1; return new Promise(() => {}); }, 15000);
    root.advance(74000); // first call at 15 s; stale only once older than 45 s
    assert.equal(calls, 1);
    root.advance(2000); // tick at 75 s
    assert.equal(calls, 2);
});

test('safe when there is no document', () => {
    const root = makeRoot(false);
    let calls = 0;
    const handle = root.VisiblePoll.start(() => { calls += 1; }, 1000);
    root.advance(2500);
    assert.equal(calls, 2);
    assert.equal(handle.isActive(), true);
    handle.stop();
    root.advance(5000);
    assert.equal(calls, 2);
});
