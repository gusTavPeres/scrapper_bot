/* app.js — Monitor OLX
   Três telas, cada uma com endereço próprio (o "voltar" do navegador funciona):
     #achados     anúncios no ar que valem a pena, de todas as buscas da modalidade
     #buscas/ID   uma busca: números, gráficos e os anúncios dela
     #metricas    a foto diária de cada busca, em tabela ordenável                    */
"use strict";

const $ = id => document.getElementById(id);
const POR_PAGINA = 60;      // cartões por vez: 300 de uma vez pesavam no celular

let buscas     = [];
let resultados = [];        // anúncios carregados na tela (o detalhe e o 👍/👎 saem daqui)
let visao      = "achados";
let buscaAtiva = null;
let vez        = 0;         // resposta atrasada de uma tela que já foi trocada é descartada
let charts     = {};

// ── SEGURANÇA / FORMATO ───────────────────────────────────
// Todo dado vindo do servidor (título, descrição, texto do avaliador) é de
// TERCEIROS: passa por esc() antes de entrar em innerHTML.

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function urlSegura(u) {
  return /^https:\/\//i.test(u || "") ? esc(u) : "#";
}

function brl(v) {
  return v ? "R$ " + Math.round(v).toLocaleString("pt-BR") : "—";
}

const num = v => v == null ? "—" : Number(v).toLocaleString("pt-BR", { maximumFractionDigits: 1 });
const km  = v => v == null ? "—" : Number(v).toFixed(1).replace(".", ",") + " km";
const semAcento = s => String(s ?? "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();

// o SQLite grava UTC sem fuso ("2026-10-16 04:17:23"); sem o Z o navegador
// lia como hora local e mostrava 3h errado
function dataDe(s) {
  if (!s) return null;
  const d = new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(s) ? s : s.replace(" ", "T") + "Z");
  return isNaN(d) ? null : d;
}
const dataLocal = s => dataDe(s)?.toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" }) ?? "—";

function haQuanto(s) {
  const d = dataDe(s);
  if (!d) return "";
  const min = Math.max(0, Math.round((Date.now() - d) / 60000));
  if (min < 1)  return "agora há pouco";
  if (min < 60) return `há ${min} min`;
  if (min < 48 * 60) return `há ${Math.round(min / 60)} h`;
  return `há ${Math.round(min / 1440)} dias`;
}

// preferências deste navegador; navegação privada pode recusar o armazenamento
function lembrado(chave, padrao = "") {
  try { return localStorage.getItem(chave) ?? padrao; } catch (_) { return padrao; }
}
function lembrar(chave, valor) {
  try { localStorage.setItem(chave, valor); } catch (_) {}
}

// ── API ───────────────────────────────────────────────────

async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let r;
  try {
    r = await fetch("/api" + path, opts);
  } catch (_) {
    throw new Error("sem resposta do bot (ele está ligado?)");
  }
  if (!r.ok) {
    let msg = r.statusText || `erro ${r.status}`;
    try {
      const j = await r.json();
      msg = Array.isArray(j.detail) ? j.detail.map(d => d.msg).join("; ") : (j.detail || msg);
    } catch (_) {}
    throw new Error(msg);
  }
  return r.status === 204 ? null : r.json();
}

// ── ESTADO DO BOT (canto superior) ────────────────────────

let fila = 0, conectado = false, detalheEstado = "";
let versao = null;      // contador de eventos do bot na última consulta (null = ainda não consultou)

function pintarEstado() {
  const el = $("estado");
  el.textContent = !conectado ? "Sem conexão com o bot"
    : fila > 0 ? `Avaliando ${fila.toLocaleString("pt-BR")} anúncio${fila === 1 ? "" : "s"}` : "Em dia";
  el.className = "estado " + (!conectado ? "ruim" : fila > 0 ? "ocupado" : "bom");
  el.title = detalheEstado;
}

// Consultado a cada 12 s e ao voltar para a aba. Quando o contador de eventos do
// bot muda, algo aconteceu desde a última consulta (busca criada, pausada,
// varrida, anúncio avaliado). Evento do bot NUNCA redesenha a tela sozinho (a
// rolagem voltava ao topo no meio da leitura): atualiza a lista lateral e, se
// há avaliação nova no que está aberto, oferece o botão "Atualizar".
async function carregarStatus() {
  try {
    const s = await api("GET", "/status");
    fila = Number(s.fila_pendente) || 0;
    detalheEstado = [s.ultimo_processamento && "Última avaliação: " + dataLocal(s.ultimo_processamento),
                     s.classificador].filter(Boolean).join("\n");
    conectado = true;
    if (versao !== null && s.versao !== versao) {
      carregarBuscas();
      // novidades: busca -> contador na última avaliação/varredura concluída dela
      if (Object.entries(s.novidades).some(([bid, v]) => v > versao && (visao !== "buscas" || bid == buscaAtiva))) {
        avisarNovidades();
      }
    }
    versao = s.versao;
  } catch (_) {
    conectado = false;
  }
  pintarEstado();
}

let _novidadesTimer = null;
function avisarNovidades() {
  clearTimeout(_novidadesTimer);            // o bot avalia em rajada: um aviso só, no fim
  _novidadesTimer = setTimeout(() => { $("novidades").hidden = false; }, 2000);
}

function atualizarTela() {
  $("novidades").hidden = true;
  mostrar();
}

// ── NAVEGAÇÃO ─────────────────────────────────────────────

const VISOES = ["achados", "buscas", "metricas"];
// produto, carro e imóvel não se misturam: uma aba por modalidade (lembrada no navegador)
const MODALIDADES = [["produto", "Produtos"], ["carro", "Carros"], ["imovel", "Imóveis"]];
let modalidade = lembrado("modalidade", "produto");

function modalidadesComBusca() {
  const com = MODALIDADES.filter(([t]) => buscas.some(b => b.tipo === t));
  if (com.length && !com.some(([t]) => t === modalidade)) modalidade = com[0][0];
  return com;
}

function navegar() {
  const [v, id] = location.hash.replace(/^#/, "").split("/");
  visao = VISOES.includes(v) ? v : "achados";
  buscaAtiva = visao === "buscas" ? (Number(id) || null) : null;
  const aberta = buscas.find(b => b.id == buscaAtiva);
  if (aberta) modalidade = aberta.tipo;             // a lista lateral acompanha a busca aberta
  for (const n of VISOES) {
    if (n === visao) $("nav-" + n).setAttribute("aria-current", "page");
    else $("nav-" + n).removeAttribute("aria-current");
  }
  document.body.dataset.visao = visao;
  document.body.classList.toggle("com-busca", !!buscaAtiva);
  $("novidades").hidden = true;
  clearTimeout(_novidadesTimer);
  renderLateral();
  window.scrollTo(0, 0);
  mostrar();
}

function trocarModalidade(tipo) {
  modalidade = tipo;
  lembrar("modalidade", tipo);
  categoriaAtiva = "";
  renderLateral();
  if (visao === "buscas") location.hash = "#buscas";   // a busca aberta era da outra modalidade
  else mostrar();
}

function abasModalidade() {
  const com = modalidadesComBusca();
  return com.length < 2 ? "" : `<div class="abas" role="group" aria-label="Modalidade">${com.map(([t, nome]) => `
    <button type="button" class="aba" aria-pressed="${t === modalidade}" onclick="trocarModalidade('${t}')">${nome}</button>`).join("")}</div>`;
}

// carrega e pinta a tela atual; falha de rede vira aviso com "Tentar de novo"
async function mostrar() {
  const minha = ++vez, tela = $("tela");
  tela.classList.add("carregando");
  try {
    if (erroBuscas) await carregarBuscas();
    if (erroBuscas) throw new Error(erroBuscas);
    if (!buscas.length) pintarBoasVindas();
    else if (visao === "achados") await carregarAchados(minha);
    else if (visao === "metricas") await carregarMetricas(minha);
    else if (buscaAtiva) await carregarBusca(minha);
    else pintarEscolhaUmaBusca();
  } catch (e) {
    if (minha !== vez) return;
    tela.innerHTML = `<div class="vazio"><h2>Não deu para carregar</h2><p>${esc(e.message)}</p>
      <button type="button" class="btn primario" onclick="mostrar()">Tentar de novo</button></div>`;
  }
  if (minha === vez) tela.classList.remove("carregando");
}

function pintarBoasVindas() {
  $("tela").innerHTML = `<div class="vazio"><h2>Nenhuma busca ainda</h2>
    <p>Diga o que você procura e por quanto. O bot varre a OLX, avalia cada anúncio e avisa no Telegram quando aparece coisa boa.</p>
    <button type="button" class="btn primario" onclick="abrirNovaBusca()">Criar a primeira busca</button></div>`;
}

function pintarEscolhaUmaBusca() {
  $("tela").innerHTML = `<div class="vazio so-desktop"><h2>Escolha uma busca na lista</h2>
    <p>Cada busca mostra os anúncios dela, os números do dia e os gráficos.</p></div>`;
}

// ── LISTA LATERAL DE BUSCAS ───────────────────────────────

let erroBuscas = "";

async function carregarBuscas() {
  try {
    buscas = await api("GET", "/buscas");
    erroBuscas = "";
  } catch (e) {
    erroBuscas = e.message;
    return;
  }
  if (buscaAtiva && !buscas.some(b => b.id == buscaAtiva)) {     // apagada (ex.: pelo Telegram)
    toast("Essa busca foi apagada.", "err");
    location.hash = "#buscas";
    return;
  }
  renderLateral();
}

function estadoDaBusca(b) {       // [classe, rótulo]; busca normal não precisa de etiqueta
  if (b.status === "pausada") return ["pausada", "Pausada"];
  if (b.status === "erro")    return ["erro", "Com erro"];
  if (b.fase === "scan")      return ["scan", "Primeira varredura"];
  return null;
}

function renderLateral() {
  const com = modalidadesComBusca();
  $("abas-lateral").innerHTML = com.length < 2 ? "" : `<div class="abas" role="group" aria-label="Modalidade">${com.map(([t, nome]) => `
    <button type="button" class="aba" aria-pressed="${t === modalidade}" onclick="trocarModalidade('${t}')">${nome}
      <span class="conta">${buscas.filter(b => b.tipo === t).length}</span></button>`).join("")}</div>`;
  const filtro = semAcento($("filtro-buscas").value.trim());
  const lista = buscas.filter(b => b.tipo === modalidade && (!filtro || semAcento(b.nome).includes(filtro)));
  $("lista-buscas").innerHTML = lista.map(b => {
    const est = estadoDaBusca(b);
    const boas = Number(b.total_comprar) || 0, ver = Number(b.total_ver) || 0;
    return `
    <a class="busca-item" href="#buscas/${Number(b.id)}" ${b.id == buscaAtiva ? 'aria-current="page"' : ""}>
      <span class="busca-item-nome">${esc(b.nome)}</span>
      <span class="busca-item-meta">
        ${est ? `<span class="etiqueta ${est[0]}">${est[1]}</span>` : ""}
        ${boas ? `<span class="bom">${boas} boa${boas === 1 ? "" : "s"}</span>` : ""}
        ${ver ? `<span>${ver} para olhar</span>` : ""}
        ${!boas && !ver && !est ? "<span>nada no ar que valha a pena</span>" : ""}
      </span>
    </a>`;
  }).join("") || `<p class="vazio-pequeno">${buscas.length ? "Nenhuma busca com esse nome." : "Nenhuma busca criada."}</p>`;
}

// ── CARTÃO DE ANÚNCIO ─────────────────────────────────────

// [classe, rótulo] do veredito, em português de gente
function veredito(a) {
  const rec = (a.recomendacao || "").toUpperCase();
  if (a.alerta === "negociar") return ["negociar", "Vale negociar"];
  if (a.alerta === "suspeita") return ["suspeita", a.custo_total ? "Barato demais, desconfie" : "Pechincha suspeita"];
  if (a.alerta === "no_teto")  return ["ver", "Cabe no seu teto"];
  if (a.alerta === "novo")     return ["ver", "Novo no seu filtro"];
  if (rec === "COMPRAR")       return ["comprar", "Boa opção"];
  if (rec === "VER")           return ["ver", "Vale olhar"];
  if (rec === "IGNORAR") return ["ignorar", "Descartado"];
  return ["pendente", "Aguardando avaliação"];
}

function textoPct(a) {
  const pct = a.preco_vs_mercado_pct;
  // até 10% acima do teto o anúncio aparece e avisa, com nota pior: o rótulo diz isso
  // ("negociavel" = análise gravada antes dessa regra)
  if (a.avaliacao_preco === "acima_teto" || a.avaliacao_preco === "negociavel") {
    const m = /(\d+)% acima do seu teto/.exec(a.motivo || "");
    return `<span class="pct caro" title="até 10% acima do teto entra, com nota menor">⬆ ${
      m ? m[1] + "% " : ""}acima do teto</span>`;
  }
  if (pct == null) return "";
  const cls = pct <= -20 ? "bom" : pct > 15 ? "caro" : "";
  const txt = pct < 0 ? `${-Number(pct)}% abaixo` : pct > 0 ? `${Number(pct)}% acima` : "na média";
  const ref = a.custo_total ? "em relação a imóveis parecidos da busca" : "em relação à mediana do mercado";
  return `<span class="pct ${cls}" title="${ref}">${txt}</span>`;
}

const ENVIO = { com_envio: "com envio", sem_envio: "sem envio" };
const envioDe = a => a.envio ? (ENVIO[a.envio] || String(a.envio).replace(/_/g, " ")) : "";
const ehAluguel = a => /aluguel/i.test(a.categoria || "");
const precoDe = a => a.custo_total ? brl(a.custo_total) + (ehAluguel(a) ? "/mês" : "") : brl(a.preco);

function fatosDoImovel(a) {
  return [
    a.quartos != null && `${Number(a.quartos)} quarto${a.quartos == 1 ? "" : "s"}`,
    a.area && Math.round(a.area) + " m²",
    a.vagas > 0 && `${Number(a.vagas)} vaga${a.vagas == 1 ? "" : "s"}`,
    a.custo_m2 && brl(a.custo_m2) + "/m²",
    a.distancia_km != null && "a " + km(a.distancia_km),
  ].filter(Boolean);
}

function botoesFeedback(a) {
  const fb = a.feedback, id = Number(a.id);
  return `
    <button type="button" class="btn-icone joinha ${fb === 1 ? "marcado" : ""}" aria-pressed="${fb === 1}"
            title="Bom achado (ensina o bot)" aria-label="Bom achado"
            onclick="darFeedback(${id}, ${fb === 1 ? "null" : "true"})">👍</button>
    <button type="button" class="btn-icone joinha ${fb === 0 ? "marcado" : ""}" aria-pressed="${fb === 0}"
            title="Não quero (ensina o bot)" aria-label="Não quero"
            onclick="darFeedback(${id}, ${fb === 0 ? "null" : "false"})">👎</button>`;
}

function renderCard(a) {
  const [cls, rotulo] = veredito(a);
  const score = Number(a.score) || null;
  const scoreClass = !score ? "na" : score >= 8 ? "alto" : score >= 5 ? "medio" : "baixo";
  const novo = a.ativo !== 0 && dataDe(a.primeira_vez) > Date.now() - 864e5;
  const fatos = a.custo_total ? fatosDoImovel(a)
    : [envioDe(a), a.vendedor && (a.vendedor === "loja" ? "loja" : "particular")].filter(Boolean);
  const thumb = a.imagem
    ? `<img class="cartao-foto" src="${urlSegura(a.imagem)}" loading="lazy" alt=""
         referrerpolicy="no-referrer" onerror="this.remove()">`
    : "";

  return `
  <article class="cartao v-${cls} ${a.ativo === 0 ? "fora-do-ar" : ""}" data-id="${Number(a.id)}" onclick="verDetalhe(${Number(a.id)})">
    <div class="cartao-topo">
      ${thumb}
      <div class="cartao-texto">
        <button type="button" class="cartao-titulo">${esc(a.titulo || "Sem título")}</button>
        <div class="cartao-preco">${precoDe(a)} ${textoPct(a)}</div>
        ${fatos.length ? `<div class="cartao-fatos">${fatos.map(f => `<span>${esc(f)}</span>`).join("")}</div>` : ""}
        <div class="cartao-local">${esc(a.local)}${a.busca_nome ? `<span class="cartao-busca">${esc(a.busca_nome)}</span>` : ""}</div>
      </div>
      <div class="selo ${scoreClass}" title="Nota de 1 a 10">${score ?? "?"}</div>
    </div>
    <p class="cartao-veredito">
      <strong>${rotulo}</strong>${novo ? '<span class="etiqueta novo">novo</span>' : ""}${
        a.ativo === 0 ? '<span class="etiqueta fora">sumiu da busca há 2+ dias</span>' : ""}
      ${a.motivo ? `<span>${esc(a.motivo)}</span>` : ""}
    </p>
    <div class="cartao-rodape" onclick="event.stopPropagation()">
      <a class="btn pequeno" href="${urlSegura(a.url)}" target="_blank" rel="noopener noreferrer">Abrir na OLX</a>
      <span class="feedback">${botoesFeedback(a)}</span>
    </div>
  </article>`;
}

function pintarCartoes(lista, vazio) {
  $("grade").innerHTML = lista.length ? lista.map(renderCard).join("") : `<div class="vazio">${vazio}</div>`;
}

// ── TELA: ACHADOS ─────────────────────────────────────────

// ordenações: as de imóvel usam a ficha guardada (distância, custo total, R$/m², área)
const ORDENS = {
  imovel: [["nota", "Melhor nota"], ["perto", "Mais perto"], ["custo", "Menor custo total"],
           ["m2", "Menor R$/m²"], ["area", "Maior área"], ["recente", "Mais novos"]],
  outros: [["nota", "Melhor nota"], ["preco", "Menor preço"], ["recente", "Mais novos"]],
};
const ordensDe = tipo => ORDENS[tipo === "imovel" ? "imovel" : "outros"];
const opcoesDeOrdem = (ordens, atual) =>
  ordens.map(([o, nome]) => `<option value="${o}" ${o === atual ? "selected" : ""}>${nome}</option>`).join("");

let achados = { categorias: [], anuncios: [] };
let categoriaAtiva = "", ordemGeral = "nota", soBoas = lembrado("soBoas") === "1", textoAchados = "";
let mostrados = POR_PAGINA;

async function carregarAchados(minha) {
  modalidadesComBusca();
  if (!ordensDe(modalidade).some(([o]) => o === ordemGeral)) ordemGeral = "nota";
  const d = await api("GET", `/anuncios?tipo=${modalidade}&ordem=${ordemGeral}&limite=1000`);
  if (minha !== vez) return;
  achados = d;
  if (!d.categorias.some(c => c.nome === categoriaAtiva)) categoriaAtiva = "";
  mostrados = POR_PAGINA;
  const total = d.categorias.reduce((s, c) => s + c.n, 0);
  $("tela").innerHTML = `
    <div class="cabeca">
      <div>
        <h1>Achados</h1>
        <p class="sub">Anúncios no ar que passaram na avaliação, juntando todas as suas buscas.</p>
      </div>
    </div>
    ${abasModalidade()}
    <div class="barra">
      <input type="search" id="texto-achados" class="campo" placeholder="Procurar por título, bairro ou nome da busca"
             aria-label="Procurar nos achados" value="${esc(textoAchados)}">
      <div class="segmentos" role="group" aria-label="Quais anúncios mostrar">
        <button type="button" id="seg-todos" onclick="filtrarBoas(false)">Todos</button>
        <button type="button" id="seg-boas" onclick="filtrarBoas(true)">Só boas opções</button>
      </div>
      <label class="ordem">Ordenar por
        <select class="campo" id="ordem-achados" onchange="ordenarAchados(this.value)">${opcoesDeOrdem(ordensDe(modalidade), ordemGeral)}</select>
      </label>
    </div>
    ${d.categorias.length > 1 ? `<div class="chips" id="chips-categoria" role="group" aria-label="Categoria da OLX">
      <button type="button" class="chip" data-cat="">Todas <span class="conta">${total}</span></button>
      ${d.categorias.map(c => `<button type="button" class="chip" data-cat="${esc(c.nome)}">${esc(c.nome)}
        <span class="conta">${Number(c.n)}</span></button>`).join("")}</div>` : ""}
    <p class="contagem" id="contagem"></p>
    <div class="grade-cartoes" id="grade"></div>
    <div class="mais" id="mais"></div>`;
  $("texto-achados").addEventListener("input", e => { textoAchados = e.target.value; mostrados = POR_PAGINA; pintarAchados(); });
  $("chips-categoria")?.addEventListener("click", e => {
    const b = e.target.closest("button[data-cat]");
    if (b) { categoriaAtiva = b.dataset.cat; mostrados = POR_PAGINA; pintarAchados(); }
  });
  pintarAchados();
}

// filtros de texto, categoria e "só boas" rodam no navegador: a lista inteira já veio
function pintarAchados() {
  const t = semAcento(textoAchados.trim());
  const lista = achados.anuncios.filter(a =>
    (!categoriaAtiva || a.categoria === categoriaAtiva)
    && (!soBoas || a.recomendacao === "COMPRAR")
    && (!t || semAcento([a.titulo, a.local, a.busca_nome, a.motivo].join(" ")).includes(t)));
  resultados = achados.anuncios;
  const filtrando = categoriaAtiva || soBoas || t;
  pintarCartoes(lista.slice(0, mostrados), filtrando
    ? `<h2>Nada com esses filtros</h2><button type="button" class="btn" onclick="limparFiltrosAchados()">Limpar filtros</button>`
    : `<h2>Nada no ar que valha a pena</h2><p>Quando o bot aprovar um anúncio desta modalidade, ele aparece aqui.</p>`);
  $("contagem").textContent = `${lista.length} anúncio${lista.length === 1 ? "" : "s"}`
    + (filtrando ? ` de ${achados.anuncios.length}` : "");
  $("mais").innerHTML = lista.length > mostrados
    ? `<button type="button" class="btn" onclick="mostrarMaisAchados()">Mostrar mais ${Math.min(POR_PAGINA, lista.length - mostrados)} (faltam ${lista.length - mostrados})</button>` : "";
  $("seg-todos").setAttribute("aria-pressed", !soBoas);
  $("seg-boas").setAttribute("aria-pressed", soBoas);
  document.querySelectorAll("#chips-categoria .chip").forEach(b =>
    b.setAttribute("aria-pressed", b.dataset.cat === categoriaAtiva));
}

function filtrarBoas(so) {
  soBoas = so;
  lembrar("soBoas", so ? "1" : "0");
  mostrados = POR_PAGINA;
  pintarAchados();
}

function ordenarAchados(ordem) {
  ordemGeral = ordem;
  mostrar();
}

function mostrarMaisAchados() {
  mostrados += POR_PAGINA;
  pintarAchados();
}

function limparFiltrosAchados() {
  categoriaAtiva = ""; textoAchados = ""; soBoas = false;
  lembrar("soBoas", "0");
  $("texto-achados").value = "";
  pintarAchados();
}

// ── TELA: UMA BUSCA ───────────────────────────────────────

let filtroRec = null, ordemBusca = "nota", comForaDoAr = false, textoBusca = "", temMais = false;
let ultimaStats = null, buscaDosFiltros = null;

const ROTULO_IMOVEL = { qualquer: "apartamento ou casa", apartamento: "apartamento", casa: "casa", quarto: "quarto" };

// a busca descrita em uma frase (o que ela procura, onde e por quanto)
const quartos = q => `${Number(q)} quarto${q == 1 ? "" : "s"}`;

function descreverBusca(b) {
  const ex = b.filtros_extra || {};
  const onde = b.estado && b.estado !== "brasil" ? b.estado.toUpperCase() : "todo o Brasil";
  const partes = [];
  if (b.tipo === "imovel") {
    partes.push(`${ex.negocio === "venda" ? "Venda" : "Aluguel"} de ${ROTULO_IMOVEL[ex.imovel] || ROTULO_IMOVEL.qualquer}`
      + ` em ${ex.cidade ? ex.cidade + " (" + onde + ")" : onde}`);
    if (ex.bairros?.length) partes.push("bairros: " + [].concat(ex.bairros).join(", "));
    if (ex.quartos_min || ex.quartos_max) partes.push(
      ex.quartos_min && ex.quartos_max ? (ex.quartos_min == ex.quartos_max ? quartos(ex.quartos_min) : `${ex.quartos_min} a ${ex.quartos_max} quartos`)
      : ex.quartos_min ? `${ex.quartos_min} ou mais quartos` : `até ${quartos(ex.quartos_max)}`);
    if (ex.raio_km) partes.push(`a até ${ex.raio_km} km do ponto escolhido`);
    if (b.preco_max) partes.push(`até ${brl(b.preco_max)}${ex.negocio === "venda" ? "" : " por mês no total"}`);
  } else {
    const termo = b.termo || "qualquer anúncio";
    partes.push(`“${termo}” em ${onde}`);
    if (b.preco_min) partes.push(`a partir de ${brl(b.preco_min)}`);
    if (b.preco_max) partes.push(`até ${brl(b.preco_max)}`);
  }
  return partes.join(", ");
}

function situacaoDaBusca(b) {
  if (b.status === "pausada") return "Pausada: não varre nem avisa até você retomar.";
  const quando = b.ultimo_scan ? `Última varredura ${haQuanto(b.ultimo_scan)}` : "Ainda não foi varrida";
  if (b.status === "erro") return `${quando}, e a última tentativa deu erro. O bot tenta de novo sozinho.`;
  if (b.fase === "scan") return "Primeira varredura em andamento: os anúncios vão aparecendo.";
  return `${quando}; varre a cada ${Number(b.intervalo_min)} min.`;
}

// cartões de resumo: cada modalidade mostra os SEUS números (última foto diária)
function numerosDaBusca(busca, stats) {
  const m = (stats.metricas || []).at(-1) || {};
  const enc = stats.encerrados || {}, ar = stats.no_ar || {};
  const item = (rotulo, valor, cls = "") => `<div class="numero ${cls}"><dt>${rotulo}</dt><dd>${valor}</dd></div>`;
  const dias = v => v != null ? num(v) + " dias" : "—";
  const comuns = item("Boas opções", Number(ar.comprar) || 0, "bom") + item("Vale olhar", Number(ar.ver) || 0);
  if (busca.tipo === "imovel") {
    return comuns
      + item("Custo mensal mediano", brl(m.custo_mediano))
      + item("R$/m² mediano", m.m2_mediano ? brl(m.m2_mediano) : "—")
      + item("Distância mediana", m.distancia_mediana != null ? km(m.distancia_mediana) : "—")
      + item("Ficam no ar por", dias(enc.dias_medio));
  }
  return comuns
    + item("Mediana do mercado", brl(m.mediana_mercado || stats.preco_medio))
    + item("Mais barato no ar", brl(m.preco_min))
    + item("Ficam no ar por", dias(enc.dias_medio));
}

function urlDaLista(bid, offset) {
  return `/buscas/${bid}/resultados?limite=${POR_PAGINA}&offset=${offset}&ordem=${ordemBusca}`
    + (comForaDoAr ? "" : "&ativos=1")
    + (filtroRec ? "&recomendacao=" + filtroRec : "")
    + (textoBusca.trim() ? "&q=" + encodeURIComponent(textoBusca.trim()) : "");
}

async function carregarBusca(minha) {
  const bid = buscaAtiva, busca = buscas.find(b => b.id == bid);
  if (!busca) {
    $("tela").innerHTML = `<div class="vazio"><h2>Essa busca não existe mais</h2>
      <a class="btn" href="#buscas">Ver as buscas</a></div>`;
    return;
  }
  if (buscaDosFiltros !== bid) {           // filtros são da busca: outra busca começa limpa
    buscaDosFiltros = bid; filtroRec = null; textoBusca = ""; comForaDoAr = false;
  }
  if (!ordensDe(busca.tipo).some(([o]) => o === ordemBusca)) ordemBusca = "nota";
  const [lista, stats] = await Promise.all([api("GET", urlDaLista(bid, 0)), api("GET", `/buscas/${bid}/stats`)]);
  if (minha !== vez) return;
  resultados = lista;
  temMais = lista.length === POR_PAGINA;
  ultimaStats = { busca, stats };
  const ar = stats.no_ar || {}, id = Number(bid);
  const est = estadoDaBusca(busca);
  const abas = [[null, "Todos", ar.total], ["COMPRAR", "Boas opções", ar.comprar],
                ["VER", "Vale olhar", ar.ver], ["IGNORAR", "Descartados", ar.ignorar]];

  $("tela").innerHTML = `
    <a class="voltar" href="#buscas">← Todas as buscas</a>
    <div class="cabeca">
      <div>
        <h1>${esc(busca.nome)} ${est ? `<span class="etiqueta ${est[0]}">${est[1]}</span>` : ""}</h1>
        <p class="sub">${esc(descreverBusca(busca))}</p>
        <p class="sub fraco">${esc(situacaoDaBusca(busca))}</p>
      </div>
      <div class="acoes">
        ${busca.status === "pausada"
          ? `<button type="button" class="btn" onclick="retomar(${id})">Retomar</button>`
          : `<button type="button" class="btn" onclick="scanAgora(${id})">Varrer agora</button>
             <button type="button" class="btn" onclick="pausar(${id})">Pausar</button>`}
        <button type="button" class="btn" onclick="editarBusca(${id})">Editar</button>
        <button type="button" class="btn perigo-suave" onclick="deletarBusca(${id})">Apagar</button>
      </div>
    </div>

    <dl class="numeros">${numerosDaBusca(busca, stats)}</dl>

    <div class="graficos">
      <section class="painel">
        <h2>${busca.tipo === "imovel" ? "Custo mensal mediano, por dia" : "Mediana do mercado, por dia"}</h2>
        <div class="grafico" id="area-precos"><canvas id="chart-precos"></canvas></div>
      </section>
      <section class="painel">
        <h2>Notas dos anúncios no ar</h2>
        <div class="grafico" id="area-scores"><canvas id="chart-scores"></canvas></div>
      </section>
    </div>

    <div class="barra">
      <div class="segmentos" id="abas-rec" role="group" aria-label="Quais anúncios mostrar">
        ${abas.map(([r, nome, n]) => `<button type="button" data-rec="${r || ""}">${nome} <span class="conta">${Number(n) || 0}</span></button>`).join("")}
      </div>
      <input type="search" id="texto-busca" class="campo" placeholder="Procurar por título ou bairro"
             aria-label="Procurar nos anúncios desta busca" value="${esc(textoBusca)}">
      <label class="ordem">Ordenar por
        <select class="campo" id="ordem-busca" onchange="ordenarBusca(this.value)">${opcoesDeOrdem(ordensDe(busca.tipo), ordemBusca)}</select>
      </label>
    </div>
    ${stats.fora_do_ar ? `<label class="marcar"><input type="checkbox" id="fora-do-ar" ${comForaDoAr ? "checked" : ""}
        onchange="alternarForaDoAr(this.checked)"> Mostrar também os ${Number(stats.fora_do_ar)} que sumiram da busca da OLX há 2 dias ou mais</label>` : ""}
    <div class="grade-cartoes" id="grade"></div>
    <div class="mais" id="mais"></div>`;

  $("abas-rec").addEventListener("click", e => {
    const b = e.target.closest("button[data-rec]");
    if (b) { filtroRec = b.dataset.rec || null; recarregarLista(); }
  });
  let espera = null;
  $("texto-busca").addEventListener("input", e => {
    textoBusca = e.target.value;
    clearTimeout(espera);
    espera = setTimeout(recarregarLista, 300);
  });
  pintarLista();
  pintarGraficos();
}

function pintarLista() {
  pintarCartoes(resultados, filtroRec || textoBusca.trim()
    ? `<h2>Nada com esses filtros</h2><button type="button" class="btn" onclick="limparFiltrosBusca()">Limpar filtros</button>`
    : `<h2>Nenhum anúncio no ar</h2><p>O bot ainda não encontrou anúncios para esta busca.</p>`);
  $("mais").innerHTML = temMais
    ? `<button type="button" class="btn" onclick="mostrarMaisDaBusca()">Mostrar mais ${POR_PAGINA}</button>` : "";
  document.querySelectorAll("#abas-rec button").forEach(b =>
    b.setAttribute("aria-pressed", (b.dataset.rec || null) === filtroRec));
}

// só a lista (trocar filtro/ordem não refaz cabeçalho nem gráficos, e o campo de texto não perde o foco)
async function recarregarLista(acrescentar = false) {
  const minha = ++vez, bid = buscaAtiva;
  try {
    const lista = await api("GET", urlDaLista(bid, acrescentar ? resultados.length : 0));
    if (minha !== vez || bid !== buscaAtiva) return;
    resultados = acrescentar ? resultados.concat(lista) : lista;
    temMais = lista.length === POR_PAGINA;
    pintarLista();
  } catch (e) {
    toast("Erro: " + e.message, "err");
  }
}

function ordenarBusca(ordem)      { ordemBusca = ordem; recarregarLista(); }
function alternarForaDoAr(marcado) { comForaDoAr = marcado; recarregarLista(); }
function mostrarMaisDaBusca()     { recarregarLista(true); }
function limparFiltrosBusca() {
  filtroRec = null; textoBusca = "";
  $("texto-busca").value = "";
  recarregarLista();
}

// ── DETALHE DO ANÚNCIO ────────────────────────────────────

function verDetalhe(anuncioId) {
  const item = resultados.find(r => r.id == anuncioId);
  if (!item) return;
  $("detalhe-titulo").textContent = item.titulo || "Anúncio";
  const [cls, rotulo] = veredito(item);
  const lista = (titulo, klass, itens) => itens?.length ? `
      <section class="detalhe-secao">
        <h3>${titulo}</h3>
        <ul class="lista-${klass}">${itens.map(p => `<li>${esc(p)}</li>`).join("")}</ul>
      </section>` : "";
  const partes = item.custo_total && ehAluguel(item) ? [
      item.preco && "aluguel " + brl(item.preco),
      item.condominio > 0 && "condomínio " + brl(item.condominio),
      item.iptu > 0 && "IPTU " + brl(item.iptu)].filter(Boolean) : [];
  const temAvaliacao = Boolean(item.resumo || item.motivo);
  const fatos = item.custo_total ? fatosDoImovel(item) : [envioDe(item)];
  const meta = [item.local, item.vendedor,
                item.data_postagem && "publicado em " + item.data_postagem.replace("T", " ").slice(0, 16),
                item.gerado_em && "avaliado em " + dataLocal(item.gerado_em)].filter(Boolean);

  $("detalhe-body").innerHTML = `
    <div class="detalhe-topo">
      ${item.imagem ? `<img class="detalhe-foto" src="${urlSegura(item.imagem)}" alt="" referrerpolicy="no-referrer" onerror="this.remove()">` : ""}
      <div>
        <div class="detalhe-preco">${precoDe(item)} ${textoPct(item)}</div>
        ${partes.length > 1 ? `<p class="sub">${esc(partes.join(" + "))}</p>` : ""}
        <p class="detalhe-veredito v-${cls}"><strong>${rotulo}</strong>${
          item.score ? ` <span class="nota">nota ${Number(item.score)} de 10</span>` : ""}</p>
        ${fatos.filter(Boolean).length ? `<div class="cartao-fatos">${fatos.filter(Boolean).map(f => `<span>${esc(f)}</span>`).join("")}</div>` : ""}
        <p class="sub fraco">${meta.map(esc).join(", ")}</p>
        ${item.ativo === 0 ? '<p class="sub fraco">Não aparece na busca da OLX há 2 dias ou mais (a página dele ainda existia na última conferência).</p>' : ""}
        <div class="detalhe-acoes">
          <a class="btn primario" href="${urlSegura(item.url)}" target="_blank" rel="noopener noreferrer">Abrir na OLX</a>
          ${visao !== "buscas" && item.busca_id ? `<a class="btn" href="#buscas/${Number(item.busca_id)}" onclick="$('dlg-detalhe').close()">Ver a busca${
            item.busca_nome ? " “" + esc(item.busca_nome) + "”" : ""}</a>` : ""}
          <span class="feedback" id="feedback-detalhe">${botoesFeedback(item)}</span>
        </div>
      </div>
    </div>
    ${temAvaliacao ? `
    <section class="detalhe-secao">
      <h3>Avaliação</h3>
      ${item.resumo ? `<p>${esc(item.resumo)}</p>` : ""}
      ${item.motivo ? `<p class="sub">${esc(item.motivo)}</p>` : ""}
    </section>` : ""}
    ${lista("Pontos positivos", "pros", item.pros)}
    ${lista("Pontos negativos", "contras", item.contras)}
    ${lista("Observações", "obs", item.observacoes)}
    ${item.descricao && item.descricao !== "(sem descrição)" ? `
    <section class="detalhe-secao">
      <h3>Descrição do anúncio</h3>
      <p class="descricao">${esc(item.descricao)}</p>
    </section>` : ""}`;
  abrirDialogo("dlg-detalhe");
}

// 👍/👎 ensinam o classificador (o mesmo dos botões no Telegram)
async function darFeedback(aid, gostou) {
  try {
    await api("POST", `/anuncios/${aid}/feedback`, { gostou });
  } catch (e) {
    toast("Erro: " + e.message, "err");
    return;
  }
  const item = resultados.find(r => r.id == aid);
  if (item) {
    item.feedback = gostou === null ? null : (gostou ? 1 : 0);
    const el = document.querySelector(`.cartao[data-id="${Number(aid)}"]`);
    if (el) el.outerHTML = renderCard(item);
    if ($("dlg-detalhe").open && $("feedback-detalhe")) $("feedback-detalhe").innerHTML = botoesFeedback(item);
  }
  toast(gostou === null ? "Opinião removida" : gostou ? "Anotado: bom achado" : "Anotado: não quero anúncios assim", "ok");
}

// ── GRÁFICOS ──────────────────────────────────────────────

const cor = nome => getComputedStyle(document.documentElement).getPropertyValue(nome).trim();

function semGrafico(idArea, texto) {
  $(idArea).innerHTML = `<p class="vazio-pequeno">${texto}</p>`;
}

function pintarGraficos() {
  if (!ultimaStats || !$("area-precos")) return;       // só a tela de uma busca tem gráficos
  const { busca, stats } = ultimaStats;
  for (const c of Object.values(charts)) c.destroy();
  charts = {};
  $("area-precos").innerHTML = '<canvas id="chart-precos"></canvas>';
  $("area-scores").innerHTML = '<canvas id="chart-scores"></canvas>';
  if (typeof Chart === "undefined") {
    semGrafico("area-precos", "Gráfico indisponível: a biblioteca não carregou.");
    semGrafico("area-scores", "Gráfico indisponível: a biblioteca não carregou.");
    return;
  }
  const eixo = { ticks: { color: cor("--tinta-suave"), font: { size: 11 } }, grid: { color: cor("--linha") } };
  const base = { responsive: true, maintainAspectRatio: false, animation: false, plugins: { legend: { display: false } } };

  // a série diária da modalidade; busca recém-criada (sem foto ainda) usa o histórico de preços
  const campo = busca.tipo === "imovel" ? "custo_mediano" : "mediana_mercado";
  let serie = (stats.metricas || []).filter(m => m[campo]).map(m => ({ dia: m.dia, valor: m[campo] }));
  if (serie.length < 2) serie = (stats.historico_precos || []).map(h => ({ dia: h.dia, valor: h.preco_medio }));
  serie.sort((x, y) => x.dia < y.dia ? -1 : 1);
  if (serie.length < 2) {
    semGrafico("area-precos", "O gráfico aparece quando houver dois dias de dados.");
  } else {
    charts.precos = new Chart($("chart-precos"), {
      type: "line",
      data: {
        labels: serie.map(d => d.dia.slice(8, 10) + "/" + d.dia.slice(5, 7)),
        datasets: [{ data: serie.map(d => Math.round(d.valor)), borderColor: cor("--azul"),
                     backgroundColor: cor("--azul-fundo"), borderWidth: 2, fill: true, tension: 0.25, pointRadius: 2 }],
      },
      options: { ...base, scales: { x: { ...eixo, grid: { display: false } },
                                    y: { ...eixo, ticks: { ...eixo.ticks, callback: v => brl(v) } } } },
    });
  }

  const mapa = {};
  (stats.distribuicao_scores || []).forEach(d => mapa[d.score] = d.quantidade);
  if (!Object.keys(mapa).length) {
    semGrafico("area-scores", "Nenhum anúncio no ar com nota ainda.");
  } else {
    const notas = Array.from({ length: 10 }, (_, i) => i + 1);
    charts.scores = new Chart($("chart-scores"), {
      type: "bar",
      data: {
        labels: notas,
        datasets: [{ data: notas.map(s => mapa[s] || 0), borderRadius: 3,
                     backgroundColor: notas.map(s => cor(s >= 8 ? "--verde" : s >= 5 ? "--ambar" : "--vermelho")) }],
      },
      options: { ...base, scales: { x: { ...eixo, grid: { display: false } },
                                    y: { ...eixo, ticks: { ...eixo.ticks, precision: 0 } } } },
    });
  }
}

// ── TELA: MÉTRICAS ────────────────────────────────────────

function variacao(b, campo) {
  const a = b.atual?.[campo], x = b.antes?.[campo];
  if (!a || !x) return "";
  const pct = Math.round(100 * (a - x) / x);
  return ` <span class="pct ${pct < 0 ? "bom" : pct > 0 ? "caro" : ""}" title="em relação a 7 dias antes">${pct > 0 ? "+" : ""}${pct}%</span>`;
}

// colunas: [título, valor p/ ordenar, formato, campo da variação em 7 dias]. Cada modalidade tem as suas
const at  = campo => b => b.atual?.[campo] ?? null;
const enc = campo => b => b.encerrados?.[campo] ?? null;
const COLUNAS_COMUNS = [
  ["No ar", at("ativos"), num], ["Novos", at("novos"), num],
  ["Boas", at("boas"), num], ["Alertas", at("alertas"), num],
];
const COLUNAS = {
  imovel: [...COLUNAS_COMUNS,
    ["Custo mediano", at("custo_mediano"), brl, "custo_mediano"],
    ["Faixa do meio", at("custo_q1"), (v, b) => v ? brl(v) + " a " + brl(b.atual.custo_q3) : "—"],
    ["R$/m²", at("m2_mediano"), brl, "m2_mediano"],
    ["Área", at("area_mediana"), v => v ? num(v) + " m²" : "—"],
    ["Distância", at("distancia_mediana"), km],
    ["No teto", at("dentro_do_teto"), num],
    ["Dias no ar", at("dias_no_ar"), num],
    ["Duram (dias)", enc("dias_medio"), num],
  ],
  outros: [...COLUNAS_COMUNS,
    ["Mercado", at("mediana_mercado"), brl, "mediana_mercado"],
    ["Seu teto", b => b.preco_max || null, brl],
    ["Mais barato", at("preco_min"), brl],
    ["No teto", at("abaixo_do_teto"), num],
    ["Maior desconto", at("melhor_pct"), v => v != null ? Math.abs(v) + "% " + (v <= 0 ? "abaixo" : "acima") : "—"],
    ["Com envio", at("com_envio"), num],
    ["Dias no ar", at("dias_no_ar"), num],
    ["Duram (dias)", enc("dias_medio"), num],
    ["Baixaram o preço", enc("baixaram"), num],
  ],
};

let dadosMetricas = [], ordemMetricas = { coluna: -1, desc: false };   // -1 = pelo nome

async function carregarMetricas(minha) {
  modalidadesComBusca();
  const dados = await api("GET", `/metricas?tipo=${modalidade}`);
  if (minha !== vez) return;
  dadosMetricas = dados;
  const com = dados.filter(b => b.atual);
  const soma = campo => com.reduce((s, b) => s + (Number(b.atual[campo]) || 0), 0);
  const item = (rotulo, valor, cls = "") => `<div class="numero ${cls}"><dt>${rotulo}</dt><dd>${num(valor)}</dd></div>`;
  const dia = com[0]?.atual.dia;
  const bairros = modalidade !== "imovel" ? "" : com.filter(b => b.atual.bairros && Object.keys(b.atual.bairros).length).map(b => `
      <section class="painel">
        <h2>Bairros com mais anúncios em “${esc(b.nome)}”</h2>
        <div class="rolagem"><table class="tabela">
          <thead><tr><th>Bairro</th><th class="n">Anúncios</th><th class="n">Custo mediano</th></tr></thead>
          <tbody>${Object.entries(b.atual.bairros).map(([nome, x]) =>
            `<tr><td>${esc(nome)}</td><td class="n">${Number(x.n)}</td><td class="n">${brl(x.custo)}</td></tr>`).join("")}</tbody>
        </table></div>
      </section>`).join("");
  $("tela").innerHTML = `
    <div class="cabeca">
      <div>
        <h1>Métricas</h1>
        <p class="sub">${dia ? `Foto de ${esc(dia.split("-").reverse().join("/"))}. ` : ""}O bot tira uma por dia de cada busca; a porcentagem ao lado de um valor compara com 7 dias antes.</p>
      </div>
    </div>
    ${abasModalidade()}
    <dl class="numeros">
      ${item("Buscas", dados.length)}${item("Anúncios no ar", soma("ativos"))}${item("Novos no dia", soma("novos"))}
      ${item("Boas opções", soma("boas"), "bom")}${item("Alertas no dia", soma("alertas"))}
      ${item("Saíram do ar em 30 dias", dados.reduce((s, b) => s + (b.encerrados?.n || 0), 0))}
    </dl>
    <section class="painel">
      ${com.length ? `<div class="rolagem"><table class="tabela ordenavel" id="tabela-metricas"></table></div>
        <p class="sub fraco">Clique no título de uma coluna para ordenar, e numa linha para abrir a busca.</p>`
      : '<p class="vazio-pequeno">Ainda sem métricas: a primeira foto sai na próxima faxina diária do bot.</p>'}
    </section>
    ${bairros}`;
  if (com.length) pintarTabelaMetricas();
}

function pintarTabelaMetricas() {
  const colunas = COLUNAS[modalidade === "imovel" ? "imovel" : "outros"];
  const { coluna, desc } = ordemMetricas;
  const valor = coluna < 0 || !colunas[coluna] ? b => semAcento(b.nome) : colunas[coluna][1];
  const linhas = dadosMetricas.filter(b => b.atual).sort((x, y) => {
    const a = valor(x), b = valor(y);
    if (a == null || b == null) return (a == null) - (b == null);          // sem dado vai sempre para o fim
    return (a < b ? -1 : a > b ? 1 : 0) * (desc ? -1 : 1);
  });
  const seta = i => i === coluna ? (desc ? " ▼" : " ▲") : "";
  const sort = i => i === coluna ? `aria-sort="${desc ? "descending" : "ascending"}"` : "";
  $("tabela-metricas").innerHTML = `
    <thead><tr>
      <th ${sort(-1)}><button type="button" onclick="ordenarMetricas(-1)">Busca${seta(-1)}</button></th>
      ${colunas.map(([t], i) => `<th class="n" ${sort(i)}><button type="button" onclick="ordenarMetricas(${i})">${t}${seta(i)}</button></th>`).join("")}
    </tr></thead>
    <tbody>${linhas.map(b => `<tr onclick="location.hash='#buscas/${Number(b.id)}'">
      <td><a href="#buscas/${Number(b.id)}">${esc(b.nome)}</a>${b.status === "pausada" ? ' <span class="etiqueta pausada">Pausada</span>' : ""}</td>
      ${colunas.map(([, v, fmt, campoVar]) => `<td class="n">${fmt(v(b), b)}${campoVar ? variacao(b, campoVar) : ""}</td>`).join("")}</tr>`).join("")}
    </tbody>`;
}

function ordenarMetricas(i) {
  // 1º clique numa coluna de número: maiores primeiro; no nome: A a Z
  ordemMetricas = ordemMetricas.coluna === i ? { coluna: i, desc: !ordemMetricas.desc } : { coluna: i, desc: i >= 0 };
  pintarTabelaMetricas();
}

// ── AÇÕES DE BUSCA ────────────────────────────────────────

async function acao(metodo, caminho, ok) {
  try {
    await api(metodo, caminho);
  } catch (e) {
    toast("Erro: " + e.message, "err");
    return false;
  }
  toast(ok, "ok");
  await carregarBuscas();
  return true;
}

async function pausar(bid)  { if (await acao("POST", `/buscas/${bid}/pausar`, "Busca pausada")) mostrar(); }
async function retomar(bid) { if (await acao("POST", `/buscas/${bid}/retomar`, "Busca retomada")) mostrar(); }
const scanAgora = bid => acao("POST", `/buscas/${bid}/scan-agora`, "Varredura pedida: começa em até 30 s");

async function deletarBusca(bid) {
  const b = buscas.find(x => x.id == bid);
  if (!await confirmar(`Apagar a busca “${b?.nome ?? ""}” e todos os anúncios e avaliações dela? Não dá para desfazer.`)) return;
  try {
    await api("DELETE", `/buscas/${bid}`);
  } catch (e) {
    toast("Erro: " + e.message, "err");      // falhou: a busca continua lá
    return;
  }
  toast("Busca apagada", "ok");
  buscaAtiva = null;
  await carregarBuscas();
  if (location.hash === "#buscas") navegar(); else location.hash = "#buscas";
}

// ── FORMULÁRIO: NOVA / EDITAR BUSCA ───────────────────────

const CAMPOS = {   // id do input -> [campo da API, valor padrão]
  "f-nome": ["nome", ""], "f-tipo": ["tipo", "produto"], "f-termo": ["termo", ""],
  "f-estado": ["estado", "brasil"], "f-intervalo": ["intervalo_min", 30],
  "f-preco-min": ["preco_min", 0], "f-preco-max": ["preco_max", 0],
  "f-envio": ["filtro_envio", "qualquer"], "f-vendedor": ["filtro_vendedor", "qualquer"],
  "f-garantia": ["garantia", ""], "f-obs": ["instrucoes", ""],
  "f-condicao": ["condicao", "funcionando"],
};
// filtros_extra da busca de imóvel (os de carro só existem no Telegram: o painel não mexe neles)
const CAMPOS_IMOVEL = ["negocio", "imovel", "cidade", "bairros", "quartos_min", "quartos_max", "vagas_min",
                       "area_min", "centro", "raio_km"];

function preencherForm(b) {
  for (const [id, [campo, padrao]] of Object.entries(CAMPOS)) {
    $(id).value = b?.[campo] ?? padrao;
  }
  $("f-inclusao").value = (b?.criterios_inclusao || []).join("\n");
  $("f-exclusao").value = (b?.criterios_exclusao || []).join("\n");
  const ex = b?.filtros_extra || {};
  for (const k of CAMPOS_IMOVEL) {
    const v = ex[k];
    $("f-im-" + k).value =
      Array.isArray(v) ? v.join(", ") : (v ?? (k === "negocio" ? "aluguel" : k === "imovel" ? "qualquer" : ""));
  }
  $("f-abaixo").value = ex.abaixo_do_mercado || "";
  $("f-limite").value = ex.teto_limite || "";
  $("f-avisar").checked = !!ex.avisar_no_teto;
  mostrarCamposDoTipo();
}

// cada tipo só mostra o que vale para ele (envio e garantia não existem em imóvel)
function mostrarCamposDoTipo() {
  const tipo = $("f-tipo").value;
  $("grupo-imovel").hidden = tipo !== "imovel";
  document.querySelectorAll("#form-busca [data-so]").forEach(el => {
    el.hidden = !el.dataset.so.split(" ").includes(tipo);
  });
  // com o automático ligado o bot refaz o teto todo dia: o campo só mostra o valor atual
  $("f-preco-max").readOnly = tipo === "produto" && Number($("f-abaixo").value) > 0;
  $("dica-termo").textContent = tipo === "produto" ? "" : "(opcional)";
  $("dica-teto").textContent = tipo === "imovel" ? "(total do mês: aluguel + condomínio + IPTU; até 10% acima também avisa)"
    : $("f-preco-max").readOnly ? "(automático: refeito todo dia pela mediana)" : "(0 = sem teto; até 10% acima também avisa)";
}

// imóvel guarda ficha e métricas próprias: busca existente não troca de/para imóvel (a API recusa)
function travarTipos(tipoAtual) {
  for (const o of $("f-tipo").options) {
    o.disabled = tipoAtual != null && (o.value === "imovel") !== (tipoAtual === "imovel");
  }
}

function abrirNovaBusca() {
  $("dlg-busca-titulo").textContent = "Nova busca";
  $("btn-salvar-busca").textContent = "Criar busca";
  $("busca-id-edit").value = "";
  travarTipos(null);
  preencherForm(null);
  $("f-tipo").value = modalidade;                  // a modalidade que a pessoa está olhando
  mostrarCamposDoTipo();
  $("grupo-categorias").hidden = true;             // só existem após a 1ª varredura
  abrirDialogo("dlg-busca");
  $("f-nome").focus();
}

async function carregarCategorias(bid) {
  const grupo = $("grupo-categorias");
  grupo.hidden = true;
  const cats = await api("GET", `/buscas/${bid}/categorias`).catch(() => []);
  if ($("busca-id-edit").value != bid) return;      // o formulário já é de outra busca
  grupo.hidden = !cats.length;
  $("f-categorias").innerHTML = cats.map(c => `
    <label class="categoria-opcao">
      <input type="checkbox" value="${esc(c.nome)}" ${c.selecionada ? "checked" : ""}>
      ${esc(c.nome)} <span class="conta">${Number(c.n)}</span>
    </label>`).join("");
}

function editarBusca(bid) {
  const b = buscas.find(x => x.id == bid);
  if (!b) return;
  $("dlg-busca-titulo").textContent = "Editar busca";
  $("btn-salvar-busca").textContent = "Salvar alterações";
  $("busca-id-edit").value = bid;
  travarTipos(b.tipo);
  preencherForm(b);        // TODOS os campos: antes salvar apagava instruções/vendedor
  carregarCategorias(bid);
  abrirDialogo("dlg-busca");
}

// "Perto de" aceita o link do lugar no Google Maps: !3d/!4d é o lugar, @ é só o centro da tela
function coordenadas(v) {
  const m = v.match(/!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)/) || v.match(/@(-?\d+\.\d+),(-?\d+\.\d+)/);
  return m ? `${m[1]}, ${m[2]}` : v;
}

async function salvarBusca(evento) {
  evento?.preventDefault();
  const bid = $("busca-id-edit").value;
  const dados = {};
  for (const [id, [campo]] of Object.entries(CAMPOS)) {
    dados[campo] = $(id).value.trim();
  }
  for (const c of ["intervalo_min", "preco_min", "preco_max"]) dados[c] = parseInt(dados[c]) || 0;
  // teto automático: o do formulário pode ser de antes da última medição do bot
  if (bid && $("f-preco-max").readOnly) delete dados.preco_max;
  dados.estado = dados.estado.toLowerCase() || "brasil";
  const linhas = id => $(id).value.split("\n").map(s => s.trim()).filter(Boolean);
  dados.criterios_inclusao = linhas("f-inclusao");
  dados.criterios_exclusao = linhas("f-exclusao");
  if (bid && !$("grupo-categorias").hidden) {
    dados.categorias = [...document.querySelectorAll("#f-categorias input:checked")].map(i => i.value);
  }

  if (dados.tipo === "imovel") {
    dados.filtros_extra = {};
    for (const k of CAMPOS_IMOVEL) {
      let v = $("f-im-" + k).value.trim();
      if (k === "centro") v = coordenadas(v);
      if (v) dados.filtros_extra[k] = k === "bairros" ? v.split(",").map(s => s.trim()).filter(Boolean) : v;
    }
  } else {
    const antes = bid ? buscas.find(x => x.id == bid) : null;
    // deixou de ser imóvel: os filtros de imóvel não valem mais
    if (antes?.tipo === "imovel") dados.filtros_extra = {};
    if (dados.tipo === "carro" && antes?.tipo === "produto") dados.filtros_extra = {};   // os de produto não valem em carro
    if (dados.tipo === "produto") {    // junta aos que o painel não mostra (pente_min)
      const { abaixo_do_mercado, teto_limite, avisar_no_teto, ...outros } = dados.filtros_extra || antes?.filtros_extra || {};
      dados.filtros_extra = outros;
      if (Number($("f-abaixo").value)) outros.abaixo_do_mercado = Number($("f-abaixo").value);
      if (Number($("f-limite").value)) outros.teto_limite = Number($("f-limite").value);
      if ($("f-avisar").checked) outros.avisar_no_teto = 1;
    }
  }
  if (!dados.nome) return erroNoCampo("f-nome", "Dê um nome para a busca.");
  if (!dados.termo && dados.tipo === "produto") return erroNoCampo("f-termo", "Escreva o termo de busca.");

  const botao = $("btn-salvar-busca");
  botao.disabled = true;                // duplo clique criava a busca duas vezes
  try {
    const r = await api(bid ? "PATCH" : "POST", bid ? `/buscas/${bid}` : "/buscas", dados);
    toast(bid ? "Busca atualizada" : "Busca criada: a primeira varredura começa em até 30 s", "ok");
    $("dlg-busca").close();
    modalidade = dados.tipo;
    lembrar("modalidade", modalidade);
    await carregarBuscas();
    const destino = "#buscas/" + (bid || r.id);
    if (location.hash === destino) navegar(); else location.hash = destino;
  } catch (e) {
    toast("Erro: " + e.message, "err");
  } finally {
    botao.disabled = false;
  }
}

function erroNoCampo(id, msg) {
  toast(msg, "err");
  $(id).focus();
}

// ── DIÁLOGOS / TOAST / TEMA ───────────────────────────────

function abrirDialogo(id) {
  const d = $(id);
  if (!d.open) d.showModal();
  d.querySelector(".dialogo-corpo").scrollTop = 0;
}

// confirmação própria (o confirm() do navegador não diz o que será apagado com clareza e trava a página)
function confirmar(texto) {
  const d = $("dlg-confirma");
  $("confirma-texto").textContent = texto;
  d.returnValue = "";
  d.showModal();
  $("confirma-nao").focus();
  return new Promise(resolve => d.addEventListener("close", () => resolve(d.returnValue === "sim"), { once: true }));
}

let _toastTimer = null;
function toast(msg, tipo = "ok") {
  const el = $("toast");
  el.textContent = msg;
  el.className = `toast ${tipo}`;
  el.hidden = false;
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => { el.hidden = true; }, tipo === "err" ? 6000 : 3500);
}

function alternarTema() {
  const atual = document.documentElement.dataset.tema
    || (matchMedia("(prefers-color-scheme: dark)").matches ? "escuro" : "claro");
  const novo = atual === "escuro" ? "claro" : "escuro";
  document.documentElement.dataset.tema = novo;
  lembrar("tema", novo);
  pintarGraficos();                     // as cores dos gráficos vêm do tema
}

// ── INIT ──────────────────────────────────────────────────

function ligarEventos() {
  $("btn-nova-busca").addEventListener("click", abrirNovaBusca);
  $("btn-tema").addEventListener("click", alternarTema);
  $("novidades").addEventListener("click", atualizarTela);
  $("filtro-buscas").addEventListener("input", renderLateral);
  $("f-tipo").addEventListener("change", mostrarCamposDoTipo);
  $("f-abaixo").addEventListener("input", mostrarCamposDoTipo);
  $("form-busca").addEventListener("submit", salvarBusca);
  $("confirma-sim").addEventListener("click", () => $("dlg-confirma").close("sim"));
  $("confirma-nao").addEventListener("click", () => $("dlg-confirma").close(""));
  document.querySelectorAll("dialog [data-fechar]").forEach(b =>
    b.addEventListener("click", () => b.closest("dialog").close()));
  // clicar fora fecha o detalhe (o formulário não: um clique errado perdia o que foi digitado)
  let apertouFora = false;
  const det = $("dlg-detalhe");
  det.addEventListener("pointerdown", e => { apertouFora = e.target === det; });
  det.addEventListener("click", e => { if (e.target === det && apertouFora) det.close(); });
  // o título do cartão é um botão (teclado); o clique no cartão inteiro já abre o detalhe
  window.addEventListener("hashchange", navegar);
}

async function init() {
  ligarEventos();
  await Promise.all([carregarStatus(), carregarBuscas()]);
  navegar();
  setInterval(carregarStatus, 12000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) carregarStatus(); });
}

init();
