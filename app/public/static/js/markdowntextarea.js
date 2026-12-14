// @author rubenwardy
// @license magnet:?xt=urn:btih:1f739d935676111cfff4b4693e3816e664797050&dn=gpl-3.0.txt GPL-v3-or-Later

"use strict";

document.querySelectorAll("textarea.markdown").forEach((element) => {
	async function render(plainText, preview) {
		const response = await fetch(new Request("/api/markdown/", {
			method: "POST",
			credentials: "same-origin",
			body: plainText,
			headers: {
				"Accept": "text/html; charset=UTF-8",
			},
		}));

		preview.innerHTML = await response.text();
	}

	let timeout_id = null;
	element.easy_mde = new EasyMDE({
		element: element,
		hideIcons: ["image"],
		showIcons: ["code", "table"],
		forceSync: true,
		toolbar: [
			"bold",
			"italic",
			"heading",
			"|",
			"code",
			"quote",
			"unordered-list",
			"ordered-list",
			"|",
			"link",
			"table",
			"|",
			"preview",
			"side-by-side",
			"fullscreen",
			"|",
			"guide",
		],
		previewRender: (plainText, preview) => {
			if (timeout_id) {
				clearTimeout(timeout_id);
			}

			timeout_id = setTimeout(() => {
				render(plainText, preview).catch(console.error);
				timeout_id = null;
			}, 500);

			return preview.innerHTML;
		}
	});

	// Ctrl+enter to submit and prevent double submission
	if (element.getAttribute("data-enter-submit")) {
		const form = element.form;
		if (form && !form.dataset.submitGuard) {
			form.dataset.submitGuard = "1";
			const submitButtons = form.querySelectorAll('button[type="submit"], input[type="submit"]');
			form.addEventListener("submit", (e) => {
				if (form.dataset.submitting === "1") {
					e.preventDefault();
					return;
				}
				form.dataset.submitting = "1";
				submitButtons.forEach((btn) => {
					btn.disabled = true;
				});
			});
			window.addEventListener("pageshow", (e) => {
				if (e.persisted) {
					delete form.dataset.submitting;
					submitButtons.forEach((btn) => {
						btn.disabled = false;
					});
				}
			});
		}

		element.easy_mde.codemirror.on("keyup", (mirror, e) => {
			if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
				e.preventDefault();
				if (!form) {
					return;
				}
				if (form.requestSubmit) {
					form.requestSubmit();
				} else if (form.dataset.submitting !== "1") {
					form.dataset.submitting = "1";
					form.submit();
				}
			}
		});
	}
})
