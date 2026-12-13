const AJAX_OPTIONS = {credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'}};
const DISMISSIBLE_MODALS = '.modal:not([data-session-timeout])';
const NOTIFICATION_LEVELS = ['info', 'success', 'warning', 'danger'];

let sessionTimeoutCleanup = () => {};
let realtimeNotificationsCleanup = () => {};
let delegatedInteractionsInitialised = false;
let pageLoadController;
let loadedPage = pageKey(location.href);

function pageKey(href) {
    const url = new URL(href, location.href);
    return url.pathname + url.search;
}

function eventElement(event) {
    return event.target instanceof Element ? event.target : null;
}

function createElement(tag, properties = {}) {
    return Object.assign(document.createElement(tag), properties);
}

function getCookie(name) {
    return document.cookie.split('; ').find((c) => c.startsWith(`${name}=`))?.split('=')[1] ?? '';
}

function postWithCsrf(url) {
    return fetch(url, {
        method: 'POST',
        headers: {'X-CSRFToken': getCookie('csrftoken')},
        credentials: 'same-origin',
    });
}

function initialiseDashboard() {
    wireIcons();
    wireSidebar();
    wireDelegatedInteractions();
    wireSessionTimeout();
    wireLoanQuote();
    wireMockForms();
    wireMessages();
    wirePasswordToggles();
    wireRealtimeNotifications();
    wireAccountRequests();
    wireMandateForms();
    wireNextOfKin();
}

function wireDelegatedInteractions() {
    if (delegatedInteractionsInitialised) return;
    wirePopovers();
    wireModals();
    wireAjaxForms();
    wireNotificationViews();
    delegatedInteractionsInitialised = true;
}

document.addEventListener('DOMContentLoaded', initialiseDashboard, {once: true});
document.addEventListener('ajax:page-loaded', initialiseDashboard);
window.addEventListener('ajax:page-replacing', () => {
    sessionTimeoutCleanup();
    realtimeNotificationsCleanup();
});

function wireIcons() {
    document.querySelectorAll('[data-icon]').forEach((el) => {
        el.innerHTML = `<svg width="1em" height="1em"><use href="#icon-${el.dataset.icon}"></use></svg>`;
    });
}

function wireSidebar() {
    const toggle = document.getElementById('sidebarToggle');
    const sidebar = document.getElementById('sidebar');
    const scrim = document.getElementById('sidebarScrim');
    if (!toggle || !sidebar) return;

    const setOpen = (open) => {
        sidebar.classList.toggle('is-open', open);
        scrim.classList.toggle('is-visible', open);
        toggle.setAttribute('aria-expanded', String(open));
    };
    toggle.addEventListener('click', () => setOpen(!sidebar.classList.contains('is-open')));
    scrim.addEventListener('click', () => setOpen(false));
}

function setPopover(popover, open) {
    popover.classList.toggle('is-open', open);
    popover.querySelector('[data-popover-trigger]')?.setAttribute('aria-expanded', String(open));
}

function closePopovers(shouldKeep = () => false) {
    document.querySelectorAll('[data-popover]').forEach((popover) => {
        if (!shouldKeep(popover)) setPopover(popover, false);
    });
}

function wirePopovers() {
    document.addEventListener('click', (event) => {
        const target = eventElement(event);
        const selected = target?.closest('[data-popover-trigger]')?.closest('[data-popover]');
        if (!selected) {
            closePopovers((popover) => popover.contains(target));
            return;
        }
        const open = !selected.classList.contains('is-open');
        closePopovers();
        setPopover(selected, open);
    });

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') closePopovers();
    });
}

function openModal(openButton) {
    const modal = document.getElementById(openButton.dataset.modalOpen);
    if (!modal) return;
    const {recipient} = openButton.dataset;
    const recipientInput = modal.querySelector('[data-recipient-input]');
    if (recipientInput) recipientInput.value = recipient || '';
    modal.hidden = false;
    modal.querySelector('input, select, button')?.focus();
    if (recipient) modal.querySelector('input[name="amount"]')?.focus();
}

function wireModals() {
    document.addEventListener('click', (event) => {
        const target = eventElement(event);
        const openButton = target?.closest('[data-modal-open]');
        if (openButton) {
            openModal(openButton);
            return;
        }

        const closeButton = target?.closest('[data-modal-close]');
        if (closeButton) {
            closeButton.closest('.modal').hidden = true;
            return;
        }

        if (target?.matches(DISMISSIBLE_MODALS)) target.hidden = true;
    });

    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        document.querySelectorAll(DISMISSIBLE_MODALS).forEach((modal) => {
            modal.hidden = true;
        });
    });
}

function wireAjaxForms() {
    document.addEventListener('submit', submitAjaxForm);
    window.addEventListener('popstate', () => {
        pageLoadController?.abort();
        if (pageKey(location.href) !== loadedPage) loadAjaxPage(location.href);
    });
}

async function submitAjaxForm(event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;

    const message = form.dataset.confirm;
    if (message && !window.confirm(message)) {
        event.preventDefault();
        return;
    }
    if (form.matches('[data-card-details-form]')) return;
    if (form.matches('[data-notification-read]')) {
        event.preventDefault();
        markNotificationsRead(form);
        return;
    }

    const {submitter} = event;
    const attribute = (name) => submitter?.getAttribute(`form${name}`) || form.getAttribute(name) || '';
    const target = attribute('target');
    if (target && target !== '_self') return;
    const method = attribute('method').toUpperCase() === 'POST' ? 'POST' : 'GET';
    const url = new URL(attribute('action') || location.href, location.href);
    if (url.origin !== location.origin) return;

    event.preventDefault();
    const data = submitter ? new FormData(form, submitter) : new FormData(form);
    const entered = snapshotForm(form, url, method);
    const restoreControls = disableSubmitControls(form);
    const stopLoading = showLoading(submitter || form.querySelector('button[type="submit"], input[type="submit"]'));
    form.setAttribute('aria-busy', 'true');

    try {
        const options = {...AJAX_OPTIONS, method};
        if (method === 'GET') {
            url.search = new URLSearchParams(
                [...data].map(([key, value]) => [key, typeof value === 'string' ? value : value.name]),
            ).toString();
        } else {
            options.body = data;
        }

        const response = await fetch(url, options);
        // A POST answered with a page rather than a redirect is the form again, with errors.
        const showsErrors = method === 'POST' && response.ok && !response.redirected;
        if (!await replaceAjaxPage(response, true, showsErrors ? () => restoreForm(entered) : null)) {
            showAjaxFormError(form);
        }
    } catch {
        showAjaxFormError(form);
    } finally {
        stopLoading();
        if (form.isConnected) {
            form.removeAttribute('aria-busy');
            restoreControls();
        }
    }
}

// The pressed button shows a spinner in its own colour, keeping its size. Quick answers never flash it.
function showLoading(button) {
    if (!button) return () => {};
    const timer = window.setTimeout(() => {
        button.style.setProperty('--spinner-color', getComputedStyle(button).color);
        button.classList.add('is-loading');
        button.setAttribute('aria-busy', 'true');
    }, 150);
    return () => {
        window.clearTimeout(timer);
        button.classList.remove('is-loading');
        button.removeAttribute('aria-busy');
        button.style.removeProperty('--spinner-color');
    };
}

function formsSending(path, method, base) {
    return [...document.forms].filter((form) => {
        const formMethod = (form.getAttribute('method') || '').toUpperCase() === 'POST' ? 'POST' : 'GET';
        return formMethod === method && new URL(form.getAttribute('action') || base, base).pathname === path;
    });
}

// What the customer entered, so a page that comes back with errors can be filled in again.
function snapshotForm(form, url, method) {
    return {
        path: url.pathname,
        method,
        index: formsSending(url.pathname, method, location.href).indexOf(form),
        controls: [...form.elements].filter((control) => control.name).map((control) => ({
            name: control.name,
            value: control.value,
            checked: control.checked,
            files: control.type === 'file' ? [...control.files] : [],
            selected: control.tagName === 'SELECT' ? [...control.selectedOptions].map((option) => option.value) : [],
        })),
    };
}

// Fills the re-rendered form with what was entered, files included. Passwords stay empty, hidden fields keep
// the server's values, and a file is dropped from a field whose error is about that file. Returns the form.
function restoreForm(entered) {
    const forms = formsSending(entered.path, entered.method, location.href);
    const form = forms[entered.index] ?? forms[0];
    if (!form) return null;
    const saved = Map.groupBy(entered.controls, (control) => control.name);
    const seen = new Map();
    const skipped = new Set(['hidden', 'password', 'submit', 'button', 'reset', 'image']);
    for (const control of form.elements) {
        if (!control.name || skipped.has(control.type) || !saved.has(control.name)) continue;
        const values = saved.get(control.name);
        if (control.type === 'checkbox' || control.type === 'radio') {
            control.checked = values.some((value) => value.checked && value.value === control.value);
            continue;
        }
        const position = seen.get(control.name) ?? 0;
        seen.set(control.name, position + 1);
        const value = values[position];
        if (!value) continue;
        if (control.type === 'file') {
            if (value.files.length && !control.closest('.field')?.querySelector('.field__error')) {
                const transfer = new DataTransfer();
                value.files.forEach((file) => transfer.items.add(file));
                control.files = transfer.files;
            }
        } else if (control.tagName === 'SELECT') {
            [...control.options].forEach((option) => {
                option.selected = value.selected.includes(option.value);
            });
        } else {
            control.value = value.value;
        }
    }
    return form;
}

function disableSubmitControls(form) {
    const states = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')]
        .map((control) => [control, control.disabled]);
    states.forEach(([control]) => {
        control.disabled = true;
    });
    return () => states.forEach(([control, disabled]) => {
        control.disabled = disabled;
    });
}

// Marking read from the drawer leaves the customer where they are; the drawer is redrawn from what is left.
async function markNotificationsRead(form) {
    const topbar = document.querySelector('[data-notification-socket]');
    const restoreControls = disableSubmitControls(form);
    try {
        const response = await fetch(form.action, {
            method: 'POST',
            body: new FormData(form),
            credentials: 'same-origin',
            headers: {Accept: 'application/json', 'X-Requested-With': 'fetch'},
        });
        if (!response.ok) throw new Error('Marking read failed.');
        const panel = form.closest('[data-popover-panel]');
        renderNotificationSnapshot(await response.json(), topbar);
        panel?.querySelector('.popover__item-action, .popover__head button')?.focus();
        return true;
    } catch {
        if (form.isConnected) showAjaxFormError(form);
        return false;
    } finally {
        if (form.isConnected) restoreControls();
    }
}

async function openAjaxPage(url) {
    try {
        const response = await fetch(url, AJAX_OPTIONS);
        if (!await replaceAjaxPage(response, true)) window.location.assign(url);
    } catch {
        window.location.assign(url);
    }
}

// Opening a notification marks it read. From the drawer it then opens the notification centre at its kind.
async function submitNotificationView(event) {
    const view = eventElement(event)?.closest('[data-notification-view]');
    if (!view) return;
    event.preventDefault();
    const form = view.closest('[data-notification-id], .notification-centre__item')?.querySelector('form');
    if (!form?.matches('[data-notification-read]')) {
        form?.requestSubmit();
        return;
    }
    const kind = view.closest('[data-notification-list]')?.dataset.notificationList;
    const centre = new URL(document.querySelector('[data-notification-socket]').dataset.notificationCentreUrl,
        location.href);
    if (kind) centre.searchParams.set('kind', kind);
    if (await markNotificationsRead(form)) openAjaxPage(centre.href);
}

function wireNotificationViews() {
    document.addEventListener('click', submitNotificationView);
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') submitNotificationView(event);
    });
}

async function replaceAjaxPage(response, addHistory, afterSwap = null) {
    const contentType = response.headers.get('content-type') || '';
    if (!contentType.includes('text/html')) return false;

    const html = await response.text();
    const nextDocument = new DOMParser().parseFromString(html, 'text/html');
    if (!nextDocument.body || !nextDocument.title) throw new Error('The server returned an invalid page.');

    const nextUrl = new URL(response.url, location.href);
    if (nextUrl.origin !== location.origin) {
        location.assign(nextUrl.href);
        return true;
    }

    window.dispatchEvent(new Event('ajax:page-replacing'));
    if (nextUrl.href !== location.href) {
        window.history[addHistory ? 'pushState' : 'replaceState']({}, '', nextUrl.href);
    }
    loadedPage = pageKey(nextUrl.href);
    document.title = nextDocument.title;
    document.documentElement.lang = nextDocument.documentElement.lang;
    syncStylesheets(nextDocument);
    replaceBody(nextDocument.body);
    const restored = afterSwap?.();
    document.dispatchEvent(new Event('ajax:page-loaded'));
    const anchor = nextUrl.hash && document.getElementById(decodeURIComponent(nextUrl.hash.slice(1)));
    const firstError = restored?.querySelector('.field__error, [role="alert"]');
    if (firstError) firstError.scrollIntoView({block: 'center'});
    else if (anchor) anchor.scrollIntoView();
    else window.scrollTo(0, 0);
    document.querySelector('[autofocus]')?.focus();
    return true;
}

function replaceBody(nextBody) {
    for (const {name} of [...document.body.attributes]) document.body.removeAttribute(name);
    for (const {name, value} of nextBody.attributes) document.body.setAttribute(name, value);
    document.body.replaceChildren(...Array.from(nextBody.childNodes, (node) => document.importNode(node, true)));
}

function syncStylesheets(nextDocument) {
    const stylesheets = (root) => [...root.querySelectorAll('link[rel="stylesheet"]')];
    const current = stylesheets(document.head);
    const next = stylesheets(nextDocument.head);
    const hrefs = (links) => links.map((link) => link.href).join();
    if (hrefs(current) === hrefs(next)) return;
    current.forEach((link) => link.remove());
    document.head.append(...next.map((link) => document.importNode(link, true)));
}

async function loadAjaxPage(url) {
    pageLoadController = new AbortController();
    const {signal} = pageLoadController;
    try {
        const response = await fetch(url, {...AJAX_OPTIONS, signal});
        if (!await replaceAjaxPage(response, false)) window.location.assign(url);
    } catch {
        if (!signal.aborted) window.location.assign(url);
    }
}

function showAjaxFormError(form) {
    let message = form.querySelector('[data-ajax-error]');
    if (!message) {
        message = createElement('p', {className: 'message message--error'});
        message.dataset.ajaxError = '';
        message.setAttribute('role', 'alert');
        form.prepend(message);
    }
    message.textContent = document.body.dataset.formError;
}

function wireMockForms() {
    document.querySelectorAll('[data-mock-submit]').forEach((form) => {
        form.addEventListener('submit', () => {
            const modal = form.closest('.modal');
            if (modal) modal.hidden = true;
        });
    });
}

function wireMessages() {
    document.querySelectorAll('[data-message-close]').forEach((btn) => {
        btn.addEventListener('click', () => btn.closest('.message')?.classList.add('is-dismissed'));
    });
}

function wireRealtimeNotifications() {
    realtimeNotificationsCleanup();
    realtimeNotificationsCleanup = () => {};

    const topbar = document.querySelector('[data-notification-socket]');
    if (!topbar || !('WebSocket' in window)) return;

    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const socketUrl = `${protocol}//${location.host}${topbar.dataset.notificationSocket}`;
    let reconnectDelay = 1000;
    let active = true;
    let socket;
    let reconnectTimer;

    const connect = () => {
        if (!active) return;
        socket = new WebSocket(socketUrl);

        socket.addEventListener('open', () => {
            reconnectDelay = 1000;
        });
        socket.addEventListener('message', (event) => handleNotificationMessage(event, topbar));
        socket.addEventListener('close', () => {
            if (!active) return;
            reconnectTimer = window.setTimeout(connect, reconnectDelay);
            reconnectDelay = Math.min(reconnectDelay * 2, 30000);
        });
        socket.addEventListener('error', () => socket.close());
    };

    realtimeNotificationsCleanup = () => {
        active = false;
        window.clearTimeout(reconnectTimer);
        socket?.close();
    };
    connect();
}

function handleNotificationMessage(event, topbar) {
    let payload;
    try {
        payload = JSON.parse(event.data);
    } catch {
        return;
    }

    if (payload.type === 'notifications.snapshot') {
        renderNotificationSnapshot(payload, topbar);
    } else if (payload.type === 'notifications.created' && payload.notification) {
        addNotification(payload.notification, topbar);
        updateNotificationCount(payload.notification.kind, payload.unread_count || 0);
    }
}

function notificationList(kind) {
    return document.querySelector(`[data-notification-list="${kind}"]`);
}

function renderNotificationSnapshot({items = {}, counts}, topbar) {
    Object.entries(items || {}).forEach(([kind, notifications]) => {
        const list = notificationList(kind);
        if (!list) return;
        list.replaceChildren(
            ...notifications.map((notification) => createNotificationItem(notification, topbar)),
        );
        if (!notifications.length) list.append(createEmptyNotificationItem(kind));
        updateNotificationCount(kind, counts?.[kind] || 0);
    });
}

function addNotification(notification, topbar) {
    const list = notificationList(notification.kind);
    if (!list || list.querySelector(`[data-notification-id="${CSS.escape(notification.id)}"]`)) return;
    list.querySelector('.popover__empty')?.remove();
    list.prepend(createNotificationItem(notification, topbar));
    while (list.children.length > 5) list.lastElementChild.remove();
}

function createNotificationItem(notification, topbar) {
    const isAlert = notification.kind === 'alert';
    const item = createElement('li', {className: 'popover__item'});
    if (isAlert && NOTIFICATION_LEVELS.includes(notification.level)) {
        item.classList.add(`popover__item--${notification.level}`);
    }
    item.dataset.notificationId = notification.id;

    const marker = isAlert
        ? createElement('span', {className: 'popover__dot'})
        : createElement('span', {
            className: 'popover__avatar',
            textContent: (notification.sender_name || 'K').slice(0, 1),
        });

    const content = createElement('div', {tabIndex: 0});
    content.dataset.notificationView = '';
    content.setAttribute('role', 'button');
    content.setAttribute('aria-label', topbar.dataset.viewLabel.replace('__title__', notification.title));
    const meta = [isAlert ? '' : notification.sender_name, notification.body, timeAgo(notification.created_at)];
    content.append(
        createElement('p', {className: 'popover__title', textContent: notification.title}),
        createElement('p', {className: 'popover__meta', textContent: meta.filter(Boolean).join(' · ')}),
    );

    item.append(marker, content, createMarkReadForm(notification, topbar));
    return item;
}

function timeAgo(isoTime) {
    const seconds = (new Date(isoTime) - Date.now()) / 1000;
    if (!Number.isFinite(seconds)) return '';
    const format = new Intl.RelativeTimeFormat(document.documentElement.lang || undefined, {numeric: 'auto'});
    for (const [unit, size] of [['day', 86400], ['hour', 3600], ['minute', 60]]) {
        if (Math.abs(seconds) >= size) return format.format(Math.round(seconds / size), unit);
    }
    return format.format(0, 'second');
}

function createMarkReadForm({id, title}, topbar) {
    const {notificationReadUrl, markReadLabel} = topbar.dataset;
    const form = createElement('form', {
        method: 'post',
        action: notificationReadUrl.replace(/\/0\/read\/$/, `/${encodeURIComponent(id)}/read/`),
    });
    form.dataset.notificationRead = '';
    const csrf = createElement('input', {
        type: 'hidden',
        name: 'csrfmiddlewaretoken',
        value: getCookie('csrftoken'),
    });
    const button = createElement('button', {
        type: 'submit',
        className: 'popover__item-action',
        textContent: markReadLabel,
    });
    button.setAttribute('aria-label', `${markReadLabel}: ${title}`);
    form.append(csrf, button);
    return form;
}

function createEmptyNotificationItem(kind) {
    return createElement('li', {
        className: 'popover__empty',
        textContent: kind === 'alert' ? "You're all caught up." : 'No new messages.',
    });
}

function updateNotificationCount(kind, count) {
    const badge = document.querySelector(`[data-notification-count="${kind}"]`);
    if (!badge) return;
    badge.textContent = String(count);
    badge.hidden = count < 1;
}

// Every password field gets an eye that shows or hides what was typed.
function wirePasswordToggles() {
    const {showPassword, hidePassword} = document.body.dataset;
    document.querySelectorAll('input[type="password"]:not([data-password-toggled])').forEach((input) => {
        input.dataset.passwordToggled = '';
        // Name the field from its label text alone, not the eye's label inside the same <label>.
        const caption = input.closest('label')?.querySelector(':scope > span:first-child');
        if (caption && !input.hasAttribute('aria-labelledby')) {
            caption.id ||= `${input.id || input.name}-label`;
            input.setAttribute('aria-labelledby', caption.id);
        }
        const wrapper = document.createElement('div');
        wrapper.className = 'field__with-action';
        input.before(wrapper);
        wrapper.append(input);

        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'field__icon-btn';
        button.innerHTML = '<span class="icon"><svg width="1em" height="1em"><use href="#icon-eye"></use></svg></span>';
        const render = (visible) => {
            button.setAttribute('aria-label', visible ? hidePassword : showPassword);
            button.setAttribute('aria-pressed', String(visible));
            button.querySelector('use').setAttribute('href', visible ? '#icon-eye-off' : '#icon-eye');
        };
        button.addEventListener('click', () => {
            const visible = input.type === 'password';
            input.type = visible ? 'text' : 'password';
            render(visible);
        });
        render(false);
        wrapper.append(button);
    });
}

function wireSessionTimeout() {
    sessionTimeoutCleanup();
    sessionTimeoutCleanup = () => {};

    const dialog = document.querySelector('[data-session-timeout]');
    if (!dialog) return;

    const idleMs = Number(dialog.dataset.idleSeconds) * 1000;
    const warningMs = Number(dialog.dataset.warningSeconds) * 1000;
    const countdown = dialog.querySelector('[data-session-countdown]');
    const storageKey = 'sessionLastActivity';
    const controller = new AbortController();
    const {signal} = controller;
    let lastActivity = Date.now();
    let tick;

    const remember = (time) => {
        lastActivity = time;
        try {
            localStorage.setItem(storageKey, String(time));
        } catch {}
    };

    const signOut = async () => {
        try {
            await postWithCsrf(dialog.dataset.logoutUrl);
        } finally {
            window.location.assign(`${dialog.dataset.signedOutUrl}&next=${encodeURIComponent(location.pathname)}`);
        }
    };

    const update = () => {
        const remaining = lastActivity + idleMs - Date.now();
        if (remaining <= 0) {
            clearInterval(tick);
            signOut();
            return;
        }
        const warning = remaining <= warningMs;
        dialog.hidden = !warning;
        if (warning) countdown.textContent = String(Math.ceil(remaining / 1000));
    };

    dialog.querySelector('[data-session-stay]').addEventListener('click', async () => {
        const response = await postWithCsrf(dialog.dataset.keepaliveUrl);
        if (response.ok) {
            remember(Date.now());
            update();
        } else {
            signOut();
        }
    }, {signal});

    window.addEventListener('storage', (event) => {
        if (event.key === storageKey && event.newValue) {
            lastActivity = Number(event.newValue);
            update();
        }
    }, {signal});

    remember(Date.now());
    tick = setInterval(update, 1000);
    sessionTimeoutCleanup = () => {
        clearInterval(tick);
        controller.abort();
    };
}

function wireLoanQuote() {
    const form = document.querySelector('[data-loan-quote]');
    if (!form) return;
    const output = form.querySelector('[data-loan-quote-output]');
    const monthlyRate = Number(form.dataset.annualRate) / 100 / 12;
    const {currency} = form.dataset;
    const format = (value) => `${currency} ${value.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;

    const render = () => {
        const principal = Number(form.elements.principal.value);
        const months = Number(form.elements.term_months.value);
        if (!principal || !months) {
            output.textContent = '';
            return;
        }
        const instalment = monthlyRate
            ? (principal * monthlyRate) / (1 - (1 + monthlyRate) ** -months)
            : principal / months;
        output.textContent = `About ${format(instalment)} a month, ${format(instalment * months)} in total.`;
    };

    form.addEventListener('input', render);
    render();
}

// The limit field only matters for the "up to a limit" mandate.
function wireMandateForms() {
    document.querySelectorAll('[data-mandate-form]').forEach((scope) => {
        const choices = [...scope.querySelectorAll('input[name="mandate"]')];
        const limit = scope.querySelector('[data-sole-limit]');
        if (!choices.length || !limit) return;
        const sync = () => {
            const needed = choices.some((choice) => choice.checked && choice.value === 'limit');
            limit.hidden = !needed;
            limit.querySelector('input').required = needed && !scope.closest('[data-co-holder]')?.hidden;
        };
        choices.forEach((choice) => choice.addEventListener('change', sync));
        scope.closest('form')?.elements.joint?.addEventListener('change', sync);
        sync();
    });
}

function wireAccountRequests() {
    document.querySelectorAll('[data-account-request]').forEach((form) => {
        const {joint, co_holder_email: coHolderEmail} = form.elements;
        const coHolder = form.querySelector('[data-co-holder]');
        const sync = () => {
            coHolder.hidden = !joint.checked;
            coHolderEmail.required = joint.checked;
        };
        joint.addEventListener('change', sync);
        sync();
    });
}

function wireNextOfKin() {
    const addButton = document.getElementById('add-next-of-kin');
    const forms = document.getElementById('next-of-kin-forms');
    const totalForms = document.getElementById('id_next_of_kin-TOTAL_FORMS');
    const emptyForm = document.getElementById('next-of-kin-empty-form');
    if (!addButton || !forms || !totalForms || !emptyForm) return;

    addButton.addEventListener('click', () => {
        const formIndex = Number(totalForms.value);
        forms.insertAdjacentHTML('beforeend', emptyForm.innerHTML.replaceAll('__prefix__', formIndex));
        totalForms.value = formIndex + 1;
    });
}
