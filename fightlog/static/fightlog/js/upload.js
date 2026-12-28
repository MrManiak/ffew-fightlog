/* Upload page: check files in the browser and upload them, two at a time, then follow processing. */
(() => {
    "use strict";

    const cfg = document.getElementById("upload-config").dataset;
    const maxBytes = Number(cfg.maxMb) * 1024 * 1024;
    const FILENAME_RE = /(\d{8})_(\d{6})(?:_(\d+))?\.txt$/;
    const SESSION_RE = /Session Started:\s*(\d{4})\.(\d{2})\.(\d{2})/;
    const ENGLISH_HINT = /\(combat\)[^\n]*(?:[ >](?:to|from)[ <]|misses|remote |energy |Warp |jammed|target locks)/;
    const FINAL = new Set(["parsed", "no_pvp", "failed", "rejected"]);
    // Milliseconds between two rounds of questions about the logs that aren't done yet.
    const SHORTEST_WAIT = 2000;
    const LONGEST_WAIT = 30000;
    const GIVE_UP = 15 * 60 * 1000; // without any news; the server tries a log again for about 8 minutes

    const from = document.getElementById("from");
    const to = document.getElementById("to");
    const tbody = document.querySelector("#upload-table tbody");
    const summary = document.getElementById("upload-summary");
    const hint = document.getElementById("upload-hint");
    // skipped = outside + noCombat + refused
    const counts = { seen: 0, skipped: 0, outside: 0, noCombat: 0, refused: 0, sent: 0, failed: 0, done: 0 };
    const missed = new Set(); // names of the files that are still outside the dates
    const queue = []; // files that weren't read yet: { file, dates }
    let active = 0;
    const unfinished = new Set(); // rows of the logs that aren't done yet: { tr, logId, state }
    let wait = SHORTEST_WAIT;
    let quiet = 0; // how long there has been no news
    let timer = null;
    let asking = false;
    let news = false;

    function setDays(days) {
        const today = new Date();
        to.value = today.toISOString().substring(0, 10);
        if (days === 0) {
            from.value = "";
            to.value = "";
            return;
        }
        const start = new Date(today.getTime() - (days - 1) * 86400000);
        from.value = start.toISOString().substring(0, 10);
    }
    setDays(Number(cfg.defaultDays));
    document.querySelectorAll("[data-days]").forEach((b) => b.addEventListener("click", () => setDays(Number(b.dataset.days))));

    function chosenDates() {
        return { from: from.value, to: to.value };
    }

    function updateSummary() {
        const { outside, noCombat, refused } = counts;
        const why = [];
        if (outside) {
            why.push(`${outside} ${outside === 1 ? "was" : "were"} outside the chosen dates`);
        }
        if (noCombat) {
            why.push(`${noCombat} ${noCombat === 1 ? "has no combat lines or isn't a gamelog" : "have no combat lines or aren't gamelogs"}`);
        }
        if (refused) {
            why.push(`${refused} ${refused === 1 ? "was" : "were"} refused (see the list)`);
        }
        const parts = [
            `${counts.seen} ${counts.seen === 1 ? "file" : "files"} looked at`,
            `${counts.skipped} skipped${why.length ? `: ${why.join(", ")}` : ""}`,
        ];
        if (queue.length) {
            parts.push(`${queue.length} waiting`);
        }
        parts.push(`${counts.sent} uploaded`);
        if (counts.failed) {
            parts.push(`${counts.failed} failed`);
        }
        parts.push(`${counts.done} processed`);
        summary.textContent = parts.join(" · ");
        const [are, them] = missed.size === 1 ? ["file is", "it"] : ["files are", "them"];
        hint.hidden = !missed.size;
        hint.textContent = `${missed.size} ${are} outside the chosen dates. To upload ${them}, widen the dates and pick ${them} again.`;
    }

    function sessionDate(file, text) {
        const m = FILENAME_RE.exec(file.name);
        if (m) {
            return `${m[1].substring(0, 4)}-${m[1].substring(4, 6)}-${m[1].substring(6, 8)}`;
        }
        const s = SESSION_RE.exec(text);
        return s ? `${s[1]}-${s[2]}-${s[3]}` : null;
    }

    function addRow(file) {
        document.getElementById("upload-table").hidden = false;
        const tr = document.createElement("tr");
        tr.innerHTML = "<td></td><td></td><td></td><td></td>";
        tr.cells[0].textContent = file.webkitRelativePath || file.name;
        tbody.prepend(tr);
        return tr;
    }

    function setStatus(tr, text, kind) {
        tr.cells[2].textContent = text;
        tr.cells[2].className = kind ? `text-${kind}` : "";
    }

    function skip(reason) {
        counts.skipped += 1;
        counts[reason] += 1;
    }

    function fail(tr, text) {
        counts.failed += 1;
        setStatus(tr, `Upload failed: ${text}`, "danger");
    }

    function skipOutside(file, date, dates) {
        if ((!dates.from || date >= dates.from) && (!dates.to || date <= dates.to)) {
            missed.delete(file.name); // picked again with other dates
            return false;
        }
        missed.add(file.name);
        skip("outside");
        return true;
    }

    /* Skip a file whose name or size says enough, and queue the others. */
    function consider(file, dates) {
        counts.seen += 1;
        if (!file.name.endsWith(".txt")) {
            skip("noCombat");
            return;
        }
        const date = sessionDate(file, "");
        if (date && skipOutside(file, date, dates)) {
            return;
        }
        if (file.size > maxBytes) {
            skip("refused");
            setStatus(addRow(file), `Skipped: larger than ${cfg.maxMb} MB`, "warning");
            return;
        }
        queue.push({ file, dates });
    }

    /* Skip a file for what is in it, or return its new row. */
    function check(file, dates, text) {
        const date = sessionDate(file, text);
        // Other dates wouldn't help a file without one, so it isn't counted as outside them.
        if (!/Listener:/.test(text.substring(0, 2000)) || !text.includes("(combat)") || !date) {
            skip("noCombat");
            return null;
        }
        if (skipOutside(file, date, dates)) {
            return null;
        }
        const tr = addRow(file);
        const listener = /Listener:\s*(.+)/.exec(text);
        tr.cells[1].textContent = listener ? listener[1].trim() : "";
        if (!ENGLISH_HINT.test(text)) {
            skip("refused");
            setStatus(tr, "Skipped: not an English client log", "warning");
            return null;
        }
        return tr;
    }

    async function process({ file, dates }) {
        let bytes;
        try {
            // The browser won't read a picked file again once the game has written to it: send what was read here.
            bytes = await file.arrayBuffer();
        } catch (e) {
            fail(addRow(file), "this file changed after you picked it (is the game still running?). Pick it again.");
            return;
        }
        const tr = check(file, dates, new TextDecoder().decode(bytes));
        if (tr) {
            await upload(tr, file.name, bytes);
        }
    }

    async function upload(tr, name, bytes) {
        const body = new FormData();
        body.append("file", new Blob([bytes]), name);
        setStatus(tr, "Uploading…");
        updateSummary();
        let response;
        try {
            response = await fetch(cfg.uploadUrl, {
                method: "POST",
                body,
                credentials: "same-origin",
                headers: { "X-CSRFToken": cfg.csrf },
            });
        } catch (e) {
            fail(tr, "the server couldn't be reached. Pick the file again.");
            return;
        }
        let data = null;
        try {
            data = await response.json();
        } catch (e) {
            /* an error page, or the login page */
        }
        if (!data?.status) {
            // Not from the plugin.
            const tooLarge = response.status === 413;
            const advice = tooLarge ? "The web server doesn't take files this large." : "Reload the page and pick the file again.";
            fail(tr, `HTTP ${response.status}. ${advice}`);
            return;
        }
        counts.sent += 1;
        if (data.status === "rejected") {
            setStatus(tr, `Rejected: ${data.message}`, "danger");
            return;
        }
        setStatus(tr, data.message, data.status === "accepted" ? "" : "secondary");
        if (data.log_id) {
            follow(tr, data.log_id);
        }
    }

    function pump() {
        while (active < 2 && queue.length) {
            active += 1;
            process(queue.pop()).finally(() => {
                active -= 1;
                pump();
                updateSummary();
            });
        }
    }

    function takeFiles(files, dates = chosenDates()) {
        Array.from(files).forEach((file) => consider(file, dates));
        // The newest is read first: the game may still write to it, and then it can't be read any more.
        queue.sort((a, b) => a.file.lastModified - b.file.lastModified);
        pump();
        updateSummary();
    }

    /* Take dropped files, and those in dropped folders. */
    async function walk(entries, dates) {
        const files = entries.filter((entry) => entry.isFile).map(
            (entry) =>
                new Promise((resolve) => {
                    entry.file(resolve, () => {
                        counts.seen += 1;
                        fail(addRow(entry), "this file couldn't be read. Pick it again.");
                        resolve(null);
                    });
                }),
        );
        takeFiles((await Promise.all(files)).filter(Boolean), dates);
        for (const folder of entries.filter((entry) => entry.isDirectory)) {
            const reader = folder.createReader();
            let batch;
            do {
                batch = await new Promise((resolve) => {
                    reader.readEntries(resolve, () => {
                        setStatus(addRow(folder), "This folder couldn't be read to the end. Pick it again.", "danger");
                        resolve([]);
                    });
                });
                await walk(batch, dates);
            } while (batch.length);
        }
    }

    function plan(delay) {
        window.clearTimeout(timer);
        wait = delay;
        timer = window.setTimeout(askAll, delay);
    }

    function follow(tr, logId) {
        unfinished.add({ tr, logId, state: "" });
        news = true;
        quiet = 0;
        // A question that is due within the shortest wait stays: log after log would put it off forever.
        if (!asking && (unfinished.size === 1 || wait > SHORTEST_WAIT)) {
            plan(SHORTEST_WAIT);
        }
    }

    /* Ask about every log that isn't done, as many per request as the server takes. */
    async function askAll() {
        asking = true;
        news = false;
        const items = Array.from(unfinished);
        const size = Number(cfg.statusMax);
        for (let i = 0; i < items.length; i += size) {
            try {
                await ask(items.slice(i, i + size));
            } catch (e) {
                /* the next round asks again */
            }
        }
        asking = false;
        quiet = news ? 0 : quiet + wait;
        if (quiet >= GIVE_UP) {
            giveUp();
        }
        if (unfinished.size) {
            plan(news ? SHORTEST_WAIT : Math.min(wait * 1.5, LONGEST_WAIT));
        }
    }

    async function ask(items) {
        const ids = items.map((item) => item.logId).join(",");
        const response = await fetch(`${cfg.statusUrl}?ids=${ids}`, {
            credentials: "same-origin",
            headers: { Accept: "application/json" },
            signal: AbortSignal.timeout(LONGEST_WAIT),
        });
        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }
        const logs = new Map((await response.json()).logs.map((log) => [log.id, log]));
        items.forEach((item) => {
            const log = logs.get(item.logId);
            const state = JSON.stringify(log);
            if (state === item.state) {
                return;
            }
            item.state = state;
            news = true;
            if (!log) {
                setStatus(item.tr, "This log was deleted", "secondary");
                item.tr.cells[3].textContent = "";
                unfinished.delete(item);
            } else if (show(item.tr, log)) {
                counts.done += 1;
                unfinished.delete(item);
            }
        });
        updateSummary();
    }

    /* Write a log's result into its row, once there is one. Returns whether that was the last of it. */
    function show(tr, log) {
        if (!FINAL.has(log.status)) {
            return false;
        }
        const kind = log.status === "parsed" ? "success" : log.status === "no_pvp" ? "secondary" : "danger";
        setStatus(tr, log.status_label + (log.message ? `: ${log.message}` : ""), kind);
        tr.cells[3].innerHTML = "";
        log.fights.forEach((f) => {
            // A deleted fight's page exists only for curators: others get no link.
            const el = document.createElement(f.url ? "a" : "span");
            if (f.url) {
                el.href = f.url;
            }
            const name = f.title || "A fight";
            el.textContent = f.deleted ? `${name} (deleted)` : name + (f.built ? "" : " (building…)");
            el.className = f.deleted ? "d-block text-body-secondary" : "d-block";
            tr.cells[3].appendChild(el);
        });
        return log.status !== "parsed" || log.fights.every((f) => f.built || f.deleted);
    }

    function giveUp() {
        unfinished.forEach(({ tr }) => {
            const link = document.createElement("a");
            link.href = cfg.myLogsUrl;
            link.textContent = "My logs";
            setStatus(tr, "Still processing, see ");
            tr.cells[2].append(link);
        });
        unfinished.clear();
    }

    const zone = document.getElementById("dropzone");
    ["dragenter", "dragover"].forEach((name) =>
        zone.addEventListener(name, (e) => {
            e.preventDefault();
            zone.classList.add("active");
        }),
    );
    ["dragleave", "drop"].forEach((name) => zone.addEventListener(name, () => zone.classList.remove("active")));
    zone.addEventListener("drop", (e) => {
        e.preventDefault();
        // Only this event may ask for the entries.
        const entries = Array.from(e.dataTransfer.items || [])
            .map((item) => item.webkitGetAsEntry && item.webkitGetAsEntry())
            .filter(Boolean);
        if (entries.length) {
            walk(entries, chosenDates());
        } else {
            takeFiles(e.dataTransfer.files);
        }
    });
    ["file-input", "folder-input"].forEach((id) =>
        document.getElementById(id).addEventListener("change", (e) => {
            const files = Array.from(e.target.files);
            e.target.value = ""; // or picking the same file again would do nothing
            takeFiles(files);
        }),
    );
    window.fightlogUpload = { consider: (file) => takeFiles([file]), takeFiles, counts };
})();
