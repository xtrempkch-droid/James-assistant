"""Pagina de conversa por texto (``/admin/chat``) -- coluna unica.

Desenho, de proposito: uma coluna so', sem barra lateral. E' o formato de "chat
gratuito": abrir, perguntar, ler. Cabecalho com o titulo e o link de login a
direita; o corpo com a conversa; o campo de mensagem no rodape.

**Por que no painel e nao no Hub.** Quem fala com ``/v1/ask`` e' o servidor do
painel, com a chave do aparelho lida de ``/config/devices.json``. O navegador
recebe so' o texto da resposta -- abrir o codigo-fonte da pagina nao entrega
chave nenhuma, e entrar exige a senha do painel.

**Por que prioridade baixa.** Texto e' conveniencia; voz e' o produto. O painel
manda ``priority: "low"`` em cada pedido, e o Hub recusa o pedido enquanto
houver um pedido de prioridade maior em curso, alem de limitar os tokens da
resposta (ver ``hub.api.LOW_PRIORITY_MAX_TOKENS``). Na pratica: o chat nunca
segura a voz do comodo, e quando o assistente esta' ocupado a pagina diz isso
com o tempo de espera em vez de rodar um "pensando..." eterno.
"""

from __future__ import annotations

import html
import json

from hub.admin_ui import render_page, stylesheet


def _esc(value: object) -> str:
    """Escapa texto para HTML."""
    return html.escape(str(value), quote=True)


def html_chat(data: dict) -> str:
    """Pagina de conversa. ``data`` traz usuario, papel, CSRF e aparelhos."""
    devices = data.get("devices") or []
    selected = str(data.get("selected_device") or "")
    has_device = any(device.get("enabled") for device in devices)

    # Saudacao vinda de greetings.yaml (pelo Hub do painel). Sem ela -- config
    # ausente -- fica a frase fixa: nunca abrir a conversa sem nada na tela.
    greeting = str(data.get("greeting") or "").strip() or "Como posso lhe ajudar?"
    bootstrap = json.dumps({"csrf": data["csrf"], "device": selected})
    head = (f'<meta name="csrf-token" content="{_esc(data["csrf"])}">'
            f"<style>{CHAT_CSS}</style>")

    warning = ""
    if not has_device:
        warning = ('<p class="msg err">Nenhum aparelho habilitado em '
                   "<code>devices.json</code>. Sem aparelho nao existe chave de "
                   "API para conversar -- habilite um na aba "
                   '<a href="/admin/">Aparelhos</a> do painel.</p>')
    disabled = "" if has_device else " disabled"

    body = (
        '<noscript><div class="note">A conversa precisa de JavaScript '
        "ligado.</div></noscript>"
        '<div class="page">'
        "<header class=\"top\">"
        "<h1>Conversa interativa</h1>"
        '<div class="top-right">'
        # O pedido original: o link de login aponta para o painel. Já logado,
        # /admin/login redireciona para /admin/ -- então o mesmo link serve
        # para entrar ou para ir ao painel.
        '<a href="/admin/login" id="login-link">login</a>'
        "</div>"
        "</header>"
        '<main class="thread" id="thread">'
        f"{warning}"
        '<div class="row bot" id="greeting">'
        '<div class="who">James</div>'
        f'<div class="bubble">{_esc(greeting)}</div>'
        "</div>"
        "</main>"
        '<form id="composer" class="composer" autocomplete="off">'
        '<textarea id="input" rows="1" placeholder="Mande uma mensagem…"'
        f"{disabled}></textarea>"
        f'<button type="submit" class="primary" id="send"{disabled}>Enviar</button>'
        "</form>"
        '<p class="foot">Texto tem prioridade baixa: quando alguem fala com o '
        "assistente, sua mensagem espera.</p>"
        "</div>"
        '<script id="bootstrap" type="application/json">'
        f"{bootstrap}</script>"
        f"<script>{CHAT_JS}</script>"
    )
    return render_page("Conversa interativa - James-assistant", body, head)


# A folha do painel e' reaproveitada (mesmas cores, mesma fonte); o que esta'
# aqui e' so' o esqueleto de uma coluna.
CHAT_CSS = stylesheet() + """
body { height:100vh; overflow:hidden; background:var(--bg); }
.page { display:flex; flex-direction:column; height:100vh;
        max-width:820px; margin:0 auto; background:var(--card);
        border-left:1px solid var(--line); border-right:1px solid var(--line); }
.top { flex:0 0 auto; display:flex; align-items:center; gap:1rem;
       padding:0.85rem 1.2rem; border-bottom:1px solid var(--line);
       background:var(--card); }
.top h1 { font-size:1rem; margin:0; letter-spacing:-0.01em; }
.top-right { margin-left:auto; display:flex; align-items:center; gap:0.9rem;
             font-size:0.85rem; }
.top-right a { font-weight:600; }
.thread { flex:1 1 auto; overflow-y:auto; padding:1.4rem 1.2rem;
          display:flex; flex-direction:column; gap:1rem; }
.row { display:flex; flex-direction:column; gap:0.25rem; max-width:78%; }
.row.user { align-self:flex-end; align-items:flex-end; }
.row.bot { align-self:flex-start; align-items:flex-start; }
.who { font-size:0.72rem; color:var(--muted); padding:0 0.3rem; }
.bubble { padding:0.7rem 0.9rem; border-radius:12px; font-size:0.95rem;
          white-space:pre-wrap; overflow-wrap:anywhere; }
.row.user .bubble { background:var(--accent); color:#fff;
                    border-bottom-right-radius:4px; }
.row.bot .bubble { background:var(--bg); border:1px solid var(--line);
                   border-bottom-left-radius:4px; }
.row.bot .bubble.pending { color:var(--muted); font-style:italic; }
.row.sys { align-self:center; max-width:100%; }
.row.sys .bubble { background:var(--warnbg); color:var(--warn);
                   border:1px solid #ecd9a3; font-size:0.85rem; }
.composer { flex:0 0 auto; display:flex; gap:0.55rem; align-items:flex-end;
            padding:0.7rem 1.2rem 0.35rem; border-top:1px solid var(--line);
            background:var(--card); }
.composer textarea { flex:1; resize:none; font:inherit; font-size:0.95rem;
                     padding:0.65rem 0.8rem; border:1px solid var(--line);
                     border-radius:10px; background:var(--bg); color:inherit;
                     max-height:9rem; min-height:2.8rem; }
.composer textarea:focus { outline:2px solid var(--accent); outline-offset:-1px; }
.foot { flex:0 0 auto; text-align:center; font-size:0.72rem; color:var(--muted);
        padding:0 1rem 0.7rem; margin:0; background:var(--card); }
@media (max-width: 720px) {
  .page { border:0; }
  .thread { padding:1rem 0.85rem; }
  .row { max-width:88%; }
  .composer { padding:0.6rem 0.85rem 0.3rem; }
}
"""


CHAT_JS = r"""
(function () {
  "use strict";
  var boot = JSON.parse(document.getElementById("bootstrap").textContent);
  var csrf = boot.csrf;
  var input = document.getElementById("input");
  var send = document.getElementById("send");
  var thread = document.getElementById("thread");
  var form = document.getElementById("composer");
  var busy = false;
  // Estado da conversa desta pagina:
  //   windowId  -> conversa que a tela esta' mostrando (null = nenhuma ainda)
  //   resumed   -> o Hub ainda nao conhece essa janela e precisa reabri-la
  // A primeira mensagem SEMPRE abre janela nova, a menos que a pagina tenha
  // carregado uma conversa anterior e o usuario continue nela.
  var windowId = null;
  var resumed = false;

  function addRow(kind, text, who) {
    var row = document.createElement("div");
    row.className = "row " + kind;
    if (who) {
      var label = document.createElement("div");
      label.className = "who";
      label.textContent = who;
      row.appendChild(label);
    }
    var bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = text;
    row.appendChild(bubble);
    thread.appendChild(row);
    row.scrollIntoView({ block: "end" });
    return bubble;
  }

  function setBusy(on) {
    busy = on;
    if (send) { send.disabled = on; send.textContent = on ? "..." : "Enviar"; }
    if (input) { input.disabled = on; }
  }

  // Cada status pede uma acao diferente de quem esta' lendo. 429 aqui e' a
  // prioridade funcionando, nao erro: o texto diz que a voz vem primeiro.
  function explain(status, payload) {
    var detail = (payload && (payload.detail || payload.error)) || "";
    if (status === 401) {
      return "Sessao expirada. Recarregue a pagina e entre de novo.";
    }
    if (status === 0) {
      return "Nao consegui falar com o painel. O servico admin esta' rodando?";
    }
    if (status === 429) {
      var wait = (payload && payload.retry_after_s) || 15;
      return (detail || "O assistente esta' ocupado agora.") +
             " (" + wait + "s)";
    }
    if (status === 503) {
      return "O assistente ainda nao tem modelo carregado. " + detail;
    }
    if (status === 502) { return "O Hub nao respondeu. " + detail; }
    return detail || ("Falha inesperada (HTTP " + status + ").");
  }

  function clearThread() {
    var keep = document.getElementById("greeting");
    thread.innerHTML = "";
    if (keep) { thread.appendChild(keep); }
  }

  // Reabre a conversa mais recente do aparelho, se houver. E' o que faz
  // recarregar a pagina nao perder o fio -- e o que a segunda moldura do
  // desenho mostra (mensagens antigas na tela).
  function loadLastConversation() {
    fetch("/admin/api/chat/conversations?device=" + encodeURIComponent(boot.device))
      .then(function (r) { return r.json(); })
      .then(function (payload) {
        var list = (payload && payload.conversations) || [];
        if (!list.length) { return; }
        var last = list[0];
        return fetch("/admin/api/chat/history?device=" + encodeURIComponent(boot.device) +
                     "&window=" + encodeURIComponent(last.window_id))
          .then(function (r) { return r.json(); })
          .then(function (history) {
            if (!history || history.ok !== true || !(history.messages || []).length) {
              return;
            }
            var greeting = document.getElementById("greeting");
            if (greeting) { greeting.remove(); }
            history.messages.forEach(function (m) {
              addRow(m.role === "user" ? "user" : "bot", m.text,
                     m.role === "user" ? "você" : "James");
            });
            windowId = last.window_id;
            // O Hub esqueceu essa janela (ela expirou ou o servico reiniciou):
            // a proxima mensagem pede para reabri-la a partir do raw, para o
            // modelo continuar de onde a conversa parou.
            resumed = true;
          });
      })
      .catch(function () { /* sem historico: fica so' a saudacao */ });
  }

  function autoGrow() {
    if (!input) { return; }
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 144) + "px";
  }

  function ask(text) {
    setBusy(true);
    addRow("user", text, "você");
    var pending = addRow("bot", "pensando...", "James");
    pending.classList.add("pending");

    var payload = { message: text, device_id: boot.device };
    if (windowId && resumed) {
      // Continua a conversa da tela: o Hub reconstroi a janela a partir do raw.
      payload.resume_window = windowId;
    } else if (!windowId) {
      payload.new_window = true;
    }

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
        addRow("sys", explain(result.status, result.payload));
        return;
      }
      if (!windowId) {
        var greeting = document.getElementById("greeting");
        if (greeting) { greeting.remove(); }
      }
      windowId = result.payload.window_id || windowId;
      resumed = false;
      addRow("bot", result.payload.response_text || "(resposta vazia)", "James");
    }).catch(function () {
      pending.parentNode.remove();
      addRow("sys", explain(0, {}));
    }).then(function () {
      setBusy(false);
      if (input) { input.focus(); }
    });
  }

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

  if (boot.device) { loadLastConversation(); }
})();
"""
