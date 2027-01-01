(() => {
    const form = document.querySelector("form[data-draft-photo-form]");
    if (!form) return;
    const submit = form.querySelector('button[type="submit"]');
    let active = 0;
    for (const picker of form.querySelectorAll("input[data-draft-photo]")) {
        const token = form.elements.namedItem(picker.dataset.draftPhoto);
        const status = document.createElement("span");
        const preview = document.createElement("img");
        preview.className = "alamut-attachment-image";
        preview.alt = "پیش‌نمایش تصویر انتخاب‌شده";
        preview.hidden = true;
        status.setAttribute("role", "status");
        status.textContent = token.value ? "تصویر بارگذاری شده است." : "";
        picker.insertAdjacentElement("afterend", status);
        status.insertAdjacentElement("afterend", preview);
        picker.addEventListener("change", async () => {
            const file = picker.files[0];
            if (!file) return;
            if (file.size > Number(picker.dataset.maxBytes)) {
                status.textContent = "حجم هر تصویر حداکثر ۲۰ مگابایت است.";
                picker.value = "";
                return;
            }
            const body = new FormData();
            body.set("file", file);
            picker.disabled = true;
            active++;
            submit.disabled = true;
            status.textContent = "در حال بارگذاری…";
            try {
                const url = form.dataset.draftPhotoForm + (token.value ? token.value + "/" : "");
                const request = {
                    method: "POST", body,
                    headers: { "X-CSRFToken": form.elements.csrfmiddlewaretoken.value },
                };
                let response = await fetch(url, request);
                if (token.value && response.status === 404) {
                    response = await fetch(form.dataset.draftPhotoForm, request);
                }
                const result = await response.json().catch(() => null);
                if (!response.ok || !result?.id) {
                    const detail = Array.isArray(result) ? result[0] : result?.detail;
                    throw new Error(detail || "بارگذاری انجام نشد. تصویر را دوباره انتخاب کنید.");
                }
                token.value = result.id;
                status.textContent = "تصویر بارگذاری شد. برای جایگزینی، تصویر دیگری انتخاب کنید.";
                if (preview.src.startsWith("blob:")) URL.revokeObjectURL(preview.src);
                preview.src = result.preview_url || URL.createObjectURL(file);
                preview.hidden = false;
            } catch (error) {
                status.textContent = error.message || "بارگذاری تصویر انجام نشد.";
            } finally {
                picker.value = "";
                picker.disabled = false;
                active--;
                submit.disabled = active > 0;
            }
        });
    }
    form.addEventListener("submit", (event) => {
        if (active) event.preventDefault();
    });
})();
