(() => {
    const trigger = document.getElementById("support-contact-trigger");
    const dialog = document.getElementById("support-contact-dialog");
    if (!trigger || !dialog) return;

    trigger.addEventListener("click", () => dialog.showModal());
    dialog.addEventListener("close", () => trigger.focus({ preventScroll: true }));
    dialog.addEventListener("click", (event) => {
        if (event.target !== dialog) return;
        const { left, right, top, bottom } = dialog.getBoundingClientRect();
        if (event.clientX < left || event.clientX > right ||
            event.clientY < top || event.clientY > bottom) dialog.close();
    });
})();
