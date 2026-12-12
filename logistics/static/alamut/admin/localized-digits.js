(() => {
    const digits = "۰۱۲۳۴۵۶۷۸۹";
    const fieldSelector = [
        'input[type="number"]', 'input[type="tel"]',
        'input[inputmode="numeric"]', 'input[inputmode="decimal"]',
        'input[name$="phone"]', 'input[name$="postal_code"]',
        'input[name$="national_id"]', 'input[name$="license_number"]',
        'input[name$="smart_card_number"]', 'input[name$="plate"]',
    ].join(",");
    const toAscii = (value) => value.replace(/[۰-۹٠-٩]/g, (digit) =>
        String(digit.charCodeAt(0) - (digit >= "۰" ? 0x06f0 : 0x0660)));
    const toPersian = (value) => toAscii(value).replace(/[0-9]/g, (digit) => digits[Number(digit)]);
    const toNumber = (value) => toAscii(value).replace(/٫/g, ".");
    const moment = window.AlamutJalali?.default;
    const tehranClock = new Intl.DateTimeFormat("en-GB", {
        timeZone: "Asia/Tehran", year: "numeric", month: "numeric", day: "numeric",
        hour: "numeric", minute: "numeric", hourCycle: "h23",
    });

    function formatJalali(value) {
        if (!moment) return "";
        if (/^\d{4}-\d{2}-\d{2}$/.test(value)) {
            const date = moment.utc(value, "YYYY-MM-DD", true);
            return date.isValid() ? toPersian(date.format("jYYYY/jMM/jDD")) : "";
        }
        const timestamp = Date.parse(value);
        if (!Number.isFinite(timestamp)) return "";
        const parts = Object.fromEntries(
            tehranClock.formatToParts(timestamp).map(({ type, value }) => [type, Number(value)]),
        );
        const date = moment.utc([parts.year, parts.month - 1, parts.day, parts.hour, parts.minute]);
        return date.isValid() ? toPersian(date.format("jYYYY/jMM/jDD، HH:mm")) : "";
    }

    window.alamutFormatJalali = formatJalali;
    document.querySelectorAll("time[data-jalali][datetime]").forEach((element) => {
        const label = formatJalali(element.dateTime);
        if (label) element.textContent = label;
    });


    function localize(field) {
        const value = toPersian(field.value);
        if (value !== field.value) {
            const { selectionStart, selectionEnd, selectionDirection } = field;
            field.value = value;
            if (selectionStart !== null && selectionEnd !== null) {
                field.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
            }
        }
        if (field.dataset.localizedDigits === "number") {
            const number = document.createElement("input");
            number.type = "number";
            for (const attr of ["min", "max", "step"]) {
                const constraint = field.getAttribute(attr);
                if (constraint !== null) number.setAttribute(attr, constraint);
            }
            const raw = toNumber(value);
            number.value = raw;
            field.setCustomValidity(raw && !number.value ? "عدد معتبر وارد کنید." : number.validationMessage);
        }
    }

    function initialize(field) {
        if (field.dataset.localizedDigits) return;
        const numeric = field.type === "number";
        field.dataset.localizedDigits = numeric || field.inputMode === "decimal" ? "number" : "text";
        if (numeric) {
            field.type = "text";
            const step = field.getAttribute("step") ?? "1";
            field.inputMode = Number(step) % 1 === 0 ? "numeric" : "decimal";
        }
        if (field.placeholder) field.placeholder = toPersian(field.placeholder);
        if (field.defaultValue) field.defaultValue = toPersian(field.defaultValue);
        localize(field);
    }

    document.querySelectorAll("input[placeholder]").forEach((input) => {
        input.placeholder = toPersian(input.placeholder);
    });
    document.querySelectorAll(fieldSelector).forEach(initialize);
    document.addEventListener("focusin", ({ target }) => {
        if (target instanceof HTMLInputElement && target.matches(fieldSelector)) initialize(target);
    });
    document.addEventListener("input", ({ target }) => {
        if (target instanceof HTMLInputElement && target.dataset.localizedDigits) localize(target);
    });
    document.addEventListener("formdata", ({ target, formData }) => {
        for (const field of target.elements) {
            if (!field.dataset.localizedDigits || !field.name || field.matches(":disabled")) continue;
            const values = formData.getAll(field.name);
            if (values.length !== 1 || typeof values[0] !== "string") continue;
            const value = (field.dataset.localizedDigits === "number" ? toNumber : toAscii)(values[0]);
            if (value !== values[0]) formData.set(field.name, value);
        }
    }, true);
})();
