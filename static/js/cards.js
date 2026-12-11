// The eye on a card shows its full details after the customer re-enters their password, then hides them again.
let cardDetailsCleanup = () => {};

function initializeCardDetails() {
    cardDetailsCleanup();
    const modal = document.querySelector('[data-card-details]');
    if (!modal) return;

    const form = modal.querySelector('[data-card-details-form]');
    const error = modal.querySelector('[data-card-details-error]');
    const status = document.querySelector('[data-card-status]');
    const visibleSeconds = Number(modal.dataset.visibleSeconds);
    let pending = null;
    const shown = new Map();
    const controller = new AbortController();

    const setIcon = (element, name) => {
        element.dataset.icon = name;
        element.innerHTML = `<svg width="1em" height="1em"><use href="#icon-${name}"></use></svg>`;
    };

    const announce = (label) => {
        if (status) status.textContent = status.dataset[label];
    };

    const setToggle = (tile, revealed) => {
        const toggle = tile.querySelector('[data-card-toggle]');
        const label = revealed ? toggle.dataset.labelHide : toggle.dataset.labelShow;
        toggle.setAttribute('aria-pressed', String(revealed));
        toggle.setAttribute('aria-label', label);
        toggle.title = label;
        setIcon(toggle.querySelector('[data-icon]'), revealed ? 'eye-off' : 'eye');
    };

    const hide = (tile) => {
        const state = shown.get(tile);
        if (!state) return;
        clearTimeout(state.timer);
        shown.delete(tile);
        const number = tile.querySelector('[data-card-number]');
        number.textContent = number.dataset.masked;
        tile.querySelector('[data-card-copy]').hidden = true;
        tile.querySelector('[data-card-timer]').hidden = true;
        tile.classList.remove('bank-card--revealed');
        setToggle(tile, false);
        announce('hiddenLabel');
    };

    const hideAll = () => [...shown.keys()].forEach(hide);

    const show = (tile, details) => {
        tile.querySelector('[data-card-number]').textContent = details.number;
        tile.querySelector('[data-card-copy]').hidden = false;
        const timer = tile.querySelector('[data-card-timer]');
        timer.hidden = false;
        timer.style.animation = 'none';
        void timer.offsetWidth;
        timer.style.animation = `bank-card-timer ${visibleSeconds}s linear forwards`;
        tile.classList.add('bank-card--revealed');
        setToggle(tile, true);
        shown.set(tile, {number: details.number.replace(/\s/g, ''), timer: setTimeout(() => hide(tile), visibleSeconds * 1000)});
        announce('shownLabel');
    };

    const askForPassword = (toggle) => {
        pending = {url: toggle.dataset.cardDetailsUrl, tile: toggle.closest('[data-card-tile]'), toggle};
        form.reset();
        error.hidden = true;
        modal.hidden = false;
        form.querySelector('input[name="password"]').focus();
    };

    document.querySelectorAll('[data-card-toggle]').forEach((toggle) => {
        toggle.addEventListener('click', () => {
            const tile = toggle.closest('[data-card-tile]');
            if (shown.has(tile)) hide(tile);
            else askForPassword(toggle);
        }, {signal: controller.signal});
    });

    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (!pending) return;
        const submit = form.querySelector('[type="submit"]');
        submit.disabled = true;
        try {
            const response = await fetch(pending.url, {
                method: 'POST',
                body: new FormData(form),
                credentials: 'same-origin',
                headers: {'X-Requested-With': 'fetch'},
            });
            const body = await response.json().catch(() => ({}));
            if (!response.ok) {
                error.textContent = body.error || modal.dataset.failureLabel;
                error.hidden = false;
                return;
            }
            form.reset();
            modal.hidden = true;
            show(pending.tile, body);
            pending.toggle.focus();
        } catch {
            error.textContent = modal.dataset.failureLabel;
            error.hidden = false;
        } finally {
            submit.disabled = false;
        }
    }, {signal: controller.signal});

    document.querySelectorAll('[data-card-copy]').forEach((copy) => {
        copy.addEventListener('click', async () => {
            const state = shown.get(copy.closest('[data-card-tile]'));
            if (!state) return;
            await navigator.clipboard.writeText(state.number);
            const icon = copy.querySelector('[data-icon]');
            setIcon(icon, 'check');
            announce('copiedLabel');
            setTimeout(() => setIcon(icon, 'copy'), 1500);
        }, {signal: controller.signal});
    });

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) hideAll();
    }, {signal: controller.signal});
    window.addEventListener('pagehide', hideAll);
    cardDetailsCleanup = () => {
        hideAll();
        controller.abort();
        window.removeEventListener('pagehide', hideAll);
    };
}

document.addEventListener('DOMContentLoaded', initializeCardDetails, {once: true});
document.addEventListener('ajax:page-loaded', initializeCardDetails);
window.addEventListener('ajax:page-replacing', () => cardDetailsCleanup());
