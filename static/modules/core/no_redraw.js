// No redraw unless something changed (UI round, Job 2; the app-wide form
// of the signing-page fix).
//
// A polled panel re-renders every few seconds with what is usually the same
// data. Writing that same data back into the page used to rebuild the
// panel's DOM on every poll, which closed any fold the operator had opened,
// reset scroll, dropped focus and flickered. This helper is the one shared
// way to write into a polled panel:
//
//   * nothing at all is written when what would be shown is what is shown;
//   * when something did change, only the nodes that differ are touched
//     (an element that is still there is kept and patched in place), so an
//     open <details>, a scroll position, focus and typed input survive.
//
// API (window.NoRedraw; also module.exports for the node tests)
//   changed(owner, key) -> true only when `key` differs from the key last
//                             seen for `owner` (paint key).
//   text(el, value) -> sets el's text only if it differs.
//   html(el, markup) -> morphs el's children to `markup`.
//   children(el, nodes) -> morphs el's children to the given nodes.
//   draft(el) / commit(d) -> build into an off-screen copy of `el` with any
//                             existing DOM code, then copy only the
//                             differences into the live `el`; live(d) is the
//                             live element a draft stands.
//   region(el) / regions(ids) / regionsWithin(ids)
//                          -> marks a polled element (or every element
//                             inside a polled page) from then on its
//                             own `innerHTML` and `textContent` writes go
//                             through html/text. The render code is
//                             unchanged.
//   bindOnce(el, type, tag, handler)
//                          -> adds a listener once per element and tag, for
//                             render code that binds after writing markup
//                             (a kept element must not gain a second one).
//
// Rules the morph keeps:
//   * An element is reused when its tag and id match (and, for <input>, its
//     type); an element with an id (or data-key) further along is moved,
//     not rebuilt.
//   * <details open>: the operator's fold state wins. The markup's `open`
//     is applied only when the markup itself changes it (for example a
//     check turning from passed to failed opens its failure fold).
//   * Form values: attributes are synced, never the live `value` /
//     `checked` / `selected` properties, so typed input is never replaced.
//   * Listeners on a kept element stay; a newly inserted element carries
//     whatever the markup gives it (none for HTML strings, the builder's own
//     for draft/children).
//
// Live streaming views (the EEG trace and the charts) do not use this: they
// are meant to redraw continuously.
(function (root) {
    'use strict';

    const hasDom = typeof root.Element === 'function' && typeof root.Node === 'function';
    const INNER = hasDom ? Object.getOwnPropertyDescriptor(root.Element.prototype, 'innerHTML') : null;
    const TEXT = hasDom ? Object.getOwnPropertyDescriptor(root.Node.prototype, 'textContent') : null;

    const keys = new WeakMap();
    const templateOpen = new WeakMap();
    const drafts = new WeakMap();
    const bound = new WeakMap();
    const regionsMarked = new WeakSet();
    const scalarKeys = new Map();

    function changed(owner, key) {
        const k = typeof key === 'string' ? key : JSON.stringify(key);
        const isObject = owner !== null && (typeof owner === 'object' || typeof owner === 'function');
        const store = isObject ? keys : scalarKeys;
        if (store.has(owner) && store.get(owner) === k) return false;
        store.set(owner, k);
        return true;
    }

    function nativeText(el, value) {
        if (TEXT) TEXT.set.call(el, value); else el.textContent = value;
    }

    function text(el, value) {
        if (!el) return false;
        const s = value == null ? '' : String(value);
        const nodes = el.childNodes;
        if (s === '' && nodes.length === 0) return false;
        if (nodes.length === 1 && nodes[0].nodeType === 3) {
            if (nodes[0].data === s) return false;
            if (s !== '') { nodes[0].data = s; return true; }
        }
        nativeText(el, s);
        return true;
    }

    function nodeKey(node) {
        if (node.nodeType !== 1) return '';
        return node.id || node.getAttribute('data-key') || '';
    }

    function sameKind(a, b) {
        if (a.nodeType !== b.nodeType) return false;
        if (a.nodeType !== 1) return true;
        if (a.tagName !== b.tagName) return false;
        if (nodeKey(a) !== nodeKey(b)) return false;
        if (a.tagName === 'INPUT' && (a.getAttribute('type') || '') !== (b.getAttribute('type') || '')) return false;
        return true;
    }

    function noteInserted(node) {
        if (node.nodeType !== 1) return;
        if (node.tagName === 'DETAILS') templateOpen.set(node, node.hasAttribute('open'));
        if (typeof node.querySelectorAll === 'function') {
            node.querySelectorAll('details').forEach(d => templateOpen.set(d, d.hasAttribute('open')));
        }
    }

    function syncDetailsOpen(live, wantOpen) {
        const previous = templateOpen.get(live);
        templateOpen.set(live, wantOpen);
        // Unknown (rendered before this helper saw it) or unchanged in the
        // markup: the fold stays as the operator left it.
        if (previous === undefined || previous === wantOpen) return;
        if (live.open !== wantOpen) live.open = wantOpen;
    }

    function syncAttributes(live, next) {
        const isDetails = live.tagName === 'DETAILS';
        const liveAttrs = Array.from(live.attributes);
        for (const attr of liveAttrs) {
            if (isDetails && attr.name === 'open') continue;
            if (!next.hasAttribute(attr.name)) live.removeAttribute(attr.name);
        }
        for (const attr of Array.from(next.attributes)) {
            if (isDetails && attr.name === 'open') continue;
            if (live.getAttribute(attr.name) !== attr.value) live.setAttribute(attr.name, attr.value);
        }
        if (isDetails) syncDetailsOpen(live, next.hasAttribute('open'));
    }

    function patchNode(live, next) {
        if (live.nodeType === 3 || live.nodeType === 8) {
            if (live.data !== next.data) live.data = next.data;
            return;
        }
        if (live.nodeType !== 1) return;
        syncAttributes(live, next);
        if (live.tagName === 'TEXTAREA') {
            // A textarea's children are its default value; the typed value is the operator's.
            if (live.defaultValue !== next.defaultValue) live.defaultValue = next.defaultValue;
            return;
        }
        morphChildren(live, next.childNodes);
    }

    function morphChildren(live, incomingList) {
        const incoming = Array.from(incomingList);
        let index = 0;
        for (const node of incoming) {
            const current = live.childNodes[index] || null;
            if (current && sameKind(current, node)) {
                patchNode(current, node);
                index += 1;
                continue;
            }
            const key = nodeKey(node);
            let match = null;
            if (key) {
                for (let k = index + 1; k < live.childNodes.length; k += 1) {
                    const candidate = live.childNodes[k];
                    if (candidate.nodeType === 1 && candidate.tagName === node.tagName && nodeKey(candidate) === key) {
                        match = candidate;
                        break;
                    }
                }
            }
            if (match) {
                live.insertBefore(match, current);
                patchNode(match, node);
            } else {
                noteInserted(node);
                live.insertBefore(node, current);
            }
            index += 1;
        }
        while (live.childNodes.length > index) live.removeChild(live.lastChild);
    }

    function parse(el, markup) {
        const doc = el.ownerDocument || root.document;
        const tpl = doc.createElement('template');
        if (INNER) INNER.set.call(tpl, markup); else tpl.innerHTML = markup;
        return tpl.content.childNodes;
    }

    function html(el, markup) {
        if (!el) return false;
        const s = markup == null ? '' : String(markup);
        const before = INNER ? INNER.get.call(el) : el.innerHTML;
        if (before === s) return false;
        morphChildren(el, parse(el, s));
        return true;
    }

    function children(el, nodes) {
        if (!el) return;
        morphChildren(el, Array.from(nodes || []));
    }

    function draft(el) {
        if (!el) return el;
        const copy = el.cloneNode(false);
        drafts.set(copy, el);
        return copy;
    }

    // The live element a draft stands for (or the node itself).
    function live(copy) {
        return (copy && drafts.get(copy)) || copy;
    }

    function commit(copy) {
        const live = copy && drafts.get(copy);
        if (!live) return;
        drafts.delete(copy);
        morphChildren(live, copy.childNodes);
    }

    function region(el) {
        if (!el || !INNER || !TEXT || regionsMarked.has(el)) return el;
        regionsMarked.add(el);
        Object.defineProperty(el, 'innerHTML', {
            configurable: true,
            get() { return INNER.get.call(this); },
            set(value) { html(this, value); },
        });
        Object.defineProperty(el, 'textContent', {
            configurable: true,
            get() { return TEXT.get.call(this); },
            set(value) { text(this, value); },
        });
        return el;
    }

    function regions(ids, doc) {
        const d = doc || root.document;
        if (!d) return;
        (ids || []).forEach(id => region(d.getElementById(id)));
    }

    // Live drawing surfaces and form fields are never regions.
    const NOT_A_REGION = 'canvas, svg, input, textarea';

    // Marks a polled page: the element with each id and every element inside
    // it, except form fields and the live views. A live view is a drawing
    // surface (<canvas>, <svg>) together with everything beside it in its own
    // wrapper (the trace's time markers, for example) -- those stay exactly
    // as they were and keep redrawing.
    function regionsWithin(ids, doc) {
        const d = doc || root.document;
        if (!d) return;
        (ids || []).forEach(id => {
            const top = d.getElementById(id);
            if (!top) return;
            const liveWrappers = Array.from(top.querySelectorAll('canvas, svg'))
                .map(surface => surface.parentElement)
                .filter(Boolean);
            const isLive = el => el.querySelector('canvas, svg') || liveWrappers.some(w => w.contains(el));
            [top, ...top.querySelectorAll('*')].forEach(el => {
                if (el.matches(NOT_A_REGION) || isLive(el)) return;
                region(el);
            });
        });
    }

    function bindOnce(el, type, tag, handler) {
        if (!el) return;
        let tags = bound.get(el);
        if (!tags) { tags = new Set(); bound.set(el, tags); }
        const name = `${type}:${tag}`;
        if (tags.has(name)) return;
        tags.add(name);
        el.addEventListener(type, handler);
    }

    const api = { changed, text, html, children, draft, commit, live, region, regions, regionsWithin, bindOnce };

    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.NoRedraw = api;
})(typeof window !== 'undefined' ? window : globalThis);
