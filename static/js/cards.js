// Shows a card's full details after the customer re-enters their password, then hides them again.
(() => {
    const modal = document.querySelector('[data-card-details]');
    if (!modal) return;

    const form = modal.querySelector('[data-card-details-form]');
    const error = modal.querySelector('[data-card-details-error]');
    const visibleSeconds = Number(modal.dataset.visibleSeconds);
    let pending = null;
    const shown = new Map();

    const showError = (message) => {
        error.textContent = message;
        error.hidden = false;
    };

    const hide = (tile) => {
        const state = shown.get(tile);
        if (!state) return;
        clearInterval(state.timer);
        shown.delete(tile);
        const number = tile.querySelector('[data-card-number]');
        number.textContent = number.dataset.masked;
        tile.querySelector('[data-card-revealed]').hidden = true;
        tile.querySelector('[data-card-details-url]').hidden = false;
    };

    const hideAll = () => [...shown.keys()].forEach(hide);

    const show = (tile, details) => {
        hide(tile);
        tile.querySelector('[data-card-number]').textContent = details.number;
        tile.querySelector('[data-card-details-url]').hidden = true;
        tile.querySelector('[data-card-revealed]').hidden = false;
        const countdown = tile.querySelector('[data-card-countdown]');
        let remaining = visibleSeconds;
        const tick = () => {
            countdown.textContent = modal.dataset.countdownLabel.replace('{seconds}', remaining);
            if (remaining-- <= 0) hide(tile);
        };
        shown.set(tile, {number: details.number.replace(/\s/g, ''), timer: setInterval(tick, 1000)});
        tick();
    };

    document.querySelectorAll('[data-card-details-url]').forEach((button) => {
        button.addEventListener('click', () => {
            pending = {url: button.dataset.cardDetailsUrl, tile: button.closest('[data-card-tile]')};
            form.reset();
            error.hidden = true;
        });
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
                showError(body.error || modal.dataset.failureLabel);
                return;
            }
            form.reset();
            modal.hidden = true;
            show(pending.tile, body);
        } catch {
            showError(modal.dataset.failureLabel);
        } finally {
            submit.disabled = false;
        }
    });

    document.querySelectorAll('[data-card-tile]').forEach((tile) => {
        tile.querySelector('[data-card-hide]')?.addEventListener('click', () => hide(tile));
        const copy = tile.querySelector('[data-card-copy]');
        copy?.addEventListener('click', async () => {
            const state = shown.get(tile);
            if (!state) return;
            await navigator.clipboard.writeText(state.number);
            const label = copy.textContent;
            copy.textContent = copy.dataset.copiedLabel;
            setTimeout(() => { copy.textContent = label; }, 1500);
        });
    });

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) hideAll();
    });
    window.addEventListener('pagehide', hideAll);
})();
