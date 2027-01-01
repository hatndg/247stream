/* Lightweight vanilla JS for Push In/Out modals, confirm popups, toast dismiss & copy */
(function () {
  function closeModal(backdrop) {
    if (!backdrop || backdrop.hidden || backdrop.classList.contains("is-closing")) return;
    backdrop.classList.add("is-closing");
    setTimeout(function () {
      backdrop.hidden = true;
      backdrop.classList.remove("is-closing");
    }, 170);
  }

  function openModal(id) {
    var backdrop = document.getElementById(id);
    if (!backdrop) return;
    backdrop.classList.remove("is-closing");
    backdrop.hidden = false;
    var first = backdrop.querySelector("input, textarea, button[data-focus]");
    if (first) setTimeout(function () { first.focus(); }, 60);
  }

  window.altareOpenModal = openModal;
  window.altareCloseModal = closeModal;

  // Wire [data-modal-open] & [data-modal-close]
  document.addEventListener("click", function (e) {
    var opener = e.target.closest("[data-modal-open]");
    if (opener) {
      e.preventDefault();
      openModal(opener.getAttribute("data-modal-open"));
      return;
    }

    var closer = e.target.closest("[data-modal-close]");
    if (closer) {
      e.preventDefault();
      closeModal(closer.closest(".modal-backdrop"));
      return;
    }

    if (e.target.classList && e.target.classList.contains("modal-backdrop")) {
      closeModal(e.target);
      return;
    }

    // Toast dismiss with push-out
    var dismiss = e.target.closest(".alert-close");
    if (dismiss) {
      var box = dismiss.closest(".alert");
      if (box && !box.classList.contains("is-leaving")) {
        box.classList.add("is-leaving");
        setTimeout(function () { box.remove(); }, 190);
      }
      return;
    }

    // 1-click Copy button
    var copyBtn = e.target.closest("[data-copy]");
    if (copyBtn) {
      e.preventDefault();
      var val = copyBtn.getAttribute("data-copy") || "";
      var orig = copyBtn.textContent;
      var done = function () {
        copyBtn.textContent = "Copied";
        setTimeout(function () { copyBtn.textContent = orig; }, 1200);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(val).then(done).catch(done);
      } else {
        var ta = document.createElement("textarea");
        ta.value = val;
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); } catch (_) {}
        ta.remove();
        done();
      }
      return;
    }

    // Confirm popup replacing native browser confirm()
    var confirmEl = e.target.closest("[data-confirm]");
    if (confirmEl) {
      e.preventDefault();
      showConfirmPopup(confirmEl);
    }
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      var open = document.querySelectorAll(".modal-backdrop:not([hidden])");
      if (open.length) closeModal(open[open.length - 1]);
    }
  });

  // Auto-dismiss floating toasts with push-out after 5.5s
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".toast-stack .alert").forEach(function (el, idx) {
      setTimeout(function () {
        if (el.isConnected && !el.classList.contains("is-leaving")) {
          el.classList.add("is-leaving");
          setTimeout(function () { el.remove(); }, 190);
        }
      }, 5500 + idx * 600);
    });
  });

  var confirmBackdrop = null;
  var pendingAction = null;

  function ensureConfirmModal() {
    if (confirmBackdrop) return confirmBackdrop;
    confirmBackdrop = document.createElement("div");
    confirmBackdrop.className = "modal-backdrop";
    confirmBackdrop.id = "altare-confirm-modal";
    confirmBackdrop.hidden = true;
    confirmBackdrop.innerHTML =
      '<div class="modal-shell modal-shell-sm" role="dialog" aria-modal="true">' +
      '  <div class="modal-card">' +
      '    <div class="modal-header">' +
      '      <span class="modal-title" id="acm-title">Confirm Action</span>' +
      '      <button type="button" class="alert-close" data-modal-close aria-label="Close">&times;</button>' +
      '    </div>' +
      '    <div class="modal-body" id="acm-body"></div>' +
      '    <div class="modal-footer">' +
      '      <button type="button" class="btn btn-secondary" data-modal-close>Cancel</button>' +
      '      <button type="button" class="btn btn-danger" id="acm-ok" data-focus>Confirm</button>' +
      '    </div>' +
      '  </div>' +
      '</div>';
    document.body.appendChild(confirmBackdrop);

    confirmBackdrop.querySelector("#acm-ok").addEventListener("click", function () {
      var act = pendingAction;
      pendingAction = null;
      closeModal(confirmBackdrop);
      if (act) setTimeout(act, 90);
    });
    return confirmBackdrop;
  }

  function showConfirmPopup(el) {
    var modal = ensureConfirmModal();
    modal.querySelector("#acm-title").textContent = el.getAttribute("data-confirm-title") || "Confirm Action";
    modal.querySelector("#acm-body").textContent = el.getAttribute("data-confirm") || "Are you sure?";
    var okBtn = modal.querySelector("#acm-ok");
    okBtn.textContent = el.getAttribute("data-confirm-ok") || "Confirm";
    if (el.getAttribute("data-confirm-tone") === "accent") {
      okBtn.className = "btn btn-accent";
    } else {
      okBtn.className = "btn btn-danger";
    }

    if (el.tagName === "A" && el.getAttribute("href")) {
      var href = el.getAttribute("href");
      pendingAction = function () { window.location.href = href; };
    } else if (el.form) {
      if (el.form.reportValidity && !el.form.reportValidity()) return;
      var form = el.form;
      pendingAction = function () { form.submit(); };
    } else {
      pendingAction = null;
    }
    openModal("altare-confirm-modal");
  }
})();
