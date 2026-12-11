let sessionTimeoutCleanup = () => {};
let realtimeNotificationsCleanup = () => {};
let popoverInteractionsInitialized = false;
let modalInteractionsInitialized = false;
let ajaxFormsInitialized = false;
let notificationViewInteractionsInitialized = false;
let loadedPage = pageKey(location.href);

function pageKey(href) {
    const url = new URL(href, location.href);
    return url.pathname + url.search;
}

function initializeDashboard() {
    wireIcons();
    wireSidebar();
    wirePopovers();
    wireModals();
    wireAjaxForms();
    wireNotificationViews();
    wireSessionTimeout();
    wireLoanQuote();
    wireMockForms();
    wireMessages();
    wirePasswordToggles();
    wireRealtimeNotifications();
    wireAccountRequests();
    wireNextOfKin();
}

document.addEventListener('DOMContentLoaded', initializeDashboard, {once: true});
document.addEventListener('ajax:page-loaded', initializeDashboard);
window.addEventListener('ajax:page-replacing', () => {
    sessionTimeoutCleanup();
    realtimeNotificationsCleanup();
});

// Fill every `<span class="icon" data-icon="name">` with its sprite symbol.
// width/height="1em" here are a defensive fallback: if dashboard.css fails
// to load for any reason, the icon still sizes to its surrounding text
// instead of falling back to the browser's ~300x150 default SVG size.
function wireIcons() {
    document.querySelectorAll('[data-icon]').forEach((el) => {
        const name = el.getAttribute('data-icon');
        el.innerHTML = `<svg width="1em" height="1em"><use href="#icon-${name}"></use></svg>`;
    });
}

function wireSidebar() {
    const toggle = document.getElementById('sidebarToggle');
    const sidebar = document.getElementById('sidebar');
    const scrim = document.getElementById('sidebarScrim');
    if (!toggle || !sidebar) return;

    const close = () => {
        sidebar.classList.remove('is-open');
        scrim.classList.remove('is-visible');
        toggle.setAttribute('aria-expanded', 'false');
    };
    toggle.addEventListener('click', () => {
        const open = sidebar.classList.toggle('is-open');
        scrim.classList.toggle('is-visible', open);
        toggle.setAttribute('aria-expanded', String(open));
    });
    scrim.addEventListener('click', close);
}

function wirePopovers() {
    if (popoverInteractionsInitialized) return;

    document.addEventListener('click', (event) => {
        const target = event.target instanceof Element ? event.target : null;
        const trigger = target?.closest('[data-popover-trigger]');
        const selectedPopover = trigger?.closest('[data-popover]');
        document.querySelectorAll('[data-popover]').forEach((popover) => {
            const isClickInside = popover.contains(target);
            if (popover === selectedPopover) {
                const willOpen = !popover.classList.contains('is-open');
                document.querySelectorAll('[data-popover]').forEach((p) => p.classList.remove('is-open'));
                popover.classList.toggle('is-open', willOpen);
                trigger.setAttribute('aria-expanded', String(willOpen));
            } else if (!isClickInside) {
                popover.classList.remove('is-open');
            }
        });
    });

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') document.querySelectorAll('[data-popover]').forEach((p) => p.classList.remove('is-open'));
    });
    popoverInteractionsInitialized = true;
}

function wireModals() {
    if (modalInteractionsInitialized) return;

    document.addEventListener('click', (event) => {
        const target = event.target instanceof Element ? event.target : null;
        const openButton = target?.closest('[data-modal-open]');
        if (openButton) {
            const modal = document.getElementById(openButton.getAttribute('data-modal-open'));
            if (!modal) return;
            // Beneficiary "send" buttons pre-fill the recipient.
            const recipient = modal.querySelector('[data-recipient-input]');
            if (recipient) recipient.value = openButton.dataset.recipient || '';
            modal.hidden = false;
            modal.querySelector('input, select, button')?.focus();
            if (openButton.dataset.recipient) modal.querySelector('input[name="amount"]')?.focus();
            return;
        }

        const closeButton = target?.closest('[data-modal-close]');
        if (closeButton) {
            closeButton.closest('.modal').hidden = true;
            return;
        }

        // The session-timeout dialog must not be dismissible without a decision.
        const modal = target?.closest('.modal:not([data-session-timeout])');
        if (modal && target === modal) modal.hidden = true;
    });

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
            document.querySelectorAll('.modal:not([data-session-timeout])').forEach((modal) => {
                modal.hidden = true;
            });
        }
    });
    modalInteractionsInitialized = true;
}

function wireAjaxForms() {
    if (ajaxFormsInitialized) return;

    document.addEventListener('submit', async (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;

        // Forms that do something permanent ask first.
        const message = form.dataset.confirm;
        if (message && !window.confirm(message)) {
            event.preventDefault();
            return;
        }
        if (form.matches('[data-card-details-form]')) return;

        // Read attributes rather than form.action and friends: a field named "action" shadows those.
        const submitter = event.submitter;
        const attribute = (name) => submitter?.getAttribute(`form${name}`) || form.getAttribute(name) || '';
        const target = attribute('target');
        if (target && target !== '_self') return;
        const method = attribute('method').toUpperCase() === 'POST' ? 'POST' : 'GET';
        const url = new URL(attribute('action') || location.href, location.href);
        if (url.origin !== location.origin) return;

        event.preventDefault();
        // Read the fields before disabling the buttons: a disabled submitter drops its name and value.
        const data = submitter ? new FormData(form, submitter) : new FormData(form);
        const controls = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')];
        const previousDisabledState = controls.map((control) => control.disabled);
        controls.forEach((control) => {
            control.disabled = true;
        });
        form.setAttribute('aria-busy', 'true');

        try {
            const options = {
                method,
                credentials: 'same-origin',
                headers: {'X-Requested-With': 'XMLHttpRequest'},
            };
            if (method === 'GET') {
                url.search = new URLSearchParams(
                    [...data].map(([key, value]) => [key, typeof value === 'string' ? value : value.name]),
                ).toString();
            } else {
                options.body = data;
            }

            const response = await fetch(url, options);
            if (!await replaceAjaxPage(response, true)) showAjaxFormError(form);
        } catch {
            showAjaxFormError(form);
        } finally {
            if (form.isConnected) {
                form.removeAttribute('aria-busy');
                controls.forEach((control, index) => {
                    control.disabled = previousDisabledState[index];
                });
            }
        }
    });

    window.addEventListener('popstate', () => {
        if (pageKey(location.href) !== loadedPage) loadAjaxPage(location.href);
    });
    ajaxFormsInitialized = true;
}

function wireNotificationViews() {
    if (notificationViewInteractionsInitialized) return;

    document.addEventListener('click', (event) => {
        const target = event.target instanceof Element ? event.target : null;
        const view = target?.closest('[data-notification-view]');
        if (!view) return;
        view.closest('[data-notification-id], .notification-centre__item')
            ?.querySelector('form')?.requestSubmit();
    });

    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        const view = event.target instanceof Element ? event.target.closest('[data-notification-view]') : null;
        if (!view) return;
        event.preventDefault();
        view.closest('[data-notification-id], .notification-centre__item')
            ?.querySelector('form')?.requestSubmit();
    });
    notificationViewInteractionsInitialized = true;
}

async function replaceAjaxPage(response, addHistory) {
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
        if (addHistory) window.history.pushState({}, '', nextUrl.href);
        else window.history.replaceState({}, '', nextUrl.href);
    }
    loadedPage = pageKey(nextUrl.href);
    document.title = nextDocument.title;
    document.documentElement.lang = nextDocument.documentElement.lang;
    syncStylesheets(nextDocument);
    for (const {name} of [...document.body.attributes]) document.body.removeAttribute(name);
    for (const {name, value} of nextDocument.body.attributes) document.body.setAttribute(name, value);
    document.body.replaceChildren(...Array.from(nextDocument.body.childNodes, (node) => document.importNode(node, true)));
    document.dispatchEvent(new Event('ajax:page-loaded'));
    const anchor = nextUrl.hash && document.getElementById(decodeURIComponent(nextUrl.hash.slice(1)));
    if (anchor) anchor.scrollIntoView();
    else window.scrollTo(0, 0);
    document.querySelector('[autofocus]')?.focus();
    return true;
}

// The signed-in and signed-out layouts load their stylesheets in different orders.
function syncStylesheets(nextDocument) {
    const hrefs = (root) => [...root.querySelectorAll('link[rel="stylesheet"]')].map((link) => link.href);
    if (hrefs(document.head).join() === hrefs(nextDocument.head).join()) return;
    document.head.querySelectorAll('link[rel="stylesheet"]').forEach((link) => link.remove());
    nextDocument.head.querySelectorAll('link[rel="stylesheet"]').forEach((link) => {
        document.head.append(document.importNode(link, true));
    });
}

async function loadAjaxPage(url) {
    try {
        const response = await fetch(url, {
            credentials: 'same-origin',
            headers: {'X-Requested-With': 'XMLHttpRequest'},
        });
        if (!await replaceAjaxPage(response, false)) window.location.assign(url);
    } catch {
        window.location.assign(url);
    }
}

function showAjaxFormError(form) {
    let message = form.querySelector('[data-ajax-error]');
    if (!message) {
        message = document.createElement('p');
        message.dataset.ajaxError = '';
        message.className = 'message message--error';
        message.setAttribute('role', 'alert');
        form.prepend(message);
    }
    message.textContent = document.body.dataset.formError;
}

// Keep the existing client-side interaction, but allow real form submissions to proceed normally.
function wireMockForms() {
    document.querySelectorAll('[data-mock-submit]').forEach((form) => {
        form.addEventListener('submit', (event) => {
            const modal = form.closest('.modal');
            if (modal) {
                modal.hidden = true;
            }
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

    const socketPath = topbar.dataset.notificationSocket;
    const socketUrl = `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}${socketPath}`;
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
        socket.addEventListener('message', (event) => {
            let payload;
            try {
                payload = JSON.parse(event.data);
            } catch {
                return;
            }

            if (payload.type === 'notifications.snapshot') {
                Object.entries(payload.items || {}).forEach(([kind, items]) => {
                    const list = document.querySelector(`[data-notification-list="${kind}"]`);
                    if (!list) return;
                    list.replaceChildren();
                    items.forEach((notification) => list.append(createNotificationItem(notification, topbar)));
                    if (!items.length) list.append(createEmptyNotificationItem(kind));
                    updateNotificationCount(kind, payload.counts?.[kind] || 0);
                });
            } else if (payload.type === 'notifications.created' && payload.notification) {
                const notification = payload.notification;
                const list = document.querySelector(`[data-notification-list="${notification.kind}"]`);
                if (list && !list.querySelector(`[data-notification-id="${CSS.escape(notification.id)}"]`)) {
                    list.querySelector('.popover__empty')?.remove();
                    list.prepend(createNotificationItem(notification, topbar));
                    while (list.children.length > 5) list.lastElementChild.remove();
                }
                updateNotificationCount(notification.kind, payload.unread_count || 0);
            }
        });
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

function createNotificationItem(notification, topbar) {
    const item = document.createElement('li');
    const levels = ['info', 'success', 'warning', 'danger'];
    item.className = `popover__item${notification.kind === 'alert' && levels.includes(notification.level) ? ` popover__item--${notification.level}` : ''}`;
    item.dataset.notificationId = notification.id;

    if (notification.kind === 'alert') {
        const dot = document.createElement('span');
        dot.className = 'popover__dot';
        item.append(dot);
    } else {
        const avatar = document.createElement('span');
        avatar.className = 'popover__avatar';
        avatar.textContent = (notification.sender_name || 'K').slice(0, 1);
        item.append(avatar);
    }

    const content = document.createElement('div');
    const title = document.createElement('p');
    title.className = 'popover__title';
    title.textContent = notification.title;
    const meta = document.createElement('p');
    meta.className = 'popover__meta';
    meta.textContent = `${notification.body} · Just now`;
    content.append(title, meta);
    content.dataset.notificationView = '';
    content.setAttribute('role', 'button');
    content.tabIndex = 0;
    content.setAttribute('aria-label', topbar.dataset.viewLabel.replace('__title__', notification.title));
    item.append(content);

    const form = document.createElement('form');
    form.method = 'post';
    form.action = topbar.dataset.notificationReadUrl.replace(/\/0\/read\/$/, `/${encodeURIComponent(notification.id)}/read/`);
    const csrf = document.createElement('input');
    csrf.type = 'hidden';
    csrf.name = 'csrfmiddlewaretoken';
    csrf.value = getCookie('csrftoken');
    const button = document.createElement('button');
    button.type = 'submit';
    button.className = 'popover__item-action';
    button.setAttribute('aria-label', `${topbar.dataset.markReadLabel}: ${notification.title}`);
    button.textContent = topbar.dataset.markReadLabel;
    form.append(csrf, button);
    item.append(form);
    return item;
}

function createEmptyNotificationItem(kind) {
    const item = document.createElement('li');
    item.className = 'popover__empty';
    item.textContent = kind === 'alert' ? "You're all caught up." : 'No new messages.';
    return item;
}

function updateNotificationCount(kind, count) {
    const badge = document.querySelector(`[data-notification-count="${kind}"]`);
    if (!badge) return;
    badge.textContent = String(count);
    badge.hidden = count < 1;
}

// Toggles a password field between masked and plain text via its trailing button.
function wirePasswordToggles() {
    document.querySelectorAll('[data-password-toggle]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const input = document.getElementById(btn.getAttribute('data-password-toggle'));
            if (!input) return;
            const showing = input.type === 'text';
            input.type = showing ? 'password' : 'text';
            btn.setAttribute('aria-label', showing ? 'Show password' : 'Hide password');
        });
    });
}

function getCookie(name) {
    return document.cookie.split('; ').find((c) => c.startsWith(`${name}=`))?.split('=')[1] ?? '';
}

// Mirrors the server's sliding idle timeout: warns before it expires and lets the
// user extend it. Tabs share the last-activity time so one active tab keeps all alive.
function wireSessionTimeout() {
    sessionTimeoutCleanup();
    sessionTimeoutCleanup = () => {};

    const dialog = document.querySelector('[data-session-timeout]');
    if (!dialog) return;

    const idleMs = Number(dialog.dataset.idleSeconds) * 1000;
    const warningMs = Number(dialog.dataset.warningSeconds) * 1000;
    const countdown = dialog.querySelector('[data-session-countdown]');
    const storageKey = 'sessionLastActivity';
    let lastActivity = Date.now();
    let tick;
    const controller = new AbortController();

    const remember = (time) => {
        lastActivity = time;
        try { localStorage.setItem(storageKey, String(time)); } catch { /* private mode */ }
    };

    // End the session here rather than relying on the server's expiry, which can lag by a moment.
    const signOut = async () => {
        try {
            await fetch(dialog.dataset.logoutUrl, {
                method: 'POST',
                headers: {'X-CSRFToken': getCookie('csrftoken')},
                credentials: 'same-origin',
            });
        } finally {
            window.location.assign(`${dialog.dataset.signedOutUrl}&next=${encodeURIComponent(location.pathname)}`);
        }
    };

    const update = () => {
        const remaining = lastActivity + idleMs - Date.now();
        if (remaining <= 0) {
            clearInterval(tick);
            signOut();
        } else if (remaining <= warningMs) {
            dialog.hidden = false;
            countdown.textContent = String(Math.ceil(remaining / 1000));
        } else {
            dialog.hidden = true;
        }
    };

    dialog.querySelector('[data-session-stay]').addEventListener('click', async () => {
        const response = await fetch(dialog.dataset.keepaliveUrl, {
            method: 'POST',
            headers: {'X-CSRFToken': getCookie('csrftoken')},
            credentials: 'same-origin',
        });
        if (response.ok) {
            remember(Date.now());
            update();
        } else {
            signOut();
        }
    }, {signal: controller.signal});

    window.addEventListener('storage', (event) => {
        if (event.key === storageKey && event.newValue) {
            lastActivity = Number(event.newValue);
            update();
        }
    }, {signal: controller.signal});

    remember(Date.now());
    tick = setInterval(update, 1000);
    sessionTimeoutCleanup = () => {
        clearInterval(tick);
        controller.abort();
    };
}

// Live monthly-instalment preview on the loan application form.
function wireLoanQuote() {
    const form = document.querySelector('[data-loan-quote]');
    if (!form) return;
    const output = form.querySelector('[data-loan-quote-output]');
    const monthlyRate = Number(form.dataset.annualRate) / 100 / 12;
    const currency = form.dataset.currency;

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
        const format = (value) => `${currency} ${value.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
        output.textContent = `About ${format(instalment)} a month, ${format(instalment * months)} in total.`;
    };

    form.addEventListener('input', render);
    render();
}

// Opening an account: the co-holder's email only applies to a joint account.
function wireAccountRequests() {
    for (const form of document.querySelectorAll('[data-account-request]')) {
        const joint = form.elements.joint;
        const email = form.querySelector('[data-co-holder]');
        const sync = () => {
            email.hidden = !joint.checked;
            form.elements.co_holder_email.required = joint.checked;
        };
        joint.addEventListener('change', sync);
        sync();
    }
}

function wireNextOfKin() {
    const addButton = document.getElementById('add-next-of-kin');
    if (!addButton) return;
    const forms = document.getElementById('next-of-kin-forms');
    const totalForms = document.getElementById('id_next_of_kin-TOTAL_FORMS');
    const emptyForm = document.getElementById('next-of-kin-empty-form');
    if (!forms || !totalForms || !emptyForm) return;

    addButton.addEventListener('click', () => {
        const formIndex = Number(totalForms.value);
        forms.insertAdjacentHTML('beforeend', emptyForm.innerHTML.replaceAll('__prefix__', formIndex));
        totalForms.value = formIndex + 1;
    });
}
