/* BizBot website widget: <script src="https://your-server/widget.js" data-title="Chat with us" defer></script>
   Talks only to /api/public/chat, which can never see internal documents or admin data. */
(function () {
  var me = document.currentScript, origin = new URL(me.src).origin, title = me.dataset.title || "Chat with us";
  var conv = null, css = "#bzb-btn{position:fixed;right:20px;bottom:20px;width:56px;height:56px;border-radius:50%;background:#0f766e;color:#fff;border:0;font-size:24px;cursor:pointer;box-shadow:0 6px 20px #0004;z-index:99999}" +
    "#bzb-box{position:fixed;right:20px;bottom:88px;width:340px;max-width:calc(100vw - 40px);height:460px;background:#fff;border-radius:14px;box-shadow:0 10px 40px #0003;display:none;flex-direction:column;overflow:hidden;font:14px/1.45 system-ui,sans-serif;z-index:99999}" +
    "#bzb-box header{background:#0f766e;color:#fff;padding:12px 14px;font-weight:600}#bzb-log{flex:1;overflow:auto;padding:12px;display:flex;flex-direction:column;gap:8px}" +
    ".bzb-m{max-width:85%;padding:8px 11px;border-radius:10px;white-space:pre-wrap}.bzb-u{align-self:flex-end;background:#0f766e;color:#fff}.bzb-b{background:#f1f3f6;color:#111}" +
    "#bzb-f{display:flex;border-top:1px solid #e5e7eb}#bzb-f input{flex:1;border:0;padding:12px;font:inherit;outline:none}#bzb-f button{border:0;background:none;color:#0f766e;font-weight:600;padding:0 14px;cursor:pointer}";
  var s = document.createElement("style"); s.textContent = css; document.head.appendChild(s);
  var btn = document.createElement("button"); btn.id = "bzb-btn"; btn.setAttribute("aria-label", title); btn.textContent = "💬";
  var box = document.createElement("div"); box.id = "bzb-box";
  box.innerHTML = '<header></header><div id="bzb-log"></div><form id="bzb-f"><input placeholder="Type your question…" maxlength="1000"><button>Send</button></form>';
  box.querySelector("header").textContent = title;
  document.body.appendChild(btn); document.body.appendChild(box);
  btn.onclick = function () { box.style.display = box.style.display === "flex" ? "none" : "flex"; };
  var log = box.querySelector("#bzb-log");
  function add(t, who) { var d = document.createElement("div"); d.className = "bzb-m bzb-" + who; d.textContent = t; log.appendChild(d); log.scrollTop = log.scrollHeight; }
  box.querySelector("form").onsubmit = function (e) {
    e.preventDefault(); var i = this.querySelector("input"), q = i.value.trim(); if (!q) return; i.value = ""; add(q, "u");
    fetch(origin + "/api/public/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question: q, conversation_id: conv }) })
      .then(function (r) { return r.json(); })
      .then(function (j) { conv = j.conversation_id || conv; add((j.answer || j.detail || "Sorry, something went wrong.").replace(/\s*\[\d+\]/g, ""), "b"); })
      .catch(function () { add("Sorry, I can't reach the assistant right now.", "b"); });
  };
})();
