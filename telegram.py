"""
telegram.py — Telegram: envio dos alertas (parse_mode HTML) e comandos (long-polling getUpdates)

Um token e uma sessão HTTP p/ tudo. Todo texto vindo de anúncio passa por esc():
um título com '<' ou '&' fazia o Telegram recusar a mensagem e o alerta sumia
sem rastro. Só aceita comandos do CHAT_ID configurado no .env. Nunca configurar
webhook neste bot: mataria o getUpdates.
"""
import gc
import html
import logging
import os
import re
import threading
from contextlib import contextmanager
import time

from curl_cffi import CurlMime
from curl_cffi.requests import Session, exceptions as erros

import avaliador
import banco as db
import espera
import validacao

logger = logging.getLogger(__name__)

API     = "https://api.telegram.org"
TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
# Opcional: um segundo chat só para os IMÓVEIS (quem procura a casa não é quem
# procura a placa de vídeo). Com ele configurado, alertas, quedas e resumos de
# imóvel vão só para lá, e cada chat só enxerga e comanda as suas modalidades;
# os avisos de operação (OLX bloqueada, busca falhando) seguem para o principal.
CHAT_IMOVEIS = os.getenv("TELEGRAM_CHAT_ID_IMOVEIS", "")
# Uma sessão p/ os alertas, as respostas e o long-poll, com a conexão TLS
# reaproveitada: uma nova a cada poll (~1.600/dia) custava ~6 ms de CPU (contexto
# TLS + certificados); reaproveitada, <1 ms. Dentro dela o curl_cffi dá uma conexão
# a cada thread: o alerta do monitor não espera o long-poll dos comandos acabar.
http = Session()

_REC_EMOJI = {"COMPRAR": "🟢", "VER": "🟡", "IGNORAR": "🔴"}
_AVP_EMOJI = {
    "bom":      "💚 Bom preço",
    "justo":    "🟡 Preço justo",
    "caro":     "🔴 Caro",
    "suspeito": "⚠️ Preço suspeito",
    "sem_base": "📊 Sem referência",
    "acima_teto": "⬆️ Acima do seu teto",
    "negociavel": "⬆️ Acima do seu teto",        # análise gravada antes da regra dos 10%
}


# ── ENVIO ─────────────────────────────────────────────────

def esc(texto) -> str:
    return html.escape(str(texto if texto is not None else ""), quote=True)


def sem_token(texto) -> str:
    """Exceção de HTTP pode trazer a URL, e a URL tem o token — nunca no log. Vale p/
    qualquer bot (o das vagas tem token próprio): tira tudo que tem cara de token."""
    texto = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<TOKEN>", str(texto))
    return texto.replace(TOKEN, "<TOKEN>") if TOKEN else texto


def _brl(v) -> str:
    return "R$ " + f"{v or 0:,.0f}".replace(",", ".")


# A última falha do _post foi de rede/servidor (vale tentar de novo) ou recusa
# definitiva (4xx: mensagem inválida — reenviar não adianta)? Um valor por thread:
# o monitor (alertas) e o laço dos comandos (respostas) enviam ao mesmo tempo, e
# a resposta a um comando apagaria a falha que o monitor ainda ia ler (o alerta
# não voltava p/ a fila).
_envio = threading.local()


def falha_de_rede() -> bool:
    return getattr(_envio, "falha_de_rede", False)


def _separado() -> bool:
    return bool(CHAT_IMOVEIS) and str(CHAT_IMOVEIS) != str(CHAT_ID)


def chat_de(tipo) -> str | None:
    """Chat que recebe os avisos da modalidade (None = o principal)."""
    return str(CHAT_IMOVEIS) if tipo == "imovel" and _separado() else None


def tipos_do(chat) -> tuple | None:
    """Modalidades que o chat enxerga e comanda; None = não é um chat do bot."""
    if not CHAT_ID or str(chat) not in (str(CHAT_ID), str(CHAT_IMOVEIS)):
        return None
    if not _separado():
        return ("produto", "carro", "imovel")
    return ("imovel",) if str(chat) == str(CHAT_IMOVEIS) else ("produto", "carro")


@contextmanager
def _para(chat):
    """Os envios feitos dentro do bloco, nesta thread, vão para `chat` (None = o principal)."""
    anterior, _envio.chat = getattr(_envio, "chat", None), chat
    try:
        yield
    finally:
        _envio.chat = anterior


@contextmanager
def por_bot(token: str, chat: str):
    """Os envios feitos dentro do bloco, nesta thread, saem por OUTRO bot (token e chat
    dele). Com token ou chat vazio nada muda: sai pelo bot principal."""
    if not (token and chat):
        yield
        return
    antes = getattr(_envio, "chat", None), getattr(_envio, "token", None)
    _envio.chat, _envio.token = chat, token
    try:
        yield
    finally:
        _envio.chat, _envio.token = antes


def _post(metodo: str, dados: dict, timeout: int, arquivo: tuple | None = None) -> bool:
    """`dados` pode trazer chat_id próprio (resposta a quem ainda não está no .env).
    `arquivo` = (campo, nome, bytes): vai em multipart, com os dados como campos."""
    _envio.falha_de_rede = False
    token = getattr(_envio, "token", None) or TOKEN
    if not token or not (CHAT_ID or dados.get("chat_id") or getattr(_envio, "chat", None)):
        logger.warning("Telegram não configurado.")
        return False
    corpo = {"chat_id": getattr(_envio, "chat", None) or CHAT_ID, "parse_mode": "HTML", **dados}
    try:
        if arquivo:
            mp = CurlMime()
            try:
                mp.addpart(name=arquivo[0], filename=arquivo[1], data=arquivo[2])
                for k, v in corpo.items():
                    mp.addpart(name=k, data=str(v).encode())
                r = http.post(f"{API}/bot{token}/{metodo}", multipart=mp, timeout=timeout)
            finally:
                mp.close()
        else:
            r = http.post(f"{API}/bot{token}/{metodo}", json=corpo, timeout=timeout)
        if not r.ok:
            _envio.falha_de_rede = r.status_code == 429 or r.status_code >= 500
            logger.error(f"Telegram {metodo} recusou ({r.status_code}): {r.text[:200]}")
        return r.ok
    except Exception as e:
        _envio.falha_de_rede = True
        logger.error(f"Telegram {metodo}: {sem_token(e)}")
        return False


def teclado(anuncio_id, marcado=None) -> dict | None:
    """Botões 👍/👎 que alimentam o classificador (callback 'fb:<id>:<0|1>')."""
    if not anuncio_id:
        return None
    return {"inline_keyboard": [[
        {"text": ("✅ " if marcado is True else "") + "👍 bom achado", "callback_data": f"fb:{anuncio_id}:1"},
        {"text": ("✅ " if marcado is False else "") + "👎 não quero", "callback_data": f"fb:{anuncio_id}:0"},
    ]]}


def _partes(texto: str, limite: int = 4096) -> list[str]:
    """Divide em linhas inteiras, na ordem (cortar no meio de uma tag HTML faz o
    Telegram recusar a mensagem toda). Linha sozinha maior que o limite perde as
    tags e é cortada fora de entidade (&amp;). Nunca devolve parte vazia."""
    partes, atual = [], ""
    for linha in texto.split("\n"):
        if atual and len(atual) + len(linha) + 1 > limite:
            partes.append(atual)
            atual = ""
        if len(linha) > limite:
            linha = re.sub(r"<[^>]+>", "", linha)
            while len(linha) > limite:
                corte = limite
                if (amp := linha.rfind("&", limite - 10, limite)) >= 0 and ";" not in linha[amp:limite]:
                    corte = amp
                partes.append(linha[:corte])
                linha = linha[corte:]
        atual = f"{atual}\n{linha}" if atual else linha
    return partes + [atual] if atual or not partes else partes


def _enviar(texto: str, botoes: dict | None = None, mudo: bool = False) -> bool:
    """`mudo` = chega sem som. Texto vazio não é enviado (o Telegram recusaria): comando
    que já respondeu por conta própria devolve ''."""
    if not texto:
        return True
    partes = _partes(texto)
    ok = True
    for i, parte in enumerate(partes):        # botões só na última parte
        extra = {"reply_markup": botoes} if botoes and i == len(partes) - 1 else {}
        if mudo:
            extra["disable_notification"] = True
        ok = _post("sendMessage", {"text": parte, "disable_web_page_preview": True, **extra}, 10) and ok
    return ok


def _enviar_foto(foto_url: str, legenda: str, botoes: dict | None = None) -> bool:
    """sendPhoto; legenda > 1024 não cabe (cortar quebraria o HTML) -> False
    e o chamador manda texto."""
    if not foto_url or len(legenda) > 1024:
        return False
    extra = {"reply_markup": botoes} if botoes else {}
    return _post("sendPhoto", {"photo": foto_url, "caption": legenda, **extra}, 15)


def _enviar_com_foto(texto: str, foto_url: str, anuncio_id=None) -> bool:
    botoes = teclado(anuncio_id)
    _envio.falha_de_rede = False   # sem foto o _post nem roda: o valor seria o do envio anterior
    if _enviar_foto(foto_url, texto, botoes):
        return True
    if falha_de_rede():
        # rede/Telegram fora (ou tempo esgotado com a foto talvez já entregue): tentar o
        # texto em seguida gastava outro timeout e podia entregar o alerta em dobro,
        # além da cópia do reenvio. O chamador reenvia na próxima volta
        return False
    return _enviar(texto, botoes)


def enviar_com_foto_baixada(texto: str, foto: bytes | None) -> bool:
    """Como _enviar_com_foto, com a imagem em upload: o alicdn (Xianyu) só serve WebP,
    e o Telegram não aceita WebP por URL (aceita enviado como arquivo)."""
    _envio.falha_de_rede = False
    if foto and len(texto) <= 1024:
        if _post("sendPhoto", {"caption": texto}, 20, arquivo=("photo", "foto.webp", foto)):
            return True
        if falha_de_rede():
            return False
    return _enviar(texto)


def enviar_resultado(anuncio: dict, avaliacao: dict) -> bool:
    """True só se o Telegram aceitou — o chamador marca 'notificado' com isso."""
    rec  = avaliacao.get("recomendacao", "VER")
    pct  = avaliacao.get("preco_vs_mercado_pct")
    imovel = anuncio.get("tipo") == "imovel"
    ref  = {"teto": "seu teto", "bairro": "mediana do bairro",
            "cidade": "mediana da cidade"}.get(avaliacao.get("referencia"), "mercado")
    pct_txt = f" ({pct:+d}% vs {ref})" if pct is not None else ""
    # até 10% acima do teto avisa como o que cabe, mas tem de estar escrito
    acima = avaliacao.get("acima_do_teto") or 0
    if acima:
        pct_txt = ("" if ref == "seu teto" else pct_txt) + f" · ⬆️ {acima}% acima do seu teto"
    cabecalho = {"negociar": "🟡 <b>VALE NEGOCIAR</b> — o preço compensa as ressalvas",
                 "suspeita": "⚠️ <b>PECHINCHA SUSPEITA</b> — barato demais, com sinal de golpe: confira antes",
                 "novo": "🏠 <b>NOVO NO SEU FILTRO</b>",
                 "no_teto": "🔵 <b>CABE NO SEU TETO</b> — preço normal de mercado",
                 }.get(avaliacao.get("alerta"), "🟢 <b>BOA OPÇÃO</b>" if imovel else f"{_REC_EMOJI.get(rec, '⚪')} <b>{rec}</b>")
    if avaliacao.get("alerta") == "no_teto" and avaliacao.get("avaliacao_preco") == "caro":
        cabecalho = "🔵 <b>CABE NO SEU TETO</b> — mas acima do preço de mercado"
    if imovel and avaliacao.get("alerta") == "suspeita":
        cabecalho = "⚠️ <b>BARATO DEMAIS</b> — padrão de golpe de aluguel: nunca pague antes de visitar"
    if imovel:                                   # a modalidade na 1ª linha: não se confunde com as peças
        cabecalho = "🏠 ALUGUEL · " + cabecalho
    linhas = [
        f"{cabecalho} — Score {avaliacao.get('score', 0)}/10",
        f"🔎 <b>{esc(anuncio.get('nome') or anuncio.get('termo'))}</b>",
        "",
        f"📝 {esc(anuncio.get('titulo'))}",
        f"💰 {esc(avaliacao.get('custo')) if avaliacao.get('custo') else _brl(anuncio.get('preco'))}{pct_txt}",
        f"📍 {esc(anuncio.get('local') or 'N/A')}" + (
            "" if imovel else f" · 📦 {esc((anuncio.get('envio') or 'N/A').replace('_', ' '))}"),
        f"💲 {_AVP_EMOJI.get(avaliacao.get('avaliacao_preco'), '')}" + (
            " — nota menor por ser mais caro" if acima else ""),
    ]
    for titulo, itens, n in (("✅ <b>A favor:</b>", avaliacao.get("pros"), 4),
                             ("❌ <b>Ressalvas:</b>", avaliacao.get("contras"), 4),
                             ("⚠️ <b>Observações:</b>", avaliacao.get("observacoes"), 3)):
        if itens:
            linhas += ["", titulo] + [f"  • {esc(i)}" for i in itens[:n]]
    linhas += ["", f"🔗 <a href=\"{esc(anuncio.get('url'))}\">Ver anúncio</a>"]
    with _para(chat_de(anuncio.get("tipo"))):
        return _enviar_com_foto("\n".join(linhas), anuncio.get("imagem"), anuncio.get("anuncio_id"))


def enviar_queda(busca: dict, anuncio: dict, preco_antigo: float, anuncio_id=None) -> bool:
    """Alerta de queda de preço num anúncio já monitorado."""
    novo = anuncio.get("preco") or 0
    pct = 100 * (1 - novo / preco_antigo) if preco_antigo else 0
    # imóvel: o teto vale p/ o total (com condomínio e IPTU), não p/ o aluguel
    teto = 0 if busca.get("tipo") == "imovel" else busca.get("preco_max") or 0
    titulo = (f"💸 <b>ENTROU NO SEU TETO</b> (caiu {pct:.0f}%)" if teto and preco_antigo > teto >= novo
              else f"💸 <b>PREÇO CAIU {pct:.0f}%</b>")
    texto = (f"{titulo} — {esc(busca.get('nome'))}\n\n"
             f"📝 {esc(anuncio.get('titulo'))}\n"
             f"💰 <s>{_brl(preco_antigo)}</s> → <b>{_brl(novo)}</b>\n"
             f"📍 {esc(anuncio.get('local') or 'N/A')}\n\n"
             f"🔗 <a href=\"{esc(anuncio.get('url'))}\">Ver anúncio</a>")
    with _para(chat_de(busca.get("tipo"))):
        return _enviar_com_foto(texto, anuncio.get("imagem"), anuncio_id)


def enviar_resumo(busca_id: int, r: dict) -> bool:
    texto = (f"📊 {'🏠 ' if r.get('imovel') else ''}<b>{esc(r['nome'])}</b> — {r['n']} anúncios avaliados\n"
             f"🟢 COMPRAR: {r['comprar']} · 🟡 VER: {r['ver']} · "
             f"🔴 ignorados: {r['n'] - r['comprar'] - r['ver']}\n")
    if r.get("sem_alerta"):
        texto += f"🔕 Mais {r['sem_alerta']} oportunidade(s) sem alerta (limite por rodada)\n"
    if r.get("cats"):
        cats = sorted(r["cats"].items(), key=lambda x: -x[1])
        texto += (f"🗂 Vieram de {len(cats)} categorias: "
                  + ", ".join(f"{esc(c)} ({n})" for c, n in cats[:4])
                  + f"\nPara ficar só com as que interessam: /categorias {busca_id}\n")
    with _para(chat_de("imovel" if r.get("imovel") else None)):
        return _enviar(texto + f"Detalhes: /top {busca_id}")


_ultimo_alerta: dict[str, float] = {}       # só a thread do monitor chama alertar()


def alertar(chave: str, texto: str, horas: float = 12) -> bool:
    """Alerta operacional com debounce por chave (bloqueio da OLX etc.).
    Relógio monotônico: o do PC voltando no tempo não silencia o aviso."""
    agora = time.monotonic()
    if chave in _ultimo_alerta and agora - _ultimo_alerta[chave] < horas * 3600:
        return False
    ok = _enviar(texto)
    # falhou (Telegram/rede fora): tenta de novo em 30 min, não só daqui a `horas`
    _ultimo_alerta[chave] = agora if ok else agora - horas * 3600 + 1800
    return ok


# ── COMANDOS ──────────────────────────────────────────────

_OPCOES_COMUNS = (
    "<code>min=500 max=2000</code> — faixa de preço\n"
    "<code>estado=go</code> — UF ou 'brasil'\n"
    "<code>envio=com_envio|sem_envio</code>\n"
    "<code>vendedor=particular|loja</code>\n"
    "<code>garantia=olx|entrega</code> — só com Garantia da OLX (+ entrega)\n"
    "<code>condicao=funcionando|defeito|qualquer</code> — 'defeito' = procuro peça\n"
    "   quebrada/para peças (defeito conta a favor). Termo com 'defeito' já ativa.\n"
    "<code>intervalo=30</code> — minutos entre scans\n"
    "<code>obs=</code> regras em texto livre, viram palavras-chave:\n"
    "   'sem X' / 'nada de X' exclui · 'só com X' exige · 'prefiro X' pontua\n"
    "   (tudo depois de obs= vira regra; deixe por último)\n"
)

_AJUDA_ADD = (
    "➕ <b>/add &lt;termo&gt; [opções]</b> — busca geral na OLX\n\n" + _OPCOES_COMUNS +
    "\nVários nomes do mesmo produto: <code>/add rtx 3060 ti | rtx 3060ti</code>\n"
    "<code>abaixo=22</code> — teto automático: 22% abaixo da mediana, refeito todo dia "
    "(<code>limite=7000</code> = até onde ele pode subir)\n"
    "<code>avisar=teto</code> — avisa tudo que cabe no teto, mesmo a preço normal\n"
    "\nEx.: <code>/add rtx 4090 max=8000 vendedor=particular "
    "obs= só com nota fiscal, nada de mineração</code>"
)

_AJUDA_ADDCARRO = (
    "🚗 <b>/addcarro [modelo] [opções]</b> — busca na categoria de CARROS\n"
    "Sem modelo = TODOS os carros que baterem nos filtros.\n\n"
    "<b>Específicos de carro:</b>\n"
    "<code>ano=2010-2015</code> — faixa de ano\n"
    "<code>km=120000</code> — quilometragem máxima\n"
    "<code>motor=1.8</code> — litragem\n\n" + _OPCOES_COMUNS +
    "\nEx.: <code>/addcarro min=15000 max=35000 ano=2009-2014 motor=1.8 "
    "estado=go obs= sem leilão nem batido, prefiro manual</code>\n"
    "Ex.: <code>/addcarro linea ano=2011-2016 estado=go</code>"
)

_AJUDA_ADDALUGUEL = (
    "🏠 <b>/addaluguel estado=uf cidade=nome [opções]</b> — imóveis para alugar\n"
    "O teto (<code>max=</code>) vale para o TOTAL do mês: aluguel + condomínio + IPTU. "
    "Com teto, todo anúncio novo que cabe nos filtros é avisado (até 10% acima do teto "
    "também, com nota menor e o aviso); o preço é comparado "
    "com a mediana do mesmo bairro e nº de quartos.\n\n"
    "<code>estado=sp</code> — obrigatório\n"
    "<code>cidade=campinas</code> — espaço vira _ (sao_jose_dos_campos)\n"
    "<code>bairro=centro,cambui</code> — um ou vários, por vírgula\n"
    "<code>imovel=apartamento|casa|quarto|qualquer</code>\n"
    "<code>quartos=2</code> · <code>vagas=1</code> · <code>area=50</code> — mínimos "
    "(<code>quartos=1-1</code> = só 1 quarto)\n"
    "<code>perto=-23.55,-46.63 raio=8</code> — só bairros a até 8 km do ponto "
    "(latitude,longitude; a distância é a do centro do bairro)\n"
    "<code>max=2500</code> — teto do total do mês · <code>min=800</code> — aluguel mínimo\n"
    "<code>vendedor=particular|loja</code> — particular = direto com o dono\n"
    "<code>negocio=venda</code> — imóveis à venda em vez de aluguel\n"
    "<code>intervalo=30</code> — minutos entre scans\n"
    "<code>obs=</code> regras livres: 'só mobiliado', 'sem fiador', 'prefiro varanda'\n"
    "Palavras soltas viram busca por texto (ex.: <code>kitnet</code>).\n\n"
    "Ex.: <code>/addaluguel estado=sp cidade=campinas bairro=centro,cambui "
    "imovel=apartamento quartos=2 vagas=1 max=3000 obs= aceita pet, sem fiador</code>"
)

_HELP = (
    "🤖 <b>Monitor OLX — comandos</b>\n\n"
    "/add &lt;termo&gt; [opções] — nova busca (envie /add vazio p/ ver opções)\n"
    "/addcarro [modelo] [opções] — busca de carros (ano/km/motor)\n"
    "/addaluguel estado=uf cidade=nome [opções] — imóveis para alugar\n"
    "/buscas — lista as buscas\n"
    "/top [id] — melhores achados ativos\n"
    "/metricas &lt;id&gt; — preço, oferta e duração dos anúncios da busca ao longo dos dias\n"
    "/status — fila e buscas\n"
    "/categorias &lt;id&gt; — categorias da OLX achadas; filtre com /categorias &lt;id&gt; 1,3\n"
    "/scan &lt;id&gt; · /pausar &lt;id&gt; · /retomar &lt;id&gt; · /del &lt;id&gt;\n"
    "/xy — buscas no Xianyu (só preço, em ¥): /xy add &lt;termo&gt; max=…\n"
    "/vagas — vagas remotas no seu perfil: /vagas top · /vagas pref · /vagas ajuda\n\n"
    "Chegam sozinhos: 🟢 COMPRAR, 🟡 VALE NEGOCIAR (o preço compensa uma ressalva) e "
    "💸 queda de preço. Os botões 👍/👎 dos alertas ensinam o bot."
)

_HELP_IMOVEIS = (
    "🏠 <b>Imóveis para alugar — comandos</b>\n\n"
    "/buscas — as buscas de imóvel\n"
    "/top [id] — melhores achados ativos\n"
    "/addaluguel estado=uf cidade=nome [opções] — nova busca (envie vazio p/ ver as opções)\n"
    "/metricas &lt;id&gt; — preço, oferta e duração dos anúncios ao longo dos dias\n"
    "/scan &lt;id&gt; · /pausar &lt;id&gt; · /retomar &lt;id&gt; · /del &lt;id&gt;\n"
    "/vagas — freelas e vagas no seu perfil: /vagas top · /vagas pref · /vagas ajuda\n\n"
    "Chegam sozinhos: 🏠 imóvel novo no filtro, 🟢 boa opção e 💸 queda de preço. "
    "Os botões 👍/👎 dos alertas ensinam o bot."
)

_MODALIDADES = (("produto", "🛒 Produtos"), ("carro", "🚗 Carros"), ("imovel", "🏠 Imóveis"))
_ENVIO = {"gratis": "frete_gratis", "frete": "frete_gratis", "frete_gratis": "frete_gratis",
          "com_envio": "com_envio", "sem_envio": "sem_envio", "qualquer": "qualquer"}
_GARANTIA = {"olx": "pay", "sim": "pay", "entrega": "pay_entrega", "nao": "", "não": ""}
_PRECO_TXT = {"bom": "preço bom", "justo": "preço justo", "caro": "caro", "suspeito": "preço suspeito",
              "sem_base": "sem referência", "acima_teto": "acima do teto", "negociavel": "acima do teto"}


def _inteiro(v: str) -> int:
    """'1.900', '1900', '1.900,00' -> 1900 (ponto de milhar é o jeito brasileiro).
    'inf'/'1e400' viravam OverflowError -> "erro interno"; agora é valor inválido."""
    try:
        return int(float(v.replace(".", "").replace(",", ".")))
    except OverflowError:
        raise ValueError(v) from None


def _id(v: str) -> int:
    """Id de busca: número além do INTEGER do SQLite dava "erro interno"."""
    n = int(v)
    if not 0 < n < 2 ** 63:
        raise ValueError(v)
    return n


def _parse_add(args: list[str], tipo: str = "produto"):
    """Separa termo de opções chave=valor. Retorna (dados, erro).
    `obs=` é GULOSO: tudo depois dele vira instrução livre."""
    texto = " ".join(args)
    obs = ""
    if (m := re.search(r"(?i)\bobs=", texto)):          # OBS= / Obs= também
        obs = texto[m.end():].strip()
        texto = texto[:m.start()]

    dados, termo, extras = {"tipo": tipo, "instrucoes": obs}, [], {}
    for tok in texto.split():
        if "=" not in tok:
            termo.append(tok)
            continue
        k, v = tok.split("=", 1)
        k, v = k.lower(), v.lower().strip()
        try:
            if k in ("min", "preco_min"):
                dados["preco_min"] = _inteiro(v)
            elif k in ("max", "preco_max"):
                dados["preco_max"] = _inteiro(v)
            elif k == "estado":
                dados["estado"] = v
            elif k == "envio":
                dados["filtro_envio"] = _ENVIO[v]
            elif k == "vendedor":
                dados["filtro_vendedor"] = v
            elif k == "garantia":
                dados["garantia"] = _GARANTIA[v]
            elif k in ("abaixo", "limite", "avisar") and tipo == "produto":
                extras[{"abaixo": "abaixo_do_mercado", "limite": "teto_limite", "avisar": "avisar_no_teto"}[k]] = \
                    int(v in ("1", "teto", "sim")) if k == "avisar" else _inteiro(v.rstrip("%"))
            elif k in ("condicao", "condição"):
                dados["condicao"] = v
            elif k in ("tipo", "categoria"):
                if v == "imovel" and tipo != "imovel":
                    # criava busca de imóvel sem cidade, bairro, quartos nem raio
                    return None, "Imóvel tem comando próprio: /addaluguel (envie vazio p/ ver as opções)"
                dados["tipo"] = v
            elif k == "intervalo":
                dados["intervalo_min"] = max(5, min(1440, int(v)))
            elif k == "ano" and tipo == "carro":
                m = re.fullmatch(r"(\d{4})\s*-\s*(\d{4})", v) or re.fullmatch(r"(\d{4})", v)
                if not m:
                    raise KeyError
                extras["ano_min"] = int(m.group(1))
                extras["ano_max"] = int(m.group(m.lastindex))
            elif k == "km" and tipo == "carro":
                extras["km_max"] = _inteiro(v)
            elif k == "motor" and tipo == "carro":
                extras["motor"] = v
            elif k in ("cidade", "negocio", "imovel") and tipo == "imovel":
                extras[k] = v
            elif k in ("bairro", "bairros") and tipo == "imovel":
                extras["bairros"] = v.split(",")
            elif k == "quartos" and tipo == "imovel" and (m := re.fullmatch(r"(\d)-(\d)", v)):
                extras["quartos_min"], extras["quartos_max"] = int(m.group(1)), int(m.group(2))
            elif k in ("quartos", "vagas", "area") and tipo == "imovel":
                extras[f"{k}_min"] = _inteiro(v)
            elif k == "perto" and tipo == "imovel":
                extras["centro"] = v
            elif k == "raio" and tipo == "imovel":
                extras["raio_km"] = _inteiro(v)
            else:
                return None, f"Opção desconhecida: <code>{esc(k)}=</code> — veja /help"
        except (ValueError, KeyError):
            return None, f"Valor inválido em <code>{esc(tok)}</code> — veja /help"
    dados["termo"] = " ".join(termo).strip()
    dados["filtros_extra"] = extras
    return dados, None


def _criar(dados: dict) -> tuple[int | None, str]:
    """Valida com as MESMAS regras da API web (antes o Telegram gravava direto)."""
    try:
        busca = validacao.busca_nova(dados)
    except ValueError as e:
        return None, f"❌ {esc(e)}"
    return db.criar_busca(busca), ""


def status_classificador() -> str:
    rot = db.feedbacks()
    bons = sum(r["gostou"] for r in rot)
    m = avaliador.Classificador(rot)
    estado = "ativo" if m.pronto else f"aprendendo (age a partir de {avaliador.MIN_ROTULOS}, ≥{avaliador.MIN_POR_CLASSE} de cada)"
    return f"🧠 classificador: {len(rot)} avaliações (👍{bons} 👎{len(rot) - bons}) — {estado}"


def tratar_callback(dados: str, tipos: tuple | None = None) -> tuple[str, dict | None]:
    """Clique em 👍/👎 de um alerta -> (texto do aviso, teclado atualizado). `tipos`: as
    modalidades do chat que clicou (nos cartões de vagas, cada chat mexe só nas suas)."""
    if (dados or "").startswith("vg:"):       # botões dos cartões de vagas
        import vagas           # aqui: o vagas importa este módulo
        perfil = vagas.perfil_do_chat(tipos) if tipos else None
        return vagas.callback(dados, perfil) if perfil is not None or not tipos else ("Botão desconhecido", None)
    m = re.fullmatch(r"fb:(\d{1,12}):([01])", dados or "")
    if not m:
        return "Botão desconhecido", None
    aid, gostou = int(m.group(1)), m.group(2) == "1"
    if not db.registrar_feedback(aid, gostou):
        return "Esse anúncio não está mais no banco", None
    return (("👍 Anotado: vou priorizar parecidos" if gostou else "👎 Anotado: vou evitar parecidos"),
            teclado(aid, gostou))


def _variacao(serie: list[dict], campo: str, dias: int) -> str:
    """' (7 dias: +3%)' comparando o último valor com o de `dias` atrás ('' sem os dois)."""
    from datetime import date, timedelta
    com = [m for m in serie if m.get(campo)]
    if len(com) < 2:
        return ""
    limite = (date.fromisoformat(com[-1]["dia"]) - timedelta(days=dias)).isoformat()
    antes = [m for m in com if m["dia"] <= limite]
    if not antes:
        return ""
    pct = round(100 * (com[-1][campo] - antes[-1][campo]) / antes[-1][campo])
    return f" ({dias} dias: {pct:+d}%)"


def texto_metricas(busca: dict, serie: list[dict], enc: dict) -> str:
    """Resumo das métricas guardadas: cada modalidade mostra as suas."""
    brl = avaliador._brl
    if not serie:
        return "Ainda sem métricas desta busca: a 1ª foto sai na faxina diária."
    m = serie[-1]
    v = lambda campo: "".join(_variacao(serie, campo, d) for d in (7, 30))
    linhas = [f"📈 <b>{esc(busca['nome'])}</b> — {m['dia']}",
              f"Ativos: {m['ativos']} (novos {m['novos']}, saíram {m['sumidos']}) · 🟢 {m['boas']} · "
              f"🔔 {m['alertas']} alerta(s)"]
    if busca["tipo"] == "imovel":
        if m.get("custo_mediano"):
            faixa = f" (metade entre {brl(m['custo_q1'])} e {brl(m['custo_q3'])})" if m.get("custo_q1") else ""
            linhas.append(f"Custo mensal mediano: <b>{brl(m['custo_mediano'])}</b>{faixa}{v('custo_mediano')}")
        if m.get("m2_mediano"):
            linhas.append(f"R$/m²: {brl(m['m2_mediano'])}{v('m2_mediano')} · área mediana {m['area_mediana']:.0f} m²")
        if m.get("distancia_mediana") is not None:
            linhas.append(f"Distância mediana: {m['distancia_mediana']:.1f} km".replace(".", ",")
                          + (f" · {m['sem_distancia']} sem medida" if m.get("sem_distancia") else ""))
        if m.get("dentro_do_teto") is not None:
            linhas.append(f"Dentro do teto: {m['dentro_do_teto']}")
        bairros = m.get("bairros") if isinstance(m.get("bairros"), dict) else {}
        if bairros:
            linhas.append("Bairros: " + " · ".join(f"{esc(b)} {x['n']} ({brl(x['custo'])})"
                                                   for b, x in list(bairros.items())[:5]))
    else:
        if m.get("mediana_mercado"):
            linhas.append(f"Mercado (sem o teto): <b>{brl(m['mediana_mercado'])}</b>{v('mediana_mercado')}")
        if m.get("preco_min"):
            linhas.append(f"Mais barato: {brl(m['preco_min'])}"
                          + (f" · {m['abaixo_do_teto']} dentro do teto" if m.get("abaixo_do_teto") is not None else "")
                          + (f" · maior pechincha {m['melhor_pct']:+d}%" if m.get("melhor_pct") is not None else ""))
        linhas.append(f"Com envio: {m['com_envio']} · particulares: {m['particulares']}")
    if m.get("dias_no_ar") is not None:
        linhas.append(f"No ar há {m['dias_no_ar']:.0f} dia(s) (mediana dos ativos)")
    if enc.get("n"):
        boas = f" (os 🟢: {enc['dias_medio_boas']:.0f})" if enc.get("dias_medio_boas") is not None else ""
        queda = (f"; {enc['baixaram']} baixaram o preço antes (−{enc['queda_media_pct']:.0f}% em média)"
                 if enc.get("baixaram") else "")
        linhas.append(f"Saíram do ar em 30 dias: {enc['n']}, após {enc['dias_medio']:.0f} dia(s) em média{boas}{queda}")
    return "\n".join(linhas)


def tratar_comando(texto: str, tipos: tuple = ("produto", "carro", "imovel")) -> str:
    """Interpreta um comando e retorna a resposta (testável offline). `tipos`: as
    modalidades do chat que mandou; busca de outra modalidade não existe para ele."""
    partes = texto.strip().split()
    cmd = partes[0].lstrip("/").split("@")[0].lower() if partes else ""

    def listar():
        return [b for b in db.listar_buscas() if b["tipo"] in tipos]

    def obter(bid):
        busca = db.obter_busca(bid)
        return busca if busca and busca["tipo"] in tipos else None

    if cmd in ("start", "help", "ajuda"):
        return _HELP_IMOVEIS if tipos == ("imovel",) else _HELP

    if cmd == "status":
        buscas = listar()
        por = {s: sum(1 for b in buscas if b["status"] == s) for s in ("ativa", "pausada", "erro")}
        return (f"📊 fila de avaliação: <b>{db.tamanho_fila()}</b>\n"
                f"buscas: {por['ativa']} ativas · {por['pausada']} pausadas · {por['erro']} com erro\n"
                + status_classificador())

    if cmd in ("buscas", "list", "lista", "listar"):
        buscas = listar()
        if not buscas:
            return ("Nenhuma busca criada. Use /addaluguel." if tipos == ("imovel",)
                    else "Nenhuma busca criada. Use /add &lt;termo&gt;.")
        # por modalidade: produto, carro e imóvel não se misturam
        linhas = []
        for tipo, titulo in _MODALIDADES:
            do_tipo = [b for b in buscas if b["tipo"] == tipo]
            if do_tipo:
                linhas += ([""] if linhas else []) + [f"<b>{titulo}</b>"] + [
                    f"#{b['id']} <b>{esc(b['nome'])}</b> "
                    f"{b['status'] if b['status'] != 'ativa' else b['fase']} · "
                    f"🟢{b['total_comprar']} 🟡{b['total_ver']} ({b['total_anuncios']} anúncios)"
                    + (f" · {'custo mediano' if tipo == 'imovel' else 'mercado'} ~{avaliador._brl(m['mediana'])}"
                       if isinstance(m := b.get("mercado"), dict) and m.get("mediana") else "")
                    for b in do_tipo]
        return "\n".join(linhas)

    if cmd in ("add", "addcarro", "addaluguel", "addimovel"):
        tipo = {"add": "produto", "addcarro": "carro"}.get(cmd, "imovel")
        if tipo not in tipos:
            return ("Este chat cuida só dos imóveis: use /addaluguel." if tipos == ("imovel",)
                    else "Os imóveis ficam no outro chat; aqui use /add ou /addcarro.")
        if len(partes) == 1:                       # sem argumentos: mostra as opções
            return {"carro": _AJUDA_ADDCARRO, "imovel": _AJUDA_ADDALUGUEL}.get(tipo, _AJUDA_ADD)
        dados, erro = _parse_add(list(partes[1:]), tipo=tipo)
        if erro:
            return erro
        extras = dados["filtros_extra"]
        if dados["tipo"] == "imovel":
            onde = ", ".join(b for b in extras.get("bairros") or [] if b.strip("_ ")) or extras.get("cidade") or dados.get("estado", "")
            dados["nome"] = " ".join(x for x in (
                extras.get("negocio") or "aluguel", extras.get("imovel") or "",
                f"{extras['quartos_min']}-{extras['quartos_max']}q" if extras.get("quartos_max")
                else f"{extras['quartos_min']}q+" if extras.get("quartos_min") else "",
                dados["termo"], onde.replace("_", " ")) if x)[:100]
        elif not dados["termo"] and dados["tipo"] != "carro":
            return _AJUDA_ADD
        elif not dados["termo"] and not (extras or dados.get("preco_min") or dados.get("preco_max")):
            return _AJUDA_ADDCARRO           # todos-os-carros exige ao menos 1 filtro
        elif not dados["termo"]:
            faixa = f"{dados.get('preco_min', 0) or 0}-{dados.get('preco_max', 0) or '∞'}"
            ano = f" {extras['ano_min']}-{extras['ano_max']}" if extras.get("ano_min") else ""
            dados["nome"] = f"carros {faixa}{ano}"
        else:
            dados["nome"] = avaliador.nomes(dados["termo"])[0]
        bid, erro = _criar(dados)
        if erro:
            return erro
        det = []
        if extras.get("ano_min"):
            det.append(f"📅 {extras['ano_min']}–{extras['ano_max']}")
        if extras.get("km_max"):
            det.append(f"🛣 até {extras['km_max']:,} km".replace(",", "."))
        if extras.get("motor"):
            det.append(f"⚙ motor {extras['motor']}")
        salvo = db.obter_busca(bid)
        ex = salvo.get("filtros_extra") or {}
        if ex.get("cidade"):
            det.append(f"🏙 {esc(ex['cidade'])}" + (f" ({esc(', '.join(ex['bairros']))})" if ex.get("bairros") else ""))
        if ex.get("raio_km"):
            det.append(f"📏 raio de {ex['raio_km']} km")
        if ex.get("quartos_max"):
            det.append(f"até {ex['quartos_max']} quarto(s)")
        for k, rot in (("quartos_min", "quarto(s)+"), ("vagas_min", "vaga(s)+"), ("area_min", "m²+")):
            if ex.get(k):
                det.append(f"{ex[k]} {rot}")
        if dados.get("instrucoes"):
            det.append(f"📝 “{esc(dados['instrucoes'][:40])}”")
        if dados.get("preco_min") or dados.get("preco_max"):
            det.append(f"💰 {dados.get('preco_min', 0) or 0}–{dados.get('preco_max', 0) or '∞'}")
        if dados.get("estado"):
            det.append(f"📍 {esc(dados['estado'].upper())}")
        for campo, emoji in (("filtro_envio", "📦"), ("filtro_vendedor", "👤"), ("garantia", "🛡")):
            if dados.get(campo):
                det.append(f"{emoji} {esc(dados[campo])}")
        if dados["tipo"] != "imovel":
            det.append(f"🔧 {salvo['condicao']}")
        det.append(dados["tipo"])
        return (f"✅ Busca <b>#{bid}</b> criada: “{esc(dados['nome'])}”"
                f"\n{' · '.join(det)}\nScan começa em ~30 s.")

    if cmd == "top":
        bid = None
        if len(partes) > 1:
            try:
                bid = _id(partes[1])
            except ValueError:
                return "Uso: /top [id da busca]"
        if bid and not obter(bid):
            return f"Busca #{bid} não existe."
        tops = [t for t in db.top_analises(bid, 8 if bid else 5) if t["tipo"] in tipos]
        if not tops:
            return "Nenhum achado ativo (anúncios vistos nos últimos 2 dias)."
        linhas, tipo = [], None
        for t in tops:
            if t["tipo"] != tipo:              # um bloco por modalidade
                tipo = t["tipo"]
                linhas += ([""] if linhas else []) + [f"🏆 <b>{dict(_MODALIDADES)[tipo]}</b>"
                                                      + (f" — {esc(t['nome'])}" if bid else "")]
            if tipo == "imovel":               # custo total do mês (vem no resumo da avaliação) e bairro
                m = re.search(r" — (R\$ [\d.]+(?:/mês)?)", t.get("resumo") or "")
                valor = m.group(1) if m else avaliador._brl(t["preco"] or 0)
                onde = f" · {esc((t.get('local') or '').partition(', ')[2])}" if t.get("local") else ""
            else:
                valor, onde = avaliador._brl(t["preco"] or 0), ""
            linhas.append(f"{t['score']}/10 · <b>{valor}</b> "
                          f"({_PRECO_TXT.get(t['avaliacao_preco'], t['avaliacao_preco'])}){onde}\n"
                          f"   {esc((t['titulo'] or '?')[:60])}\n"
                          f"   🔗 <a href=\"{esc(t['url'])}\">abrir anúncio</a>")
        return "\n".join(linhas)

    if cmd in ("metricas", "métricas"):
        try:
            bid = _id(partes[1])
        except (IndexError, ValueError):
            return "Uso: /metricas &lt;id da busca&gt;"
        busca = obter(bid)
        if not busca:
            return f"Busca #{bid} não existe."
        return texto_metricas(busca, db.metricas_da_busca(bid, 40), db.resumo_encerrados(bid))

    if cmd == "categorias":
        try:
            bid = _id(partes[1])
        except (IndexError, ValueError):
            return "Uso: /categorias &lt;id&gt; [números|todas]"
        busca = obter(bid)
        if not busca:
            return f"Busca #{bid} não existe."
        cats = db.categorias_da_busca(bid)
        if not cats:
            return "Nenhum anúncio ativo ainda — rode um scan primeiro (/scan)."
        if len(partes) > 2:
            escolha = " ".join(partes[2:]).lower()
            if escolha in ("todas", "0"):
                sel = []
            else:
                nums = [n for n in re.split(r"[,\s]+", escolha) if n]
                if not all(n.isdigit() and 1 <= int(n) <= len(cats) for n in nums):
                    # (índice negativo do Python escolhia a categoria ERRADA em silêncio)
                    return f"Números inválidos (1 a {len(cats)}) — veja a lista com /categorias {bid}"
                sel = [cats[int(n) - 1][0] for n in nums]
            db.atualizar_busca(bid, {"categorias": sel})
            busca = db.obter_busca(bid)
        sel = busca.get("categorias") or []
        linhas = [f"🗂 <b>{esc(busca['nome'])}</b> — "
                  + ("filtrando: só as marcadas ✅" if sel else "aceitando TODAS")]
        linhas += [f"{i}. {'✅ ' if c in sel else ''}{esc(c)} ({n})" for i, (c, n) in enumerate(cats, 1)]
        linhas.append(f"\nFiltrar: <code>/categorias {bid} 1,2</code> · liberar: "
                      f"<code>/categorias {bid} todas</code>")
        return "\n".join(linhas)

    if cmd in ("pausar", "retomar", "del", "scan"):
        try:
            bid = _id(partes[1])
        except (IndexError, ValueError):
            return f"Uso: /{cmd} &lt;id&gt;  (veja os ids com /buscas)"
        busca = obter(bid)
        if not busca:
            return f"Busca #{bid} não existe."
        nome = esc(busca["nome"])
        if cmd == "pausar":
            db.pausar_busca(bid)
            return f"⏸ Busca #{bid} ({nome}) pausada."
        if cmd == "retomar":
            db.retomar_busca(bid)
            return f"▶ Busca #{bid} ({nome}) retomada."
        if cmd == "scan":
            if busca["status"] == "pausada":
                return f"Busca #{bid} está pausada — use /retomar {bid} primeiro."
            db.forcar_scan(bid)
            return f"🔄 Scan de #{bid} ({nome}) agendado — começa em ~30 s."
        if len(partes) < 3 or partes[2].lower() not in ("sim", "s", "confirmo"):
            return (f"Apagar #{bid} ({nome}) e TODO o histórico dela? Não dá p/ desfazer.\n"
                    f"Confirme com <code>/del {bid} sim</code>")
        db.deletar_busca(bid)
        return f"🗑 Busca #{bid} ({nome}) apagada."

    if cmd == "vagas":
        import vagas           # aqui: o vagas importa este módulo
        perfil = vagas.perfil_do_chat(tipos)
        if perfil is not None:                 # cada chat comanda o próprio perfil de vagas
            return vagas.comando(partes[1:], perfil)

    if cmd in ("xy", "xianyu") and "produto" in tipos:
        import xianyu          # aqui: o xianyu importa este módulo
        return xianyu.comando(partes[1:])

    return "Comando desconhecido — /help"


class _Recusa(Exception):
    """getUpdates com ok=false: antes o laço repetia sem pausa (~10 req/s p/
    sempre, sem log) com token revogado (401), outra instância no mesmo token
    (409) ou limite (429)."""
    def __init__(self, dados: dict):
        cod = dados.get("error_code")
        super().__init__(f"Telegram recusou o getUpdates ({cod}): {dados.get('description')}")
        self.espera = ((dados.get("parameters") or {}).get("retry_after") or 30 if cod == 429
                       else 300 if cod in (401, 404) else 30)


def laco_comandos():
    """Long-polling do getUpdates; responde só ao CHAT_ID configurado."""
    if not TOKEN:
        logger.warning("telegram: sem TELEGRAM_TOKEN — notificações e comandos desativados")
        return
    if not CHAT_ID:
        logger.warning("telegram: sem TELEGRAM_CHAT_ID — mande qualquer mensagem ao bot "
                       "que ele responde com o seu chat id")
    api = f"{API}/bot{TOKEN}"
    try:   # menu nativo: digitar "/" no chat mostra os comandos com descrição
        http.post(f"{api}/setMyCommands", json={"commands": [
            {"command": "add", "description": "nova busca — envie vazio p/ ver as opções"},
            {"command": "addcarro", "description": "busca de carros (ano= km= motor=); sem modelo = todos"},
            {"command": "addaluguel", "description": "imóveis p/ alugar: estado= cidade= bairro= quartos= max="},
            {"command": "buscas", "description": "listar buscas e contadores"},
            {"command": "top", "description": "melhores achados ativos"},
            {"command": "metricas", "description": "tendência de preço e oferta: /metricas <id>"},
            {"command": "status", "description": "fila e buscas"},
            {"command": "categorias", "description": "categorias da OLX na busca: /categorias <id> [1,2|todas]"},
            {"command": "scan", "description": "scan imediato: /scan <id>"},
            {"command": "pausar", "description": "pausar busca: /pausar <id>"},
            {"command": "retomar", "description": "retomar busca: /retomar <id>"},
            {"command": "del", "description": "apagar busca: /del <id> sim"},
            {"command": "xy", "description": "Xianyu: /xy lista · /xy add <termo> max=¥"},
            {"command": "vagas", "description": "vagas remotas: /vagas top · /vagas pref · /vagas ajuda"},
            {"command": "help", "description": "ajuda completa"},
        ]}, timeout=10)
    except Exception as e:
        logger.warning(f"telegram setMyCommands: {sem_token(e)}")
    if _separado():
        try:   # o chat dos imóveis vê só os comandos dele
            http.post(f"{api}/setMyCommands", json={
                "scope": {"type": "chat", "chat_id": int(CHAT_IMOVEIS)}, "commands": [
                    {"command": "buscas", "description": "as buscas de imóvel"},
                    {"command": "top", "description": "melhores achados ativos"},
                    {"command": "addaluguel", "description": "nova busca: estado= cidade= bairro= quartos= max="},
                    {"command": "metricas", "description": "preço e oferta ao longo dos dias: /metricas <id>"},
                    {"command": "scan", "description": "scan imediato: /scan <id>"},
                    {"command": "pausar", "description": "pausar busca: /pausar <id>"},
                    {"command": "retomar", "description": "retomar busca: /retomar <id>"},
                    {"command": "del", "description": "apagar busca: /del <id> sim"},
                    {"command": "vagas", "description": "freelas e vagas: /vagas top · /vagas pref · /vagas ajuda"},
                    {"command": "help", "description": "ajuda"},
                ]}, timeout=10)
        except Exception as e:
            logger.warning(f"telegram setMyCommands (imóveis): {sem_token(e)}")
        logger.info("telegram: imóveis separados num segundo chat")
    offset = 0
    logger.info("telegram: escutando comandos (long-polling)")
    while not espera.parar.is_set():
        try:
            r = http.get(f"{api}/getUpdates", params={"timeout": 50, "offset": offset}, timeout=60)
            dados = r.json()
            if not dados.get("ok", True):
                raise _Recusa(dados)
            for up in dados.get("result", []):
                offset = up["update_id"] + 1
                cq = up.get("callback_query")
                if cq:
                    chat = (cq.get("message") or {}).get("chat", {}).get("id")
                    if not tipos_do(chat):
                        continue
                    aviso, botoes = tratar_callback(cq.get("data", ""), tipos_do(chat))
                    logger.info(f"telegram: botão {cq.get('data')!r} -> {aviso}")
                    chamadas = [("answerCallbackQuery", {"callback_query_id": cq["id"], "text": aviso})]
                    if botoes:
                        chamadas.append(("editMessageReplyMarkup", {
                            "chat_id": chat, "message_id": cq["message"]["message_id"],
                            "reply_markup": botoes}))
                    for metodo, corpo in chamadas:
                        rr = http.post(f"{api}/{metodo}", json=corpo, timeout=10)
                        if not rr.ok:
                            logger.warning(f"telegram {metodo}: {rr.status_code} {rr.text[:150]}")
                    continue
                msg = up.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                if not CHAT_ID and chat:      # instalação nova: ensina o chat id
                    _post("sendMessage", {"chat_id": chat, "text":
                        f"Seu chat id é <code>{chat}</code>. Coloque <code>TELEGRAM_CHAT_ID={chat}</code> "
                        "no .env e reinicie o bot."}, 10)
                    continue
                tipos = tipos_do(chat)
                texto = msg.get("text", "")
                if not tipos:
                    # estranho: nenhum comando vale. Só o /start responde, com o id do
                    # próprio chat, p/ o dono poder liberá-lo no .env
                    if chat and texto.split("@")[0].strip() == "/start":
                        logger.info(f"telegram: chat não liberado {chat} mandou /start")
                        _post("sendMessage", {"chat_id": chat, "text":
                            f"Este bot é particular. Seu chat id é <code>{chat}</code>: passe "
                            "ao dono se ele for liberar você."}, 10)
                    continue
                if texto.startswith("/"):
                    logger.info(f"telegram: comando {texto!r}"
                                + (" (chat dos imóveis)" if tipos == ("imovel",) else ""))
                    try:
                        resposta = tratar_comando(texto, tipos)
                    except Exception as e:
                        logger.exception("telegram: falha no comando")
                        resposta = f"❌ erro interno: {esc(e)}"
                    with _para(chat if tipos == ("imovel",) else None):
                        _enviar(resposta)
        except (erros.Timeout, erros.ConnectionError):
            # long-poll expirado ou conexão resetada — rotina de rede, sem alarde
            pausa = 2
        except Exception as e:
            logger.warning(f"telegram polling: {sem_token(e)}")
            pausa = getattr(e, "espera", 5)
        else:
            continue
        # a exceção da biblioteca HTTP ficava num ciclo (frame <-> exceção) que prendia a
        # conexão e o contexto TLS com os certificados, ~0,7 MB por timeout, e o GC
        # automático quase não roda com o processo ocioso: a RAM crescia sem parar
        gc.collect()
        espera.dormir(pausa)
