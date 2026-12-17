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
    const amountNames = ["price", "operator_price", "amount", "cargo_value", "recorded_cargo_value", "penalty_amount"];
    const toAmount = (value) => toNumber(value).replace(/[,٬\s]/g, "");
    const groupAmount = (value) => {
        const raw = toAmount(value);
        const match = raw.match(/^(-?)(\d+)(\.\d*)?$/);
        if (!match) return raw;
        return match[1] + match[2].replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (match[3] || "");
    };
    const moment = window.moment;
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

    document.querySelectorAll("input.vDateField").forEach((input) => {
        const label = input.value && formatJalali(input.value);
        if (label) input.value = label;
        input.classList.remove("vDateField");
        input.classList.add("alamut-jalali-input");
        input.inputMode = "numeric";
        input.placeholder = "۱۴۰۵/۰۱/۰۱";
        input.dir = "ltr";
        const isoValue = () => {
            const raw = toAscii(input.value.trim());
            const parts = raw.match(/^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$/);
            if (!parts) return "";
            const source = [parts[1], parts[2].padStart(2, "0"), parts[3].padStart(2, "0")].join("/");
            const date = moment.utc(source, "jYYYY/jMM/jDD", true).locale("en");
            return date.isValid() && date.format("jYYYY/jMM/jDD") === source ? date.format("YYYY-MM-DD") : "";
        };
        const validate = () => {
            input.setCustomValidity(!input.value.trim() || isoValue() ? "" : "تاریخ شمسی معتبر وارد کنید.");
        };
        input.addEventListener("input", validate);
        validate();
        input.form?.addEventListener("formdata", ({ formData }) => {
            if (!input.disabled && formData.has(input.name)) formData.set(input.name, isoValue());
        });
    });


    function localize(field) {
        const grouped = field.dataset.localizedDigits === "amount";
        const previous = field.value;
        const value = grouped ? groupAmount(previous) : toPersian(previous);
        if (value !== field.value) {
            const { selectionStart, selectionEnd, selectionDirection } = field;
            field.value = value;
            if (selectionStart !== null && selectionEnd !== null) {
                const caret = (position) => {
                    if (!grouped) return position;
                    let left = toAmount(previous.slice(0, position)).length;
                    let next = 0;
                    while (left > 0 && next < value.length) {
                        if (value[next++] !== ",") left--;
                    }
                    return next;
                };
                field.setSelectionRange(caret(selectionStart), caret(selectionEnd), selectionDirection);
            }
        }
        if (grouped || field.dataset.localizedDigits === "number") {
            const number = document.createElement("input");
            number.type = "number";
            for (const attr of ["min", "max", "step"]) {
                const constraint = field.getAttribute(attr);
                if (constraint !== null) number.setAttribute(attr, constraint);
            }
            const raw = grouped ? toAmount(value) : toNumber(value);
            number.value = raw;
            field.setCustomValidity(raw && !number.value ? "عدد معتبر وارد کنید." : number.validationMessage);
        }
    }

    function initialize(field) {
        if (field.dataset.localizedDigits) return;
        const numeric = field.type === "number";
        const grouped = numeric && amountNames.some((name) =>
            field.name === name || field.name.endsWith("-" + name));
        field.dataset.localizedDigits = grouped ? "amount" : numeric || field.inputMode === "decimal" ? "number" : "text";
        if (grouped) field.dir = "ltr";
        if (numeric) {
            field.type = "text";
            const step = field.getAttribute("step") ?? "1";
            field.inputMode = Number(step) % 1 === 0 ? "numeric" : "decimal";
        }
        if (field.placeholder) field.placeholder = toPersian(field.placeholder);
        if (field.defaultValue) field.defaultValue = grouped ? groupAmount(field.defaultValue) : toPersian(field.defaultValue);
        localize(field);
    }

    document.querySelectorAll("input[placeholder]").forEach((input) => {
        input.placeholder = toPersian(input.placeholder);
    });
    const amountDisplays = amountNames.flatMap((name) => [
        "td.field-" + name,
        ".form-row.field-" + name + " .readonly",
    ]).join(",");
    document.querySelectorAll(amountDisplays).forEach((element) => {
        if (element.childElementCount) return;
        const value = element.textContent.trim();
        if (/^-?\d+(?:\.\d+)?$/.test(toAmount(value))) element.textContent = groupAmount(value);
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
            const mode = field.dataset.localizedDigits;
            const value = (mode === "amount" ? toAmount : mode === "number" ? toNumber : toAscii)(values[0]);
            if (value !== values[0]) formData.set(field.name, value);
        }
    }, true);
})();
