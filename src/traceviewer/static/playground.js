// Playground: build an OpenAI-style request, send it through this project's gateway, keep the conversation. All text goes in with textContent.
(function () {
  var root = document.querySelector(".pg"); if (!root || !document.getElementById("send")) return;
  var base = root.dataset.base, tq = root.dataset.tq || "", $ = function (i) { return document.getElementById(i); };
  var thread = $("thread"), err = $("err"), stat = $("stat"), history = [];
  var EX = {
    helpful: { sys: "You are a helpful assistant. Answer briefly.", msg: "Explain what an OpenTelemetry trace is in two sentences." },
    tools: { sys: "Use the tools when they help.", msg: "What is the weather in Paris?", tools: '[{"type":"function","function":{"name":"get_weather","description":"Current weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}},{"type":"function","function":{"name":"get_time","description":"Current local time for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]' },
    agent: { sys: "Use the tools to answer. After a tool result arrives, answer in one sentence.", msg: "Is it raining in Paris right now?", tools: '[{"type":"function","function":{"name":"get_weather","description":"Current weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}},{"type":"function","function":{"name":"get_time","description":"Current local time for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]' },
    reason: { sys: "Think step by step, then give the final answer on its own line.", msg: "A bat and a ball cost $1.10 together. The bat costs $1.00 more than the ball. How much is the ball?" },
    rag: { sys: "Answer only from the context below. If the answer is not there, say you do not know.\n\nContext: OpenLogFire stores traces in SQLite, one file per project and month.", msg: "Which database does OpenLogFire use, and what is the CEO's name?" },
    summarize: { sys: "Summarize the text in exactly three short bullet points.", msg: "OpenTelemetry is a vendor-neutral set of APIs and SDKs for traces, metrics and logs. It lets an application describe what it is doing once and send that description to any backend, so teams can change tools without changing their code." },
    translate: { sys: "Translate the user's text into French. Keep the tone. Reply with the translation only.", msg: "Thanks for waiting, we found the problem and it is fixed now." },
    classify: { sys: "Classify the customer's message as positive, neutral or negative. Answer with one word.", msg: "The app is fine but support took three days to answer me." },
    sql: { sys: "You write SQLite. Table orders(id, customer, total, created_at). Reply with one SQL query and nothing else.", msg: "Total revenue per customer in the last 30 days, biggest first." },
    review: { sys: "You are a careful code reviewer. List at most three concrete problems, most serious first.", msg: "def avg(xs):\n    return sum(xs) / len(xs)" },
    names: { sys: "You name products. Give five short, distinct names with a six-word reason each.", msg: "A tool that shows what your AI agents did, step by step." },
    extract: { sys: "Extract the person's details.", msg: "Maria Lopez, 34, lives in Madrid.", schema: '{"type":"object","properties":{"name":{"type":"string"},"age":{"type":"integer"},"city":{"type":"string"}},"required":["name","age","city"],"additionalProperties":false}' }
  };
  function show(m) { err.hidden = !m; err.textContent = m || ""; }
  var PERSON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="8" cy="5.5" r="2.5" fill="transparent" stroke="currentColor" stroke-width="1.4"/><path d="M3 13.5c.6-2.6 2.6-3.8 5-3.8s4.4 1.2 5 3.8" fill="transparent" stroke="currentColor" stroke-width="1.4"/></svg>';
  function bubble(role, text, meta, label, into, entry) {  // same markup as the span panel's Model Run conversation
    var d = document.createElement("div"); d.className = "cvturn " + role;
    var av = document.createElement("span"); av.className = "cvav"; av.title = role; if (role === "assistant") av.textContent = "\u2728"; else av.innerHTML = PERSON; d.appendChild(av);
    var col = document.createElement("div"); col.className = "cvcol"; d.appendChild(col);
    if (label) { var lb = document.createElement("div"); lb.className = "cvlabel"; lb.textContent = label; col.appendChild(lb); }
    var b = document.createElement("div"); b.className = "cvbub"; b.textContent = text; col.appendChild(b);
    if (meta) { var m = document.createElement("div"); m.className = "cvmeta"; var t = document.createElement("span"); t.textContent = "\u23F1 " + meta.text; m.appendChild(t); if (meta.trace) { var a = document.createElement("a"); a.href = base + "/traces/" + meta.trace + tq; a.textContent = "View trace"; m.appendChild(a); } col.appendChild(m); }
    if (entry) editable(d, b, av, entry);
    var hint = $("hint"); if (hint) hint.remove(); var exw = $("exwrap"); if (exw) exw.remove(); $("msg").placeholder = "Add message"; (into || thread).appendChild(d); d.scrollIntoView({ block: "nearest" });
    return { d: d, b: b, col: col };
  }
  // Tool calls under a reply: open or folded, per Settings > Expand tool calls.
  function toolBlock(col, calls) {
    if (!calls || !calls.length) return;
    var det = document.createElement("details"); det.className = "cvtools"; det.open = $("pg-expand").checked;
    var sm = document.createElement("summary"); sm.textContent = "\uD83D\uDD27 " + calls.length + " tool call" + (calls.length === 1 ? "" : "s") + ": " + calls.map(function (c) { return (c.function || {}).name || "?"; }).join(", ");
    var pre = document.createElement("pre"); pre.textContent = JSON.stringify(calls, null, 2);
    det.appendChild(sm); det.appendChild(pre); col.appendChild(det);
  }
  function metaLine(col, meta) {
    var m = document.createElement("div"); m.className = "cvmeta"; var t = document.createElement("span"); t.textContent = "\u23F1 " + meta.text; m.appendChild(t);
    if (meta.trace) { var a = document.createElement("a"); a.href = base + "/traces/" + meta.trace + tq; a.textContent = "View trace"; m.appendChild(a); }
    col.appendChild(m);
  }
  // Model & provider settings: every generation field the dialog holds, as request fields.
  function params() {
    var p = {}, num = function (id, int) { var v = $(id).value.trim(); if (v === "") return null; var n = int ? parseInt(v, 10) : parseFloat(v); if (isNaN(n)) throw new Error($(id).closest("label").firstChild.textContent.trim() + " must be a number"); return n; };
    var t = num("temp"); if (t !== null) p.temperature = t;
    var mt = num("maxt", true); if (mt) p.max_tokens = mt;
    var tp = num("topp"); if (tp !== null) p.top_p = tp;
    var fp = num("fpen"); if (fp !== null) p.frequency_penalty = fp;
    var pp = num("ppen"); if (pp !== null) p.presence_penalty = pp;
    var sd = num("seed", true); if (sd !== null) p.seed = sd;
    var st = $("stop").value.split(",").map(function (x) { return x.trim(); }).filter(Boolean); if (st.length) p.stop = st.slice(0, 4);
    Array.prototype.forEach.call(document.querySelectorAll("#pg-adv .advrow"), function (r) {
      var k = r.querySelector(".advk").value.trim(), v = r.querySelector(".advv").value.trim(); if (!k) return;
      try { p[k] = JSON.parse(v); } catch (e) { p[k] = v; }
    });
    return p;
  }
  // Messages in the thread are the request: edit text in place, click the avatar to swap user/assistant, x to delete (as in Logfire).
  function editable(d, b, av, entry) {
    d.classList.add("editable");
    b.contentEditable = "plaintext-only"; if (b.contentEditable !== "plaintext-only") b.contentEditable = "true";
    b.spellcheck = false; b.title = "Click to edit";
    b.addEventListener("input", function () { entry.content = b.textContent; });
    av.setAttribute("role", "button"); av.tabIndex = 0; av.title = "Switch role (now " + entry.role + ")";
    var flip = function () {
      entry.role = entry.role === "user" ? "assistant" : "user";
      d.className = "cvturn editable " + entry.role; av.title = "Switch role (now " + entry.role + ")";
      if (entry.role === "assistant") av.textContent = "\u2728"; else av.innerHTML = PERSON;
    };
    av.addEventListener("click", flip); av.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); flip(); } });
    var del = document.createElement("button"); del.type = "button"; del.className = "cvdel"; del.textContent = "\u00D7"; del.title = "Delete message"; del.setAttribute("aria-label", "Delete message");
    del.addEventListener("click", function () { var i = history.indexOf(entry); if (i >= 0) history.splice(i, 1); d.remove(); });
    b.parentNode.appendChild(del);  // next to the bubble, not the far edge of the row
  }
  function addOnly(role) {  // build the conversation by hand: append without sending
    var text = $("msg").value.trim(); if (!text) { show("Write the message first."); return; }
    show(""); var e = { role: role, content: text }; history.push(e); bubble(role, text, null, "", null, e); $("msg").value = "";
    var d = $("add-user").closest("details"); if (d) d.open = false;
  }
  $("add-user").addEventListener("click", function () { addOnly("user"); });
  $("add-assistant").addEventListener("click", function () { addOnly("assistant"); });
  Array.prototype.forEach.call(document.querySelectorAll("[data-tab]"), function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      var was = a.hasAttribute("aria-current");  // a second click on the open pill closes it
      Array.prototype.forEach.call(document.querySelectorAll("[data-tab]"), function (x) { x.removeAttribute("aria-current"); $("t-" + x.dataset.tab).hidden = true; });
      if (!was) { a.setAttribute("aria-current", "page"); $("t-" + a.dataset.tab).hidden = false; }
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("[data-ex]"), function (b) {
    b.addEventListener("click", function () {
      var x = EX[b.dataset.ex]; $("t-sys").value = x.sys || ""; $("t-tools").value = x.tools || ""; $("t-schema").value = x.schema || ""; $("msg").value = x.msg || "";
      var d = b.closest("details"); if (d) d.open = false;
    });
  });
  function json(id, what) { var v = $(id).value.trim(); if (!v) return null; try { return JSON.parse(v); } catch (e) { throw new Error(what + " must be valid JSON"); } }
  function send() {
    if ($("send").disabled) return;  // Ctrl+Enter goes through here too: no model, a viewer, or a request already running
    var text = $("msg").value.trim(), resend = !text && history.length && history[history.length - 1].role === "user";
    if (!text && !resend) return; show("");
    var body;
    try {
      var msgs = []; var sys = $("t-sys").value.trim(); if (sys) msgs.push({ role: "system", content: sys });
      msgs = msgs.concat(history.map(function (h) { return { role: h.role, content: h.content }; }), resend ? [] : [{ role: "user", content: text }]);
      body = Object.assign({ model: $("model").value, messages: msgs }, params());
      var tools = json("t-tools", "Tools"); if (tools) body.tools = tools;
      var schema = json("t-schema", "Structured output"); if (schema) body.response_format = { type: "json_schema", json_schema: { name: "output", schema: schema, strict: true } };
    } catch (e) { show(e.message); return; }
    if (!resend) { rememberPrompt(text); var ue = { role: "user", content: text }; history.push(ue); bubble("user", text, null, "", null, ue); } $("msg").value = ""; stat.textContent = "Running..."; $("send").disabled = true;
    var t0 = performance.now(), trace = null;
    var cmp = !$("model2").hidden && $("model2").value ? $("model2").value : "", row = null;
    if (cmp) {  // Compare: the same request also goes to the second model; both replies sit side by side
      row = document.createElement("div"); row.className = "cmprow"; thread.appendChild(row);
      var b2 = JSON.parse(JSON.stringify(body)); b2.model = cmp; var s0 = performance.now(), tr2 = null;
      fetch(base + "/gateway/v1/chat/completions" + tq, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(b2) })
        .then(function (r) { tr2 = r.headers.get("x-openlogfire-trace-id"); return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (x) {
          var m = x.ok && x.j.choices && x.j.choices[0] ? x.j.choices[0].message || {} : null, u = (x.j && x.j.usage) || {};
          var out = m ? (m.content || "") + (m.tool_calls ? "\n" + JSON.stringify(m.tool_calls, null, 2) : "") : ((x.j.error && x.j.error.message) || x.j.detail || "The request failed.");
          var anon = $("pg-anon").checked;
          bubble("assistant", out || "(empty reply)", { text: Math.round(performance.now() - s0) + " ms" + (u.prompt_tokens != null ? " - " + u.prompt_tokens + " in / " + u.completion_tokens + " out tokens" : ""), trace: anon ? null : tr2 }, anon ? "Response B" : cmp, row);
        }).catch(function () { bubble("assistant", "Could not reach the server.", null, cmp, row); });
    }
    var label = cmp ? ($("pg-anon").checked ? "Response A" : $("model").value) : "";
    if ($("pg-stream").checked) { streamMain(body, t0, label, row); return; }
    fetch(base + "/gateway/v1/chat/completions" + tq, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { trace = r.headers.get("x-openlogfire-trace-id"); return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        $("send").disabled = false; stat.textContent = "";
        if (!x.ok) { show((x.j.error && x.j.error.message) || x.j.detail || "The request failed."); return; }
        var m = (x.j.choices && x.j.choices[0] && x.j.choices[0].message) || {}, u = x.j.usage || {};
        var ae = { role: "assistant", content: m.content || "" }; history.push(ae);
        var anon = cmp && $("pg-anon").checked;
        var bb = bubble("assistant", m.content || (m.tool_calls ? "" : "(empty reply)"), null, label, row, cmp ? null : ae);
        if (row) bb.d.classList.add("cmpmain");
        toolBlock(bb.col, m.tool_calls);
        var cut = x.j.choices && x.j.choices[0] && x.j.choices[0].finish_reason === "length" ? " - cut off at max tokens" : "";
        metaLine(bb.col, { text: Math.round(performance.now() - t0) + " ms" + (u.prompt_tokens != null ? " - " + u.prompt_tokens + " in / " + u.completion_tokens + " out tokens" : "") + cut, trace: anon ? null : trace });
      })
      .catch(function () { $("send").disabled = false; stat.textContent = ""; show("Could not reach the server."); });
  }
  // Stream responses: read the Gateway's server-sent events and grow the reply as tokens arrive.
  function streamMain(body, t0, label, row) {
    var b = Object.assign({}, body, { stream: true, stream_options: { include_usage: true } }), trace = null, text = "", calls = [], usage = {}, bb = null, buf = "", finish = null;
    var ae = { role: "assistant", content: "" };
    var done = function (err) {
      $("send").disabled = false; stat.textContent = "";
      if (err && !bb) { show(err); return; }
      if (!bb) bb = bubble("assistant", "", null, label, row, row ? null : ae);
      if (!text && !calls.length) bb.b.textContent = err || "(empty reply)";
      ae.content = text; if (!row) history.push(ae);
      if (row) bb.d.classList.add("cmpmain");
      toolBlock(bb.col, calls.filter(Boolean));
      var anon = row && $("pg-anon").checked;
      metaLine(bb.col, { text: Math.round(performance.now() - t0) + " ms" + (usage.prompt_tokens != null ? " - " + usage.prompt_tokens + " in / " + usage.completion_tokens + " out tokens" : "") + " - streamed" + (finish === "length" ? " - cut off at max tokens" : ""), trace: anon ? null : trace });
    };
    fetch(base + "/gateway/v1/chat/completions" + tq, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(b) }).then(function (r) {
      trace = r.headers.get("x-openlogfire-trace-id");
      var ct = r.headers.get("content-type") || "";
      if (!r.ok || ct.indexOf("text/event-stream") < 0 || !r.body) {  // an error, or a provider that answered in one piece
        return r.json().then(function (j) {
          if (!r.ok) { done((j.error && j.error.message) || j.detail || "The request failed."); return; }
          var m = (j.choices && j.choices[0] && j.choices[0].message) || {}; text = m.content || ""; calls = m.tool_calls || []; usage = j.usage || {};
          bb = bubble("assistant", text, null, label, row, row ? null : ae); done();
        });
      }
      var reader = r.body.getReader(), dec = new TextDecoder(), sse = false, raw = "";
      var pump = function () {
        return reader.read().then(function (x) {
          if (x.done) {
            if (!sse && raw.trim().charAt(0) === "{") {  // the provider ignored stream: one JSON answer under an event-stream label
              try { var j0 = JSON.parse(raw), m0 = (j0.choices && j0.choices[0] && j0.choices[0].message) || {}; text = m0.content || ""; calls = m0.tool_calls || []; usage = j0.usage || {};
                bb = bubble("assistant", text, null, label, row, row ? null : ae); } catch (e) { /* fall through to empty */ }
            }
            done(); return;
          }
          var chunk = dec.decode(x.value, { stream: true }); if (!sse) raw += chunk;
          buf += chunk;
          var lines = buf.split("\n"); buf = lines.pop();
          lines.forEach(function (ln) {
            if (ln.indexOf("data:") !== 0) return;
            sse = true;
            var data = ln.slice(5).trim(); if (!data || data === "[DONE]") return;
            var j; try { j = JSON.parse(data); } catch (e) { return; }
            if (j.usage) usage = j.usage;
            if (j.choices && j.choices[0] && j.choices[0].finish_reason) finish = j.choices[0].finish_reason;
            var dl = j.choices && j.choices[0] && j.choices[0].delta; if (!dl) return;
            if (dl.content) { text += dl.content; if (!bb) bb = bubble("assistant", "", null, label, row, row ? null : ae); bb.b.textContent = text; }
            (dl.tool_calls || []).forEach(function (tc) {
              var i = tc.index || 0, c = calls[i] || (calls[i] = { id: tc.id, type: "function", function: { name: "", arguments: "" } });
              if (tc.id) c.id = tc.id; if (tc.function) { if (tc.function.name) c.function.name += tc.function.name; if (tc.function.arguments) c.function.arguments += tc.function.arguments; }
            });
          });
          return pump();
        });
      };
      return pump();
    }).catch(function () { done("Could not reach the server."); });
  }
  // Model & provider settings dialog, kept in this browser.
  var MK = "olf.pg.settings", dlg = $("pg-mps");
  function advRow(k, v) {
    var r = document.createElement("div"); r.className = "advrow";
    var ki = document.createElement("input"); ki.className = "advk"; ki.placeholder = "key"; ki.value = k || "";
    var vi = document.createElement("input"); vi.className = "advv"; vi.placeholder = "value (JSON)"; vi.value = v || "";
    var x = document.createElement("button"); x.type = "button"; x.className = "linkbtn"; x.textContent = "\u00D7"; x.setAttribute("aria-label", "Remove setting"); x.addEventListener("click", function () { r.remove(); saveSettings(); });
    r.appendChild(ki); r.appendChild(vi); r.appendChild(x); $("pg-adv").appendChild(r);
  }
  var FIELDS = ["temp", "maxt", "topp", "fpen", "ppen", "seed", "stop"], TOGGLES = ["pg-stream", "pg-expand", "pg-anon"];
  function saveSettings() {
    var o = { adv: [] }; FIELDS.forEach(function (f) { o[f] = $(f).value; }); TOGGLES.forEach(function (f) { o[f] = $(f).checked; });
    Array.prototype.forEach.call(document.querySelectorAll("#pg-adv .advrow"), function (r) { o.adv.push([r.querySelector(".advk").value, r.querySelector(".advv").value]); });
    try { localStorage.setItem(MK, JSON.stringify(o)); } catch (e) { /* convenience only */ }
  }
  try {
    var so = JSON.parse(localStorage.getItem(MK) || "null");
    if (so) { FIELDS.forEach(function (f) { if (so[f] != null) $(f).value = so[f]; }); TOGGLES.forEach(function (f) { if (so[f] != null) $(f).checked = so[f]; }); (so.adv || []).forEach(function (a) { advRow(a[0], a[1]); }); }
  } catch (e) { /* defaults */ }
  $("temp-r").value = $("temp").value || 1;
  $("temp-r").addEventListener("input", function () { $("temp").value = $("temp-r").value; saveSettings(); });
  $("temp").addEventListener("input", function () { var v = parseFloat($("temp").value); if (!isNaN(v)) $("temp-r").value = v; });
  $("pg-mps-open").addEventListener("click", function () { if (dlg.showModal) dlg.showModal(); else dlg.setAttribute("open", ""); });
  dlg.addEventListener("change", saveSettings); dlg.addEventListener("close", saveSettings);
  $("pg-adv-add").addEventListener("click", function () { advRow("", ""); });
  $("pg-mps-reset").addEventListener("click", function () { FIELDS.forEach(function (f) { $(f).value = f === "temp" ? "1" : ""; }); $("temp-r").value = 1; $("pg-adv").textContent = ""; saveSettings(); });
  TOGGLES.forEach(function (f) { $(f).addEventListener("change", saveSettings); });
  // header actions: Samples (jump to the examples), History (last prompts, kept in this browser), Export (JSON / cURL)
  var HK = "olf.pg.history";
  function pastPrompts() { try { return JSON.parse(localStorage.getItem(HK) || "[]"); } catch (e) { return []; } }
  function rememberPrompt(text) {
    try { var h = pastPrompts().filter(function (x) { return x.msg !== text; }); h.unshift({ msg: text, sys: $("t-sys").value, tools: $("t-tools").value, schema: $("t-schema").value, model: $("model").value }); localStorage.setItem(HK, JSON.stringify(h.slice(0, 20))); } catch (e) { /* convenience only */ }
  drawHistory();
  }
  function drawHistory() {
    var box = $("pg-history"); if (!box) return;
    Array.prototype.slice.call(box.querySelectorAll("button")).forEach(function (b) { b.remove(); });
    var h = pastPrompts(); $("pg-hist-empty").hidden = h.length > 0;
    h.forEach(function (x) {
      var b = document.createElement("button"); b.type = "button"; b.className = "linkbtn"; b.textContent = x.msg.replace(/\s+/g, " ").slice(0, 60); b.title = x.msg;
      b.addEventListener("click", function () { $("msg").value = x.msg; $("t-sys").value = x.sys || ""; $("t-tools").value = x.tools || ""; $("t-schema").value = x.schema || ""; var d = b.closest("details"); if (d) d.open = false; $("msg").focus(); });
      box.appendChild(b);
    });
  }
  function requestBody() {
    var msgs = [], sys = $("t-sys").value.trim(); if (sys) msgs.push({ role: "system", content: sys });
    var p = {}; try { p = params(); } catch (e) { /* export what is valid */ }
    return Object.assign({ model: $("model").value, messages: msgs.concat(history) }, p);
  }
  $("pg-samples").addEventListener("click", function () { var g = document.querySelector(".exgrid"); if (g) g.scrollIntoView({ behavior: "smooth", block: "center" }); });
  $("pg-export").addEventListener("click", function () {
    var a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([JSON.stringify(requestBody(), null, 2)], { type: "application/json" })); a.download = "playground.json"; a.click();
  });
  $("pg-curl").addEventListener("click", function () {
    var cmd = "curl " + location.origin + base + "/gateway/v1/chat/completions" + tq + " -H 'content-type: application/json' -H 'authorization: Bearer $OPENLOGFIRE_KEY' -d '" + JSON.stringify(requestBody()).replace(/'/g, "'\\''") + "'";
    if (navigator.clipboard) navigator.clipboard.writeText(cmd).then(function () { stat.textContent = "cURL copied"; setTimeout(function () { stat.textContent = ""; }, 1500); });
  });
  $("pg-compare").addEventListener("click", function () {
    var on = $("model2").hidden; $("model2").hidden = !on; $("pg-compare").setAttribute("aria-pressed", on);
    if (on && $("model2").selectedIndex === $("model").selectedIndex && $("model2").options.length > 1) $("model2").selectedIndex = ($("model").selectedIndex + 1) % $("model2").options.length;
  });
  var more = $("ex-all");
  if (more) more.addEventListener("click", function () {
    var m = $("ex-more"), open = m.hidden; m.hidden = !open; more.setAttribute("aria-expanded", String(open)); more.textContent = open ? "Show fewer" : "Browse all";
  });
  var STYLES = ["logfire", "claude", "codex", "gemini"];
  function setStyle(s) {
    if (STYLES.indexOf(s) < 0) s = "logfire";
    root.dataset.cstyle = s;
    Array.prototype.forEach.call(document.querySelectorAll("[data-style]"), function (b) { b.setAttribute("aria-pressed", String(b.dataset.style === s)); });
    try { localStorage.setItem("olf.pgstyle", s); } catch (x) {}
  }
  Array.prototype.forEach.call(document.querySelectorAll("[data-style]"), function (b) { b.addEventListener("click", function () { setStyle(b.dataset.style); var d = b.closest("details"); if (d) d.open = false; }); });
  try { setStyle(localStorage.getItem("olf.pgstyle") || "logfire"); } catch (x) { setStyle("logfire"); }
  if ($("provider")) {
    var all = {}; ["model", "model2"].forEach(function (id) { all[id] = Array.prototype.slice.call($(id).options); });
    $("provider").addEventListener("change", function () {
      var want = $("provider").value;
      ["model", "model2"].forEach(function (id) {
        var sel = $(id), keep = sel.value; sel.textContent = "";
        all[id].filter(function (o) { return !want || o.getAttribute("data-p") === want; }).forEach(function (o) { sel.appendChild(o); });
        if (Array.prototype.some.call(sel.options, function (o) { return o.value === keep; })) sel.value = keep;
      });
    });
  }
  drawHistory();
  $("send").addEventListener("click", send);
  $("msg").addEventListener("keydown", function (e) { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); send(); } });
  $("clear").addEventListener("click", function () { history = []; thread.textContent = ""; var p = document.createElement("p"); p.id = "hint"; p.className = "muted"; p.textContent = "Start chatting, pick a sample, or build the conversation by hand."; thread.appendChild(p); $("msg").placeholder = "Write the first message..."; show(""); var cd = $("clear").closest("details"); if (cd) cd.open = false; });
})();
