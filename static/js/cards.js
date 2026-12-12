let cardDetailsCleanup = () => {};

function initialiseCardDetails() {
    cardDetailsCleanup();
    const modal = document.querySelector('[data-card-details]');
    if (!modal) return;

    const form = modal.querySelector('[data-card-details-form]');
    const error = modal.querySelector('[data-card-details-error]');
    const status = document.querySelector('[data-card-status]');
    const visibleSeconds = Number(modal.dataset.visibleSeconds);
    const shown = new Map();
    const controller = new AbortController();
    const {signal} = controller;
    let pending = null;

    const listen = (target, type, handler) => target.addEventListener(type, handler, {signal});
    const tileOf = (element) => element.closest('[data-card-tile]');

    const setIcon = (element, name) => {
        element.dataset.icon = name;
        element.innerHTML = `<svg width="1em" height="1em"><use href="#icon-${name}"></use></svg>`;
    };

    const announce = (label) => {
        if (status) status.textContent = status.dataset[label];
    };

    const showError = (message) => {
        error.textContent = message;
        error.hidden = false;
    };

    const setRevealed = (tile, revealed) => {
        const toggle = tile.querySelector('[data-card-toggle]');
        const label = revealed ? toggle.dataset.labelHide : toggle.dataset.labelShow;
        toggle.setAttribute('aria-pressed', String(revealed));
        toggle.setAttribute('aria-label', label);
        toggle.title = label;
        setIcon(toggle.querySelector('[data-icon]'), revealed ? 'eye-off' : 'eye');
        tile.querySelector('[data-card-copy]').hidden = !revealed;
        tile.querySelector('[data-card-timer]').hidden = !revealed;
        tile.classList.toggle('bank-card--revealed', revealed);
    };

    const hide = (tile) => {
        const state = shown.get(tile);
        if (!state) return;
        clearTimeout(state.timer);
        shown.delete(tile);
        const number = tile.querySelector('[data-card-number]');
        number.textContent = number.dataset.masked;
        setRevealed(tile, false);
        announce('hiddenLabel');
    };

    const hideAll = () => [...shown.keys()].forEach(hide);

    const show = (tile, {number}) => {
        tile.querySelector('[data-card-number]').textContent = number;
        setRevealed(tile, true);
        const timer = tile.querySelector('[data-card-timer]');
        timer.style.animation = 'none';
        void timer.offsetWidth;
        timer.style.animation = `bank-card-timer ${visibleSeconds}s linear forwards`;
        shown.set(tile, {
            number: number.replace(/\s/g, ''),
            timer: setTimeout(() => hide(tile), visibleSeconds * 1000),
        });
        announce('shownLabel');
    };

    const askForPassword = (toggle) => {
        pending = {url: toggle.dataset.cardDetailsUrl, tile: tileOf(toggle), toggle};
        form.reset();
        error.hidden = true;
        modal.hidden = false;
        form.querySelector('input[name="password"]').focus();
    };

    const isStale = (request) => signal.aborted || request !== pending || modal.hidden;

    document.querySelectorAll('[data-card-toggle]').forEach((toggle) => {
        listen(toggle, 'click', () => {
            const tile = tileOf(toggle);
            if (shown.has(tile)) hide(tile);
            else askForPassword(toggle);
        });
    });

    listen(form, 'submit', async (event) => {
        event.preventDefault();
        const request = pending;
        if (!request) return;
        const submit = form.querySelector('[type="submit"]');
        submit.disabled = true;
        const stopLoading = showLoading(submit);
        try {
            const response = await fetch(request.url, {
                method: 'POST',
                body: new FormData(form),
                credentials: 'same-origin',
                headers: {'X-Requested-With': 'fetch'},
                signal,
            });
            const body = await response.json().catch(() => ({}));
            if (isStale(request)) return;
            if (!response.ok || !body.number) {
                showError(body.error || modal.dataset.failureLabel);
                return;
            }
            form.reset();
            modal.hidden = true;
            show(request.tile, body);
            request.toggle.focus();
        } catch {
            if (!isStale(request)) showError(modal.dataset.failureLabel);
        } finally {
            stopLoading();
            submit.disabled = false;
        }
    });

    document.querySelectorAll('[data-card-copy]').forEach((copy) => {
        listen(copy, 'click', async () => {
            const state = shown.get(tileOf(copy));
            if (!state) return;
            await navigator.clipboard.writeText(state.number);
            const icon = copy.querySelector('[data-icon]');
            setIcon(icon, 'check');
            announce('copiedLabel');
            setTimeout(() => setIcon(icon, 'copy'), 1500);
        });
    });

    listen(document, 'visibilitychange', () => {
        if (document.hidden) hideAll();
    });
    listen(window, 'pagehide', hideAll);

    cardDetailsCleanup = () => {
        hideAll();
        controller.abort();
    };
}

document.addEventListener('DOMContentLoaded', initialiseCardDetails, {once: true});
document.addEventListener('ajax:page-loaded', initialiseCardDetails);
window.addEventListener('ajax:page-replacing', () => cardDetailsCleanup());
