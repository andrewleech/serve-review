(function () {
    'use strict';

    // --- State ---
    let mode = 'unknown';                // 'daemon' | 'standalone' | 'unknown'
    let reviews = new Map();             // id -> { summary, fullData }
    let standaloneReview = null;
    let activeReviewId = null;           // null when no review is active
    let eventSource = null;
    let queueEventVersion = 0;
    let queueSyncRunning = false;
    let queueSyncAgain = false;
    let commentsByReview = new Map();    // reviewId -> Map(key -> comment)
    let overallByReview = new Map();     // reviewId -> string

    let reviewData = null;               // active review's full data (read by render fns)
    let comments = new Map();            // active review's comments (read by render fns)
    let activeCommentForm = null;        // {file, line, row} of currently open form
    let selectedCommitSha = null;        // when set, diff is filtered to this commit's files
    let commitDiffFiles = null;          // per-commit diff files (fetched on demand)
    let diagramId = 0;
    let ticks = {};
    const draftStates = new Map();
    const removingWorkspaces = new Set();
    const draftInstanceId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        byte => byte.toString(16).padStart(2, '0')).join('');
    let retiredMarkerSequence = 0;
    let draftVersionSequence = 0;
    let updateAvailable = false;
    let updateDismissed = false;
    let submittedNotice = null;


    if (window.mermaid) {
        window.mermaid.initialize({
            startOnLoad: false,
            securityLevel: 'strict',
            suppressErrorRendering: true,
            htmlLabels: false,
            flowchart: { htmlLabels: false },
            theme: 'dark',
            secure: [
                'secure', 'securityLevel', 'startOnLoad', 'suppressErrorRendering',
                'theme', 'themeCSS', 'themeVariables', 'fontFamily', 'altFontFamily',
                'dompurifyConfig', 'htmlLabels', 'flowchart', 'sequence', 'gantt',
                'class', 'state', 'er', 'journey', 'timeline', 'gitGraph',
                'quadrantChart', 'mindmap', 'maxTextSize', 'maxEdges'
            ],
        });
    }

    // --- Helpers ---
    function getOpenReview(id) {
        return mode === 'standalone' ? standaloneReview : reviews.get(id);
    }

    function draftStorageKey(data) {
        if (data.workspace_id) return 'serve-review-workspace-draft:' + data.workspace_id;
        const base = 'serve-review-draft:' + data.push_info.local_sha + ':' +
            data.files.map(file => file.new_path).join('|');
        if (data.pr_description === null || data.pr_description === undefined) return base;
        let descriptionHash = 0;
        for (const char of data.pr_description) {
            descriptionHash = ((descriptionHash * 31) + char.charCodeAt(0)) | 0;
        }
        return base + ':' + descriptionHash;
    }

    function recoveryDrafts(data) {
        const baseKey = draftStorageKey(data);
        const records = [];
        const retired = [];
        for (let index = 0; index < localStorage.length; index++) {
            const key = localStorage.key(index);
            if (!key || (key !== baseKey && !key.startsWith(baseKey + ':'))) continue;
            const raw = localStorage.getItem(key);
            let cached;
            try {
                cached = JSON.parse(raw || 'null');
            } catch (err) {
                continue;
            }
            if (cached && cached.kind === 'retired') {
                retired.push(...(Array.isArray(cached.entries) ? cached.entries : [cached]));
                continue;
            }
            if (!cached || cached.version !== 1 || !cached.review || !cached.baseDraft || !cached.draft ||
                    (!cached.pending && equalDraftValue(cached.draft, cached.baseDraft)) ||
                    (!cached.pending && cached.review.snapshot_id === data.snapshot_id &&
                        equalDraftValue(cached.draft, data.draft))) continue;
            records.push({ key, raw, draft: cached });
        }
        const candidates = records.filter(record => !retired.some(marker =>
            marker.key === record.key && (marker.generation
                ? marker.generation === record.draft.generation : marker.raw === record.raw)));
        if (!candidates.length) return null;
        const choices = candidates.map(({ draft: cached }, index) => {
            const date = cached.savedAt ? new Date(cached.savedAt).toLocaleString() : 'unknown time';
            const summary = (cached.draft.overall || '').replace(/\s+/g, ' ').slice(0, 80);
            return (index + 1) + ': ' + date + ', ' + (cached.draft.comments || []).length +
                ' comments' + (summary ? ', ' + summary : '');
        });
        const selection = window.prompt(
            'Unsaved drafts exist on this device. Enter a number to recover one, or cancel to leave them unchanged.\n\n' +
            choices.join('\n'));
        if (selection === null || !/^\d+$/.test(selection.trim())) return null;
        return candidates[Number(selection.trim()) - 1] || null;
    }

    function loadDraft(data) {
        let draft = data.draft;
        if (!draft) {
            try {
                draft = JSON.parse(localStorage.getItem(draftStorageKey(data)) || '{}');
            } catch (e) {
                draft = {};
            }
        }
        return {
            comments: new Map((draft.comments || []).map((c, index) =>
                [c.outdated ? 'outdated:' + index : c.section === 'pr_description'
                    ? 'pr_description' : commentKey(c.file, c.line), Object.assign({}, c)])),
            overall: draft.overall || '',
            descriptionComment: draft.descriptionComment || '',
            hasDescriptionComment: Object.prototype.hasOwnProperty.call(draft, 'descriptionComment'),
            ticks: Object.assign({}, draft.ticks),
        };
    }
    function equalDraftValue(a, b) {
        if (a === b) return true;
        if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
        if (Array.isArray(a) !== Array.isArray(b)) return false;
        const keys = Object.keys(a).sort();
        const otherKeys = Object.keys(b).sort();
        return keys.length === otherKeys.length &&
            keys.every((key, index) => key === otherKeys[index] && equalDraftValue(a[key], b[key]));
    }

    function snapshotReview(data) {
        const snapshot = Object.assign({}, data);
        delete snapshot.draft;
        return snapshot;
    }

    function persistDraft(state, id, baseDraft = state.serverDraft) {
        if (state.removed) return false;
        try {
            if (!state.unsynced && !state.pendingSaves && equalDraftValue(state.localDraft, baseDraft)) {
                localStorage.removeItem(state.storageKey);
            } else {
                localStorage.setItem(state.storageKey, JSON.stringify({
                    version: 1, review: state.baseReview, savedAt: Date.now(),
                    generation: draftInstanceId + ':' + (++draftVersionSequence),
                    lineage: state.recovered || [],
                    baseDraft, baseDraftVersion: state.serverDraftVersion, draft: state.localDraft,
                    pending: Boolean(state.unsynced || state.pendingSaves),
                }));
            }
            return true;
        } catch (err) {
            if (id === activeReviewId) {
                showNotice('save', 'Could not store the draft on this device. Keep this page open until it is saved.', true);
            }
            return false;
        }
    }

    function retireRecoveredDraft(state, id) {
        if (!state.recovered || state.removed) return;
        try {
            localStorage.setItem(state.storageKey + ':retired:' + (++retiredMarkerSequence), JSON.stringify({
                kind: 'retired', entries: state.recovered,
            }));
            state.recovered = null;
        } catch (err) {
            if (id === activeReviewId) {
                showNotice('save', 'The draft was saved, but its recovery record could not be retired on this device.', true);
            }
        }
    }

    function draftState(id, data) {
        if (!draftStates.has(id)) {
            const state = {
                serverDraft: data.draft,
                serverDraftVersion: data.draft_version,
                localDraft: data.draft,
                baseReview: snapshotReview(data),
                storageKey: draftStorageKey(data) + (data.snapshot_id ? ':' + draftInstanceId : ''),
                pendingSaves: 0,
                pendingDraft: null,
                unsynced: false,
                conflict: false,
                queue: Promise.resolve(),
            };
            if (data.snapshot_id) {
                try {
                    const recovered = recoveryDrafts(data);
                    const cached = recovered && recovered.draft;
                    if (cached) {
                        const identity = cached.generation
                            ? { key: recovered.key, generation: cached.generation }
                            : { key: recovered.key, raw: recovered.raw };
                        state.recovered = [...(Array.isArray(cached.lineage) ? cached.lineage : []), identity];
                        state.serverDraft = cached.baseDraft;
                        state.serverDraftVersion = cached.baseDraftVersion;
                        state.localDraft = cached.draft;
                        state.unsynced = Boolean(cached.pending);
                        state.baseReview = cached.review;
                        state.conflict = cached.review.snapshot_id !== data.snapshot_id ||
                            cached.baseDraftVersion !== data.draft_version ||
                            !equalDraftValue(cached.baseDraft, data.draft);
                        data.draft = cached.draft;
                        persistDraft(state, id);
                    }
                } catch (err) {
                    showNotice('save', 'Could not recover the draft stored on this device.', true);
                }
            }
            draftStates.set(id, state);
        }
        return draftStates.get(id);
    }

    function draftConflict(id, state) {
        state.conflict = true;
        const review = getOpenReview(id);
        if (review) {
            review.updated = true;
            review.deferredDraft = false;
        }
        if (id === activeReviewId) {
            updateAvailable = true;
            updateDismissed = false;
            document.querySelector('[data-kind="draft-sync"]')?.remove();
            document.querySelectorAll('#app input, #app textarea, #app button').forEach(control => {
                if (!control.classList.contains('refresh-button') &&
                        !control.classList.contains('remove-workspace')) control.disabled = true;
            });
            showNotice('update', 'The review or draft changed in another browser. Reconcile your edits.', true);
        }
        const error = new Error('The review or draft changed in another browser. Reconcile your edits.');
        error.snapshotConflict = true;
        return error;
    }


    function saveDraft() {
        if (!reviewData) return;
        const overall = document.getElementById('overall-comment');
        const storedOverall = overall ? overall.value :
            (overallByReview.has(activeReviewId)
                ? overallByReview.get(activeReviewId)
                : loadDraft(reviewData).overall);
        const descriptionInput = document.querySelector('#pr-description-comment');
        const descriptionComment = descriptionInput
            ? descriptionInput.value
            : (comments.get('pr_description') || {}).body || loadDraft(reviewData).descriptionComment;
        if (overall && activeReviewId !== null) {
            overallByReview.set(activeReviewId, overall.value);
        }
        const draft = {
            comments: Array.from(comments.values(), comment => Object.assign({}, comment)),
            overall: storedOverall,
            descriptionComment,
            ticks: Object.assign({}, ticks),
        };
        const id = activeReviewId;
        const state = draftState(id, reviewData);
        if (state.removed) return;
        const snapshot = reviewData.snapshot_id;
        reviewData.draft = draft;
        const url = workspaceUrl('draft');
        const needsSave = Boolean(snapshot && !state.conflict && (state.pendingSaves
            ? !equalDraftValue(draft, state.pendingDraft)
            : state.unsynced || !equalDraftValue(draft, state.serverDraft)));
        if (snapshot) {
            state.localDraft = draft;
            if (needsSave) {
                state.pendingSaves++;
                state.pendingDraft = draft;
                state.unsynced = true;
            }
            persistDraft(state, id);
        } else {
            try { localStorage.setItem(state.storageKey, JSON.stringify(draft)); } catch (e) {}
        }
        if (!needsSave) return;
        let saved = false;
        state.queue = state.queue.catch(() => {}).then(async () => {
            if (state.removed) return;
            if (state.conflict) throw draftConflict(id, state);
            const response = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(Object.assign({}, draft, {
                    snapshot_id: snapshot, expected_draft: state.serverDraft,
                    expected_draft_version: state.serverDraftVersion,
                })),
            });
            if (state.removed) return;
            if (response.status === 409) throw draftConflict(id, state);
            if (!response.ok) throw new Error('Could not save review draft');
            const savedResponse = await response.json();
            if (state.removed) return;
            if (!Number.isSafeInteger(savedResponse.draft_version)) {
                throw new Error('The server did not return a draft version.');
            }
            state.serverDraftVersion = savedResponse.draft_version;
            state.serverDraft = draft;
            saved = true;
        }).finally(() => {
            state.pendingSaves--;
            if (!state.pendingSaves) state.pendingDraft = null;
            if (saved && !state.pendingSaves && equalDraftValue(state.localDraft, state.serverDraft)) {
                state.unsynced = false;
                retireRecoveredDraft(state, id);
            }
            persistDraft(state, id);
        });
        state.queue.catch(err => {
            if (!err.snapshotConflict && id === activeReviewId) showNotice('save', err.message, true);
        });
    }

    function markReviewUpdated(id) {
        const review = getOpenReview(id);
        if (!review || !review.fullData) return;
        draftConflict(id, draftState(id, review.fullData));
    }

    function mergeDrafts(base, remote, local) {
        function choose(label, original, current, edited) {
            if (equalDraftValue(edited, original)) return current;
            if (equalDraftValue(current, original) || equalDraftValue(current, edited)) return edited;
            const choice = window.prompt(
                'Both copies changed ' + label + '. Type local or remote to choose a value, or cancel to keep the draft unsaved.\n\n' +
                'Local: ' + JSON.stringify(edited) + '\n\nRemote: ' + JSON.stringify(current));
            if (choice && choice.trim().toLowerCase() === 'local') return edited;
            if (choice && choice.trim().toLowerCase() === 'remote') return current;
            throw new Error('Draft reconciliation cancelled. Your local draft remains on this device.');
        }
        function commentGroups(draft) {
            const groups = new Map();
            for (const comment of draft.comments || []) {
                if (!comment.outdated && comment.section === 'pr_description') continue;
                const key = comment.outdated ? 'outdated comments' :
                    JSON.stringify([comment.section || '', comment.file || '', comment.line ?? null]);
                if (!groups.has(key)) groups.set(key, []);
                groups.get(key).push(comment);
            }
            return groups;
        }
        function description(draft) {
            return {
                saved: (draft.comments || []).filter(comment =>
                    !comment.outdated && comment.section === 'pr_description'),
                editor: draft.descriptionComment || '',
            };
        }
        function conflicts(original, current, edited) {
            return !equalDraftValue(original, current) && !equalDraftValue(original, edited) &&
                !equalDraftValue(current, edited);
        }
        const originalDescription = description(base);
        const currentDescription = description(remote);
        const editedDescription = description(local);
        let mergedDescription;
        if (conflicts(originalDescription.saved, currentDescription.saved, editedDescription.saved) &&
                conflicts(originalDescription.editor, currentDescription.editor, editedDescription.editor)) {
            mergedDescription = choose('the saved description comment and editor text',
                originalDescription, currentDescription, editedDescription);
        } else {
            mergedDescription = {
                saved: choose('the saved description comment', originalDescription.saved,
                    currentDescription.saved, editedDescription.saved),
                editor: choose('the description editor text', originalDescription.editor,
                    currentDescription.editor, editedDescription.editor),
            };
        }
        const originals = commentGroups(base);
        const current = commentGroups(remote);
        const edited = commentGroups(local);
        const result = {
            comments: [],
            overall: choose('the overall comment', base.overall || '', remote.overall || '', local.overall || ''),
            descriptionComment: mergedDescription.editor,
            ticks: {},
        };
        for (const key of new Set([...originals.keys(), ...current.keys(), ...edited.keys()])) {
            result.comments.push(...choose('comments at ' + key,
                originals.get(key) || [], current.get(key) || [], edited.get(key) || []));
        }
        result.comments.push(...mergedDescription.saved);
        for (const key of new Set([
            ...Object.keys(base.ticks || {}), ...Object.keys(remote.ticks || {}), ...Object.keys(local.ticks || {}),
        ])) {
            result.ticks[key] = choose('reviewed hunk ' + key,
                Boolean((base.ticks || {})[key]), Boolean((remote.ticks || {})[key]),
                Boolean((local.ticks || {})[key]));
        }
        return result;
    }

    function commentList() {
        return Array.from(comments.values(), c => Object.assign({}, c));
    }


    function workspaceUrl(action) {
        return mode === 'daemon'
            ? '/api/queue/' + activeReviewId + '/' + action
            : '/api/' + action;
    }
    function decisionNoticeKey(data, decision) {
        return 'serve-review-notice:' + draftStorageKey(data) + ':' + data.snapshot_id + ':' + decision;
    }

    function restoreSubmittedNotice() {
        const decision = reviewData.decision && reviewData.decision.decision;
        document.querySelector('[data-kind="submitted"]')?.remove();
        submittedNotice = null;
        if (reviewData.decision_revision && reviewData.decision_revision !== reviewData.snapshot_id) return;
        if (decision !== 'approve' && decision !== 'deny') return;
        try {
            if (localStorage.getItem(decisionNoticeKey(reviewData, decision))) return;
        } catch (e) {}
        submittedNotice = decision === 'approve'
            ? 'Approved. The terminal can continue.'
            : 'Changes requested. The terminal can continue.';
        showNotice('submitted', submittedNotice, true);
    }


    function showNotice(kind, message, dismissible) {
        let notices = document.getElementById('workspace-notices');
        if (!notices) {
            notices = document.createElement('div');
            notices.id = 'workspace-notices';
            notices.setAttribute('aria-live', 'polite');
            document.body.appendChild(notices);
        }
        let notice = notices.querySelector('[data-kind="' + kind + '"]');
        if (!notice) {
            notice = document.createElement('div');
            notice.className = 'workspace-notice';
            notice.dataset.kind = kind;
            notices.appendChild(notice);
        }
        notice.textContent = message;
        if (kind === 'update') {
            const refresh = document.createElement('button');
            const conflict = draftStates.get(activeReviewId)?.conflict;
            refresh.textContent = conflict ? 'Reconcile' : 'Refresh';
            refresh.addEventListener('click', conflict ? reconcileReview : refreshReview);
            notice.appendChild(refresh);
        }
        if (dismissible) {
            const dismiss = document.createElement('button');
            dismiss.textContent = 'Dismiss';
            dismiss.addEventListener('click', () => {
                if (kind === 'update') updateDismissed = true;
                if (kind === 'submitted') {
                    const decision = submittedNotice && submittedNotice.startsWith('Approved')
                        ? 'approve' : 'deny';
                    try {
                        localStorage.setItem(decisionNoticeKey(reviewData, decision), 'dismissed');
                    } catch (e) {}
                    submittedNotice = null;
                }
                notice.remove();
            });
            notice.appendChild(dismiss);
        }
    }

    async function checkUpdates() {
        if (!reviewData || !reviewData.snapshot_id) return;
        const id = activeReviewId;
        const targetReview = reviewData;
        const review = mode === 'daemon' ? reviews.get(id) : null;
        if (draftStates.get(id)?.removed) return;
        try {
            const response = await fetch(workspaceUrl('status'));
            if (response.status === 404) {
                if (mode === 'daemon' && review?.summary.workspace && reviews.get(id) === review) {
                    removeReview(id, removingWorkspaces.has(id));
                } else if (mode === 'standalone' && id === activeReviewId && reviewData === targetReview) {
                    removeStandaloneReview();
                }
                return;
            }
            if (!response.ok) return;
            const status = await response.json();
            if (id !== activeReviewId) return;
            const openReview = getOpenReview(id);
            if (openReview && reviewData === targetReview) {
                scheduleDraftSync(id, openReview, status.snapshot_id, status.draft_version);
            }
            if (draftState(id, reviewData).conflict) return;
            if (!status.changed) {
                updateAvailable = false;
                updateDismissed = false;
                document.querySelector('[data-kind="update"]')?.remove();
            } else {
                if (!updateAvailable) updateDismissed = false;
                updateAvailable = true;
                if (!updateDismissed) showNotice('update', 'Review content has changed.', true);
            }
        } catch (e) {}
    }

    async function refreshReview() {
        await updateReview(true);
    }

    async function reconcileReview() {
        await updateReview(false);
    }

    async function updateReview(refreshSource) {
        const id = activeReviewId;
        const oldReview = reviewData;
        if (!oldReview) return;
        const state = draftState(id, oldReview);
        if (state.refreshing || state.submitting || state.removed) return;
        state.refreshing = true;
        if (activeCommentForm) activeCommentForm.row.querySelector('.btn-save').click();
        saveDraft();
        const localDraft = oldReview.draft;
        const controls = Array.from(document.querySelectorAll(
            '#app button, #app input, #app textarea, #tab-bar button, #tab-bar select, #workspace-notices button'),
            control => [control, control.disabled]);
        controls.forEach(([control]) => { control.disabled = true; });
        try {
            try {
                await state.queue;
            } catch (err) {
                if (!err.snapshotConflict) throw err;
            }
            if (id !== activeReviewId) return;
            let data;
            let rebuilt = false;
            if (refreshSource) {
                const statusResponse = await fetch(workspaceUrl('status'));
                if (!statusResponse.ok) throw new Error('Could not check review source.');
                const status = await statusResponse.json();
                if (id !== activeReviewId) return;
                if (!status.available && !state.conflict) {
                    throw new Error('Review source is unavailable.');
                }
                if (status.available && status.changed) {
                    const response = await fetch(workspaceUrl('refresh'), { method: 'POST' });
                    if (!response.ok) throw new Error('Could not refresh review.');
                    data = await response.json();
                    rebuilt = true;
                }
            }
            if (!rebuilt) {
                const url = mode === 'daemon' ? '/api/queue/' + id : '/api/review';
                const response = await fetch(url);
                if (!response.ok) throw new Error('Could not load the current review.');
                data = await response.json();
                if (data.snapshot_id !== oldReview.snapshot_id ||
                        data.draft_version !== state.serverDraftVersion ||
                        !equalDraftValue(data.draft, state.serverDraft)) {
                    state.conflict = true;
                }
            }
            if (id !== activeReviewId) return;
            if (state.conflict) {
                async function reconcile(draft) {
                    const response = await fetch(workspaceUrl('reconcile'), {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            snapshot_id: data.snapshot_id, review: state.baseReview, draft,
                        }),
                    });
                    if (!response.ok) throw new Error('Could not reconcile review draft. Your draft is still on this device.');
                    return response.json();
                }
                const base = await reconcile(state.serverDraft);
                data = await reconcile(localDraft);
                if (id !== activeReviewId) return;
                const merged = equalDraftValue(base.reconciled_draft, data.reconciled_draft)
                    ? data.draft : mergeDrafts(base.reconciled_draft, data.draft, data.reconciled_draft);
                if (state.unsynced || !equalDraftValue(merged, data.draft)) {
                    const saved = await fetch(workspaceUrl('draft'), {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(Object.assign({
                            snapshot_id: data.snapshot_id, expected_draft: data.draft,
                            expected_draft_version: data.draft_version,
                        }, merged)),
                    });
                    if (!saved.ok) throw new Error('Could not save the reconciled draft. Your draft is still on this device.');
                    const savedResponse = await saved.json();
                    if (!Number.isSafeInteger(savedResponse.draft_version)) {
                        throw new Error('The server did not return a draft version. Your draft is still on this device.');
                    }
                    data.draft_version = savedResponse.draft_version;
                }
                retireRecoveredDraft(state, id);
                data.draft = merged;
                state.serverDraft = merged;
                delete data.reconciled_draft;
            } else {
                state.serverDraft = data.draft;
            }
            state.serverDraftVersion = data.draft_version;
            state.localDraft = data.draft;
            state.baseReview = snapshotReview(data);
            state.unsynced = false;
            persistDraft(state, id);
            state.conflict = false;
            state.queue = Promise.resolve();
            if (id !== activeReviewId) return;
            reviewData = data;
            if (mode === 'daemon' && reviews.has(id)) {
                reviews.get(id).fullData = data;
                reviews.get(id).updated = false;
                reviews.get(id).deferredDraft = false;
            } else if (mode === 'standalone' && standaloneReview) {
                standaloneReview.fullData = data;
                standaloneReview.updated = false;
                standaloneReview.deferredDraft = false;
            }
            const draft = loadDraft(data);
            comments = draft.comments;
            ticks = draft.ticks;
            commentsByReview.set(id, comments);
            overallByReview.set(id, draft.overall);
            selectedCommitSha = null;
            commitDiffFiles = null;
            activeCommentForm = null;
            updateAvailable = false;
            updateDismissed = false;
            document.querySelector('[data-kind="update"]')?.remove();
            document.querySelector('[data-kind="draft-sync"]')?.remove();
            render();
            restoreSubmittedNotice();
            checkUpdates();
        } catch (err) {
            showNotice('save', err.message, true);
        } finally {
            state.refreshing = false;
            controls.forEach(([control, disabled]) => { control.disabled = disabled; });
            if (reviewData === oldReview && state.conflict) draftConflict(id, state);
            const review = getOpenReview(id);
            if (review?.syncAfterOperation) {
                review.syncAfterOperation = false;
                syncReviewData(id, review);
            }
        }
    }

    function esc(str) {
        const d = document.createElement('div');
        d.textContent = str;
        return d.innerHTML;
    }

    function shortSha(sha) {
        return sha.slice(0, 7);
    }

    function branchFromRef(ref) {
        return ref.replace(/^refs\/heads\//, '');
    }

    function fileStats(file) {
        let add = 0, del = 0;
        for (const h of file.hunks) {
            for (const l of h.lines) {
                if (l.line_type === '+') add++;
                else if (l.line_type === '-') del++;
            }
        }
        return { add, del };
    }

    function fileHasFlags(file) {
        return file.hunks.some(h => h.lines.some(l => l.flags && l.flags.length > 0));
    }

    function commentKey(file, line) {
        return file + ':' + line;
    }

    function parseHunkHeader(header) {
        const m = header.match(/@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/);
        if (!m) return null;
        return {
            targetStart: parseInt(m[3]),
            targetLength: m[4] !== undefined ? parseInt(m[4]) : 1,
        };
    }

    function contextUrl(filePath, start, count) {
        const base = mode === 'daemon'
            ? '/api/queue/' + activeReviewId + '/context'
            : '/api/context';
        return base + '?file=' + encodeURIComponent(filePath) +
            '&start=' + start + '&count=' + count;
    }

    function fileContextUrl(filePath, start, count) {
        if (commitDiffFiles !== null && selectedCommitSha) {
            const base = mode === 'daemon'
                ? '/api/queue/' + activeReviewId + '/context'
                : '/api/context';
            return base + '?file=' + encodeURIComponent(filePath) +
                '&start=' + start + '&count=' + count +
                '&sha=' + encodeURIComponent(selectedCommitSha);
        }
        return contextUrl(filePath, start, count);
    }

    function commitDiffUrl(sha) {
        const base = mode === 'daemon'
            ? '/api/queue/' + activeReviewId + '/commit'
            : '/api/commit';
        return base + '?sha=' + encodeURIComponent(sha);
    }

    function totalComments() {
        return comments.size;
    }

    // --- Rendering ---

    function render() {
        const app = document.getElementById('app');
        app.innerHTML = '';

        app.appendChild(renderHeader());

        const banner = renderAttentionBanner();
        if (banner) app.appendChild(banner);

        // Layout: sidebar (desktop) + main
        const layout = document.createElement('div');
        layout.id = 'review-layout';

        const sidebar = renderSidebar();
        layout.appendChild(sidebar);

        const main = document.createElement('div');
        main.id = 'main-content';

        // Mobile file nav (hidden on desktop via CSS)
        const mobileNav = renderMobileFileNav();
        main.appendChild(mobileNav);

        const descriptionSection = renderPrDescription();
        if (descriptionSection) main.appendChild(descriptionSection);

        // File diffs (use per-commit diff when viewing a single commit)
        const filesToShow = commitDiffFiles !== null ? commitDiffFiles : reviewData.files;
        for (const file of filesToShow) {
            main.appendChild(renderFile(file));
        }

        // Overall comment
        main.appendChild(renderOverallComment());

        layout.appendChild(main);
        app.appendChild(layout);
        if (descriptionSection) renderDescriptionDiagrams(descriptionSection);
        updateSavedComments();
        app.appendChild(renderActionBar());

        if (mode === 'daemon') {
            renderTabBar();
        }

        // Measure sticky elements and set CSS variable for sticky file
        // headers. Only count what stays in the viewport when scrolled: the
        // tab bar (sticky, top: 0) and the review header (sticky, top:
        // var(--tab-bar-h)). The attention banner is intentionally NOT
        // sticky, so leaving room for it would leave a gap once scrolled
        // past.
        requestAnimationFrame(function () {
            var tabBar = document.getElementById('tab-bar');
            var tabBarH = tabBar ? tabBar.offsetHeight : 0;
            document.documentElement.style.setProperty('--tab-bar-h', tabBarH + 'px');
            var hdr = document.getElementById('review-header');
            if (hdr) {
                var h = hdr.offsetHeight + tabBarH;
                document.documentElement.style.setProperty('--header-h', h + 'px');
            }
        });
    }

    function renderHeader() {
        const header = document.createElement('header');
        header.id = 'review-header';

        const pi = reviewData.push_info;
        const branch = branchFromRef(pi.local_ref);

        const row = document.createElement('div');
        row.className = 'header-row';

        const name = document.createElement('span');
        name.className = 'branch-name';
        name.textContent = branch;
        row.appendChild(name);

        if (pi.is_force_push) {
            const badge = document.createElement('span');
            badge.className = 'badge badge-force';
            badge.textContent = 'force push';
            row.appendChild(badge);
        }

        if (pi.remote_sha === '0'.repeat(40)) {
            const badge = document.createElement('span');
            badge.className = 'badge badge-new-branch';
            badge.textContent = 'new branch';
            row.appendChild(badge);
        }

        header.appendChild(row);

        const stats = document.createElement('div');
        stats.className = 'header-stats';
        stats.innerHTML =
            '<span class="header-stat">' + reviewData.commits.length + ' commit' +
            (reviewData.commits.length !== 1 ? 's' : '') + '</span>' +
            '<span class="header-stat">' + reviewData.files.length + ' file' +
            (reviewData.files.length !== 1 ? 's' : '') + '</span>';
        if (pi.remote_name) {
            stats.innerHTML += '<span class="header-stat">&rarr; ' + esc(pi.remote_name) + '</span>';
        }
        header.appendChild(stats);

        return header;
    }

    function renderAttentionBanner() {
        if (!reviewData.has_attention_flags) return null;

        const banner = document.createElement('div');
        banner.id = 'attention-banner';

        const text = document.createElement('span');
        text.textContent = '\u26A0 Items flagged for attention';
        banner.appendChild(text);

        const btn = document.createElement('button');
        btn.textContent = 'Jump to first';
        btn.addEventListener('click', jumpToFirstFlag);
        banner.appendChild(btn);

        return banner;
    }

    function renderSidebar() {
        const sidebar = document.createElement('aside');
        sidebar.id = 'sidebar';

        // Commits section
        sidebar.appendChild(renderCommitsSection());

        // Files section
        const filesSection = document.createElement('div');
        filesSection.className = 'section open';

        const filesForNav = commitDiffFiles !== null ? commitDiffFiles : reviewData.files;
        const filesToggle = document.createElement('button');
        filesToggle.className = 'section-toggle';
        filesToggle.textContent = 'Files (' + filesForNav.length + ')';
        filesToggle.addEventListener('click', () => toggleSection(filesSection));
        filesSection.appendChild(filesToggle);

        const wrap = document.createElement('div');
        wrap.className = 'section-body-wrap';
        const body = document.createElement('div');
        body.className = 'section-body';

        const list = document.createElement('ul');
        list.className = 'file-nav-list';

        for (const file of filesForNav) {
            const item = document.createElement('li');
            item.className = 'file-nav-item';
            item.addEventListener('click', () => scrollToFile(file.new_path));

            if (fileHasFlags(file)) {
                const dot = document.createElement('span');
                dot.className = 'file-nav-flag';
                item.appendChild(dot);
            }

            const nameWrap = document.createElement('span');
            nameWrap.className = 'file-nav-name';
            const nameInner = document.createElement('span');
            nameInner.textContent = file.new_path;
            nameWrap.appendChild(nameInner);
            item.appendChild(nameWrap);

            const s = fileStats(file);
            const statsSpan = document.createElement('span');
            statsSpan.className = 'file-nav-stats';
            statsSpan.innerHTML =
                '<span class="add">+' + s.add + '</span> ' +
                '<span class="del">-' + s.del + '</span>';
            item.appendChild(statsSpan);

            list.appendChild(item);
        }

        body.appendChild(list);
        wrap.appendChild(body);
        filesSection.appendChild(wrap);
        sidebar.appendChild(filesSection);

        sidebar.appendChild(renderCommentSection('saved-comments-section'));

        return sidebar;
    }

    function renderCommentSection(sectionId) {
        const section = document.createElement('div');
        section.className = sectionId === 'mobile-saved-comments' ? 'section' : 'section open';
        const toggle = document.createElement('button');
        toggle.className = 'section-toggle';
        toggle.addEventListener('click', () => toggleSection(section));
        section.appendChild(toggle);
        const wrap = document.createElement('div');
        wrap.className = 'section-body-wrap';
        const clearOutdated = document.createElement('button');
        clearOutdated.className = 'outdated-clear';
        clearOutdated.hidden = !Array.from(comments.values()).some(comment => comment.outdated);
        clearOutdated.textContent = 'Delete outdated comments';
        clearOutdated.addEventListener('click', () => {
            for (const [key, comment] of comments) {
                if (comment.outdated) comments.delete(key);
            }
            saveDraft();
            updateSavedComments();
            updateCommentCount();
        });
        wrap.appendChild(clearOutdated);
        const list = document.createElement('ul');
        list.className = 'saved-comments-list';
        wrap.appendChild(list);
        section.appendChild(wrap);
        updateSavedComments();
        return section;
    }

    function updateSavedComments() {
        document.querySelectorAll('.saved-comments-list').forEach(function (list) {
            const outdatedCount = Array.from(comments.values())
                .filter(comment => comment.outdated).length;
            const clearOutdated = list.closest('.section').querySelector('.outdated-clear');
            clearOutdated.hidden = outdatedCount === 0;
            const toggle = list.closest('.section').querySelector('.section-toggle');
            list.innerHTML = '';
            toggle.textContent = 'Comments (' + comments.size + ')';
            for (const [key, comment] of comments) {
                const item = document.createElement('li');
                item.className = 'saved-comment-item';
                const link = document.createElement('button');
                link.className = 'saved-comment-link';
                const location = document.createElement('span');
                location.className = 'saved-comment-location';
                location.textContent = comment.section === 'pr_description'
                    ? 'PR description' : comment.file + ':' + comment.line;
                if (comment.outdated) location.textContent += ' (outdated)';
                const excerpt = document.createElement('span');
                excerpt.className = 'saved-comment-excerpt';
                excerpt.textContent = comment.body.replace(/\s+/g, ' ').trim();
                link.appendChild(location);
                link.appendChild(excerpt);
                if (!comment.outdated) {
                    link.addEventListener('click', () => {
                        if (comment.section === 'pr_description') jumpToDescription();
                        else jumpToComment(comment);
                    });
                }
                item.appendChild(link);
                if (comment.outdated) {
                    const edit = document.createElement('button');
                    edit.className = 'outdated-action';
                    edit.textContent = 'Edit';
                    edit.addEventListener('click', () => {
                        const body = window.prompt('Edit outdated comment', comment.body);
                        if (body === null) return;
                        if (body.trim()) comment.body = body.trim();
                        else comments.delete(key);
                        saveDraft();
                        updateSavedComments();
                        updateCommentCount();
                    });
                    const remove = document.createElement('button');
                    remove.className = 'outdated-action';
                    remove.textContent = 'Delete';
                    remove.addEventListener('click', () => {
                        comments.delete(key);
                        saveDraft();
                        updateSavedComments();
                        updateCommentCount();
                    });
                    item.appendChild(edit);
                    item.appendChild(remove);
                }
                list.appendChild(item);
            }
        });
    }


    function jumpToComment(comment) {
        const jump = () => {
            const file = document.querySelector('.file-diff[data-file="' + CSS.escape(comment.file) + '"]');
            if (file) file.classList.add('open');
            const row = document.querySelector('.diff-line[data-file="' + CSS.escape(comment.file) +
                '"][data-line="' + comment.line + '"]');
            if (row) {
                row.scrollIntoView({ behavior: 'smooth', block: 'center' });
                row.style.outline = '2px solid var(--amber)';
                setTimeout(() => { row.style.outline = ''; }, 2000);
            } else if (file) {
                file.scrollIntoView({ behavior: 'smooth', block: 'start' });
            }
        };
        if (commitDiffFiles !== null) selectCommit(null).then(jump);
        else jump();
    }
    function jumpToDescription() {
        const section = document.getElementById('pr-description');
        if (section) section.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function renderMobileFileNav() {
        const section = document.createElement('div');
        section.id = 'mobile-file-nav';
        section.className = 'section';

        const toggle = document.createElement('button');
        toggle.className = 'section-toggle';
        const filesForMobile = commitDiffFiles !== null ? commitDiffFiles : reviewData.files;
        toggle.textContent = 'Files (' + filesForMobile.length + ')';
        toggle.addEventListener('click', () => toggleSection(section));
        section.appendChild(toggle);

        const wrap = document.createElement('div');
        wrap.className = 'section-body-wrap';
        const body = document.createElement('div');
        body.className = 'section-body';

        const list = document.createElement('ul');
        list.className = 'file-nav-list';

        for (const file of filesForMobile) {
            const item = document.createElement('li');
            item.className = 'file-nav-item';
            item.addEventListener('click', () => {
                toggleSection(section); // close nav
                scrollToFile(file.new_path);
            });

            if (fileHasFlags(file)) {
                const dot = document.createElement('span');
                dot.className = 'file-nav-flag';
                item.appendChild(dot);
            }

            const nameWrap = document.createElement('span');
            nameWrap.className = 'file-nav-name';
            const nameInner = document.createElement('span');
            nameInner.textContent = file.new_path;
            nameWrap.appendChild(nameInner);
            item.appendChild(nameWrap);

            const s = fileStats(file);
            const statsSpan = document.createElement('span');
            statsSpan.className = 'file-nav-stats';
            statsSpan.innerHTML =
                '<span class="add">+' + s.add + '</span> ' +
                '<span class="del">-' + s.del + '</span>';
            item.appendChild(statsSpan);

            list.appendChild(item);
        }

        body.appendChild(list);
        wrap.appendChild(body);
        section.appendChild(wrap);

        // Wrap with commits in a container that's hidden on desktop (sidebar handles it there)
        const commitsSection = renderCommitsSection();
        const container = document.createElement('div');
        container.id = 'mobile-nav-container';
        container.appendChild(commitsSection);
        container.appendChild(section);
        container.appendChild(renderCommentSection('mobile-saved-comments'));
        return container;
    }

    function renderCommitsSection() {
        const section = document.createElement('div');
        section.className = 'section open';

        const toggle = document.createElement('button');
        toggle.className = 'section-toggle';
        toggle.textContent = 'Commits (' + reviewData.commits.length + ')';
        toggle.addEventListener('click', () => toggleSection(section));
        section.appendChild(toggle);

        const wrap = document.createElement('div');
        wrap.className = 'section-body-wrap';
        const body = document.createElement('div');
        body.className = 'section-body';

        const list = document.createElement('ul');
        list.className = 'commit-list';
        list.id = 'commit-list';

        for (const commit of reviewData.commits) {
            const item = document.createElement('li');
            item.className = 'commit-item';
            item.dataset.sha = commit.sha;

            const header = document.createElement('div');
            header.className = 'commit-header';
            header.addEventListener('click', function () {
                selectCommit(commit.sha);
            });

            const sha = document.createElement('span');
            sha.className = 'commit-sha';
            sha.textContent = shortSha(commit.sha);

            const msg = document.createElement('span');
            msg.className = 'commit-message';
            msg.textContent = commit.message;

            header.appendChild(sha);
            header.appendChild(msg);
            item.appendChild(header);

            // Expandable body (full message)
            if (commit.body) {
                const detail = document.createElement('div');
                detail.className = 'commit-detail';

                const bodyEl = document.createElement('pre');
                bodyEl.className = 'commit-body';
                bodyEl.textContent = commit.body;
                detail.appendChild(bodyEl);

                item.appendChild(detail);
            }

            list.appendChild(item);
        }

        // "Show all" button (visible when a commit is selected)
        const showAll = document.createElement('button');
        showAll.className = 'commit-show-all hidden';
        showAll.id = 'commit-show-all';
        showAll.textContent = 'Show all commits';
        showAll.addEventListener('click', function () {
            selectCommit(null);
        });
        list.appendChild(showAll);

        body.appendChild(list);
        wrap.appendChild(body);
        section.appendChild(wrap);

        return section;
    }

    function renderContextLine(content, lineNo, language) {
        const tr = document.createElement('tr');
        tr.className = 'diff-line context-line';

        const oldTd = document.createElement('td');
        oldTd.className = 'line-no';
        tr.appendChild(oldTd);

        const newTd = document.createElement('td');
        newTd.className = 'line-no';
        newTd.textContent = lineNo;
        tr.appendChild(newTd);

        const prefixTd = document.createElement('td');
        prefixTd.className = 'line-prefix';
        prefixTd.textContent = '\u00A0';
        tr.appendChild(prefixTd);

        const contentTd = document.createElement('td');
        contentTd.className = 'line-content';
        contentTd.innerHTML = highlightCode(content, language);
        tr.appendChild(contentTd);

        return tr;
    }

    function renderExpandAbove(file, targetStart, minLine) {
        const tr = document.createElement('tr');
        tr.className = 'expand-row';
        const td = document.createElement('td');
        td.colSpan = 4;

        const btn = document.createElement('button');
        btn.className = 'expand-btn';
        btn.title = 'Expand context above';
        btn.textContent = '\u25B2'; // \u25B2

        let nextEndLine = targetStart - 1;

        btn.addEventListener('click', async function () {
            if (nextEndLine < minLine) { tr.remove(); return; }
            btn.disabled = true;
            const startLine = Math.max(minLine, nextEndLine - 9);
            const count = nextEndLine - startLine + 1;
            try {
                const resp = await fetch(fileContextUrl(file.new_path, startLine, count));
                if (!resp.ok) { tr.remove(); return; }
                const data = await resp.json();
                if (!data.lines || data.lines.length === 0) { tr.remove(); return; }
                for (let i = 0; i < data.lines.length; i++) {
                    tr.parentNode.insertBefore(renderContextLine(data.lines[i], startLine + i, file.language), tr);
                }
                nextEndLine = startLine - 1;
                if (nextEndLine < minLine) { tr.remove(); return; }
            } catch (e) {
                tr.remove(); return;
            }
            btn.disabled = false;
        });

        td.appendChild(btn);
        tr.appendChild(td);
        return tr;
    }

    function renderExpandBelow(file, lastNewLine, maxLine) {
        const tr = document.createElement('tr');
        tr.className = 'expand-row';
        const td = document.createElement('td');
        td.colSpan = 4;

        const btn = document.createElement('button');
        btn.className = 'expand-btn';
        btn.title = 'Expand context below';
        btn.textContent = '\u25BC'; // \u25BC

        let nextStartLine = lastNewLine + 1;

        btn.addEventListener('click', async function () {
            const endLine = maxLine !== null
                ? Math.min(maxLine, nextStartLine + 9)
                : nextStartLine + 9;
            const count = endLine - nextStartLine + 1;
            if (count <= 0) { tr.remove(); return; }
            btn.disabled = true;
            try {
                const resp = await fetch(fileContextUrl(file.new_path, nextStartLine, count));
                if (!resp.ok) { tr.remove(); return; }
                const data = await resp.json();
                if (!data.lines || data.lines.length === 0) { tr.remove(); return; }
                for (let i = 0; i < data.lines.length; i++) {
                    tr.parentNode.insertBefore(renderContextLine(data.lines[i], nextStartLine + i, file.language), tr);
                }
                nextStartLine += data.lines.length;
                if ((maxLine !== null && nextStartLine > maxLine) || data.lines.length < count) {
                    tr.remove(); return;
                }
            } catch (e) {
                tr.remove(); return;
            }
            btn.disabled = false;
        });

        td.appendChild(btn);
        tr.appendChild(td);
        return tr;
    }

    function renderFile(file) {
        const div = document.createElement('div');
        div.className = 'file-diff open';
        div.dataset.file = file.new_path;

        // Header
        const header = document.createElement('div');
        header.className = 'file-header';
        header.addEventListener('click', () => div.classList.toggle('open'));

        const arrow = document.createElement('span');
        arrow.className = 'file-toggle-arrow';
        arrow.textContent = '\u25B6';
        header.appendChild(arrow);

        const nameEl = document.createElement('span');
        nameEl.className = 'file-name';
        if (fileHasFlags(file)) {
            const dot = document.createElement('span');
            dot.className = 'flag-dot';
            nameEl.appendChild(dot);
        }
        nameEl.appendChild(document.createTextNode(file.new_path));
        header.appendChild(nameEl);

        if (file.is_new) {
            const badge = document.createElement('span');
            badge.className = 'file-badge file-badge-new';
            badge.textContent = 'new';
            header.appendChild(badge);
        } else if (file.is_deleted) {
            const badge = document.createElement('span');
            badge.className = 'file-badge file-badge-deleted';
            badge.textContent = 'deleted';
            header.appendChild(badge);
        } else if (file.is_rename) {
            const badge = document.createElement('span');
            badge.className = 'file-badge file-badge-renamed';
            badge.textContent = 'renamed';
            header.appendChild(badge);
        }

        const s = fileStats(file);
        const stats = document.createElement('span');
        stats.className = 'file-stats';
        stats.innerHTML =
            '<span class="add">+' + s.add + '</span> ' +
            '<span class="del">-' + s.del + '</span>';
        header.appendChild(stats);

        div.appendChild(header);

        // Body
        const bodyWrap = document.createElement('div');
        bodyWrap.className = 'file-body-wrap';
        const body = document.createElement('div');
        body.className = 'file-body';
        const inner = document.createElement('div');
        inner.className = 'file-body-inner';

        const table = document.createElement('table');
        table.className = 'diff-table';

        // Context expansion is available for non-deleted files (deleted files
        // don't exist at local_sha, so git show would fail anyway).
        const canExpand = !file.is_deleted;

        for (let hunkIdx = 0; hunkIdx < file.hunks.length; hunkIdx++) {
            const hunk = file.hunks[hunkIdx];
            const parsed = canExpand ? parseHunkHeader(hunk.header) : null;

            // Expand-above: show if there are lines before this hunk not covered by prev hunk
            if (parsed) {
                const prevParsed = hunkIdx > 0 ? parseHunkHeader(file.hunks[hunkIdx - 1].header) : null;
                const prevLastNewLine = prevParsed
                    ? prevParsed.targetStart + prevParsed.targetLength - 1
                    : 0;
                if (parsed.targetStart > prevLastNewLine + 1) {
                    table.appendChild(renderExpandAbove(file, parsed.targetStart, prevLastNewLine + 1));
                }
            }

            // Hunk header row
            const hunkRow = document.createElement('tr');
            hunkRow.className = 'hunk-header';
            const hunkCell = document.createElement('td');
            hunkCell.colSpan = 4;
            const fileIndex = reviewData.files.indexOf(file);
            if (fileIndex !== -1) {
                const label = document.createElement('label');
                label.className = 'hunk-check';
                const check = document.createElement('input');
                check.type = 'checkbox';
                const id = fileIndex + ':' + hunkIdx;
                check.dataset.hunkId = id;
                check.checked = !!ticks[id];
                check.setAttribute('aria-label', 'Mark hunk reviewed in ' + file.new_path);
                check.addEventListener('change', () => {
                    ticks[id] = check.checked;
                    updateProgress();
                    saveDraft();
                });
                label.appendChild(check);
                hunkCell.appendChild(label);
            }
            hunkCell.appendChild(document.createTextNode(hunk.header));
            hunkRow.appendChild(hunkCell);
            table.appendChild(hunkRow);

            // Diff lines
            for (const line of hunk.lines) {
                table.appendChild(renderDiffLine(line, file));

                // Show existing comment if any
                const key = commentKey(file.new_path, line.new_line_no || line.old_line_no);
                if (comments.has(key)) {
                    table.appendChild(renderExistingComment(key));
                }
            }

            // Expand-below: show after last line of hunk, bounded by next hunk's start
            if (parsed) {
                const lastNewLine = parsed.targetStart + parsed.targetLength - 1;
                const nextHunk = file.hunks[hunkIdx + 1];
                const nextParsed = nextHunk ? parseHunkHeader(nextHunk.header) : null;
                const maxLine = nextParsed ? nextParsed.targetStart - 1 : null;
                if (maxLine === null || maxLine >= lastNewLine + 1) {
                    table.appendChild(renderExpandBelow(file, lastNewLine, maxLine));
                }
            }
        }

        inner.appendChild(table);
        body.appendChild(inner);
        bodyWrap.appendChild(body);
        div.appendChild(bodyWrap);

        return div;
    }

    function renderDiffLine(line, file) {
        const tr = document.createElement('tr');
        tr.className = 'diff-line';

        if (line.line_type === '+') tr.classList.add('line-added');
        else if (line.line_type === '-') tr.classList.add('line-removed');

        const hasFlags = line.flags && line.flags.length > 0;
        if (hasFlags) tr.classList.add('has-flags');

        const lineNo = line.new_line_no || line.old_line_no;
        tr.dataset.file = file.new_path;
        tr.dataset.line = lineNo || '';

        // Check if this line has a comment
        const key = commentKey(file.new_path, lineNo);
        const hasComment = comments.has(key);

        // Old line number
        const oldTd = document.createElement('td');
        oldTd.className = 'line-no';
        if (line.old_line_no != null) {
            oldTd.textContent = line.old_line_no;
        }
        tr.appendChild(oldTd);

        // New line number
        const newTd = document.createElement('td');
        newTd.className = 'line-no';
        if (line.new_line_no != null) {
            newTd.textContent = line.new_line_no;
            if (hasComment) {
                const badge = document.createElement('span');
                badge.className = 'line-comment-badge';
                newTd.appendChild(badge);
            }
        }
        tr.appendChild(newTd);

        // Prefix
        const prefixTd = document.createElement('td');
        prefixTd.className = 'line-prefix';
        prefixTd.textContent = line.line_type === ' ' ? '\u00A0' : line.line_type;
        tr.appendChild(prefixTd);

        // Content
        const contentTd = document.createElement('td');
        contentTd.className = 'line-content';

        if (hasFlags) {
            contentTd.innerHTML = renderFlaggedContent(line.content, line.flags, file.language);
        } else {
            contentTd.innerHTML = highlightCode(line.content, file.language);
        }

        tr.appendChild(contentTd);

        // Click handler for comments. The browser clears the selection on
        // mousedown, so snapshot it there and restore it after the form opens.
        let savedRanges = [];
        tr.addEventListener('mousedown', function () {
            const sel = window.getSelection();
            savedRanges = [];
            for (let i = 0; i < sel.rangeCount; i++) savedRanges.push(sel.getRangeAt(i).cloneRange());
        });
        tr.addEventListener('click', function (e) {
            if (e.target.closest('.comment-form') || e.target.closest('.existing-comment')) return;
            // Don't open the form if the user just finished selecting text.
            if (window.getSelection && window.getSelection().toString()) return;
            const ranges = savedRanges;
            savedRanges = [];
            openCommentForm(file.new_path, lineNo, tr);
            if (ranges.some(function (r) { return !r.collapsed; })) {
                const sel = window.getSelection();
                sel.removeAllRanges();
                ranges.forEach(function (r) { sel.addRange(r); });
            }
        });

        return tr;
    }

    function renderFlaggedContent(content, flags, language) {
        if (!flags || flags.length === 0) return highlightCode(content, language);

        const sorted = [...flags].sort((a, b) => a.start - b.start);
        let result = '';
        let pos = 0;

        for (const flag of sorted) {
            const start = Math.max(pos, flag.start);
            const end = flag.end;
            if (start >= end) continue;

            // Prism-highlight the unflagged segment before the flag.
            result += highlightCode(content.slice(pos, start), language);
            // The flagged segment stays plain (amber background draws the
            // eye; syntax colour inside would compete with the highlight).
            result += '<mark class="attention-flag" data-kind="' + esc(flag.kind) + '">';
            result += esc(content.slice(start, end));
            result += '</mark>';
            pos = end;
        }
        result += highlightCode(content.slice(pos), language);
        return result;
    }

    function highlightCode(content, language) {
        if (typeof Prism !== 'undefined' && Prism.languages[language]) {
            return Prism.highlight(content, Prism.languages[language], language);
        }
        return esc(content);
    }

    function renderExistingComment(key) {
        const comment = comments.get(key);
        const tr = document.createElement('tr');
        tr.className = 'comment-row';
        tr.dataset.commentKey = key;

        const td = document.createElement('td');
        td.colSpan = 4;

        const div = document.createElement('div');
        div.className = 'existing-comment';

        const body = document.createElement('span');
        body.className = 'comment-body';
        body.textContent = comment.body;

        const actions = document.createElement('span');
        actions.className = 'comment-actions';

        const editBtn = document.createElement('button');
        editBtn.textContent = 'edit';
        editBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            const current = comments.get(key);
            if (!current) return;
            const prevRow = tr.previousElementSibling;
            comments.delete(key);
            updateSavedComments();
            saveDraft();
            tr.remove();
            if (prevRow) {
                openCommentForm(current.file, current.line, prevRow, current.body);
            }
        });

        const delBtn = document.createElement('button');
        delBtn.textContent = 'delete';
        delBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            comments.delete(key);
            tr.remove();
            const lineRow = document.querySelector(
                '.diff-line[data-file="' + CSS.escape(comment.file) + '"][data-line="' + comment.line + '"]'
            );
            if (lineRow) {
                const badge = lineRow.querySelector('.line-comment-badge');
                if (badge) badge.remove();
            }
            saveDraft();
            updateSavedComments();
            updateCommentCount();
        });

        actions.appendChild(editBtn);
        actions.appendChild(delBtn);

        div.appendChild(body);
        div.appendChild(actions);
        td.appendChild(div);
        tr.appendChild(td);

        return tr;
    }

    function renderOverallComment() {
        const section = document.createElement('div');
        section.id = 'overall-section';
        const label = document.createElement('label');
        label.htmlFor = 'overall-comment';
        label.textContent = 'Overall comment';
        section.appendChild(label);
        const textarea = document.createElement('textarea');
        textarea.id = 'overall-comment';
        textarea.placeholder = 'Optional overall comment...';
        textarea.value = overallByReview.has(activeReviewId)
            ? overallByReview.get(activeReviewId) : loadDraft(reviewData).overall;
        textarea.addEventListener('input', saveDraft);
        section.appendChild(textarea);
        return section;
    }

    function markDiagramError(pre) {
        pre.classList.add('mermaid-error');
        const message = document.createElement('div');
        message.className = 'mermaid-error-message';
        message.textContent = 'Mermaid diagram could not be rendered. Source:';
        pre.before(message);
    }

    function renderDescriptionDiagrams(section) {
        for (const code of section.querySelectorAll('pre > code.language-mermaid')) {
            const pre = code.parentElement;
            const source = code.textContent;
            if (!window.mermaid) {
                markDiagramError(pre);
                continue;
            }
            const id = 'pr-diagram-' + (++diagramId);
            window.mermaid.render(id, source).then(({ svg }) => {
                if (!pre.isConnected) return;
                const diagram = document.createElement('div');
                diagram.className = 'pr-diagram';
                diagram.innerHTML = svg;
                pre.replaceWith(diagram);
            }).catch(() => {
                if (!pre.isConnected) return;
                markDiagramError(pre);
            });
        }
    }

    function renderPrDescription() {
        if (reviewData.pr_description === null || reviewData.pr_description === undefined) return null;
        const section = document.createElement('section');
        section.id = 'pr-description';
        const heading = document.createElement('h2');
        heading.textContent = 'PR description';
        section.appendChild(heading);
        const body = document.createElement('div');
        body.className = 'pr-description-body';
        body.innerHTML = reviewData.pr_description_html;
        section.appendChild(body);
        section.appendChild(renderDescriptionCommentControls());
        return section;
    }

    function renderDescriptionCommentControls() {
        const controls = document.createDocumentFragment();
        const existing = comments.get('pr_description');
        const textarea = document.createElement('textarea');
        textarea.id = 'pr-description-comment';
        textarea.placeholder = 'Comment on the PR description...';
        const draft = loadDraft(reviewData);
        const outdatedDescription = Array.from(comments.values()).some(c =>
            c.outdated && c.section === 'pr_description' && c.body === draft.descriptionComment);
        textarea.value = !existing && outdatedDescription ? '' : draft.hasDescriptionComment
            ? draft.descriptionComment : existing ? existing.body : '';
        textarea.addEventListener('input', saveDraft);
        const save = document.createElement('button');
        save.className = 'btn-save';
        save.textContent = existing ? 'Update description comment' : 'Save description comment';
        textarea.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' && e.ctrlKey) {
                e.preventDefault();
                save.click();
            }
        });
        save.addEventListener('click', () => {
            saveDescriptionComment();
            render();
        });
        controls.appendChild(textarea);
        controls.appendChild(save);
        if (existing) {
            const del = document.createElement('button');
            del.className = 'btn-cancel';
            del.textContent = 'Delete description comment';
            del.addEventListener('click', () => {
                comments.delete('pr_description');
                textarea.value = '';
                saveDraft();
                render();
            });
            controls.appendChild(del);
        }
        return controls;
    }

    function saveDescriptionComment() {
        const textarea = document.getElementById('pr-description-comment');
        if (!textarea) return;
        const body = textarea.value.trim();
        if (body) comments.set('pr_description', { body, section: 'pr_description' });
        else comments.delete('pr_description');
        saveDraft();
        updateSavedComments();
        updateCommentCount();
    }


    function renderActionBar() {
        const bar = document.createElement('div');
        bar.id = 'action-bar';

        const count = document.createElement('span');
        count.className = 'comment-count';
        count.id = 'comment-count';
        updateCommentCountEl(count);
        bar.appendChild(count);
        const progress = document.createElement('span');
        progress.id = 'hunk-progress';
        bar.appendChild(progress);
        updateProgress(progress);
        if (reviewData.snapshot_id) {
            const refresh = document.createElement('button');
            refresh.className = 'refresh-button';
            refresh.textContent = 'Refresh';
            refresh.addEventListener('click', refreshReview);
            bar.appendChild(refresh);
        }
        if (mode === 'standalone' && reviewData.snapshot_id) {
            const remove = document.createElement('button');
            remove.className = 'remove-workspace';
            remove.textContent = 'Remove workspace';
            remove.addEventListener('click', () => removeWorkspace(null));
            bar.appendChild(remove);
        }

        const spacer = document.createElement('span');
        spacer.className = 'action-spacer';
        bar.appendChild(spacer);

        const actions = document.createElement('div');
        actions.className = 'decision-actions';
        const approveBtn = document.createElement('button');
        approveBtn.className = 'btn-approve';
        approveBtn.textContent = 'Approve';
        approveBtn.addEventListener('click', handleApprove);
        actions.appendChild(approveBtn);
        const denyBtn = document.createElement('button');
        denyBtn.className = 'btn-deny';
        denyBtn.textContent = 'Request Changes';
        denyBtn.addEventListener('click', handleDeny);
        actions.appendChild(denyBtn);
        bar.appendChild(actions);

        return bar;
    }
    function updateProgress(element) {
        const progress = element || document.getElementById('hunk-progress');
        if (!progress || !reviewData) return;
        let total = 0;
        let reviewed = 0;
        reviewData.files.forEach((file, fileIndex) => {
            file.hunks.forEach((hunk, hunkIndex) => {
                total++;
                if (ticks[fileIndex + ':' + hunkIndex]) reviewed++;
            });
        });
        progress.textContent = reviewed + '/' + total + ' hunks reviewed';
    }


    // --- Comment system ---

    function openCommentForm(filePath, lineNo, afterRow, prefill) {
        if (!lineNo) return;

        // Close any existing form
        closeCommentForm();

        const tr = document.createElement('tr');
        tr.className = 'comment-form-row';

        const td = document.createElement('td');
        td.colSpan = 4;

        const form = document.createElement('div');
        form.className = 'comment-form';

        const textarea = document.createElement('textarea');
        textarea.placeholder = 'Leave a comment on this line...';
        if (prefill) textarea.value = prefill;
        const key = commentKey(filePath, lineNo);
        if (prefill) {
            comments.set(key, { body: prefill, file: filePath, line: lineNo });
            saveDraft();
        }
        textarea.addEventListener('input', () => {
            if (textarea.value) comments.set(key, { body: textarea.value, file: filePath, line: lineNo });
            else comments.delete(key);
            saveDraft();
            updateSavedComments();
            updateCommentCount();
        });

        const actions = document.createElement('div');
        actions.className = 'comment-form-actions';

        const cancelBtn = document.createElement('button');
        cancelBtn.className = 'btn-cancel';
        cancelBtn.textContent = 'Cancel';
        let cancelAutosave = false;
        cancelBtn.addEventListener('pointerdown', function () {
            cancelAutosave = true;
        });
        cancelBtn.addEventListener('mousedown', function () {
            cancelAutosave = true;
        });
        cancelBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            cancelAutosave = true;
            if (prefill) comments.set(key, { body: prefill, file: filePath, line: lineNo });
            else comments.delete(key);
            saveDraft();
            updateSavedComments();
            updateCommentCount();
            closeCommentForm();
            render();
        });

        const saveBtn = document.createElement('button');
        saveBtn.className = 'btn-save';
        saveBtn.textContent = 'Save';
        textarea.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' && e.ctrlKey) {
                e.preventDefault();
                saveBtn.click();
            }
        });
        textarea.addEventListener('blur', function () {
            setTimeout(function () {
                if (!cancelAutosave && activeCommentForm && activeCommentForm.row === tr &&
                    !tr.contains(document.activeElement)) saveBtn.click();
            }, 0);
        });
        saveBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            const body = textarea.value.trim();
            const key = commentKey(filePath, lineNo);
            if (!body) {
                comments.delete(key);
                if (afterRow) {
                    const badge = afterRow.querySelector('.line-comment-badge');
                    if (badge) badge.remove();
                }
                closeCommentForm();
                saveDraft();
                updateSavedComments();
                updateCommentCount();
                return;
            }
            comments.set(key, { body: body, file: filePath, line: lineNo });
            closeCommentForm();
            if (afterRow && !afterRow.querySelector('.line-comment-badge')) {
                const newNoTd = afterRow.querySelectorAll('.line-no')[1];
                if (newNoTd) {
                    const badge = document.createElement('span');
                    badge.className = 'line-comment-badge';
                    newNoTd.appendChild(badge);
                }
            }
            const next = afterRow.nextElementSibling;
            if (next && next.dataset.commentKey === key) next.remove();
            afterRow.parentNode.insertBefore(renderExistingComment(key), afterRow.nextSibling);
            updateCommentCount();
            saveDraft();
            updateSavedComments();
        });


        actions.appendChild(cancelBtn);
        actions.appendChild(saveBtn);

        form.appendChild(textarea);
        form.appendChild(actions);
        td.appendChild(form);
        tr.appendChild(td);

        // Insert after the clicked row
        afterRow.parentNode.insertBefore(tr, afterRow.nextSibling);
        textarea.focus();

        activeCommentForm = { file: filePath, line: lineNo, row: tr };
    }

    function closeCommentForm() {
        if (activeCommentForm) {
            activeCommentForm.row.remove();
            activeCommentForm = null;
            const review = getOpenReview(activeReviewId);
            if (review?.deferredDraft) retryDeferredDraftSync(activeReviewId, review);
        }
    }

    function updateCommentCount() {
        const el = document.getElementById('comment-count');
        if (el) updateCommentCountEl(el);
    }

    function updateCommentCountEl(el) {
        const n = totalComments();
        if (n === 0) {
            el.textContent = '';
        } else {
            el.innerHTML = '<strong>' + n + '</strong> comment' + (n !== 1 ? 's' : '');
        }
    }

    // --- Navigation ---

    function scrollToFile(filePath) {
        const el = document.querySelector('.file-diff[data-file="' + CSS.escape(filePath) + '"]');
        if (el) {
            if (!el.classList.contains('open')) {
                el.classList.add('open');
            }
            el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
    }

    function jumpToFirstFlag() {
        const el = document.querySelector('.diff-line.has-flags');
        if (el) {
            // Ensure parent file is open
            const fileDiv = el.closest('.file-diff');
            if (fileDiv && !fileDiv.classList.contains('open')) {
                fileDiv.classList.add('open');
            }
            el.scrollIntoView({ behavior: 'smooth', block: 'center' });
            // Brief highlight
            el.style.outline = '2px solid var(--amber)';
            setTimeout(() => { el.style.outline = ''; }, 2000);
        }
    }

    function toggleSection(section) {
        section.classList.toggle('open');
    }

    async function selectCommit(sha) {
        if (activeCommentForm) activeCommentForm.row.querySelector('.btn-save').click();
        const overall = document.getElementById('overall-comment');
        let overallText = overall ? overall.value : '';
        saveDraft();

        // Toggle: clicking the same commit deselects
        if (selectedCommitSha === sha) sha = null;
        selectedCommitSha = sha;

        // Update commit list highlighting
        document.querySelectorAll('.commit-item').forEach(function (item) {
            if (sha && item.dataset.sha === sha) {
                item.classList.add('selected');
            } else {
                item.classList.remove('selected');
            }
        });

        // Show/hide "Show all" button
        var showAllBtn = document.getElementById('commit-show-all');
        if (showAllBtn) {
            showAllBtn.classList.toggle('hidden', !sha);
        }

        // Update header stats to show filter
        var headerStats = document.querySelector('.header-stats');
        if (headerStats) {
            var existing = document.getElementById('commit-filter-indicator');
            if (existing) existing.remove();
            if (sha) {
                var indicator = document.createElement('span');
                indicator.id = 'commit-filter-indicator';
                indicator.className = 'header-stat commit-filter-active';
                indicator.textContent = 'filtered to ' + sha.slice(0, 7);
                headerStats.appendChild(indicator);
            }
        }

        // Fetch per-commit diff from server
        if (sha) {
            try {
                var resp = await fetch(commitDiffUrl(sha));
                if (resp.ok) {
                    commitDiffFiles = await resp.json();
                } else {
                    commitDiffFiles = null;
                }
            } catch (e) {
                commitDiffFiles = null;
            }
        } else {
            commitDiffFiles = null;
        }
        const currentOverall = document.getElementById('overall-comment');
        if (currentOverall) overallText = currentOverall.value;
        saveDraft();

        overallByReview.set(activeReviewId, overallText);
        render();
        const nextOverall = document.getElementById('overall-comment');
        if (nextOverall) {
            nextOverall.value = overallText;
        }
    }

    // --- Actions ---

    function approveUrl() {
        return mode === 'daemon'
            ? '/api/queue/' + activeReviewId + '/approve'
            : '/api/review/approve';
    }

    function denyUrl() {
        return mode === 'daemon'
            ? '/api/queue/' + activeReviewId + '/deny'
            : '/api/review/deny';
    }


    async function handleApprove() {
        if (activeCommentForm) activeCommentForm.row.querySelector('.btn-save').click();
        const overall = document.getElementById('overall-comment');
        saveDescriptionComment();
        const overallComment = overall ? overall.value.trim() : '';
        const list = commentList();
        if (list.length && !window.confirm('Approve with ' + list.length + ' comment(s)?')) return;
        await submitDecision(approveUrl(), 'approved', overallComment, list);
    }

    async function handleDeny() {
        if (activeCommentForm) activeCommentForm.row.querySelector('.btn-save').click();
        const overall = document.getElementById('overall-comment');
        saveDescriptionComment();
        const overallComment = overall ? overall.value.trim() : '';
        const list = commentList();
        if (list.length === 0 && !overallComment) {
            if (overall) {
                overall.focus();
                overall.placeholder = 'Please explain what needs to change...';
                overall.style.borderColor = 'var(--red)';
                setTimeout(() => { overall.style.borderColor = ''; }, 3000);
            }
            return;
        }
        if (list.length && !window.confirm('Request changes with ' + list.length + ' comment(s)?')) return;
        await submitDecision(denyUrl(), 'denied', overallComment, list);
    }

    async function submitDecision(url, decision, overallComment, list) {
        const submittedReview = reviewData;
        const snapshot = submittedReview.snapshot_id;
        const decisionDraft = submittedReview.draft;
        const reviewedHunks = Object.keys(ticks).filter(id => ticks[id]);
        const id = activeReviewId;
        const state = draftState(id, submittedReview);
        state.submitting = true;
        const controls = Array.from(document.querySelectorAll(
            '#app button, #app input, #app textarea, #tab-bar button, #tab-bar select, #workspace-notices button'),
            control => [control, control.disabled]);
        controls.forEach(([control]) => { control.disabled = true; });
        try {
            await state.queue;
            if (state.removed) throw new Error('This workspace was removed.');
            if (state.conflict) throw draftConflict(id, state);
            if (snapshot && !equalDraftValue(state.serverDraft, decisionDraft)) {
                throw new Error('The draft changed while submitting. Review it and retry.');
            }
            const res = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    overall_comment: overallComment, comments: list, snapshot_id: snapshot,
                    reviewed_hunks: reviewedHunks,
                    expected_draft: decisionDraft,
                    expected_draft_version: snapshot ? state.serverDraftVersion : undefined,
                }),
            });
            if (!res.ok) {
                const data = await res.json();
                if (res.status === 409 && snapshot &&
                        (data.error === 'draft_conflict' || data.error === 'Workspace snapshot changed')) {
                    throw draftConflict(id, state);
                }
                throw new Error(data.error || 'Could not submit review');
            }
            const verdict = decision === 'approved' ? 'approve' : 'deny';
            submittedReview.decision = { decision: verdict };
            submittedReview.decision_revision = snapshot;
            try {
                localStorage.removeItem(decisionNoticeKey(submittedReview, verdict));
            } catch (e) {}
            if (reviewData === submittedReview) restoreSubmittedNotice();
        } catch (err) {
            showNotice('submit-error', err.message, true);
            checkUpdates();
        } finally {
            state.submitting = false;
            controls.forEach(([control, disabled]) => { control.disabled = disabled; });
            if (reviewData === submittedReview && state.conflict) draftConflict(id, state);
            const review = getOpenReview(id);
            if (review?.deferredDraft) retryDeferredDraftSync(id, review);
            if (review?.syncAfterOperation) {
                review.syncAfterOperation = false;
                syncReviewData(id, review);
            }
        }
    }

    // --- Keyboard shortcuts ---

    document.addEventListener('keydown', function (e) {
        // Don't capture when typing in inputs
        if (e.target.tagName === 'TEXTAREA' || e.target.tagName === 'INPUT') return;

        if (e.key === 'n' || e.key === 'N') {
            jumpToFirstFlag();
        }
    });

    // --- PWA ---

    function registerSW() {
        if ('serviceWorker' in navigator) {
            navigator.serviceWorker.register('/static/sw.js').catch(function () {
                // SW registration failed, not critical
            });
        }
    }

    // --- Tab bar ---

    function renderTabBar() {
        let bar = document.getElementById('tab-bar');
        if (mode !== 'daemon') {
            if (bar) bar.remove();
            return;
        }
        if (!bar) {
            bar = document.createElement('div');
            bar.id = 'tab-bar';
            document.body.insertBefore(bar, document.getElementById('app'));
        }
        const focusedIdentity = bar.contains(document.activeElement) &&
            document.activeElement.classList.contains('workspace-variants')
            ? document.activeElement.dataset.workspaceIdentity : null;
        let focusedSelect = null;
        bar.innerHTML = '';
        // Sort by submitted_at ascending so order is stable
        const sorted = Array.from(reviews.values()).sort(
            (a, b) => a.summary.submitted_at - b.summary.submitted_at
        );
        const groups = [];
        const workspaceGroups = new Map();
        for (const review of sorted) {
            const identity = review.summary.workspace && review.summary.workspace_identity;
            let group = identity && workspaceGroups.get(identity);
            if (!group) {
                group = [];
                groups.push(group);
                if (identity) workspaceGroups.set(identity, group);
            }
            group.push(review);
        }
        for (const members of groups) {
            const review = members.find(item => item.summary.id === activeReviewId) ||
                members.find(item => item.summary.status === 'pending') || members[0];
            const group = document.createElement('div');
            group.className = 'review-tab-group';
            const tab = document.createElement('button');
            tab.className = 'review-tab';
            if (review.summary.id === activeReviewId) tab.classList.add('active');
            if (review.summary.status === 'decided') {
                tab.classList.add('decided');
                // Keep the decision visible on the workspace tab.
                const verdict = review.summary.decision &&
                    review.summary.decision.decision;
                if (verdict === 'deny') tab.classList.add('decided-deny');
                else tab.classList.add('decided-approve');
            }
            if (review.summary.status === 'orphaned') tab.classList.add('orphaned');
            const branch = review.summary.branch;
            const fileCount = review.summary.files_count;
            tab.textContent = branch + ' (' + fileCount + ')';
            tab.dataset.reviewId = review.summary.id;
            tab.addEventListener('click', () => switchTab(review.summary.id));
            group.appendChild(tab);

            if (members.length > 1) {
                const pending = members.find(item => item.summary.status === 'pending');
                if (pending && review.summary.status !== 'pending') {
                    const indicator = document.createElement('button');
                    indicator.className = 'workspace-pending';
                    indicator.textContent = 'Pending';
                    indicator.setAttribute('aria-label', 'Open pending workspace ' + pending.summary.id.slice(0, 12));
                    indicator.addEventListener('click', () => switchTab(pending.summary.id));
                    group.appendChild(indicator);
                }
                const select = document.createElement('select');
                select.className = 'workspace-variants';
                select.dataset.workspaceIdentity = review.summary.workspace_identity;
                if (select.dataset.workspaceIdentity === focusedIdentity) focusedSelect = select;
                select.setAttribute('aria-label', 'Saved workspaces for ' + branch);
                select.title = 'These saved workspaces have separate drafts and decisions';
                for (const member of members) {
                    const option = document.createElement('option');
                    option.value = member.summary.id;
                    const decision = member.summary.decision?.decision;
                    option.textContent = 'Workspace ' + member.summary.id.slice(0, 12) +
                        ' (' + member.summary.status + (decision ? ', ' + decision : ', no decision') + ')';
                    option.selected = member === review;
                    select.appendChild(option);
                }
                select.addEventListener('change', () => switchTab(select.value));
                group.appendChild(select);
            }

            if (review.summary.status === 'pending' && !review.summary.workspace) {
                const dismiss = document.createElement('button');
                dismiss.className = 'tab-dismiss';
                dismiss.textContent = '×';
                dismiss.title = 'Dismiss this review';
                dismiss.addEventListener('click', async function (e) {
                    e.stopPropagation();
                    await fetch('/api/queue/' + review.summary.id + '/cancel', { method: 'POST' });
                });
                group.appendChild(dismiss);
            }
            if (review.summary.workspace) {
                const remove = document.createElement('button');
                remove.className = 'tab-dismiss remove-workspace';
                remove.textContent = '×';
                remove.title = 'Remove workspace ' + review.summary.id.slice(0, 12);
                remove.setAttribute('aria-label', 'Remove workspace ' + branch + ' ' + review.summary.id.slice(0, 12));
                remove.addEventListener('click', () => removeWorkspace(review.summary.id));
                group.appendChild(remove);
            }

            bar.appendChild(group);
        }
        if (focusedSelect) focusedSelect.focus({ preventScroll: true });
    }

    function showRemovedReview(id) {
        if (id !== activeReviewId) return;
        document.querySelectorAll('#app textarea, #app input').forEach(control => {
            if (control.type === 'checkbox' || control.type === 'radio') control.disabled = true;
            else control.readOnly = true;
        });
        document.querySelectorAll('#app button').forEach(control => {
            if (!control.classList.contains('remove-workspace')) control.disabled = true;
        });
        showNotice('removed', 'This workspace was removed. The draft could not be stored on this device. Copy it before leaving this tab.', true);
    }

    function preserveRemovedDraft(state, id) {
        if (!state) return { present: false, stored: true };
        const emptyDraft = { comments: [], overall: '', descriptionComment: '', ticks: {} };
        const present = !equalDraftValue(state.localDraft, emptyDraft);
        return { present, stored: !present || persistDraft(state, id, emptyDraft) };
    }

    function removeStandaloneReview() {
        if (removingWorkspaces.has(null)) return;
        const state = draftStates.get(null);
        const result = preserveRemovedDraft(state, null);
        if (state) state.removed = true;
        if (!result.stored) {
            showRemovedReview(null);
            return;
        }
        draftStates.delete(null);
        reviewData = null;
        standaloneReview = null;
        document.getElementById('app').textContent = 'Workspace removed.';
        document.getElementById('workspace-notices')?.remove();
        showNotice('removed', result.present
            ? 'The workspace was removed. Its draft remains on this device and can be recovered if it is reopened.'
            : 'The workspace was removed.', true);
    }

    async function removeWorkspace(id) {
        if (draftStates.get(activeReviewId)?.submitting) return;
        const name = id ? ' ' + id.slice(0, 12) : '';
        if (!window.confirm('Remove workspace' + name + ' and this tab\'s draft? Drafts in other tabs are kept.')) return;
        const data = mode === 'daemon' ? reviews.get(id)?.fullData : reviewData;
        removingWorkspaces.add(id);
        try {
            const url = mode === 'daemon' ? '/api/workspaces/' + encodeURIComponent(id) : '/api/workspace';
            const response = await fetch(url, { method: 'DELETE' });
            if (response.status === 409) {
                throw new Error('This review is still active in a serve-review process. Finish or cancel it before removing the workspace.');
            }
            if (!response.ok && response.status !== 404) throw new Error('Could not remove workspace.');
            const state = draftStates.get(id);
            if (state) state.removed = true;
            const storageKey = state ? state.storageKey : mode === 'daemon'
                ? 'serve-review-workspace-draft:' + id + ':' + draftInstanceId
                : draftStorageKey(data) + ':' + draftInstanceId;
            try { localStorage.removeItem(storageKey); } catch (e) {}
            if (mode === 'daemon') {
                removeReview(id, true);
            } else {
                draftStates.delete(id);
                reviewData = null;
                standaloneReview = null;
                document.getElementById('app').textContent = 'Workspace removed.';
                document.getElementById('workspace-notices')?.remove();
            }
        } catch (err) {
            showNotice('remove-error', err.message, true);
        } finally {
            removingWorkspaces.delete(id);
        }
    }

    function removeReview(id, ownRemoval = false) {
        const review = reviews.get(id);
        if (!review) return;
        const state = draftStates.get(id);
        const workspace = review.summary.workspace;
        let preserved = false;
        if (workspace && state) {
            const result = ownRemoval ? { present: false, stored: true } : preserveRemovedDraft(state, id);
            preserved = result.present;
            if (!result.stored) {
                state.removed = true;
                review.removed = true;
                review.summary.status = 'orphaned';
                renderTabBar();
                showRemovedReview(id);
                if (id !== activeReviewId) {
                    showNotice('removed', 'A workspace was removed. Its draft could not be stored; open its tab and copy the draft.', true);
                }
                return;
            }
            state.removed = true;
            if (ownRemoval) {
                try { localStorage.removeItem(state.storageKey); } catch (e) {}
            }
        }
        const wasActive = id === activeReviewId;
        reviews.delete(id);
        commentsByReview.delete(id);
        overallByReview.delete(id);
        draftStates.delete(id);
        if (wasActive) {
            activeReviewId = null;
            reviewData = null;
            activeCommentForm = null;
            document.getElementById('workspace-notices')?.remove();
            const next = reviews.keys().next().value;
            if (next) switchTab(next);
            else renderEmptyState();
        } else {
            renderTabBar();
        }
        if (workspace && !ownRemoval) {
            showNotice('removed', preserved
                ? 'A workspace was removed. Its draft remains on this device and can be recovered if the workspace is reopened.'
                : 'A workspace was removed.', true);
        }
    }

    async function switchTab(reviewId) {
        if (draftStates.get(activeReviewId)?.submitting) return;
        // Save the outgoing tab's comments and overall-text into per-review state
        if (activeReviewId !== null && reviewData) {
            if (activeCommentForm) activeCommentForm.row.querySelector('.btn-save').click();
            saveDraft();
            commentsByReview.set(activeReviewId, comments);
            const overallEl = document.getElementById('overall-comment');
            if (overallEl) overallByReview.set(activeReviewId, overallEl.value);
        }
        const previousId = activeReviewId;
        const previousReview = reviews.get(previousId);
        if (previousReview?.deferredDraft) retryDeferredDraftSync(previousId, previousReview);
        activeCommentForm = null;

        activeReviewId = reviewId;
        updateAvailable = false;
        updateDismissed = false;
        document.querySelector('[data-kind="update"]')?.remove();
        document.querySelector('[data-kind="draft-sync"]')?.remove();
        selectedCommitSha = null;
        commitDiffFiles = null;
        const review = reviews.get(reviewId);
        if (!review) {
            renderEmptyState();
            return;
        }
        if (!review.fullData) {
            reviewData = null;
            activeCommentForm = null;
            document.getElementById('app').textContent = 'Loading review...';
            renderTabBar();
            let resp;
            try {
                resp = await fetch('/api/queue/' + reviewId);
            } catch (err) {
                if (activeReviewId !== reviewId) return;
                document.getElementById('app').textContent = 'Could not load review.';
                showNotice('load-error', 'Could not load this review. Try again.', true);
                return;
            }
            if (activeReviewId !== reviewId) return;
            if (!resp.ok) {
                document.getElementById('app').textContent = 'Could not load review.';
                if (resp.status === 404) {
                    removeReview(reviewId);
                    return;
                }
                showNotice('load-error', 'Could not load this review. You can retry or remove its workspace.', true);
                renderTabBar();
                return;
            }
            review.fullData = await resp.json();
        }
        if (activeReviewId !== reviewId) return;
        reviewData = review.fullData;
        const state = draftState(reviewId, reviewData);
        const draft = loadDraft(reviewData);
        comments = commentsByReview.get(reviewId) || draft.comments;
        ticks = draft.ticks;
        render();
        const overallEl = document.getElementById('overall-comment');
        if (overallEl) {
            overallEl.value = overallByReview.has(reviewId) ? overallByReview.get(reviewId) : draft.overall;
        }
        restoreSubmittedNotice();
        if (state.removed) {
            showRemovedReview(reviewId);
        } else {
            if (review.updated) markReviewUpdated(reviewId);
            if (state.conflict) draftConflict(reviewId, state);
            else if (reviewData.snapshot_id && (state.unsynced || !equalDraftValue(state.localDraft, state.serverDraft))) saveDraft();
            if (review.syncAfterLoad) {
                review.syncAfterLoad = false;
                syncReviewData(reviewId, review);
            }
            if (review.draftHint) runDraftSync(reviewId, review);
            checkUpdates();
        }
    }

    function renderEmptyState() {
        const app = document.getElementById('app');
        app.innerHTML = '';
        if (mode === 'daemon') renderTabBar();
        reviewData = null;
        const empty = document.createElement('div');
        empty.id = 'empty-state';
        empty.textContent = 'Waiting for reviews...';
        app.appendChild(empty);
    }

    // --- SSE ---

    function scheduleDraftSync(id, review, snapshotId, draftVersion) {
        if (review.removed) return;
        const valid = typeof snapshotId === 'string' && Number.isSafeInteger(draftVersion);
        const next = valid ? { snapshotId, draftVersion } : { force: true };
        const current = review.draftHint;
        if (!current) {
            review.draftHint = next;
        } else if (current.force || next.force || current.snapshotId !== next.snapshotId) {
            review.draftHint = { force: true };
        } else if (next.draftVersion > current.draftVersion) {
            review.draftHint = next;
        }
        if (review.fullData) runDraftSync(id, review);
    }

    async function runDraftSync(id, review) {
        if (review.draftHintRunning || !review.fullData) return;
        review.draftHintRunning = true;
        try {
            while (review.draftHint && getOpenReview(id) === review && !review.removed) {
                const hint = review.draftHint;
                review.draftHint = null;
                const state = draftStates.get(id);
                if (state) {
                    while (true) {
                        const pending = state.queue;
                        try { await pending; } catch (err) {}
                        if (pending === state.queue) break;
                    }
                }
                if (getOpenReview(id) !== review || review.removed || state?.removed) return;
                if (state?.refreshing || state?.submitting) {
                    review.syncAfterOperation = true;
                    continue;
                }
                if (state?.conflict) continue;
                if (!hint.force && review.fullData.snapshot_id === hint.snapshotId) {
                    if (state && hint.draftVersion <= state.serverDraftVersion) continue;
                    if (review.deferredDraft && id === activeReviewId && editingDraft()) continue;
                }
                await syncReviewData(id, review);
            }
        } finally {
            review.draftHintRunning = false;
            if (review.draftHint && getOpenReview(id) === review && review.fullData) runDraftSync(id, review);
        }
    }

    async function syncReviewQueue() {
        if (queueSyncRunning) {
            queueSyncAgain = true;
            return;
        }
        queueSyncRunning = true;
        try {
            do {
                queueSyncAgain = false;
                const version = queueEventVersion;
                const response = await fetch('/api/queue');
                if (!response.ok) return;
                const summaries = await response.json();
                if (version !== queueEventVersion) {
                    queueSyncAgain = true;
                    continue;
                }
                const ids = new Set(summaries.map(summary => summary.id));
                for (const [id, review] of reviews) {
                    if (!ids.has(id) && !review.removed) removeReview(id);
                }
                for (const summary of summaries) {
                    const review = reviews.get(summary.id);
                    if (!review) reviews.set(summary.id, { summary, fullData: null });
                    else if (!review.removed) {
                        if (review.fullData && !equalDraftValue(
                                review.fullData.decision || null, summary.decision || null)) {
                            review.queueDecisionSync = true;
                        }
                        review.summary = summary;
                    }
                }
                renderTabBar();
                if (activeReviewId === null && reviews.size) {
                    switchTab(reviews.keys().next().value);
                }
                await Promise.all(Array.from(reviews, async ([id, review]) => {
                    if (review.removed) return;
                    if (review.summary.workspace) {
                        try {
                            const status = await fetch('/api/queue/' + encodeURIComponent(id) + '/status');
                            if (status.status === 404 && reviews.get(id) === review) {
                                removeReview(id, removingWorkspaces.has(id));
                                return;
                            }
                            if (status.ok && reviews.get(id) === review) {
                                const data = await status.json();
                                if (reviews.get(id) === review) {
                                    scheduleDraftSync(id, review, data.snapshot_id, data.draft_version);
                                }
                            }
                        } catch (err) {}
                    }
                    if (reviews.get(id) === review && review.fullData && review.queueDecisionSync) {
                        review.queueDecisionSync = false;
                        await syncReviewData(id, review);
                    }
                }));
            } while (queueSyncAgain);
        } catch (err) {
        } finally {
            queueSyncRunning = false;
            if (queueSyncAgain) {
                queueSyncAgain = false;
                syncReviewQueue();
            }
        }
    }
    function editingDraft() {
        return Boolean(activeCommentForm || document.activeElement?.matches(
            '#app textarea, #app input:not([type="checkbox"]):not([type="radio"])'));
    }

    function retryDeferredDraftSync(id, review) {
        setTimeout(() => {
            if (!review.deferredDraft || getOpenReview(id) !== review) return;
            if (id === activeReviewId && editingDraft()) return;
            syncReviewData(id, review);
        }, 0);
    }

    document.addEventListener('focusout', () => {
        const review = getOpenReview(activeReviewId);
        if (review?.deferredDraft) retryDeferredDraftSync(activeReviewId, review);
    });

    function updateDraftView(previous, draft) {
        const rows = document.querySelectorAll('.diff-line[data-file][data-line]');
        let anchor = null;
        for (const row of rows) {
            const rect = row.getBoundingClientRect();
            if (rect.bottom > 0 && rect.top < window.innerHeight) {
                anchor = { row, top: rect.top };
                break;
            }
        }
        for (const row of rows) {
            const key = commentKey(row.dataset.file, Number(row.dataset.line));
            const comment = comments.get(key);
            const next = row.nextElementSibling;
            const existing = next?.classList.contains('comment-row') ? next : null;
            if (existing && (!comment || existing.dataset.commentKey !== key)) existing.remove();
            if (comment) {
                if (!existing || !existing.isConnected || existing.dataset.commentKey !== key) {
                    row.after(renderExistingComment(key));
                } else if (existing.querySelector('.comment-body')?.textContent !== comment.body) {
                    existing.querySelector('.comment-body').textContent = comment.body;
                }
            }
            const cell = row.querySelectorAll('.line-no')[1];
            if (!cell) continue;
            const badge = cell.querySelector('.line-comment-badge');
            if (!comment && badge) badge.remove();
            else if (comment && !badge && cell.textContent.trim()) {
                const marker = document.createElement('span');
                marker.className = 'line-comment-badge';
                cell.appendChild(marker);
            }
        }
        document.querySelectorAll('.hunk-check input[data-hunk-id]').forEach(input => {
            input.checked = Boolean(ticks[input.dataset.hunkId]);
        });
        const overall = document.getElementById('overall-comment');
        if (overall) overall.value = draft.overall;
        const descriptionComments = value => (value.comments || []).filter(comment =>
            comment.section === 'pr_description');
        if (previous.descriptionComment !== reviewData.draft.descriptionComment ||
                !equalDraftValue(descriptionComments(previous), descriptionComments(reviewData.draft))) {
            const section = document.getElementById('pr-description');
            if (section) {
                section.querySelectorAll(':scope > #pr-description-comment, :scope > .btn-save, :scope > .btn-cancel')
                    .forEach(control => control.remove());
                section.appendChild(renderDescriptionCommentControls());
            }
        }
        updateSavedComments();
        updateCommentCount();
        updateProgress();
        if (anchor?.row.isConnected) {
            const delta = anchor.row.getBoundingClientRect().top - anchor.top;
            if (delta) window.scrollBy(0, delta);
        }
    }

    function adoptRemoteDraft(id, review, state, latest) {
        const data = review.fullData;
        const previous = state.serverDraft;
        const changed = !equalDraftValue(latest.draft, state.serverDraft);
        if (changed && id === activeReviewId && editingDraft()) {
            review.deferredDraft = true;
            showNotice('draft-sync', 'The draft changed in another browser. It will update when you leave the editor.', true);
            return;
        }
        review.deferredDraft = false;
        state.serverDraft = latest.draft;
        state.serverDraftVersion = latest.draft_version;
        state.localDraft = latest.draft;
        data.draft = latest.draft;
        data.draft_version = latest.draft_version;
        data.decision = latest.decision;
        data.decision_revision = latest.decision_revision;
        state.baseReview = snapshotReview(data);
        if (changed) {
            const draft = loadDraft(data);
            commentsByReview.set(id, draft.comments);
            overallByReview.set(id, draft.overall);
            if (id === activeReviewId) {
                comments = draft.comments;
                ticks = draft.ticks;
                updateDraftView(previous, draft);
            }
        }
        if (id === activeReviewId) {
            document.querySelector('[data-kind="draft-sync"]')?.remove();
            restoreSubmittedNotice();
        }
    }


    async function syncReviewData(id, review) {
        if (!review.fullData) {
            review.syncAfterLoad = true;
            return;
        }
        if (review.syncRunning) {
            review.syncAgain = true;
            return;
        }
        review.syncRunning = true;
        try {
            do {
                review.syncAgain = false;
                await syncReviewDataOnce(id, review);
            } while (review.syncAgain && getOpenReview(id) === review);
        } finally {
            review.syncRunning = false;
        }
    }

    function syncBlocked(id, review, state, observedReview) {
        if (state?.removed || getOpenReview(id) !== review || review.fullData !== observedReview) return true;
        if (state?.refreshing || state?.submitting) {
            review.syncAfterOperation = true;
            return true;
        }
        return false;
    }

    async function syncReviewDataOnce(id, review) {
        if (!review.fullData || review.removed) return;
        const observedReview = review.fullData;
        const snapshot = observedReview.snapshot_id;
        const state = draftStates.get(id);
        try {
            while (true) {
                if (syncBlocked(id, review, state, observedReview)) return;
                const pending = state?.queue;
                if (pending) {
                    try { await pending; } catch (err) {}
                    if (pending !== state.queue) continue;
                }
                if (syncBlocked(id, review, state, observedReview)) return;
                const url = mode === 'daemon' ? '/api/queue/' + encodeURIComponent(id) : '/api/review';
                const response = await fetch(url);
                if (syncBlocked(id, review, state, observedReview)) return;
                if (state && pending !== state.queue) continue;
                if (response.status === 404 && review.summary.workspace) {
                    if (mode === 'daemon') removeReview(id, removingWorkspaces.has(id));
                    else removeStandaloneReview();
                    return;
                }
                if (!response.ok) return;
                const latest = await response.json();
                if (syncBlocked(id, review, state, observedReview)) return;
                if (state && pending !== state.queue) continue;
                if (latest.snapshot_id === snapshot && state &&
                        Number.isSafeInteger(latest.draft_version) &&
                        latest.draft_version < state.serverDraftVersion) return;
                if (latest.snapshot_id === snapshot) {
                    observedReview.decision = latest.decision;
                    observedReview.decision_revision = latest.decision_revision;
                    if (id === activeReviewId) restoreSubmittedNotice();
                }
                if (latest.snapshot_id !== snapshot) {
                    markReviewUpdated(id);
                } else if (snapshot && state && !state.conflict &&
                        (latest.draft_version !== state.serverDraftVersion ||
                            !equalDraftValue(latest.draft, state.serverDraft))) {
                    if (!state.unsynced && !state.pendingSaves &&
                            equalDraftValue(state.localDraft, state.serverDraft)) {
                        adoptRemoteDraft(id, review, state, latest);
                    } else {
                        draftConflict(id, state);
                    }
                }
                return;
            }
        } catch (err) {}
    }

    function connectSSE() {
        if (eventSource) return;
        eventSource = new EventSource('/api/events');
        eventSource.onopen = () => { syncReviewQueue(); };

        async function handleReviewEvent(e) {
            queueEventVersion++;
            const data = JSON.parse(e.data);
            let review = reviews.get(data.id);
            if (!review) {
                if (!data.summary) return;
                review = { summary: data.summary, fullData: null };
                reviews.set(data.id, review);
            } else if (data.summary) {
                review.summary = data.summary;
            }
            if (review.fullData && data.summary?.workspace &&
                    data.summary.status === 'pending' && !data.summary.decision) {
                review.fullData.decision = null;
                review.fullData.decision_revision = null;
                if (data.id === activeReviewId) restoreSubmittedNotice();
            }
            renderTabBar();
            if (e.type === 'review_added' && activeReviewId === null) {
                await switchTab(data.id);
                return;
            }
            await syncReviewData(data.id, review);
        }

        eventSource.addEventListener('review_added', handleReviewEvent);
        eventSource.addEventListener('review_updated', handleReviewEvent);
        eventSource.addEventListener('draft_updated', function (e) {
            const data = JSON.parse(e.data);
            const review = reviews.get(data.id);
            if (review) scheduleDraftSync(data.id, review, data.snapshot_id, data.draft_version);
        });

        eventSource.addEventListener('review_decided', function (e) {
            queueEventVersion++;
            const data = JSON.parse(e.data);
            const review = reviews.get(data.id);
            if (review) {
                review.summary.status = 'decided';
                review.summary.decision = data.decision;
                renderTabBar();
                syncReviewData(data.id, review);
            }
        });

        eventSource.addEventListener('review_orphaned', function (e) {
            queueEventVersion++;
            const data = JSON.parse(e.data);
            const review = reviews.get(data.id);
            if (review) {
                review.summary.status = 'orphaned';
                renderTabBar();
            }
        });

        eventSource.addEventListener('review_removed', function (e) {
            queueEventVersion++;
            const data = JSON.parse(e.data);
            removeReview(data.id, removingWorkspaces.has(data.id));
        });

        eventSource.onerror = function () {
            queueEventVersion++;
            // Auto-reconnects by default; if it gives up, recreate after backoff.
            if (eventSource && eventSource.readyState === EventSource.CLOSED) {
                eventSource = null;
                setTimeout(connectSSE, 3000);
            }
        };
    }

    // --- Init ---

    async function init() {
        try {
            const queueResp = await fetch('/api/queue');
            if (queueResp.ok) {
                mode = 'daemon';
                const summaries = await queueResp.json();
                for (const s of summaries) {
                    reviews.set(s.id, { summary: s, fullData: null });
                }
                connectSSE();
                if (summaries.length > 0) {
                    await switchTab(summaries[0].id);
                } else {
                    renderEmptyState();
                }
            } else {
                await initStandalone();
            }
        } catch (err) {
            // Network error: try standalone fallback
            await initStandalone();
        }
        registerSW();
        setInterval(checkUpdates, 5000);
    }

    async function initStandalone() {
        mode = 'standalone';
        try {
            const res = await fetch('/api/review');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            reviewData = await res.json();
            standaloneReview = { fullData: reviewData, summary: { workspace: true } };
            const state = draftState(null, reviewData);
            const draft = loadDraft(reviewData);
            comments = draft.comments;
            ticks = draft.ticks;
            render();
            const overall = document.getElementById('overall-comment');
            if (overall) {
                overall.value = draft.overall;
            }
            restoreSubmittedNotice();
            if (state.conflict) draftConflict(null, state);
            else if (reviewData.snapshot_id && (state.unsynced || !equalDraftValue(state.localDraft, state.serverDraft))) saveDraft();
            checkUpdates();
        } catch (err) {
            document.getElementById('app').innerHTML =
                '<div id="loading"><div class="loading-text">Failed to load review data: ' +
                esc(err.message) + '</div></div>';
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
