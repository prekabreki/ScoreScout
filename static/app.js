// ── Library data injected by server ──
const LIBRARY = window.LIBRARY;

// ── State ──
let selectedPath = null;   // library file path
let uploadedFile = null;   // File object from drag/drop
let mode = 'library';      // 'library' | 'upload'

// ── Tabs ──
document.querySelectorAll('.tab').forEach(tab => {
    tab.addEventListener('click', () => {
        document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
        document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
        tab.classList.add('active');
        const panel = document.getElementById('panel-' + tab.dataset.tab);
        panel.classList.add('active');
        mode = tab.dataset.tab;
        updateButton();
    });
});

// ── Library list ──
const fileListEl = document.getElementById('fileList');
const searchBox  = document.getElementById('searchBox');

function renderList(filter) {
    const q = (filter || '').toLowerCase();
    const matches = LIBRARY.filter(f =>
        f.name.toLowerCase().includes(q) || f.folder.toLowerCase().includes(q)
    );
    if (!matches.length) {
        fileListEl.innerHTML = '<div class="empty-msg">' +
            (LIBRARY.length ? 'No matches' : 'No supported files found in library folders') +
            '</div>';
        return;
    }
    fileListEl.innerHTML = matches.map(f =>
        `<div class="file-item${f.path === selectedPath ? ' selected' : ''}" data-path="${escAttr(f.path)}">
            <span class="fi-ext">${esc(f.ext.replace('.',''))}</span>
            <span class="fi-name">${esc(f.name)}</span>
            ${f.cached ? '<span class="fi-cached">Analyzed</span>' : ''}
            <span class="fi-folder">${esc(f.folder)}</span>
            <span class="fi-size">${f.size_kb} KB</span>
        </div>`
    ).join('');

    fileListEl.querySelectorAll('.file-item').forEach(el => {
        el.addEventListener('click', async () => {
            selectedPath = el.dataset.path;
            uploadedFile = null;
            renderList(searchBox.value);
            updateButton();

            // If already analyzed, open results immediately on click
            const f = LIBRARY.find(f => f.path === el.dataset.path);
            if (f && f.cached) {
                analyzeBtn.disabled = true;
                progress.innerHTML = '<span class="spinner"></span><span class="status-text">Loading cached results...</span>';
                const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';
                try {
                    const resp = await fetch('/analyze', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({ path: selectedPath, skip_llm: skipLlm })
                    });
                    if (resp.ok) {
                        const html = await resp.text();
                        document.open();
                        document.write(html);
                        document.close();
                        return;
                    }
                } catch (e) {}
                progress.textContent = '';
                analyzeBtn.disabled = false;
            }
        });
    });
}

searchBox.addEventListener('input', () => renderList(searchBox.value));
renderList('');

// ── Refresh library ──
document.getElementById('refreshBtn').addEventListener('click', async () => {
    const btn = document.getElementById('refreshBtn');
    btn.disabled = true;
    btn.textContent = '...';
    try {
        const resp = await fetch('/library');
        if (resp.ok) {
            const fresh = await resp.json();
            LIBRARY.length = 0;
            fresh.forEach(f => LIBRARY.push(f));
            selectedPath = null;
            renderList(searchBox.value);
            updateButton();
        }
    } catch (e) {}
    btn.innerHTML = '&#x21bb; Refresh';
    btn.disabled = false;
});

// ── Upload / drag-drop ──
const dropzone  = document.getElementById('dropzone');
const fileInput = document.getElementById('fileInput');
const uploadFN  = document.getElementById('uploadFileName');

['dragenter','dragover'].forEach(e =>
    dropzone.addEventListener(e, ev => { ev.preventDefault(); dropzone.classList.add('dragover'); }));
['dragleave','drop'].forEach(e =>
    dropzone.addEventListener(e, ev => { ev.preventDefault(); dropzone.classList.remove('dragover'); }));

dropzone.addEventListener('drop', ev => {
    if (ev.dataTransfer.files.length) {
        fileInput.files = ev.dataTransfer.files;
        onUploadFile();
    }
});
fileInput.addEventListener('change', onUploadFile);

function onUploadFile() {
    const f = fileInput.files[0];
    if (f) {
        uploadedFile = f;
        selectedPath = null;
        uploadFN.textContent = f.name + ' (' + (f.size / 1024).toFixed(1) + ' KB)';
        updateButton();
    }
}

// ── Button state ──
const analyzeBtn = document.getElementById('analyzeBtn');
const reanalyzeBtn = document.getElementById('reanalyzeBtn');
function updateButton() {
    if (mode === 'library') {
        analyzeBtn.disabled = !selectedPath;
        // Re-analyze enabled only for already-cached library files
        const sel = LIBRARY.find(f => f.path === selectedPath);
        reanalyzeBtn.disabled = !(selectedPath && sel && sel.cached);
        reanalyzeBtn.style.display = 'inline-block';
    } else {
        analyzeBtn.disabled = !uploadedFile;
        reanalyzeBtn.disabled = true;
        reanalyzeBtn.style.display = 'none';
    }
}

// ── Submit ──
const progress = document.getElementById('progress');

analyzeBtn.addEventListener('click', async () => {
    analyzeBtn.disabled = true;
    progress.innerHTML = '<span class="spinner"></span><span class="status-text">Analyzing — this may take a moment...</span>';

    const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';

    try {
        let resp;
        if (mode === 'library' && selectedPath) {
            // Send path to server
            resp = await fetch('/analyze', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ path: selectedPath, skip_llm: skipLlm })
            });
        } else if (uploadedFile) {
            const data = new FormData();
            data.append('file', uploadedFile);
            data.append('skip_llm', skipLlm);
            resp = await fetch('/analyze/upload', { method: 'POST', body: data });
        } else {
            return;
        }

        if (!resp.ok) {
            const err = await resp.json();
            progress.innerHTML = '<div class="error-text">' + esc(err.error || 'Unknown error') + '</div>';
            analyzeBtn.disabled = false;
            return;
        }
        const html = await resp.text();
        document.open();
        document.write(html);
        document.close();
    } catch (e) {
        progress.innerHTML = '<div class="error-text">Request failed: ' + esc(e.message) + '</div>';
        analyzeBtn.disabled = false;
    }
});

// ── Re-analyze (force) ──
reanalyzeBtn.addEventListener('click', async () => {
    if (!selectedPath) return;
    reanalyzeBtn.disabled = true;
    analyzeBtn.disabled = true;
    progress.innerHTML = '<span class="spinner"></span><span class="status-text">Re-analyzing (cache cleared)...</span>';

    const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';
    try {
        const resp = await fetch('/analyze', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ path: selectedPath, skip_llm: skipLlm, force: '1' })
        });
        if (!resp.ok) {
            const err = await resp.json();
            progress.innerHTML = '<div class="error-text">' + esc(err.error || 'Unknown error') + '</div>';
            reanalyzeBtn.disabled = false;
            analyzeBtn.disabled = false;
            return;
        }
        const html = await resp.text();
        document.open();
        document.write(html);
        document.close();
    } catch (e) {
        progress.innerHTML = '<div class="error-text">Request failed: ' + esc(e.message) + '</div>';
        reanalyzeBtn.disabled = false;
        analyzeBtn.disabled = false;
    }
});

// ── Analyze All ──
const analyzeAllBtn = document.getElementById('analyzeAllBtn');
let batchRunning = false;

analyzeAllBtn.addEventListener('click', async () => {
    if (batchRunning) return;
    batchRunning = true;
    analyzeAllBtn.disabled = true;
    analyzeBtn.disabled = true;
    analyzeAllBtn.textContent = 'Running...';

    const skipLlm = document.getElementById('skipLlm').checked ? '1' : '';
    const pending = LIBRARY.filter(f => !f.cached);
    const total = pending.length;

    if (total === 0) {
        progress.innerHTML = '<span style="color:#22c55e;font-weight:600;">All files already analyzed!</span>';
        batchRunning = false;
        analyzeAllBtn.disabled = false;
        analyzeAllBtn.textContent = 'Analyze All';
        updateButton();
        return;
    }

    let done = 0;
    let failed = 0;

    for (const f of pending) {
        done++;
        progress.innerHTML =
            '<span class="spinner"></span>' +
            '<span class="status-text">Batch: ' + done + '/' + total + ' — ' + esc(f.name) + '</span>' +
            (failed ? '<span style="color:var(--red);margin-left:8px;">(' + failed + ' failed)</span>' : '');

        try {
            const resp = await fetch('/analyze/batch-one', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ path: f.path, skip_llm: skipLlm })
            });
            if (resp.ok) {
                f.cached = true;
            } else {
                const err = await resp.json().catch(() => ({}));
                console.warn('Failed:', f.name, err.error || resp.status);
                failed++;
            }
        } catch (e) {
            console.warn('Failed:', f.name, e.message);
            failed++;
        }
    }

    progress.innerHTML = '<span style="color:#22c55e;font-weight:600;">Batch complete: ' +
        (total - failed) + '/' + total + ' analyzed' +
        (failed ? ' (' + failed + ' failed)' : '') + '</span>';

    renderList(searchBox.value);  // refresh badges
    batchRunning = false;
    analyzeAllBtn.disabled = false;
    analyzeAllBtn.textContent = 'Analyze All';
    updateButton();
});

function esc(s) { return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function escAttr(s) { return s.replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
