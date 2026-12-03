"""
main.py — entrada: carrega o .env, inicia o banco e sobe o painel e os laços
"""
import asyncio
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path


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

import avaliador  # noqa: E402
import database as db  # noqa: E402
import painel  # noqa: E402
import scheduler  # noqa: E402
import telegram_bot  # noqa: E402
from validacao import FUSO  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# log no horário de Brasília mesmo em container/servidor em UTC
logging.Formatter.converter = staticmethod(lambda ts: datetime.fromtimestamp(ts, FUSO).timetuple())
logger = logging.getLogger("main")      # estável também quando roda como __main__


def _em_thread(nome: str, alvo) -> threading.Thread:
    def roda():
        try:
            alvo()
        except Exception as e:
            # sem isso, uma thread que morre com exceção some EM SILÊNCIO
            logger.critical(f"TASK {nome} MORREU: {e!r}", exc_info=e)
    t = threading.Thread(target=roda, name=nome, daemon=True)     # daemon: não segura o processo ao sair
    t.start()
    return t


def _watchdog(dormir=time.sleep):
    """Scheduler sem heartbeat há 45 min = travado -> suicídio; systemd revive.
    O heartbeat é por busca (cada uma tem teto de 15 min)."""
    while True:
        dormir(60)
        parado = time.monotonic() - scheduler.ultimo_ciclo    # relógio do PC mudar não conta
        if parado > 2700:
            logger.critical(f"WATCHDOG: scheduler sem ciclo há {parado:.0f}s — reiniciando o processo")
            os._exit(1)   # Restart=on-failure do systemd assume daqui


def iniciar(host: str, porta: int):
    """Sobe o painel, os dois laços e o watchdog, cada um na sua thread.
    Devolve (servidor HTTP, threads)."""
    if not painel.SENHA:
        raise RuntimeError("BOT_PASS vazio no .env — defina uma senha para o painel")
    if not (painel.SENHA.isascii() and painel.USUARIO.isascii()):
        # o HTTP Basic do painel decodifica em ASCII: com acento, o painel nunca abria
        raise RuntimeError("BOT_USER/BOT_PASS sem acento (só caracteres ASCII)")
    db.init_db()
    avaliador.set_broadcast(painel.evento)
    scheduler.set_broadcast(painel.evento)
    servidor = painel.servidor(host, porta)
    threads = [
        _em_thread("painel", servidor.serve_forever),
        # ponte provisória: os dois laços ainda são asyncio, cada um com o seu loop
        _em_thread("scheduler", lambda: asyncio.run(scheduler.loop_scheduler())),
        _em_thread("telegram", lambda: asyncio.run(telegram_bot.loop_comandos())),
        _em_thread("watchdog", lambda: _watchdog()),
    ]
    logger.info("Bot iniciado ✓")
    return servidor, threads


if __name__ == "__main__":     # ponto de entrada único: run.sh, systemd e Docker
    # `docker stop` e `systemctl stop` mandam SIGTERM; como processo 1 do container
    # o Python o ignoraria e o Docker esperaria 10 s p/ matar
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    iniciar(os.getenv("HOST", "0.0.0.0"), int(os.getenv("PORT", "8080")))
    try:
        while True:            # o trabalho é das threads; a principal só espera o Ctrl+C / SIGTERM
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
