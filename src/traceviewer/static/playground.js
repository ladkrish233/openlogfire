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
    var text = $("msg").value.trim(), resend = !text && history.length && history[history.length - 1].role === "user";
    if (!text && !resend) return; show("");
    var body;
    try {
      var msgs = []; var sys = $("t-sys").value.trim(); if (sys) msgs.push({ role: "system", content: sys });
      msgs = msgs.concat(history.map(function (h) { return { role: h.role, content: h.content }; }), resend ? [] : [{ role: "user", content: text }]);
      body = { model: $("model").value, messages: msgs };
      var t = parseFloat($("temp").value); if (!isNaN(t)) body.temperature = t;
      var mt = parseInt($("maxt").value, 10); if (mt > 0) body.max_tokens = mt;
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
          bubble("assistant", out || "(empty reply)", { text: Math.round(performance.now() - s0) + " ms" + (u.prompt_tokens != null ? " - " + u.prompt_tokens + " in / " + u.completion_tokens + " out tokens" : ""), trace: tr2 }, cmp, row);
        }).catch(function () { bubble("assistant", "Could not reach the server.", null, cmp, row); });
    }
    fetch(base + "/gateway/v1/chat/completions" + tq, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { trace = r.headers.get("x-openlogfire-trace-id"); return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        $("send").disabled = false; stat.textContent = "";
        if (!x.ok) { show((x.j.error && x.j.error.message) || x.j.detail || "The request failed."); return; }
        var m = (x.j.choices && x.j.choices[0] && x.j.choices[0].message) || {}, u = x.j.usage || {};
        var out = m.content || ""; if (m.tool_calls) out += (out ? "\n" : "") + JSON.stringify(m.tool_calls, null, 2);
        var ae = { role: "assistant", content: m.content || "" }; history.push(ae);
        bubble("assistant", out || "(empty reply)", { text: Math.round(performance.now() - t0) + " ms" + (u.prompt_tokens != null ? " - " + u.prompt_tokens + " in / " + u.completion_tokens + " out tokens" : ""), trace: trace }, cmp ? $("model").value : "", row, cmp ? null : ae);
      })
      .catch(function () { $("send").disabled = false; stat.textContent = ""; show("Could not reach the server."); });
  }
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
    return { model: $("model").value, messages: msgs.concat(history), temperature: parseFloat($("temp").value) || undefined };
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
