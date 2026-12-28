(() => {
    const config = document.getElementById("alamut-vehicle-editor");
    const tractor = document.getElementById("id_tractor_type");
    const trailer = document.getElementById("id_trailer_type");
    const capacity = document.getElementById("id_capacity");
    const standardText = document.querySelector("[data-vehicle-standard]");
    if (!config || !tractor || !trailer || !capacity) return;

    const { registration, standards, tractor: savedTractor, trailer: savedTrailer, legacySpecs } =
        JSON.parse(config.textContent);
    const fields = [...document.querySelectorAll("select[data-vehicle-spec]")];
    const priorTrailer = [...trailer.options].find((option) => option.value === savedTrailer);
    const number = new Intl.NumberFormat("fa-IR", { maximumFractionDigits: 2 });
    const ascii = (value) => value.replace(/[۰-۹٠-٩]/g, (digit) =>
        String(digit.charCodeAt(0) - (digit >= "۰" ? 0x06f0 : 0x0660))).replace("٫", ".");

    function replaceChoices(select, choices, prompt, required, value) {
        const empty = new Option(prompt, "");
        empty.disabled = required;
        empty.hidden = required;
        select.replaceChildren(empty, ...choices.map(({ label, value }) => new Option(label, value)));
        select.value = choices.some((choice) => choice.value === value) ? value : "";
        select.required = required;
    }

    function updateStandard() {
        const standard = standards[tractor.value];
        const dimensions = standard?.trailers[trailer.value];
        const labels = standard ? [`تا ${number.format(standard.capacityTons)} تن`] : [];
        for (const [label, cm] of [
            ["طول", dimensions?.lengthCm],
            ["عرض", dimensions?.widthCm],
            ["ارتفاع", dimensions?.heightCm],
        ]) {
            if (cm != null) labels.push(`${label} تا ${number.format(cm / 100)} متر`);
        }
        if (standardText) standardText.textContent = labels.join("، ") || "—";
    }

    function updateCabin(rebuild) {
        const configuration = registration.configurations[tractor.value]?.[trailer.value] ?? [];
        const savedCombination = tractor.value === savedTractor && trailer.value === savedTrailer;
        for (const select of fields) {
            const key = select.dataset.vehicleSpec;
            const field = configuration.find(({ key: candidate }) => candidate === key);
            const row = select.closest(".form-row");
            row.hidden = !field;
            select.disabled = !field;
            if (!field) continue;

            const label = row.querySelector("label");
            label.textContent = field.title + ":";
            if (!rebuild) continue;
            const choices = field.options.slice();
            const legacy = legacySpecs[key];
            if (savedCombination && legacy && !choices.some(({ value }) => value === legacy.value)) {
                choices.push(legacy);
            }
            replaceChoices(select, choices, savedCombination ? "ثبت نشده" : "انتخاب کنید",
                !savedCombination, select.value || (savedCombination && legacy?.value) || "");
        }
        const empty = fields.every((select) => select.disabled);
        const oldHeight = document.querySelector(".field-legacy_ground_height");
        const height = oldHeight?.querySelector(".readonly")?.textContent.trim();
        const showOldHeight = savedCombination && height && height !== "—";
        if (oldHeight) oldHeight.hidden = !showOldHeight;
        const specGroup = document.querySelector(".alamut-vehicle-specs");
        if (specGroup) specGroup.hidden = empty && !showOldHeight;
        updateStandard();
    }

    tractor.addEventListener("change", () => {
        const choices = (registration.trailers[tractor.value] ?? []).filter(({ value }) =>
            !registration.discontinuedTrailers.includes(value) ||
            (tractor.value === savedTractor && value === savedTrailer));
        if (tractor.value === savedTractor && priorTrailer && !choices.some(({ value }) => value === savedTrailer)) {
            choices.push({ value: savedTrailer, label: priorTrailer.textContent.trim() });
        }
        replaceChoices(trailer, choices, "انتخاب گاری", Boolean(tractor.value), "");
        updateCabin(true);
    });
    trailer.addEventListener("change", () => {
        updateCabin(true);
        const limit = standards[tractor.value]?.capacityTons;
        if (limit && (!capacity.value || Number(ascii(capacity.value)) > limit)) {
            capacity.value = capacity.type === "number" ? String(limit) : number.format(limit);
            capacity.dispatchEvent(new Event("input", { bubbles: true }));
        }
    });
    updateCabin(false);
})();
