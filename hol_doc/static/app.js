// hol-doc: links, line numbers, hover text and search, the last two loaded on demand.
(function () {
  "use strict";
  var root = document.body.getAttribute("data-root") || ".";
  function esc(s) {
    return s.replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  // ---- data loaded on demand --------------------------------------------------
  // As scripts, which load from file:// where fetch() does not: each calls
  // HOLDOC.defs or HOLDOC.shard with its data.
  var loaded = {}, waiting = {};
  function need(key, url, then) {
    if (key in loaded) return then();
    if (waiting[key]) return waiting[key].push(then);
    waiting[key] = [then];
    var s = document.createElement("script");
    s.src = url;
    s.onerror = function () { arrived(key, null); };
    document.head.appendChild(s);
  }
  function arrived(key, data) {
    loaded[key] = data;
    (waiting[key] || []).forEach(function (f) { f(); });
    delete waiting[key];
  }
  window.HOLDOC = {
    shard: function (key, rows) { arrived("s:" + key, rows); },
    defs: function (file, rows) { arrived("d:" + file, rows); }
  };

  // ---- links ------------------------------------------------------------------
  // HOLDOC_FILES: [file number, page URL from here]; HOLDOC_SYMBOLS: [file
  // slot, line, number in the file's hover data]. A link holds only its
  // symbol's number; its URL is made here.
  var files = window.HOLDOC_FILES || [];
  var symbols = window.HOLDOC_SYMBOLS || [];
  var sets = window.HOLDOC_SETS || [];
  function href(i) {
    var s = symbols[i];
    return files[s[0]][1] + "#L" + s[1];
  }
  // <a s=N>: a link to symbol N; <d s=N>: symbol N where it is defined;
  // <m c=N>: a name with the candidates of set N.
  var links = document.querySelectorAll("pre.src a[s]");
  for (var i = 0; i < links.length; i++) links[i].href = href(+links[i].getAttribute("s"));

  // ---- line numbers -------------------------------------------------------------
  var gutter = document.querySelector("pre.gutter");
  var src = document.querySelector("pre.src");
  if (gutter) {
    var n = +gutter.getAttribute("data-lines"), nums = new Array(n);
    for (var k = 0; k < n; k++) nums[k] = k + 1;
    gutter.textContent = nums.join("\n");
    gutter.addEventListener("click", function (ev) {
      var line = lineAt(ev.clientY);
      if (line >= 1 && line <= n) location.hash = "#L" + line;
    });
  }
  function metrics() {
    var st = getComputedStyle(src);
    return { top: src.getBoundingClientRect().top + parseFloat(st.paddingTop), lh: parseFloat(st.lineHeight) };
  }
  function lineAt(clientY) {
    var m = metrics();
    return Math.floor((clientY - m.top) / m.lh) + 1;
  }

  // ---- hover --------------------------------------------------------------
  var tip = document.getElementById("tip");
  var pinned = null;  // the element whose candidate menu is open

  // The hover text of a symbol: [kind, full name, statement, where,
  // synopsis?, reference URL?], from its file's d/<number>.js.
  function info(i) {
    var s = symbols[i], rows = loaded["d:" + files[s[0]][0]];
    return rows ? rows[s[2]] : null;
  }
  function withInfo(ids, then) {
    var left = ids.length;
    ids.forEach(function (i) {
      var file = files[symbols[i][0]][0];
      need("d:" + file, root + "/d/" + file + ".js", function () { if (--left === 0) then(); });
    });
  }
  function place(el) {
    var r = el.getBoundingClientRect();
    tip.style.left = Math.max(4, Math.min(window.scrollX + r.left,
      window.scrollX + document.documentElement.clientWidth - tip.offsetWidth - 8)) + "px";
    var below = window.innerHeight - r.bottom, h = tip.offsetHeight;
    tip.style.top = (below < h + 8 && r.top > below ? window.scrollY + r.top - h - 4
                                                     : window.scrollY + r.bottom + 4) + "px";
  }
  function reference(s) {
    if (s.length < 5) return "";
    return '<div class="ref">' + esc(s[4]) +
      (s[5] ? ' <a href="' + esc(s[5]) + '" target="_blank" rel="noopener">Reference manual ↗</a>' : "") +
      "</div>";
  }
  function one(i) {
    var s = info(i);
    if (!s) return '<span class="k">no hover text</span>';
    return '<span class="k">' + esc(s[0]) + '</span> <span class="n">' + esc(s[1]) + "</span>" +
      reference(s) + (s[2] ? "<pre>" + esc(s[2]) + "</pre>" : "") + '<div class="w">' + esc(s[3]) + "</div>";
  }
  // Several definitions: each one as a link, with its statement.
  function menu(ids, asLinks) {
    return '<div class="mh">' + ids.length + " definitions" +
      (asLinks ? "" : " — click to choose") + "</div>" + ids.map(function (i) {
        var s = info(i) || ["?", "?", "", ""];
        var head = '<span class="k">' + esc(s[0]) + '</span> <span class="n">' + esc(s[1]) + "</span>";
        if (asLinks) head = '<a href="' + esc(href(i)) + '">' + head + "</a>";
        return '<div class="cand">' + head + reference(s) + (s[2] ? "<pre>" + esc(s[2]) + "</pre>" : "") +
          '<div class="w">' + esc(s[3]) + "</div></div>";
      }).join("");
  }
  function idsOf(el) {
    return el.hasAttribute("s") ? [+el.getAttribute("s")] : (sets[+el.getAttribute("c")] || []);
  }
  function close() { pinned = null; tip.hidden = true; tip.classList.remove("pinned"); }
  if (tip) {
    // The tip stays while the mouse is on it, so its links can be clicked;
    // it hides a moment after the mouse leaves both the name and the tip.
    var shown = null, hideTimer = 0;
    var hideSoon = function () {
      clearTimeout(hideTimer);
      hideTimer = setTimeout(function () { if (!pinned) { tip.hidden = true; shown = null; } }, 250);
    };
    document.addEventListener("mouseover", function (ev) {
      if (pinned) return;
      if (tip.contains(ev.target)) { clearTimeout(hideTimer); return; }
      var el = ev.target.closest && ev.target.closest("pre.src [s], pre.src m[c]");
      if (!el) { if (shown) hideSoon(); return; }
      clearTimeout(hideTimer);
      if (el === shown) return;
      shown = el;
      var ids = idsOf(el);
      withInfo(ids, function () {
        if (shown !== el || pinned) return;
        tip.innerHTML = el.hasAttribute("s") ? one(ids[0]) : menu(ids, false);
        tip.hidden = false;
        place(el);
      });
    });
    document.addEventListener("click", function (ev) {
      if (tip.contains(ev.target)) return;  // a link in the menu
      var el = ev.target.closest && ev.target.closest("pre.src m[c]");
      if (!el) { if (pinned) close(); return; }
      ev.preventDefault();
      pinned = el;
      var ids = idsOf(el);
      withInfo(ids, function () {
        if (pinned !== el) return;
        tip.innerHTML = menu(ids, true);
        tip.classList.add("pinned");
        tip.hidden = false;
        place(el);
      });
    });
    document.addEventListener("keydown", function (ev) { if (ev.key === "Escape" && pinned) close(); });
  }

  // ---- line highlight -------------------------------------------------------
  function flash() {
    var m = /^#L(\d+)$/.exec(location.hash);
    var old = document.querySelector(".hl-band");
    if (old) old.remove();
    if (!m || !src) return;
    var band = document.createElement("div");
    band.className = "hl-band";
    // From the line height: the line numbers are text, not one box per line.
    var code = src.parentNode;
    code.style.position = "relative";
    var st = getComputedStyle(src);
    var lh = parseFloat(st.lineHeight);
    var top = src.offsetTop + parseFloat(st.paddingTop) + (+m[1] - 1) * lh;
    band.style.top = top + "px";
    band.style.height = lh + "px";
    code.appendChild(band);
    var y = code.getBoundingClientRect().top + window.scrollY + top;
    window.scrollTo(window.scrollX, Math.max(0, y - window.innerHeight / 2));
  }
  window.addEventListener("hashchange", flash);
  if (location.hash) flash();

  // ---- search ---------------------------------------------------------------
  var input = document.getElementById("search");
  var box = document.getElementById("results");
  if (!input || !box) return;
  var sel = -1;
  function keyOf(q) {
    var k = q.slice(0, 2).toLowerCase().replace(/[^a-z0-9_]/g, "~");
    while (k.length < 2) k += "_";
    return k;
  }
  function show(q) {
    if (q.length < 2) { box.classList.remove("open"); return; }
    var key = keyOf(q);
    need("s:" + key, root + "/search/" + key + ".js", function () {
      if (input.value.trim() !== q) return;
      var lq = q.toLowerCase(), rows = loaded["s:" + key] || [], hits = [];
      for (var i = 0; i < rows.length && hits.length < 200; i++) {
        if (rows[i][0].toLowerCase().indexOf(lq) === 0) hits.push(rows[i]);
      }
      hits.sort(function (a, b) {
        return (b[0] === q) - (a[0] === q) || a[0].length - b[0].length || (a[0] < b[0] ? -1 : 1);
      });
      sel = -1;
      box.innerHTML = hits.length ? hits.map(function (r) {
        return '<a href="' + root + "/" + esc(r[3]) + '">' + esc(r[1]) + '<span class="kind">' +
          esc(r[2]) + '</span><span class="file">' + esc(r[4]) + "</span></a>";
      }).join("") : '<div class="none">No names start with “' + esc(q) + "”.</div>";
      box.classList.add("open");
    });
  }
  input.addEventListener("input", function () { show(input.value.trim()); });
  input.addEventListener("keydown", function (ev) {
    var links = box.querySelectorAll("a");
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      sel = Math.max(0, Math.min(links.length - 1, sel + (ev.key === "ArrowDown" ? 1 : -1)));
      links.forEach(function (a, i) { a.classList.toggle("sel", i === sel); });
      if (links[sel]) links[sel].scrollIntoView({ block: "nearest" });
    } else if (ev.key === "Enter" && links.length) {
      location.href = links[Math.max(sel, 0)].href;
    } else if (ev.key === "Escape") {
      box.classList.remove("open");
    }
  });
  document.addEventListener("click", function (ev) {
    if (!box.contains(ev.target) && ev.target !== input) box.classList.remove("open");
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "/" && document.activeElement !== input) { ev.preventDefault(); input.focus(); }
  });
})();
