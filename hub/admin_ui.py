"""Renderizacao HTML do painel (``hub.admin``).

Separado de ``hub/admin.py`` de proposito: la' vive estado, sessao e roteamento;
aqui vive markup. O painel de um morador e o de um administrador mostram coisas
diferentes, e essa diferenca e' decidida **no servidor**: as secoes que o papel
nao pode usar nem sequer sao enviadas ao navegador. Esconder por CSS/JS nao
seria seguranca, seria decoracao.

Toda escrita continua sendo barrada de novo na camada de rota
(``hub.admin.AdminRequestHandler._require_auth(minimum_role=...)``), porque o
navegador nao e' confiavel: um ``fetch`` a mao passa por cima de qualquer coisa
feita aqui.
"""

from __future__ import annotations

import html
import json

from hub.users import ROLE_ADMIN

# Titulo e subtitulo de cada aba, na ordem em que aparecem.
TABS_COMMON = (
    ("inicio", "Início", "Como o assistente está agora"),
    ("componentes", "Voz e componentes", "Instalar e ver o estado do que faz o som"),
    ("aparelhos", "Aparelhos", "Nome, liga/desliga e para onde vai o som"),
    ("saudacoes", "Saudações", "O que ele fala quando você chama"),
    ("senha", "Minha senha", "Trocar a sua senha de acesso"),
)
TABS_ADMIN = (
    ("modelo", "Modelo", "Baixar o arquivo que faz o assistente responder"),
    ("contas", "Contas", "Quem pode entrar no painel e com qual poder"),
    ("sistema", "Sistema", "Modelos, prioridades, rede e busca"),
)

_CSS = """
:root { --fg:#1c1c1e; --muted:#6b6b70; --line:#d8d8dc; --bg:#f6f6f8;
        --card:#fff; --accent:#1a56db; --ok:#0a7f3f; --err:#b3261e;
        --warn:#8a6100; --warnbg:#fff6dd; }
* { box-sizing: border-box; }
body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
       margin:0; background:var(--bg); color:var(--fg); line-height:1.45; }
header { background:var(--card); border-bottom:1px solid var(--line);
         padding:0.9rem 1.2rem; display:flex; align-items:center; gap:1rem;
         flex-wrap:wrap; }
header h1 { font-size:1.05rem; margin:0; letter-spacing:-0.01em; }
.badge { font-size:0.72rem; text-transform:uppercase; letter-spacing:0.06em;
         padding:0.2rem 0.5rem; border-radius:999px; border:1px solid var(--line);
         color:var(--muted); background:var(--bg); }
.badge.admin { color:#7a2ea8; border-color:#d9c2ea; background:#f7effd; }
.badge.user { color:#0a5f7f; border-color:#bcdcea; background:#eef8fc; }
header .right { margin-left:auto; display:flex; align-items:center; gap:0.6rem;
                font-size:0.85rem; color:var(--muted); }
header .top-link { font-weight:600; }
.hint.small { font-size:0.78rem; color:var(--muted); margin-top:-0.4rem; }
.msg.warn { color:var(--warn); background:var(--warnbg); border:1px solid #f0d99a;
            border-radius:8px; padding:0.55rem 0.7rem; font-size:0.85rem;
            margin:0 0 0.7rem; }
nav { background:var(--card); border-bottom:1px solid var(--line);
      padding:0 1.2rem; display:flex; gap:0.2rem; overflow-x:auto; }
.tab-btn { border:0; background:none; padding:0.75rem 0.9rem; cursor:pointer;
           font:inherit; font-size:0.9rem; color:var(--muted);
           border-bottom:2px solid transparent; white-space:nowrap; }
.tab-btn:hover { color:var(--fg); }
.tab-btn.active { color:var(--accent); border-bottom-color:var(--accent);
                  font-weight:600; }
main { max-width:1000px; margin:0 auto; padding:1.4rem 1.2rem 4rem; }
main h2 { font-size:1.15rem; margin:0 0 0.2rem; letter-spacing:-0.01em; }
.hint { color:var(--muted); font-size:0.87rem; margin:0 0 1rem; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px;
        padding:1rem 1.1rem; margin-bottom:1.1rem; }
.card h3 { font-size:0.95rem; margin:0 0 0.6rem; }
.grid { display:grid; gap:0.7rem; grid-template-columns:repeat(auto-fit,
        minmax(150px,1fr)); }
.stat { background:var(--card); border:1px solid var(--line); border-radius:10px;
        padding:0.8rem 0.9rem; }
.stat .k { font-size:0.75rem; color:var(--muted); text-transform:uppercase;
           letter-spacing:0.05em; }
.stat .v { font-size:1.3rem; font-weight:600; margin-top:0.15rem; }
table { width:100%; border-collapse:collapse; font-size:0.9rem; }
th { text-align:left; font-size:0.75rem; text-transform:uppercase;
     letter-spacing:0.05em; color:var(--muted); font-weight:600;
     padding:0.4rem 0.5rem; border-bottom:1px solid var(--line); }
td { padding:0.45rem 0.5rem; border-bottom:1px solid var(--line);
     vertical-align:middle; }
tr:last-child td { border-bottom:0; }
input[type=text], input[type=password], input[type=number], textarea, select {
  font:inherit; font-size:0.9rem; padding:0.4rem 0.5rem; border-radius:7px;
  border:1px solid var(--line); background:#fff; color:var(--fg); width:100%; }
input:focus, textarea:focus, select:focus { outline:2px solid #cfe0ff;
  border-color:var(--accent); }
textarea { min-height:220px; font-family:ui-monospace, SFMono-Regular, Menlo,
           monospace; font-size:0.82rem; line-height:1.5; }
label.field { display:block; margin-bottom:0.55rem; }
label.field > span { display:block; font-size:0.8rem; color:var(--muted);
                     margin-bottom:0.15rem; }
button { font:inherit; font-size:0.88rem; padding:0.42rem 0.85rem;
         border-radius:7px; border:1px solid var(--line); background:#fff;
         color:var(--fg); cursor:pointer; }
button:hover { background:var(--bg); }
button.primary { background:var(--accent); border-color:var(--accent);
                 color:#fff; font-weight:600; }
button.primary:hover { filter:brightness(1.08); }
button.danger { color:var(--err); border-color:#e8bdba; }
button.danger:hover { background:#fdf1f0; }
button.small { font-size:0.8rem; padding:0.25rem 0.55rem; }
.row { display:flex; gap:0.5rem; align-items:center; flex-wrap:wrap; }
.right { margin-left:auto; }
.msg { font-size:0.85rem; margin-left:0.6rem; }
.msg.ok { color:var(--ok); } .msg.err { color:var(--err); }
.note { background:var(--warnbg); border:1px solid #f0d99a; color:var(--warn);
        border-radius:8px; padding:0.7rem 0.85rem; font-size:0.86rem;
        margin-bottom:1rem; }
.mono { font-family:ui-monospace, SFMono-Regular, Menlo, monospace;
        font-size:0.82rem; background:var(--bg); border:1px solid var(--line);
        border-radius:7px; padding:0.5rem 0.65rem; display:block;
        overflow-x:auto; white-space:pre; }
.item { display:flex; gap:0.4rem; align-items:center; margin-bottom:0.4rem; }
.item input { flex:1; }
.muted { color:var(--muted); font-size:0.82rem; }
.hidden { display:none !important; }
.dl { margin:0.5rem 0 0; }
.bar { background:#e6e6ea; border-radius:999px; height:9px; overflow:hidden;
       margin-top:0.35rem; }
.bar > span { display:block; height:100%; background:var(--accent);
              transition:width 0.4s ease; }
.badge.ok { color:#0a7f3f; border-color:#bfe3cd; background:#eef8f2; }
.badge.warn { color:#8a6100; border-color:#f0d99a; background:var(--warnbg); }
.badge.err { color:var(--err); border-color:#e8bdba; background:#fdf1f0; }
.badge.muted { color:var(--muted); }
"""


def _esc(value: object) -> str:
    """Escapa para HTML; ``None`` vira string vazia."""
    return html.escape("" if value is None else str(value))


def _embed_json(payload: object) -> str:
    """JSON seguro dentro de ``<script type="application/json">``.

    ``<``, ``>`` e ``&`` viram escapes ``\\u00XX``: sao JSON valido e impedem que
    um texto de saudacao contendo ``</script>`` feche a tag.
    """
    text = json.dumps(payload, ensure_ascii=False)
    return (text.replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026"))


def _page(title: str, body: str, head_extra: str = "") -> str:
    """Envelopa ``body`` no documento HTML minimo."""
    return (
        '<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_esc(title)}</title><style>{_CSS}</style>{head_extra}"
        f"</head><body>{body}</body></html>"
    )


# Paginas do painel que podem ser destino de um login. Lista fechada: `next`
# vem do navegador, entao aceitar qualquer string seria redirecionamento aberto.
NEXT_CHAT = "/admin/chat"
NEXT_PANEL = "/admin/"
ALLOWED_NEXT = (NEXT_PANEL, NEXT_CHAT)


def render_page(title: str, body: str, head_extra: str = "") -> str:
    """Documento HTML completo; API publica para as outras paginas do painel.

    Existe para ``hub/chat_ui.py`` reaproveitar a mesma folha de estilo e o
    mesmo ``<head>`` sem alcancar ``_page``/``_CSS``, que sao detalhe interno
    deste modulo.
    """
    return _page(title, body, head_extra)


def stylesheet() -> str:
    """A folha de estilo do painel, para paginas que a estendem."""
    return _CSS


def html_login(error: str | None = None, next_path: str = "",
               notice: str | None = None,
               image_build: dict | None = None) -> str:
    """Formulario de login; ``error`` aparece em vermelho quando presente.

    ``next_path`` leva o destino desejado (``/admin/chat``, por exemplo) junto
    com o formulario, para quem foi mandado ao login voltar para a pagina que
    pediu em vez de cair no painel.

    ``image_build`` identifica a imagem (vem de ``/etc/james-build``) e aparece
    no rodape. E' a informacao que responde "a senha deste papel e' desta
    maquina?" sem precisar de console, SSH ou login: se o numero aqui nao for
    o mesmo do "Build:" do credentials.txt, a maquina roda OUTRA imagem e
    nenhuma senha do arquivo vai entrar.
    """
    message = f'<p class="msg err">{_esc(error)}</p>' if error else ""
    # `notice` e' diferente de `error`: bloqueio por tentativas nao significa
    # senha errada, e dizer "senha incorreta" ali faria a pessoa continuar
    # tentando com a senha certa.
    if notice:
        message = f'<p class="msg warn">{_esc(notice)}</p>' + message
    hidden = (f'<input type="hidden" name="next" value="{_esc(next_path)}">'
              if next_path else "")
    # Quem chega aqui vindo do chat precisa saber que este formulario e' o
    # caminho para conversar. "ajustar o assistente" descreve o painel, nao a
    # conversa, e faria a pessoa achar que errou de endereco.
    if next_path == NEXT_CHAT:
        subtitle = "Entre para conversar com o assistente."
    elif next_path:
        subtitle = "Entre para continuar."
    else:
        subtitle = "Entre para ajustar o assistente da casa."
    body = (
        '<main style="max-width:380px;padding-top:3rem">'
        "<h2>James-assistant</h2>"
        f'<p class="hint">{subtitle}</p>'
        # A duvida mais comum e' qual usuario: `hub` e' a conta do SISTEMA
        # (console e SSH) e nao serve no painel. Dizer isso aqui evita a
        # sequencia "tentei hub, tentei a senha do hub, tentei de novo" que
        # termina em bloqueio por tentativas.
        '<p class="hint small">Conta do painel: <b>admin</b> ou '
        '<b>morador</b>. A conta <b>hub</b> e\' do sistema (console e SSH) e '
        "nao entra aqui.</p>"

        f'<div class="card">{message}'
        '<form method="post" action="/admin/login">'
        f"{hidden}"
        '<label class="field"><span>Usuário</span>'
        '<input name="username" autocomplete="username" required autofocus></label>'
        '<label class="field"><span>Senha</span>'
        '<input name="password" type="password" autocomplete="current-password" '
        "required></label>"
        '<button type="submit" class="primary" style="width:100%">Entrar</button>'
        "</form></div>"
        # Sem console e sem login, esta e' a unica forma de saber que imagem
        # esta' rodando -- e' o que separa "senha errada" de "outra imagem".
        f"{_login_footer(image_build)}"
        "</main>"
    )
    return _page("Entrar - James-assistant", body)


def _login_footer(image_build: dict | None) -> str:
    """Rodape com a identificacao da imagem (vazio quando nao ha informacao)."""
    dados = image_build or {}
    build = str(dados.get("build") or "").strip()
    if not build:
        return ""
    commit = str(dados.get("commit") or "").strip()
    detalhe = f"build <b>{_esc(build)}</b>"
    if commit:
        detalhe += f" &middot; commit {_esc(commit)}"
    return ('<p class="hint small" id="image-build">Esta máquina: ' + detalhe +
            ".<br>Compare com a linha <b>Build:</b> do credentials.txt. "
            "Se não bater, a imagem é outra e as senhas do arquivo não "
            "servem aqui.</p>")


_JS = r"""
const BOOT = JSON.parse(document.getElementById('bootstrap').textContent);
const CSRF = BOOT.csrf;
const IS_ADMIN = BOOT.role === 'admin';

function esc(v) {
  return String(v === null || v === undefined ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

async function api(method, path, body) {
  const opts = {method: method, headers: {'X-CSRF-Token': CSRF}};
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = '/admin/login'; throw new Error('sessão expirada'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const extra = (data.errors || []).join('; ');
    throw new Error((data.error || ('erro ' + res.status)) + (extra ? ': ' + extra : ''));
  }
  return data;
}

function msg(id, text, ok) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = 'msg ' + (ok ? 'ok' : 'err');
}

function showTab(id) {
  document.querySelectorAll('.tab-panel').forEach(p => {
    p.classList.toggle('hidden', p.id !== 'tab-' + id);
  });
  document.querySelectorAll('.tab-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === id);
  });
  if (location.hash !== '#' + id) history.replaceState(null, '', '#' + id);
}

// ------------------------------- inicio ---------------------------------
function renderMetrics(data) {
  const box = document.getElementById('metrics');
  if (!data || data.degraded) {
    box.innerHTML = '<div class="note">As métricas completas ficam no processo '
      + 'do Hub. Elas aparecem aqui quando o painel roda junto do Hub; do '
      + 'contrário, veja <b>Aparelhos</b> e o status em <span class="mono">'
      + 'http://&lt;servidor&gt;:8080/v1/health</span>.</div>';
    return;
  }
  const m = data.memory || {};
  const models = data.models || {};
  const names = Object.keys(models);
  const cards = [
    ['Versão', data.version || '-'],
    ['Ligado há', (data.uptime_s || 0) + ' s'],
    ['Conversas abertas', data.windows_open || 0],
    ['Memórias guardadas', m.facts_current || 0],
    ['Arquivos brutos', m.raw_files || 0],
    ['Janelas no índice', m.windows || 0],
  ];
  let html = '<div class="grid">' + cards.map(c =>
    '<div class="stat"><div class="k">' + esc(c[0]) + '</div><div class="v">'
    + esc(c[1]) + '</div></div>').join('') + '</div>';
  if (names.length) {
    html += '<div class="card"><h3>Modelos</h3><table><tr><th>Modelo</th>'
      + '<th>Fila</th><th>Capacidade</th></tr>'
      + names.map(n => '<tr><td>' + esc(n) + '</td><td>'
        + esc(models[n].queue_size) + '</td><td>'
        + esc(models[n].queue_capacity) + '</td></tr>').join('')
      + '</table></div>';
  }
  box.innerHTML = html;
}

async function loadMetrics() {
  try { renderMetrics(await api('GET', '/admin/api/metrics')); }
  catch (err) { renderMetrics(null); }
}

// ----------------------------- componentes ------------------------------
const STATE_STYLE = {
  installed: ['ok', 'instalado'],
  queued: ['warn', 'instalando...'],
  failed: ['err', 'falhou'],
  stopped: ['warn', 'parado'],
  absent: ['muted', 'não instalado'],
  partial: ['warn', 'incompleto'],
};

function humanBytes(n) {
  n = Number(n) || 0;
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i += 1; }
  return n.toFixed(i === 0 ? 0 : 1) + ' ' + u[i];
}

function downloadFor(id) {
  return (BOOT.downloads || []).find(d => d.job_id === id) || null;
}

function downloadBar(job) {
  if (!job) return '';
  const total = job.total_bytes || 0;
  const done = job.done_bytes || 0;
  const pct = total ? Math.min(100, Math.round(done * 100 / total)) : 0;
  const speed = job.speed_bps ? humanBytes(job.speed_bps) + '/s' : '';
  let eta = '';
  if (job.eta_s) {
    const m = Math.floor(job.eta_s / 60), s = job.eta_s % 60;
    eta = m ? m + ' min ' + s + ' s restantes' : s + ' s restantes';
  }
  const label = {running: 'Baixando', queued: 'Na fila', done: 'Baixado',
                 failed: 'Falhou', cancelled: 'Cancelado'}[job.state] || job.state;
  const cancel = (job.state === 'running' || job.state === 'queued')
    ? '<button class="small" onclick="cancelDownload(\'' + job.job_id + '\')">Cancelar</button>'
    : '';
  return '<div class="dl"><div class="row"><b>' + esc(label) + '</b>'
    + '<span class="muted">' + humanBytes(done) + (total ? ' de ' + humanBytes(total) : '')
    + (speed ? ' — ' + speed : '') + (eta ? ' — ' + eta : '') + '</span>'
    + '<div class="right">' + cancel + '</div></div>'
    + '<div class="bar"><span style="width:' + pct + '%"></span></div>'
    + (job.message && job.state !== 'done'
        ? '<p class="muted" style="margin:0.3rem 0 0">' + esc(job.message) + '</p>' : '')
    + '</div>';
}

function renderComponents(list) {
  const box = document.getElementById('components-body');
  if (!box) return;
  BOOT.components = list;
  box.innerHTML = list.map(c => {
    const style = STATE_STYLE[c.state] || ['muted', c.state_label || c.state];
    const dl = downloadFor(c.id);
    let action = '';
    if (dl && (dl.state === 'running' || dl.state === 'queued')) {
      action = '';
    } else if (c.state === 'queued') {
      action = '<button class="small" onclick="viewLog(\'' + c.id
        + '\')">Ver andamento</button>';
    } else if (IS_ADMIN && c.state !== 'installed') {
      // O Kokoro tem o caminho de 1 clique: o servidor vem do repositorio e os
      // modelos sao baixados. Sem pacote local nao ha' bloqueio.
      if (c.id === 'kokoro') {
        action = kokoroBlocked()
          ? '<span class="badge err">indisponível aqui</span>'
          : '<button class="small primary" onclick="installKokoro()">'
            + 'Instalar agora</button>';
      } else if (c.can_install) {
        action = '<button class="small primary" onclick="installComponent(\''
          + c.id + '\')">Instalar agora</button>';
      } else {
        action = '<button class="small" onclick="viewLog(\'' + c.id
          + '\')">Ver o que aconteceu</button>';
      }
    } else if (c.state === 'failed' || c.state === 'stopped') {
      action = '<button class="small" onclick="viewLog(\'' + c.id
        + '\')">Ver o que aconteceu</button>';
    }

    let extra = '';
    if (c.id === 'kokoro') extra = kokoroDetail();
    const hint = (IS_ADMIN && !c.can_install && c.id !== 'kokoro'
        && (c.state === 'absent' || c.state === 'partial'))
      ? '<div class="note" style="margin:0.5rem 0 0">O pacote ainda não está no '
        + 'servidor. Copie por pendrive ou <code>scp</code> e recarregue esta '
        + 'página. Veja o item correspondente no tutorial.</div>' : '';

    return '<div class="card"><div class="row"><h3 style="margin:0">'
      + esc(c.name) + '</h3><span class="badge ' + style[0] + '">'
      + esc(style[1]) + '</span><div class="right">' + action + '</div></div>'
      + '<p class="hint" style="margin:0.4rem 0 0">' + esc(c.purpose) + '</p>'
      + (c.detail ? '<p class="muted">' + esc(c.detail) + '</p>' : '')
      + extra + hint + '</div>';
  }).join('') || '<p class="muted">Nada a mostrar.</p>';
}

function kokoroBlocked() {
  const offer = BOOT.kokoro || {};
  return offer.blocked_reason || '';
}

function kokoroDetail() {
  const offer = BOOT.kokoro;
  if (!offer) return '';
  if (offer.blocked_reason) {
    // Nao adianta baixar nem enviar: este ambiente nao roda o motor da voz.
    // Dizer isso AQUI evita 356 MB de transferencia inutil.
    return '<div class="note" style="margin-top:0.5rem"><b>Não é possível '
      + 'instalar a voz nesta instalação.</b><br>' + esc(offer.blocked_reason)
      + '<br><br>O assistente continua funcionando por texto; sem a voz ele '
      + 'não fala as respostas.</div>';
  }
  if (!offer.items || !offer.items.length) return '';
  const dl = downloadFor('kokoro');
  if (dl && dl.state !== 'done') return downloadBar(dl);
  const quando = {github: 'versão mais recente (consultada agora)',
                  cache: 'versão mais recente (verificada nas últimas 6 h)',
                  fallback: 'versão fixa de reserva'}[offer.source] || offer.source;
  const linhas = offer.items.map(it => '<li class="muted">' + esc(it.name)
    + ' — ' + humanBytes(it.size_bytes) + '</li>').join('');
  const avisos = (offer.notes || []).map(n => '<p class="muted">' + esc(n) + '</p>').join('');
  const refresh = IS_ADMIN
    ? '<button class="small" onclick="refreshKokoro()">Verificar de novo</button>' : '';
  const py = offer.python_ok ? '' : '<div class="note">Este servidor usa Python '
    + esc(offer.python_version) + ', e a voz precisa de 3.10 ou mais novo.</div>';
  return '<div style="margin-top:0.6rem"><p class="muted">' + esc(quando)
    + (offer.tag ? ' — <code>' + esc(offer.tag) + '</code>' : '') + '</p>'
    + '<ul style="margin:0.3rem 0;padding-left:1.2rem">' + linhas + '</ul>'
    + '<p class="muted">Total: ' + humanBytes(offer.total_bytes)
    + '. O programa da voz vem do próprio servidor (não é baixado).</p>'
    + avisos + py + refresh + '</div>';
}

async function refreshComponents() {
  const data = await api('GET', '/admin/api/components');
  const dl = await api('GET', '/admin/api/downloads');
  BOOT.downloads = dl.downloads || [];
  renderComponents(data.components);
}

async function refreshKokoro() {
  msg('components-status', 'Consultando a versão mais recente...', true);
  try {
    BOOT.kokoro = await api('POST', '/admin/api/components/kokoro/refresh');
    renderComponents(BOOT.components || []);
    msg('components-status', 'Versão consultada.', true);
  } catch (err) { msg('components-status', String(err.message || err), false); }
}

async function installKokoro() {
  if (kokoroBlocked()) {
    msg('components-status', kokoroBlocked(), false);
    return;
  }
  const total = humanBytes((BOOT.kokoro && BOOT.kokoro.total_bytes) || 0);
  if (!confirm('Baixar os modelos da voz (' + total + ') e instalar?\n\n'
      + 'Depois do download a instalação continua sozinha: copia o programa, '
      + 'instala a dependência e gera os áudios das saudações.\n\n'
      + 'Pode fechar esta página; o servidor continua trabalhando.')) return;
  msg('components-status', 'Preparando o download...', true);
  try {
    await api('POST', '/admin/api/components/kokoro/download');
    msg('components-status', 'Baixando. Pode fechar a página.', true);
    startPolling();
  } catch (err) { msg('components-status', String(err.message || err), false); }
}

async function cancelDownload(id) {
  if (!confirm('Cancelar o download? O que já foi baixado fica guardado para '
      + 'continuar depois.')) return;
  try {
    await api('POST', '/admin/api/downloads/' + encodeURIComponent(id) + '/cancel');
    msg('components-status', 'Download cancelado.', true);
    await refreshComponents();
  } catch (err) { msg('components-status', String(err.message || err), false); }
}

let pollTimer = null;
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    try {
      const dl = await api('GET', '/admin/api/downloads');
      BOOT.downloads = dl.downloads || [];
      const ativos = BOOT.downloads.filter(d =>
        d.state === 'running' || d.state === 'queued');
      if (document.getElementById('components-body')) {
        renderComponents(BOOT.components || []);
      }
      if (document.getElementById('model-download')) {
        renderModelDownload();
      }
      if (!ativos.length) {
        clearInterval(pollTimer); pollTimer = null;
        if (document.getElementById('components-body')) await refreshComponents();
        if (document.getElementById('model-download')) await refreshModels();
      }
    } catch (err) { /* sessão expirou ou rede caiu: o próximo ciclo tenta */ }
  }, 2000);
}

async function viewLog(id) {
  try {
    const data = await api('GET', '/admin/api/components/' + encodeURIComponent(id)
                           + '/log');
    const box = document.getElementById('component-log');
    const st = data.status || {};
    box.textContent = (st.state ? 'estado: ' + st.state + '\n' : '')
      + (st.message ? 'mensagem: ' + st.message + '\n' : '')
      + '\n' + (data.log.join('\n') || '(sem log ainda)');
    document.getElementById('component-log-card').classList.remove('hidden');
    box.scrollIntoView({block: 'nearest'});
  } catch (err) { msg('components-status', String(err.message || err), false); }
}

// -------------------------------- envio ---------------------------------
// fetch() nao informa progresso de ENVIO; XHR informa. Como o arquivo pode ter
// 5 GB, sem barra o usuario acharia que travou.
function uploadFile(jobId, file, statusId, onDone) {
  if (!file) { msg(statusId, 'Escolha um arquivo primeiro.', false); return; }
  const alvo = jobId === 'kokoro' ? 'os modelos da voz'
    : jobId === 'wakeword' ? 'o modelo da palavra-gatilho'
    : 'o modelo de linguagem';
  if (!confirm('Enviar "' + file.name + '" (' + humanBytes(file.size) + ') para o '
      + 'servidor?\n\nO arquivo vai pela rede local; pode levar alguns minutos. '
      + 'Não feche esta aba durante o envio.')) return;

  const xhr = new XMLHttpRequest();
  xhr.open('PUT', '/admin/api/uploads/' + encodeURIComponent(jobId));
  xhr.setRequestHeader('X-CSRF-Token', CSRF);
  xhr.setRequestHeader('X-Filename', encodeURIComponent(file.name));
  xhr.setRequestHeader('Content-Type', 'application/octet-stream');

  const box = document.getElementById(statusId + '-bar');
  if (box) box.classList.remove('hidden');
  const bar = box ? box.querySelector('span') : null;
  const label = document.getElementById(statusId + '-info');

  xhr.upload.onprogress = (ev) => {
    if (!ev.lengthComputable) return;
    const pct = Math.round(ev.loaded * 100 / ev.total);
    if (bar) bar.style.width = pct + '%';
    if (label) label.textContent = humanBytes(ev.loaded) + ' de '
      + humanBytes(ev.total) + ' — ' + pct + '%';
  };
  xhr.onload = () => {
    if (xhr.status === 200) {
      msg(statusId, 'Enviado. O servidor está instalando.', true);
      if (onDone) onDone();
      startPolling();
    } else {
      let erro = 'erro ' + xhr.status;
      try { erro = JSON.parse(xhr.responseText).error || erro; } catch (e) {}
      msg(statusId, 'Falhou: ' + erro, false);
    }
    if (box) box.classList.add('hidden');
  };
  xhr.onerror = () => {
    msg(statusId, 'Falha de rede durante o envio. Tente de novo.', false);
    if (box) box.classList.add('hidden');
  };
  xhr.send(file);
}

function uploadFileSection() {
  const input = document.getElementById('model-file');
  uploadFile('model', input && input.files && input.files[0],
             'model-status', () => refreshModels());
}

// O botao "Enviar um arquivo do seu computador" atende os tres destinos. Quem
// decide e' o nome do arquivo: o usuario nao precisa saber qual e' qual.
function uploadDestination(name) {
  const lower = String(name || '').toLowerCase();
  if (lower.endsWith('.gguf')) return 'model';
  if (lower.endsWith('.zip') || lower.endsWith('.txt') || lower.endsWith('.model')) {
    return 'wakeword';
  }
  if (lower.endsWith('.bin')) return 'kokoro';
  if (lower.endsWith('.onnx')) {
    return /^(encoder|decoder|joiner)/.test(lower) ? 'wakeword' : 'kokoro';
  }
  return '';
}

function uploadFromComputer() {
  const input = document.getElementById('kokoro-file');
  const file = input && input.files && input.files[0];
  if (!file) { msg('components-status', 'Escolha um arquivo primeiro.', false); return; }
  const destino = uploadDestination(file.name);
  if (!destino) {
    msg('components-status', 'Não reconheci "' + file.name + '". Use os .onnx/.bin '
        + 'da voz, o .zip (ou os .onnx/tokens.txt/bpe.model) da palavra-gatilho, '
        + 'ou um .gguf.', false);
    return;
  }
  if (destino === 'kokoro' && kokoroBlocked()) {
    msg('components-status', kokoroBlocked(), false);
    return;
  }
  uploadFile(destino, file, 'components-status', () => {
    refreshComponents();
    if (destino === 'model' && typeof refreshModels === 'function') refreshModels();
  });
}

// --------------------------- modelo de linguagem -------------------------
function renderModelDownload() {
  const box = document.getElementById('model-download');
  if (!box) return;
  const dl = downloadFor('model');
  if (dl) { box.innerHTML = downloadBar(dl); return; }
  box.innerHTML = '';
}

function renderModels() {
  const sel = document.getElementById('model-choice');
  if (!sel) return;
  const lista = BOOT.model_catalog || [];
  sel.innerHTML = lista.map(m => '<option value="' + esc(m.name) + '"'
    + (m.recommended ? ' selected' : '') + '>' + esc(m.name)
    + (m.recommended ? ' (recomendado)' : '')
    + (m.size_bytes ? ' — ' + humanBytes(m.size_bytes) : '') + '</option>').join('');
  const rec = BOOT.recommended_model;
  const info = document.getElementById('model-recommended');
  if (info) {
    info.textContent = rec
      ? rec.save_as + ' — ' + humanBytes(rec.size_bytes) + ' — vai para /models'
      : 'sem modelo recomendado no manifesto';
  }
  const dica = document.getElementById('model-link-hint');
  if (dica && rec) dica.placeholder = rec.url;
}

async function refreshModels() {
  try {
    const cat = await api('GET', '/admin/api/models/catalog');
    BOOT.model_catalog = cat.models || [];
    renderModels();
    renderModelDownload();
  } catch (err) { /* aba nao visivel para este papel */ }
}

function switchModelSource(origem) {
  const link = document.getElementById('model-link-block');
  if (!link) return;
  link.classList.toggle('hidden', origem !== 'link');
}

async function downloadModel(origem) {
  const corpo = {};
  if (origem === 'link') {
    const url = (document.getElementById('model-link') || {}).value || '';
    if (!url.trim()) { msg('model-status', 'Cole o link do arquivo .gguf.', false); return; }
    corpo.url = url.trim();
    const nome = (document.getElementById('model-name') || {}).value || '';
    if (nome.trim()) corpo.save_as = nome.trim();
    if (!confirm('Baixar de ' + url.trim() + '?\n\nO arquivo só é aceito se vier '
        + 'por https:// de um endereço público, e vai para /models depois de '
        + 'verificado.')) return;
  } else {
    const rec = BOOT.recommended_model;
    if (!rec) { msg('model-status', 'Não há modelo recomendado no manifesto.', false); return; }
    if (!confirm('Baixar o modelo recomendado (' + humanBytes(rec.size_bytes)
        + ')?\n\n' + rec.save_as + '\n\nDepois do download ele é movido para '
        + '/models automaticamente. Pode fechar a página.')) return;
  }
  msg('model-status', 'Preparando o download...', true);
  try {
    const out = await api('POST', '/admin/api/models/download', corpo);
    msg('model-status', 'Baixando ' + out.save_as + '. Pode fechar a página.', true);
    startPolling();
  } catch (err) { msg('model-status', String(err.message || err), false); }
}

// ------------------------------ aparelhos --------------------------------// ------------------------------ aparelhos --------------------------------
function deviceRow(d) {
  const types = BOOT.output_types.slice();
  if (types.indexOf(d.output_type) === -1) types.push(d.output_type);
  const otype = '<select data-f="output_type">' + types.map(t =>
    '<option value="' + esc(t) + '"' + (d.output_type === t ? ' selected' : '')
    + '>' + esc(t) + '</option>').join('') + '</select>';
  const actions = IS_ADMIN
    ? '<div class="row" style="margin-top:0.3rem">'
      + '<button class="small" onclick="rotateKey(\'' + esc(d.device_id) + '\')">'
      + 'Trocar chave</button>'
      + '<button class="small danger" onclick="removeDevice(\'' + esc(d.device_id)
      + '\')">Remover</button>'
      + '<span class="muted">chave: <code>' + esc(d.api_key_masked || d.api_key || '')
      + '</code></span></div>'
    : '';
  return '<tr>'
    + '<td><input type="text" data-f="display_name" value="' + esc(d.display_name) + '">'
    + '<div class="muted">id: ' + esc(d.device_id) + '</div>' + actions + '</td>'
    + '<td><input type="checkbox" data-f="enabled"' + (d.enabled ? ' checked' : '') + '></td>'
    + '<td><input type="checkbox" data-f="greeting_enabled"'
    + (d.greeting_enabled ? ' checked' : '') + '></td>'
    + '<td><input type="checkbox" data-f="playful_enabled"'
    + (d.playful_enabled ? ' checked' : '') + '></td>'
    + '<td style="min-width:230px">' + otype
    + '<input type="text" data-f="output_target" value="' + esc(d.output_target)
    + '" style="margin-top:0.3rem"></td>'
    + '<td><button class="small primary" onclick="saveDevice(\'' + esc(d.device_id)
    + '\', this)">Salvar</button></td></tr>';
}

function renderDevices(devices) {
  const body = document.getElementById('devices-body');
  body.innerHTML = devices.map(deviceRow).join('') || '<tr><td colspan="6" '
    + 'class="muted">Nenhum aparelho cadastrado ainda.</td></tr>';
  const form = document.getElementById('device-add');
  if (form) form.classList.toggle('hidden', !IS_ADMIN);
}

async function saveDevice(id, btn) {
  const row = btn.closest('tr');
  const changes = {};
  row.querySelectorAll('[data-f]').forEach(el => {
    changes[el.dataset.f] = el.type === 'checkbox' ? el.checked : el.value;
  });
  btn.disabled = true;
  try {
    await api('PUT', '/admin/api/devices/' + encodeURIComponent(id), changes);
    msg('devices-status', 'Aparelho ' + id + ' salvo. Reinicie o Hub para valer.', true);
  } catch (err) { msg('devices-status', String(err.message || err), false); }
  finally { btn.disabled = false; }
}

async function refreshDevices() {
  const data = await api('GET', '/admin/api/devices');
  BOOT.devices = data.devices;
  renderDevices(data.devices);
}

async function addDevice() {
  const get = id => document.getElementById(id).value;
  try {
    const out = await api('POST', '/admin/api/devices', {
      device_id: get('nd-id'), display_name: get('nd-name'),
      output_type: get('nd-type'), output_target: get('nd-target')});
    msg('device-add-status', 'Criado. Guarde a chave: ' + out.api_key, true);
    ['nd-id', 'nd-name', 'nd-target'].forEach(id => document.getElementById(id).value = '');
    await refreshDevices();
  } catch (err) { msg('device-add-status', String(err.message || err), false); }
}

async function removeDevice(id) {
  if (!confirm('Remover o aparelho "' + id + '"? O aparelho deixa de falar '
               + 'com o Hub na hora.')) return;
  try {
    await api('DELETE', '/admin/api/devices/' + encodeURIComponent(id));
    msg('devices-status', 'Aparelho ' + id + ' removido.', true);
    await refreshDevices();
  } catch (err) { msg('devices-status', String(err.message || err), false); }
}

async function rotateKey(id) {
  if (!confirm('Trocar a chave de "' + id + '"? O aparelho atual para de '
               + 'funcionar até receber a chave nova.')) return;
  try {
    const out = await api('POST', '/admin/api/devices/' + encodeURIComponent(id)
                          + '/rotate');
    msg('devices-status', 'Chave nova de ' + id + ': ' + out.api_key
        + '  (copie agora, não aparece de novo)', true);
    await refreshDevices();
  } catch (err) { msg('devices-status', String(err.message || err), false); }
}

// ------------------------------ saudacoes --------------------------------
function renderGreetings(data) {
  const box = document.getElementById('greetings-body');
  box.innerHTML = data.categories.map((cat, ci) => {
    const items = cat.items.map((item, ii) =>
      '<div class="item"><input type="text" value="' + esc(item.text) + '" '
      + 'data-c="' + ci + '" data-i="' + ii + '" maxlength="300">'
      + '<button class="small danger" onclick="dropGreeting(' + ci + ',' + ii
      + ')" title="Remover">✕</button></div>').join('');
    return '<div class="card"><h3>' + esc(cat.name)
      + ' <span class="muted">(' + cat.items.length + ')</span></h3>'
      + '<label class="field"><span>Horário sugerido'
      + ' (ex.: 05:00-12:00; "any" = qualquer)</span>'
      + '<input type="text" value="' + esc(cat.window) + '" data-w="' + ci + '"></label>'
      + (items || '<p class="muted">Sem frases nesta categoria.</p>')
      + '<button class="small" onclick="addGreeting(' + ci + ')">+ frase</button>'
      + '</div>';
  }).join('');
}

function collectGreetings() {
  syncGreetingsFromDom();
  return {categories: BOOT.greetings.categories.map(cat => ({
    name: cat.name,
    window: cat.window,
    items: cat.items.map(item => ({id: item.id, text: item.text}))
  }))};
}

async function saveGreetings() {
  try {
    const out = await api('PUT', '/admin/api/greetings', collectGreetings());
    msg('greetings-status', 'Salvo: ' + out.categories + ' categorias, '
        + out.items + ' frases. Gere os áudios de novo para ouvir.', true);
    await refreshGreetings();
  } catch (err) { msg('greetings-status', String(err.message || err), false); }
}

async function refreshGreetings() {
  BOOT.greetings = await api('GET', '/admin/api/greetings');
  renderGreetings(BOOT.greetings);
}

// Grava no BOOT o que esta' nos campos agora. Sem isso, "+ frase" re-renderiza
// a partir do BOOT antigo e apaga o que o morador acabou de digitar.
function syncGreetingsFromDom() {
  BOOT.greetings.categories.forEach((cat, ci) => {
    const w = document.querySelector('[data-w="' + ci + '"]');
    if (w) cat.window = w.value;
    cat.items.forEach((item, ii) => {
      const el = document.querySelector('[data-c="' + ci + '"][data-i="' + ii + '"]');
      if (el) item.text = el.value;
    });
  });
}

function addGreeting(ci) {
  syncGreetingsFromDom();
  const cat = BOOT.greetings.categories[ci];
  let n = 1;
  const ids = new Set(cat.items.map(i => i.id));
  while (ids.has(cat.name + '_nova_' + n)) n += 1;
  cat.items.push({id: cat.name + '_nova_' + n, text: ''});
  renderGreetings(BOOT.greetings);
}

function dropGreeting(ci, ii) {
  syncGreetingsFromDom();
  BOOT.greetings.categories[ci].items.splice(ii, 1);
  renderGreetings(BOOT.greetings);
}

// -------------------------------- senha ---------------------------------
async function changePassword() {
  const cur = document.getElementById('pw-current').value;
  const a = document.getElementById('pw-new').value;
  const b = document.getElementById('pw-new2').value;
  if (a !== b) { msg('pw-status', 'As duas senhas novas não são iguais.', false); return; }
  try {
    await api('POST', '/admin/api/password', {current: cur, password: a});
    msg('pw-status', 'Senha trocada. As outras sessões desta conta foram encerradas.', true);
    ['pw-current', 'pw-new', 'pw-new2'].forEach(id => document.getElementById(id).value = '');
  } catch (err) { msg('pw-status', String(err.message || err), false); }
}

// -------------------------------- contas --------------------------------
function renderAccounts(accounts) {
  const body = document.getElementById('accounts-body');
  if (!body) return;
  body.innerHTML = accounts.map(a => {
    const roleSel = a.root
      ? '<span class="badge admin">admin</span>'
      : '<select data-acc="' + esc(a.username) + '">'
        + '<option value="user"' + (a.role === 'user' ? ' selected' : '') + '>morador</option>'
        + '<option value="admin"' + (a.role === 'admin' ? ' selected' : '') + '>administrador</option>'
        + '</select>';
    const acts = a.root
      ? '<span class="muted">conta principal — senha só por terminal</span>'
      : '<button class="small" onclick="resetAccount(\'' + esc(a.username) + '\')">'
        + 'Nova senha</button> '
        + '<button class="small danger" onclick="removeAccount(\''
        + esc(a.username) + '\')">Remover</button>';
    return '<tr><td>' + esc(a.username)
      + (a.root ? ' <span class="badge">raiz</span>' : '') + '</td>'
      + '<td>' + roleSel + '</td><td>' + acts + '</td></tr>';
  }).join('');
}

async function refreshAccounts() {
  const data = await api('GET', '/admin/api/accounts');
  BOOT.accounts = data.accounts;
  renderAccounts(data.accounts);
}

async function createAccount() {
  const get = id => document.getElementById(id).value;
  try {
    await api('POST', '/admin/api/accounts', {
      username: get('na-user'), password: get('na-pass'),
      role: get('na-role')});
    msg('accounts-status', 'Conta ' + get('na-user') + ' criada.', true);
    ['na-user', 'na-pass'].forEach(id => document.getElementById(id).value = '');
    await refreshAccounts();
  } catch (err) { msg('accounts-status', String(err.message || err), false); }
}

async function resetAccount(username) {
  const pwd = prompt('Nova senha para "' + username + '" (mínimo 8 caracteres):');
  if (!pwd) return;
  try {
    await api('PUT', '/admin/api/accounts/' + encodeURIComponent(username),
              {password: pwd});
    msg('accounts-status', 'Senha de ' + username + ' trocada.', true);
  } catch (err) { msg('accounts-status', String(err.message || err), false); }
}

async function removeAccount(username) {
  if (!confirm('Remover a conta "' + username + '"? Ela perde o acesso agora.')) return;
  try {
    await api('DELETE', '/admin/api/accounts/' + encodeURIComponent(username));
    msg('accounts-status', 'Conta ' + username + ' removida.', true);
    await refreshAccounts();
  } catch (err) { msg('accounts-status', String(err.message || err), false); }
}

async function changeRole(username, role) {
  try {
    await api('PUT', '/admin/api/accounts/' + encodeURIComponent(username),
              {role: role});
    msg('accounts-status', 'Papel de ' + username + ' agora é ' + role + '.', true);
    await refreshAccounts();
  } catch (err) {
    msg('accounts-status', String(err.message || err), false);
    await refreshAccounts();
  }
}

// -------------------------------- sistema -------------------------------
async function saveSettings() {
  const host = document.getElementById('set-host').value;
  const port = parseInt(document.getElementById('set-port').value, 10);
  try {
    await api('PUT', '/admin/api/settings', {listen_host: host, listen_port: port});
    msg('settings-status', 'Salvo. Reinicie o painel para ouvir no endereço novo.', true);
  } catch (err) { msg('settings-status', String(err.message || err), false); }
}

// ---------------------------- busca pela internet -----------------------
function renderInternet(info) {
  const stateEl = document.getElementById('internet-state');
  const btn = document.getElementById('internet-toggle');
  if (!stateEl || !btn) return;
  info = info || {};
  const enabled = info.enabled === true;
  let text = enabled
    ? 'Ligada — o assistente pode consultar clima, câmbio, Wikipédia e obras '
      + 'literárias (Biblioteca Nacional, Wikisource, Gutenberg, Open Library, '
      + 'Internet Archive).'
    : 'Desligada — o assistente responde só com o que sabe; nenhuma consulta '
      + 'sai da casa.';
  if (info.valid === false) {
    text += ' Atenção: internet.yaml inválido (' + (info.error || 'sem detalhe')
      + '). O Hub está tratando como desligada; use o botão para gravar uma '
      + 'configuração válida.';
  }
  stateEl.textContent = text;
  stateEl.className = 'msg ' + (enabled ? 'ok' : (info.valid === false ? 'err' : ''));
  btn.textContent = enabled ? 'Desativar busca pela internet'
                            : 'Ativar busca pela internet';
  btn.className = enabled ? 'danger' : 'primary';
}

async function toggleInternet() {
  const want = !(BOOT.internet && BOOT.internet.enabled === true);
  try {
    const data = await api('PUT', '/admin/api/internet', {enabled: want});
    BOOT.internet = data;
    renderInternet(data);
    msg('internet-status', want
      ? 'Busca pela internet ativada (vale na hora, sem reiniciar).'
      : 'Busca pela internet desativada (vale na hora, sem reiniciar).', true);
  } catch (err) { msg('internet-status', String(err.message || err), false); }
}

async function saveJson(kind, areaId) {
  const raw = document.getElementById(areaId).value;
  let payload;
  try { payload = JSON.parse(raw); }
  catch (err) { msg(kind + '-status', 'JSON inválido: ' + err.message, false); return; }
  try {
    await api('PUT', '/admin/api/' + kind, payload);
    msg(kind + '-status', 'Salvo. Reinicie o Hub para aplicar.', true);
  } catch (err) { msg(kind + '-status', String(err.message || err), false); }
}

async function rebuildDb() {
  if (!confirm('Reconstruir o índice de memória pode levar minutos. Continuar?')) return;
  msg('rebuild-status', 'Reconstruindo...', true);
  try {
    const d = await api('POST', '/admin/api/rebuild');
    msg('rebuild-status', 'Pronto: ' + JSON.stringify(d.counts || {}), true);
  } catch (err) { msg('rebuild-status', String(err.message || err), false); }
}

async function revokeSessions() {
  if (!confirm('Encerrar TODAS as sessões do painel, inclusive a sua?')) return;
  try {
    await api('POST', '/admin/api/sessions/revoke');
    location.href = '/admin/login';
  } catch (err) { msg('danger-status', String(err.message || err), false); }
}

// --------------------------------- inicio -------------------------------
document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('.tab-btn').forEach(btn => {
    btn.addEventListener('click', () => showTab(btn.dataset.tab));
  });
  const first = (location.hash || '#inicio').slice(1);
  const known = Array.from(document.querySelectorAll('.tab-panel'))
    .map(p => p.id.replace('tab-', ''));
  showTab(known.includes(first) ? first : 'inicio');

  renderDevices(BOOT.devices || []);
  if (BOOT.greetings) renderGreetings(BOOT.greetings);
  if (document.getElementById('accounts-body')) renderAccounts(BOOT.accounts || []);
  if (document.getElementById('internet-card')) renderInternet(BOOT.internet || {});
  if (document.getElementById('components-body')) renderComponents(BOOT.components || []);
  if (document.getElementById('model-choice')) renderModels();
  if (document.getElementById('model-download')) renderModelDownload();
  // Se ja' havia download rodando (abriu a pagina depois de comecar), retoma o
  // acompanhamento em vez de mostrar a barra congelada.
  if ((BOOT.downloads || []).some(d => d.state === 'running' || d.state === 'queued')) {
    startPolling();
  }
  loadMetrics();

  // Delegacao: as linhas de conta sao recriadas a cada refresh, entao um
  // listener preso ao elemento se perderia.
  document.addEventListener('change', ev => {
    if (ev.target.matches('[data-acc]')) changeRole(ev.target.dataset.acc, ev.target.value);
  });
});
"""


def _html_upload_card() -> str:
    """Cartao "enviar arquivo do computador" (o caminho que funciona offline)."""
    return (
        '<div class="card"><h3>Enviar um arquivo do seu computador</h3>'
        '<p class="hint">Use quando o servidor <b>não tem internet</b> (o caso '
        "normal): o arquivo sai do seu computador e vai pela rede local. É o "
        "mesmo que copiar por pendrive, sem sair da cadeira.</p>"
        '<p class="hint">O destino sai do nome do arquivo: <b>.onnx</b> e '
        "<b>.bin</b> (kokoro-v1.0.onnx, voices-v1.0.bin) vão para a voz; "
        "<b>encoder/decoder/joiner .onnx</b>, <b>tokens.txt</b>, "
        "<b>bpe.model</b> ou o <b>.zip</b> do modelo vão para a "
        "palavra-gatilho; <b>.gguf</b> vai para o modelo de linguagem. "
        "Envie um por vez; pode repetir o envio quantas vezes quiser.</p>"
        '<label class="field"><span>Arquivo (.onnx, .bin, .gguf, .zip, .txt)</span>'
        '<input type="file" id="kokoro-file"'
        ' accept=".onnx,.bin,.gguf,.zip,.txt,.model"></label>'
        '<button class="primary" onclick="uploadFromComputer()">'
        "Enviar e instalar</button>"
        '<span id="components-status-bar" class="hidden" style="margin-top:0.5rem">'
        '<div class="bar"><span style="width:0"></span></div>'
        '<p class="muted" id="components-status-info" style="margin:0.2rem 0 0">'
        "</p></span></div>")


def _html_tab_panels(data: dict, role: str) -> str:
    """Monta o conteudo de cada aba permitida ao papel.

    As listas dinamicas (aparelhos, saudacoes, contas) entram vazias: quem as
    monta e' o JS, a partir do JSON embutido. Uma unica fonte de verdade evita
    o HTML do servidor e o JS divergirem.
    """
    panels: list[str] = []

    # -- inicio ---------------------------------------------------------
    panels.append(
        '<section class="tab-panel" id="tab-inicio">'
        "<h2>Como o assistente está agora</h2>"
        '<p class="hint">Leitura apenas. Estes números vêm do Hub.</p>'
        '<div id="metrics">carregando...</div>'
        '<div class="card"><h3>Manutenção</h3>'
        '<p class="hint">Reconstrói o índice de memória a partir dos arquivos '
        "brutos. Não apaga nada; só regrava o índice.</p>"
        '<button onclick="rebuildDb()">Reconstruir índice</button>'
        '<span id="rebuild-status" class="msg"></span></div></section>')

    # -- componentes ----------------------------------------------------
    panels.append(
        '<section class="tab-panel" id="tab-componentes">'
        "<h2>Voz e componentes</h2>"
        '<p class="hint">O assistente precisa destes programas para falar e '
        "responder. A instalação é feita no próprio servidor, sem internet.</p>"
        '<div id="components-body">carregando...</div>'
        '<div class="row"><button onclick="refreshComponents()">'
        "Verificar de novo</button>"
        '<span id="components-status" class="msg"></span></div>'
        '<div class="card hidden" id="component-log-card"><h3>Detalhes</h3>'
        '<pre class="mono" id="component-log"></pre></div>'
        f"{_html_upload_card() if role == ROLE_ADMIN else ''}"
        "</section>")

    # -- modelo de linguagem (so' admin) --------------------------------
    if role == ROLE_ADMIN:
        panels.append(
            '<section class="tab-panel" id="tab-modelo">'
            "<h2>Modelo de linguagem</h2>"
            '<p class="hint">É o arquivo <code>.gguf</code> que faz o assistente '
            "responder. Sem ele o Hub devolve 503 e não conversa.</p>"
            '<div class="card"><h3>Baixar</h3>'
            '<p class="hint">O download é opcional: se preferir, copie o arquivo '
            "por pendrive ou <code>scp</code> para <code>/models</code>.</p>"
            '<div class="row" style="margin-bottom:0.7rem">'
            "<button class=\"primary\" onclick=\"downloadModel('recomendado')\">"
            "Baixar o recomendado</button>"
            '<span class="muted" id="model-recommended">carregando...</span></div>'
            '<h3 style="margin-top:1.1rem">Ou cole um link</h3>'
            '<p class="hint">Aceita apenas <code>https://</code> de endereço '
            "público. Um link da rede local é recusado de propósito: o painel "
            "não pode ser usado para acessar outras máquinas de dentro de casa.</p>"
            '<div class="grid">'
            '<label class="field"><span>Link do arquivo .gguf</span>'
            '<input type="text" id="model-link" placeholder="https://..."></label>'
            '<label class="field"><span>Nome para salvar (opcional)</span>'
            '<input type="text" id="model-name" placeholder="modelo.gguf"></label>'
            "</div>"
            "<button onclick=\"downloadModel('link')\">Baixar pelo link</button>"
            '<span id="model-status" class="msg"></span>'
            '<div id="model-download" style="margin-top:0.6rem"></div>'
            "</div>"
            '<div class="card"><h3>Enviar o arquivo do seu computador</h3>'
            '<p class="hint">Funciona <b>sem internet</b> no servidor: o .gguf do '
            "seu computador vai pela rede local.</p>"
            '<label class="field"><span>Arquivo .gguf</span>'
            '<input type="file" id="model-file" accept=".gguf"></label>'
            '<button class="primary" onclick="uploadFileSection()">'
            "Enviar e instalar</button>"
            '<span id="model-status-bar" class="hidden" style="margin-top:0.5rem">'
            '<div class="bar"><span style="width:0"></span></div>'
            '<p class="muted" id="model-status-info" style="margin:0.2rem 0 0"></p>'
            "</span></div>"
            '<div class="card"><h3>Modelos conhecidos</h3>'
            '<p class="hint">Catálogo do manifesto do servidor. O recomendado é '
            "o que o instalador usa por padrão.</p>"
            '<select id="model-choice"></select>'
            '<p class="hint" style="margin-top:0.6rem">Depois de baixar, confira '
            'na aba <b>Sistema</b> se <code>models.json</code> aponta para o '
            "arquivo em <code>/models</code> e reinicie o Hub.</p></div>"
            "</section>")

    # -- aparelhos ------------------------------------------------------
    add_form = ""
    if role == ROLE_ADMIN:
        options = "".join(f'<option value="{_esc(t)}">{_esc(t)}</option>'
                          for t in data["output_types"])
        add_form = (
            '<div class="card" id="device-add"><h3>Adicionar aparelho</h3>'
            '<div class="grid">'
            '<label class="field"><span>Identificador (ex.: varanda)</span>'
            '<input type="text" id="nd-id" maxlength="32"></label>'
            '<label class="field"><span>Nome que aparece</span>'
            '<input type="text" id="nd-name" maxlength="60"></label>'
            '<label class="field"><span>Tipo de saída</span>'
            f'<select id="nd-type">{options}</select></label>'
            '<label class="field"><span>Destino do áudio</span>'
            '<input type="text" id="nd-target" maxlength="120"></label>'
            "</div>"
            '<button class="primary" onclick="addDevice()">Adicionar</button>'
            '<span id="device-add-status" class="msg"></span>'
            '<p class="hint" style="margin-top:0.6rem">A chave de acesso é gerada '
            "automaticamente e mostrada uma única vez.</p></div>")

    panels.append(
        '<section class="tab-panel" id="tab-aparelhos">'
        "<h2>Aparelhos</h2>"
        '<p class="hint">Cada aparelho é um ponto da casa que fala com o '
        "assistente. Salvar aqui vale depois de reiniciar o Hub.</p>"
        '<div class="card"><table><tr><th>Aparelho</th><th>Ativo</th>'
        "<th>Saudação</th><th>Brincalhão</th><th>Saída de áudio</th><th></th></tr>"
        '<tbody id="devices-body"></tbody></table>'
        '<div class="row" style="margin-top:0.8rem">'
        '<span id="devices-status" class="msg"></span></div></div>'
        f"{add_form}</section>")

    # -- saudacoes ------------------------------------------------------
    panels.append(
        '<section class="tab-panel" id="tab-saudacoes">'
        "<h2>Saudações</h2>"
        '<p class="hint">O que o assistente fala quando é chamado. Cada frase '
        "vira um áudio; frases novas só são ouvidas depois de regerar os áudios.</p>"
        '<div class="card"><div id="greetings-body"></div>'
        '<div class="row" style="margin-top:0.8rem">'
        '<button class="primary" onclick="saveGreetings()">Salvar saudações</button>'
        '<span id="greetings-status" class="msg"></span></div></div>'
        '<div class="card"><h3>Gerar os áudios</h3>'
        '<p class="hint">Sintetiza de novo as frases alteradas. Roda na CPU, '
        "fora dos núcleos da voz.</p>"
        '<code class="mono">sudo systemctl start prerender-greetings.service</code>'
        "</div></section>")

    # -- senha ----------------------------------------------------------
    panels.append(
        '<section class="tab-panel" id="tab-senha">'
        "<h2>Minha senha</h2>"
        '<p class="hint">Vale para a sua conta no painel. Não muda a senha do '
        "terminal (SSH).</p>"
        '<div class="card" style="max-width:420px">'
        '<label class="field"><span>Senha atual</span>'
        '<input type="password" id="pw-current" autocomplete="current-password"></label>'
        '<label class="field"><span>Senha nova (mínimo 8)</span>'
        '<input type="password" id="pw-new" autocomplete="new-password"></label>'
        '<label class="field"><span>Repita a senha nova</span>'
        '<input type="password" id="pw-new2" autocomplete="new-password"></label>'
        '<button class="primary" onclick="changePassword()">Trocar senha</button>'
        '<span id="pw-status" class="msg"></span></div></section>')

    # -- contas (admin) -------------------------------------------------
    if role == ROLE_ADMIN:
        panels.append(
            '<section class="tab-panel" id="tab-contas">'
            "<h2>Contas do painel</h2>"
            '<p class="hint">Morador ajusta aparelhos e saudações. '
            "Administrador também mexe em modelos, contas e rede.</p>"
            '<div class="card"><table><tr><th>Usuário</th><th>Poder</th><th></th>'
            '</tr><tbody id="accounts-body"></tbody></table>'
            '<div class="row" style="margin-top:0.8rem">'
            '<span id="accounts-status" class="msg"></span></div></div>'
            '<div class="card"><h3>Nova conta</h3><div class="grid">'
            '<label class="field"><span>Usuário</span>'
            '<input type="text" id="na-user" maxlength="32"></label>'
            '<label class="field"><span>Senha (mínimo 8)</span>'
            '<input type="password" id="na-pass"></label>'
            '<label class="field"><span>Poder</span>'
            '<select id="na-role"><option value="user">morador</option>'
            '<option value="admin">administrador</option></select></label>'
            "</div>"
            '<button class="primary" onclick="createAccount()">Criar conta</button>'
            "</div></section>")

    # -- sistema (admin) ------------------------------------------------
    if role == ROLE_ADMIN:
        models = json.dumps(data["models"], ensure_ascii=False, indent=2)
        priorities = json.dumps(data["priorities"], ensure_ascii=False, indent=2)
        panels.append(
            '<section class="tab-panel" id="tab-sistema">'
            "<h2>Sistema</h2>"
            '<p class="hint">Ajustes que mudam o funcionamento do servidor. '
            "Use com calma: um erro aqui pode deixar o assistente sem resposta.</p>"
            '<div class="card" id="internet-card"><h3>Busca pela internet</h3>'
            '<p class="hint">Com a busca ligada, o assistente pode consultar '
            "clima, câmbio, Wikipédia e obras literárias (Biblioteca Nacional, "
            "Wikisource, Project Gutenberg, Open Library, Internet Archive). "
            "Só o termo da consulta sai da casa — nunca o histórico nem o nome "
            "do aparelho. Desligada, o assistente responde só com o que sabe e "
            "nenhuma conexão é feita.</p>"
            '<p id="internet-state" class="msg" style="margin:0 0 0.7rem"></p>'
            '<button id="internet-toggle" class="primary" '
            'onclick="toggleInternet()">Ativar busca pela internet</button>'
            '<span id="internet-status" class="msg"></span></div>'
            '<div class="card"><h3>Onde o painel escuta</h3>'
            '<p class="hint">Aceita apenas endereço da rede local ('
            "127.0.0.1, 0.0.0.0, 192.168.x.x, 10.x.x.x, 172.16-31.x.x).</p>"
            '<div class="grid">'
            '<label class="field"><span>Endereço</span>'
            f'<input type="text" id="set-host" value="{_esc(data["settings"]["listen_host"])}">'
            "</label>"
            '<label class="field"><span>Porta</span>'
            f'<input type="number" id="set-port" value="{_esc(data["settings"]["listen_port"])}">'
            "</label></div>"
            '<button class="primary" onclick="saveSettings()">Salvar endereço</button>'
            '<span id="settings-status" class="msg"></span></div>'
            '<div class="card"><h3>models.json</h3>'
            '<p class="hint">Quais modelos cada GPU carrega. Validado contra o '
            "esquema antes de gravar.</p>"
            f'<textarea id="models-json">{_esc(models)}</textarea>'
            '<button class="primary" onclick="saveJson(\'models\', \'models-json\')">'
            "Salvar models.json</button>"
            '<span id="models-status" class="msg"></span></div>'
            '<div class="card"><h3>priorities.json</h3>'
            '<p class="hint">Prioridade por modelo e por aparelho, janela de '
            "aging e retenção.</p>"
            f'<textarea id="priorities-json">{_esc(priorities)}</textarea>'
            '<button class="primary" onclick="saveJson(\'priorities\', '
            '\'priorities-json\')">Salvar priorities.json</button>'
            '<span id="priorities-status" class="msg"></span></div>'
            '<div class="card"><h3>Segurança</h3>'
            '<p class="hint">Rotacionar o segredo de sessão derruba todos os '
            "acessos ao painel, inclusive o seu.</p>"
            '<button class="danger" onclick="revokeSessions()">'
            "Encerrar todas as sessões</button>"
            '<span id="danger-status" class="msg"></span></div>'
            '<div class="card"><h3>Terminal</h3>'
            '<p class="hint">O painel não reinicia serviços (ele roda sem esse '
            "poder, de propósito). Depois de mudar modelos ou endereço:</p>"
            '<code class="mono">sudo systemctl restart hub\n'
            "sudo systemctl restart admin</code></div>"
            "</section>")

    return "".join(panels)


def html_dashboard(data: dict) -> str:
    """Pagina autenticada. ``data`` traz papel, CSRF e os dados de cada aba."""
    role = data["role"]
    tabs = TABS_COMMON + (TABS_ADMIN if role == ROLE_ADMIN else ())
    nav = "".join(
        f'<button class="tab-btn" data-tab="{key}">{_esc(label)}</button>'
        for key, label, _ in tabs)
    badge = "admin" if role == ROLE_ADMIN else "user"
    badge_text = "Administrador" if role == ROLE_ADMIN else "Morador"
    bootstrap = _embed_json(data)
    head = (f'<meta name="csrf-token" content="{_esc(data["csrf"])}">')
    body = (
        '<noscript><div class="note">Este painel precisa de JavaScript '
        'ligado.</div></noscript>'
        "<header>"
        "<h1>James-assistant</h1>"
        f'<span class="badge {badge}">{badge_text}</span>'
        '<div class="right">'
        f'<span>{_esc(data["username"])}</span>'
        # Conversa por texto fica ao lado do painel: mesma sessao, mesma
        # pagina de login, mas sem expor a chave de API ao navegador.
        '<a class="top-link" href="/admin/chat">Conversar</a>'
        '<a href="/admin/logout">Sair</a></div>'
        "</header>"
        f"<nav>{nav}</nav>"
        f'<main>{_html_tab_panels(data, role)}</main>'
        f'<script id="bootstrap" type="application/json">{bootstrap}</script>'
        f"<script>{_JS}</script>"
    )
    return _page("James-assistant", body, head)
