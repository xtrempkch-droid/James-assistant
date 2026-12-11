"""Pagina de conversa por texto (``/admin/chat``), no formato ChatGPT.

Tres decisoes que explicam o resto do arquivo:

**Por que no painel e nao no Hub.** Quem fala com ``/v1/ask`` e' o servidor do
painel, com a chave do aparelho lida de ``/config/devices.json``. O navegador
recebe so' o texto da resposta -- abrir o codigo-fonte da pagina nao entrega
chave nenhuma. Alem disso a sessao do painel ja' existe: um segundo login na
mesma maquina so' criaria mais um lugar para errar a senha.

**Por que a barra lateral le' ``/memoria/raw``.** O historico mostrado e' o
mesmo que o assistente gravou, nao um caderninho paralelo que poderia divergir.
Se a retencao apagar uma conversa, ela some da barra -- que e' a verdade.

**Por que "continuar" pede ao Hub em vez de reenviar o historico.** Mandar o
historico do navegador para o modelo permitiria injetar contexto falso no
pedido. Em vez disso o Hub reconstroi a janela a partir do raw
(``/v1/windows/resume``), entao o contexto vem do disco, nao do cliente.
"""

from __future__ import annotations

import html
import json

from hub.admin_ui import render_page, stylesheet

# Aparelho desabilitado nao aparece no seletor: o Hub nao tem sessao para ele.
# MAX_SIDEBAR_ITEMS porque a barra e' para navegar, nao para arquivar.
MAX_SIDEBAR_ITEMS = 100


def _esc(value: object) -> str:
    """Escapa texto para HTML."""
    return html.escape(str(value), quote=True)


def _device_options(devices: list[dict], selected: str) -> str:
    """``<option>`` por aparelho habilitado."""
    options: list[str] = []
    for device in devices:
        device_id = str(device.get("device_id") or "")
        if not device_id or not device.get("enabled"):
            continue
        name = str(device.get("display_name") or device_id)
        marked = " selected" if device_id == selected else ""
        options.append(
            f'<option value="{_esc(device_id)}"{marked}>{_esc(name)}</option>')
    if not options:
        options.append('<option value="">(nenhum aparelho habilitado)</option>')
    return "".join(options)


def _conversation_items(conversations: list[dict], selected: str) -> str:
    """``<button>`` por conversa da barra lateral."""
    if not conversations:
        return ('<p class="side-empty">Nenhuma conversa ainda. '
                "A primeira pergunta aparece aqui.</p>")
    items: list[str] = []
    for item in conversations[:MAX_SIDEBAR_ITEMS]:
        window_id = str(item.get("window_id") or "")
        title = str(item.get("title") or "(sem texto)")
        turns = item.get("turns")
        last = str(item.get("last_ts") or "")
        day = last[:10] if len(last) >= 10 else last
        active = " active" if window_id == selected else ""
        items.append(
            f'<button type="button" class="conv{active}" data-window="{_esc(window_id)}">'
            f'<span class="conv-title">{_esc(title)}</span>'
            f'<span class="conv-meta">{_esc(day)} · {_esc(turns)} turno'
            f'{"" if turns == 1 else "s"}</span>'
            "</button>")
    return "".join(items)


def html_chat(data: dict) -> str:
    """Pagina de conversa. ``data`` traz usuario, papel, CSRF, aparelhos e historico."""
    devices = data.get("devices") or []
    selected = str(data.get("selected_device") or "")
    conversations = data.get("conversations") or []
    has_device = any(device.get("enabled") for device in devices)

    bootstrap = json.dumps({
        "csrf": data["csrf"],
        "device": selected,
    })
    head = (f'<meta name="csrf-token" content="{_esc(data["csrf"])}">'
            f"<style>{CHAT_CSS}</style>")

    warning = ""
    if not has_device:
        warning = ("<p class=\"msg err\">Nenhum aparelho habilitado em "
                   "<code>devices.json</code>. Sem aparelho nao existe chave de "
                   "API para conversar -- habilite um na aba "
                   '<a href="/admin/">Aparelhos</a> do painel.</p>')
    disabled = "" if has_device else " disabled"

    body = (
        '<noscript><div class="note">A conversa precisa de JavaScript '
        "ligado.</div></noscript>"
        '<div class="shell">'
        "<aside class=\"side\">"
        '<div class="side-head">'
        '<a class="brand" href="/admin/">James<span>-assistant</span></a>'
        "</div>"
        '<button type="button" id="new-chat" class="new-chat"'
        + disabled + ">+ Conversa nova</button>"
        '<label class="side-device"><span>Aparelho</span>'
        f'<select id="device">{_device_options(devices, selected)}</select></label>'
        '<div class="side-label">Recentes</div>'
        f'<div class="conv-list" id="conv-list">{_conversation_items(conversations, "")}</div>'
        '<div class="side-foot">'
        f'<span class="who">{_esc(data["username"])}</span>'
        '<a href="/admin/">Painel</a>'
        '<a href="/admin/logout">Sair</a>'
        "</div>"
        "</aside>"
        "<main class=\"chat\">"
        '<div class="chat-head">'
        '<button type="button" id="side-toggle" aria-label="Abrir a lista de '
        'conversas">☰</button>'
        f'<h1 id="chat-title">Conversa nova</h1>'
        '<span id="window-info" class="hint"></span>'
        "</div>"
        f"{warning}"
        '<div id="messages" class="messages" aria-live="polite">'
        '<div class="empty" id="empty-state">'
        "<h2>Pergunte alguma coisa</h2>"
        "<p>O assistente responde daqui mesmo, sem terminal. A conversa fica "
        "salva e aparece na lista ao lado.</p>"
        "</div></div>"
        '<form id="composer" class="composer" autocomplete="off">'
        '<textarea id="input" rows="1" placeholder="Mande uma mensagem…"'
        f"{disabled}></textarea>"
        f'<button type="submit" class="primary" id="send"{disabled}>Enviar</button>'
        "</form>"
        '<p class="disclaimer">Roda na sua rede, sem internet. '
        "Pode errar: confira o que for importante.</p>"
        "</main>"
        "</div>"
        '<script id="bootstrap" type="application/json">'
        f"{bootstrap}</script>"
        f"<script>{CHAT_JS}</script>"
    )
    return render_page("Conversa - James-assistant", body, head)


# A folha do painel e' reaproveitada (mesmas cores, mesma fonte); o que esta'
# aqui e' so' o esqueleto de duas colunas que a conversa precisa.
CHAT_CSS = stylesheet() + """
body { height:100vh; overflow:hidden; }
.shell { display:flex; height:100vh; }
.side { width:250px; flex:0 0 250px; background:var(--card);
        border-right:1px solid var(--line); display:flex; flex-direction:column;
        padding:0.7rem 0.6rem; gap:0.6rem; }
.side-head { padding:0.2rem 0.3rem 0.1rem; }
.brand { font-weight:700; color:var(--fg); text-decoration:none; font-size:0.98rem; }
.brand span { color:var(--muted); font-weight:500; }
.new-chat { width:100%; text-align:left; border:1px solid var(--line);
            background:var(--bg); font-weight:600; }
.side-device { display:flex; flex-direction:column; gap:0.15rem; margin:0;
               font-size:0.78rem; color:var(--muted); }
.side-device select { width:100%; font:inherit; font-size:0.82rem;
                      padding:0.3rem 0.35rem; border:1px solid var(--line);
                      border-radius:6px; background:var(--card); color:var(--fg); }
.side-label { font-size:0.7rem; text-transform:uppercase;
              letter-spacing:0.07em; color:var(--muted); padding:0 0.3rem; }
.conv-list { flex:1; overflow-y:auto; display:flex; flex-direction:column;
             gap:0.12rem; margin:0 -0.15rem; padding:0 0.15rem; }
.conv { display:flex; flex-direction:column; align-items:flex-start; gap:0.1rem;
        border:0; background:none; text-align:left; padding:0.45rem 0.5rem;
        border-radius:7px; cursor:pointer; width:100%; }
.conv:hover { background:var(--bg); }
.conv.active { background:#e8effc; }
.conv-title { font-size:0.85rem; color:var(--fg); max-width:100%;
              overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.conv-meta { font-size:0.7rem; color:var(--muted); }
.side-empty { font-size:0.78rem; color:var(--muted); padding:0.4rem; margin:0; }
.side-foot { display:flex; gap:0.6rem; align-items:center; font-size:0.78rem;
             color:var(--muted); border-top:1px solid var(--line);
             padding-top:0.55rem; flex-wrap:wrap; }
.side-foot .who { font-weight:600; color:var(--fg); }
.chat { flex:1; display:flex; flex-direction:column; min-width:0; }
.chat-head { display:flex; align-items:baseline; gap:0.7rem; padding:0.8rem 1.2rem;
             border-bottom:1px solid var(--line); background:var(--card); }
.chat-head h1 { font-size:0.95rem; margin:0; }
.messages { flex:1; overflow-y:auto; padding:1.1rem 1.2rem;
            display:flex; flex-direction:column; gap:0.9rem; }
.empty { margin:auto; text-align:center; color:var(--muted); max-width:22rem; }
.empty h2 { font-size:1.05rem; color:var(--fg); margin:0 0 0.4rem; }
.empty p { font-size:0.86rem; margin:0; }
.msg-row { display:flex; gap:0.6rem; align-items:flex-start; }
.msg-row.user { justify-content:flex-end; }
.msg-body { max-width:min(46rem, 82%); padding:0.6rem 0.85rem; border-radius:12px;
            white-space:pre-wrap; overflow-wrap:anywhere; font-size:0.93rem; }
.msg-row.user .msg-body { background:var(--accent); color:#fff;
                          border-bottom-right-radius:4px; }
.msg-row.assistant .msg-body { background:var(--card); border:1px solid var(--line);
                               border-bottom-left-radius:4px; }
.msg-row.assistant .msg-body.pending { color:var(--muted); font-style:italic; }
.avatar { width:1.6rem; height:1.6rem; border-radius:50%; background:var(--bg);
          border:1px solid var(--line); display:flex; align-items:center;
          justify-content:center; font-size:0.7rem; color:var(--muted);
          flex:0 0 1.6rem; }
.msg-row.user .avatar { display:none; }
.sys-row { align-self:center; background:var(--warnbg); color:var(--warn);
           border:1px solid #ecd9a3; border-radius:8px; padding:0.5rem 0.7rem;
           font-size:0.83rem; max-width:100%; }
.composer { display:flex; gap:0.55rem; align-items:flex-end; padding:0.7rem 1.2rem 0.2rem;
            border-top:1px solid var(--line); background:var(--card); }
.composer textarea { flex:1; resize:none; font:inherit; font-size:0.93rem;
                     padding:0.6rem 0.75rem; border:1px solid var(--line);
                     border-radius:10px; background:var(--bg); color:inherit;
                     max-height:9rem; min-height:2.6rem; }
.composer textarea:focus { outline:2px solid var(--accent); outline-offset:-1px; }
.disclaimer { text-align:center; font-size:0.72rem; color:var(--muted);
              padding:0.35rem 1rem 0.6rem; margin:0; background:var(--card); }
/* Escondido por padrao e mostrado SO' no media query abaixo. A ordem importa:
   a regra de ID fora do @media, vindo depois, venceria por ser mais tardia e o
   botao nunca apareceria no celular -- que e' justamente onde ele e' a unica
   forma de abrir a gaveta. */
#side-toggle { display:none; margin-right:0.2rem; }
@media (max-width: 720px) {
  .side { position:fixed; inset:0 auto 0 0; z-index:20; width:82vw;
          box-shadow:0 0 0 100vw rgba(0,0,0,0.35); transform:translateX(-100%);
          transition:transform 0.15s ease; }
  .side.open { transform:none; }
  .chat-head { padding-left:0.7rem; }
  #side-toggle { display:inline-flex; }
}
"""


CHAT_JS = r"""
(function () {
  "use strict";
  var boot = JSON.parse(document.getElementById("bootstrap").textContent);
  var csrf = boot.csrf;
  var device = document.getElementById("device");
  var input = document.getElementById("input");
  var send = document.getElementById("send");
  var list = document.getElementById("messages");
  var info = document.getElementById("window-info");
  var title = document.getElementById("chat-title");
  var convList = document.getElementById("conv-list");
  var newChat = document.getElementById("new-chat");
  var busy = false;

  // Conversa aberta nesta tela. `windowId` null = conversa nova ainda nao
  // enviada. `startFresh` marca "o proximo envio abre janela nova".
  var windowId = null;
  var startFresh = false;
  var resumePending = false;

  function clearMessages() {
    list.innerHTML = "";
  }

  function addMessage(role, text) {
    var row = document.createElement("div");
    row.className = "msg-row " + role;
    var avatar = document.createElement("div");
    avatar.className = "avatar";
    avatar.textContent = role === "assistant" ? "JA" : "eu";
    var body = document.createElement("div");
    body.className = "msg-body";
    body.textContent = text;
    if (role === "assistant") { row.appendChild(avatar); }
    row.appendChild(body);
    list.appendChild(row);
    row.scrollIntoView({ block: "end" });
    return body;
  }

  function addSystem(text) {
    var row = document.createElement("div");
    row.className = "sys-row";
    row.textContent = text;
    list.appendChild(row);
    row.scrollIntoView({ block: "end" });
    return row;
  }

  function setBusy(on) {
    busy = on;
    if (send) { send.disabled = on; send.textContent = on ? "..." : "Enviar"; }
    if (input) { input.disabled = on; }
  }

  function setActiveConv(id) {
    windowId = id;
    Array.prototype.forEach.call(convList.querySelectorAll(".conv"), function (btn) {
      btn.classList.toggle("active", btn.dataset.window === id);
    });
  }

  // Cada status manda o operador para um lugar diferente do sistema; uma
  // mensagem generica faria ele procurar no lugar errado.
  function explain(status, payload) {
    var detail = (payload && (payload.detail || payload.error)) || "";
    if (status === 401) {
      return "Sessao expirada. Recarregue a pagina e entre de novo.";
    }
    if (status === 0) {
      return "Nao consegui falar com o painel. O servico admin esta' rodando?";
    }
    if (status === 502) { return "O Hub nao respondeu. " + detail; }
    if (status === 503) {
      return "O assistente ainda nao tem modelo carregado. " + detail;
    }
    if (status === 429) { return "O assistente esta' ocupado agora. " + detail; }
    if (status === 404) {
      return "Esta conversa nao esta' mais no historico (a retencao pode te-la " +
             "apagado). Comece uma conversa nova.";
    }
    return detail || ("Falha inesperada (HTTP " + status + ").");
  }

  function refreshConversations() {
    if (!device || !device.value) { return; }
    fetch("/admin/api/chat/conversations?device=" + encodeURIComponent(device.value))
      .then(function (r) { return r.json(); })
      .then(function (payload) {
        if (!payload || payload.ok !== true) { return; }
        var items = payload.conversations || [];
        convList.innerHTML = "";
        if (!items.length) {
          var empty = document.createElement("p");
          empty.className = "side-empty";
          empty.textContent = "Nenhuma conversa ainda. A primeira pergunta " +
                              "aparece aqui.";
          convList.appendChild(empty);
          return;
        }
        items.forEach(function (item) {
          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "conv";
          btn.dataset.window = item.window_id;
          var t = document.createElement("span");
          t.className = "conv-title";
          t.textContent = item.title;
          var meta = document.createElement("span");
          meta.className = "conv-meta";
          var day = (item.last_ts || "").slice(0, 10);
          meta.textContent = day + " · " + item.turns + " turno" +
                             (item.turns === 1 ? "" : "s");
          btn.appendChild(t);
          btn.appendChild(meta);
          btn.addEventListener("click", function () { openConversation(item); });
          convList.appendChild(btn);
        });
        setActiveConv(windowId);
      })
      .catch(function () { /* barra lateral e' secundaria: falha silenciosa */ });
  }

  function openConversation(item) {
    if (busy) { return; }
    startFresh = false;
    clearMessages();
    title.textContent = item.title || "Conversa";
    if (info) { info.textContent = ""; }
    fetch("/admin/api/chat/history?device=" + encodeURIComponent(device.value) +
          "&window=" + encodeURIComponent(item.window_id))
      .then(function (r) { return r.json(); })
      .then(function (payload) {
        if (!payload || payload.ok !== true) {
          addSystem(explain(200, payload));
          return;
        }
        (payload.messages || []).forEach(function (m) {
          addMessage(m.role, m.text);
        });
        setActiveConv(item.window_id);
        windowId = item.window_id;
        // O Hub ainda nao sabe desta janela: ele vai reabre-la a partir do raw
        // no proximo envio. Sem isso, o modelo responderia como primeira
        // mensagem enquanto a tela mostra o historico inteiro.
        resumePending = true;
        addSystem("Conversa do historico. A proxima mensagem continua de onde " +
                  "ela parou.");
        if (input) { input.focus(); }
      })
      .catch(function () { addSystem(explain(0, {})); });
  }

  function ask(text) {
    setBusy(true);
    var empty = document.getElementById("empty-state");
    if (empty) { empty.remove(); }
    addMessage("user", text);
    // Titulo vem da primeira pergunta. Vale tanto para a conversa nova
    // recem-criada quanto para a primeira mensagem depois de trocar de
    // aparelho -- nos dois casos ainda nao existe janela.
    if (!windowId) { title.textContent = text.slice(0, 60); }
    var pending = addMessage("assistant", "pensando...");
    pending.classList.add("pending");

    var payload = { message: text, device_id: device ? device.value : "",
                    new_window: startFresh };
    if (!startFresh && windowId && resumePending) {
      payload.resume_window = windowId;
    }
    var sentFresh = startFresh;
    startFresh = false;

    fetch("/admin/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json().catch(function () { return {}; })
        .then(function (body) { return { status: response.status, payload: body }; });
    }).then(function (result) {
      pending.parentNode.remove();
      if (result.status !== 200 || !result.payload || result.payload.ok !== true) {
        addSystem(explain(result.status, result.payload));
        return;
      }
      addMessage("assistant", result.payload.response_text || "(resposta vazia)");
      windowId = result.payload.window_id || windowId;
      resumePending = false;
      if (info && result.payload.turn_num) {
        info.textContent = "turno " + result.payload.turn_num;
      }
      setActiveConv(windowId);
      if (sentFresh) { refreshConversations(); }
    }).catch(function () {
      pending.parentNode.remove();
      addSystem(explain(0, {}));
    }).then(function () {
      setBusy(false);
      if (input) { input.focus(); }
    });
  }

  var form = document.getElementById("composer");
  if (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (busy || !input) { return; }
      var text = input.value.trim();
      if (!text) { return; }
      input.value = "";
      autoGrow();
      ask(text);
    });
  }

  function autoGrow() {
    if (!input) { return; }
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 144) + "px";
  }

  if (input) {
    input.addEventListener("input", autoGrow);
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        if (form) { form.requestSubmit(); }
      }
    });
    input.focus();
  }

  if (newChat) {
    newChat.addEventListener("click", function () {
      if (busy) { return; }
      startFresh = true;
      resumePending = false;
      windowId = null;
      clearMessages();
      title.textContent = "Conversa nova";
      if (info) { info.textContent = ""; }
      setActiveConv(null);
      var empty = document.createElement("div");
      empty.className = "empty";
      empty.innerHTML = "<h2>Pergunte alguma coisa</h2><p>O assistente " +
                        "responde daqui mesmo, sem terminal.</p>";
      list.appendChild(empty);
      if (input) { input.focus(); }
    });
  }

  if (device) {
    device.addEventListener("change", function () {
      // Cada aparelho tem a propria janela no Hub; trocar de aparelho nao
      // pode continuar mostrando a conversa do outro.
      startFresh = false;
      resumePending = false;
      windowId = null;
      clearMessages();
      title.textContent = "Conversa nova";
      if (info) { info.textContent = ""; }
      refreshConversations();
      if (input) { input.focus(); }
    });
  }

  // Em tela estreita a barra lateral fica fora do ecra (CSS); este botao e' a
  // unica forma de abri-la.
  var sideToggle = document.getElementById("side-toggle");
  var side = document.querySelector(".side");
  if (sideToggle && side) {
    sideToggle.addEventListener("click", function () {
      side.classList.toggle("open");
    });
    // Tocar numa conversa fecha a gaveta, senao ela cobre a conversa aberta.
    side.addEventListener("click", function (event) {
      if (event.target.closest && event.target.closest(".conv")) {
        side.classList.remove("open");
      }
    });
  }

  refreshConversations();
})();
"""
