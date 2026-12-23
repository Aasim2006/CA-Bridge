document.addEventListener("DOMContentLoaded", () => {
    initLiveClock();
    initFlashDismiss();
    initModals();
    initConfirmButtons();
    initClickableRows();
    initStatusSelectors();
    initDocumentSelectors();
    initCopyAndDownloadButtons();
    initUploadPreviews();
    initBulkDelete();
    initPasswordValidation();
    initPasswordToggles();
});

function initLiveClock() {
    const clockEl = document.getElementById("live-clock");
    if (!clockEl) return;

    const formatNow = () => {
        const now = new Date();
        const datePart = now.toLocaleDateString("en-IN", {
            day: "2-digit",
            month: "short",
            year: "numeric",
        });
        const timePart = now.toLocaleTimeString("en-IN", {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hour12: true,
        });
        clockEl.textContent = `${datePart} • ${timePart}`;
    };

    formatNow();
    setInterval(formatNow, 1000);
}

function initFlashDismiss() {
    document.querySelectorAll(".flash-close").forEach((btn) => {
        btn.addEventListener("click", () => {
            const alert = btn.closest(".flash-alert");
            if (alert) alert.remove();
        });
    });
}

function initModals() {
    document.querySelectorAll("[data-modal-open]").forEach((trigger) => {
        trigger.addEventListener("click", () => {
            const targetId = trigger.getAttribute("data-modal-open");
            const modal = document.getElementById(targetId);
            if (!modal) return;
            modal.hidden = false;
            modal.setAttribute("aria-hidden", "false");
            const firstInput = modal.querySelector("input, select, textarea");
            if (firstInput) firstInput.focus();
        });
    });

    const closeModal = (modal) => {
        if (!modal) return;
        modal.hidden = true;
        modal.setAttribute("aria-hidden", "true");
    };

    document.querySelectorAll("[data-modal-close]").forEach((el) => {
        el.addEventListener("click", () => {
            closeModal(el.closest(".modal"));
        });
    });

    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
            document.querySelectorAll(".modal:not([hidden])").forEach(closeModal);
        }
    });
}

function initConfirmButtons() {
    document.querySelectorAll("[data-confirm]").forEach((btn) => {
        btn.addEventListener("click", (event) => {
            const message = btn.getAttribute("data-confirm");
            if (message && !window.confirm(message)) {
                event.preventDefault();
            }
        });
    });
}

function initClickableRows() {
    document.querySelectorAll(".clickable-row[data-href]").forEach((row) => {
        row.addEventListener("click", (event) => {
            if (event.target.closest("a, button, select, input, form, label")) {
                return;
            }
            const href = row.getAttribute("data-href");
            if (href) {
                window.location.href = href;
            }
        });
    });
}

async function postJsonWithFallback(url, payload, selectEl, successMessage) {
    const csrfMeta = document.querySelector('meta[name="csrf-token"]');
    const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";
    try {
        const response = await fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRFToken": csrfToken,
            },
            body: JSON.stringify(payload),
        });
        if (!response.ok) {
            let errData = null;
            try {
                errData = await response.json();
            } catch (_) {
                errData = null;
            }
            if (response.status === 400 && errData && errData.csrf_expired) {
                showToast(errData.error || "Security token expired. Reloading page...");
                setTimeout(() => window.location.reload(), 900);
                return;
            }
            throw new Error("Request failed");
        }
        showToast(successMessage);
    } catch (err) {
        const form = selectEl.closest("form");
        if (form) form.submit();
    }
}

function initStatusSelectors() {
    document.querySelectorAll(".status-select").forEach((select) => {
        select.addEventListener("change", () => {
            const clientId = select.getAttribute("data-client-id");
            const source = select.getAttribute("data-source") || "";
            const newStatus = select.value;

            select.classList.remove(
                "status-in-progress",
                "status-needs-review",
                "status-completed"
            );
            select.classList.add(`status-${newStatus.toLowerCase().replace(/\s+/g, "-")}`);

            postJsonWithFallback(
                `/clients/${clientId}/status`,
                { status: newStatus, source },
                select,
                `Status updated to ${newStatus}`
            );
        });
    });
}

function initDocumentSelectors() {
    const markRowDirty = (el) => {
        const row = el.closest("tr");
        if (!row) return;
        const saveBtn = row.querySelector(".doc-save-btn");
        if (saveBtn) {
            saveBtn.classList.add("btn-unsaved");
            saveBtn.textContent = "Save*";
        }
    };

    document.querySelectorAll(".workspace-table .table-input, .workspace-table .doc-category-select").forEach((el) => {
        el.addEventListener("input", () => markRowDirty(el));
        el.addEventListener("change", () => markRowDirty(el));
    });

    document.querySelectorAll(".doc-status-select").forEach((select) => {
        select.addEventListener("change", () => {
            const newStatus = select.value;
            select.classList.remove(
                "doc-status-pending-review",
                "doc-status-verified",
                "doc-status-excluded"
            );
            select.classList.add(`doc-status-${newStatus.toLowerCase().replace(/\s+/g, "-")}`);
            markRowDirty(select);
        });
    });
}

function showToast(message) {
    const existing = document.querySelector(".toast-indicator");
    if (existing) existing.remove();

    const toast = document.createElement("div");
    toast.className = "toast-indicator";
    toast.textContent = message;
    document.body.appendChild(toast);

    setTimeout(() => {
        toast.remove();
    }, 2400);
}

function initCopyAndDownloadButtons() {
    const copyString = async (text) => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
        } else {
            const temp = document.createElement("textarea");
            temp.value = text;
            document.body.appendChild(temp);
            temp.select();
            document.execCommand("copy");
            temp.remove();
        }
        showToast("Copied to clipboard");
    };

    document.querySelectorAll("[data-copy-target]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const target = document.getElementById(btn.getAttribute("data-copy-target"));
            if (target) copyString(target.value || target.textContent || "");
        });
    });

    document.querySelectorAll("[data-copy-text]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const text = btn.getAttribute("data-copy-text");
            if (text) copyString(text);
        });
    });

    document.querySelectorAll("[data-download-target]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const target = document.getElementById(btn.getAttribute("data-download-target"));
            if (!target) return;
            const filename = btn.getAttribute("data-download-name") || "followup_note.txt";
            const blob = new Blob([target.value || target.textContent || ""], { type: "text/plain;charset=utf-8" });
            const url = URL.createObjectURL(blob);
            const anchor = document.createElement("a");
            anchor.href = url;
            anchor.download = filename;
            document.body.appendChild(anchor);
            anchor.click();
            anchor.remove();
            URL.revokeObjectURL(url);
        });
    });
}

function formatBytes(bytes) {
    if (!bytes || bytes < 1024) return `${bytes || 0} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function initUploadPreviews() {
    const MAX_FILE_BYTES = 5 * 1024 * 1024;
    const ALLOWED_EXTS = new Set(["pdf", "jpg", "jpeg", "png"]);

    const getFileIssue = (file) => {
        const ext = (file.name.split(".").pop() || "").toLowerCase();
        if (!file.name.includes(".") || !ALLOWED_EXTS.has(ext)) {
            return "Unsupported type (PDF, JPG, JPEG, PNG only)";
        }
        if (file.size > MAX_FILE_BYTES) {
            return "Exceeds 5 MB per-file limit";
        }
        return "";
    };

    document.querySelectorAll("[data-upload-form]").forEach((form) => {
        const input = form.querySelector("[data-upload-input]");
        const previewBox = form.querySelector("[data-upload-preview]");
        const listEl = form.querySelector("[data-upload-list]");
        const summaryEl = form.querySelector("[data-upload-summary]");
        const clearBtn = form.querySelector("[data-upload-clear]");
        const submitBtn = form.querySelector("[data-upload-submit]");
        if (!input || !previewBox || !listEl || !summaryEl) return;

        let buffer = new DataTransfer();

        const renderFiles = () => {
            const files = Array.from(buffer.files);
            listEl.innerHTML = "";
            if (files.length === 0) {
                previewBox.hidden = true;
                if (submitBtn) submitBtn.disabled = true;
                return;
            }

            previewBox.hidden = false;
            const totalSize = files.reduce((acc, f) => acc + f.size, 0);
            const invalidCount = files.filter((f) => Boolean(getFileIssue(f))).length;
            if (submitBtn) submitBtn.disabled = invalidCount > 0;

            summaryEl.textContent = invalidCount > 0
                ? `${files.length} file${files.length === 1 ? "" : "s"} selected (${invalidCount} invalid — remove before uploading)`
                : `${files.length} file${files.length === 1 ? "" : "s"} ready to upload (${formatBytes(totalSize)})`;

            files.forEach((file, index) => {
                const issue = getFileIssue(file);
                const li = document.createElement("li");
                li.className = "upload-preview-item";

                const info = document.createElement("span");
                info.className = "upload-preview-name";
                info.textContent = issue
                    ? `${file.name} (${formatBytes(file.size)}) — ${issue}`
                    : `${file.name} (${formatBytes(file.size)})`;
                if (issue) {
                    info.style.color = "var(--danger)";
                }

                const removeBtn = document.createElement("button");
                removeBtn.type = "button";
                removeBtn.className = "btn btn-danger-ghost btn-sm";
                removeBtn.textContent = "Remove";
                removeBtn.addEventListener("click", () => {
                    const next = new DataTransfer();
                    Array.from(buffer.files).forEach((f, idx) => {
                        if (idx !== index) next.items.add(f);
                    });
                    buffer = next;
                    input.files = buffer.files;
                    renderFiles();
                });

                li.appendChild(info);
                li.appendChild(removeBtn);
                listEl.appendChild(li);
            });
        };

        input.addEventListener("change", () => {
            const next = new DataTransfer();
            Array.from(input.files).forEach((file) => next.items.add(file));
            buffer = next;
            input.files = buffer.files;
            renderFiles();
        });

        if (clearBtn) {
            clearBtn.addEventListener("click", () => {
                buffer = new DataTransfer();
                input.files = buffer.files;
                renderFiles();
            });
        }

        form.addEventListener("submit", (event) => {
            const count = buffer.files.length;
            if (count === 0) {
                event.preventDefault();
                showToast("Select at least one file first");
                return;
            }
            const badFile = Array.from(buffer.files).find((f) => Boolean(getFileIssue(f)));
            if (badFile) {
                event.preventDefault();
                showToast(`${badFile.name}: ${getFileIssue(badFile)}`);
                return;
            }
            const names = Array.from(buffer.files).map((f) => f.name).slice(0, 5).join(", ");
            const suffix = count > 5 ? ` and ${count - 5} more` : "";
            const ok = window.confirm(
                `Confirm & Upload ${count} file${count === 1 ? "" : "s"}?\n\n${names}${suffix}`
            );
            if (!ok) {
                event.preventDefault();
            }
        });

        renderFiles();
    });
}

function initBulkDelete() {
    const selectAll = document.getElementById("selectAllDocs");
    const bulkForm = document.getElementById("bulk-delete-form");
    const deleteBtn = document.getElementById("delete-selected-btn");
    const countLabel = document.getElementById("selected-count-label");
    const checkboxes = Array.from(document.querySelectorAll(".doc-select-checkbox"));

    if (!bulkForm || !deleteBtn || checkboxes.length === 0) return;

    const syncState = () => {
        const checkedCount = checkboxes.filter((cb) => cb.checked).length;
        const hasSelection = checkedCount > 0;
        deleteBtn.disabled = !hasSelection;
        deleteBtn.classList.toggle("btn-danger", hasSelection);
        deleteBtn.classList.toggle("btn-danger-ghost", !hasSelection);
        deleteBtn.textContent = hasSelection ? `Delete Selected (${checkedCount})` : "Delete Selected";
        if (countLabel) {
            countLabel.textContent = `${checkedCount} selected`;
        }
        if (selectAll) {
            selectAll.checked = hasSelection && checkedCount === checkboxes.length;
            selectAll.indeterminate = hasSelection && checkedCount < checkboxes.length;
        }
    };

    if (selectAll) {
        selectAll.addEventListener("change", () => {
            checkboxes.forEach((cb) => {
                cb.checked = selectAll.checked;
            });
            syncState();
        });
    }

    checkboxes.forEach((cb) => cb.addEventListener("change", syncState));

    bulkForm.addEventListener("submit", (event) => {
        const checkedCount = checkboxes.filter((cb) => cb.checked).length;
        if (checkedCount === 0) {
            event.preventDefault();
            return;
        }
        if (!window.confirm(`Delete ${checkedCount} selected file${checkedCount === 1 ? "" : "s"}? This cannot be undone.`)) {
            event.preventDefault();
        }
    });

    syncState();
}

function initPasswordValidation() {
    const checkPassword = (pw) => {
        const rules = {
            length: pw.length >= 6,
            upper: /[A-Z]/.test(pw),
            digit: /[0-9]/.test(pw),
        };
        const missing = [];
        if (!rules.length) missing.push("be at least 6 characters");
        if (!rules.upper) missing.push("include at least 1 capital letter");
        if (!rules.digit) missing.push("include at least 1 number");

        let error = "";
        if (missing.length === 1) {
            error = `Password must ${missing[0]}.`;
        } else if (missing.length > 1) {
            error = `Password must ${missing.slice(0, -1).join(", ")}, and ${missing[missing.length - 1]}.`;
        }
        return { rules, error };
    };

    document.querySelectorAll("[data-password-form]").forEach((form) => {
        const input = form.querySelector("[data-password-input]");
        const rulesList = form.querySelector("[data-password-rules]");
        const errorEl = form.querySelector("[data-password-error]");
        if (!input || !rulesList) return;

        const updateChecklist = () => {
            const { rules, error } = checkPassword(input.value);
            Object.entries(rules).forEach(([key, passed]) => {
                const li = rulesList.querySelector(`[data-rule="${key}"]`);
                if (!li) return;
                li.classList.toggle("rule-pass", passed);
                li.classList.toggle("rule-fail", !passed && input.value.length > 0);
            });
            if (errorEl && error === "") {
                errorEl.hidden = true;
                errorEl.textContent = "";
            }
            return error;
        };

        input.addEventListener("input", updateChecklist);

        form.addEventListener("submit", (event) => {
            const error = updateChecklist();
            if (error) {
                event.preventDefault();
                if (errorEl) {
                    errorEl.textContent = error;
                    errorEl.hidden = false;
                }
                input.focus();
            }
        });
    });
}

function initPasswordToggles() {
    document.querySelectorAll("[data-password-toggle]").forEach((btn) => {
        const targetId = btn.getAttribute("data-password-toggle");
        const input = targetId
            ? document.getElementById(targetId)
            : btn.closest(".password-input-wrap")?.querySelector("input");
        if (!input) return;

        const syncToggleUi = (isVisible) => {
            btn.setAttribute("aria-pressed", isVisible ? "true" : "false");
            btn.setAttribute("aria-label", isVisible ? "Hide password" : "Show password");
        };

        input.type = "password";
        syncToggleUi(false);

        btn.addEventListener("click", () => {
            const isVisible = input.type === "password";
            input.type = isVisible ? "text" : "password";
            syncToggleUi(isVisible);
        });
    });
}
