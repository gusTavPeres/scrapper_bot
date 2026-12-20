"""
main.py — entrada: carrega o .env, inicia o banco e sobe o painel e os dois laços

Threads: as do painel (uma por conexão), a do monitor (o laço das buscas) e a do
Telegram (long-poll dos comandos). A principal fica de cão de guarda e é quem
recebe o SIGTERM/Ctrl+C.
"""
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
    definidas por systemd/Docker). Precisa rodar ANTES de importar o telegram e o
    painel, que leem o token e a senha na importação. Assim `python main.py`
    funciona igual em Linux, macOS e Windows, sem `source .env`."""
    if arquivo.is_file():
        for linha in arquivo.read_text(encoding="utf-8").splitlines():
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_carregar_env(Path(__file__).parent / ".env")

import avaliador  # noqa: E402
import banco as db  # noqa: E402
import espera  # noqa: E402
import monitor  # noqa: E402
import painel  # noqa: E402
import telegram  # noqa: E402
import xianyu  # noqa: E402
import vagas  # noqa: E402
from validacao import FUSO  # noqa: E402

SEM_CICLO_MAX = 2700       # s (45 min) sem o monitor dar sinal de vida = travado; cada busca tem teto de 15 min
SAIDA_MAX = 2              # s que a saída espera as threads terminarem o que estão fazendo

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
        except espera.Encerrar:         # saída pedida: o laço parou na espera em que estava
            pass
        except Exception as e:
            # sem isso, uma thread que morre com exceção some EM SILÊNCIO
            logger.critical(f"TASK {nome} MORREU: {e!r}", exc_info=e)
    t = threading.Thread(target=roda, name=nome, daemon=True)     # daemon: não segura o processo ao sair
    t.start()
    return t


def _watchdog(dormir=espera.parar.wait):
    """Na thread principal, até pedirem a saída. Monitor sem heartbeat há 45 min =
    travado -> suicídio; systemd revive. O heartbeat é por busca."""
    while not dormir(60):
        parado = time.monotonic() - monitor.ultimo_ciclo    # relógio do PC mudar não conta
        if parado > SEM_CICLO_MAX:
            logger.critical(f"WATCHDOG: monitor sem ciclo há {parado:.0f}s — reiniciando o processo")
            os._exit(1)   # Restart=on-failure do systemd assume daqui


def iniciar(host: str, porta: int):
    """Sobe o painel e os dois laços, cada um na sua thread.
    Devolve (servidor HTTP, threads)."""
    if not painel.SENHA:
        raise RuntimeError("BOT_PASS vazio no .env — defina uma senha para o painel")
    if not (painel.SENHA.isascii() and painel.USUARIO.isascii()):
        # o HTTP Basic do painel decodifica em ASCII: com acento, o painel nunca abria
        raise RuntimeError("BOT_USER/BOT_PASS sem acento (só caracteres ASCII)")
    db.init_db()
    xianyu.init()
    vagas.init()
    avaliador.set_broadcast(painel.evento)
    monitor.set_broadcast(painel.evento)
    servidor = painel.servidor(host, porta)
    threads = [
        _em_thread("painel", servidor.serve_forever),
        _em_thread("monitor", monitor.laco),
        _em_thread("telegram", telegram.laco_comandos),
    ]
    if vagas.TOKEN and vagas.CHAT_ID:          # as vagas com bot próprio: comandos e botões lá
        threads.append(_em_thread("vagas", vagas.laco_bot))
    logger.info("Bot iniciado ✓")
    return servidor, threads


def encerrar(servidor, threads):
    """Saída limpa: manda parar, fecha o painel e dá SAIDA_MAX segundos p/ as threads
    saírem da espera em que estão. Quem estiver no meio de uma requisição (o
    long-poll do Telegram leva até 50 s) não segura a saída: as threads são daemon
    e o banco só grava em transação."""
    espera.parar.set()
    servidor.shutdown()
    servidor.server_close()
    limite = time.monotonic() + SAIDA_MAX
    for t in threads:
        t.join(max(0, limite - time.monotonic()))
    logger.info("Bot encerrado.")


def principal():
    # `docker stop` e `systemctl stop` mandam SIGTERM (como processo 1 do container o
    # Python o ignoraria e o Docker esperaria 10 s p/ matar); Ctrl+C manda SIGINT
    for sinal in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sinal, lambda *_: espera.parar.set())
    servidor, threads = iniciar(os.getenv("HOST", "0.0.0.0"), int(os.getenv("PORT", "8080")))
    _watchdog()            # o trabalho é das threads; a principal vigia e espera o sinal
    encerrar(servidor, threads)


if __name__ == "__main__":     # ponto de entrada único: run.sh, systemd e Docker
    principal()
    sys.exit(0)
