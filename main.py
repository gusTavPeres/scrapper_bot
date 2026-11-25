"""
main.py — FastAPI + WebSocket + static files
"""
import asyncio
import base64
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

def _carregar_env(arquivo: Path):
    """.env ao lado do main.py vira variável de ambiente (sem sobrescrever as já
    definidas por systemd/Docker). Precisa rodar ANTES de importar notifier e
    telegram_bot, que leem o token na importação. Assim `python main.py` funciona
    igual em Linux, macOS e Windows, sem `source .env`."""
    if arquivo.is_file():
        for linha in arquivo.read_text(encoding="utf-8").splitlines():
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_carregar_env(Path(__file__).parent / ".env")

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Depends, status  # noqa: E402
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

import avaliador
import database as db
import scheduler
import telegram_bot
from models import FUSO, BuscaCreate, BuscaUpdate, Feedback, incoerencia, mensagem_erro

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# log no horário de Brasília mesmo em container/servidor em UTC
logging.Formatter.converter = staticmethod(lambda ts: datetime.fromtimestamp(ts, FUSO).timetuple())
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("main")      # estável também quando roda como __main__

# credenciais vêm do .env (systemd EnvironmentFile / run.sh); sem senha = não sobe
USUARIO = os.getenv("BOT_USER", "admin")
SENHA   = os.getenv("BOT_PASS", "")
FRONTEND_DIR = Path(__file__).parent / "frontend"
security = HTTPBasic()


def _credenciais_ok(usuario: str, senha: str) -> bool:
    ok_user = secrets.compare_digest(usuario.encode(), USUARIO.encode())
    ok_pass = secrets.compare_digest(senha.encode(), SENHA.encode())
    return bool(SENHA) and ok_user and ok_pass


def verificar_auth(creds: HTTPBasicCredentials = Depends(security)):
    if not _credenciais_ok(creds.username, creds.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            headers={"WWW-Authenticate": "Basic"})
    return creds.username


# ── WebSocket ─────────────────────────────────────────────

class WSManager:
    def __init__(self):
        self.conexoes: list[WebSocket] = []

    async def conectar(self, ws: WebSocket):
        await ws.accept()
        self.conexoes.append(ws)

    def desconectar(self, ws: WebSocket):
        if ws in self.conexoes:          # o broadcast pode já ter removido
            self.conexoes.remove(ws)

    async def broadcast(self, msg: dict):
        texto = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.conexoes):
            try:
                await ws.send_text(texto)
            except Exception:
                self.desconectar(ws)


ws_manager = WSManager()


async def broadcast(msg: dict):
    await ws_manager.broadcast(msg)


# ── Ciclo de vida ─────────────────────────────────────────

def _task_morreu(t: asyncio.Task):
    # sem isso, uma task que morre com exceção some EM SILÊNCIO
    if not t.cancelled() and t.exception():
        logger.critical(f"TASK {t.get_name()} MORREU: {t.exception()!r}", exc_info=t.exception())


async def _watchdog():
    """Scheduler sem heartbeat há 45 min = travado -> suicídio; systemd revive.
    O heartbeat é por busca (cada uma tem teto de 15 min)."""
    while True:
        await asyncio.sleep(60)
        parado = time.monotonic() - scheduler.ultimo_ciclo    # relógio do PC mudar não conta
        if parado > 2700:
            logger.critical(f"WATCHDOG: scheduler sem ciclo há {parado:.0f}s — reiniciando o processo")
            os._exit(1)   # Restart=on-failure do systemd assume daqui


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not SENHA:
        raise RuntimeError("BOT_PASS vazio no .env — defina uma senha para o painel")
    if not (SENHA.isascii() and USUARIO.isascii()):
        # o HTTP Basic do FastAPI decodifica em ASCII: com acento, o painel nunca abria
        raise RuntimeError("BOT_USER/BOT_PASS sem acento (só caracteres ASCII)")
    db.init_db()
    avaliador.set_broadcast(broadcast)
    scheduler.set_broadcast(broadcast)
    # guarda referências: o event loop só mantém weakrefs de tasks
    app.state.tasks = [
        asyncio.create_task(scheduler.loop_scheduler(), name="scheduler"),
        asyncio.create_task(telegram_bot.loop_comandos(), name="telegram"),
        asyncio.create_task(_watchdog(), name="watchdog"),
    ]
    for t in app.state.tasks:
        t.add_done_callback(_task_morreu)
    logger.info("Bot iniciado ✓")
    yield
    for t in app.state.tasks:
        t.cancel()


app = FastAPI(title="Monitor OLX", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)


# Outro site aberto no navegador podia mandar POST/PATCH/DELETE ao painel (o
# navegador reenvia a senha Basic guardada) e abrir o /ws. Navegador moderno
# manda Sec-Fetch-Site; script/curl não manda e segue valendo
_MESMO_SITE = ("same-origin", "none")


def _de_outro_site(headers) -> bool:
    """Sec-Fetch-Site só vem em HTTPS ou localhost. No painel aberto por
    http://IP:8080 (rede de casa, VPN) ele não vem e a checagem não barrava nada;
    aí vale o Origin, que o navegador manda em todo POST de outra origem e em todo
    WebSocket: host diferente do `Host` = outro site."""
    site = headers.get("sec-fetch-site")
    if site:
        return site not in _MESMO_SITE
    origem = headers.get("origin")
    return bool(origem) and urlsplit(origem).netloc.lower() != (headers.get("host") or "").lower()


@app.middleware("http")
async def so_do_proprio_painel(request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and _de_outro_site(request.headers):
        return JSONResponse(status_code=403, content={"detail": "requisição de outro site recusada"})
    return await call_next(request)


@app.exception_handler(OverflowError)
async def numero_gigante(request, exc: OverflowError):
    """id/offset maior que o INTEGER do SQLite dava 500."""
    return JSONResponse(status_code=422, content={"detail": "número grande demais"})


@app.exception_handler(RequestValidationError)
async def erro_de_validacao(request, exc: RequestValidationError):
    """Mensagem em português no painel (o padrão do pydantic é em inglês)."""
    return JSONResponse(status_code=422, content={"detail": "; ".join(
        dict.fromkeys(mensagem_erro(e) for e in exc.errors()))})


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # o navegador reenvia o Basic auth da página no handshake do WS
    try:
        tipo, b64 = ws.headers.get("authorization", "").split(" ", 1)
        usuario, senha = base64.b64decode(b64).decode().split(":", 1)
        autorizado = tipo.lower() == "basic" and _credenciais_ok(usuario, senha)
    except ValueError:
        autorizado = False
    if not autorizado or _de_outro_site(ws.headers):
        await ws.close(code=1008)
        return
    await ws_manager.conectar(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.desconectar(ws)


# ── REST — Buscas ─────────────────────────────────────────

def _busca_ou_404(bid: int) -> dict:
    busca = db.obter_busca(bid)
    if not busca:
        raise HTTPException(404, "Busca não encontrada")
    return busca


@app.get("/api/buscas")
async def listar_buscas(_=Depends(verificar_auth)):
    return db.listar_buscas()


@app.post("/api/buscas", status_code=201)
async def criar_busca(dados: BuscaCreate, _=Depends(verificar_auth)):
    bid = db.criar_busca(dados.model_dump())
    await broadcast({"tipo": "busca_criada", "busca_id": bid})
    return {"id": bid}


@app.patch("/api/buscas/{bid}")
async def atualizar_busca(bid: int, dados: BuscaUpdate, _=Depends(verificar_auth)):
    atual = _busca_ou_404(bid)
    campos = dados.model_dump(exclude_none=True)
    final = {**atual, **campos}            # coerência vale p/ o resultado da edição
    if final["tipo"] != atual["tipo"] and "imovel" in (final["tipo"], atual["tipo"]):
        # a ficha e as fotos diárias de imóvel ficam em tabelas próprias: a troca deixava órfãos
        raise HTTPException(422, "busca de imóvel não vira produto ou carro (nem o contrário): crie outra busca")
    if (erro := incoerencia(final)):
        raise HTTPException(422, erro)
    mudou = db.atualizar_busca(bid, campos)
    await broadcast({"tipo": "busca_status", "busca_id": bid})
    return {"ok": True, "alterados": sorted(mudou)}


@app.post("/api/buscas/{bid}/pausar")
async def pausar(bid: int, _=Depends(verificar_auth)):
    _busca_ou_404(bid)
    db.pausar_busca(bid)
    await broadcast({"tipo": "busca_status", "busca_id": bid, "status": "pausada"})
    return {"ok": True}


@app.post("/api/buscas/{bid}/retomar")
async def retomar(bid: int, _=Depends(verificar_auth)):
    _busca_ou_404(bid)
    db.retomar_busca(bid)
    await broadcast({"tipo": "busca_status", "busca_id": bid, "status": "ativa"})
    return {"ok": True}


@app.delete("/api/buscas/{bid}")
async def deletar(bid: int, _=Depends(verificar_auth)):
    _busca_ou_404(bid)
    db.deletar_busca(bid)
    await broadcast({"tipo": "busca_deletada", "busca_id": bid})
    return {"ok": True}


@app.post("/api/buscas/{bid}/scan-agora")
async def scan_agora(bid: int, _=Depends(verificar_auth)):
    """Força scan imediato (não despausa: retome antes)."""
    if _busca_ou_404(bid)["status"] == "pausada":
        raise HTTPException(409, "Busca pausada — retome antes de escanear")
    db.forcar_scan(bid)
    return {"ok": True}


# ── REST — Resultados ─────────────────────────────────────

@app.get("/api/buscas/{bid}/resultados")
async def resultados(bid: int, recomendacao: Optional[str] = None,
                     limite: int = 50, offset: int = 0, ordem: str = "nota",
                     ativos: bool = False, q: str = "", _=Depends(verificar_auth)):
    return db.listar_resultados(bid, recomendacao, min(max(limite, 1), 1000), max(offset, 0), ordem,
                                ativos, q.strip()[:80])


@app.get("/api/buscas/{bid}/categorias")
async def categorias(bid: int, _=Depends(verificar_auth)):
    """Categorias da OLX entre os anúncios ativos (p/ o filtro opcional da busca)."""
    sel = _busca_ou_404(bid).get("categorias") or []
    achadas = db.categorias_da_busca(bid)
    nomes = {c for c, _ in achadas}
    return ([{"nome": c, "n": n, "selecionada": c in sel} for c, n in achadas]
            + [{"nome": c, "n": 0, "selecionada": True} for c in sel if c not in nomes])


@app.post("/api/anuncios/{aid}/feedback")
async def feedback(aid: int, dados: Feedback, _=Depends(verificar_auth)):
    """👍/👎 do painel: alimenta o classificador (mesmo efeito do botão no Telegram)."""
    if not db.registrar_feedback(aid, dados.gostou):
        raise HTTPException(404, "esse anúncio saiu da OLX e não está mais no banco")
    return {"ok": True}


_TIPOS = ("produto", "carro", "imovel")


def _tipo(tipo: str) -> str:
    if tipo not in _TIPOS:
        raise HTTPException(422, "tipo deve ser produto, carro ou imovel")
    return tipo


@app.get("/api/anuncios")
async def anuncios(tipo: str = "produto", categoria: Optional[str] = None, ordem: str = "nota",
                   limite: int = 1000, _=Depends(verificar_auth)):
    """Anúncios ativos que valem a pena, de todas as buscas da modalidade."""
    return {"categorias": db.categorias_ativas(_tipo(tipo)),
            "anuncios": db.anuncios_ativos(tipo, categoria or None, ordem, min(max(limite, 1), 1000))}


@app.get("/api/metricas")
async def metricas(tipo: str = "produto", _=Depends(verificar_auth)):
    """A última foto diária de cada busca da modalidade, com a de 7 dias antes."""
    return db.painel_metricas(_tipo(tipo))


@app.get("/api/buscas/{bid}/stats")
async def stats(bid: int, _=Depends(verificar_auth)):
    return db.stats_busca(bid)


@app.get("/api/status")
async def status_sistema(_=Depends(verificar_auth)):
    return {
        "fila_pendente":        db.tamanho_fila(),
        "ultimo_processamento": avaliador.ultimo_processamento,
        "classificador":        telegram_bot.status_classificador().removeprefix("🧠 "),
    }


# ── Frontend ──────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
async def index(_=Depends(verificar_auth)):
    return FileResponse(FRONTEND_DIR / "index.html")


if __name__ == "__main__":     # ponto de entrada único: run.sh, systemd e Docker
    import uvicorn
    # WebSocket: a implementação antiga (websockets "legacy") com compressão
    # permessage-deflate prendia ~76 KB de memória nativa por conexão do painel
    # (medido: 1.500 conexões = +112 MB); sansio sem compressão:
    # 0,7 KB. As mensagens são JSON de ~100 bytes: compressão não paga nada.
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8080")),
                access_log=False, ws="websockets-sansio", ws_per_message_deflate=False)
