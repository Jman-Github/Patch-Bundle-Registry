// Shared accessible icon actions for cards and detail dialogs.
const paths = {
    download: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5"/>',
    link: '<path d="m10 13 4-4m-7 7-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0m0 7a4 4 0 0 0 6 0l4-4a4 4 0 0 0-6-6l-1 1" transform="translate(2 2) scale(.85)"/>',
    copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M15 8V4H4v11h4"/>',
    repository: '<path d="M5 3h14v18H5zM8 7h8M8 11h8M8 15h4"/>',
    signature: '<path d="m12 3 8 4v5c0 5-8 9-8 9s-8-4-8-9V7zM8 12l3 3 5-6"/>'
};
export function safeExternalUrl(value) {
    if (!value) return "";
    try {
        const url = new URL(String(value));
        return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password ? String(value) : "";
    } catch {
        return "";
    }
}
export function iconAction(kind, label, escape, {href, copy, disabled = false} = {}) {
    const safeHref = href !== undefined ? safeExternalUrl(href) : undefined;
    if (href !== undefined && !safeHref) return "";
    const tag = safeHref ? "a" : "button";
    const target = safeHref ? `href="${escape(safeHref)}" target="_blank" rel="noopener noreferrer"` :
        `type="button" ${disabled ? "disabled" : ""} data-copy-text="${escape(copy ?? "")}"`;
    return `<${tag} class="icon-action" ${target} aria-label="${escape(label)}" data-tooltip="${escape(label)}">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[kind]}</svg>
        <span class="action-tooltip" aria-hidden="true">${escape(label)}</span></${tag}>`;
}

/** Reseam releases support two import contracts; keep the choice local to this card. */
export function importFormatAction(escape, registryUrl, reseamUrl, registryDisabled = false) {
    const choices = [
        ["Registry URL (URV)", registryUrl, registryDisabled],
        ["Reseam Manager JSON", reseamUrl, false]
    ];
    return `<span class="copy-format-menu">
        <button type="button" class="icon-action copy-format-trigger"
            aria-expanded="false" aria-label="Choose import link format" data-tooltip="Choose import link format">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
                stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths.link}</svg>
            <span class="action-tooltip" aria-hidden="true">Choose import link format</span>
        </button>
        <span class="copy-format-options" role="group" aria-label="Import link format" hidden>
            ${choices.map(([label, url, disabled]) => `<button type="button" class="icon-action copy-format-option"
                data-copy-text="${escape(url)}" data-tooltip="Copy ${escape(label)}"
                aria-label="Copy ${escape(label)}" ${disabled ? "disabled" : ""}>${escape(label)}
                <span class="action-tooltip" aria-hidden="true">Copy ${escape(label)}</span></button>`).join("")}
        </span>
    </span>`;
}
export function bindActions(container) {
    const showFeedback = new Map();
    const pendingCopies = new WeakMap();
    container.querySelectorAll(".copy-format-trigger").forEach(trigger => {
        if (!trigger.classList?.contains?.("copy-format-trigger")) return;
        const options = trigger.parentElement.querySelector(".copy-format-options");
        let removeOutsideListener = null;
        const closeMenu = () => {
            pendingCopies.delete(trigger);
            options.hidden = true;
            trigger.setAttribute("aria-expanded", "false");
            removeOutsideListener?.();
            removeOutsideListener = null;
        };
        trigger._closeCopyFormatMenu = closeMenu;
        trigger.addEventListener("click", event => {
            event.preventDefault();
            event.stopPropagation();
            if (!options.hidden) {
                closeMenu();
                return;
            }
            options.hidden = false;
            trigger.setAttribute("aria-expanded", "true");
            if (globalThis.document?.addEventListener) {
                const onOutside = pointerEvent => {
                    if (trigger.parentElement.contains?.(pointerEvent.target)) return;
                    closeMenu();
                };
                globalThis.document.addEventListener("pointerdown", onOutside, true);
                removeOutsideListener = () => globalThis.document?.removeEventListener?.("pointerdown", onOutside, true);
            }
        });
        trigger.parentElement.addEventListener("focusout", event => {
            if (trigger.parentElement.contains(event.relatedTarget)) return;
            closeMenu();
        });
        // Escape must also work after keyboard focus moves into a copy option.
        trigger.parentElement.addEventListener("keydown", event => {
            if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
            if (event.key !== "Escape") return;
            if (options.hidden) return;
            event.preventDefault();
            event.stopPropagation();
            closeMenu();
            trigger.focus();
        });
    });
    container.querySelectorAll(".icon-action").forEach(action => {
        let holdTimer, hideTimer, held = false;
        const clearHold = () => clearTimeout(holdTimer);
        const resetTooltip = () => {
            clearTimeout(hideTimer);
            const tip = action.querySelector(".action-tooltip");
            if (tip) tip.textContent = action.dataset.tooltip;
            action.classList.remove("tooltip-visible");
        };
        const placeTooltip = () => {
            // Virtual rows are transformed; card labels stay relative to their buttons.
            if (!action.closest?.("dialog")) return;
            const rect = action.getBoundingClientRect?.();
            if (!rect) return;
            const tip = action.querySelector(".action-tooltip");
            // Fixed positioning keeps labels outside scrolling/overflow clips.
            tip.style.position = "fixed";
            tip.style.right = "auto";
            tip.style.width = "max-content";
            tip.style.maxWidth = Math.min(280, window.innerWidth - 16) + "px";
            tip.style.whiteSpace = "normal";
            const size = tip.getBoundingClientRect();
            tip.style.left = Math.max(8, Math.min(rect.right - size.width, window.innerWidth - size.width - 8)) + "px";
            tip.style.top = Math.max(8, rect.bottom + size.height + 12 <= window.innerHeight
                ? rect.bottom + 6 : rect.top - size.height - 6) + "px";
        };
        showFeedback.set(action, message => {
            const tip = action.querySelector(".action-tooltip");
            tip.textContent = message;
            action.classList.add("tooltip-visible");
            placeTooltip();
            clearTimeout(hideTimer);
            hideTimer = setTimeout(resetTooltip, 1800);
        });
        action.addEventListener("pointerenter", placeTooltip);
        action.addEventListener("focus", placeTooltip);
        action.addEventListener("pointerdown", event => {
            clearHold();
            held = false;
            if (event.pointerType === "mouse") return;
            resetTooltip();
            holdTimer = setTimeout(() => {
                held = true;
                action.classList.add("tooltip-visible");
                placeTooltip();
            }, 500);
        });
        const finishHold = () => {
            clearHold();
            if (!held) return;
            clearTimeout(hideTimer);
            hideTimer = setTimeout(() => {
                held = false;
                resetTooltip();
            }, 1800);
        };
        action.addEventListener("pointerup", finishHold);
        action.addEventListener("pointerleave", finishHold);
        action.addEventListener("pointercancel", () => {
            clearHold();
            held = false;
            resetTooltip();
        });
        action.addEventListener("contextmenu", event => { if (held) event.preventDefault(); });
        action.addEventListener("click", event => {
            if (!held) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            held = false;
        }, true);
        action.addEventListener("click", async event => {
            event.stopPropagation();
            if (!action.hasAttribute("data-copy-text")) return;
            event.preventDefault();
            const menu = action.classList.contains?.("copy-format-option") ? action.closest(".copy-format-menu") : null;
            const trigger = menu?.querySelector(".copy-format-trigger");
            const dialog = action.closest?.("dialog");
            const focus = action.ownerDocument?.activeElement;
            const owner = trigger || action;
            const request = {};
            pendingCopies.set(owner, request);
            let target = action;
            let message;
            try { await navigator.clipboard.writeText(action.dataset.copyText); message = "Copied!"; }
            catch { message = "Unable to copy"; }
            if (pendingCopies.get(owner) !== request) return;
            pendingCopies.delete(owner);
            if (action.isConnected === false || dialog?.open === false || menu?.querySelector(".copy-format-options").hidden) return;
            if (trigger && action.ownerDocument?.activeElement !== focus) return;
            if (message === "Copied!" && trigger) {
                if (trigger._closeCopyFormatMenu) trigger._closeCopyFormatMenu();
                else {
                    menu.querySelector(".copy-format-options").hidden = true;
                    trigger.setAttribute("aria-expanded", "false");
                }
                trigger.focus({ preventScroll: true });
                target = trigger;
            }
            (showFeedback.get(target) || showFeedback.get(action))(message);
            const status = dialog?.querySelector("[data-copy-status]") ||
                globalThis.document?.querySelector("[data-copy-status]");
            status?.replaceChildren(message);
        });
    });
}

