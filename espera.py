"""
espera.py — a espera única do programa, o pedido de saída e o prazo por busca

Tudo é thread e código síncrono: quem espera chama dormir(), e quem vai pedir
uma página à OLX chama conferir() antes. É nesses dois pontos que o programa
obedece ao pedido de saída (SIGTERM) e ao prazo de uma busca.
"""
import threading
import time

parar = threading.Event()         # o main.py liga no SIGTERM/SIGINT
_desta_thread = threading.local()  # .prazo: até quando (relógio monotônico) o trabalho desta thread pode ir


class Encerrar(BaseException):
    """O programa está saindo. BaseException: os `except Exception` do caminho
    (que registram erro na busca, adiam a checagem...) não a engolem."""


class PrazoEstourado(BaseException):
    """O trabalho passou do prazo dado em com_prazo(). BaseException pelo mesmo motivo."""


def conferir():
    """Entre uma requisição e outra: sai (por exceção) se o programa está
    encerrando ou se o prazo do trabalho em curso nesta thread acabou."""
    if parar.is_set():
        raise Encerrar()
    prazo = getattr(_desta_thread, "prazo", None)
    if prazo is not None and time.monotonic() > prazo:
        raise PrazoEstourado()


def dormir(segundos: float):
    """A única espera do programa: acaba na hora se o main.py mandar parar."""
    parar.wait(segundos)
    conferir()


def com_prazo(segundos: float, funcao, *args):
    """Roda funcao(*args) com prazo. Ele é conferido entre as requisições (não
    interrompe uma em andamento: cada uma tem o seu timeout); estourou, levanta
    PrazoEstourado de dentro da função, e os `finally` dela rodam."""
    _desta_thread.prazo = time.monotonic() + segundos
    try:
        return funcao(*args)
    finally:
        _desta_thread.prazo = None
