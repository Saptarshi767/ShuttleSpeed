(function () {
  "use strict";

  var body = document.body;

  // ---- mobile navigation drawer ----
  var navBtn = document.querySelector("[data-toggle-nav]");
  var nav = document.getElementById("nav");
  function setNav(open) {
    body.classList.toggle("nav-open", open);
    if (navBtn) {
      navBtn.setAttribute("aria-expanded", open ? "true" : "false");
      navBtn.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
    }
    if (open && nav) { var first = nav.querySelector("a"); if (first) first.focus(); }
  }
  if (navBtn) {
    navBtn.addEventListener("click", function () { setNav(!body.classList.contains("nav-open")); });
    // the dimmed backdrop is body::after, so a click outside the drawer closes it
    document.addEventListener("click", function (e) {
      if (body.classList.contains("nav-open") && nav && !nav.contains(e.target) && !navBtn.contains(e.target)) setNav(false);
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && body.classList.contains("nav-open")) { setNav(false); navBtn.focus(); }
    });
  }

  // ---- messages: dismiss button; success and info notes fade after 8s ----
  document.querySelectorAll(".msg").forEach(function (el) {
    var btn = el.querySelector("[data-dismiss]");
    if (btn) btn.addEventListener("click", function () { el.remove(); });
    if (el.classList.contains("msg-success") || el.classList.contains("msg-info")) {
      setTimeout(function () {
        if (!el.isConnected || el.matches(":hover") || el.contains(document.activeElement)) return;
        el.remove();
      }, 8000);
    }
  });

  // ---- confirm before destructive submits ----
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (!window.confirm(form.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // ---- print buttons (no inline handlers) ----
  document.querySelectorAll("[data-print]").forEach(function (btn) {
    btn.addEventListener("click", function () { window.print(); });
  });

  // ---- password visibility ----
  document.querySelectorAll("[data-toggle-password]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var input = document.getElementById(btn.getAttribute("data-toggle-password"));
      if (!input) return;
      var show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
      btn.setAttribute("aria-pressed", show ? "true" : "false");
    });
  });

  // ---- sign-in: say whether the identifier reads as an email or a phone number ----
  var ident = document.getElementById("identifier");
  var kind = document.getElementById("identifier-kind");
  if (ident && kind) {
    var update = function () {
      var v = ident.value.trim();
      kind.textContent = v === "" ? "" : (v.indexOf("@") >= 0 ? "Email" : (/^[+\d\s()-]{6,}$/.test(v) ? "Phone" : ""));
    };
    ident.addEventListener("input", update);
    update();
  }

  // ---- upload boxes: choose / drop a file, see it, remove it, upload it ----
  function fileSize(bytes) {
    return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " KB";
  }
  document.querySelectorAll(".step-upload").forEach(function (form) {
    var zone = form.querySelector("[data-drop]");
    var input = form.querySelector("input[type=file]");
    var ready = form.querySelector("[data-file-ready]");
    var error = form.querySelector(".file-error");
    var clear = form.querySelector("[data-clear-file]");
    if (!zone || !input || !ready) return;
    form.noValidate = true; // our own message below replaces the browser popup

    function sync() {
      var f = input.files.length ? input.files[0] : null;
      zone.hidden = !!f;
      ready.hidden = !f;
      form.classList.toggle("has-file", !!f);
      if (f) {
        ready.querySelector(".file-name").textContent = f.name;
        ready.querySelector(".file-size").textContent = fileSize(f.size);
        if (error) error.textContent = "";
      }
    }
    input.addEventListener("change", sync);
    if (clear) clear.addEventListener("click", function () {
      input.value = "";
      sync();
      input.focus();
    });

    // the whole box accepts a dropped file, before or after one is chosen
    ["dragenter", "dragover"].forEach(function (ev) {
      form.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.add("is-over"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      form.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.remove("is-over"); });
    });
    form.addEventListener("drop", function (e) {
      if (e.dataTransfer && e.dataTransfer.files.length) { input.files = e.dataTransfer.files; sync(); }
    });

    form.addEventListener("submit", function (e) {
      if (input.files.length) return;
      e.preventDefault();
      e.stopImmediatePropagation(); // keep the busy state from kicking in
      if (error) error.textContent = "Choose a file first, then press Upload.";
      input.focus();
    });
    sync();
  });

  // ---- busy state while a form uploads ----
  document.querySelectorAll("form[data-busy]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (e.defaultPrevented) return;          // e.g. the "Record anyway?" confirm was cancelled
      var btn = form.querySelector("button[type=submit]");
      if (!btn) return;
      btn.setAttribute("aria-busy", "true");
      btn.textContent = form.getAttribute("data-busy");
      // disable after the submit has been dispatched so the button value is not lost
      setTimeout(function () { btn.disabled = true; }, 0);
    });
  });

  // ---- fine form: show the chosen reason's usual amount ----
  var fineReason = document.querySelector("[data-fine-reason]");
  var fineAmount = document.querySelector("[data-fine-amount]");
  if (fineReason && fineAmount) {
    var showUsual = function () {
      var opt = fineReason.options[fineReason.selectedIndex];
      var usual = opt ? opt.getAttribute("data-amount") : "";
      fineAmount.placeholder = usual ? usual : "Amount";
      if (usual && !fineAmount.value) fineAmount.value = usual;
    };
    fineReason.addEventListener("change", function () { fineAmount.value = ""; showUsual(); });
    showUsual();
  }

  // ---- pay page: net amount updates as fines are ticked ----
  var payForm = document.querySelector("[data-pay-net]");
  if (payForm) {
    var gross = Number(payForm.getAttribute("data-gross")), tds = Number(payForm.getAttribute("data-tds"));
    var fmt = function (n) { return "\u20b9" + n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); };
    var recalc = function () {
      var fines = 0;
      payForm.querySelectorAll("input[name=fine_ids]:checked").forEach(function (c) { fines += Number(c.getAttribute("data-amount")); });
      var net = Math.round((gross - fines - tds) * 100) / 100;
      document.querySelectorAll("[data-out=fines]").forEach(function (el) { el.textContent = "- " + fmt(fines); });
      document.querySelectorAll("[data-out=net]").forEach(function (el) { el.textContent = fmt(net); });
      var btn = payForm.querySelector("button[type=submit]");
      if (btn) btn.textContent = "Mark " + fmt(net) + " as paid";
    };
    payForm.querySelectorAll("input[name=fine_ids]").forEach(function (c) { c.addEventListener("change", recalc); });
  }

  // ---- one submit per click: a double click or Enter + click must not post twice ----
  // (a second "change password" post arrives with the old sign-in and bounces to the login page)
  document.querySelectorAll('form[method="post"], form[method="POST"]').forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (e.defaultPrevented) return;          // cancelled by a confirm or a missing file
      var last = Number(form.getAttribute("data-sent") || 0);
      if (Date.now() - last < 5000) { e.preventDefault(); return; }
      form.setAttribute("data-sent", String(Date.now()));
    });
  });

  // ---- notification bell: a click outside the panel or Escape closes it ----
  var notify = document.querySelector("details[data-notify]");
  if (notify) {
    document.addEventListener("click", function (e) {
      if (notify.open && !notify.contains(e.target)) notify.open = false;
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && notify.open) { notify.open = false; notify.querySelector("summary").focus(); }
    });
  }

  // ---- only one "no pay" popover open at a time; Escape closes it ----
  var pops = document.querySelectorAll("details.pop");
  // a popover that would be cut off at the bottom of its scrolling table (or the window) opens upwards instead
  function placePop(d) {
    d.classList.remove("pop-up");
    var body = d.querySelector(".pop-body");
    if (!body) return;
    var box = d.closest(".table-scroll");
    if (box && window.getComputedStyle(box).overflowY === "visible") box = null;
    var top = box ? box.getBoundingClientRect().top : 0;
    var limit = box ? box.getBoundingClientRect().bottom : window.innerHeight;
    var b = body.getBoundingClientRect(), s = d.getBoundingClientRect();
    if (b.bottom > limit && s.top - top > b.height + 8) d.classList.add("pop-up");
  }
  pops.forEach(function (d) {
    d.addEventListener("toggle", function () {
      if (!d.open) return;
      pops.forEach(function (o) { if (o !== d) o.open = false; });
      placePop(d);
      var field = d.querySelector("input:checked") || d.querySelector("input:not([type=hidden]), button[type=submit]");
      if (field) field.focus();
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    pops.forEach(function (d) { if (d.open) { d.open = false; d.querySelector("summary").focus(); } });
  });

  // ---- bulk selection on the vehicle table ----
  var all = document.getElementById("select-all");
  var bar = document.getElementById("bulk-bar");
  var boxes = document.querySelectorAll("input.row-check");
  var counter = document.getElementById("bulk-count");
  function refresh() {
    var n = 0;
    boxes.forEach(function (b) { if (b.checked) n++; });
    if (bar) bar.classList.toggle("is-on", n > 0);
    if (counter) counter.textContent = n + (n === 1 ? " vehicle selected" : " vehicles selected");
    if (all) { all.checked = n > 0 && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; }
  }
  if (all) all.addEventListener("change", function () { boxes.forEach(function (b) { b.checked = all.checked; }); refresh(); });
  boxes.forEach(function (b) { b.addEventListener("change", refresh); });
  if (boxes.length) refresh();
  // ---- Delete data: tick everything, and a final dialog that lists exactly what goes ----
  var wipe = document.getElementById("wipe-form");
  if (wipe) {
    var wipeAll = document.querySelector("[data-wipe-all]");
    if (wipeAll) wipeAll.addEventListener("click", function () {
      var boxes = wipe.querySelectorAll("input[type=checkbox][name^=scope_]");
      var anyOff = Array.prototype.some.call(boxes, function (b) { return !b.checked; });
      boxes.forEach(function (b) { b.checked = anyOff; });
    });
    // capture phase: runs before the one-submit guard, and a cancelled try must not count as a send
    wipe.addEventListener("submit", function (e) {
      var stop = function () { e.preventDefault(); e.stopImmediatePropagation(); };
      var picked = Array.prototype.filter.call(wipe.querySelectorAll("input[name^=scope_]"), function (b) { return b.checked; });
      var btn = wipe.querySelector("[data-wipe-submit]");
      var word = btn ? btn.getAttribute("data-word") : "DELETE";
      var typed = (wipe.querySelector("#confirm") || {}).value || "";
      var pw = (wipe.querySelector("#password") || {}).value || "";
      if (!picked.length || !pw || typed.trim() !== word) {
        stop();
        window.alert(!picked.length ? "Tick what to delete first." : (!pw ? "Enter your password." : "Type " + word + " in capitals to confirm."));
        return;
      }
      var lines = picked.map(function (b) { return "  \u2022 " + Number(b.getAttribute("data-count")).toLocaleString("en-IN") + " " + b.getAttribute("data-label").toLowerCase(); });
      if (!window.confirm("This permanently deletes:\n\n" + lines.join("\n") + "\n\nIt cannot be undone. Delete now?")) { stop(); return; }
      if (btn) { btn.textContent = "Deleting\u2026"; btn.setAttribute("aria-busy", "true"); setTimeout(function () { btn.disabled = true; }, 0); }
    }, true);
  }

  // roles page: tick or clear a whole role column
  document.querySelectorAll("[data-perm-all]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var id = btn.getAttribute("data-perm-all");
      var cells = document.querySelectorAll('input[data-role="' + id + '"]:not([disabled])');
      var anyOff = Array.prototype.some.call(cells, function (c) { return !c.checked; });
      cells.forEach(function (c) { c.checked = anyOff; });
    });
  });

  // "Delete selected": confirm with the count (the button posts the same form to another address)
  document.querySelectorAll("button[data-confirm-count]").forEach(function (btn) {
    btn.addEventListener("click", function (e) {
      var n = 0;
      boxes.forEach(function (b) { if (b.checked) n++; });
      if (!n || !window.confirm(btn.getAttribute("data-confirm-count").replace("{n}", n))) e.preventDefault();
    });
  });

  // ---- vehicle form: show the fixed amount only for fixed vehicles ----
  var statusRadios = document.querySelectorAll("input[name=payment_status]");
  function syncStatus() {
    var checked = document.querySelector("input[name=payment_status]:checked");
    var fixed = !checked || checked.value === "FIXED";
    document.querySelectorAll("[data-show-fixed]").forEach(function (el) { el.hidden = !fixed; });
    document.querySelectorAll("[data-rate-hint]").forEach(function (el) {
      el.textContent = fixed ? el.getAttribute("data-fixed-text") : el.getAttribute("data-capacity-text");
    });
  }
  statusRadios.forEach(function (r) { r.addEventListener("change", syncStatus); });
  if (statusRadios.length) syncStatus();

  // ---- session timeout: count down, ask "continue?" before the sign-out, then go to the sign-in page ----
  // The server signs an idle session out (session_timeout.py); this shows the time left in the page head,
  // opens a popup data-session-warn seconds before the end ("Yes, continue" keeps the session) and moves
  // the page on, so a page left open does not stay on screen. /session/status does not count as activity;
  // it also tells how long is really left when another tab was used meanwhile.
  // While the popup is open the countdown is also in the tab title, so it shows in the tab strip and the
  // taskbar when another tab or program is in front. A tab the browser put to sleep, or a computer that
  // was locked, runs its timers late: the time is checked against the clock every second and asked again
  // as soon as the tab is shown, so coming back shows the popup (or the sign-in page) at once.
  var idle = document.querySelector("[data-session-timeout]");
  if (idle && window.fetch) {
    var idleTimeout = Number(idle.getAttribute("data-session-timeout")) * 1000;
    var warnBefore = Number(idle.getAttribute("data-session-warn")) * 1000 || Math.min(300000, Math.floor(idleTimeout / 3));
    var idleLeft = idle.querySelector("[data-idle-left]");
    var stayBtn = idle.querySelector("[data-idle-stay]");
    var idleClock = document.querySelector("[data-idle-clock]");
    var idleClockLeft = idleClock && idleClock.querySelector("[data-idle-clock-left]");
    var shell = document.querySelector(".shell");
    var pageTitle = document.title;
    var idleTimer = null, idleEndsAt = Date.now() + idleTimeout, idleFocus = null, idleAsked = 0;
    var here = function () { return "?page=" + encodeURIComponent(location.pathname + location.search); };
    var clock = function (ms) {
      var s = Math.max(0, Math.ceil(ms / 1000));
      return Math.floor(s / 60) + ":" + (s % 60 < 10 ? "0" : "") + (s % 60);
    };
    var paintIdle = function () {
      var left = idleEndsAt - Date.now();
      if (idleClockLeft) {
        idleClockLeft.textContent = clock(left);
        idleClock.classList.toggle("is-low", left <= 5 * 60000);   // the last 5 minutes stand out
      }
      if (!idle.hidden) {
        idleLeft.textContent = clock(left);
        document.title = "Signing out in " + clock(left) + " \u00b7 " + pageTitle;
      }
      // the warning or the end is due by the clock, but its timer has not run (sleeping tab, locked computer)
      if ((idle.hidden && left <= warnBefore) || left <= 0) checkIdle();
    };
    var openIdle = function () {   // the page waits behind the popup until it is answered
      if (!idle.hidden) return;
      idleFocus = document.activeElement;
      idle.hidden = false;
      if (shell) shell.inert = true;
      stayBtn.focus();
    };
    var closeIdle = function () {
      if (idle.hidden) return;
      idle.hidden = true;
      document.title = pageTitle;
      if (shell) shell.inert = false;
      if (idleFocus && idleFocus.focus) idleFocus.focus();
    };
    var schedule = function (ms) {   // ms: how long the session has left
      clearTimeout(idleTimer);
      idleEndsAt = Date.now() + ms;
      if (ms > warnBefore) {
        closeIdle();
        idleTimer = setTimeout(checkIdle, Math.max(1000, ms - warnBefore));
      } else {
        openIdle();
        idleTimer = setTimeout(checkIdle, ms + 1500);
      }
      paintIdle();
    };
    var answer = function (d) {
      if (!d || d.expired) { location.assign(d && d.login ? d.login : location.href); return; }
      schedule(d.remaining * 1000);
    };
    var retry = function () { clearTimeout(idleTimer); idleTimer = setTimeout(checkIdle, 30000); };
    var checkIdle = function () {
      if (Date.now() - idleAsked < 5000) return;   // asked a moment ago (the clock check runs every second)
      idleAsked = Date.now();
      fetch(idle.getAttribute("data-status-url") + here(),
            { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); }).then(answer).catch(retry);
    };
    // back to this tab (or this window, or the computer unlocked): ask how long is really left
    document.addEventListener("visibilitychange", function () { if (!document.hidden) checkIdle(); });
    window.addEventListener("focus", checkIdle);
    window.addEventListener("pageshow", function (e) { if (e.persisted) checkIdle(); });
    stayBtn.addEventListener("click", function () {
      fetch(idle.getAttribute("data-keep-url") + here(), {
        method: "POST", credentials: "same-origin",
        headers: { Accept: "application/json", "X-CSRF-Token": idle.getAttribute("data-csrf") }
      }).then(function (r) { return r.json(); }).then(answer).catch(checkIdle);
    });
    idle.addEventListener("keydown", function (e) {   // keep the keyboard in the popup
      if (e.key === "Tab") { e.preventDefault(); stayBtn.focus(); }
    });
    setInterval(paintIdle, 1000);
    schedule(idleTimeout);
  }
})();
