// static/help.js

function appendInlineText(parent, text) {
    const parts = String(text || '').split(/(`[^`]+`)/g).filter(Boolean);
    parts.forEach(part => {
        if(part.startsWith('`') && part.endsWith('`') && part.length > 1) {
            const code = document.createElement('code');
            code.textContent = part.slice(1, -1);
            parent.appendChild(code);
            return;
        }
        parent.appendChild(document.createTextNode(part));
    });
}

function textBlock(tagName, text, className = '') {
    const el = document.createElement(tagName);
    if(className) el.className = className;
    appendInlineText(el, text);
    return el;
}

function renderHelpNav(sections) {
    const nav = document.getElementById('helpNavLinks');
    if(!nav) return;
    nav.textContent = '';
    sections.forEach(section => {
        const link = document.createElement('a');
        link.href = `#${section.id}`;
        link.textContent = section.title;
        nav.appendChild(link);
    });
}

function renderHelpSection(section) {
    const el = document.createElement('section');
    el.id = section.id;

    el.appendChild(textBlock('h2', section.title));
    if(section.intro) el.appendChild(textBlock('p', section.intro));

    (section.groups || []).forEach(group => {
        if(group.heading) el.appendChild(textBlock('h3', group.heading));
        const ul = document.createElement('ul');
        (group.items || []).forEach(item => {
            const li = document.createElement('li');
            appendInlineText(li, item);
            ul.appendChild(li);
        });
        if(ul.children.length) el.appendChild(ul);
    });

    if(section.callout) {
        const callout = textBlock('div', section.callout, `callout ${section.callout_variant || ''}`.trim());
        el.appendChild(callout);
    }

    return el;
}

function renderHelpContent(bundle) {
    const content = bundle.content || {};
    const sections = Array.isArray(content.sections) ? content.sections : [];

    document.title = content.title || 'EEG-VR Lab Help';
    const title = document.getElementById('helpTitle');
    if(title) title.textContent = content.title || 'EEG-VR Lab Help';
    const backLink = document.getElementById('helpBackLink');
    if(backLink) backLink.textContent = content.back_label || 'Back to dashboard';

    renderHelpNav(sections);

    const status = document.getElementById('helpContentStatus');
    if(status) {
        status.textContent = bundle.source === 'db'
            ? 'Help content loaded from the CMS database.'
            : 'Help content loaded from seeded defaults.';
        status.className = 'callout ok';
    }

    const target = document.getElementById('helpSections');
    if(!target) return;
    target.textContent = '';
    sections.forEach(section => target.appendChild(renderHelpSection(section)));

    if(window.location.hash) {
        const anchor = document.getElementById(window.location.hash.slice(1));
        if(anchor) setTimeout(() => anchor.scrollIntoView(), 0);
    }
}

async function loadHelpContent() {
    try {
        const response = await fetch('/api/content/help');
        const bundle = await response.json();
        renderHelpContent(bundle);
    } catch(err) {
        const status = document.getElementById('helpContentStatus');
        if(status) {
            status.textContent = `Help content could not be loaded: ${err.message}`;
            status.className = 'callout';
        }
    }
}

loadHelpContent();
