"use strict";

const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";

function jsonBlock(container, selector, fallback) {
    const node = container.querySelector(selector);
    return node ? JSON.parse(node.textContent) : fallback;
}

function formValues(form) {
    const object = {};
    for (const control of form.elements) {
        if (!control.name || control.disabled || control.type === "submit" || control.dataset.skip !== undefined) continue;
        if (control.type === "checkbox") {
            if (control.checked || control.dataset.boolean !== undefined) object[control.name] = control.checked;
            continue;
        }
        let value = control.value;
        if (value === "" && control.dataset.null !== undefined) value = null;
        else if (value === "" && control.dataset.empty === undefined) continue;
        else if (control.dataset.integer !== undefined) value = Number(value);
        object[control.name] = value;
    }
    return object;
}

function payload(form) {
    const fields = formValues(form);
    const mode = form.dataset.mode;
    if (mode === "patch-asset") {
        const version = Number(fields.version_no);
        delete fields.version_no;
        return {version_no: version, changes: fields};
    }
    if (mode === "assessment") {
        const method = jsonBlock(form, ".default-json", {});
        method.weights = Array.from(form.querySelectorAll("[data-weight]"), item => item.value);
        method.threshold = fields.threshold;
        method.tariff = fields.tariff;
        for (const control of form.querySelectorAll("[data-reference]")) {
            method.references[control.dataset.category][control.dataset.reference] = control.value;
        }
        return {as_of: fields.as_of, scope: {category: fields.category ?? "", department: fields.department ?? "", location: fields.location ?? ""}, method};
    }
    if (mode === "scenario") {
        const monthly = {};
        const previous = jsonBlock(form, ".default-json", {});
        for (const row of form.querySelectorAll("[data-month]")) {
            const month = row.dataset.month;
            const limits = Object.fromEntries([...row.querySelectorAll("input")].filter(element => element.value !== "")
                                               .map(element => [element.dataset.limit, element.value]));
            for (const key of ["departments", "contractors"]) {
                if (previous.monthly?.[month]?.[key]) limits[key] = previous.monthly[month][key];
            }
            if (Object.keys(limits).length) monthly[month] = limits;
        }
        const mandatory = {};
        for (const row of form.querySelectorAll("[data-mandatory]")) {
            if (row.querySelector("select").value) mandatory[row.querySelector("select").value] = row.querySelector("input").value || null;
        }
        const constraints = {as_of: fields.as_of, start_month: fields.start_month, horizon: Number(fields.horizon), monthly, mandatory};
        for (const key of ["total_budget_rub", "candidate_limit", "seconds", "secondary_seconds"]) {
            if (key in fields) constraints[key] = fields[key];
        }
        const detailed = form.querySelector("[data-custom-limits]")?.value;
        if (detailed?.trim()) {
            const extra = JSON.parse(detailed);
            for (const [month, limits] of Object.entries(extra)) monthly[month] = {...monthly[month], ...limits};
        }
        const configuration = {title: fields.title, assessment_id: Number(fields.assessment_id), constraints,
                contractor_ids: [...form.querySelectorAll("[data-contractor]:checked")].map(item => Number(item.value))};
        return form.dataset.revise === undefined ? configuration : {title: fields.title, configuration};
    }
    if (mode === "run") return {algorithms: form.dataset.algorithms.split(","), retry: fields.retry ?? false};
    if (mode === "export") return {format: fields.format, filters: jsonBlock(form, ".filter-json", {})};
    if (mode === "json-editor") return JSON.parse(form.querySelector("textarea").value);
    if (mode === "stored") return {...jsonBlock(form, ".default-json", {}), ...fields};
    return fields;
}

document.addEventListener("submit", async event => {
    const form = event.target.closest("form[data-endpoint]");
    if (!form) return;
    event.preventDefault();
    const button = event.submitter;
    if (button) button.disabled = true;
    const message = form.querySelector("[role=status]");
    if (message) message.textContent = "";
    try {
        const multipart = form.enctype === "multipart/form-data";
        const headers = {"X-CSRF-Token": csrf, "Accept": "application/json"};
        if (!multipart) headers["Content-Type"] = "application/json";
        const url = new URL(form.dataset.endpoint, window.location.origin);
        const demo = form.dataset.mode === "demo";
        if (demo) {
            for (const [key, value] of Object.entries(formValues(form))) url.searchParams.set(key, value);
        }
        const response = await fetch(url, {method: form.dataset.method || "POST", headers,
            body: multipart ? new FormData(form) : JSON.stringify(demo ? {} : payload(form))});
        if (!response.ok) {
            const problem = await response.json().catch(() => ({}));
            throw new Error(problem.detail || "Не удалось выполнить операцию.");
        }
        if (form.dataset.download !== undefined) {
            const blob = URL.createObjectURL(await response.blob());
            const link = document.createElement("a");
            link.href = blob;
            link.download = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "")?.[1] || "report";
            link.click();
            setTimeout(() => URL.revokeObjectURL(blob), 500);
            return;
        }
        const data = await response.json();
        if (form.dataset.redirect) {
            const next = form.dataset.redirect.replace("{id}", String(data.id ?? data[0]?.id ?? ""));
            window.location.assign(next);
        } else {
            window.location.reload();
        }
    } catch (error) {
        if (message) message.textContent = error.message;
    } finally {
        if (button) button.disabled = false;
    }
});
document.body.classList.add("forms-ready");

for (const form of document.querySelectorAll("form[data-mode=scenario]")) {
    const dateField = form.querySelector("[name=start_month]");
    const horizon = form.querySelector("[name=horizon]");
    const container = form.querySelector("[data-calendar]");
    const previous = jsonBlock(form, ".default-json", {});
    const updateMonths = () => {
        const values = {...previous.monthly, ...Object.fromEntries([...container.querySelectorAll("[data-month]")].map(row => [
            row.dataset.month, Object.fromEntries([...row.querySelectorAll("input")].map(input => [input.dataset.limit, input.value]))
        ]))};
        container.replaceChildren();
        const start = dateField.value.slice(0, 7);
        if (!start) return;
        for (let index = 0; index < Math.min(Number(horizon.value), 12); index++) {
            const month = new Date(start + "-01T00:00:00Z");
            month.setUTCMonth(month.getUTCMonth() + index);
            const key = month.toISOString().slice(0, 10);
            const clone = form.querySelector("template[data-month-template]").content.cloneNode(true);
            const row = clone.querySelector("tr");
            row.dataset.month = key;
            row.querySelector("th").textContent = key.slice(0, 7);
            for (const input of row.querySelectorAll("input")) {
                input.value = values[key]?.[input.dataset.limit] ?? "";
                input.setAttribute("aria-label", key.slice(0, 7) + " " + input.dataset.title);
            }
            container.append(clone);
        }
    };
    dateField.addEventListener("change", updateMonths);
    horizon.addEventListener("change", updateMonths);
    form.querySelector("[data-add-mandatory]")?.addEventListener("click", () => {
        form.querySelector("[data-mandatory-list]").append(form.querySelector("template[data-mandatory-template]").content.cloneNode(true));
    });
    for (const [asset, deadline] of Object.entries(previous.mandatory || {})) {
        const clone = form.querySelector("template[data-mandatory-template]").content.cloneNode(true);
        clone.querySelector("select").value = asset;
        clone.querySelector("input").value = deadline || "";
        form.querySelector("[data-mandatory-list]").append(clone);
    }
    updateMonths();
}

document.addEventListener("DOMContentLoaded", () => {
for (const element of document.querySelectorAll(".plot")) {
    if (!window.Plotly) continue;
    const data = jsonBlock(element.parentElement, "script[type='application/json']", {});
    const type = data.kind === "histogram" ? "histogram" : data.kind === "bar" ? "bar" : "scatter";
    const primary = {x: data.x, y: data.y, type, name: data.second ? "План" : "", marker: {color: "#2b9c7d"}, line: {color: "#08765e", width: 3}};
    if (type === "histogram") {
        primary.x = data.y;
        delete primary.y;
        primary.xbins = {start: 0, end: 100, size: 10};
    }
    if (type === "scatter") primary.mode = data.kind === "line" ? "lines+markers" : "markers";
    const series = [primary];
    if (data.second && data.second.values.some(value => value !== null)) {
        series.push({x: data.x, y: data.second.values, type: "scatter", mode: "lines+markers", name: data.second.name,
                     marker: {color: "#426f9a"}, line: {dash: "dot", color: "#426f9a", width: 2}});
    }
    window.Plotly.newPlot(element, series, {
        autosize: true, height: 245, margin: {l: 44, r: 12, b: 45, t: 12},
        paper_bgcolor: "#ffffff", plot_bgcolor: "#ffffff",
        font: {family: "Segoe UI, sans-serif", size: 11, color: "#49675d"},
        xaxis: {automargin: true, fixedrange: true, type: /^\d{4}-\d{2}$/.test(data.x[0]) ? "category" : undefined},
        yaxis: {gridcolor: "#e5ede9", rangemode: "tozero", fixedrange: true},
        legend: {orientation: "h", y: 1.14}, showlegend: series.length > 1, separators: ", ",
    }, {responsive: true, displayModeBar: false});
}
});

const poll = document.querySelector("[data-poll]");
if (poll) {
    const pollState = async () => {
        try {
            const response = await fetch(poll.dataset.poll);
            if (!response.ok) return;
            const report = await response.json();
            if (!["queued", "running"].includes(report.job_state)) window.location.reload();
            else poll.value = report.progress ?? 0;
        } catch { /* The next poll retries the local connection. */ }
    };
    setInterval(pollState, 2500);
}
document.querySelector("[data-print]")?.addEventListener("click", () => window.print());
