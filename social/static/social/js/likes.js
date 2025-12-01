(function () {
    function showToast(message) {
        if (!message) return;
        const existing = document.querySelector(".sd-toast");
        if (existing) existing.remove();
        const toast = document.createElement("div");
        toast.className = "sd-toast";
        toast.textContent = message;
        document.body.appendChild(toast);
        requestAnimationFrame(function () {
            toast.classList.add("visible");
        });
        setTimeout(function () {
            toast.classList.remove("visible");
            setTimeout(function () {
                if (toast.parentNode) {
                    toast.parentNode.removeChild(toast);
                }
            }, 200);
        }, 3200);
    }

    function handleJsonResponse(res, fallbackMessage) {
        return res.json().catch(function () {
            return {};
        }).then(function (data) {
            if (!res.ok) {
                showToast(data.message || fallbackMessage);
                throw new Error("Request failed");
            }
            return data;
        });
    }

    function wireEntryLike(form) {
        const button = form.querySelector("button[type='submit']");
        if (!button) return;

        form.addEventListener("submit", function (e) {
            e.preventDefault();
            if (button.disabled) return;

            const data = new FormData(form);
            fetch(form.action, {
                method: "POST",
                body: data,
                headers: { "X-Requested-With": "XMLHttpRequest" }
            }).then(function (res) {
                return handleJsonResponse(res, "This entry is not available to like.");
            }).then(function () {
                const label = document.querySelector(".entry-likes-count");
                if (label) {
                    const current = parseInt(label.dataset.count || "0", 10);
                    const next = current + 1;
                    label.dataset.count = String(next);
                    label.textContent = "Likes (" + next + ")";
                }

                button.textContent = "Liked";
                button.disabled = true;
            }).catch(function () {});
        });
    }

    function wireCommentLike(form) {
        const button = form.querySelector("button[type='submit']");
        if (!button) return;
        const commentId = form.dataset.commentId;

        form.addEventListener("submit", function (e) {
            e.preventDefault();
            if (button.disabled) return;

            const data = new FormData(form);
            fetch(form.action, {
                method: "POST",
                body: data,
                headers: { "X-Requested-With": "XMLHttpRequest" }
            }).then(function (res) {
                return handleJsonResponse(res, "This comment is not available to like.");
            }).then(function () {
                if (commentId) {
                    const selector = '.comment-likes-count[data-comment-id="' + commentId + '"]';
                    const label = document.querySelector(selector);
                    if (label) {
                        const current = parseInt(label.dataset.count || "0", 10);
                        const next = current + 1;
                        label.dataset.count = String(next);
                        label.textContent = "Likes: " + next;
                    }
                }

                button.textContent = "Liked";
                button.disabled = true;
            }).catch(function () {});
        });
    }

    function reinitCommentsSection() {
        const commentsSection = document.querySelector("section.comments");
        if (!commentsSection) return;

        // Re-wire comment likes
        commentsSection.querySelectorAll("form.js-like-comment-form").forEach(wireCommentLike);

        // Re-wire comment form
        const commentForm = commentsSection.querySelector("form.comment-form");
        if (commentForm) {
            wireCommentForm(commentForm);
        }
    }

    function wireCommentForm(form) {
        const textarea = form.querySelector("textarea[name='comment']");
        if (!textarea) return;

        form.addEventListener("submit", function (e) {
            e.preventDefault();
            const text = textarea.value.trim();
            if (!text) return;

            const data = new FormData(form);
            fetch(form.action, {
                method: "POST",
                body: data,
                headers: { "X-Requested-With": "XMLHttpRequest" }
            }).then(function (res) {
                return handleJsonResponse(res, "Unable to post this comment.");
            }).then(function () {
                return fetch(window.location.href, {
                    method: "GET",
                    headers: { "X-Requested-With": "XMLHttpRequest" }
                }).then(function (r) {
                    return r.text();
                }).then(function (html) {
                    const parser = new DOMParser();
                    const doc = parser.parseFromString(html, "text/html");
                    const newSection = doc.querySelector("section.comments");
                    const currentSection = document.querySelector("section.comments");
                    if (newSection && currentSection) {
                        currentSection.replaceWith(newSection);
                        reinitCommentsSection();
                    }
                    textarea.value = "";
                });
            }).catch(function () {});
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        // entry like
        document.querySelectorAll("form.js-like-entry-form").forEach(wireEntryLike);

        // initial comments wiring (likes + form)
        reinitCommentsSection();
    });
})();
