"""
painel.py — API HTTP e arquivos do painel (http.server da biblioteca padrão)
"""
import base64
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
from email.message import Message
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import avaliador
import banco as db
import telegram
import validacao

logger = logging.getLogger(__name__)

# credenciais vêm do .env (systemd EnvironmentFile / run.sh); sem senha = não sobe
USUARIO = os.getenv("BOT_USER", "admin")
SENHA   = os.getenv("BOT_PASS", "")
FRONTEND_DIR = Path(__file__).parent / "frontend"
# o maior corpo legítimo (uma busca com todos os campos cheios) não chega a 20 KB
LIMITE_CORPO = 1 << 20


class Erro(Exception):
    """Resposta de erro: {"detail": detalhe} com o código HTTP."""
    def __init__(self, codigo: int, detalhe: str, cabecalhos: dict | None = None):
        self.codigo, self.detalhe, self.cabecalhos = codigo, detalhe, cabecalhos or {}


# ── Eventos (no lugar do WebSocket) ───────────────────────
# O navegador consulta /api/status de tempos em tempos; a `versao` diz se algo
# mudou desde a última consulta e `novidades` diz em quais buscas há avaliação
# nova (é o que decide mostrar o botão "Atualizar a tela").

_trava = threading.Lock()                # monitor, avaliador e painel rodam em threads diferentes
versao = 0                               # eventos desde que o processo subiu
novidades: dict[int, int] = {}           # busca -> versão do último anúncio avaliado / varredura concluída


def evento(msg: dict):
    """Conta um evento do bot. Chamado pelo monitor, pelo avaliador e pelas rotas de escrita."""
    global versao
    with _trava:
        versao += 1
        if msg.get("tipo") in ("avaliado", "busca_concluida"):
            novidades[msg.get("busca_id")] = versao


# ── Segurança ─────────────────────────────────────────────

def _credenciais_ok(usuario: str, senha: str) -> bool:
    ok_user = secrets.compare_digest(usuario.encode(), USUARIO.encode())
    ok_pass = secrets.compare_digest(senha.encode(), SENHA.encode())
    return bool(SENHA) and ok_user and ok_pass


def _autenticar(cabecalhos):
    """HTTP Basic. Usuário e senha são ASCII (o main.py não sobe com acento)."""
    tipo, _, b64 = (cabecalhos.get("Authorization") or "").partition(" ")
    try:
        if tipo.lower() != "basic":
            raise ValueError
        usuario, sep, senha = base64.b64decode(b64.strip()).decode("ascii").partition(":")
        if not sep:
            raise ValueError
    except ValueError:                   # sem cabeçalho, outro esquema, base64 ou texto quebrado
        raise Erro(401, "Not authenticated", {"WWW-Authenticate": "Basic"}) from None
    if not _credenciais_ok(usuario, senha):
        raise Erro(401, "Unauthorized", {"WWW-Authenticate": "Basic"})


# Outro site aberto no navegador podia mandar POST/PATCH/DELETE ao painel (o
# navegador reenvia a senha Basic guardada). Navegador moderno manda
# Sec-Fetch-Site; script/curl não manda e segue valendo
_MESMO_SITE = ("same-origin", "none")


def _de_outro_site(headers) -> bool:
    """Sec-Fetch-Site só vem em HTTPS ou localhost. No painel aberto por
    http://IP:8080 (rede de casa, VPN) ele não vem e a checagem não barrava nada;
    aí vale o Origin, que o navegador manda em todo POST de outra origem:
    host diferente do `Host` = outro site."""
    site = headers.get("sec-fetch-site")
    if site:
        return site not in _MESMO_SITE
    origem = headers.get("origin")
    return bool(origem) and urlsplit(origem).netloc.lower() != (headers.get("host") or "").lower()


# ── Buscas ────────────────────────────────────────────────

def _busca_ou_404(bid: int) -> dict:
    busca = db.obter_busca(bid)
    if not busca:
        raise Erro(404, "Busca não encontrada")
    return busca


def listar_buscas():
    return db.listar_buscas()


def criar_busca(dados: dict):
    bid = db.criar_busca(dados)
    evento({"tipo": "busca_criada", "busca_id": bid})
    return {"id": bid}


def atualizar_busca(bid: int, dados: dict):
    atual = _busca_ou_404(bid)
    final = {**atual, **dados}             # coerência vale p/ o resultado da edição
    if final["tipo"] != atual["tipo"] and "imovel" in (final["tipo"], atual["tipo"]):
        # a ficha e as fotos diárias de imóvel ficam em tabelas próprias: a troca deixava órfãos
        raise Erro(422, "busca de imóvel não vira produto ou carro (nem o contrário): crie outra busca")
    if (erro := validacao.incoerencia(final)):
        raise Erro(422, erro)
    mudou = db.atualizar_busca(bid, dados)
    evento({"tipo": "busca_status", "busca_id": bid})
    return {"ok": True, "alterados": sorted(mudou)}


def pausar(bid: int):
    _busca_ou_404(bid)
    db.pausar_busca(bid)
    evento({"tipo": "busca_status", "busca_id": bid, "status": "pausada"})
    return {"ok": True}


def retomar(bid: int):
    _busca_ou_404(bid)
    db.retomar_busca(bid)
    evento({"tipo": "busca_status", "busca_id": bid, "status": "ativa"})
    return {"ok": True}


def deletar(bid: int):
    _busca_ou_404(bid)
    db.deletar_busca(bid)
    evento({"tipo": "busca_deletada", "busca_id": bid})
    return {"ok": True}


def scan_agora(bid: int):
    """Força scan imediato (não despausa: retome antes)."""
    if _busca_ou_404(bid)["status"] == "pausada":
        raise Erro(409, "Busca pausada — retome antes de escanear")
    db.forcar_scan(bid)
    return {"ok": True}


# ── Resultados ────────────────────────────────────────────

def resultados(bid: int, recomendacao, limite: int, offset: int, ordem: str, ativos: bool, q: str):
    return db.listar_resultados(bid, recomendacao, min(max(limite, 1), 1000), max(offset, 0), ordem,
                                ativos, q.strip()[:80])


def categorias(bid: int):
    """Categorias da OLX entre os anúncios ativos (p/ o filtro opcional da busca)."""
    sel = _busca_ou_404(bid).get("categorias") or []
    achadas = db.categorias_da_busca(bid)
    nomes = {c for c, _ in achadas}
    return ([{"nome": c, "n": n, "selecionada": c in sel} for c, n in achadas]
            + [{"nome": c, "n": 0, "selecionada": True} for c in sel if c not in nomes])


def feedback(aid: int, dados: dict):
    """👍/👎 do painel: alimenta o classificador (mesmo efeito do botão no Telegram)."""
    if not db.registrar_feedback(aid, dados["gostou"]):
        raise Erro(404, "esse anúncio saiu da OLX e não está mais no banco")
    return {"ok": True}


_TIPOS = ("produto", "carro", "imovel")


def _tipo(tipo: str) -> str:
    if tipo not in _TIPOS:
        raise Erro(422, "tipo deve ser produto, carro ou imovel")
    return tipo


def anuncios(tipo: str, categoria, ordem: str, limite: int):
    """Anúncios ativos que valem a pena, de todas as buscas da modalidade."""
    return {"categorias": db.categorias_ativas(_tipo(tipo)),
            "anuncios": db.anuncios_ativos(tipo, categoria or None, ordem, min(max(limite, 1), 1000))}


def metricas(tipo: str):
    """A última foto diária de cada busca da modalidade, com a de 7 dias antes."""
    return db.painel_metricas(_tipo(tipo))


def stats(bid: int):
    return db.stats_busca(bid)


def status_sistema():
    with _trava:
        v, novas = versao, dict(novidades)
    return {
        "fila_pendente":        db.tamanho_fila(),
        "ultimo_processamento": avaliador.ultimo_processamento,
        "classificador":        telegram.status_classificador().removeprefix("🧠 "),
        "versao":               v,
        "novidades":            novas,
    }


# (método, caminho, função, parâmetros da URL com o padrão, validador do corpo JSON)
# O id do caminho é sempre inteiro; o parâmetro da URL tem o tipo do padrão dele.
_ROTAS = [(m, re.compile(c), f, q, v) for m, c, f, q, v in (
    ("GET",    r"/api/buscas",                             listar_buscas,   {}, None),
    ("POST",   r"/api/buscas",                             criar_busca,     {}, validacao.busca_nova),
    ("PATCH",  r"/api/buscas/(?P<bid>[^/]+)",              atualizar_busca, {}, validacao.busca_editada),
    ("DELETE", r"/api/buscas/(?P<bid>[^/]+)",              deletar,         {}, None),
    ("POST",   r"/api/buscas/(?P<bid>[^/]+)/pausar",       pausar,          {}, None),
    ("POST",   r"/api/buscas/(?P<bid>[^/]+)/retomar",      retomar,         {}, None),
    ("POST",   r"/api/buscas/(?P<bid>[^/]+)/scan-agora",   scan_agora,      {}, None),
    ("GET",    r"/api/buscas/(?P<bid>[^/]+)/resultados",   resultados,
     {"recomendacao": None, "limite": 50, "offset": 0, "ordem": "nota", "ativos": False, "q": ""}, None),
    ("GET",    r"/api/buscas/(?P<bid>[^/]+)/categorias",   categorias,      {}, None),
    ("GET",    r"/api/buscas/(?P<bid>[^/]+)/stats",        stats,           {}, None),
    ("POST",   r"/api/anuncios/(?P<aid>[^/]+)/feedback",   feedback,        {}, validacao.feedback),
    ("GET",    r"/api/anuncios",                           anuncios,
     {"tipo": "produto", "categoria": None, "ordem": "nota", "limite": 1000}, None),
    ("GET",    r"/api/metricas",                           metricas,        {"tipo": "produto"}, None),
    ("GET",    r"/api/status",                             status_sistema,  {}, None),
)]


def _corpo_json(corpo: bytes, tipo: str):
    """O corpo como JSON. Só com Content-Type de JSON; qualquer outro chega cru e o
    validador o recusa ("dados inválidos"). Vazio = None."""
    if not corpo:
        return None
    m = Message()
    m["content-type"] = tipo
    if not (tipo and m.get_content_maintype() == "application"
            and re.fullmatch(r"(.*\+)?json", m.get_content_subtype())):
        return corpo
    try:
        return json.loads(corpo)
    except json.JSONDecodeError:
        raise Erro(422, "dados inválidos") from None
    except (ValueError, RecursionError):         # não é UTF-8; "[[[[..." aos milhares
        raise Erro(400, "There was an error parsing the body") from None


def _api(metodo: str, caminho: str, consulta: dict, cabecalhos, corpo: bytes):
    """Acha a rota, confere a senha, valida os parâmetros e chama a função.
    Devolve (código, objeto)."""
    achou, metodos = None, []
    for m, rota, funcao, na_url, validador in _ROTAS:
        if (casou := rota.fullmatch(caminho)):
            metodos.append(m)
            if m == metodo:
                achou = casou, funcao, na_url, validador
    if not metodos:
        raise Erro(404, "Not Found")
    if not achou:
        raise Erro(405, "Method Not Allowed", {"Allow": ", ".join(metodos)})
    casou, funcao, na_url, validador = achou
    dados = _corpo_json(corpo, cabecalhos.get("Content-Type") or "") if validador else None
    _autenticar(cabecalhos)
    args, erros = [], []
    for nome, texto in casou.groupdict().items():
        try:
            args.append(validacao.inteiro(nome, texto))
        except ValueError as e:
            erros.append(str(e))
    for nome, padrao in na_url.items():
        valor = consulta.get(nome, padrao)
        try:
            if nome in consulta and isinstance(padrao, bool):
                valor = validacao.booleano(nome, valor)
            elif nome in consulta and isinstance(padrao, int):
                valor = validacao.inteiro(nome, valor)
        except ValueError as e:
            erros.append(str(e))
        args.append(valor)
    if validador:
        try:
            if dados is None:
                raise ValueError(" é obrigatório")       # a mesma frase (sem sujeito) de antes
            args.append(validador(dados))
        except ValueError as e:
            erros.append(str(e))
    if erros:
        raise Erro(422, "; ".join(dict.fromkeys(erros)))
    return (201 if funcao is criar_busca else 200), funcao(*args)


# ── Arquivos do painel ────────────────────────────────────

def _arquivo(relativo: str, cabecalhos):
    """Um arquivo de frontend/ (e só de lá). Devolve (código, tipo, bytes, cabeçalhos)."""
    try:
        raiz = FRONTEND_DIR.resolve()
        arq = (raiz / relativo).resolve()            # resolve() desfaz "..", "/etc/passwd" e link simbólico
        if raiz not in arq.parents or not arq.is_file():
            raise Erro(404, "Not Found")
        modificado = int(arq.stat().st_mtime)
        tipo = mimetypes.guess_type(arq.name)[0] or "text/plain"
        if tipo.startswith("text/"):
            tipo += "; charset=utf-8"
        cab = {"Last-Modified": formatdate(modificado, usegmt=True)}
        try:                                         # o navegador já tem esta versão: não manda de novo
            if parsedate_to_datetime(cabecalhos.get("If-Modified-Since") or "").timestamp() >= modificado:
                return 304, tipo, b"", cab
        except (TypeError, ValueError):
            pass
        return 200, tipo, arq.read_bytes(), cab
    except (OSError, ValueError):                    # nome com NUL, longo demais, sem permissão
        raise Erro(404, "Not Found") from None


# ── Servidor ──────────────────────────────────────────────

def _json(codigo: int, obj, cabecalhos: dict | None = None):
    return (codigo, "application/json",
            json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(), cabecalhos or {})


class Painel(BaseHTTPRequestHandler):
    # ponytail: HTTP/1.0, uma conexão por requisição (nenhuma thread fica presa a
    # conexão ociosa e não há requisição seguinte p/ confundir com resto de corpo).
    # Se a latência incomodar: protocol_version = "HTTP/1.1"
    version_string = lambda self: "painel"       # cabeçalho Server sem a versão do Python
    timeout = 30                         # cliente que conecta e não fala não prende a thread p/ sempre
    _descartar = 0                       # bytes de um corpo recusado (413) ainda por chegar

    def log_message(self, *a):           # sem log de acesso
        pass

    def __getattr__(self, nome):         # GET, POST, PROPFIND, qualquer método: o roteador é um só
        if nome.startswith("do_"):
            return self._atender
        raise AttributeError(nome)

    def _atender(self):
        try:
            codigo, tipo, corpo, cab = self._resposta()
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            for k, v in cab.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(corpo)
            # corpo recusado: depois de responder, lê e joga fora o que o cliente ainda está
            # mandando (até um teto). Fechar com dados por ler vira RST e ele nem vê o 413
            while self._descartar > 0 and (lido := self.rfile.read(min(self._descartar, 65536))):
                self._descartar -= len(lido)
        except ConnectionError:          # o navegador desistiu no meio: não há a quem responder
            self.close_connection = True

    def _resposta(self):
        """(código, tipo, bytes, cabeçalhos). Nunca traceback p/ o cliente: o erro vai p/ o log."""
        try:
            return self._rotear()
        except Erro as e:
            return _json(e.codigo, {"detail": e.detalhe}, e.cabecalhos)
        except OverflowError:
            # id/offset maior que o INTEGER do SQLite dava 500
            return _json(422, {"detail": "número grande demais"})
        except (ConnectionError, TimeoutError):
            raise
        except Exception:
            logger.exception(f"painel: erro em {self.command} {self.path[:200]!r}")
            return 500, "text/plain; charset=utf-8", b"Internal Server Error", {}

    def _ler_corpo(self) -> bytes:
        if self.headers.get("Transfer-Encoding"):
            raise Erro(411, "Length Required")           # corpo em pedaços (chunked): ninguém manda
        tamanho = self.headers.get("Content-Length") or "0"
        if not (tamanho.isascii() and tamanho.isdigit()):
            raise Erro(400, "Content-Length inválido")
        tamanho = int(tamanho)
        if tamanho > LIMITE_CORPO:
            self._descartar = min(tamanho, 16 * LIMITE_CORPO)
            raise Erro(413, "corpo grande demais")
        return self.rfile.read(tamanho)

    def _rotear(self):
        corpo = self._ler_corpo()
        url = urlsplit(self.path)
        caminho = unquote(url.path)
        if self.command not in ("GET", "HEAD", "OPTIONS") and _de_outro_site(self.headers):
            raise Erro(403, "requisição de outro site recusada")
        if caminho.startswith("/static/"):               # estáticos sem senha
            if self.command not in ("GET", "HEAD"):
                raise Erro(405, "Method Not Allowed")
            return _arquivo(caminho.removeprefix("/static/"), self.headers)
        if caminho == "/":
            if self.command != "GET":
                raise Erro(405, "Method Not Allowed", {"Allow": "GET"})
            _autenticar(self.headers)
            return _arquivo("index.html", self.headers)
        consulta = dict(parse_qsl(url.query, keep_blank_values=True))    # repetido: vale o último
        return _json(*_api(self.command, caminho, consulta, self.headers, corpo))


class _Servidor(ThreadingHTTPServer):
    request_queue_size = 128             # o padrão é 5: conexões juntas (várias abas) levavam reset


def servidor(host: str, porta: int) -> ThreadingHTTPServer:
    """O servidor pronto (porta já aberta); quem chama roda o serve_forever()."""
    return _Servidor((host, porta), Painel)
