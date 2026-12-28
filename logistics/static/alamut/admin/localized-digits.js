(() => {
    const digits = "۰۱۲۳۴۵۶۷۸۹";
    const fieldSelector = [
        'input[type="number"]', 'input[type="tel"]',
        'input[inputmode="numeric"]', 'input[inputmode="decimal"]',
        'input[name$="phone"]', 'input[name$="postal_code"]',
        'input[name$="national_id"]', 'input[name$="license_number"]',
        'input[name$="smart_card_number"]', 'input[name$="plate"]',
        'input[name$="first_name"]', 'input[name$="last_name"]',
        'input[name$="full_name"]', 'input[name$="recipient_name"]',
        'input[name$="emergency_name"]',
    ].join(",");
    const toAscii = (value) => value.replace(/[۰-۹٠-٩]/g, (digit) =>
        String(digit.charCodeAt(0) - (digit >= "۰" ? 0x06f0 : 0x0660)));
    const toPersian = (value) => toAscii(value).replace(/[0-9]/g, (digit) => digits[Number(digit)]);
    const toNumber = (value) => toAscii(value).replace(/٫/g, ".");
    const nameField = /(?:^|[-_])(?:first_name|last_name|full_name|recipient_name|emergency_name)$/;
    const digitField = /(?:^|[-_])(?:phone|postal_code|national_id|license_number|smart_card_number)$/;
    const amountNames = ["price", "operator_price", "amount", "cargo_value", "recorded_cargo_value", "penalty_amount"];
    const toAmount = (value) => toNumber(value).replace(/[,٬\s]/g, "");
    const groupAmount = (value) => {
        const raw = toAmount(value);
        const match = raw.match(/^(-?)(\d+)(\.\d*)?$/);
        if (!match) return toPersian(raw);
        const integer = match[2].replace(/\B(?=(\d{3})+(?!\d))/g, "٬");
        return toPersian(match[1] + integer + (match[3] || "").replace(".", "٫"));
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
        if (!moment) return;
        const label = input.value && formatJalali(input.value);
        if (label) input.value = label;
        input.classList.remove("vDateField");
        input.classList.add("alamut-jalali-input");
        input.inputMode = "numeric";
        input.placeholder = "۱۴۰۵/۰۱/۰۱";
        input.dir = "ltr";
        input.dataset.localizedDigits = "date";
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
        input.addEventListener("input", () => {
            localize(input);
            validate();
        });
        validate();
        input.form?.addEventListener("formdata", ({ formData }) => {
            if (!input.disabled && formData.has(input.name)) formData.set(input.name, isoValue());
        });
    });

    function filterCharacters(field, value) {
        const mode = field.dataset.localizedDigits;
        if (mode === "letters") return value.replace(/[^\p{L}\p{M} \u200c\u200d'’\-]/gu, "");
        if (mode === "date") return toAscii(value).replace(/[^\d/\-]/g, "");
        if (mode === "text") return value;
        const raw = toNumber(value);
        const signed = Number(field.min) < 0;
        if (!signed && raw.trimStart().startsWith("-")) return "";
        const sign = signed && raw.startsWith("-") ? "-" : "";
        if (field.inputMode !== "decimal") return sign + raw.replace(/\D/g, "");
        const [whole, ...fraction] = raw.replace(/[^\d.]/g, "").split(".");
        return sign + whole + (fraction.length ? "." + fraction.join("") : "");
    }

    function displayValue(field, value) {
        const filtered = filterCharacters(field, value);
        return field.dataset.localizedDigits === "amount" ? groupAmount(filtered) : toPersian(filtered);
    }

    function localize(field) {
        const grouped = field.dataset.localizedDigits === "amount";
        const previous = field.value;
        const value = displayValue(field, previous);
        if (value !== field.value) {
            const { selectionStart, selectionEnd, selectionDirection } = field;
            field.value = value;
            if (selectionStart !== null && selectionEnd !== null) {
                const caret = (position) => {
                    let left = filterCharacters(field, previous.slice(0, position)).length;
                    let next = 0;
                    while (left > 0 && next < value.length) {
                        if (value[next++] !== "٬" || !grouped) left--;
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
        if (field.dataset.localizedDigits || field.type === "hidden") return;
        const numeric = field.type === "number";
        const grouped = numeric && amountNames.some((name) =>
            field.name === name || field.name.endsWith("-" + name));
        field.dataset.localizedDigits = grouped ? "amount"
            : numeric || field.inputMode === "decimal" ? "number"
            : nameField.test(field.name) ? "letters"
            : field.type === "tel" || ["numeric", "tel"].includes(field.inputMode) || digitField.test(field.name) ? "digits"
            : "text";
        if (grouped) field.dir = "ltr";
        if (numeric) {
            field.type = "text";
            const step = field.getAttribute("step") ?? "1";
            field.inputMode = step === "any" || Number(step) % 1 !== 0 ? "decimal" : "numeric";
        }
        if (field.placeholder) field.placeholder = toPersian(field.placeholder);
        if (field.defaultValue) field.defaultValue = displayValue(field, field.defaultValue);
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
    const content = document.getElementById("content");
    const excludedText = "script, style, pre, code, textarea, [contenteditable], [hidden]";
    function localizeText(text) {
        const parent = text.parentElement;
        if (!parent || parent.closest(excludedText)) return;
        const value = toPersian(text.data);
        if (value === text.data) return;
        if (parent instanceof HTMLOptionElement && !parent.hasAttribute("value")) {
            parent.setAttribute("value", parent.value);
        }
        text.data = value;
    }
    function localizeContent(node) {
        if (node instanceof Text) {
            localizeText(node);
        } else if (node instanceof Element && !node.closest(excludedText)) {
            const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
            while (walker.nextNode()) localizeText(walker.currentNode);
        }
    }
    if (content) {
        localizeContent(content);
        new MutationObserver((changes) => {
            for (const change of changes) {
                for (const node of change.addedNodes) localizeContent(node);
            }
        }).observe(content, { subtree: true, childList: true });
    }
    document.querySelectorAll(fieldSelector).forEach(initialize);
    document.addEventListener("focusin", ({ target }) => {
        if (target instanceof HTMLInputElement && target.matches(fieldSelector)) initialize(target);
    });
    document.addEventListener("input", ({ target }) => {
        if (target instanceof HTMLInputElement && target.dataset.localizedDigits &&
            target.dataset.localizedDigits !== "date") localize(target);
    });
    document.addEventListener("formdata", ({ target, formData }) => {
        for (const field of target.elements) {
            if (!field.dataset.localizedDigits || !field.name || field.matches(":disabled")) continue;
            const values = formData.getAll(field.name);
            if (values.length !== 1 || typeof values[0] !== "string") continue;
            const mode = field.dataset.localizedDigits;
            if (mode === "date") continue;
            const value = (mode === "amount" ? toAmount : mode === "number" ? toNumber : toAscii)(values[0]);
            if (value !== values[0]) formData.set(field.name, value);
        }
    }, true);
})();
