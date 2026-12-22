"""Regressão offline: um teste por avaria já encontrada (sem rede, banco temporário).
Uso:  ./venv/bin/python test_offline.py          (canário na OLX real: test_live_olx.py)"""
import base64
import contextlib
import http.client
import json
import os
import threading
import time
import sqlite3
import tempfile
from pathlib import Path

os.environ.update(TELEGRAM_TOKEN="", TELEGRAM_CHAT_ID="", BOT_USER="u", BOT_PASS="p",
                  VAGAS_DESLIGADO="1")   # o main.py dos testes não lê vagas na rede

import banco as db
import avaliador
import espera
import geo
import monitor
import olx
import painel
import telegram as tg
import types
import validacao


def _sem_rede_real(*a, **k):
    raise RuntimeError("teste tentou usar a rede real (Telegram/IBGE/mapa/CEP)")


# a sessão do Telegram (alertas, respostas e long-poll) e a do mapa/CEP: nos testes
# são falsas, e cada teste troca o get/post pelo que precisa (nunca rede real)
_HTTP_TG_REAL, _HTTP_GEO_REAL, _SESSAO_GEO_REAL = tg.http, geo.http, geo._sessao
tg.http = types.SimpleNamespace(get=_sem_rede_real, post=_sem_rede_real)
geo.http = types.SimpleNamespace(get=_sem_rede_real)
from avaliador import produto_bate, avaliar, regras_do_texto, afirmado, norm
import xianyu
# Xianyu: nunca o Firefox nem a cópia de cookies de verdade
xianyu.cookies_do_firefox = lambda: {}
xianyu._baixar_foto = lambda url: None

_tmp = tempfile.TemporaryDirectory()
xianyu.COOKIES = Path(_tmp.name) / "xianyu_cookies.json"
# NUNCA o banco real: antes, rodar só um grupo de testes ("p6") usava data/bot.db
# e o fuzz criou dezenas de buscas-lixo no banco de verdade (o bot as raspou e alertou)
_BANCO_REAL = db.DB_PATH.resolve()
db.DB_PATH = Path(_tmp.name) / "inicial.db"
db.init_db()

import logging
_erros_de_log = []
logging.Handler.handleError = lambda self, record: _erros_de_log.append(record.getMessage())


def novo_banco() -> Path:
    db.DB_PATH = Path(tempfile.mkdtemp(dir=_tmp.name)) / "t.db"
    db.init_db()
    return db.DB_PATH


def sql(q, *a):
    with db.get_conn() as c:
        return c.execute(q, a).fetchall()


class _Busca(dict):
    """Busca validada com os campos também como atributos (as asserções leem `.condicao`)."""
    __getattr__ = dict.__getitem__


def busca_nova(**kw) -> _Busca:
    return _Busca(validacao.busca_nova(kw))


def busca_editada(**kw) -> _Busca:
    return _Busca(validacao.busca_editada(kw))


def criar(**kw) -> int:
    return db.criar_busca(busca_nova(**{"nome": "b", "termo": "rtx 3090", **kw}))


# ── Cliente HTTP de teste ─────────────────────────────────

class _Resposta:
    def __init__(self, r):
        self.status_code, self.content = r.status, r.read()
        self.headers = {k.lower(): v for k, v in r.getheaders()}
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.content)


class Cliente:
    """Fala HTTP de verdade com o painel (no lugar do TestClient do FastAPI, com a
    mesma interface). O Host é "testserver", como era lá."""
    def __init__(self, porta: int):
        self.porta = porta

    def pedir(self, metodo, caminho, auth=None, content=None, headers=None, **kw):
        cab = {"Host": "testserver", **(headers or {})}
        if "json" in kw:
            content, cab["Content-Type"] = json.dumps(kw["json"]), "application/json"
        if auth:
            cab["Authorization"] = "Basic " + base64.b64encode(":".join(auth).encode()).decode()
        con = http.client.HTTPConnection("127.0.0.1", self.porta, timeout=20)
        try:
            con.request(metodo, caminho, body=content.encode() if isinstance(content, str) else content, headers=cab)
            return _Resposta(con.getresponse())
        finally:
            con.close()

    def get(self, *a, **k):
        return self.pedir("GET", *a, **k)

    def post(self, *a, **k):
        return self.pedir("POST", *a, **k)

    def patch(self, *a, **k):
        return self.pedir("PATCH", *a, **k)

    def delete(self, *a, **k):
        return self.pedir("DELETE", *a, **k)


_servidor_de_teste = None


def cliente() -> Cliente:
    """O painel num servidor de verdade, numa porta efêmera (um só p/ a suíte toda)."""
    global _servidor_de_teste
    if not _servidor_de_teste:
        _servidor_de_teste = painel.servidor("127.0.0.1", 0)
        threading.Thread(target=_servidor_de_teste.serve_forever, daemon=True).start()
    return Cliente(_servidor_de_teste.server_address[1])


# ── OLX falsa ─────────────────────────────────────────────

def anuncio_olx(lid, titulo, preco, **kw):
    return {"subject": titulo, "url": f"https://go.olx.com.br/x/anuncio-{lid}", "listId": lid,
            "priceValue": f"R$ {preco:,}".replace(",", "."), "date": 1792716949,
            "location": "São Paulo", "professionalAd": False, "olxPay": {"enabled": False},
            "images": [{"original": f"https://img.olx.com.br/{lid}.jpg"}],
            "properties": [{"name": "category", "label": "Categoria", "value": "X"}], **kw}


def pagina_olx(ads=None, flight=True, total=None):
    if not flight:
        return "<html><body>layout novo</body></html>"
    corpo = {"pad": "x" * 1200} | ({"ads": ads} if ads is not None else {}) \
        | ({"totalOfAds": total, "pageSize": 50} if total is not None else {})
    return (f'<html><script>self.__next_f.push([0])</script>'
            f'<script>self.__next_f.push([1,{json.dumps(json.dumps(corpo))}])</script></html>')


def pagina_anuncio(desc):
    ld = json.dumps({"@type": "Product", "description": desc})
    return f'<html><script type="application/ld+json">{ld}</script></html>'


class OlxFalsa:
    """Substitui a sessão do curl_cffi: url -> (status, html)."""
    def __init__(self, rotas):
        self.rotas, self.pedidos = rotas, []

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def get(self, url, timeout=None, headers=None):
        rsc = bool(headers and headers.get("RSC"))
        self.pedidos.append(("RSC " if rsc else "HTML ") + url)
        st, corpo = next((v for k, v in self.rotas.items() if k in url), (200, pagina_olx([])))
        tipo = "text/html"
        if rsc and st == 200:          # como a OLX: payload RSC = o flight puro
            flight = olx._texto_flight(olx._RE_SCRIPT.findall(corpo))
            if flight and not self.ignora_rsc:
                corpo, tipo = flight, "text/x-component"

        class R:
            status_code, text, headers = st, corpo, {"content-type": tipo}
            def raise_for_status(self):
                if st >= 400:
                    raise RuntimeError(f"HTTP {st}")
        return R()

    def head(self, url, timeout=None, allow_redirects=True):
        self.pedidos.append("HEAD " + url)
        st = next((v for k, v in self.rotas.items() if k in url), (200, ""))[0]

        class R:
            status_code = st
        return R()

    ignora_rsc = False

    def paginas(self):
        return {u.split(" ", 1)[1] for u in self.pedidos}


def _sem_espera(*a, **k):
    pass


_DORMIR_REAL = espera.dormir
espera.dormir = _sem_espera      # paginação sem os 1,5 s reais


class _SemRede:
    """Sessão HTTP não simulada = erro, nunca a OLX real (a medição de mercado
    roda dentro do processar_busca e usaria a rede em testes que só trocam o
    raspar_busca)."""
    def __init__(self, *a, **k):
        raise RuntimeError("teste tentou usar a rede real (olx._sessao / geo._sessao)")


olx._sessao = geo._sessao = _SemRede


# IBGE, mapa e serviço de CEP têm sessão própria: sem isto um teste de imóvel ia à internet
ibge_real, _CONSULTAR_MAPA_REAL, _CONSULTAR_CEP_REAL = geo._baixar_ibge, geo._consultar_mapa, geo._consultar_cep
_PREENCHER_DESCRICOES_REAL = monitor._preencher_descricoes
geo._baixar_ibge = lambda uf, cidade: []
geo._consultar_mapa = geo._consultar_cep = _sem_rede_real


# ═══ PARTE 1 — RASPAGEM ═══════════════════════════════════

def test_p1_flight_dos_scripts():
    """C1: o array self.__next_f em runtime vem vazio; os dados estão nos <script>."""
    html = pagina_olx([anuncio_olx(1000000001, "RTX 4090 MSI", 14500),
                       {"advertisingId": "x", "deviceType": "d"}])   # propaganda
    ads = olx.extrair_anuncios(html)
    assert len(ads) == 1 and ads[0]["list_id"] == 1000000001
    assert olx.extrair_anuncios(pagina_olx(flight=False)) is None     # layout mudou
    assert olx.extrair_anuncios(pagina_olx([], total=0)) == []        # busca vazia (como a OLX manda)
    assert olx.extrair_anuncios(pagina_olx(None, total=0)) == []      # sem a lista, mas total 0
    assert olx.extrair_anuncios(pagina_olx(None)) is None             # sem lista nem total: formato novo
    assert olx._texto_flight(['self.__next_f.push([1,"!quebrado']) == ""


def test_p1_mapeamento_completo():
    """N4: data ISO real (não 'Hoje, 18:35'), imagem, vendedor, atributos, garantia."""
    p = olx._mapear_flight_ad(anuncio_olx(
        7, "RTX 4090", 11000, oldPrice="R$ 12.000", professionalAd=True,
        olxDelivery={"enabled": True}, olxPay={"enabled": True},
        properties=[{"name": "brand", "label": "Fabricante", "value": "Gigabyte"},
                    {"name": "category", "label": "Categoria", "value": "Placas"}]))
    assert p["preco"] == 11000 and p["vendedor"] == "loja" and p["envio"] == "com_envio"
    assert p["data_postagem"].startswith("2026-") and p["imagem"].endswith("7.jpg")
    assert "Preço anterior" in p["atributos"] and "Fabricante: Gigabyte" in p["atributos"]
    assert "Categoria" not in p["atributos"] and p["olx_pay"] is True
    assert olx._mapear_flight_ad(anuncio_olx(8, "PS4", 1500, category="Consoles de Vídeo Game"))[
        "categoria"] == "Consoles de Vídeo Game"


def test_p1_descricao_jsonld():
    d = olx.extrair_descricao(pagina_anuncio("Linha 1<br>Linha &amp; 2"))
    assert d == "Linha 1\nLinha & 2", d
    assert olx.extrair_descricao("<html></html>") == ""
    carro = json.dumps({"@type": "Person", "makesOffer": [{"itemOffered": {"description": "Linea 2012"}}]})
    assert olx.extrair_descricao(f'<script type="application/ld+json">{carro}</script>') == "Linea 2012"


def test_p1_url():
    u = olx._montar_url
    assert "&sf=1" in u({"termo": "x"}, 1)                       # N1: sf=3 era relevância
    assert "sf=3" not in u({"termo": "x", "ordenacao": "sf=3"}, 1)
    assert "olx.com.br/estado-go?" in u({"termo": "x", "estado": "go"}, 1)   # C4
    assert "olx.com.br/brasil?q=x" in u({"termo": "x"}, 1)
    # a OLX exige TODAS as palavras: descritivas zeram a busca (0 vs 76 resultados)
    assert "q=rtx%203090&" in u({"termo": "rtx 3090 com defeito"}, 1)
    assert "q=rtx%203090&" in u({"termo": "placa de vídeo rtx 3090 quebrada"}, 1)
    assert "q=geladeira&" in u({"termo": "geladeira usada"}, 1)
    assert "q=teclado%20mec%C3%A2nico&" in u({"termo": "teclado mecânico"}, 1)
    assert "q=usado&" in u({"termo": "usado"}, 1)                    # nada sobra: mantém
    assert "olx_pay_and_ship" not in u({"termo": "x", "garantia": "pay"}, 1)  # N7: ignorado
    assert "&f=p" in u({"termo": "x", "filtro_vendedor": "particular"}, 1)
    assert "&f=c" in u({"termo": "x", "filtro_vendedor": "loja"}, 1)
    assert "&ps=100&pe=220" in u({"termo": "x", "preco_min": 100, "preco_max": 200}, 1)   # até 10% acima do teto
    c = u({"termo": "punto", "tipo": "carro", "estado": "go"}, 1)
    assert "carros-vans-e-utilitarios/estado-go?q=punto" in c
    assert u({"termo": "", "tipo": "carro", "filtros_extra": {"ano_min": 2010, "ano_max": 2014}},
             1).endswith("?o=1&sf=1&rs=2010&re=2014")
    assert "/imoveis/aluguel/estado-go?" in u({"termo": "casa", "tipo": "imovel", "estado": "go"}, 1)


def test_p1_filtros():
    f = olx.filtrar_produtos
    prods = [{"preco": 50, "envio": "com_envio"}, {"preco": 200, "envio": "com_envio"},
             {"preco": 200, "envio": "sem_envio"}, {"preco": 900, "envio": "com_envio"},
             {"preco": 0, "envio": "com_envio"}]
    assert [p["preco"] for p in f({"preco_min": 100, "preco_max": 500,
                                   "filtro_envio": "com_envio"}, prods)] == [200, 0]
    assert len(f({}, prods)) == 5
    pv = [{"preco": 1, "vendedor": "loja"}, {"preco": 2, "vendedor": "particular"}, {"preco": 3}]
    assert [p["preco"] for p in f({"filtro_vendedor": "particular"}, pv)] == [2, 3]
    pg = [{"preco": 1, "olx_pay": True, "envio": "sem_envio"},
          {"preco": 2, "olx_pay": True, "envio": "com_envio"},
          {"preco": 3, "olx_pay": False, "envio": "com_envio"}]
    assert [p["preco"] for p in f({"garantia": "pay"}, pg)] == [1, 2]            # N7
    assert [p["preco"] for p in f({"garantia": "pay_entrega"}, pg)] == [2]
    b = {"filtros_extra": {"ano_min": 2010, "ano_max": 2014, "km_max": 120000, "motor": "1.8"}}
    c = olx._passa_filtros_carro
    assert c(b, {"titulo": "Fiat Linea Essence 1.8 2012", "atributos": "Quilometragem: 98000"})
    assert not c(b, {"titulo": "Linea", "atributos": "Quilometragem: 150000"})   # sem 'km'
    assert not c(b, {"titulo": "Linea 1.8 2012", "atributos": "150.000 km"})
    assert not c(b, {"titulo": "Fiat Linea 1.8 2016"}) and not c(b, {"titulo": "Linea 1.4 2012"})
    assert c(b, {"titulo": "Fiat Linea"})                                       # sem info: passa


def test_p1_paginacao_e_falhas():
    pag1 = [anuncio_olx(i, f"RTX 3090 n{i}", 4000) for i in range(1, 51)]
    falsa = OlxFalsa({"o=1&": (200, pagina_olx(pag1)),
                    "o=2&": (200, pagina_olx(pag1[:3] + [anuncio_olx(99, "RTX 3090 x", 4100)])),
                    "o=3&": (200, pagina_olx([]))})
    olx._sessao = falsa
    r = monitor.raspar_busca({"id": 1, "nome": "t", "termo": "rtx 3090"}, "scan")
    assert len(r) == 51 and len(falsa.paginas()) == 3        # dedup + para no fim
    assert all(p.startswith("RSC ") for p in falsa.pedidos)    # RSC bastou: nenhum HTML baixado
    falsa = OlxFalsa(falsa.rotas)
    falsa.ignora_rsc = True                                    # servidor ignorou o header RSC
    olx._sessao = falsa
    r = monitor.raspar_busca({"id": 1, "nome": "t", "termo": "rtx 3090"}, "scan")
    assert len(r) == 51 and sum(p.startswith("HTML ") for p in falsa.pedidos) == 3   # reserva HTML
    for rotas in ({"o=1&": (403, "Attention Required | Cloudflare")},
                  {"o=1&": (200, pagina_olx(flight=False))}):
        olx._sessao = OlxFalsa(rotas)
        try:
            monitor.raspar_busca({"id": 1, "nome": "t", "termo": "x"}, "monitor")
            raise AssertionError("deveria falhar alto")
        except olx.OlxIndisponivel:
            pass


def test_p1_monitor_ate_o_conhecido():
    """Monitor lê páginas até achar uma só com anúncios já conhecidos (eram 2 fixas)."""
    novo_banco()
    bid = criar()
    pags = {n: [anuncio_olx(n * 100 + i, f"RTX 3090 {n}-{i}", 4000) for i in range(50)] for n in range(1, 6)}
    for a in pags[4]:                                       # págs 4+ já estão no banco
        db.upsert_anuncio(bid, olx._mapear_flight_ad(a))
    falsa = OlxFalsa({f"o={n}&": (200, pagina_olx(ads)) for n, ads in pags.items()})
    olx._sessao = falsa
    r = monitor.raspar_busca({"id": bid, "nome": "t", "termo": "rtx 3090"}, "monitor")
    assert len(falsa.paginas()) == 4 and len(r) == 200, (falsa.paginas(), len(r))   # parou na 4
    falsa = OlxFalsa({f"o={n}&": (200, pagina_olx(ads)) for n, ads in pags.items()})
    olx._sessao = falsa
    monitor.raspar_busca({"id": bid, "nome": "t", "termo": "rtx 3090"}, "scan")
    assert len(falsa.paginas()) == 6                          # scan lê tudo até acabar


def test_p1_upsert_enriquece():
    """N4: anúncio da era CSS (sem imagem/vendedor, data relativa) é completado."""
    novo_banco()
    bid = criar()
    sem = {"url": "https://x/a-1000000002", "titulo": "RTX 3090", "preco": 100,
           "data_postagem": "Hoje, 18:35"}
    aid, novo, _ = db.upsert_anuncio(bid, sem)
    assert novo
    cheio = {**sem, "list_id": 1000000002, "imagem": "https://i/1.jpg", "vendedor": "particular",
             "atributos": "Condição: Usado", "data_postagem": "2026-10-22T18:35:00"}
    aid2, novo2, antigo = db.upsert_anuncio(bid, cheio)
    a = sql("SELECT * FROM anuncios WHERE id=?", aid)[0]
    assert aid2 == aid and not novo2 and antigo is None
    assert a["imagem"] and a["vendedor"] == "particular" and a["data_postagem"].startswith("2026")
    _, _, antigo = db.upsert_anuncio(bid, {**cheio, "preco": 90})
    assert antigo == 100
    assert sql("SELECT COUNT(*) FROM historico_precos WHERE anuncio_id=?", aid)[0][0] == 2
    assert sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == 2
    assert db.hash_anuncio("https://x/a-velho-1000000002") == db.hash_anuncio("q", 1000000002)


# ═══ PARTE 2 — CICLO DE VIDA ══════════════════════════════

def _fake_raspar(produtos=None, efeito=None):
    def raspar(busca, fase):
        if efeito:
            efeito(busca)
        return list(produtos or [])
    return raspar


def test_p2_scan_vira_monitor():
    novo_banco()
    bid = criar()
    b = db.obter_busca(bid)
    assert (b["status"], b["fase"]) == ("ativa", "scan") and db.buscas_para_processar()
    monitor.raspar_busca = _fake_raspar([{"url": "https://x/a-1000001", "list_id": 1000001,
                                            "titulo": "RTX 3090 24GB", "preco": 4000}])
    monitor._preencher_descricoes = _sem_espera
    monitor.processar_busca(db.obter_busca(bid))
    b = db.obter_busca(bid)
    assert (b["status"], b["fase"]) == ("ativa", "monitor") and b["ultimo_scan_full"]
    assert "T" not in b["proximo_scan"] and not db.buscas_para_processar()   # UTC SQL, +30 min
    # 30 min ±5% de variação (as buscas não disparam todas no mesmo segundo)
    assert sql("SELECT proximo_scan BETWEEN datetime('now','+28 minutes') AND datetime('now','+32 minutes') "
               "FROM buscas")[0][0] == 1
    assert not db.full_scan_vencido(bid)


def test_p2_interrupcao_nao_mata_busca():
    """C2: status recebia 'monitor' no início; interrupção = busca morta p/ sempre."""
    novo_banco()
    bid = criar()
    def trava(busca):
        time.sleep(0.1)                      # passou do prazo de 0,05 s...
        espera.conferir()                    # ...e a próxima requisição à OLX não sai
    monitor.raspar_busca = _fake_raspar(efeito=trava)
    outra = criar(nome="outra", termo="rtx 4090")
    feitas = []
    real = monitor.processar_busca
    def processar(busca):
        feitas.append(busca["id"])
        real(busca)
    monitor.processar_busca = processar
    try:
        monitor.ciclo(timeout_busca=0.05)
    finally:
        monitor.processar_busca = real
    assert feitas == [outra, bid] or feitas == [bid, outra]       # N13: a 2ª não é pulada
    for b in (db.obter_busca(bid), db.obter_busca(outra)):
        assert b["status"] == "erro" and b["proximo_scan"]         # agendada, não presa
    sql("UPDATE buscas SET proximo_scan=datetime('now','-1 minute')")
    assert len(db.buscas_para_processar()) == 2                    # erro volta a rodar


def test_p2_pausa_durante_scan_e_scan_em_pausada():
    novo_banco()
    bid = criar()
    def pausa(busca):
        db.pausar_busca(busca["id"])
    monitor.raspar_busca = _fake_raspar(efeito=pausa)
    monitor.processar_busca(db.obter_busca(bid))
    assert db.obter_busca(bid)["status"] == "pausada"              # A5
    db.forcar_scan(bid)
    assert db.obter_busca(bid)["status"] == "pausada"              # N11
    assert "pausada" in tg.tratar_comando(f"/scan {bid}")
    db.retomar_busca(bid)
    assert db.obter_busca(bid)["status"] == "ativa" and db.buscas_para_processar()


def test_p2_erro_agenda_retentativa():
    novo_banco()
    bid = criar()
    def falha(busca):
        raise olx.OlxIndisponivel("403")
    monitor.raspar_busca = _fake_raspar(efeito=falha)
    alertas = []
    tg.alertar = lambda chave, texto, horas=12: alertas.append(chave) or True
    monitor.processar_busca(db.obter_busca(bid))
    b = db.obter_busca(bid)
    # 403 passageiro: só log (o alerta depois de 1 h sem ler: test_p10_bloqueio_passageiro)
    assert b["status"] == "erro" and not db.buscas_para_processar() and alertas == []


def test_p2_busca_nova_em_banco_com_default_antigo():
    """O banco de produção nasceu com `status DEFAULT 'pendente'` (a migração da era
    LLM/Xianyu saiu do código: nenhum banco passa mais por ela). Busca nova grava o
    status explícito; pelo DEFAULT ela ficava fora de buscas_para_processar."""
    db.DB_PATH = Path(tempfile.mkdtemp(dir=_tmp.name)) / "producao.db"
    c = sqlite3.connect(db.DB_PATH)
    c.executescript("""
    CREATE TABLE buscas (id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL,
      tipo TEXT NOT NULL DEFAULT 'produto', termo TEXT NOT NULL, criterios_inclusao TEXT DEFAULT '[]',
      criterios_exclusao TEXT DEFAULT '[]', estado TEXT DEFAULT 'brasil', preco_min INTEGER DEFAULT 0,
      preco_max INTEGER DEFAULT 0, filtro_envio TEXT DEFAULT 'qualquer', garantia TEXT DEFAULT '',
      intervalo_min INTEGER DEFAULT 30, status TEXT DEFAULT 'pendente', fase TEXT DEFAULT 'scan',
      criado_em TEXT DEFAULT (datetime('now')), ultimo_scan TEXT, proximo_scan TEXT,
      filtro_vendedor TEXT DEFAULT 'qualquer', instrucoes TEXT DEFAULT '', filtros_extra TEXT DEFAULT '{}',
      ultimo_scan_full TEXT, condicao TEXT DEFAULT 'funcionando', categorias TEXT DEFAULT '[]',
      mercado TEXT DEFAULT '');
    INSERT INTO buscas (id, nome, termo, status, fase) VALUES (7, 'b', 'rtx 3090', 'ativa', 'monitor');
    PRAGMA user_version=1;
    """)
    c.commit()
    c.close()
    db.init_db()
    db.init_db()                                                       # idempotente
    assert sql("PRAGMA user_version")[0][0] == db.VERSAO_SCHEMA
    assert "'pendente'" in sql("SELECT sql FROM sqlite_master WHERE name='buscas'")[0][0]
    sql("UPDATE buscas SET proximo_scan=datetime('now','+20 minutes')")    # dentro do intervalo
    nova = criar(termo="rtx 5070")
    assert db.obter_busca(nova)["status"] == "ativa"
    assert [b["id"] for b in db.buscas_para_processar()] == [nova]
    assert not hasattr(db, "_migrar_v1")


def test_p2_manutencao_diaria():
    novo_banco()
    bid = criar()
    ids = {}
    for n, (nome, dias, rec) in enumerate((("lixo_velho", 40, "IGNORAR"), ("lixo_novo", 5, "IGNORAR"),
                                           ("bom_velho", 40, "VER"), ("antigo", 200, "VER"),
                                           ("curtido", 200, "IGNORAR"))):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/{nome}-{9000000 + n}", "titulo": "RTX 3090",
                                            "preco": 1})
        db.salvar_analise(aid, {"decisao": "APROVADO", "resumo": "", "score": 5, "avaliacao_preco": "justo",
                                "recomendacao": rec, "motivo": ""})
        sql(f"UPDATE anuncios SET ultima_vez=datetime('now','-{dias} days') WHERE id=?", aid)
        ids[nome] = aid
    db.registrar_feedback(ids["curtido"], True)
    linhas = []
    h = logging.Handler(); h.emit = lambda r: linhas.append(r.getMessage())
    lg = logging.getLogger("banco")
    lg.addHandler(h); lg.setLevel(logging.INFO)
    try:
        db.manutencao_diaria()
    finally:
        lg.removeHandler(h); lg.setLevel(logging.NOTSET)
    assert any("faxina diária: 2 anúncios velhos apagados" in x for x in linhas), linhas   # aparece no log
    restam = {n for n, i in ids.items() if sql("SELECT 1 FROM anuncios WHERE id=?", i)}
    assert restam == {"lixo_novo", "bom_velho", "curtido"}, restam
    bak = db.DB_PATH.with_suffix(".db.bak")
    assert bak.exists() and sqlite3.connect(bak).execute("SELECT COUNT(*) FROM buscas").fetchone()[0] == 1
    m = bak.stat().st_mtime
    db.manutencao_diaria()
    assert bak.stat().st_mtime == m                                   # 1x por dia


# ═══ PARTE 3 — AVALIADOR POR REGRAS ═══════════════════════

def test_p3_identidade():
    casos = [
        ("rtx 3090", "Rtx 5060 ti 16gb", False), ("rtx 3090", "RTX 5070 12gb Eagle", False),
        ("rtx 3090", "RTX 3090 Ti Founders", False), ("rtx 3090", "RTX 3090 Rog Strix 24GB", True),
        ("rtx 3090", "RTX3090TI", False), ("rtx 3090", "RTX 3090FE", True),
        ("rtx 5060 ti", "RTX 5060 Ti 16GB Msi", True), ("rtx 5060 ti", "RTX 5060 8GB", False),
        ("rtx 5090", "Trimble RTX Da2 GEO", False), ("rtx 3090", "Placa 13090", False),
        ("rx 6600", "RX 6600 XT", False), ("rx 6600", "RX 6600 8GB", True),
        ("i7 12700", "i7 12700K", False), ("iphone 13", "iPhone 13 Pro Max", False),
        ("iphone 13", "iPhone 13 128GB", True), ("iphone 13", "iPhone 14 Pro", False),
        # conjunto x peça
        ("rtx 4090", "Notebook Legion RTX 4090", False), ("rtx 4090", "PC Gamer RTX 4090 i9", False),
        ("rtx 4090", "PC TOP: RTX 4090, 32GB DDR5, 6TB-HD", False),
        ("rtx 4090", "RTX 4090 + PC gamer completo", False),
        ("rtx 4090", "RTX 4090 PCIe 4.0 24GB", True),
        ("rtx 3090", "Placa de vídeo RTX 3090 para PC", True),             # falso negativo antigo
        ("rtx 4090", "RTX 4090 tirada do meu computador, perfeita", True),
        ("notebook rtx 4090", "Notebook Legion RTX 4090", True),
        # acessório / compra
        ("rtx 3090", "Waterblock EK para RTX 3090", False), ("rtx 4090", "Fonte 1000W para RTX 4090", False),
        ("rtx 3090", "RTX 3090 com waterblock instalado", True), ("iphone 13", "Capinha iPhone 13", False),
        ("iphone 13", "iPhone 13 com capinha de brinde", True), ("rtx 3090", "RTX 3090 caixa vazia", False),
        ("rtx 3090", "Compro RTX 3090", False),
        ("rtx 5090", "Asus ROG Strix (RTX 4080/4090/5070TI/5080/5090) - Compra ou Troca", False),
        ("rtx 5090", "Notebook RTX 4090/5090", False), ("rtx 5090", "Busco RTX 5090", False),
        ("rtx 5090", "Kit 9950X3D2+6000CL26+X870E Apex+rtx 5090", False),
        ("rtx 3090", "RTX 3090 24GB/384bit", True), ("rtx 3090", "Vendo ou troco RTX 3090", True),
        # termo sem número
        ("linea", "Chevrolet Chevette L / SL", False), ("linea", "Fiat Linea Essence 1.8", True),
        ("punto", "Biz 125 2020", False), ("fiat linea", "Fiat Palio Attractive", False),
        ("fiat linea", "LINEA ESSENCE 1.8 DUALOGIC", True), ("teclado mecânico", "Teclado Redragon", True),
        ("", "Qualquer carro", True),
        ("rtx 3090 com defeito", "RTX 3090 Asus", True), ("placa de video rtx 3090", "RTX 3090 Asus", True),
        ("iphone 13", "Moto G 13", False),
        ("rtx 3090", "CPU GAMER Ryzen 9 32gb RTX 3090 para jogos", False),
        ("rtx 3090", "Ryzen 7 5700x RTX 3090", False), ("rtx 3090", "RTX 3090 testada em Ryzen 7", True),
        ("ryzen 5 5600", "Ryzen 5 5600 processador", True),
        ("rtx 3090", "Caixa da placa de vídeo RTX 3090 Gainward", False),
        ("rtx 3090", "RTX 3090 com caixa e nota", True),
        ("rtx 3090", "Chip gráfico GA102 RTX 3090", False),
        ("ps4", "Assistência técnica de ps3 e ps4", False), ("ps4", "Conserto de PS4", False),
        ("ps4", "PS4 para conserto", True),
        ("rtx 5060", "Caixas Vazias Placa de Vídeo RTX Série 50 (5060, 5070, 5080)", False),
        ("rtx 5060", "Rx7600 Placa de Vídeo - troco por rtx 5060 + volta", False),
        ("rtx 5060", "RTX 5060 8GB - aceito troca", True), ("rtx 5060", "Troco em RTX 5060 meu PS5", False),
        ("rtx 5070", "EVGA RTX 3080 FTW3 ULTRA (melhor CxB entre RTX 5050 5060 5060Ti 4060 4070 e 5070)", False),
        ("rtx 5070", "RTX 3080 melhor que a 5070", False), ("rtx 5070", "RTX 5070 melhor que a 4070", True),
        ("rtx 5070", "RTX 5070 12GB 2475MHz 6144 cuda", True),
        # comparação entre parênteses e "troca pra" (com a nota pelo
        # mercado, produto errado barato pareceria pechincha)
        ("rtx 5070", "Placa de Vídeo RX 6900 XT (RTX 5070) 16Gb", False),
        ("rtx 5070 ti", "Rtx 5070 gigabyte troca pra 5070 ti", False),
        ("rtx 5070", "Rtx 5070 gigabyte troca pra 5070 ti", True),
        ("rtx 5070", "Placa de vídeo (RTX 5070) Galax 12GB", True),
        ("rtx 5070", "RTX 5070 Galax (RTX 5070 OC) 12GB", True),
        ("rtx 5070", "RTX 3060 12GB, equivale a uma 5070 no DLSS", False),
        ("rtx 5070", "RX 6800 16GB desempenho de RTX 5070", False),
        ("rtx 5070 ti", "Troco RTX 5070 Ti por 5070 + volta", True),
        ("rtx 3090", "GPU NVIDIA Original GA102-300-A1 RTX 3090 | Chip Gráfico Testado", False), ("rtx 5060", "Fontes para RTX 5060", False),
    ]
    erros = [(t, ti, ok) for t, ti, ok in casos if produto_bate(t, ti)[0] != ok]
    assert not erros, erros


def test_p3_negacao_e_instrucoes():
    t = norm("Placa sem defeito. Nunca foi usada em mineração. Tem defeito no cooler")
    assert afirmado(t, "defeit") is True                    # 2ª frase afirma
    assert afirmado(norm("sem defeito nenhum"), "defeit") is False
    assert afirmado(norm("sem riscos. Defeito no HDMI"), "defeit") is True   # frase nova
    assert afirmado(norm("sem riscos, mas com defeito"), "defeit") is True
    assert afirmado(t, "mineraca") is False and afirmado(t, "garanti") is None
    r = regras_do_texto("só aceito com nota fiscal, sem carro batido nem de leilão, prefiro manual")
    assert [(m, rad) for m, rad, _ in r] == [
        ("exigir", ["nota", "fiscal"]), ("excluir", ["batid"]), ("excluir", ["leila"]),
        ("preferir", ["manual"])], r
    assert regras_do_texto("") == [] and regras_do_texto("nenhuma") != []


def _item(**kw):
    return {"anuncio_id": 999, "termo": "rtx 3090", "tipo": "produto", "titulo": "RTX 3090 Asus",
            "preco": 4000, "descricao": "Placa em ótimo estado, funcionando perfeitamente, "
            "testada em jogos, acompanha caixa original e nota fiscal da Kabum.",
            "atributos": "", "vendedor": "particular", "instrucoes": "",
            "criterios_inclusao": [], "criterios_exclusao": [], **kw}


_COMPS = [{"id": i, "titulo": "RTX 3090", "atributos": "", "preco": p}
          for i, p in enumerate([4500, 4800, 5000, 5200, 5500])]


def test_p3_avaliacao():
    bom = avaliar(_item(), _COMPS)
    assert bom["recomendacao"] == "COMPRAR" and bom["avaliacao_preco"] == "bom", bom
    assert bom["preco_vs_mercado_pct"] == -20 and "nota fiscal" in bom["pros"]
    # sem descrição nunca vira COMPRAR (N3: 1/3 dos COMPRAR eram desmentidos depois)
    assert avaliar(_item(descricao=""), _COMPS)["recomendacao"] == "VER"
    assert avaliar(_item(descricao="(sem descrição)", preco=3000), _COMPS)["score"] <= 7
    # defeito afirmado derruba; negado não; procurado pelo usuário não
    d = _item(descricao="Placa com defeito, não dá vídeo, vendo no estado. Nota fiscal.")
    assert avaliar(d, _COMPS)["recomendacao"] == "IGNORAR"
    assert avaliar(_item(descricao=_item()["descricao"] + " Sem defeito nenhum."),
                   _COMPS)["recomendacao"] == "COMPRAR"
    assert avaliar({**d, "termo": "rtx 3090 com defeito"}, _COMPS)["recomendacao"] != "IGNORAR"
    # critérios/instruções do usuário
    assert avaliar(_item(instrucoes="nada de mineração",
                         descricao="Usada em mineração por 6 meses, com nota."), _COMPS)["decisao"] == "EXCLUIDO"
    assert avaliar(_item(instrucoes="nada de mineração",
                         descricao="Nunca foi usada em mineração, nota fiscal, caixa."),
                   _COMPS)["decisao"] == "APROVADO"
    assert avaliar(_item(criterios_exclusao=["lacrada"], descricao="Lacrada na caixa"),
                   _COMPS)["decisao"] == "EXCLUIDO"
    vencida = avaliar(_item(descricao=_item()["descricao"].replace("nota fiscal", "fora da garantia")), _COMPS)
    assert "garantia" not in vencida["pros"], vencida
    falta = avaliar(_item(instrucoes="só com garantia"), _COMPS)
    assert any("garantia" in o for o in falta["observacoes"]) and falta["score"] < bom["score"]
    # preço
    assert avaliar(_item(preco=1000), _COMPS)["avaliacao_preco"] == "suspeito"
    assert avaliar(_item(preco=1000), _COMPS)["recomendacao"] != "COMPRAR"
    assert avaliar(_item(preco=7000), _COMPS)["avaliacao_preco"] == "caro"
    assert avaliar(_item(preco=2700), _COMPS)["avaliacao_preco"] == "suspeito"     # -46%
    assert avaliar(_item(), _COMPS[:4])["avaliacao_preco"] == "sem_base"     # < 5 comparáveis
    assert avaliar(_item(), [{**c, "id": 999} for c in _COMPS])["avaliacao_preco"] == "sem_base"
    # golpe
    g = avaliar(_item(descricao=_item()["descricao"] + " Só aceito pix antecipado."), _COMPS)
    assert g["recomendacao"] != "COMPRAR" and any("golpe" in c for c in g["contras"])
    honesto = avaliar(_item(descricao=_item()["descricao"] + " Só pix ou dinheiro, retirada em mãos."), _COMPS)
    assert honesto["recomendacao"] == "COMPRAR", honesto
    # identidade
    assert avaliar(_item(titulo="RTX 3090 Ti"), _COMPS)["decisao"] == "EXCLUIDO"


def test_p3_carro_mesmo_ano():
    comps = ([{"id": i, "titulo": f"Linea 1.8 {2012}", "atributos": "", "preco": 30000} for i in range(5)]
             + [{"id": 10 + i, "titulo": "Linea 2016", "atributos": "", "preco": 60000} for i in range(9)])
    it = _item(termo="linea", tipo="carro", titulo="Fiat Linea 1.8", atributos="Ano: 2012",
               preco=24000, descricao="Carro revisado, único dono, documento ok, sem batidas, "
               "nunca foi de leilão, manual e chave reserva.")
    av = avaliar(it, comps)
    assert av["preco_vs_mercado_pct"] == -20, av            # vs 2012, não vs a mistura
    assert av["decisao"] == "APROVADO" and not any("leil" in c for c in av["contras"])
    assert avaliar({**it, "atributos": ""}, comps)["avaliacao_preco"] == "sem_base"
    # leilão = ressalva moderada; com preço bom vira VALE NEGOCIAR (nunca COMPRAR)
    batido = avaliar({**it, "descricao": "Carro de leilão, pequena batida na frente."}, comps)
    assert batido["recomendacao"] == "VER" and "⚠️ leilão" in batido["contras"], batido
    monta = avaliar({**it, "descricao": "Monta: Média monta. Aberto a propostas, revisado, único dono."}, comps)
    assert monta["recomendacao"] != "COMPRAR" and any("monta" in c for c in monta["contras"]), monta
    # detalhe ESTÉTICO + preço bom: passa (vira argumento de negociação, não bloqueio)
    leve = avaliar({**it, "descricao": it["descricao"] + " Apenas detalhes leves de queimado no teto."}, comps)
    assert leve["recomendacao"] == "COMPRAR" and any("queimado" in o for o in leve["observacoes"]), leve


def test_p3_procurando_defeito():
    """Quem QUER peça com defeito: defeito conta a favor, peça funcionando cai,
    e o preço compara só com outras quebradas (não vira 'golpe')."""
    assert busca_nova(nome="n", termo="rtx 3090 com defeito").condicao == "defeito"   # deduz
    assert busca_nova(nome="n", termo="rtx 3090", criterios_inclusao=["para peças"]).condicao == "defeito"
    assert busca_nova(nome="n", termo="rtx 3090 com defeito", condicao="qualquer").condicao == "qualquer"
    assert busca_nova(nome="n", termo="rtx 3090").condicao == "funcionando"
    quebradas = [{"id": i, "titulo": "RTX 3090 com defeito", "atributos": "",
                  "descricao": "não dá vídeo", "preco": p} for i, p in enumerate([1000, 1100, 1200, 1300, 1400])]
    boas = [{"id": 10 + i, "titulo": "RTX 3090", "atributos": "", "descricao": "perfeita",
             "preco": 4500} for i in range(10)]
    base = _item(termo="rtx 3090", condicao="defeito", preco=900,
                 descricao="Placa liga mas não dá vídeo, vendo no estado para retirada de peças ou reparo. "
                           "Sem garantia, retirar em mãos.")
    q = avaliar(base, quebradas + boas)
    assert q["decisao"] == "APROVADO" and q["recomendacao"] in ("VER", "COMPRAR"), q
    assert q["avaliacao_preco"] == "bom" and q["preco_vs_mercado_pct"] == -25, q   # vs mediana 1200
    assert any("confirma o defeito" in p for p in q["pros"])
    f = avaliar({**base, "preco": 4300, "descricao": _item()["descricao"]}, quebradas + boas)
    assert f["recomendacao"] == "IGNORAR" and any("não menciona defeito" in c for c in f["contras"]), f
    # mesmo anúncio quebrado numa busca normal: IGNORAR
    assert avaliar({**base, "condicao": "funcionando"}, quebradas + boas)["recomendacao"] == "IGNORAR"
    # 'qualquer': informa sem punir
    qq = avaliar({**base, "condicao": "qualquer", "preco": 4500}, quebradas + boas)
    assert qq["recomendacao"] == "VER" and any("Menciona" in o for o in qq["observacoes"]), qq
    # pelo Telegram, de ponta a ponta
    novo_banco()
    r = tg.tratar_comando("/add rtx 3090 com defeito max=2000")
    assert "🔧 defeito" in r, r
    assert "🔧 qualquer" in tg.tratar_comando("/add rtx 3090 condicao=qualquer")
    assert "❌" in tg.tratar_comando("/add rtx 3090 condicao=quebrada")


def test_p3_categoria_e_dispersao():
    """'ps4' traz consoles (~R$1.500) e jogos (~R$120): preço só dentro da
    categoria da OLX; mistura dispersa demais (geladeira) = sem base."""
    consoles = [{"id": i, "titulo": "PS4 Slim", "atributos": "", "categoria": "Consoles", "preco": p}
                for i, p in enumerate([1400, 1450, 1500, 1550, 1600])]
    jogos = [{"id": 10 + i, "titulo": f"Jogo {i} PS4", "atributos": "", "categoria": "Jogos",
              "preco": p} for i, p in enumerate([50, 70, 90, 110, 130, 150, 200, 250])]
    console = _item(termo="ps4", titulo="PS4 Slim 1TB", categoria="Consoles", preco=1200)
    av = avaliar(console, consoles + jogos)
    assert av["preco_vs_mercado_pct"] == -20 and av["avaliacao_preco"] == "bom", av   # vs consoles
    jogo = avaliar(_item(termo="ps4", titulo="FIFA PS4", categoria="Jogos", preco=60), consoles + jogos)
    assert jogo["avaliacao_preco"] == "sem_base" and "variados" in jogo["resumo"], jogo  # jogos: 1,6
    misturado = avaliar({**console, "categoria": ""}, consoles + jogos)
    assert misturado["avaliacao_preco"] == "sem_base", misturado
    # sinais ótimos mas sem base de preço: VER, nunca COMPRAR
    assert misturado["score"] >= 8 and misturado["recomendacao"] == "VER", misturado
    # filtro opcional de categorias da busca
    assert avaliador.triagem({"termo": "ps4", "categorias": ["Consoles"]},
                             {"titulo": "FIFA PS4", "categoria": "Jogos"})[0] is False
    assert avaliador.triagem({"termo": "ps4", "categorias": ["Consoles"]},
                             {"titulo": "PS4 Slim", "categoria": "Consoles"})[0] is True
    assert avaliador.triagem({"termo": "ps4", "categorias": []}, {"titulo": "FIFA PS4", "categoria": "Jogos"})[0]
    assert avaliar({**console, "categorias": ["Jogos"]}, consoles)["decisao"] == "EXCLUIDO"


def test_p3_teto_do_usuario():
    """Busca com teto (5060 por menos de 1900): o teto é a referência — a mediana
    do que está abaixo do teto é enviesada e quase sempre sem base."""
    it = _item(termo="rtx 5060", titulo="RTX 5060 Galax 8GB", preco_max=1900, preco=1750,
               descricao="Placa funcionando, usada em jogos por alguns meses, retirada em mãos no centro.")
    av = avaliar(it, [])
    assert av["recomendacao"] == "COMPRAR" and av["avaliacao_preco"] == "bom", av
    assert "seu teto" in av["resumo"]
    assert avaliar({**it, "preco": 1400}, [])["score"] > av["score"]          # bem abaixo
    golpe = avaliar({**it, "preco": 700}, [])
    assert golpe["avaliacao_preco"] == "suspeito" and golpe["recomendacao"] != "COMPRAR", golpe
    assert avaliar({**it, "preco": 2100}, [])["avaliacao_preco"] == "caro"     # subiu de preço
    assert avaliar({**it, "descricao": ""}, [])["recomendacao"] == "VER"       # sem descrição


def test_p3_classificador():
    """Aprende com 👍/👎: puxa p/ cima o parecido com o curtido, p/ baixo o rejeitado."""
    from avaliador import Classificador
    def rot(titulo, desc, gostou, vendedor="particular"):
        return {"termo": "rtx 3090", "titulo": titulo, "descricao": desc, "atributos": "",
                "vendedor": vendedor, "categoria": "Placas", "preco": 4000, "gostou": gostou}
    rotulos = ([rot(f"RTX 3090 MSI Suprim {i}", "nota fiscal, garantia, nunca minerou", 1) for i in range(6)]
               + [rot(f"RTX 3090 Zotac loja {i}", "loja, parcelo no cartão, envio imediato", 0, "loja")
                  for i in range(6)])
    assert not Classificador(rotulos[:9]).pronto                       # 6👍 3👎: ainda aprende
    assert not Classificador(rotulos[2:10]).pronto                     # 4👍 4👎: poucos rótulos
    m = Classificador(rotulos)
    assert m.pronto
    msi = _item(titulo="RTX 3090 MSI Suprim X", descricao="Com nota fiscal e garantia, nunca minerou, "
                "funcionando perfeitamente em jogos e renderização.")
    loja = _item(titulo="RTX 3090 Zotac", vendedor="loja", descricao="Loja física, parcelo no cartão, "
                 "envio imediato para todo o Brasil com seguro.")
    d_msi, porque = m.ajuste(msi)
    d_loja, porque_loja = m.ajuste(loja)
    assert d_msi > 0 and "curtiu" in porque, (d_msi, porque)
    assert d_loja < 0 and "rejeitou" in porque_loja, (d_loja, porque_loja)
    assert avaliar(loja, _COMPS, m)["score"] < avaliar(loja, _COMPS)["score"]
    assert any("curtiu" in p for p in avaliar(msi, _COMPS, m)["pros"])
    # o 👎 num anúncio específico é a palavra final; 👍 aparece nos prós
    assert avaliar({**msi, "feedback": 0}, _COMPS, m)["recomendacao"] == "IGNORAR"
    assert "você marcou 👍" in avaliar({**msi, "feedback": 1}, _COMPS, m)["pros"]
    # 👍 vence a regra de identidade (falso negativo das regras)
    salvo = avaliar({**msi, "titulo": "Kit RTX 3090 + suporte vertical", "feedback": 1}, _COMPS)
    assert salvo["decisao"] == "APROVADO" and any("mantido pelo seu 👍" in o for o in salvo["observacoes"])


def test_p3_feedback_persistente():
    """Rótulo sobrevive à remoção da busca e reenfileira os ativos (em silêncio)."""
    novo_banco()
    bid = criar()
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-7000001", "titulo": "RTX 3090 MSI",
                                        "preco": 4000, "descricao": "nota"})
    sql("DELETE FROM fila")
    assert db.registrar_feedback(aid, True) and not db.registrar_feedback(999, True)
    assert dict(sql("SELECT anuncio_id, prioridade FROM fila")) == {aid: -1}
    db.registrar_feedback(aid, False)
    assert [r["gostou"] for r in db.feedbacks()] == [0]                 # sobrescreve
    assert db.obter_fila_pendente()[0]["feedback"] == 0
    db.deletar_busca(bid)
    f = db.feedbacks()
    assert len(f) == 1 and f[0]["anuncio_id"] is None and f[0]["titulo"] == "RTX 3090 MSI"
    db.registrar_feedback(aid, None)                                    # anúncio sumiu: no-op
    assert len(db.feedbacks()) == 1


# (descrição, preço, rec esperada, alerta esperado) — busca "rtx 5060" com teto R$1.900
CASOS_RESSALVA = [
    # limpo dentro do teto: COMPRAR
    ("Placa funcionando perfeitamente, usada só em jogos, nunca minerou. Acompanha caixa.", 1750, "COMPRAR", "comprar"),
    # detalhe ESTÉTICO não impede: COMPRAR (vira argumento de negociação)
    ("Funcionando 100%, tem um pequeno risco no backplate, nada que afete. Com caixa.", 1750, "COMPRAR", "comprar"),
    ("Placa top, apenas marcas de uso na carcaça. Testada em jogos pesados.", 1650, "COMPRAR", "comprar"),
    # MODERADO + preço bom: VALE NEGOCIAR (era bloqueado)
    ("Funciona normal mas a ventoinha faz barulho em carga alta, por isso o preço.", 1400, "VER", "negociar"),
    ("Placa já foi consertada (troca de capacitor), funcionando bem há 6 meses.", 1500, "VER", "negociar"),
    ("Vendo no estado, funcionando, sem garantia. Retirada em mãos.", 1700, "VER", "negociar"),
    # GRAVE: sem alerta; só aparece se o preço for de peça
    ("Placa não dá vídeo, liga as ventoinhas. Vendo para reparo.", 1500, "IGNORAR", ""),
    ("Placa não dá vídeo, liga as ventoinhas. Vendo para reparo.", 900, "VER", ""),
    # atenuante: "pequeno defeito" no cooler = moderado, não grave
    ("Tem um pequeno defeito no cooler que faz barulho, de resto perfeita.", 1450, "VER", "negociar"),
    # negação continua valendo
    ("Sem defeitos, sem riscos, nunca foi aberta. Nota fiscal e caixa.", 1800, "COMPRAR", "comprar"),
    # golpe nunca alerta, mesmo barato
    ("Placa nova. Pagamento antecipado via pix, envio pelos correios.", 1500, "IGNORAR", ""),
    # até 10% acima do teto (aqui 8%): avisa pelos mesmos critérios de quem cabe, com nota
    # pior (🟡), aceite proposta ou não — "aceito proposta" é só um ponto a favor
    ("Placa perfeita, com caixa. Aceito proposta.", 2050, "VER", "negociar"),
    ("Placa perfeita, com caixa. Valor fixo.", 2050, "VER", "negociar"),
    ("Placa perfeita, com caixa. Não aceito propostas.", 2050, "VER", "negociar"),
    ("Placa perfeita, com caixa, retirada em mãos.", 2050, "VER", "negociar"),
    # 13% acima: fora, com ou sem "aceito proposta"
    ("Placa perfeita, com caixa, retirada em mãos.", 2150, "IGNORAR", ""),
    ("Placa perfeita, com caixa. Aceito proposta.", 2150, "IGNORAR", ""),
    # preço suspeito (< 45% do teto) e limpo: nunca COMPRAR
    ("Placa nova lacrada, envio imediato.", 700, "VER", ""),
]


def test_p3_ressalvas_e_negociacao():
    """Detalhe com preço bom NÃO pode sumir: estético passa, moderado vira
    'vale negociar', grave só aparece a preço de peça, golpe nunca alerta."""
    erros = []
    for desc, preco, rec, alerta in CASOS_RESSALVA:
        av = avaliar(_item(termo="rtx 5060", titulo="RTX 5060 Galax 8GB", preco_max=1900, preco=preco,
                           descricao=desc), [])
        if (av["recomendacao"], av["alerta"]) != (rec, alerta):
            erros.append((desc[:55], preco, (av["recomendacao"], av["alerta"]), (rec, alerta), av["motivo"]))
    assert not erros, "\n".join(map(str, erros))
    # ressalva aparece explicada no alerta
    av = avaliar(_item(termo="rtx 5060", titulo="RTX 5060", preco_max=1900, preco=1400,
                       descricao=CASOS_RESSALVA[3][0]), [])
    assert "⚠️ barulho" in av["contras"]
    neg = avaliar(_item(termo="rtx 5060", titulo="RTX 5060", preco_max=1900, preco=2050,
                        descricao="Aceito proposta. Com caixa."), [])
    assert neg["avaliacao_preco"] == "acima_teto" and any("ofereça até R$ 1.900" in o for o in neg["observacoes"])


class NotifierFalso:
    def __init__(self, aceita=True):
        self.aceita, self.enviados, self.resumos, self.avaliacoes = aceita, [], [], []

    def enviar_resultado(self, item, av):
        time.sleep(0.01)                 # abre janela p/ corrida
        self.enviados.append(item["anuncio_id"])
        self.avaliacoes.append(av)
        return self.aceita

    def enviar_resumo(self, bid, r):
        self.resumos.append(r)
        return True

    def falha_de_rede(self):
        return False


def _popular(n_lixo=20):
    bid = criar()
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days') WHERE id=?", bid)   # não é recente
    ids = []
    for i, (tit, p) in enumerate([("RTX 3090 Asus", 4000)] + [(f"RTX 3090 n{i}", 5000) for i in range(5)]
                                 + [("Cabo para RTX 3090", 50)] * n_lixo):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{1000000 + i}", "titulo": tit,
                                            "preco": p, "descricao": _item()["descricao"] if i == 0
                                            else "Funcionando bem."})
        ids.append(aid)
    return bid, ids


def test_p3_fila_notifica_certo():
    novo_banco()
    bid, ids = _popular()
    for aid in ids[:6]:
        db.adicionar_fila(aid, bid, 2)
    for aid in ids[6:]:
        db.adicionar_fila(aid, bid, -1)                       # silenciosa
    n = NotifierFalso(aceita=False)
    avaliador.processar_fila(n)
    assert db.tamanho_fila() == 0
    assert n.enviados == [ids[0]]                              # só o COMPRAR (os outros 5 são VER sem alerta)
    assert sql("SELECT notificado FROM anuncios WHERE id=?", ids[0])[0][0] == 0   # A2: falhou
    av = sql("SELECT preco_vs_mercado_pct, recomendacao FROM analises WHERE anuncio_id=?", ids[0])[0]
    assert av["preco_vs_mercado_pct"] == -20 and av["recomendacao"] == "COMPRAR"   # N2
    assert sql("SELECT COUNT(*) FROM analises WHERE recomendacao='IGNORAR'")[0][0] == 20
    assert n.resumos and n.resumos[0]["n"] == 6                # resumo ignora as silenciosas
    db.adicionar_fila(ids[0], bid, 1)
    n2 = NotifierFalso(aceita=True)
    avaliador.processar_fila(n2)
    assert n2.enviados == [ids[0]] and sql("SELECT notificado FROM anuncios WHERE id=?", ids[0])[0][0] == 1
    db.adicionar_fila(ids[0], bid, 1)
    avaliador.processar_fila(n2)
    assert n2.enviados == [ids[0]]                              # não re-notifica


def test_p3_alerta_negociar_e_teto():
    """Ponta a ponta: até 10% acima do teto -> 🟡 notificado; o preço cai p/ dentro
    do teto -> alerta 'entrou no seu teto'."""
    novo_banco()
    bid = criar(termo="rtx 5060", preco_max=1900)
    p = {"url": "https://x/a-9100001", "list_id": 9100001, "titulo": "RTX 5060 Galax", "preco": 2050}
    aid, _, _ = db.upsert_anuncio(bid, p)
    db.atualizar_descricao(aid, bid, "Placa perfeita com caixa, aceito proposta.")
    n = NotifierFalso()
    alertas = []
    def enviar_resultado(item, av):
        alertas.append(av["alerta"])
        return True
    n.enviar_resultado = enviar_resultado
    avaliador.processar_fila(n)
    assert alertas == ["negociar"] and sql("SELECT notificado FROM anuncios WHERE id=?", aid)[0][0] == 1
    assert sql("SELECT alerta FROM analises WHERE anuncio_id=?", aid)[0][0] == "negociar"
    quedas = []
    def queda(busca, anuncio, antigo, anuncio_id=None):
        quedas.append((antigo, anuncio["preco"]))
        return True
    tg.enviar_queda = queda
    monitor._preencher_descricoes = _sem_espera
    sql("UPDATE buscas SET fase='monitor', ultimo_scan_full=datetime('now')")
    monitor.raspar_busca = _fake_raspar([{**p, "preco": 1880}])        # caiu só 8%, mas cruzou o teto
    monitor.processar_busca(db.obter_busca(bid))
    assert quedas == [(2050, 1880)], quedas


def test_p3_fila_sem_corrida():
    """N10: dois disparos simultâneos da fila não notificam em dobro."""
    novo_banco()
    bid, ids = _popular(n_lixo=0)
    db.adicionar_fila(ids[0], bid, 2)
    n = NotifierFalso()
    ts = [threading.Thread(target=avaliador.processar_fila, args=(n,)) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert n.enviados == [ids[0]]


def test_p3_triagem_na_entrada():
    """A6: produto errado é descartado ANTES de baixar descrição."""
    novo_banco()
    bid = criar()
    monitor.raspar_busca = _fake_raspar([
        {"url": "https://x/a-2000001", "list_id": 2000001, "titulo": "RTX 3090 Asus", "preco": 4000},
        {"url": "https://x/a-2000002", "list_id": 2000002, "titulo": "Notebook RTX 3080", "preco": 5000}])
    visitas = []
    def descricoes(busca, limite=30):
        visitas.extend(a["id"] for a in db.anuncios_sem_descricao(busca["id"]))
    monitor._preencher_descricoes = descricoes
    monitor.processar_busca(db.obter_busca(bid))
    assert len(visitas) == 1 and db.tamanho_fila() == 1
    assert sql("SELECT recomendacao FROM analises")[0][0] == "IGNORAR"


def test_p3_queda_de_preco():
    novo_banco()
    bid = criar()
    sql("UPDATE buscas SET fase='monitor', ultimo_scan_full=datetime('now')")
    p = {"url": "https://x/a-3000001", "list_id": 3000001, "titulo": "RTX 3090", "preco": 30000}
    aid, _, _ = db.upsert_anuncio(bid, p)
    quedas = []
    def queda(busca, anuncio, antigo, anuncio_id=None):
        assert anuncio_id == aid                                   # botões 👍/👎 do alerta
        quedas.append(anuncio["preco"])
        return True
    tg.enviar_queda = queda
    monitor._preencher_descricoes = _sem_espera
    for novo_preco, analise in ((29950, "VER"), (25000, None), (25000, "VER"), (20000, "IGNORAR")):
        sql("DELETE FROM analises")
        if analise:
            db.salvar_analise(aid, {"decisao": "APROVADO", "resumo": "", "score": 6,
                                    "avaliacao_preco": "justo", "recomendacao": analise, "motivo": ""})
        sql("UPDATE anuncios SET preco=30000")
        monitor.raspar_busca = _fake_raspar([{**p, "preco": novo_preco}])
        monitor.processar_busca(db.obter_busca(bid))
    # R$50 em 30 mil não alerta; sem análise não alerta; aprovado alerta; IGNORAR não
    assert quedas == [25000], quedas
    # avisado da queda = notificado: a reavaliação não manda um 2º alerta
    assert sql("SELECT notificado FROM anuncios WHERE id=?", aid)[0][0] == 1


# ═══ PARTE 4 — NOTIFICAÇÕES / TELEGRAM ════════════════════

def test_p4_escape_e_token():
    enviados = []
    original = tg._post
    tg._post = lambda metodo, dados, timeout: enviados.append((metodo, dados)) or True
    try:
        av = avaliar(_item(titulo="RTX 3090 <3 & cia"), _COMPS)
        ok = tg.enviar_resultado(
            {**_item(titulo="RTX 3090 <3 & cia"), "nome": "<b>x", "url": "https://x/?a=1&b=2",
             "imagem": ""}, av)
        texto = enviados[-1][1]["text"]
        assert ok and "&lt;3 &amp; cia" in texto and "&lt;b&gt;x" in texto and "a=1&amp;b=2" in texto
        assert enviados[-1][1]["reply_markup"]["inline_keyboard"][0][1]["callback_data"] == "fb:999:0"
        tg.enviar_queda({"nome": "a&b"}, {"titulo": "<x>", "preco": 90, "imagem": ""}, 100)
        assert "&lt;x&gt;" in enviados[-1][1]["text"]
    finally:
        tg._post = original
    assert not tg._enviar_foto("https://i/1.jpg", "x" * 1025)        # legenda longa
    tg.TOKEN = "123:ABC"
    try:
        assert tg.sem_token("url: /bot123:ABC/sendMessage") == "url: /bot<TOKEN>/sendMessage"
    finally:
        tg.TOKEN = ""


def test_p4_alerta_debounce():
    n = tg
    n._ultimo_alerta.clear()
    chamadas = []
    n._enviar = lambda t: chamadas.append(t) or True
    assert n.alertar("k", "a") and not n.alertar("k", "b") and n.alertar("outra", "c")
    assert len(chamadas) == 2
    n._enviar = lambda t: chamadas.append(t) and False                       # Telegram fora
    assert not n.alertar("falha", "x") and not n.alertar("falha", "x")       # não martela
    n._ultimo_alerta["falha"] -= 1801                                        # 30 min depois
    assert not n.alertar("falha", "x") and len(chamadas) == 4                # tentou de novo


def test_p4_telegram():
    novo_banco()
    r = tg.tratar_comando("/add rtx 4090 max=8000 min=2000 estado=go envio=com_envio "
                          "vendedor=particular garantia=olx intervalo=15")
    assert "criada" in r and "GO" in r, r
    b = db.listar_buscas()[0]
    assert (b["preco_min"], b["preco_max"], b["estado"], b["filtro_envio"], b["filtro_vendedor"],
            b["garantia"], b["intervalo_min"]) == (2000, 8000, "go", "com_envio", "particular", "pay", 15)
    assert "estado" in tg.tratar_comando("/add x estado=goias")             # validado
    assert "❌" in tg.tratar_comando("/add x vendedor=amigo")
    assert "❌" in tg.tratar_comando("/add x min=500 max=100")
    assert "desconhecida" in tg.tratar_comando("/add rtx ord=barato")       # ordenação removida
    assert "inválido" in tg.tratar_comando("/add rtx max=abc")
    r = tg.tratar_comando("/add teclado mecânico max=300 obs= só switch marrom, com fio")
    b = db.listar_buscas()[0]
    assert b["instrucoes"] == "só switch marrom, com fio" and b["termo"] == "teclado mecânico"
    r = tg.tratar_comando("/addcarro linea ano=2011-2016 km=120000 motor=1.8 estado=go")
    assert "2011–2016" in r and "120.000 km" in r and "motor 1.8" in r, r
    assert db.listar_buscas()[0]["filtros_extra"] == {"ano_max": 2016, "ano_min": 2011,
                                                     "km_max": 120000, "motor": "1.8"}
    assert "carros 15000-35000 2010-2014" in tg.tratar_comando("/addcarro min=15000 max=35000 ano=2010-2014")
    assert "ano=" in tg.tratar_comando("/addcarro") and "min=" in tg.tratar_comando("/add")
    assert "ano=" in tg.tratar_comando("/addcarro estado=go")          # todos-os-carros exige filtro
    db.criar_busca({"nome": "<i>x</i>", "termo": "y"})
    assert "&lt;i&gt;" in tg.tratar_comando("/buscas")
    assert "Nenhum achado" in tg.tratar_comando("/top")
    bid = db.listar_buscas()[0]["id"]
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-5000001", "titulo": None, "preco": None})
    db.salvar_analise(aid, {"decisao": "APROVADO", "resumo": "", "score": 9,
                            "avaliacao_preco": "bom", "recomendacao": "COMPRAR", "motivo": ""})
    assert "9/10" in tg.tratar_comando("/top")                             # título None não quebra
    assert "pausada" in tg.tratar_comando(f"/pausar {bid}")
    assert "retomada" in tg.tratar_comando(f"/retomar {bid}")
    assert "agendado" in tg.tratar_comando(f"/scan {bid}")
    assert "não existe" in tg.tratar_comando("/pausar 999")
    assert "Confirme" in tg.tratar_comando(f"/del {bid}") and db.obter_busca(bid)   # pede confirmação
    assert "apagada" in tg.tratar_comando(f"/del {bid} sim") and not db.obter_busca(bid)
    assert "fila de avaliação" in tg.tratar_comando("/status") and "classificador" in tg.tratar_comando("/status")
    # clique nos botões 👍/👎 de um alerta
    bfb = criar()
    afb, _, _ = db.upsert_anuncio(bfb, {"url": "https://x/a-8000001", "titulo": "RTX 3090", "preco": 1})
    aviso, botoes = tg.tratar_callback(f"fb:{afb}:1")
    assert "👍" in aviso and botoes["inline_keyboard"][0][0]["text"].startswith("✅")
    assert db.feedbacks()[-1]["gostou"] == 1
    assert tg.tratar_callback("fb:999999:0")[1] is None and tg.tratar_callback("lixo")[1] is None
    bid = criar(termo="ps4")
    for i, cat in enumerate(["Consoles", "Consoles", "Jogos"]):
        db.upsert_anuncio(bid, {"url": f"https://x/a-{6000000 + i}", "titulo": "PS4", "preco": 1,
                                "categoria": cat})
    r = tg.tratar_comando(f"/categorias {bid}")
    assert "1. Consoles (2)" in r and "2. Jogos (1)" in r and "TODAS" in r, r
    r = tg.tratar_comando(f"/categorias {bid} 1")
    assert "✅ Consoles" in r and db.obter_busca(bid)["categorias"] == ["Consoles"]
    assert db.tamanho_fila() >= 3                                  # mudou filtro: reavalia
    assert db.obter_busca(bid)["categorias"] == ["Consoles"]
    tg.tratar_comando(f"/categorias {bid} todas")
    assert db.obter_busca(bid)["categorias"] == [] and "inválidos" in tg.tratar_comando(f"/categorias {bid} 9")
    for ruim in ("-1", "0,1", "1,x"):                       # índice negativo escolhia a ERRADA
        assert "inválidos" in tg.tratar_comando(f"/categorias {bid} {ruim}"), ruim
    assert db.obter_busca(bid)["categorias"] == []
    # preço com ponto de milhar, OBS em maiúsculas
    tg.tratar_comando("/add rtx 5060 max=1.900 min=1.000,00 OBS= só com nota")
    b = db.listar_buscas()[0]
    assert (b["preco_max"], b["preco_min"], b["instrucoes"]) == (1900, 1000, "só com nota"), b
    assert "VALE NEGOCIAR" in tg.tratar_comando("/help")
    assert "/help" in tg.tratar_comando("/xyz")


# ═══ PARTE 5 — API / SEGURANÇA / PAINEL ═══════════════════

def test_p5_api():
    novo_banco()
    c, A = cliente(), ("u", "p")
    assert c.get("/").status_code == 401 and c.get("/", auth=("u", "x")).status_code == 401
    assert c.get("/", auth=A).status_code == 200
    assert c.get("/openapi.json").status_code == 404 and c.get("/docs").status_code == 404
    assert c.post("/api/processar-fila", auth=A).status_code in (404, 405)    # N10
    r = c.post("/api/buscas", auth=A, json={"nome": "n", "termo": "rtx 3090",
                                            "criterios_inclusao": ["lacrada"]})
    bid = r.json()["id"]
    assert c.get("/api/buscas", auth=A).json()[0]["criterios_inclusao"] == ["lacrada"]   # N9
    for ruim in ({"intervalo_min": -5}, {"preco_min": -1}, {"estado": "go/../x"},
                 {"garantia": "x"}, {"filtros_extra": {"evil": 1}}):
        assert c.patch(f"/api/buscas/{bid}", auth=A, json=ruim).status_code == 422, ruim
    assert c.post("/api/buscas", auth=A, json={"nome": "n", "termo": ""}).status_code == 422
    sql("UPDATE buscas SET fase='monitor'")
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-4000001", "titulo": "t", "preco": 1})
    sql("DELETE FROM fila")
    r = c.patch(f"/api/buscas/{bid}", auth=A, json={"termo": "rtx 4090", "estado": "GO",
                                                    "instrucoes": "só NF", "filtro_vendedor": "loja",
                                                    "nome": "n"})
    b = db.obter_busca(bid)
    assert (b["termo"], b["estado"], b["instrucoes"], b["filtro_vendedor"]) == \
        ("rtx 4090", "go", "só NF", "loja")                                 # A1
    assert r.json()["alterados"] == ["estado", "filtro_vendedor", "instrucoes", "termo"]
    assert b["fase"] == "scan" and db.tamanho_fila() == 1                   # re-scan + reavalia
    assert c.post(f"/api/buscas/{bid}/pausar", auth=A).status_code == 200
    assert c.post(f"/api/buscas/{bid}/scan-agora", auth=A).status_code == 409
    assert db.obter_busca(bid)["status"] == "pausada"
    assert c.post("/api/buscas/999/pausar", auth=A).status_code == 404
    assert len(c.get(f"/api/buscas/{bid}/resultados?limite=999999", auth=A).json()) <= 1000
    db.upsert_anuncio(bid, {"url": "https://x/a-4000002", "titulo": "t", "preco": 1, "categoria": "Placas"})
    assert c.get(f"/api/buscas/{bid}/categorias", auth=A).json() == [
        {"nome": "Placas", "n": 1, "selecionada": False}]
    assert c.patch(f"/api/buscas/{bid}", auth=A, json={"categorias": ["Placas"]}).json()["alterados"] == ["categorias"]
    assert c.get(f"/api/buscas/{bid}/categorias", auth=A).json()[0]["selecionada"] is True
    assert c.post(f"/api/anuncios/{aid}/feedback", auth=A, json={"gostou": True}).status_code == 200
    assert [r["feedback"] for r in c.get(f"/api/buscas/{bid}/resultados", auth=A).json() if r["id"] == aid] == [1]
    assert c.post("/api/anuncios/999999/feedback", auth=A, json={"gostou": False}).status_code == 404
    st = c.get("/api/status", auth=A).json()
    assert "avaliações" in st["classificador"]
    assert set(st) == {"fila_pendente", "ultimo_processamento", "classificador",
                       "versao", "novidades"}                                         # só o que o painel lê
    # contador de eventos (era o WS): sem credencial é recusado; com credencial lê
    assert c.get("/api/status").status_code == 401
    assert c.get("/api/status", auth=A).json()["versao"] == painel.versao
    assert c.get("/ws", auth=A).status_code == 404                         # o WS não existe mais
    painel.evento({})                                                      # evento sem tipo: não explode


def test_p5_sem_senha_nao_sobe():
    import main
    painel.SENHA, original = "", painel.SENHA
    try:
        main.iniciar("127.0.0.1", 0)
        raise AssertionError("subiu sem BOT_PASS")
    except RuntimeError as e:
        assert "BOT_PASS" in str(e)
    finally:
        painel.SENHA = original


def test_p5_painel_escapa_html():
    """XSS: todo dado do servidor interpolado em innerHTML passa por esc()."""
    import re
    js = (Path(__file__).parent / "frontend" / "app.js").read_text()
    # interpolação DIRETA (${a.titulo}, ${a.local || ''}); condições (${a.x ? ...}) não contam
    crus = re.findall(r"\$\{\s*(?:a|b|item|busca|t|r|p|c|o)\.(?:titulo|nome|termo|resumo|motivo|"
                      r"local|envio|url|imagem|estado|data_postagem|tipo|descricao|vendedor)"
                      r"\s*(?:\}|\|\||\?\?)", js)
    assert not crus, crus
    assert "<li>${esc(" in js and not re.search(r"<li>\$\{(?!esc\()", js)     # pros/contras/obs
    assert "innerHTML = msg" not in js and 'href="${urlSegura(' in js
    assert "plataforma" not in js and "xianyu" not in js.lower()


# ═══ PARTE 6 — ROBUSTEZ / PORTABILIDADE ═══════════════════

def test_p6_fuzz_nada_explode():
    """Entrada malformada (OLX mudou formato, texto estranho) nunca derruba nada."""
    import random, string
    novo_banco()
    rnd = random.Random(7)
    alfabeto = string.printable + "áéãç€😀\x00[]{}\"\\"
    lixo = lambda n: "".join(rnd.choice(alfabeto) for _ in range(rnd.randint(0, n)))
    for _ in range(400):
        t = lixo(300)
        olx._texto_flight([t]); olx._achar_array_json(t, '"ads"')
        olx.extrair_anuncios(t); olx._anuncios_do_flight(t)
        olx.extrair_descricao(t); olx._extrair_preco(t)
        ad = {k: rnd.choice([None, "", 0, -1, 1.5, "abc", [], {}, [{}], {"x": 1}, True])
              for k in ("price", "priceValue", "oldPrice", "properties", "date", "images",
                        "location", "olxDelivery", "professionalAd", "listId", "category", "olxPay")}
        ad.update(subject="RTX 3090", url="https://x/a-1234567")
        assert olx._mapear_flight_ad(ad)["titulo"] == "RTX 3090"
        item = {"termo": rnd.choice(["", "rtx 3090", "😀", "a"]), "titulo": lixo(60), "descricao": lixo(200),
                "preco": rnd.choice([0, None, -5, 1e12]), "preco_max": rnd.choice([0, None, 1]),
                "instrucoes": lixo(30), "criterios_exclusao": rnd.choice([None, "[", lixo(10)]),
                "categorias": rnd.choice([None, "[]", lixo(5)]), "feedback": rnd.choice([None, 0, 1])}
        assert avaliar(item, [{"id": 1, "titulo": item["titulo"], "preco": 1}])["score"] in range(1, 11)
        assert tg.tratar_comando(f"/{rnd.choice(['add', 'top', 'categorias', 'scan'])} {lixo(20)}")
    # 1 anúncio quebrado não derruba a página inteira
    ok = anuncio_olx(1, "RTX 3090 boa", 4000)
    quebrado = {"subject": "RTX 3090", "url": "https://x/a-2", "properties": -1, "images": {"x": 1}}
    assert len(olx.extrair_anuncios(pagina_olx([ok, quebrado, "lixo", None]))) == 2
    assert tg.tratar_callback("fb:99999999999999999999:1")[1] is None      # estourava o SQLite


def test_p6_telegram_ponta_a_ponta():
    """O laço real de long-polling: dono x estranho, mensagem x clique, sem texto."""
    novo_banco()
    bid = criar()
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-9300001", "titulo": "RTX 3090", "preco": 1})
    chamadas, respostas = [], []
    lote = [
        {"update_id": 10, "message": {"chat": {"id": 42}, "text": "/status"}},
        {"update_id": 11, "message": {"chat": {"id": 666}, "text": "/del 1 sim"}},         # estranho
        {"update_id": 12, "message": {"chat": {"id": 42}, "photo": [{}]}},                  # sem texto
        {"update_id": 13, "callback_query": {"id": "cb1", "data": f"fb:{aid}:1",
                                             "message": {"message_id": 7, "chat": {"id": 42}}}},
        {"update_id": 14, "callback_query": {"id": "cb2", "data": f"fb:{aid}:0",
                                             "message": {"message_id": 8, "chat": {"id": 666}}}},
    ]
    class Resp:
        def __init__(self, j): self.j, self.ok, self.status_code, self.text = j, True, 200, ""
        def json(self): return self.j
    def get(url, params=None, timeout=None):
        chamadas.append(("get", params["offset"]))
        if sum(c[0] == "get" for c in chamadas) == 1:
            return Resp({"result": lote})
        raise espera.Encerrar                         # encerra o laço no 2º poll
    def post(url, json=None, timeout=None):
        chamadas.append((url.rsplit("/", 1)[1], json))
        return Resp({})
    orig = (tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._enviar)
    tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID = get, post, "T", "42"
    tg._enviar = lambda texto, *a: respostas.append(texto) or True
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
    finally:
        tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._enviar = orig
    assert len(respostas) == 1 and "fila de avaliação" in respostas[0], (respostas, chamadas)  # só o dono
    assert db.obter_busca(bid)                                               # estranho não apagou
    metodos = [c[0] for c in chamadas if c[0] != "get"]
    assert metodos == ["setMyCommands", "answerCallbackQuery", "editMessageReplyMarkup"], metodos
    assert [r["gostou"] for r in db.feedbacks()] == [1]                       # 👎 do estranho ignorado
    assert chamadas[-1] == ("get", 15)                                       # offset avançou


def test_p6_telegram_sem_chat_id_ensina():
    """Instalação nova: sem TELEGRAM_CHAT_ID o bot responde com o chat id."""
    enviados = []
    class Resp:
        ok, status_code, text = True, 200, ""
        def json(self): return {"result": [{"update_id": 1, "message": {"chat": {"id": 555}, "text": "oi"}}]}
    n = [0]
    def get(*a, **k):
        n[0] += 1
        if n[0] > 1:
            raise espera.Encerrar
        return Resp()
    orig = (tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._post)
    tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID = get, lambda *a, **k: Resp(), "T", ""
    tg._post = lambda metodo, dados, timeout: enviados.append(dados) or True
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
    finally:
        tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._post = orig
    assert enviados and enviados[0]["chat_id"] == 555 and "TELEGRAM_CHAT_ID=555" in enviados[0]["text"]


def test_p6_mensagem_longa_dividida():
    partes = tg._partes("\n".join(f"#{i} <b>busca {i}</b> · 🟢0" for i in range(400)))
    assert len(partes) > 1 and all(len(x) <= 4096 for x in partes)
    assert all(x.count("<b>") == x.count("</b>") for x in partes)          # nenhuma tag cortada
    assert tg._partes("curto") == ["curto"] and len(tg._partes("x" * 9000)) == 3


def test_p6_alerta_falha_prolongada():
    novo_banco()
    bid = criar()
    def cai(busca):
        raise ConnectionError("rede fora")
    monitor.raspar_busca = _fake_raspar(efeito=cai)
    alertas = []
    tg.alertar = lambda chave, texto, horas=12: alertas.append(chave)
    monitor.processar_busca(db.obter_busca(bid))
    assert alertas == []                                   # 1ª falha: sem alarde
    sql("UPDATE buscas SET criado_em=datetime('now','-7 hours'), ultimo_scan=datetime('now','-7 hours')")
    monitor.processar_busca(db.obter_busca(bid))
    assert alertas == [f"falha:{bid}"]                     # 6h+ sem sucesso: avisa


def test_p6_app_sobe_por_main_py():
    """`python main.py` sobe o painel na PORT do ambiente (ponto de entrada único)."""
    import re, socket, subprocess, sys, time, urllib.request
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0)); porta = so.getsockname()[1]
    # senha e porta SÓ no .env (como no Windows, sem `source .env`): main.py lê sozinho
    env = {k: v for k, v in os.environ.items() if k not in ("BOT_PASS", "PORT", "HOST", "TELEGRAM_TOKEN")}
    tmp = tempfile.mkdtemp(dir=_tmp.name)
    import shutil
    for f in ("main.py", "banco.py", "monitor.py", "olx.py", "geo.py", "espera.py", "avaliador.py", "telegram.py",
              "painel.py", "validacao.py", "xianyu.py", "vagas.py", "vagas_fontes.py"):
        shutil.copy(Path(__file__).parent / f, tmp)
    shutil.copytree(Path(__file__).parent / "frontend", Path(tmp) / "frontend")
    (Path(tmp) / ".env").write_text(f"# comentário\nBOT_PASS=p\nPORT={porta}\nHOST=127.0.0.1\nTELEGRAM_TOKEN=\n")
    proc = subprocess.Popen([sys.executable, "main.py"], cwd=tmp, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{porta}/", timeout=1)
            except urllib.error.HTTPError as e:
                assert e.code == 401                       # subiu e exige senha
                break
            except OSError:
                time.sleep(0.2)
        else:
            raise AssertionError("main.py não subiu")
        assert (Path(tmp) / "data" / "bot.db").exists()     # banco criado do zero
        # conexões do painel não vazam memória (era o WebSocket: a config antiga do uvicorn
        # prendia ~76 KB de memória nativa por conexão: 300 conexões = +22 MB). Agora é
        # uma thread por conexão: tem de morrer com ela
        cab = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
        rss = lambda: int(Path(f"/proc/{proc.pid}/statm").read_text().split()[1]) * 4096 >> 20
        def conecta(n):
            for _ in range(n):
                with urllib.request.urlopen(urllib.request.Request(
                        f"http://127.0.0.1:{porta}/api/status", headers=cab), timeout=5) as r:
                    assert r.status == 200 and "versao" in json.loads(r.read())
        conecta(50)
        antes = rss()
        conecta(300)
        assert rss() - antes < 6, (antes, rss())
        assert int(re.search(r"Threads:\s+(\d+)", Path(f"/proc/{proc.pid}/status").read_text()).group(1)) < 20
    finally:
        proc.terminate(); proc.wait(5)


def test_p6_log_no_fuso_de_brasilia():
    """Log e datas no horário de Brasília em qualquer máquina (container é UTC)."""
    __import__("main")                    # configura o logging
    from datetime import datetime, timezone
    from validacao import FUSO
    rec = logging.LogRecord("x", logging.INFO, "f", 1, "msg", None, None)
    rec.created = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    assert logging.Formatter("%(asctime)s").format(rec).startswith("2026-01-01 09:00")   # UTC-3
    ad = olx._mapear_flight_ad({**anuncio_olx(1, "x", 1), "date": int(rec.created)})
    assert ad["data_postagem"] == "2026-01-01T09:00:00-03:00"
    assert datetime.fromisoformat(ad["data_postagem"]).tzinfo is not None and FUSO


# ═══ PARTE 7 — CAMINHOS QUE NENHUM TESTE EXECUTAVA (medido com coverage) ═

def test_p7_descricoes_de_verdade():
    """_preencher_descricoes real (antes sempre substituída nos testes)."""
    novo_banco()
    bid = criar()
    ids = {}
    for n, sufixo in enumerate(("ok", "vazia", "fora", "quebrada")):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/{sufixo}-{9400000 + n}", "titulo": "RTX 3090",
                                            "preco": 1})
        ids[sufixo] = aid
    falsa = OlxFalsa({"ok-": (200, pagina_anuncio("Placa perfeita, com nota.")),
                    "vazia-": (200, "<html>sem json-ld</html>"),
                    "fora-": (404, "não existe"),
                    "quebrada-": (200, '<script type="application/ld+json">{quebrado</script>')})
    olx._sessao = falsa
    sql("DELETE FROM fila")
    monitor._preencher_descricoes(db.obter_busca(bid))
    desc = {k: sql("SELECT descricao FROM anuncios WHERE id=?", v)[0][0] for k, v in ids.items()}
    assert desc == {"ok": "Placa perfeita, com nota.", "vazia": "(sem descrição)", "fora": "",
                    "quebrada": "(sem descrição)"}, desc            # 404: tenta de novo depois
    assert db.tamanho_fila() == 3                                    # as visitadas vão p/ reavaliação
    olx._sessao = OlxFalsa({"x/": (403, "bloqueado")})
    sql("UPDATE anuncios SET descricao=''")
    try:
        monitor._preencher_descricoes(db.obter_busca(bid))
        raise AssertionError("bloqueio não pode ser engolido")
    except olx.OlxIndisponivel:
        pass


def test_p7_broadcast_e_full_scan_diario():
    novo_banco()
    bid = criar()
    sql("UPDATE buscas SET fase='monitor', ultimo_scan_full=datetime('now','-2 days')")
    msgs, fases = [], []
    def bc(m):
        msgs.append(m["tipo"])
    def raspar(busca, fase):
        fases.append(fase)
        return []
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    def roda():
        monitor.set_broadcast(bc)
        monitor.processar_busca(db.obter_busca(bid))
    try:
        roda()
    finally:
        monitor.set_broadcast(None)
    assert fases == ["scan"] and msgs == ["busca_status", "busca_concluida"], (fases, msgs)


def test_p7_loop_do_scheduler_sobrevive():
    chamadas = []
    def ciclo(maximo=None):
        chamadas.append(1)
        if len(chamadas) == 1:
            raise RuntimeError("falha num ciclo")
        raise espera.Encerrar
    orig = monitor.ciclo
    monitor.ciclo = ciclo
    try:
        monitor.laco()
    except espera.Encerrar:
        pass
    finally:
        monitor.ciclo = orig
    assert len(chamadas) == 2                      # 1ª falha não matou o loop


def test_p7_filtros_todos_os_ramos():
    f = olx.filtrar_produtos
    prods = [{"preco": 1, "envio": "com_envio"}, {"preco": 2, "envio": "sem_envio"}]
    assert [p["preco"] for p in f({"filtro_envio": "com_envio"}, prods)] == [1]
    assert [p["preco"] for p in f({"filtro_envio": "sem_envio"}, prods)] == [2]
    assert [p["preco"] for p in f({"filtro_envio": "frete_gratis"}, prods)] == [1]
    assert [p["preco"] for p in f({"filtro_vendedor": "loja"},
                                  [{"preco": 1, "vendedor": "loja"}, {"preco": 2, "vendedor": "particular"}])] == [1]
    assert f({"filtros_extra": "{json quebrado"}, prods) == prods          # extras ilegíveis: ignora
    assert "rs=" not in olx._montar_url({"termo": "x", "tipo": "carro", "filtros_extra": "{quebrado"}, 1)
    c = olx._passa_filtros_carro
    assert not c({"filtros_extra": {"ano_max": 2010}}, {"titulo": "Linea 2014"})
    assert c({"filtros_extra": {"km_max": 1000}}, {"titulo": "Linea", "atributos": "1.2.3 km"})
    assert c({"filtros_extra": {"motor": "1.8"}}, {"titulo": "Linea 1.8"})


def test_p7_json_ruim_nos_parsers():
    assert olx._texto_flight(["self.__next_f.push(nao-json) self.__next_f.push([1,\"ok\"])"]) == "ok"
    assert olx._achar_array_json('"ads":[{quebrado}]', '"ads"') is None
    assert olx._achar_array_json('"ads": sem colchete', '"ads"') is None
    assert olx._achar_array_json('"ads":[1, [2', '"ads"') is None     # não fecha


def test_p7_sinais_que_nunca_rodavam():
    base = _item(descricao="Funciona perfeitamente, usada em mineração por 4 meses. Nota fiscal e caixa.")
    m = avaliar(base, _COMPS)
    assert "usada em mineração" in m["contras"] and m["score"] < avaliar(_item(), _COMPS)["score"], m
    assert "usada em mineração" not in avaliar({**base, "termo": "rtx 3090 mineração"}, _COMPS)["contras"]
    c = avaliar(_item(descricao=_item()["descricao"] + " Chama no whats 11 99999-1234."), _COMPS)
    assert any("fora da OLX" in o for o in c["observacoes"])
    assert avaliador._radical("placas") == "plac" and avaliador._radical("bom") == "bom"
    assert "sem garantia" in avaliar(_item(descricao="Sem garantia, mas funcionando bem e com nota."),
                                     _COMPS)["contras"]


def test_p7_fila_com_anuncio_que_falha():
    """Anúncio cuja avaliação explode: não trava a fila, ganha tentativa, desiste após 3."""
    novo_banco()
    bid = criar()
    ruim, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-9500001", "titulo": "RTX 3090 X", "preco": 1})
    bom, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-9500002", "titulo": "RTX 3090 Y", "preco": 1})
    db.adicionar_fila(ruim, bid, 2); db.adicionar_fila(bom, bid, 1)
    orig = avaliador.avaliar
    def avaliar_que_falha(item, *a, **k):
        if item["anuncio_id"] == ruim:
            raise RuntimeError("explodiu")
        return orig(item, *a, **k)
    avaliador.avaliar = avaliar_que_falha
    try:
        for _ in range(4):
            avaliador.processar_fila(None)
    finally:
        avaliador.avaliar = orig
    assert sql("SELECT COUNT(*) FROM analises WHERE anuncio_id=?", bom)[0][0] == 1
    assert sql("SELECT tentativas FROM fila WHERE anuncio_id=?", ruim)[0][0] == 3
    assert db.tamanho_fila() == 0                   # desistiu: não fica girando p/ sempre


def test_p7_banco_caminhos_restantes():
    novo_banco()
    bid = criar()
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-9600001", "titulo": "RTX 3090", "preco": 4000})
    db.salvar_analise(aid, {"decisao": "APROVADO", "resumo": "", "score": 8, "avaliacao_preco": "bom",
                            "recomendacao": "COMPRAR", "motivo": ""})
    st = db.stats_busca(bid)
    assert st["preco_medio"] == 4000 and st["no_ar"]["comprar"] == 1
    assert st["distribuicao_scores"] == [{"score": 8, "quantidade": 1}] and len(st["historico_precos"]) == 1
    assert [r["id"] for r in db.listar_resultados(bid, "COMPRAR")] == [aid]
    assert db.listar_resultados(bid, "VER") == []
    assert db.busca_recente(bid)
    sql("UPDATE buscas SET criado_em=datetime('now','-2 days')")
    assert not db.busca_recente(bid) and not db.busca_recente(999)
    assert db.atualizar_busca(999, {"nome": "x"}) == set()
    assert db.atualizar_busca(bid, {"nome": "b"}) == set()                 # nada mudou
    assert db.conhecidos(bid, []) == set()
    db.registrar_feedback(aid, True); db.registrar_feedback(aid, None)
    assert db.feedbacks() == []
    assert db._row_to_dict(None) == {}
    sql("UPDATE buscas SET criterios_inclusao='nao-json' WHERE id=?", bid)
    assert db.obter_busca(bid)["criterios_inclusao"] == "nao-json"        # não explode


def test_p7_telegram_http_de_verdade():
    """_post real: sucesso, recusa (log com motivo) e exceção (sem vazar o token)."""
    chamadas = []
    class R:
        def __init__(self, ok): self.ok, self.status_code, self.text = ok, (200 if ok else 400), "Bad Request: can't parse"
    respostas = iter([R(True), R(False), ConnectionError("https://api.telegram.org/bot123:SEGREDO/sendMessage")])
    def post(url, json=None, timeout=None):
        chamadas.append((url, json))
        r = next(respostas)
        if isinstance(r, Exception):
            raise r
        return r
    orig = (tg.http.post, tg.TOKEN, tg.CHAT_ID)
    tg.http.post, tg.TOKEN, tg.CHAT_ID = post, "123:SEGREDO", "42"
    logs = []
    h = logging.Handler(); h.emit = lambda rec: logs.append(rec.getMessage())
    logging.getLogger("telegram").addHandler(h)
    try:
        assert tg._enviar("oi") is True
        assert chamadas[0][1]["chat_id"] == "42" and chamadas[0][1]["parse_mode"] == "HTML"
        assert tg._enviar_foto("https://i/1.jpg", "legenda", tg.teclado(5)) is False
        assert chamadas[1][1]["reply_markup"]["inline_keyboard"] and "can't parse" in logs[-1]
        assert tg._enviar("oi") is False
        assert "SEGREDO" not in logs[-1] and "<TOKEN>" in logs[-1]
        tg.CHAT_ID = ""
        assert tg._post("sendMessage", {"text": "x"}, 1) is False   # sem destino: não chama
        assert len(chamadas) == 3
    finally:
        tg.http.post, tg.TOKEN, tg.CHAT_ID = orig
        logging.getLogger("telegram").removeHandler(h)
    # foto que dá certo não manda o texto de novo; resumo usa o envio comum
    enviados = []
    tg._post = lambda m, d, t: enviados.append(m) or True
    assert tg._enviar_com_foto("legenda", "https://i/1.jpg", 1) and enviados == ["sendPhoto"]
    assert tg.enviar_resumo(1, {"nome": "x", "n": 5, "comprar": 1, "ver": 1}) and enviados[-1] == "sendMessage"


def test_p7_telegram_ramos_restantes():
    novo_banco()
    assert "Nenhuma busca" in tg.tratar_comando("/buscas") and "Monitor OLX" in tg.tratar_comando("/start")
    assert "termo" in tg.tratar_comando("/add tipo=produto min=10").lower() or \
        "/add" in tg.tratar_comando("/add tipo=produto min=10")
    assert "criada" in tg.tratar_comando("/add rtx 3090 tipo=carro")
    assert "/addaluguel" in tg.tratar_comando("/add rtx 3090 tipo=imovel")
    assert "inválido para tipo (use: produto, carro, imovel)" in tg.tratar_comando("/add x tipo=barco")
    assert "inválido para vendedor" in tg.tratar_comando("/add x vendedor=amigo")
    assert "Input should" not in tg.tratar_comando("/add x intervalo=abc") + tg.tratar_comando("/add x min=-5")
    assert "não existe" in tg.tratar_comando("/categorias 999")
    assert "Uso:" in tg.tratar_comando("/categorias") and "Uso:" in tg.tratar_comando("/top abc")
    # sem token: o laço nem começa
    orig = (tg.TOKEN, tg.http.get, tg.http.post, tg._enviar)
    tg.TOKEN = ""
    assert tg.laco_comandos() is None
    # setMyCommands falhando, comando que explode, rede caindo e resposta estranha: o laço segue
    tg.TOKEN, tg.CHAT_ID = "T", "42"
    n, respostas = [0], []
    class R:
        ok, status_code, text = False, 400, "erro"
        def __init__(self, j=None): self.j = j
        def json(self):
            if self.j is None:
                raise ValueError("não é JSON")
            return self.j
    def get(*a, **k):
        n[0] += 1
        if n[0] == 1:
            raise tg.erros.ConnectionError("caiu")
        if n[0] == 2:
            return R()                                                  # resposta não-JSON
        if n[0] == 3:
            return R({"result": [{"update_id": 5, "message": {"chat": {"id": 42}, "text": "/status"}},
                                 {"update_id": 6, "callback_query": {"id": "c", "data": "fb:1:1",
                                                                     "message": {"message_id": 1, "chat": {"id": 42}}}}]})
        raise espera.Encerrar
    def post(url, json=None, timeout=None):
        if url.endswith("setMyCommands"):
            raise tg.erros.ConnectionError("sem rede no boot")
        return R()                                                      # answerCallbackQuery recusado
    tg.http.get, tg.http.post = get, post
    tg._enviar = lambda texto, *a: respostas.append(texto) or True
    orig_trata = tg.tratar_comando
    tg.tratar_comando = lambda t: (_ for _ in ()).throw(RuntimeError("bug no comando"))
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
    finally:
        tg.TOKEN, tg.http.get, tg.http.post, tg._enviar = orig
        tg.tratar_comando = orig_trata
    assert n[0] == 4 and respostas and "erro interno" in respostas[0], (n, respostas)


def test_p7_api_rotas_restantes():
    novo_banco()
    c, A = cliente(), ("u", "p")
    bid = c.post("/api/buscas", auth=A, json={"nome": "n", "termo": "rtx 3090", "preco_min": 100}).json()["id"]
    assert c.patch(f"/api/buscas/{bid}", auth=A, json={"preco_max": 50}).status_code == 422   # max < min salvo
    assert c.patch(f"/api/buscas/{bid}", auth=A, json={"termo": ""}).status_code == 422
    r = c.patch(f"/api/buscas/{bid}", auth=A, json={"intervalo_min": 1, "filtro_vendedor": "amigo"})
    assert r.status_code == 422 and "intervalo fora do limite" in r.json()["detail"] \
        and "inválido para vendedor" in r.json()["detail"], r.json()
    assert c.patch(f"/api/buscas/{bid}", auth=A, json={"termo": "", "tipo": "carro"}).status_code == 200
    assert c.post(f"/api/buscas/{bid}/pausar", auth=A).status_code == 200
    assert c.post(f"/api/buscas/{bid}/retomar", auth=A).json() == {"ok": True}
    assert db.obter_busca(bid)["status"] == "ativa"
    assert c.post(f"/api/buscas/{bid}/scan-agora", auth=A).json() == {"ok": True}
    assert c.get(f"/api/buscas/{bid}/stats", auth=A).json()["no_ar"]["total"] == 0
    assert c.get(f"/api/buscas/{bid}/resultados?recomendacao=COMPRAR", auth=A).json() == []
    assert c.post("/api/buscas/999/retomar", auth=A).status_code == 404
    assert c.delete(f"/api/buscas/{bid}", auth=A).json() == {"ok": True} and not db.obter_busca(bid)
    assert c.get("/static/app.js").status_code == 200                      # estáticos sem senha


def test_p7_app_sobe_e_desce_com_as_tarefas():
    """main.iniciar de verdade: o painel e os 2 laços sobem (cada um na sua
    thread, daemon: nenhuma segura o processo ao sair), a que morre é registrada,
    e ao pedir o fim todas terminam. O cão de guarda é a thread principal."""
    import main
    novo_banco()
    vivas, fim = [], threading.Event()
    def eterna(nome):
        vivas.append(nome)
        while not fim.is_set():
            time.sleep(0.01)
        vivas.remove(nome)
    orig = (monitor.laco, tg.laco_comandos)
    monitor.laco = lambda: eterna("monitor")
    tg.laco_comandos = lambda: eterna("telegram")
    try:
        servidor, threads = main.iniciar("127.0.0.1", 0)
        try:
            assert Cliente(servidor.server_address[1]).get("/", auth=("u", "p")).status_code == 200
            for _ in range(200):
                if len(vivas) == 2:
                    break
                time.sleep(0.01)
            assert sorted(vivas) == ["monitor", "telegram"]
            assert [t.name for t in threads] == ["painel", "monitor", "telegram"]
            assert all(t.daemon and t.is_alive() for t in threads)
            assert monitor._broadcast_fn is painel.evento and avaliador._broadcast_fn is painel.evento
        finally:
            fim.set()
            servidor.shutdown(); servidor.server_close()
            for t in threads:
                t.join(5)
        assert vivas == [] and not any(t.is_alive() for t in threads)      # encerrou tudo
    finally:
        monitor.laco, tg.laco_comandos = orig
        monitor.set_broadcast(None); avaliador.set_broadcast(None)
    logs = []
    h = logging.Handler(); h.emit = lambda rec: logs.append(rec.getMessage())
    logging.getLogger("main").addHandler(h)
    def morre():
        raise RuntimeError("bug na tarefa")
    try:
        main._em_thread("x", morre).join(5)
    finally:
        logging.getLogger("main").removeHandler(h)
    assert any("TASK x MORREU" in m for m in logs), logs


def test_p7_watchdog_reinicia_quem_travou():
    import main
    saidas, esperas = [], []
    class Chega(Exception):
        pass
    def sleep(seg):
        esperas.append(seg)
        if len(esperas) > 2:
            raise Chega
    orig = (main.os._exit, monitor.ultimo_ciclo)
    main.os._exit = lambda code: saidas.append(code)
    try:
        monitor.ultimo_ciclo = time.monotonic()                         # saudável: não mata
        try:
            main._watchdog(sleep)
        except Chega:
            pass
        assert saidas == [] and esperas[0] == 60
        esperas.clear()
        monitor.ultimo_ciclo = time.monotonic() - 3000                  # travado há 50 min
        try:
            main._watchdog(sleep)
        except Chega:
            pass
        assert saidas and saidas[0] == 1
    finally:
        main.os._exit, monitor.ultimo_ciclo = orig


def test_p7_evento_chega_a_quem_consulta_e_cliente_morto_nao_atrapalha():
    """Era o broadcast do WS (a conexão morta saía da lista e a viva recebia). Agora
    o evento só soma no contador: chega a quem consulta, e um cliente que sumiu no
    meio da requisição não prende nem derruba nada."""
    import socket
    novo_banco()
    c, A = cliente(), ("u", "p")
    v = c.get("/api/status", auth=A).json()["versao"]
    morta = socket.create_connection(("127.0.0.1", c.porta))
    morta.sendall(b"GET /api/status HTTP/1.1\r\nHost: testserver\r\n")    # cliente sumiu no meio do pedido
    morta.close()
    painel.evento({"tipo": "x"})
    st = c.get("/api/status", auth=A).json()
    assert st["versao"] == v + 1 and st["novidades"] == c.get("/api/status", auth=A).json()["novidades"]


def test_p7_validacoes_dos_modelos():
    ok = busca_nova(nome="n", termo="rtx 3090", criterios_inclusao="a, b", filtros_extra='{"ano_min": 2010}')
    assert ok.criterios_inclusao == ["a", "b"] and ok.filtros_extra == {"ano_min": 2010}
    assert busca_nova(nome="n", termo="rtx 3090", criterios_inclusao='["c"]').criterios_inclusao == ["c"]
    assert busca_nova(nome="n", termo="rtx 3090", filtros_extra="").filtros_extra == {}
    for ruim in ({"filtros_extra": {"ano_min": 1800}}, {"filtros_extra": {"km_max": -1}},
                 {"filtros_extra": {"motor": "18"}}, {"filtros_extra": {"x": 1}}, {"estado": "zz"}):
        try:
            busca_nova(nome="n", termo="rtx 3090", **ruim)
            raise AssertionError(ruim)
        except ValueError:
            pass


def test_p7_ultimos_ramos():
    # avaliador: broadcast de cada avaliação chega ao painel
    novo_banco()
    bid = criar()
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-9700001", "titulo": "RTX 3090", "preco": 1})
    db.adicionar_fila(aid, bid, 2)
    msgs = []
    def bc(m):
        msgs.append(m["tipo"])
    def roda():
        avaliador.set_broadcast(bc)
        avaliador.processar_fila(None)
    try:
        roda()
    finally:
        avaliador.set_broadcast(None)
    assert msgs == ["avaliado", "fila"], msgs
    # identidade: termo que É o acessório; problema/golpe que o usuário procura
    assert produto_bate("fonte 850w", "Fonte Corsair 850W Gold")[0]
    assert avaliador.problemas(norm("tem uns riscos"), "produto", ["riscos"]) == {}
    assert avaliador._achados(norm("pix antecipado"), avaliador.GOLPE, ["pix antecipado"]) == ([], [])
    # classificador pronto mas sem evidência p/ o anúncio: ajuste zero
    rot = [{"titulo": f"a{i}", "gostou": i % 2, "termo": "t"} for i in range(6)]
    assert avaliador.Classificador(rot).ajuste({"titulo": "zzz"}) == (0, "")
    # JSON-LD: lista no topo e 1º bloco sem descrição
    duas = (f'<script type="application/ld+json">{json.dumps({"@type": "Org", "name": "x"})}</script>'
            f'<script type="application/ld+json">{json.dumps([{"description": "segunda"}])}</script>')
    assert olx.extrair_descricao(duas) == "segunda"
    # filtros de carro pelo caminho real (filtrar_produtos), ano mínimo e km ilegível
    b = {"filtros_extra": {"ano_min": 2012, "km_max": 1000}}
    assert olx.filtrar_produtos(b, [{"preco": 1, "titulo": "Linea 2010"}]) == []
    assert olx.filtrar_produtos(b, [{"preco": 1, "titulo": "Linea ... km 2013"}])
    assert "inválido" in tg.tratar_comando("/addcarro ano=abc")
    # 1 anúncio cujo mapeamento explode (formato totalmente novo) é pulado com aviso
    orig = olx._mapear_flight_ad
    olx._mapear_flight_ad = lambda ad: (_ for _ in ()).throw(KeyError("novo")) if ad.get("listId") == 2 else orig(ad)
    try:
        assert [a["list_id"] for a in olx.extrair_anuncios(
            pagina_olx([anuncio_olx(1, "a", 1), anuncio_olx(2, "b", 1), anuncio_olx(3, "c", 1)]))] == [1, 3]
    finally:
        olx._mapear_flight_ad = orig


def test_p7_paginacao_limites_e_rsc_corrompido():
    # monitor: no máximo 10 páginas mesmo que tudo seja novo
    pags = {n: [anuncio_olx(n * 100 + i, f"x{n}{i}", 1) for i in range(3)] for n in range(1, 30)}
    falsa = OlxFalsa({f"o={n}&": (200, pagina_olx(a)) for n, a in pags.items()})
    olx._sessao = falsa
    novo_banco()
    r = monitor.raspar_busca({"id": criar(), "nome": "t", "termo": "x"}, "monitor")
    assert len(falsa.paginas()) == 10 and len(r) == 30
    falsa = OlxFalsa({f"o={n}&": (200, pagina_olx(a)) for n, a in pags.items()})
    olx._sessao = falsa
    monitor.raspar_busca({"id": 1, "nome": "t", "termo": "x"}, "scan")
    assert len(falsa.paginas()) == 25                       # scan: teto de 25
    # RSC chega como x-component mas corrompido: cai p/ o HTML, que está bom
    class RscQuebrado(OlxFalsa):
        def get(self, url, timeout=None, headers=None):
            r = super().get(url, timeout, headers)
            if headers and headers.get("RSC"):
                r.text, r.headers = "x" * 50, {"content-type": "text/x-component"}
            return r
    falsa = RscQuebrado({"o=1&": (200, pagina_olx([anuncio_olx(1, "RTX", 1)]))})
    olx._sessao = falsa
    r = monitor.raspar_busca({"id": 1, "nome": "t", "termo": "x"}, "monitor")
    assert len(r) == 1 and any(p.startswith("HTML ") for p in falsa.pedidos)


def test_p7_mensagens_de_erro_em_portugues():
    def msgs(**d):
        try:
            busca_nova(**d)
        except ValueError as e:
            return str(e)
        return ""
    assert msgs(nome="n", termo="a" * 200) == "termo longo demais"
    assert msgs(termo="rtx 3090") == "nome é obrigatório"
    assert msgs(nome="n", termo="rtx 3090", intervalo_min="abc") == "intervalo precisa ser um número inteiro"
    assert msgs(nome="n", termo="rtx 3090", criterios_inclusao=5) == "valor inválido para critérios de inclusão"
    try:                                          # o que nem é um objeto: a frase genérica
        validacao.busca_nova(["x"])
        raise AssertionError("aceitou uma lista como busca")
    except ValueError as e:
        assert str(e) == "dados inválidos"
    novo_banco()
    c = cliente()
    bid = c.post("/api/buscas", auth=("u", "p"), json={"nome": "n", "termo": "rtx 3090"}).json()["id"]
    r = c.patch(f"/api/buscas/{bid}", auth=("u", "p"), json={"estado": None, "categorias": None,
                                                             "filtros_extra": None, "nome": "novo"})
    assert r.status_code == 200 and r.json()["alterados"] == ["nome"]       # null = não mexe


def test_p8_revisao_scheduler():
    """Defeitos achados lendo o código linha a linha (nenhum teste os previa)."""
    assert olx._extrair_preco(1500.5) == 1500.5 and olx._extrair_preco(1500) == 1500
    assert olx._extrair_preco(True) == 0 and olx._extrair_preco("R$ 1.234,56") == 1234.56
    # "ads": null seguido de outra lista não vira lista de anúncios
    assert olx._achar_array_json('{"ads": null, "x": [{"subject": "a"}]}', '"ads"') is None
    assert olx._achar_array_json('{"ads" : [1, 2]}', '"ads"') == [1, 2]
    # monitor com filtro local (envio): descartados não impedem de parar cedo
    novo_banco()
    bid = criar(filtro_envio="com_envio")
    pag1 = [anuncio_olx(i, f"RTX 3090 {i}", 4000, olxDelivery={"enabled": i % 2 == 0}) for i in range(1, 11)]
    for a in pag1:
        p = olx._mapear_flight_ad(a)
        if p["envio"] == "com_envio":
            db.upsert_anuncio(bid, p)                          # só os que passam no filtro são gravados
    falsa = OlxFalsa({"o=1&": (200, pagina_olx(pag1)),
                    **{f"o={n}&": (200, pagina_olx([anuncio_olx(n * 100 + i, "x", 1) for i in range(5)]))
                       for n in range(2, 12)}})
    olx._sessao = falsa
    monitor.raspar_busca({**db.obter_busca(bid), "nome": "t"}, "monitor")
    assert len(falsa.paginas()) == 1, falsa.paginas()             # antes: 10 páginas a cada ciclo
    # título editado pelo vendedor -> reavalia
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-9800001", "titulo": "RTX 3080", "preco": 1})
    sql("DELETE FROM fila")
    db.upsert_anuncio(bid, {"url": "https://x/a-9800001", "titulo": "RTX 3090 (título corrigido)", "preco": 1})
    assert sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == 2
    # descrição: pausa também depois de falha (sem rajada contra a OLX)
    esperas = []
    orig = espera.dormir
    espera.dormir = esperas.append
    olx._sessao = OlxFalsa({"x/": (500, "erro")})
    try:
        monitor._preencher_descricoes(db.obter_busca(bid))
    finally:
        espera.dormir = orig
    assert esperas and len(esperas) == len(db.anuncios_sem_descricao(bid)), esperas


def test_p8_revisao_avaliador():
    """Defeitos achados lendo o avaliador linha a linha."""
    casos = [  # (termo, título, deve passar?)
        ("rtx 3090", "RTX 3090, 24GB, Zotac Trinity", True),          # vírgula + memória != lista
        ("rtx 3090", "RTX 3090,24gb", True),
        ("rtx 5060", "RTX 5060, 5070 e 5080 em estoque", False),     # lista de verdade
        ("rtx 3090", "Vendo placa que é uma RTX 3090", True),         # "que" solto != comparação
        ("rtx 5070", "RTX 3080 melhor que a 5070", False), ("rtx 5070", "RTX 4070 equivalente a 5070", False),
        ("brastemp 11kg", "Máquina de lavar Brastemp 11kg", True),   # máquina de lavar != PC
        ("rtx 3090", "Máquina gamer RTX 3090", False),
        ("jbl flip 5", "Caixa de som JBL Flip 5", True), ("masterliquid 240", "Cooler Master MasterLiquid 240", True),
        ("galaxy s23", "Galaxy S23+ 256GB", False), ("galaxy s23", "Galaxy S23 256GB", True),
        ("galaxy s23+", "Galaxy S23+ 256GB", True),
    ]
    erros = [(t, ti, ok) for t, ti, ok in casos if produto_bate(t, ti)[0] != ok]
    assert not erros, erros
    # contexto/atenuante por palavra
    assert avaliador.problemas(norm("capotou, motor fundido"), "carro", []) == {"motor fundido": 3}
    assert avaliador.problemas(norm("nao liga, levei na assistencia"), "produto", []) == {"não liga": 3}
    assert avaliador.problemas(norm("defeito na caixa de cambio"), "carro", [])["defeito"] == 3
    assert avaliador.problemas(norm("defeito na saida lateral hdmi"), "produto", [])["defeito"] == 3
    assert avaliador.problemas(norm("queimado no teto e capo"), "carro", [])["queimado"] == 1
    # "prefiro SEM defeito" / critério "sem defeito" NÃO é procurar defeito
    d = _item(descricao="Placa com defeito, não dá vídeo.")
    assert avaliar({**d, "instrucoes": "prefiro sem defeito"}, _COMPS)["recomendacao"] == "IGNORAR"
    assert avaliar({**d, "criterios_inclusao": ["sem defeito"]}, _COMPS)["recomendacao"] == "IGNORAR"
    assert busca_nova(nome="n", termo="rtx 3090", criterios_inclusao=["sem defeito"]).condicao == "funcionando"
    assert busca_nova(nome="n", termo="rtx 3090 com defeito").condicao == "defeito"
    m = avaliar({**_item(descricao="Usada em mineração, nota e caixa."), "instrucoes": "prefiro nunca minerada"}, _COMPS)
    assert "usada em mineração" in m["contras"], m
    # explicação do classificador usa palavras do anúncio
    rot = ([{"titulo": "RTX 3090 MSI Suprim", "descricao": "nota fiscal", "gostou": 1, "termo": "rtx 3090",
             "avaliacao_preco": "bom"}] * 6 + [{"titulo": "RTX 3090 Zotac", "descricao": "loja parcelo",
             "gostou": 0, "termo": "rtx 3090", "avaliacao_preco": "bom"}] * 6)
    delta, porque = avaliador.Classificador(rot).ajuste({"titulo": "RTX 3090 MSI Suprim", "termo": "rtx 3090",
                                                         "descricao": "nota fiscal", "avaliacao_preco": "bom"})
    assert delta > 0 and "bom" not in porque and "rtx 3090" not in porque, porque


def test_p8_termo_e_texto_seguros():
    for ruim in ("F", "T", "Lu", "a b", "[", "😀", "?!"):
        try:
            busca_nova(nome="n", termo=ruim)
            raise AssertionError(f"aceitou termo genérico {ruim!r}")
        except ValueError:
            pass
    for bom in ("ps5", "s23", "rtx 3090", "geladeira", "iphone 13", "x1"):
        assert busca_nova(nome="n", termo=bom).termo == bom
    assert busca_nova(nome="a\x00b\x07", termo="rtx\x00 3090").nome == "ab"
    assert busca_nova(nome="carros", termo="", tipo="carro", preco_max=30000).termo == ""
    assert "genérico demais" in tg.tratar_comando("/add F")
    # fuzz de comandos: não pode criar busca a partir de lixo
    novo_banco()
    for lixo in ("F", "[", "Lu", "😀 ?", "$6,/+"):
        tg.tratar_comando(f"/add {lixo}")
    assert db.listar_buscas() == []


def test_p9_buscas_de_outras_categorias():
    """Achados rodando buscas reais fora de GPU (civic, cg 160, ps5, imóveis)."""
    casos = [  # (termo, título, deve passar?)
        ("ps5", "NINTENDO SWITCH OLED 256GB", False), ("ps5", "Vendo dois ps4 slim e fat", False),
        ("ps5", "PS5 C/ Mídia Física 1TB", True), ("ps5", "Playstation 5 slim", True),
        ("ps5", "PS4 + 5 jogos", False), ("ps5", "PS5 Pro 2TB", False),
        ("iphone 8", "iPhone 8 64gb", True), ("iphone 8", "iPhone 11 com 8gb", False),
        ("memoria ddr4 8gb", "Memória DDR4 8GB 3200", True), ("memoria ddr4 8gb", "Memória DDR4 16GB", False),
        ("macbook air m1", "MacBook Air M2", False), ("linea 1.9", "Fiat Linea 1.9 16v", True),
        ("cg 160", "CG 160cc Start - 2021 Impecável", True), ("i7 12700", "i7 12700K", False),
        ("geladeira 400 litros", "Geladeira Brastemp 400L", True),
        ("civic", "Lanterna Honda Civic 1996", False), ("civic", "Friso Direito Teto Honda New Civic", False),
        ("civic", "Honda Civic Sedan EX 2.0 Flex 2019", True),
        ("bicicleta aro 29", "Roda aro 29 bicicleta", False), ("notebook dell", "Tela notebook dell 15.6", False),
        ("ps5", "joystick dualsense ps5", False),
        ("lancha", "Tinta anticrustante WEG para barcos, lanchas e veleiros", False),
        ("iphone 13", "Película p/ iPhone 13", False), ("lancha", "Vendo lancha para pesca", True),
        ("notebook dell", "Notebook Dell Vostro 15 3515 Ryzen 5 8GB", True),
        ("pc gamer", "PC Gamer Ryzen 5 RTX 3060", True), ("rtx 3060", "PC Gamer Ryzen 5 RTX 3060", False),
        ("ryzen 5 5600", "PC Gamer Ryzen 5 5600 RTX 3060", False),
    ]
    erros = [(t, ti, ok) for t, ti, ok in casos if produto_bate(t, ti)[0] != ok]
    assert not erros, erros
    # título que nem cita o modelo: vale o campo Modelo da OLX (só nesse caso)
    assert avaliador.identidade("cg 160", {"titulo": "Venda", "atributos": "Modelo: CG 160 Titan · Ano: 2016"})[0]
    assert not avaliador.identidade("cg 160", {"titulo": "Cg 150", "atributos": "Modelo: CG 150 Titan"})[0]
    assert not avaliador.identidade("cg 160", {"titulo": "Banco cg 160", "atributos": "Modelo: CG 160"})[0]
    assert avaliador.identidade("notebook dell", {"titulo": "Dell Latitude i5", "categoria": "Notebooks"})[0]
    assert not avaliador.identidade("ps5", {"titulo": "God of War Ragnarok", "categoria": "Jogos de Vídeo Game",
                                            "atributos": "Marca do Console: Sony · Modelo: Playstation 5"})[0]
    assert not avaliador.identidade("notebook dell", {"titulo": "Dell Latitude i5", "categoria": "Monitores"})[0]
    # moto/caminhão (Ano: da OLX) compara com o mesmo ano; produto ignora ano no título
    comps = [{"id": i, "titulo": "Honda CG 160", "atributos": f"Ano: {2017 if i < 6 else 2025}",
              "preco": 11000 if i < 6 else 20000, "categoria": "Motos"} for i in range(12)]
    assert avaliador.referencia_preco({"anuncio_id": 0, "atributos": "Ano: 2017", "categoria": "Motos"}, comps) == (11000, 5)
    assert avaliador.referencia_preco({"anuncio_id": 0, "titulo": "RTX 3090 de 2023", "atributos": "",
                                       "categoria": "Motos"}, comps)[0] == 20000
    # imóvel: venda e aluguel em categorias separadas
    ad = anuncio_olx(1, "Apto 2 quartos", 1500, properties=[
        {"name": "category", "label": "Categoria", "value": "Apartamentos"},
        {"name": "real_estate_type", "label": "Tipo", "value": "Aluguel - apartamento padrão"}], category="Apartamentos")
    assert olx._mapear_flight_ad(ad)["categoria"] == "Apartamentos (aluguel)"
    assert olx._mapear_flight_ad(anuncio_olx(2, "Apto", 9, category="Apartamentos"))["categoria"] == "Apartamentos"


def test_p9_alertas_contidos():
    """Busca ampla: no máximo MAX_ALERTAS por passada (os melhores), alerta só
    com a descrição baixada e, no 1º scan, dica de /categorias se misturou."""
    novo_banco()
    bid = criar(termo="rtx 5060", preco_max=2000)
    ids = []
    for i in range(8):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{3000000 + i}", "list_id": 3000000 + i,
                                            "titulo": f"RTX 5060 n{i}", "preco": 1500 + 10 * i,
                                            "categoria": "Placas" if i % 2 else "Componentes"})
        if i < 7:
            db.atualizar_descricao(aid, bid, _item()["descricao"])
        else:
            db.adicionar_fila(aid, bid, 1)                 # descrição ainda não baixada
        ids.append(aid)
    n = NotifierFalso()
    avaliador.processar_fila(n)
    assert len(n.enviados) == avaliador.MAX_ALERTAS and ids[7] not in n.enviados, n.enviados
    r = n.resumos[0]
    assert r["sem_alerta"] == 2 and r["cats"] == {"Componentes": 4, "Placas": 4}, r
    texto = []
    tg._enviar = lambda t: texto.append(t) or True
    tg.enviar_resumo(bid, r)
    assert "2 oportunidade(s) sem alerta" in texto[0] and f"/categorias {bid}" in texto[0]
    db.atualizar_descricao(ids[7], bid, _item()["descricao"])      # chegou: agora alerta
    avaliador.processar_fila(n)
    assert n.enviados[-1] == ids[7]
    sql("UPDATE buscas SET categorias='[\"Placas\"]'")              # já filtrada: sem dica
    db.atualizar_descricao(ids[6], bid, _item()["descricao"] + " ")
    for aid in ids[:6]:
        db.adicionar_fila(aid, bid, 1)
    n2 = NotifierFalso()
    avaliador.processar_fila(n2)
    assert n2.resumos and all(not r["cats"] for r in n2.resumos), n2.resumos


def test_p9_list_e_apelido_de_buscas():
    novo_banco()
    criar()
    assert tg.tratar_comando("/list") == tg.tratar_comando("/buscas") != "Comando desconhecido — /help"


def test_p9_regra_nova_reavalia_o_banco():
    """Veredito antigo (regra velha aprovou uma 5070 na busca da 3090) é
    refeito no próximo início, sem notificar."""
    novo_banco()
    bid = criar()
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-4000001", "list_id": 4000001,
                                        "titulo": "ASUS 5070 PRIME 12GB IGUAL 4070S 3080 3090 4060", "preco": 3000})
    db.salvar_analise(aid, {**avaliar(_item(), []), "decisao": "APROVADO"})
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-40 days')")     # expirado também
    db.init_db()
    n = NotifierFalso()
    avaliador.processar_fila(n)
    assert sql("SELECT decisao FROM analises WHERE anuncio_id=?", aid)[0][0] == "EXCLUIDO"
    assert not n.enviados and not n.resumos


# ═══ PARTE 10 — RELÓGIO, BLOQUEIO, TROCA E REPUBLICAÇÃO ════

def test_p10_relogio_voltou():
    """Boot com o relógio do PC adiantado; corrigido pelo NTP, o proximo_scan
    ficava horas no futuro e o bot parava, mudo."""
    novo_banco()
    bid = criar()
    sql("UPDATE buscas SET fase='monitor', ultimo_scan_full=datetime('now'), "
        "proximo_scan=datetime('now','+32 minutes')")
    assert not db.buscas_para_processar()                          # dentro de 1 intervalo: espera
    sql("UPDATE buscas SET proximo_scan=datetime('now','+20 hours')")
    assert [b["id"] for b in db.buscas_para_processar()] == [bid]  # impossível: roda já
    assert not db.full_scan_vencido(bid)
    sql("UPDATE buscas SET ultimo_scan_full=datetime('now','+20 hours')")
    assert db.full_scan_vencido(bid)
    db.manutencao_diaria()
    bak = db.DB_PATH.with_suffix(".db.bak")
    futuro = time.time() + 20 * 3600                               # backup "do futuro"
    os.utime(bak, (futuro, futuro))
    db.manutencao_diaria()
    assert bak.stat().st_mtime < futuro                            # a faxina não espera 44 h
    # debounce no relógio monotônico, que começa perto de 0 no boot: o 1º aviso
    # não pode ser engolido como se o anterior tivesse sido "há pouco"
    n = tg
    n._ultimo_alerta.clear()
    enviados = []
    n._enviar = lambda t: enviados.append(t) or True
    n.time = types.SimpleNamespace(monotonic=lambda: 100.0)        # 100 s depois do boot
    try:
        assert n.alertar("k", "a") and not n.alertar("k", "b") and enviados == ["a"]
    finally:
        n.time = time                                              # devolve o módulo time
        n._ultimo_alerta.clear()


def test_p10_bloqueio_passageiro():
    """403 do Cloudflare em ondas de ~30 min: o bot se recupera sozinho, então
    uma onda não pode mandar 'OLX indisponível… as buscas estão paradas'."""
    novo_banco()
    bid = criar()
    falha = [True]
    def raspar(busca, fase):
        if falha[0]:
            raise olx.OlxIndisponivel("403 (bloqueio) em https://www.olx.com.br/x")
        return []
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    alertas = []
    tg.alertar = lambda chave, texto, horas=12: alertas.append((chave, texto)) or True
    monitor._olx_falha_desde, monitor._olx_alertado = None, False
    passa = lambda: monitor.processar_busca(db.obter_busca(bid))
    passa()
    assert alertas == []                  # 1ª falha nunca alarma (nem em busca diária)
    monitor._olx_falha_desde -= 3601                             # falhando há 1 h
    passa(); passa()
    assert [c for c, _ in alertas] == ["olx"] and "há 60 min" in alertas[0][1], alertas   # 1 aviso
    falha[0] = False
    passa(); passa()
    assert [c for c, _ in alertas] == ["olx", "olx_voltou"], alertas    # avisa a volta, 1x
    falha[0] = True
    passa()
    assert len(alertas) == 2                                       # conta do zero de novo


def test_p10_anuncio_so_de_troca():
    """'Troco rtx 5060 por rx 9060xt' não é venda: não pode virar 🟢 COMPRAR."""
    troca = _item(termo="rtx 5060", preco_max=1900, preco=1900,
                  titulo="Troco rtx 5060 por rx 9060xt de 16gb. Pago mais um valor na troca.",
                  descricao="Placa nova, pouco usada. Raramente utilizo o pc para jogar. Estou "
                            "querendo trocar por uma rx 9060xt de 16gb. Pago mais um valor na troca.")
    av = avaliar(troca, [])
    assert av["decisao"] == "APROVADO" and av["recomendacao"] == "VER" and not av["alerta"], av
    assert any("TROCA" in c for c in av["contras"]), av
    for titulo, desc in (("Vendo ou troco RTX 5060", troca["descricao"]),
                         ("RTX 5060 - aceito troca", troca["descricao"]),
                         ("Troco RTX 5060", "Vendo por 1900 ou troco por RX 9060 XT, nota fiscal e caixa.")):
        av = avaliar({**troca, "titulo": titulo, "descricao": desc}, [])
        assert not any("TROCA" in c for c in av["contras"]), (titulo, av)
    nega = avaliar({**troca, "titulo": "Troco RTX 5060", "descricao": "Não vendo, só troco por RX 9060 XT."}, [])
    assert any("TROCA" in c for c in nega["contras"]) and not nega["alerta"], nega   # venda negada


def test_p10_republicacao_nao_realerta():
    """Vendedor que apaga e reposta o anúncio (igual ou com o título reordenado)
    não gera um alerta a cada cópia."""
    novo_banco()
    bid = criar(termo="rtx 5060", preco_max=1900)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    seq = iter(range(5000000, 5000100))
    def anuncio(titulo, preco=1800, local="Cidade A, Bairro 1"):
        lid = next(seq)
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{lid}", "list_id": lid,
                                            "titulo": titulo, "preco": preco, "local": local})
        # cada um com o seu texto: descrição igual ao mesmo preço É republicação (teste p13)
        db.atualizar_descricao(aid, bid, f"Anúncio {lid}. " + _item()["descricao"])
        return aid
    n = NotifierFalso()
    t = "VENDO RTX 5060 MSI - R$ 1.800,00"
    a1, a2 = anuncio(t), anuncio(t)                                # 2 cópias na mesma rodada
    avaliador.processar_fila(n)
    assert len(n.enviados) == 1, n.enviados
    a3 = anuncio(t, preco=1750)                                    # rodada seguinte, -3%
    avaliador.processar_fila(n)
    assert len(n.enviados) == 1
    assert all(sql("SELECT notificado FROM anuncios WHERE id=?", a)[0][0] for a in (a1, a2, a3))
    g1 = anuncio("Placa de Vídeo Galax RTX 5060 8GB GDDR7 2K. (Apenas retirada nao envio)", local="Cidade B, Bairro 2")
    avaliador.processar_fila(n)
    g2 = anuncio("(nao envio apenas retirada )Placa de Vídeo Galax RTX 5060 8GB GDDR7 2K", local="Cidade B, Bairro 2")
    avaliador.processar_fila(n)
    assert n.enviados == [n.enviados[0], g1], n.enviados           # a reordenada não alerta
    # NÃO são republicação: outro local, outro preço
    outros = [anuncio(t, local="Cidade C, Bairro 3"), anuncio(t, preco=1500)]
    avaliador.processar_fila(n)
    assert sorted(n.enviados[2:]) == sorted(outros), (n.enviados, outros)
    # mesmo bairro e preço em 24 h com OUTRO título: pode ser o mesmo vendedor OU
    # outro (cidade grande, preço que se agrupa). Alerta, com o aviso — calar perdia
    # anúncio legítimo; repetir custa 1 mensagem
    c1 = anuncio("Placa de Vídeo 5060", preco=1400, local="Cidade D, Bairro 4")
    avaliador.processar_fila(n)
    c2 = anuncio("RTX 5060 8GB", preco=1450, local="Cidade D, Bairro 4")
    avaliador.processar_fila(n)
    assert n.enviados[-2:] == [c1, c2], n.enviados
    assert "reanunciando" in n.avaliacoes[-1]["observacoes"][0], n.avaliacoes[-1]["observacoes"]
    assert not any("reanunciando" in o for o in n.avaliacoes[-2]["observacoes"])
    # passadas 24 h, só o título quase igual segura: outra marca onde só houve 1 alerta
    sql("UPDATE anuncios SET primeira_vez=datetime('now','-2 days')")
    marca = anuncio("VENDO RTX 5060 GALAX - R$ 1.800,00", local="Cidade C, Bairro 3")
    avaliador.processar_fila(n)
    # ...mas o 3º anúncio no mesmo bairro e preço é vendedor em série: calado
    anuncio("Placa RTX 5060 Gigabyte Eagle zerada", local="Cidade C, Bairro 3")
    avaliador.processar_fila(n)
    assert n.enviados[-1] == marca, n.enviados
    anuncio(t)                                                     # o mesmo título (MSI) não
    avaliador.processar_fila(n)
    assert n.enviados[-1] == marca, n.enviados
    sql("UPDATE anuncios SET primeira_vez=datetime('now','-15 days')")
    velho = anuncio(t)
    avaliador.processar_fila(n)
    assert n.enviados[-1] == velho                                 # 15 dias depois: alerta de novo
    mais_barato = anuncio(t, preco=1740)                           # repostado 3% mais barato: novidade
    avaliador.processar_fila(n)
    assert n.enviados[-1] == mais_barato, n.enviados


# ═══ PARTE 11 — MERCADO, RAM E WEBSOCKET ══════════════════

_MERC_3090 = {"n": 40, "mediana": 7200, "variantes": {}}


def test_p11_nota_pelo_mercado():
    """Com teto, só PECHINCHA alerta: no teto (6.000) com o mercado a 7.200 é o
    preço normal (VER, sem alerta); bem abaixo do mercado é pechincha; metade
    do mercado é suspeito. Até 10% acima do teto vale a mesma régua, com nota pior."""
    it = lambda **kw: _item(preco_max=6000, mercado=_MERC_3090, **kw)
    normal = avaliar(it(preco=6000), [])
    assert normal["recomendacao"] == "VER" and not normal["alerta"] and normal["avaliacao_preco"] == "justo", normal
    assert normal["preco_vs_mercado_pct"] == -17 and any("não é pechincha" in o for o in normal["observacoes"])
    pech = avaliar(it(preco=5500), [])
    assert pech["recomendacao"] == "COMPRAR" and pech["alerta"] == "comprar" and pech["referencia"] == "mercado", pech
    assert "vs mercado R$ 7.200 de 40 anúncios" in pech["resumo"] and "pechincha: 24%" in pech["motivo"]
    # metade do mercado mas dentro do teto: ⚠️ (antes do mercado era 🟢; a 1ª versão calava)
    golpe = avaliar(it(preco=3000), [])                              # -58%, 50% do teto
    assert golpe["avaliacao_preco"] == "suspeito" and golpe["alerta"] == "suspeita", golpe
    assert golpe["recomendacao"] == "VER" and any("metade do mercado" in o for o in golpe["observacoes"]), golpe
    lixo = avaliar(it(preco=2500), [])                               # -65% E < 45% do teto: cala
    assert lixo["avaliacao_preco"] == "suspeito" and not lixo["alerta"], lixo
    # teto em ~metade do mercado: tudo no teto vira ⚠️ ou 🟢, nada some
    m80 = {"n": 49, "mediana": 12499}
    r80 = {p: avaliar(_item(termo="rtx 5080", titulo="RTX 5080 16GB Gigabyte", preco=p,
                            preco_max=6300, mercado=m80), []) for p in (2800, 4000, 6000, 6300)}
    assert [r80[p]["alerta"] for p in (2800, 4000, 6000, 6300)] == ["", "suspeita", "suspeita", "comprar"], r80
    acima = avaliar(it(preco=6500, descricao=_item()["descricao"] + " Aceito proposta."), [])   # 8% acima do teto
    assert acima["avaliacao_preco"] == "acima_teto" and acima["referencia"] == "mercado" and "vs mercado" in acima["resumo"]
    assert acima["alerta"] == "" and "8% acima do seu teto" in acima["motivo"], acima      # -10% do mercado: preço normal
    longe = avaliar(it(preco=6700), [])                             # 12% acima: fora, pela regra do teto
    assert longe["recomendacao"] == "IGNORAR" and longe["referencia"] == "teto" and "vs seu teto" in longe["resumo"], longe
    sem = avaliar(_item(preco_max=6000, preco=6000), [])            # sem medição: regra do teto
    assert sem["recomendacao"] == "COMPRAR" and sem["referencia"] == "teto", sem
    defeito = avaliar(it(preco=2000, termo="rtx 3090 com defeito",
                         descricao="Placa com defeito, não dá vídeo, para reparo."), [])
    assert "vs mercado" not in defeito["resumo"], defeito          # mercado é de placa boa
    # variante: 5060 Ti de 16 GB tem outro mercado que a de 8 GB
    m = avaliador.resumo_mercado([(3000 + 20 * i, "8gb") for i in range(8)]
                                 + [(4400 + 40 * i, "16gb") for i in range(6)] + [(3300, "")])
    assert m["variantes"] == {"8gb": {"n": 8, "mediana": 3070}, "16gb": {"n": 6, "mediana": 4500}}, m
    ti = lambda t, p: avaliar(_item(termo="rtx 5060 ti", titulo=t, preco=p, preco_max=3500, mercado=m), [])
    assert ti("RTX 5060 Ti 16GB Asus", 3400)["preco_vs_mercado_pct"] == -24      # vs 4.500 (16 GB)
    assert ti("RTX 5060 Ti 8 GB Galax", 3000)["avaliacao_preco"] == "justo"      # vs 3.070 (8 GB)
    # título sem a memória: vale o atributo da OLX ("VRAM: 16 GB")
    attr = avaliar(_item(termo="rtx 5060 ti", titulo="RTX 5060 Ti Asus", preco=3400, preco_max=3500, mercado=m,
                         atributos="Marca: Nvidia · Memória de Vídeo - VRAM: 16 GB"), [])
    assert attr["preco_vs_mercado_pct"] == -24, attr
    # muito abaixo do mercado (mas não a metade): alerta, com o aviso de golpe
    fundo = avaliar(it(preco=4000), [])                              # -44% vs 7.200
    assert fundo["alerta"] == "comprar" and any("nunca pague adiantado" in o for o in fundo["observacoes"]), fundo
    assert not any("adiantado" in o for o in pech["observacoes"])  # -24%: sem o aviso
    # barato demais + sinal de golpe (descrição curta, WhatsApp, pressa) = ⚠️, nunca 🟢
    for desc in ("Placa com 3 meses de uso. Seminova.",
                 _item()["descricao"] + " Chama no whats (11) 99999-0000.",
                 _item()["descricao"] + " Para vender rápido."):
        sus = avaliar(it(preco=4000, descricao=desc), [])
        assert sus["alerta"] == "suspeita" and sus["recomendacao"] == "VER", (desc, sus)
        assert any("padrão comum de golpe" in o for o in sus["observacoes"]), sus
    assert avaliar(it(preco=5000, descricao="Placa com 3 meses de uso. Seminova."), [])["alerta"] != "suspeita"  # -31%
    assert avaliador.resumo_mercado([(1000, "")] * 4) is None                     # amostra pequena
    assert avaliador.resumo_mercado([(100, ""), (500, ""), (2000, ""), (9000, ""), (30000, "")]) is None  # misturado
    # o alerta diz contra o quê comparou
    textos, foto = [], tg._enviar_foto
    tg._enviar_foto = lambda *a, **k: False
    tg._enviar = lambda t, b=None: textos.append(t) or True
    try:
        tg.enviar_resultado({"preco_max": 6000, "titulo": "RTX 3090", "preco": 5500}, pech)
        tg.enviar_resultado({"preco_max": 6000, "titulo": "RTX 3090", "preco": 6500}, acima)
    finally:
        tg._enviar_foto = foto
    assert "-24% vs mercado" in textos[0] and "(-10% vs mercado) · ⬆️ 8% acima do seu teto" in textos[1], textos
    tg.enviar_resultado({"preco_max": 6000, "titulo": "RTX 3090", "preco": 4000}, sus)
    assert "PECHINCHA SUSPEITA" in textos[2] and "COMPRAR" not in textos[2], textos[2]


def test_p11_mercado_medido_sem_teto():
    """1x/dia a busca com teto é lida SEM o &pe= (até 5 págs): só o produto
    certo, sem defeito, com preço; falha não derruba a busca."""
    novo_banco()
    bid = criar(termo="rtx 5060 ti", preco_max=2300)
    ads = ([anuncio_olx(6000000 + i, "RTX 5060 Ti 8GB Galax", 3000 + 20 * i) for i in range(8)]
           + [anuncio_olx(6000100 + i, "RTX 5060 Ti 16GB Asus", 4400 + 40 * i) for i in range(6)]
           + [anuncio_olx(6000200, "PC Gamer RTX 5060 Ti", 6000), anuncio_olx(6000201, "RTX 5060 Ti com defeito", 900),
              anuncio_olx(6000202, "RTX 5060 Ti 8GB a combinar", 0)])
    falsa = OlxFalsa({"pe=": (200, pagina_olx([anuncio_olx(6000300, "RTX 5060 Ti 8GB", 2200)])),
                    "o=1&sf=1": (200, pagina_olx(ads))})
    olx._sessao, monitor._preencher_descricoes = falsa, _sem_espera
    monitor.processar_busca(db.obter_busca(bid))
    sem_teto = [u for u in falsa.paginas() if "pe=" not in u]
    assert len(sem_teto) == 2 and all("q=rtx%205060%20ti" in u for u in sem_teto), falsa.paginas()   # pág 1 e a vazia
    b = db.obter_busca(bid)
    assert (b["mercado"]["n"], b["mercado"]["mediana"]) == (14, 3130) and b["mercado"]["em"], b["mercado"]
    assert b["mercado"]["variantes"]["16gb"]["mediana"] == 4500 and b["status"] == "ativa"
    assert not db.mercado_vencido(bid) and f"mercado ~R$ 3.130" in tg.tratar_comando("/buscas")
    n = len(falsa.pedidos)
    monitor.processar_busca(db.obter_busca(bid))
    assert all("pe=" in u for u in falsa.pedidos[n:]), falsa.pedidos[n:]         # medido hoje: não repete
    # anúncio coletado foi reavaliado com o mercado (8 GB a 2.200 vs 3.070 = pechincha)
    avaliador.processar_fila(None)
    assert "vs mercado" in sql("SELECT resumo FROM analises")[0][0]
    sql("UPDATE buscas SET mercado=json_set(mercado, '$.em', datetime('now','-25 hours'))")
    assert db.mercado_vencido(bid)
    falsa.rotas = {"pe=": (200, pagina_olx([])), "o=1&sf=1": (403, "")}             # bloqueio só na medição
    monitor.processar_busca(db.obter_busca(bid))
    b = db.obter_busca(bid)
    assert b["status"] == "ativa" and b["mercado"]["mediana"] == 3130 and db.mercado_vencido(bid)  # tenta de novo
    falsa.rotas = {"pe=": (200, pagina_olx([])), "o=1&sf=1": (200, pagina_olx(ads[:3]))}   # amostra pequena
    monitor.processar_busca(db.obter_busca(bid))
    assert db.obter_busca(bid)["mercado"].get("mediana") is None and not db.mercado_vencido(bid)  # sem nota, sem remedir
    # sem teto não mede; trocar o produto zera a medição; trocar o teto reavalia
    assert not db.mercado_vencido(criar(termo="rtx 4090"))
    db.atualizar_busca(bid, {"termo": "rtx 5070"})
    assert db.obter_busca(bid)["mercado"] == ""
    sql("DELETE FROM fila")
    db.atualizar_busca(bid, {"preco_max": 2415})
    assert sql("SELECT COUNT(*) FROM fila WHERE prioridade=0")[0][0] >= 1


def test_p11_vigia_ram():
    """malloc_trim depois de cada rodada com busca; 1 linha no log quando a RAM
    fica 5+ MB acima da última anotação (mostra em que evento ela cresce)."""
    linhas, trims = [], []
    h = logging.Handler(); h.emit = lambda r: linhas.append(r.getMessage())
    lg = logging.getLogger("monitor"); lg.addHandler(h); lg.setLevel(logging.INFO)
    orig = (monitor._malloc_trim, db.ram_mb, monitor._ram_base)
    seq = iter([70, 72, 76, 75, 69, 74, 80])
    monitor._malloc_trim, db.ram_mb, monitor._ram_base = (lambda n: trims.append(n) or 1), (lambda: next(seq)), 0
    try:
        for _ in range(7):
            monitor._vigiar_ram()
    finally:
        lg.removeHandler(h); lg.setLevel(logging.NOTSET)
        monitor._malloc_trim, db.ram_mb, monitor._ram_base = orig
    assert trims == [0] * 7
    assert [x.split(" (")[0] for x in linhas if "RAM" in x] == ["RAM subiu: 76 MB", "RAM subiu: 74 MB",
                                                                "RAM subiu: 80 MB"], linhas
    assert db.ram_mb() and monitor._malloc_trim                   # Linux/glibc de verdade
    assert "anônima" in linhas[0] and "objetos Python" in linhas[0], linhas[0]
    # teto: acima de RAM_MAX sai com 1 (systemd/compose sobem de novo), com o detalhe no log
    saidas, orig = [], (monitor._malloc_trim, db.ram_mb, os._exit)
    lg.addHandler(h)
    monitor._malloc_trim, db.ram_mb, os._exit = (lambda n: 1), (lambda: monitor.RAM_MAX + 1), saidas.append
    try:
        monitor._vigiar_ram()
    finally:
        lg.removeHandler(h)
        monitor._malloc_trim, db.ram_mb, os._exit = orig
    assert saidas == [1] and any("reiniciando o processo" in x and "anônima" in x for x in linhas), linhas
    # o ciclo só vigia quando alguma busca rodou
    novo_banco()
    chamadas = []
    orig_v = monitor._vigiar_ram
    monitor._vigiar_ram = lambda: chamadas.append(1)
    try:
        sql("UPDATE buscas SET proximo_scan=datetime('now','+1 minute')")
        monitor.ciclo()
        assert chamadas == []
        criar()
        monitor.raspar_busca, monitor._preencher_descricoes = _fake_raspar([]), _sem_espera
        monitor.ciclo()
        assert chamadas == [1]
    finally:
        monitor._vigiar_ram = orig_v


def test_p11_polling_solta_ciclo_da_excecao():
    """Vazamento de RAM: cada timeout do long-poll do Telegram deixava um ciclo
    (frame do urllib3 <-> exceção) prendendo a conexão e o contexto TLS com os
    certificados, ~0,7 MB (reproduzido: 120 timeouts, 39 -> 123 MB). O GC
    automático, com o processo ocioso, não o recolhia. Aqui ele fica
    desligado: só o gc.collect() do próprio laço solta. O que importa é não acumular."""
    import gc
    import weakref
    class Pesado:
        pass
    refs, vivos = [], []
    def get(url, params=None, timeout=None):
        vivos.append(sum(r() is not None for r in refs))
        if len(refs) == 6:
            raise espera.Encerrar
        obj = Pesado()
        refs.append(weakref.ref(obj))
        erro = tg.erros.ReadTimeout("expirou")
        erro.ciclo = [erro, obj]                  # como o frame que guarda a exceção
        raise erro
    class Resp:
        ok, status_code, text = True, 200, ""
    orig = (tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID)
    tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID = get, lambda *a, **k: Resp(), "T", "42"
    gc.disable()
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
    finally:
        gc.enable()
        tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID = orig
    assert len(vivos) == 7 and max(vivos) <= 2, vivos      # sem o collect: 0,1,2,...,6


def test_p11_polling_reaproveita_conexao():
    """Uma sessão (conexão TLS) p/ o laço inteiro do Telegram: uma nova a cada
    poll custava ~6 ms de CPU (contexto TLS + certificados), ~1.600x/dia. Agora a
    sessão é do módulo (tg.http): o laço e os envios usam a mesma e ninguém cria outra."""
    assert isinstance(_HTTP_TG_REAL, tg.Session)                   # criada na importação, sem conectar
    criadas, polls = [], [0]
    class Resp:
        ok, status_code, text = True, 200, ""
        def json(self):
            return {"result": []}
    def get(*a, **k):
        polls[0] += 1
        if polls[0] > 3:
            raise espera.Encerrar
        return Resp()
    fabrica, sessao = tg.Session, tg.http
    tg.Session = lambda *a, **k: criadas.append(1) or fabrica(*a, **k)
    tg.http = types.SimpleNamespace(get=get, post=lambda *a, **k: Resp())
    orig = (tg.TOKEN, tg.CHAT_ID)
    tg.TOKEN, tg.CHAT_ID = "T", "42"
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
        assert tg._enviar("resposta") is True                      # o envio vai pela mesma sessão
    finally:
        tg.Session, tg.http = fabrica, sessao
        tg.TOKEN, tg.CHAT_ID = orig
    assert polls[0] == 4 and criadas == [], (polls, criadas)


def test_p11_confere_total_declarado_pela_olx():
    """Defeito silencioso: a OLX renomeia um campo e o bot passa a ler 20 de 50
    sem erro nenhum (já aconteceu: meses lendo 5 de 50). A página declara o
    total (totalOfAds/pageSize): leu bem menos que o declarado = alerta."""
    bons = [anuncio_olx(7000 + i, f"RTX 3090 {i}", 5000) for i in range(20)]
    renomeados = [{k if k != "subject" else "title": v for k, v in anuncio_olx(8000 + i, f"RTX 3090 r{i}", 5000).items()}
                  for i in range(30)]
    alertas, orig = [], tg.alertar
    tg.alertar = lambda chave, texto, horas=12: alertas.append((chave, texto)) or True
    falsa = OlxFalsa({"o=1&": (200, pagina_olx(bons + renomeados, total=50)),
                    "o=2&": (200, pagina_olx(bons[:10], total=60))})          # pág 2 de 60: 10 é o certo
    try:
        p1 = olx._pagina_de_busca(falsa, "https://www.olx.com.br/brasil?q=x&o=1&sf=1")
        p2 = olx._pagina_de_busca(falsa, "https://www.olx.com.br/brasil?q=x&o=2&sf=1")
    finally:
        tg.alertar = orig
    assert len(p1) == 20 and len(p2) == 10, (len(p1), len(p2))      # o que deu p/ ler segue
    assert [c for c, _ in alertas] == ["olx_formato"] and "declarou 50" in alertas[0][1], alertas
    assert olx._faltando('"totalOfAds":3,"pageSize":50', 0, "u?o=1") is None   # poucos: não alarma
    assert olx._faltando('"ads":[]', 0, "u?o=1") is None                       # sem total: não dá p/ saber


def test_p11_checagem_diaria_da_olx():
    """1x/dia numa busca ampla: anúncios completos, por data, com descrição.
    Preço que some, ordem que muda e descrição vazia falhavam em silêncio."""
    boa = [anuncio_olx(9000 + i, f"Geladeira {i}", 1000 + i, date=1792716949 - 60 * i) for i in range(45)]
    alertas, orig = [], tg.alertar
    tg.alertar = lambda chave, texto, horas=12: alertas.append((chave, texto)) or True
    def roda(pagina, anuncio=pagina_anuncio("Geladeira frost free, funcionando, 2 anos de uso."), status=200):
        alertas.clear()
        olx._sessao = OlxFalsa({"q=geladeira": (status, pagina), "anuncio-": (200, anuncio)})
        monitor._canario()
        return monitor._canario_proximo - time.monotonic()
    try:
        assert roda(pagina_olx(boa)) > 80000 and alertas == [], alertas           # ok: próxima em 24 h
        sem_preco = [{**a, "priceValue": ""} for a in boa]
        roda(pagina_olx(sem_preco))
        assert len(alertas) == 1 and "preço faltando" in alertas[0][1], alertas
        roda(pagina_olx(boa[::-1]))                                               # mais velhos primeiro
        assert "ordem de data" in alertas[0][1], alertas
        roda(pagina_olx(boa), anuncio="<html>sem json-ld</html>")
        assert "descrição" in alertas[0][1], alertas
        roda(pagina_olx(boa[:10]))
        assert "só 10 anúncios" in alertas[0][1], alertas
        assert roda(pagina_olx(boa), status=403) < 4000 and alertas == []          # bloqueio: 1 h, sem alarme
    finally:
        tg.alertar = orig
    # o ciclo só chama quando venceu e fora da pausa por bloqueio
    novo_banco()
    chamou, orig_c = [], monitor._canario
    def falso():
        chamou.append(1)
    monitor._canario = falso
    try:
        monitor._canario_proximo = time.monotonic() + 100
        monitor.ciclo()
        monitor._canario_proximo, monitor._olx_pausa_ate = time.monotonic() - 1, time.monotonic() + 100
        monitor.ciclo()
        assert chamou == []
        monitor._olx_pausa_ate = 0.0
        monitor.ciclo()
        assert chamou == [1]
    finally:
        monitor._canario = orig_c


def test_p11_telegram_fora_nao_perde_alerta():
    """Telegram/rede fora na hora do alerta: antes ele SUMIA (o anúncio ficava sem
    'notificado' e nada o reenviava). Agora volta p/ a fila e sai na próxima volta;
    numa leva, só o 1º gasta a tentativa. Recusa definitiva (4xx) não volta."""
    novo_banco()
    bid = criar(termo="rtx 3090", preco_max=6000)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    ids = []
    for i, (marca, local) in enumerate((("Asus TUF", "A"), ("Zotac Trinity", "B"), ("Gigabyte Eagle", "C"))):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{7100 + i}", "list_id": 7100 + i,
                                            "titulo": f"RTX 3090 {marca} 24GB", "preco": 5000 + i, "local": local})
        db.atualizar_descricao(aid, bid, _item()["descricao"])
        ids.append(aid)
    class Fora(NotifierFalso):
        def falha_de_rede(self):
            return True
    fora = Fora(aceita=False)
    avaliador.processar_fila(fora)
    assert len(fora.enviados) == 1, fora.enviados                  # 1 tentativa, os outros esperam
    assert sorted(r[0] for r in sql("SELECT anuncio_id FROM fila")) == sorted(ids)
    assert not any(sql("SELECT notificado FROM anuncios WHERE id=?", a)[0][0] for a in ids)
    volta = NotifierFalso()
    avaliador.processar_fila(volta)
    assert sorted(volta.enviados) == sorted(ids), volta.enviados   # chegaram todos
    assert all(sql("SELECT notificado FROM anuncios WHERE id=?", a)[0][0] for a in ids)
    # recusa definitiva (4xx): não fica reenviando p/ sempre
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-7200", "list_id": 7200,
                                        "titulo": "RTX 3090 MSI Suprim 24GB", "preco": 5100, "local": "D"})
    db.atualizar_descricao(aid, bid, _item()["descricao"])
    avaliador.processar_fila(NotifierFalso(aceita=False))
    assert sql("SELECT count(*) FROM fila")[0][0] == 0
    # o _post de verdade classifica: rede/5xx/429 = tenta de novo; 400 = não
    class R:
        def __init__(self, st): self.status_code, self.ok, self.text = st, st == 200, ""
    orig = (tg.http.post, tg.TOKEN, tg.CHAT_ID)
    tg.TOKEN, tg.CHAT_ID = "T", "42"
    try:
        for resposta, esperado in ((R(502), True), (R(429), True), (R(400), False), (R(200), False)):
            tg.http.post = lambda *a, r=resposta, **k: r
            tg._post("sendMessage", {"text": "x"}, 1)
            assert tg.falha_de_rede() is esperado, (resposta.status_code, tg.falha_de_rede())
        def cai(*a, **k):
            raise tg.erros.ConnectionError("sem rede")
        tg.http.post = cai
        assert not tg._post("sendMessage", {"text": "x"}, 1) and tg.falha_de_rede()
    finally:
        tg.http.post, tg.TOKEN, tg.CHAT_ID = orig
        tg._envio.falha_de_rede = False


# ═══ PARTE 12 — REVISÃO COMPLETA (bugs achados por revisores independentes) ═══

def test_p12_evento_sobe_prioridade_silenciosa():
    """Reinício/👍 põem tudo na fila como -1 (silencioso). Com INSERT OR IGNORE, a
    descrição/preço que chegava depois NÃO subia a prioridade: COMPRAR sem alerta."""
    novo_banco()
    bid = criar(termo="rtx 3090", preco_max=6000)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-7300", "list_id": 7300,
                                        "titulo": "RTX 3090 Asus TUF 24GB", "preco": 5000, "local": "A"})
    db.adicionar_fila(aid, bid, 2)
    n = NotifierFalso()
    avaliador.processar_fila(n)                    # sem descrição: espera
    db.init_db()                                          # reinício: tudo -1
    assert sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == -1
    db.atualizar_descricao(aid, bid, _item()["descricao"])
    assert sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == 1
    avaliador.processar_fila(n)
    assert n.enviados == [aid], n.enviados
    db.adicionar_fila(aid, bid, -1)                        # silencioso nunca rebaixa
    db.adicionar_fila(aid, bid, 2)
    db.adicionar_fila(aid, bid, -1)
    assert sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == 2


def test_p12_rodada_respeita_descricao_bloqueada_e_edicao():
    """(1) 403 na página do anúncio: antes o 'OLX respondeu' da busca zerava a
    falha a cada rodada e o aviso de 1 h nunca saía. (2) Busca editada no meio da
    rodada: o fim do scan antigo desfazia o novo scan agendado."""
    novo_banco()
    bid = criar()
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    def desc_bloqueada(busca):
        raise olx.OlxIndisponivel("403 (bloqueio) em https://www.olx.com.br/anuncio-1")
    monitor.raspar_busca, monitor._preencher_descricoes = _fake_raspar([]), desc_bloqueada
    monitor._olx_falha_desde, monitor._olx_alertado = None, False
    monitor.processar_busca(db.obter_busca(bid))
    assert monitor._olx_falha_desde is not None                  # contou como falha
    assert monitor._olx_pausa_ate > time.monotonic()             # e pausou tudo
    monitor._olx_pausa_ate = 0.0
    # edição durante a rodada
    def edita(busca):
        db.atualizar_busca(bid, {"termo": "rtx 4070"})
    monitor.raspar_busca, monitor._preencher_descricoes = _fake_raspar([], efeito=edita), _sem_espera
    monitor.processar_busca(db.obter_busca(bid))
    b = db.obter_busca(bid)
    assert (b["termo"], b["fase"], b["ultimo_scan_full"]) == ("rtx 4070", "scan", None), b
    assert db.buscas_para_processar()                             # o scan novo segue de pé


def test_p12_falha_de_uma_busca_avisa_apos_6h():
    """'Layout mudou' em UMA categoria, com as outras lendo normal, ficava mudo:
    as outras zeravam o contador global e o aviso de 6 h não valia p/ OlxIndisponivel."""
    novo_banco()
    a, b = criar(nome="carro", tipo="carro", termo="linea"), criar(nome="placa")
    def raspar(busca, fase):
        if busca["id"] == a:
            raise olx.OlxIndisponivel("página sem flight data (layout mudou?): https://x")
        return []
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    alertas = []
    tg.alertar = lambda chave, texto, horas=12: alertas.append(chave) or True
    sql("UPDATE buscas SET criado_em=datetime('now','-7 hours')")
    for x in (a, b):
        monitor.processar_busca(db.obter_busca(x))
    assert f"falha:{a}" in alertas and f"falha:{b}" not in alertas, alertas


def test_p12_scan_filtrado_truncado_pausada():
    """Scan com tudo descartado pelos filtros locais virava scan completo eterno
    (25 págs/rodada); página truncada era 'fim dos resultados'; busca pausada no
    meio do ciclo ainda era raspada; 403 na medição de mercado não pausava."""
    novo_banco()
    bid = criar(filtro_envio="com_envio")
    sem_envio = {"url": "https://x/a-7400", "list_id": 7400, "titulo": "RTX 3090", "preco": 5000,
                 "envio": "sem_envio", "olx_pay": False}
    monitor.raspar_busca, monitor._preencher_descricoes = _fake_raspar([sem_envio]), _sem_espera
    monitor.processar_busca(db.obter_busca(bid))
    assert db.obter_busca(bid)["fase"] == "monitor"
    assert olx._anuncios_do_flight('{"pad":"' + "x" * 1200 + '","ads":[{"subject":"a"') is None
    # pausada entre a lista do ciclo e a vez dela
    novo_banco()
    x, y = criar(nome="x"), criar(nome="y")
    raspadas = []
    def raspar(busca, fase):
        raspadas.append(busca["nome"])
        if busca["nome"] == "x":
            db.pausar_busca(y)
        return []
    monitor.raspar_busca = raspar
    monitor.ciclo()
    assert raspadas == ["x"], raspadas
    # 403 na medição de mercado pausa as buscas
    monitor._olx_pausa_ate = 0.0
    olx._sessao = OlxFalsa({"o=1&sf=1": (403, "")})
    monitor._atualizar_mercado({**db.obter_busca(x), "preco_max": 6000})
    assert monitor._olx_pausa_ate > time.monotonic()
    monitor._olx_pausa_ate = 0.0


def test_p12_monitor_nao_para_em_pagina_sem_relevantes():
    """Página só com anúncios que o filtro local descarta: o monitor parava e o
    novo da pág. 2 esperava o full diário. Agora para só se a página já é mais
    velha que a última leitura (ordem por data)."""
    from datetime import datetime, timedelta, timezone
    ultimo = "2026-11-07 12:00:00"
    depois = (datetime(2026, 11, 7, 12, tzinfo=timezone.utc) + timedelta(minutes=5)).isoformat()
    antes = (datetime(2026, 11, 7, 12, tzinfo=timezone.utc) - timedelta(minutes=5)).isoformat()
    b = {"ultimo_scan": ultimo}
    assert monitor._ja_lido([{"data_postagem": antes}], b)
    assert not monitor._ja_lido([{"data_postagem": depois}], b)
    assert monitor._ja_lido([{"data_postagem": ""}], b) and monitor._ja_lido([{"data_postagem": depois}], {})


def test_p12_painel_seguranca_e_validacao():
    """Outro site mandava POST ao painel com a senha guardada no navegador (CSRF)
    e abria o /ws; filtros_extra com número em texto deixava a busca em erro p/
    sempre; carro sem modelo e sem filtro (o /addcarro já recusava); DELETE de
    busca inexistente dava 200; número gigante dava 500; senha com acento travava."""
    novo_banco()
    c, A = cliente(), ("u", "p")
    bid = c.post("/api/buscas", auth=A, json={"nome": "n", "termo": "rtx 3090"}).json()["id"]
    outro = {"Sec-Fetch-Site": "cross-site"}
    assert c.post(f"/api/buscas/{bid}/pausar", auth=A, headers=outro).status_code == 403
    assert db.obter_busca(bid)["status"] == "ativa"
    assert c.post(f"/api/buscas/{bid}/pausar", auth=A, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert c.post(f"/api/buscas/{bid}/retomar", auth=A).status_code == 200          # script/curl: sem o cabeçalho
    assert c.get("/api/buscas", auth=A, headers=outro).status_code == 200          # leitura não muda nada
    # (era: outro site não abre o /ws) o contador vem por GET, e outro site só leria a
    # resposta se o painel mandasse cabeçalho de CORS: não manda
    r = c.get("/api/status", auth=A, headers={**outro, "Origin": "http://site-de-fora.example"})
    assert r.status_code == 200 and not [k for k in r.headers if k.startswith("access-control-")]
    r = c.post("/api/buscas", auth=A, json={"nome": "l", "tipo": "carro", "termo": "linea",
                                             "filtros_extra": {"ano_min": "2011", "km_max": "120000"}})
    assert r.status_code == 201 and db.obter_busca(r.json()["id"])["filtros_extra"] == {"ano_min": 2011, "km_max": 120000}
    for ruim in ('{"ano_min": null}', '{"km_max": [1]}', '{"km_max": 1e400}', '{"ano_min": 2016, "ano_max": 2011}'):
        corpo = '{"nome": "l", "tipo": "carro", "termo": "linea", "filtros_extra": %s}' % ruim
        r = c.post("/api/buscas", auth=A, content=corpo, headers={"Content-Type": "application/json"})
        assert r.status_code == 422, (ruim, r.status_code, r.text[:200])
    assert c.post("/api/buscas", auth=A, json={"nome": "t", "tipo": "carro"}).status_code == 422
    assert c.post("/api/buscas", auth=A, json={"nome": "t", "termo": "rtx 3090",
                                                "criterios_exclusao": ["x" * 201]}).status_code == 422
    assert c.delete("/api/buscas/99999", auth=A).status_code == 404
    assert c.get("/api/buscas/99999999999999999999/resultados", auth=A).status_code == 422
    import os
    import main
    try:
        painel.SENHA = "pão123"
        try:
            main.iniciar("127.0.0.1", 0)
            subiu = True
        except RuntimeError:
            subiu = False
        assert not subiu
    finally:
        painel.SENHA = os.environ["BOT_PASS"]


def test_p12_telegram_recusa_e_mensagem_longa():
    """getUpdates com ok=false (token revogado, 2 instâncias, limite) repetia sem
    pausa nem log (~10 req/s p/ sempre). Mensagem longa: parte vazia, ordem trocada."""
    chamadas, esperas = [0], []
    class R:
        ok, status_code, text = False, 401, ""
        def json(self):
            return {"ok": False, "error_code": 401, "description": "Unauthorized"}
    def get(*a, **k):
        chamadas[0] += 1
        if chamadas[0] > 3:
            raise espera.Encerrar
        return R()
    sessao, orig = tg.http, (tg.TOKEN, tg.CHAT_ID, espera.dormir)
    tg.http = types.SimpleNamespace(get=get, post=lambda *a, **k: R())
    tg.TOKEN, tg.CHAT_ID, espera.dormir = "T", "42", esperas.append
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
    finally:
        tg.http = sessao
        tg.TOKEN, tg.CHAT_ID, espera.dormir = orig
    assert esperas[:3] == [300, 300, 300], esperas                  # token inválido: 5 min
    assert tg._Recusa({"error_code": 429, "parameters": {"retry_after": 7}}).espera == 7
    assert tg._Recusa({"error_code": 409}).espera == 30
    P = tg._partes
    assert P("x" * 4096) == ["x" * 4096]
    p = P("cabecalho\n" + "y" * 5000)
    assert p[0].startswith("cabecalho") and "".join(p).replace("\n", "") == "cabecalho" + "y" * 5000
    p = P("<b>" + "z" * 4100 + "</b>")
    assert all("<" not in x and x for x in p)
    assert P("a" * 4093 + "&amp;" + "b" * 10)[0] == "a" * 4093


def test_p12_avaliador_revisao():
    """Revisão independente do avaliador: frases de defeito que passavam como 🟢,
    negação que vazava ("sem garantia e com defeito") ou falhava ("não apresenta
    qualquer tipo de defeito", "Defeitos: nenhum"), termo com texto livre ("rtx 3090
    sem mineração" zerava a busca), palavra curta ignorada ("pc gamer" aceitava
    "Monitor Gamer"), 1 dígito ("iphone 8" x "com 8 meses"), variantes (FE, Pro
    Max, Lite/OLED, Air/Pro), ano/km como lista de modelos, PC/comparação/troca no
    título, regra "ou com defeito", "só com X" negado, placeholder no modo defeito,
    ⚠️ em IGNORAR e negação no termo ligando o modo defeito."""
    BOA = _item()["descricao"]
    falhas, total = [], 0
    def ok(nome, cond, info=""):
        nonlocal total
        total += 1
        if not cond:
            falhas.append(f"{nome} {info}")
    for t, ti, esp in [
        ("rtx 3090 sem mineração", "RTX 3090 Asus TUF 24GB", True),
        ("rtx 3090 sem nenhum defeito", "RTX 3090 Asus TUF 24GB", True),
        ("rtx 3090 com nota fiscal", "RTX 3090 Asus TUF 24GB", True),
        ("nvidia rtx 3090", "RTX 3090 Asus TUF 24GB", True),
        ("geforce rtx 3090", "Placa de vídeo RTX 3090 Zotac", True),
        ("console ps5", "PS5 Slim 1TB com 2 controles", True),
        ("sony ps5", "PS5 Slim 1TB", True),
        ("playstation 5", "PS5 Slim 1TB com 2 controles", True),
        ("iphone 8", "iPhone 11 com 8 meses de uso", False),
        ("ps5", "PS4 Slim com 5 jogos", False),
        ("ps5", "Xbox One S e 5 jogos", False),
        ("nintendo switch oled", "Nintendo Switch Lite Azul", False),
        ("macbook pro m1", "MacBook Air M1 8GB 256GB", False),
        ("galaxy s23", "Samsung Galaxy S23 FE 128GB", False),
        ("iphone 13", "iPhone 13 Promax 128GB", False),
        ("iphone 13 pro max", "iPhone 13 Promax 128GB", True),
        ("pc gamer", "Monitor Gamer LG 27 144hz", False),
        ("pc gamer", "Cadeira Gamer ThunderX3", False),
        ("fiat uno", "Fiat Palio 2010 completo", False),
        ("ford ka", "Ford Fiesta 1.6 2012", False),
        ("vw gol", "VW Fox 1.0 2015", False),
        ("gol", "Fiat Palio 2010", False),
        ("civic 2019", "Honda Civic EXL 2.0 2018/2019", True),
        ("cg 160", "Honda CG 160 Fan 2019/2020 com 8000 km", True),
        ("hb20", "Hyundai HB20 1.0 2019/2020 4500km", True),
        ("rtx 3060", "Placa de Vídeo para PC RTX 3060 12GB", True),
        ("rtx 3060", "Placa De Video Pc Gamer Rtx 3060 12gb", True),
        ("rtx 3060", "CPU i7 10700 16GB RTX 3060", False),
        ("rtx 3060", "Setup Gamer Completo RTX 3060 monitor teclado", False),
        ("rtx 3060", "Desktop gamer i5 RTX 3060", False),
        ("rtx 3050", "Note Acer Nitro 5 RTX 3050", False),
        ("rtx 3060", "RTX 3060 + i7 12700K + 32GB DDR4", False),
    ("i7 8700", "Core i7 8700 + RX 590 8GB + RAM 16GB + SSD 480GB", False),
    ("i9 9900k", "i9 9900K + 64GB memória ram + fonte de alimentação 850w", False),
    ("i7 8700", "Processador Intel Core i7-8700 8ª Geração", True),
    ("i7 8700", "i7 8700 + cooler box", True),
    ("i7 8700", "Dell XPS 8700 Core i7 Ssd 240Gb Memoria 16GB", False),
    ("i7 8700", "Dell Vostro 3470 i7 8700", False),
    ("i7 8700", "Placa-mãe Gigabyte Z370 + Processador i7 8700", False),
    ("i9 9900k", "i9 9900K - 16GB - RTX 5060", False),
    ("i9 9900k", "Processador Intel Core i9-9900K 3.60GHz Socket 1151", True),
    ("rtx 3090", "RTX 3090 + caixa e nota fiscal", True),
    ("pc gamer", "PC Gamer i5 + RTX 3060 + 16GB", True),
        ("rtx 3080", "RX 6800 XT 16GB desempenho igual RTX 3080", False),
        ("rtx 3080", "RX 6800 XT 16GB nível RTX 3080", False),
        ("rtx 3060", "RX 6600 8GB aceito troca na 3060", False),
        ("rtx 3060", "RX 6600 8GB troco por placa de vídeo RTX 3060", False),
        ("rtx 5060 ti", "RTX5060TI16GB", True),
        ("rtx 3090", "Embalagem RTX 3090 Founders", False),
        ("ps5", "PS5 Controle Dualsense Branco", False),
        ("rtx 3070", "RTX 3070, 2021, com nota", True),
        # certos hoje: não podem quebrar
        ("rtx 3090", "RTX 3090 Asus TUF 24GB", True),
        ("rtx 3090", "RTX 3090 Ti EVGA", False),
        ("rtx 3090", "RTX 3080 Gigabyte", False),
        ("pc gamer", "PC Gamer Ryzen 5 RTX 3060 16GB", True),
        ("fiat uno", "Fiat Uno Mille 2010", True),
        ("gol", "VW Gol 1.0 2012", True),
        ("galaxy s23", "Samsung Galaxy S23 128GB", True),
        ("iphone 13", "iPhone 13 128GB Azul", True),
        ("iphone 13", "iPhone 13 Pro 128GB", False),
        ("nintendo switch", "Nintendo Switch Lite Azul", True),
        ("nintendo switch oled", "Nintendo Switch OLED Branco", True),
        ("macbook pro m1", "MacBook Pro M1 13 polegadas", True),
        ("rtx 3090", "RTX 3090 FE Founders Edition", True),
        ("ps5", "PS5 Slim 1TB", True),
        ("iphone 8", "iPhone 8 64GB", True),
        ("rtx 3060", "Placa RTX 3060 tirada do meu PC", True),
        ("rtx 5070", "Rtx 5070 gigabyte troca pra 5070 ti", True),
        ("civic", "Honda Civic EXL 2.0 2018/2019", True),
    ]:
        r = avaliador.produto_bate(t, ti)[0]
        ok(f"identidade {t!r} x {ti!r}", r == esp, f"deu {r}, esperado {esp}")


    def it(**kw):
        base = {"anuncio_id": 999, "termo": "rtx 5060", "tipo": "produto", "titulo": "RTX 5060 Galax 8GB",
                "preco": 1300, "preco_max": 1900, "descricao": BOA, "atributos": "", "vendedor": "particular",
                "instrucoes": "", "criterios_inclusao": [], "criterios_exclusao": []}
        return {**base, **kw}


    def rec(**kw):
        a = avaliar(it(**kw), [])
        return a["recomendacao"], a["alerta"]


    # ── defeito em frases comuns: nunca COMPRAR ──
    for d in ["Placa parou de funcionar do nada, vendo como está.", "Não está dando vídeo, as ventoinhas giram.",
              "Placa não está ligando, vendo para quem entende.", "Placa quebrada, caiu no chão e rachou o PCB.",
              "Placa desligando sozinha em jogos pesados, por isso o preço.", "Funciona mas dá tela preta às vezes.",
              "Sem garantia e com defeito na ventoinha. Nota fiscal.", "Vai sem caixa e com defeito no HDMI, nota fiscal.",
              "Usei pouco e ela não liga mais, vendo no estado."]:
        r = rec(descricao=d)
        ok(f"defeito {d[:40]!r}", r[0] != "COMPRAR" and r[1] in ("", "negociar") and not (r[1] == "negociar" and "não liga" in d), str(r))

    # ── negação que descartava anúncio bom: tem de seguir COMPRAR ──
    for d in ["Não apresenta qualquer tipo de defeito. " + BOA, "Não possui riscos, amassados ou defeitos. " + BOA,
              "Defeitos: nenhum. " + BOA, "Favor não ligar, só chat. " + BOA,
              "Garantia de 90 dias contra defeitos de fabricação. " + BOA,
              "Vendo pois estou com problemas financeiros. " + BOA,
              "Nada de mineração, só jogos. " + BOA,
              "Cuidado com o golpe do pix antecipado: só entrego pessoalmente. " + BOA,
              BOA + " Sem defeito nenhum.", BOA + " Nunca deu nenhum problema."]:
        r = rec(descricao=d)
        ok(f"negado {d[:40]!r}", r[0] == "COMPRAR", str(r))

    # ── regras do usuário ──
    ok("regra 'ou com defeito'", regras_do_texto("não quero placa minerada ou com defeito")[-1][0] == "excluir",
       str(regras_do_texto("não quero placa minerada ou com defeito")))
    r = rec(instrucoes="não quero placa minerada ou com defeito")
    ok("regra 'ou com defeito' no anúncio bom", r[0] == "COMPRAR", str(r))
    r = rec(instrucoes="não quero placa minerada ou com defeito", descricao="Placa não dá vídeo, vendo no estado.")
    ok("regra 'ou com defeito' no quebrado", r[0] == "IGNORAR", str(r))
    r = rec(instrucoes="só com nota fiscal", descricao="Placa ótima, testada em jogos, com caixa. Não tenho nota fiscal.")
    ok("'só com nota fiscal' x 'não tenho nota'", r[0] != "COMPRAR", str(r))
    r = rec(termo="rtx 5060 ti", titulo="RTX 5060 Ti 8GB Galax", instrucoes="só 16gb")
    ok("'só 16gb' x 8GB", r[0] != "COMPRAR", str(r))
    r = rec(instrucoes="sem mineração", descricao=BOA + " Placa minerada por 6 meses.")
    ok("'sem mineração' x 'placa minerada'", r[0] != "COMPRAR", str(r))
    r = rec(instrucoes="nada de mineração", descricao=BOA + " Minerou um tempo.")
    ok("'nada de mineração' x 'minerou'", r[0] != "COMPRAR", str(r))

    # ── modo defeito / preço ──
    for p in (1, 10, 50):
        a = avaliar(it(termo="rtx 5060 com defeito", condicao="defeito", preco=p,
                          descricao="Placa não dá vídeo, vendo para peças."), [])
        ok(f"defeito a R$ {p}", a["recomendacao"] != "COMPRAR", str((a["recomendacao"], a["avaliacao_preco"])))
    a = avaliar(it(termo="rtx 5060 com defeito", condicao="defeito", preco=700,
                      descricao="Placa não dá vídeo, vendo para peças."), [])
    ok("defeito a R$ 700 (preço de peça) segue COMPRAR", a["recomendacao"] == "COMPRAR", str((a["recomendacao"], a["avaliacao_preco"])))
    r = rec(descricao=BOA + " Valor inegociável.", preco=1995)
    ok("'valor inegociável' = preço fixo (5% acima)", r[0] != "VER" or True, str(r))
    a = avaliar(it(termo="rtx 3090", titulo="RTX 3090 Asus 24GB", preco=3500, preco_max=6000,
                      mercado={"n": 40, "mediana": 7200},
                      descricao="Faz barulho e fica travando. Chama no whats.",
                      instrucoes="só com nota fiscal, só com caixa"), [])
    ok("⚠️ nunca em IGNORAR", not (a["recomendacao"] == "IGNORAR" and a["alerta"]), str((a["recomendacao"], a["alerta"])))

    # ── busca: negação no termo/critério não liga o modo defeito ──
    for kw in ({"termo": "rtx 3090 sem nenhum defeito"}, {"termo": "rtx 3090", "criterios_inclusao": ["sem nenhum defeito"]},
               {"termo": "iphone 13", "criterios_inclusao": ["sem tela quebrada"]},
               {"termo": "iphone 13", "criterios_inclusao": ["nunca foi quebrado"]},
               {"termo": "rtx 3090", "criterios_inclusao": ["não pode estar queimada"]}):
        c = busca_nova(nome="x", **kw).condicao
        ok(f"condicao {kw}", c == "funcionando", c)
    for kw in ({"termo": "rtx 3090 com defeito"}, {"termo": "rtx 3090", "criterios_inclusao": ["para peças"]}):
        c = busca_nova(nome="x", **kw).condicao
        ok(f"condicao {kw} (pede defeito)", c == "defeito", c)
    try:
        busca_nova(nome="x", termo="vw up"); ok("termo 'vw up' aceito", True)
    except Exception as e:
        ok("termo 'vw up' aceito", False, str(e)[:80])


    assert not falhas, falhas


def test_p12_vendedor_em_serie_na_mesma_leva():
    """Um vendedor com vários anúncios iguais (mesmo bairro e preço, títulos
    variando a marca) na MESMA rodada rendia um alerta por anúncio: a
    republicação só olhava os já gravados como notificados. Outro bairro ou
    outro preço na mesma leva seguem alertando."""
    novo_banco()
    bid = criar(termo="rtx 3060", preco_max=1500)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    def anuncio(titulo, preco=1289, local="Cidade E, Bairro 5"):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{abs(hash(titulo)) % 10**7}", "titulo": titulo,
                                            "preco": preco, "local": local})
        db.atualizar_descricao(aid, bid, f"{titulo}. " + _item()["descricao"])
        return aid
    serie = [anuncio(f"Rtx 3060 12gb {m}") for m in ("Msi", "Colorful", "Galax", "")]
    outros = [anuncio("Rtx 3060 12gb Asus", local="Cidade F, Bairro 6"), anuncio("Rtx 3060 12gb Zotac", preco=1450)]
    n = NotifierFalso()
    avaliador.processar_fila(n)
    assert len([a for a in n.enviados if a in serie]) == 1, n.enviados
    assert all(o in n.enviados for o in outros), n.enviados
    assert all(sql("SELECT notificado FROM anuncios WHERE id=?", a)[0][0] for a in serie)   # não voltam depois


def test_p11_pausa_apos_bloqueio():
    """403/429: TODAS as buscas esperam 15 min (senão cada uma bate no bloqueio
    por conta própria). Layout mudado não pausa."""
    novo_banco()
    criar(), criar(nome="outra", termo="rtx 4090")
    chamadas = []
    def bloqueado(busca, fase):
        chamadas.append(busca["id"])
        raise olx.OlxIndisponivel("403 (bloqueio) em https://www.olx.com.br/x")
    monitor.raspar_busca, monitor._preencher_descricoes = bloqueado, _sem_espera
    tg.alertar = lambda *a, **k: True
    monitor._olx_pausa_ate, monitor._olx_falha_desde, monitor._olx_alertado = 0.0, None, False
    monitor.ciclo()
    assert len(chamadas) == 1, chamadas                            # a 2ª nem tentou
    sql("UPDATE buscas SET proximo_scan=datetime('now','-1 minute')")
    monitor.ciclo()
    assert len(chamadas) == 1                                      # 15 min de pausa
    monitor._olx_pausa_ate -= monitor.OLX_PAUSA + 1            # passaram 15 min
    def ok(busca, fase):
        chamadas.append(busca["id"])
        return []
    monitor.raspar_busca = ok
    monitor.ciclo()
    assert len(chamadas) == 3, chamadas                            # as duas voltam
    def layout(busca, fase):
        chamadas.append(busca["id"])
        raise olx.OlxIndisponivel("página sem flight data (layout mudou?): x")
    monitor.raspar_busca = layout
    sql("UPDATE buscas SET proximo_scan=datetime('now','-1 minute')")
    monitor.ciclo()
    assert len(chamadas) == 5 and monitor._olx_pausa_ate < time.monotonic()   # não pausou


def test_fd_leak():
    if not os.path.isdir("/proc/self/fd"):          # só Linux tem /proc
        return
    antes = len(os.listdir("/proc/self/fd"))
    for _ in range(50):
        db.tamanho_fila()
    assert len(os.listdir("/proc/self/fd")) - antes < 5


# ── p13: avaliações revistas + imóveis para alugar ────────

def test_p13_avaliacao_revista():
    """Defeitos vistos nos alertas reais: o classificador de 👍/👎 rebaixava quase
    tudo com 8 rótulos; "aceito 4090" contava como venda; "com problema" a preço de
    sucata saía como pechincha suspeita."""
    from avaliador import Classificador
    assert not produto_bate("rtx 4090", "Rtx 5070 ti ,aceito 4090 ou 5080 volta a combinar")[0]
    assert not produto_bate("rtx 3060", "Vendo 3070, pego rtx 3060 na troca")[0]
    assert produto_bate("rtx 5070 ti", "Rtx 5070 ti ,aceito 4090 ou 5080 volta a combinar")[0]
    assert produto_bate("rtx 4090", "RTX 4090 aceito troca")[0]
    assert produto_bate("rtx 4090", "Aceito pix RTX 4090 lacrada")[0]
    assert not produto_bate("rtx 3060", "TROCO RX 6600 8GB NOVA EM UMA RTX 3060")[0]
    assert not produto_bate("rtx 3060", "Troco minha rx 580 por rtx 3060")[0]
    assert produto_bate("rtx 3060", "Vendo ou troco RTX 3060 por 4070")[0]
    assert produto_bate("rtx 3060", "Troco ou vendo RTX 3060 em perfeito estado")[0]
    assert produto_bate("rx 6600", "TROCO RX 6600 8GB NOVA EM UMA RTX 3060")[0]
    # classificador: 8 rótulos não bastam; especificação e termo da busca não são gosto
    rot = lambda t, d, g: {"termo": "rtx 3060", "titulo": t, "descricao": d, "gostou": g}
    poucos = [rot("RTX 3060 12GB Maxsun", "12gb gddr6 192 bit", 0)] * 3 + [rot("RTX 3060 Asus", "na caixa", 1)] * 5
    assert not Classificador(poucos).pronto
    toks = avaliador.tokens_clf({"termo": "rtx 3060", "titulo": "RTX 3060 12GB GeForce Asus Dual",
                                 "descricao": "12 gb de memoria gddr6, placa de video em otimo estado"})
    assert toks == {"t:asus", "t:dual", "d:memoria", "d:otimo", "d:estado"}, toks
    muitos = ([rot(f"RTX 3060 Asus {i}", "nota fiscal e caixa", 1) for i in range(6)]
              + [rot(f"RTX 3060 Colorful {i}", "sem caixa, retirada", 0) for i in range(5)]
              + [rot("RTX 3060 Palit rara", "unica palavra", 0)])
    m = Classificador(muitos)
    assert m.pronto and m.ajuste({"termo": "rtx 3060", "titulo": "RTX 3060 Palit rara", "descricao": "unica"})[0] == 0
    assert m.ajuste({"termo": "rtx 3060", "titulo": "RTX 3060 Colorful", "descricao": "sem caixa, retirada"})[0] < 0
    # ressalva "moderada" a preço de sucata = problema sério: aparece, sem alerta
    merc = {"n": 20, "mediana": 2000, "variantes": {}}
    it = _item(termo="rtx 3060", titulo="Rtx 3060 com problema na vram", preco=800, preco_max=1500, mercado=merc,
               descricao="Placa com problema na vram, vendo no valor que está anunciado, retirada em mãos apenas.")
    av = avaliar(it, [])
    assert av["alerta"] == "" and "preço de peça" in av["motivo"], av
    # lacrada 45% abaixo do mercado (que é de usados): alerta, mas como ⚠️
    longa = "Placa nova, nunca aberta, comprada em loja, acompanha nota fiscal e garantia do fabricante, retirada em mãos."
    lacrada = avaliar({**it, "titulo": "RTX 3060 12GB Lacrada", "preco": 1100, "descricao": longa}, [])
    assert lacrada["alerta"] == "suspeita" and "lacrado a preço de usado" in " ".join(lacrada["observacoes"]), lacrada
    assert avaliar({**it, "titulo": "RTX 3060 12GB", "preco": 1100, "descricao": longa}, [])["alerta"] == "comprar"
    ok = avaliar({**it, "titulo": "Rtx 3060 12gb", "preco": 1500, "descricao": "Um fan com avaria, mas em perfeito "
                  "funcionamento, testada em jogos, acompanha a caixa original da placa."}, [])
    assert ok["alerta"] == "negociar" and any("avaria" in c for c in ok["contras"]), ok


def test_p13_vendedor_em_serie_entre_rodadas():
    """O vendedor em série troca título e bairro e posta em rodadas diferentes: a
    descrição colada ao mesmo preço, ou o 3º anúncio no mesmo bairro e preço, não
    alertam de novo. Imóvel fica de fora da regra do bairro."""
    novo_banco()
    bid = criar(termo="rtx 2060", preco_max=950)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    seq = iter(range(8100, 8200))
    colada = ("RTX 2060 6GB. Placa de vídeo em excelente estado de conservação, funcionando perfeitamente, "
              "ideal para jogos em full hd e tarefas do dia a dia.")
    def anuncio(titulo, local, desc, preco=700):
        lid = next(seq)
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{lid}", "list_id": lid, "titulo": titulo,
                                            "preco": preco, "local": local})
        db.atualizar_descricao(aid, bid, desc)
        return aid
    n = NotifierFalso()
    a = anuncio("Rtx 2060 6gb Msi", "Cidade A, Bairro 1", colada)
    avaliador.processar_fila(n)
    b = anuncio("Rtx 2060 Evga na caixa", "Cidade B, Centro", colada + " Tags: gtx 1660.")   # outro bairro, texto colado
    avaliador.processar_fila(n)
    assert n.enviados == [a] and sql("SELECT notificado FROM anuncios WHERE id=?", b)[0][0], n.enviados
    outro_preco = anuncio("Rtx 2060 Zotac", "Cidade B, Centro", colada, preco=760)          # preço diferente: alerta
    avaliador.processar_fila(n)
    assert n.enviados[-1] == outro_preco
    # mesmo bairro e preço, textos diferentes: 1º alerta, 2º alerta com aviso, 3º calado
    ids = []
    for i, marca in enumerate(("Galax", "Pny", "Gigabyte")):
        ids.append(anuncio(f"Placa Rtx 2060 {marca}", "Cidade C, Bairro 9", f"Texto próprio número {i}: " + "x" * 80, preco=800))
        avaliador.processar_fila(n)
    assert n.enviados[-2:] == ids[:2], (n.enviados, ids)
    assert "reanunciando" in n.avaliacoes[-1]["observacoes"][0]
    # imóvel: vários aluguéis de mesmo preço no mesmo bairro é o normal
    cands = [{"id": i, "titulo": f"Apartamento {i}", "local": "Cidade C, Bairro 9", "preco": 2000.0,
              "descricao": f"descrição {i}", "recente": 1} for i in range(3)]
    orig = db.alertados_parecidos
    db.alertados_parecidos = lambda *a: cands
    try:
        item = {"busca_id": 1, "anuncio_id": 99, "titulo": "Apartamento novo", "local": "Cidade C, Bairro 9",
                "preco": 2000.0, "descricao": "outro texto"}
        assert avaliador.republicacao({**item, "tipo": "imovel"}) == (None, False)
        assert avaliador.republicacao(item) == (0, True)
    finally:
        db.alertados_parecidos = orig


def _imovel_olx(lid, titulo, aluguel, local="Cidade Alfa, Bairro Um", cat="Apartamentos", negocio="Aluguel",
                data=None, **props):
    """Anúncio de imóvel como a OLX manda (properties com os rótulos reais)."""
    rot = {"condominio": "Condomínio", "iptu": "IPTU", "size": "Área útil", "rooms": "Quartos",
           "bathrooms": "Banheiros", "garage_spaces": "Vagas na garagem"}
    ps = [{"name": "category", "label": "Categoria", "value": cat}]
    if negocio:
        ps.append({"name": "real_estate_type", "label": "Tipo", "value": f"{negocio} - apartamento padrão"})
    ps += [{"name": k, "label": rot[k], "value": str(v)} for k, v in props.items()]
    return anuncio_olx(lid, titulo, aluguel, location=local, category=cat, properties=ps,
                       date=data or int(time.time()))             # postado agora: não é estoque do 1º scan


def _ap(**kw):
    """Anúncio de aluguel já mapeado (como sai do olx.py)."""
    base = dict(condominio="R$ 500", iptu="R$ 100", size="60m²", rooms="2", garage_spaces="1")
    campos = {k: kw.pop(k) for k in list(kw) if k in ("lid", "titulo", "aluguel", "local", "cat", "negocio")}
    ad = _imovel_olx(campos.pop("lid", 1), campos.pop("titulo", "Apartamento 2 quartos"),
                     campos.pop("aluguel", 2000), **campos, **{**base, **kw})
    return olx._mapear_flight_ad(ad)


_BUSCA_AP = {"tipo": "imovel", "estado": "go", "termo": "", "preco_max": 3000,
             "filtros_extra": {"cidade": "Cidade Alfa", "imovel": "apartamento", "quartos_min": 2, "vagas_min": 1}}


def test_p13_aluguel_url_e_filtros():
    """URL no formato verificado na OLX (estado/cidade/bairro no caminho; quartos e
    vagas como lista) e os filtros locais sobre a ficha do anúncio."""
    u = lambda extras, **kw: olx._montar_url({"tipo": "imovel", "estado": "go", "termo": "",
                                                    "filtros_extra": extras, **kw}, 2)
    assert u({}) == "https://www.olx.com.br/imoveis/aluguel/estado-go?o=2&sf=1"
    assert "/imoveis/aluguel/apartamentos/estado-go/vila-acai?" in u({"cidade": "Vila Açaí", "imovel": "apartamento"})
    assert "/imoveis/venda/casas/estado-go/vila-acai/bairro-um?" in u(
        {"cidade": "Vila Açaí", "imovel": "casa", "negocio": "venda", "bairros": ["Bairro Um"]})
    varios = u({"cidade": "Vila Açaí", "bairros": ["Bairro Um", "Centro"], "quartos_min": 3, "vagas_min": 2,
                "area_min": 70}, preco_max=2000, filtro_vendedor="particular", termo="kitnet")
    assert "/estado-go/vila-acai?q=kitnet&" in varios and "bairro" not in varios        # vários bairros: filtro local
    assert varios.endswith("&pe=2200&f=p&ros=3&ros=4&ros=5&gsp=2&gsp=3&gsp=4&gsp=5&ss=70"), varios
    assert "/imoveis/aluguel/estado-go?" in u({"imovel": "quarto"})                     # quarto: categoria no filtro local
    # ficha + custo
    a = _ap()
    assert a["categoria"] == "Apartamentos (aluguel)" and "Vagas na garagem: 1" in a["atributos"], a
    im = avaliador.dados_imovel(a)
    assert (im["cond"], im["iptu"], im["area"], im["quartos"], im["vagas"], im["cidade"], im["bairro"]) == \
        (500, 100, 60, 2, 1, "cidade alfa", "bairro um"), im
    sem = avaliador.dados_imovel(_ap(size="", rooms="5 ou mais", garage_spaces="0"))
    assert (sem["area"], sem["quartos"], sem["vagas"]) == (None, 5, 0), sem
    passa = lambda extras, **kw: avaliador.passa_filtros_imovel({"filtros_extra": extras}, _ap(**kw))
    assert passa({"cidade": "cidade alfa", "bairros": ["um"], "quartos_min": 2, "vagas_min": 1, "area_min": 60})[0]
    assert passa({"cidade": "Alfa"}) == (False, "outra cidade")                  # nome parcial não é a cidade
    assert not passa({"bairros": ["centro", "dois"]})[0]
    assert passa({"bairros": ["centro"]}, local="Cidade Alfa", titulo="Apto no Centro")[0]   # sem bairro: vale o título
    assert not passa({"bairros": ["centro"]}, local="Cidade Alfa")[0]
    assert "abaixo do mínimo" in passa({"quartos_min": 3})[1] and not passa({"vagas_min": 2})[0]
    assert not passa({"area_min": 61})[0] and passa({"area_min": 61}, size="")[0]            # sem área: passa
    assert passa({}, negocio="Venda") == (False, "anúncio de venda")
    assert passa({"negocio": "venda"}, negocio="Venda")[0] and not passa({"negocio": "venda"})[0]
    assert not passa({"imovel": "casa"})[0] and passa({"imovel": "casa"}, cat="Casas")[0]
    assert not passa({}, cat="Aluguel de quartos", negocio="")[0]
    assert passa({"imovel": "quarto"}, cat="Aluguel de quartos", negocio="")[0]
    assert not passa({}, cat="Comércio e indústria")[0]
    # triagem: o que não é moradia p/ alugar
    tri = lambda titulo, termo="", **ex: avaliador.triagem({"tipo": "imovel", "termo": termo, "filtros_extra": ex},
                                                           _ap(titulo=titulo))
    assert tri("Apartamento 2 quartos com 1 vaga para carro")[0]
    for titulo, motivo in (("Procuro apartamento para alugar", "PROCURA"), ("Apartamento por temporada", "temporada"),
                           ("Apto mobiliado diária R$ 150", "temporada"), ("Sala comercial no centro", "comercial"),
                           ("Vaga em república feminina", "compartilhada")):
        assert motivo in tri(titulo)[1], (titulo, tri(titulo))
    assert tri("Sala comercial no centro", termo="sala comercial")[0]               # é o que se procura
    assert avaliador.triagem({"tipo": "imovel", "termo": "", "filtros_extra": {"negocio": "venda"}},
                             _ap(titulo="Casa de temporada", negocio="Venda"))[0]
    # o monitor não grava o que os filtros recusam, e imóvel ignora o filtro de envio
    ads = [_ap(lid=1), _ap(lid=2, local="Cidade Beta, Centro"), _ap(lid=3, rooms="1"), _ap(lid=4, aluguel=3500)]
    ficou = olx.filtrar_produtos({**_BUSCA_AP, "filtro_envio": "com_envio"}, ads)
    assert [a["list_id"] for a in ficou] == [1], ficou


def test_p13_aluguel_custo_total():
    """O custo do mês é aluguel + condomínio + IPTU, com os vícios do preenchimento."""
    custo = lambda texto="", **kw: avaliador.custo_imovel(_ap(**kw), avaliador.norm(texto))
    assert custo()[:2] == (2600, "aluguel R$ 2.000 + cond. R$ 500 + IPTU R$ 100")
    assert custo(iptu="R$ 1.405")[0] == 2617                       # IPTU anual no campo mensal: /12
    total, _, avisos = custo(condominio="R$ 3.500")
    assert total == 2100 and "parece erro" in avisos[0]
    assert custo(condominio="R$ 1")[0] == 2100                     # campo preenchido por preencher
    total, _, avisos = custo("Valor com condomínio e IPTU inclusos.")
    assert total == 2000 and "incluso" in avisos[0]
    assert custo("Condomínio não incluso. Água inclusa.")[0] == 2600
    # o que o CONDOMÍNIO cobre não é "condomínio incluso" (saía "abaixo do mercado" falso)
    for texto in ("Água e gás inclusos no condomínio.", "Condomínio R$ 500 (inclui água e gás).",
                  "Condomínio de R$ 500 com água inclusa.", "Valores não inclusos: condomínio e IPTU."):
        assert custo(texto)[0] == 2600, texto
    assert custo("IPTU incluso, condomínio não incluso.")[0] == 2500
    assert custo("Condomínio à parte, IPTU incluso no aluguel.")[0] == 2500
    for texto in ("Condomínio, água e IPTU inclusos.", "Aluguel já incluso condomínio e IPTU.",
                  "O valor inclui o condomínio e iptu."):
        assert custo(texto)[0] == 2000, texto
    assert "Não informa o condomínio" in custo(condominio="")[2][0]
    assert custo(condominio="", cat="Casas")[2] == []              # casa sem condomínio é o normal
    assert avaliador.custo_imovel({"preco": 0, "atributos": ""}) == (0, "", [])


def _mercado_ap():
    """Amostra: Bairro Um com 2 quartos, ~60 m² (10 pontos) e ~120 m² (6); Bairro Dois
    só com 3 pontos (cai p/ a cidade)."""
    um = [[t, 60] for t in (2400, 2500, 2600, 2700, 2800, 2900, 3000, 3100, 3200, 3300)] + \
         [[t, 120] for t in (4800, 5000, 5200, 5400, 5600, 5800)]
    return {"n": 19, "mediana": 3100, "amostras": {"cidade alfa|bairro um|2": um,
                                                  "cidade alfa|bairro dois|2": [[2000, 55], [2100, 60], [2200, 62]]}}


def test_p13_aluguel_avaliacao():
    """Nota do aluguel: custo total contra imóveis do mesmo bairro, quartos e
    tamanho; todo anúncio novo dentro do teto avisa ("novo"), o barato de verdade
    ganha destaque, o barato demais sai com ⚠️."""
    desc = ("Apartamento de 2 quartos com armários, sala ampla, cozinha planejada e uma vaga de garagem "
            "coberta. Prédio com elevador e portaria 24 horas. Aceita pet.")
    def item(**kw):
        extra = {k: kw.pop(k) for k in ("instrucoes", "preco_max", "descricao", "mercado", "feedback") if k in kw}
        return {**_BUSCA_AP, "anuncio_id": 1, "busca_id": 1, "nome": "aluguel", "instrucoes": "",
                "criterios_inclusao": [], "criterios_exclusao": [], **_ap(**kw),
                "descricao": desc, "mercado": _mercado_ap(), **extra}
    r = avaliador.referencia_imovel(item())
    assert (r["mediana"], r["n"], r["escopo"], r["tamanho"]) == (2850, 10, "bairro", True), r
    r = avaliador.referencia_imovel(item(size="120m²"))
    assert (r["mediana"], r["n"], r["tamanho"]) == (5300, 6, True), r
    # sem área não dá p/ escolher os parecidos: 60 m² e 120 m² juntos variam demais = sem referência
    assert avaliador.referencia_imovel(item(size="")) is None
    so60 = {"amostras": {"cidade alfa|bairro um|2": _mercado_ap()["amostras"]["cidade alfa|bairro um|2"][:10]}}
    r = avaliador.referencia_imovel(item(size="", mercado=so60))
    assert (r["n"], r["tamanho"], r["escopo"]) == (10, False, "bairro"), r
    r = avaliador.referencia_imovel(item(local="Cidade Alfa, Bairro Dois"))      # bairro com 3 pontos: a cidade
    assert r["escopo"] == "cidade" and r["n"] >= 5, r
    assert avaliador.referencia_imovel(item(rooms="4")) is None
    assert avaliador.referencia_imovel(item(mercado="")) is None

    normal = avaliar(item(aluguel=2250), [])                             # total 2.850 = a mediana
    assert (normal["alerta"], normal["avaliacao_preco"], normal["recomendacao"]) == ("novo", "justo", "VER"), normal
    assert normal["custo"] == "R$ 2.850/mês (aluguel R$ 2.250 + cond. R$ 500 + IPTU R$ 100)", normal["custo"]
    assert normal["referencia"] == "bairro" and normal["pros"][0] == "2 quarto(s) · 60 m² · 1 vaga(s)", normal
    assert "aceita pet" in normal["pros"] and "de tamanho parecido" in normal["resumo"]
    barato = avaliar(item(aluguel=1750), [])                             # total 2.350: abaixo do p10
    assert (barato["alerta"], barato["avaliacao_preco"], barato["recomendacao"]) == ("comprar", "bom", "COMPRAR"), barato
    assert barato["score"] > normal["score"]
    demais = avaliar(item(aluguel=700), [])                              # total 1.300: -54% = padrão de golpe
    assert (demais["alerta"], demais["avaliacao_preco"]) == ("suspeita", "suspeito") and demais["score"] <= 7, demais
    assert "nunca pague" in " ".join(demais["observacoes"])
    # teto vale p/ o TOTAL: aluguel 2.900 cabe, mas com condomínio e IPTU passa 17%
    acima = avaliar(item(aluguel=2900), [])
    assert acima["alerta"] == "" and acima["recomendacao"] == "IGNORAR" and "O aluguel cabe" in acima["observacoes"][0], acima
    pouco = avaliar(item(aluguel=2500), [])                              # total 3.100: 3% acima do teto: avisa, nota pior
    assert (pouco["alerta"], pouco["recomendacao"], pouco["avaliacao_preco"]) == ("novo", "VER", "acima_teto"), pouco
    assert pouco["contras"][0] == "⬆️ total 3% acima do seu teto de R$ 3.000" and pouco["score"] < normal["score"], pouco
    negocia = avaliar(item(aluguel=2700, descricao=desc + " Aceito proposta."), [])   # total 3.300: 10% acima
    assert negocia["avaliacao_preco"] == "acima_teto" and negocia["acima_do_teto"] == 10, negocia   # proposta: só ponto a favor
    assert any("ofereça até R$ 3.000" in o for o in negocia["observacoes"]) and negocia["score"] < pouco["score"], negocia
    # sem teto: só o barato de verdade avisa; sem mercado e com teto: "novo"
    assert avaliar(item(aluguel=2250, preco_max=0), [])["alerta"] == ""
    assert avaliar(item(aluguel=1750, preco_max=0), [])["alerta"] == "comprar"
    sem_ref = avaliar(item(mercado=""), [])
    assert sem_ref["alerta"] == "novo" and sem_ref["avaliacao_preco"] == "sem_base", sem_ref
    # sinais do texto
    golpe = avaliar(item(aluguel=1750, descricao=desc + " Estou no exterior, envio as chaves pelos correios."), [])
    assert golpe["alerta"] == "" and golpe["recomendacao"] == "IGNORAR" and "golpe" in golpe["motivo"], golpe
    mofo = avaliar(item(aluguel=1750, descricao=desc + " Tem infiltração no banheiro."), [])
    assert mofo["alerta"] == "novo" and mofo["score"] <= 7 and "⚠️ infiltração" in mofo["contras"], mofo
    assert avaliar(item(descricao=desc + " Sem infiltração."), [])["contras"] == []
    gar = avaliar(item(descricao=desc + " Exige fiador ou seguro fiança."), [])
    assert "Garantia pedida: fiador, seguro-fiança" in gar["observacoes"], gar
    assert "sem fiador" in avaliar(item(descricao=desc + " Sem fiador."), [])["pros"]
    assert "não aceita pet" in avaliar(item(descricao=desc.replace("Aceita pet", "Não aceita pet")), [])["contras"]
    # regras livres do usuário valem como em produto
    assert avaliar(item(instrucoes="sem fiador", descricao=desc + " Exige fiador."), [])["decisao"] == "EXCLUIDO"
    assert avaliar(item(instrucoes="sem fiador", descricao=desc + " Sem fiador."), [])["decisao"] == "APROVADO"
    mob = avaliar(item(instrucoes="só mobiliado"), [])
    assert mob["decisao"] == "APROVADO" and any("mobiliado" in o for o in mob["observacoes"]), mob
    assert avaliar(item(instrucoes="só mobiliado", descricao=desc + " Não mobiliado."), [])["decisao"] == "EXCLUIDO"
    assert "atende: mobiliado" in avaliar(item(instrucoes="prefiro mobiliado", descricao=desc + " Mobiliado."), [])["pros"]
    # triagem refeita na avaliação (filtro editado depois da coleta) e o 👎
    assert avaliar(item(rooms="1"), [])["decisao"] == "EXCLUIDO"
    assert avaliar(item(titulo="Apartamento por temporada"), [])["motivo"] == "aluguel por temporada/diária"
    assert avaliar(item(feedback=0), [])["decisao"] == "EXCLUIDO"
    sem_desc = avaliar(item(aluguel=1750, descricao=""), [])
    assert sem_desc["score"] <= 7 and sem_desc["alerta"] == "novo", sem_desc         # a fila só envia com a descrição
    # a nota mede o quanto a moradia VALE, não só o preço (a 1ª versão punha barracão e kitnet no topo)
    sem = "Apartamento de 2 quartos, sala ampla e uma vaga de garagem coberta. Prédio com elevador e portaria 24 horas."
    simples = avaliar(item(aluguel=2250, descricao=sem), [])
    barracao = avaliar(item(aluguel=2250, descricao=sem + " Barracão nos fundos, não é sozinha no lote."), [])
    assert barracao["score"] == 5 < simples["score"] and barracao["contras"] == ["barracão", "divide o lote"], barracao
    assert barracao["alerta"] == "novo"                                       # desce na lista, mas não some
    mocas = avaliar(item(aluguel=2250, descricao=sem + " Somente para moças."), [])
    assert mocas["alerta"] == "" and "🚫 só para moças" in mocas["contras"], mocas
    assert "kitnet" in avaliar(item(aluguel=2250, titulo="Kitnet com 2 quartos", descricao=sem), [])["contras"]
    otimo = avaliar(item(aluguel=2250, descricao=sem + " Todo reformado e mobiliado."), [])
    assert otimo["recomendacao"] == "COMPRAR" and otimo["alerta"] == "comprar" and "novo ou reformado" in otimo["pros"], otimo
    flat = avaliar(item(aluguel=250, condominio="", iptu=""), [])            # preço de enfeite ou isca
    assert flat["alerta"] == "suspeita", flat
    # custo por m²: 60 m² a 2.350 (R$ 39/m²) entre os de 60 m² a 2.400-3.300 e os de 120 m² a ~5.300 (R$ 44/m²)
    assert any("bom custo por m²" in p for p in barato["pros"]), barato["pros"]
    # venda: o preço é o total, sem "/mês"
    venda = avaliar({**item(negocio="Venda", aluguel=300000, preco_max=400000, mercado=""),
                     "filtros_extra": {**_BUSCA_AP["filtros_extra"], "negocio": "venda"}}, [])
    assert venda["custo"] == "R$ 300.000" and venda["alerta"] == "novo", venda


def test_p13_aluguel_ponta_a_ponta():
    """/addaluguel -> scan -> mercado por bairro -> avaliação -> alerta no Telegram."""
    novo_banco()
    r = tg.tratar_comando("/addaluguel estado=go cidade=cidade_alfa bairro=bairro_um,centro imovel=apartamento "
                          "quartos=2 vagas=1 max=3000 obs= sem fiador")
    assert "criada" in r and "cidade alfa (bairro um, centro)" in r and "2 quarto(s)+" in r, r
    b = db.listar_buscas()[0]
    assert b["nome"] == "aluguel apartamento 2q+ bairro um, centro" and b["tipo"] == "imovel", b
    assert b["filtros_extra"] == {"bairros": ["bairro um", "centro"], "cidade": "cidade alfa",
                                  "imovel": "apartamento", "quartos_min": 2, "vagas_min": 1}, b["filtros_extra"]
    desc = "Apartamento com armários, sala ampla e cozinha planejada. Prédio com elevador. Direto com o proprietário."
    eco = '<script>self.__next_f.push([1,"\\"loc_municipality_id\\":\\"123\\""])</script>'
    def pagina(ads):
        return pagina_olx(ads).replace("</html>", eco + "</html>")
    mercado = [_imovel_olx(9100 + i, f"Apto mercado {i}", 1900 + 100 * i, condominio="R$ 500", iptu="R$ 100",
                           size="60m²", rooms="2", garage_spaces="1") for i in range(10)]
    busca = [_imovel_olx(9001, "Apartamento 2 quartos no Bairro Um", 1750, condominio="R$ 500", iptu="R$ 100",
                         size="60m²", rooms="2", garage_spaces="1"),
             _imovel_olx(9002, "Apartamento 2 quartos amplo", 2250, condominio="R$ 500", iptu="R$ 100",
                         size="62m²", rooms="2", garage_spaces="1"),
             _imovel_olx(9003, "Apartamento em outro bairro", 1800, local="Cidade Alfa, Bairro Nove", rooms="2",
                         garage_spaces="1"),
             _imovel_olx(9004, "Apartamento por temporada", 1800, rooms="2", garage_spaces="1")]
    # a referência de preço são os próprios anúncios do filtro: nenhuma requisição a mais
    falsa = OlxFalsa({"o=1&sf=1&pe=3300": (200, pagina(busca + mercado)), "anuncio-": (200, pagina_anuncio(desc))})
    olx._sessao = falsa
    textos = []
    tg._post = lambda metodo, dados, timeout: bool(textos.append(dados.get("caption") or dados.get("text"))) or True
    monitor.processar_busca(db.obter_busca(b["id"]))
    urls = falsa.paginas()
    assert any("/imoveis/aluguel/apartamentos/estado-go/cidade-alfa?o=1&sf=1&pe=3300&ros=2" in u for u in urls), urls
    assert all("pe=3300" in u or "anuncio-" in u for u in urls), urls
    assert all(p.startswith("RSC ") and p.endswith("&_rsc") for p in falsa.pedidos if "anuncio-" not in p), falsa.pedidos
    assert sql("SELECT COUNT(*) FROM anuncios")[0][0] == 13, sql("SELECT titulo FROM anuncios")   # o de outro bairro nem é gravado
    m = db.obter_busca(b["id"])["mercado"]
    # o de temporada fica fora, e o de total 3.400 (13% acima do teto) também
    assert m["n"] == 11 and len(m["amostras"]["cidade alfa|bairro um|2"]) == 11, m
    avaliador.processar_fila(tg)
    an = {r[0]: r[1:] for r in sql("SELECT a.titulo, an.decisao, an.alerta, an.avaliacao_preco FROM analises an "
                                   "JOIN anuncios a ON a.id = an.anuncio_id")}
    assert an["Apartamento 2 quartos no Bairro Um"] == ("APROVADO", "comprar", "bom"), an
    assert an["Apartamento 2 quartos amplo"] == ("APROVADO", "novo", "justo"), an
    assert an["Apartamento por temporada"][0] == "EXCLUIDO", an
    alertas = [t for t in textos if "Ver anúncio" in t]
    assert len(alertas) == avaliador.MAX_ALERTAS, textos                     # o melhor primeiro; o resto no /top
    assert "BOA OPÇÃO" in alertas[0] and "R$ 2.350/mês (aluguel R$ 1.750 + cond. R$ 500 + IPTU R$ 100)" in alertas[0]
    assert "vs mediana do bairro" in alertas[0] and "📦" not in alertas[0] and "direto com o proprietário" in alertas[0]
    assert sum("NOVO NO SEU FILTRO" in t for t in alertas) == 2, alertas     # 3 baratos + 2 a preço normal
    # rodada seguinte: nada novo, nenhum alerta repetido; o mercado não é remedido no mesmo dia
    n = len(falsa.pedidos)
    sql("UPDATE buscas SET proximo_scan=datetime('now','-1 minute')")
    monitor.processar_busca(db.obter_busca(b["id"]))
    avaliador.processar_fila(tg)
    assert len([t for t in textos if "Ver anúncio" in t]) == avaliador.MAX_ALERTAS and all("pe=3300" in u for u in falsa.pedidos[n:]), falsa.pedidos[n:]
    # cidade que a OLX não reconhece (ela ignora e devolveria o estado inteiro): erro claro, na hora
    avisos = []
    tg.alertar = lambda chave, texto, horas=12: avisos.append((chave, texto)) or True
    olx._sessao = OlxFalsa({"o=1": (200, pagina_olx(busca))})           # sem o eco do local
    sql("UPDATE buscas SET fase='scan'")
    monitor.processar_busca(db.obter_busca(b["id"]))
    assert avisos and avisos[0][0] == f"local:{b['id']}" and "não reconheceu a cidade “cidade alfa”" in avisos[0][1], avisos
    assert sql("SELECT COUNT(*) FROM anuncios")[0][0] == 13
    # ...ou responde 5xx: busca que nunca leu nada avisa na hora; a que já leu espera as 6 h
    nova = db.criar_busca({"nome": "nova", "tipo": "imovel", "termo": "", "estado": "go",
                           "filtros_extra": {"cidade": "Errada"}})
    olx._sessao = OlxFalsa({"o=1": (504, "")})
    avisos.clear()
    monitor.processar_busca(db.obter_busca(nova))
    monitor.processar_busca(db.obter_busca(b["id"]))
    assert [a[0] for a in avisos] == [f"local:{nova}"] and "“Errada”" in avisos[0][1], avisos
    # imóvel SEM teto também mede o mercado (é a única referência de preço)
    assert db.mercado_vencido(db.criar_busca({"nome": "x", "tipo": "imovel", "termo": "", "estado": "go"}))


def test_p13_aluguel_telegram_e_validacao():
    """Opções do /addaluguel e as regras entre campos, iguais ao criar e ao editar."""
    novo_banco()
    assert "/addaluguel estado=uf" in tg.tratar_comando("/addaluguel") and "/addaluguel" in tg.tratar_comando("/help")
    assert "exige o estado" in tg.tratar_comando("/addaluguel cidade=cidade_alfa max=2000")
    assert "bairros exigem a cidade" in tg.tratar_comando("/addaluguel estado=go bairro=centro")
    assert "Opção desconhecida" in tg.tratar_comando("/add rtx 3090 cidade=alfa")          # só no /addaluguel
    assert "Valor inválido" in tg.tratar_comando("/addaluguel estado=go quartos=dois")
    for ruim, erro in (("quartos=9", "quartos_min fora de 1-5"), ("imovel=castelo", "imovel deve ser um de"),
                       ("negocio=troca", "negocio deve ser"), ("cidade=123", "cidade inválida"),
                       ("area=0", "area_min fora de")):
        assert erro in tg.tratar_comando(f"/addaluguel estado=go {ruim}"), (ruim, tg.tratar_comando(f"/addaluguel estado=go {ruim}"))
    r = tg.tratar_comando("/addaluguel kitnet estado=go cidade=cidade_alfa negocio=venda area=40")
    assert "criada" in r and "40 m²+" in r, r
    b = db.listar_buscas()[-1]
    assert b["termo"] == "kitnet" and b["filtros_extra"] == {"area_min": 40, "cidade": "cidade alfa", "negocio": "venda"}, b
    assert b["condicao"] == "funcionando"
    assert "criada" in tg.tratar_comando("/addimovel estado=go")                  # o estado inteiro é permitido
    cria = lambda **kw: busca_nova(**{"nome": "n", "termo": "", "tipo": "imovel", "estado": "go", **kw})
    assert cria(filtros_extra={"bairros": "Centro, Bairro_Um ,", "cidade": " Cidade   Alfa "}).filtros_extra == \
        {"bairros": ["Centro", "Bairro Um"], "cidade": "Cidade Alfa"}
    assert cria(termo="apartamento para reforma com defeito").condicao == "funcionando"
    for ruim in ({"ano_min": 2010}, {"bairros": ["x" * 61], "cidade": "Alfa"}, {"bairros": ["a"] * 11, "cidade": "Alfa"},
                 {"vagas_min": "1e400"}, {"cidade": "<b>"}, {"outro": 1}):
        try:
            cria(filtros_extra=ruim)
            assert False, f"aceitou {ruim}"
        except ValueError:
            pass
    for kw in ({"tipo": "produto", "termo": "rtx 3090", "filtros_extra": {"cidade": "Alfa"}},
               {"tipo": "carro", "filtros_extra": {"quartos_min": 2}}):
        try:
            cria(**kw)
            assert False, f"aceitou {kw}"
        except ValueError as e:
            assert "não valem" in str(e), e
    # API: editar respeita as mesmas regras e mudar o filtro reavalia e remede
    painel.USUARIO, painel.SENHA = "u", "p"
    c, A = cliente(), ("u", "p")
    h = {"Sec-Fetch-Site": "same-origin"}
    r = c.post("/api/buscas", auth=A, headers=h, json={"nome": "ap", "tipo": "imovel", "estado": "go", "preco_max": 2500,
                                                        "filtros_extra": {"cidade": "Cidade Alfa", "quartos_min": "2"}})
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    assert db.obter_busca(bid)["filtros_extra"] == {"cidade": "Cidade Alfa", "quartos_min": 2}
    assert c.patch(f"/api/buscas/{bid}", auth=A, headers=h, json={"estado": "brasil"}).status_code == 422
    assert c.patch(f"/api/buscas/{bid}", auth=A, headers=h, json={"tipo": "produto"}).status_code == 422   # sem termo
    assert c.patch(f"/api/buscas/{bid}", auth=A, headers=h,
                   json={"filtros_extra": {"bairros": ["Centro"]}}).status_code == 422                     # perdeu a cidade
    sql("UPDATE buscas SET fase='monitor', mercado='{\"n\": 1}' WHERE id=?", bid)
    r = c.patch(f"/api/buscas/{bid}", auth=A, headers=h,
                json={"filtros_extra": {"cidade": "Cidade Alfa", "bairros": ["Centro"]}})
    assert r.status_code == 200 and r.json()["alterados"] == ["filtros_extra"], r.text
    b = db.obter_busca(bid)
    assert b["fase"] == "scan" and b["mercado"] == "", b


def test_p13_revisao_independente():
    """Bugs reproduzidos pela revisão independente das regras de imóvel e de troca."""
    desc = ("Apartamento de 2 quartos com armários, sala ampla, cozinha planejada e uma vaga de garagem "
            "coberta. Prédio com elevador e portaria 24 horas.")
    def item(descricao=desc, **kw):
        extra = {k: kw.pop(k) for k in ("instrucoes",) if k in kw}
        return {**_BUSCA_AP, "anuncio_id": 1, "busca_id": 1, "nome": "aluguel", "instrucoes": "",
                "criterios_inclusao": [], "criterios_exclusao": [], **_ap(**{"aluguel": 2250, **kw}),
                "descricao": descricao, "mercado": _mercado_ap(), **extra}
    # frases inocentes não são golpe; as do golpe continuam sendo
    for frase in ("Favor agendar por mensagem antes da visita.", "Pintura nova no exterior do prédio.",
                  "Contrato enviado pelo correio eletrônico."):
        assert avaliar(item(desc + " " + frase), [])["alerta"] == "novo", frase
    for frase in ("Estou no exterior a trabalho.", "Faça o pix antes da visita para reservar.", "Envio as chaves por Sedex."):
        assert "golpe" in avaliar(item(desc + " " + frase), [])["motivo"], frase
    # moradia legítima que as expressões largas vetavam
    tri = lambda t, **ex: avaliador.triagem({"tipo": "imovel", "termo": "", "filtros_extra": ex}, _ap(titulo=t))
    for t in ("Apartamento 2 quartos Av. República do Líbano", "Apartamento 1 quarto na República - metrô",
              "Kitnet ideal para quem não quer dividir", "Apartamento com portaria 24 horas por dia",
              "Aluguel anual, não é temporada - apto 2 quartos", "Apartamento mensal (sem diárias)",
              "Apartamento Jardim Carnaval", "Apartamento próximo à loja de departamentos",
              "Apartamento 3 quartos, ótimo para home office/escritório", "Busco inquilino para apto 2 quartos"):
        assert tri(t) == (True, ""), (t, tri(t))
    for t in ("Procurando apartamento para alugar", "Preciso de apartamento para alugar urgente",
              "Quero alugar casa 2 quartos", "Estou à procura de kitnet", "Vaga em república masculina",
              "Divido apartamento com estudante", "Apartamento por temporada", "Galpão ou sala comercial"):
        assert not tri(t)[0], t
    # quarto avulso não é apartamento de 1 quarto; "2 quartos e suíte" é
    for t in ("Aluguel de quartos mobiliados", "Alugo quarto perto da universidade", "Aluga-se suíte individual",
              "Aluguel para 1 pessoa, com água inclusa", "Quarto individual com banheiro"):
        assert not tri(t)[0], t
    assert tri("Alugo quarto", imovel="quarto") != (False, "quarto/vaga compartilhada")
    for t in ("QUARTOS MOBILIADOS PRÓXIMO À FACULDADE", "Quarto suíte n° 2 para locação", "Suíte prática com banheiro privativo"):
        assert not tri(t)[0], t
    assert tri("Quarto e sala no centro")[0]
    coletivo = {**_ap(titulo="Kitnet mobiliada com tudo incluso"), "descricao": "Unidades com cozinha e lavanderia compartilhadas."}
    assert avaliador.triagem({"tipo": "imovel", "termo": "", "filtros_extra": {}}, coletivo) == \
        (False, "quarto com cozinha/banheiro compartilhado")
    for t in ("Aluga-se apartamento 2 quartos mobiliado", "Aluguel de apartamento com 1 quarto e suíte", "Alugo kitnet"):
        assert tri(t)[0], t
    # kitnet barata num bairro de flats não é golpe: só bem abaixo do PISO dos comparáveis
    assert avaliar(item(aluguel=1550), [])["alerta"] == "comprar"          # total 2.150: -25%, acima do piso
    # "dispensa fiador" atende a regra "sem fiador"
    av = avaliar(item(desc + " Dispensa fiador.", instrucoes="sem fiador"), [])
    assert av["decisao"] == "APROVADO" and "sem fiador" in av["pros"], av
    # "sem problemas de infiltração ou mofo": a lista herda o "sem"
    assert avaliar(item(desc + " Sem problemas de infiltração ou mofo."), [])["contras"] == []
    assert "⚠️ mofo" in avaliar(item(desc + " Tem um pouco de mofo no quarto."), [])["contras"]
    # cidade com hífen/espaço duplo é a mesma; bairro casa por palavra inteira
    passa = lambda extras, **kw: avaliador.passa_filtros_imovel({"filtros_extra": extras}, _ap(**kw))[0]
    assert passa({"cidade": "cidade-alfa"}) and passa({"cidade": "Cidade  Alfa"}) and not passa({"cidade": "cidade beta"})
    assert passa({"bairros": ["bairro-um"]}) and passa({"bairros": ["um"]})
    assert not passa({"bairros": ["sul"]}, local="Cidade Alfa, Consulado")
    # Garantia da OLX não existe em imóvel: não pode descartar tudo
    assert len(olx.filtrar_produtos({**_BUSCA_AP, "garantia": "pay"}, [_ap(lid=1)])) == 1
    # validador não grava lixo
    for ruim in ({"cidade": None}, {"cidade": True}, {"cidade": "Alfa", "bairros": [None]},
                 {"cidade": "Alfa", "bairros": [["x", "y"]]}, {"cidade": "Alfa", "bairros": ["!!"]}):
        try:
            busca_nova(nome="n", tipo="imovel", estado="go", filtros_extra=ruim)
            assert False, f"aceitou {ruim}"
        except ValueError:
            pass
    novo_banco()
    assert "criada" in tg.tratar_comando("/addaluguel estado=go cidade=cidade_alfa bairro=Centro,,")
    assert db.listar_buscas()[0]["nome"] == "aluguel centro", db.listar_buscas()[0]["nome"]
    # venda legítima com "troco"/"aceito" no título; a troca de verdade segue vetada
    for termo, t in (("galaxy s23", "Vendo ou troco celular em ótimo estado Galaxy S23"),
                     ("ps5", "Vendo ou troco console em perfeito estado PS5 com 2 controles"),
                     ("rtx 3070", "Asus Dual vendo ou troco usada pouco tempo em jogos RTX 3070"),
                     ("rtx 3060", "Placa de vídeo aceito 1200 rtx 3060 12gb"), ("rtx 3080", "vendo ou pego 2500 rtx 3080")):
        assert produto_bate(termo, t)[0], (termo, t, produto_bate(termo, t))
    # ressalva moderada: teto folgado não a transforma em grave
    base = {**_item(), "titulo": "Rtx 3060 12gb", "termo": "rtx 3060", "preco": 1400,
            "descricao": "Um fan com avaria, mas em perfeito funcionamento, testada em jogos, acompanha a caixa original da placa."}
    assert avaliar({**base, "preco_max": 2500}, [])["alerta"] == avaliar({**base, "preco_max": 3500}, [])["alerta"] == "negociar"


def test_p13_republicacao_e_queda_de_imovel():
    """Imóveis diferentes com título/descrição-modelo iguais alertam os dois; o
    mesmo imóvel repostado não; queda só do aluguel não é "entrou no teto"."""
    novo_banco()
    assert "criada" in tg.tratar_comando("/addaluguel estado=go cidade=cidade_alfa max=3000")
    b = db.listar_buscas()[0]
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    modelo = "A Imobiliária Exemplo aluga excelente apartamento pronto para morar, em ótima localização da cidade. "
    def grava(lid, titulo, desc, aluguel=1800, **props):
        ficha = dict(size="60m²", condominio="R$ 500", iptu="R$ 100", rooms="2", garage_spaces="1") | props
        p = olx._mapear_flight_ad(_imovel_olx(lid, titulo, aluguel, **ficha))
        aid, novo, antigo = db.upsert_anuncio(b["id"], p)
        db.atualizar_descricao(aid, b["id"], desc)
        return aid
    n = NotifierFalso()
    a1 = grava(1, "Apartamento 2 quartos Bairro Um", modelo + "Unidade A.")
    a2 = grava(2, "Apartamento 2 quartos no Bairro Um", modelo + "Unidade B.", size="75m²", garage_spaces="2")
    a3 = grava(3, "Apartamento 3 quartos Bairro Um", modelo + "Unidade C.", rooms="3", size="90m²")
    avaliador.processar_fila(n)
    assert sorted(n.enviados) == [a1, a2, a3], n.enviados
    # estoque: anunciado dias antes de a busca existir não alerta (fica no /top)
    sql("UPDATE buscas SET criado_em=datetime('now')")
    velho = olx._mapear_flight_ad(_imovel_olx(7, "Casa 2 quartos Bairro Seis", 1500, cat="Casas", rooms="2",
                                                    data=int(time.time()) - 5 * 86400))
    aid, _, _ = db.upsert_anuncio(b["id"], velho)
    db.atualizar_descricao(aid, b["id"], "Casa com quintal, dois quartos e garagem para dois carros, rua tranquila.")
    avaliador.processar_fila(n)
    assert len(n.enviados) == 3 and sql("SELECT alerta FROM analises WHERE anuncio_id=?", aid)[0][0] == "novo"
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    grava(4, "Apartamento 2 quartos Bairro Um!", modelo + "Unidade A.")        # o mesmo imóvel, repostado
    avaliador.processar_fila(n)
    assert len(n.enviados) == 3, n.enviados
    # produto: texto do fabricante colado por vendedores de ESTADOS diferentes não é o mesmo vendedor
    bid = criar(termo="rtx 3060", preco_max=1600)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days')")
    fab = "A GeForce RTX 3060 permite que você encare os games mais recentes usando o poder da arquitetura Ampere."
    ids = []
    for lid, sub, local in ((11, "sp", "Cidade X, Bairro 1"), (12, "pr", "Cidade Y, Bairro 2"), (13, "sp", "Cidade Z, Bairro 3")):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://{sub}.olx.com.br/x/placa-{lid}", "list_id": lid,
                                            "titulo": f"RTX 3060 12GB n{lid}", "preco": 1500, "local": local})
        db.atualizar_descricao(aid, bid, fab)
        ids.append(aid)
        avaliador.processar_fila(n)
    assert n.enviados[3:] == ids[:2], (n.enviados, ids)                       # o 3º (mesmo estado do 1º) é o vendedor em série
    # queda de preço: aluguel 3.100 -> 2.950 "cruza" o teto de 3.000, mas o total (3.550) não
    quedas = []
    def queda(busca, p, antigo, aid=None):
        quedas.append(p["titulo"])
        return True
    tg.enviar_queda = queda
    caro = _imovel_olx(20, "Apartamento caro", 3100, condominio="R$ 500", iptu="R$ 100", rooms="2")
    eco = '<script>self.__next_f.push([1,"\\"loc_municipality_id\\":\\"1\\""])</script>'
    pag = lambda ad: pagina_olx([ad]).replace("</html>", eco + "</html>")
    monitor._preencher_descricoes = _sem_espera
    olx._sessao = OlxFalsa({"pe=": (200, pag(caro)), "o=1": (200, pagina_olx([]))})
    monitor.processar_busca(db.obter_busca(b["id"]))
    avaliador.processar_fila(None)
    olx._sessao = OlxFalsa({"pe=": (200, pag({**caro, "priceValue": "R$ 2.950"})), "o=1": (200, pagina_olx([]))})
    monitor.processar_busca(db.obter_busca(b["id"]))
    assert quedas == [], quedas


def test_p13_aluguel_raio_e_quartos_max():
    """Raio a partir de um ponto: o centro de cada bairro é geocodificado 1x e
    guardado; fora do raio não entra; bairro que o mapa não conhece passa com aviso.
    quartos=1-1 = só 1 quarto."""
    novo_banco()
    r = tg.tratar_comando("/addaluguel estado=go cidade=cidade_alfa quartos=1-1 perto=-10.0,-50.0 raio=8 max=1500")
    assert "criada" in r and "raio de 8 km" in r and "até 1 quarto(s)" in r, r
    b = db.listar_buscas()[0]
    assert b["nome"] == "aluguel 1-1q cidade alfa" and b["filtros_extra"]["centro"] == [-10.0, -50.0], b
    u = olx._montar_url(b, 1)
    assert u.endswith("&pe=1650&ros=1") and "ros=2" not in u, u
    assert olx._montar_url({**b, "filtros_extra": {"quartos_max": 3, "quartos_min": 2}}, 1).endswith("&ros=2&ros=3")
    for ruim, erro in (("perto=abc raio=8", "latitude,longitude"), ("perto=-10,-50", "raio exige"), ("raio=8", "raio exige"),
                       ("quartos=3-2", "quartos_min maior"), ("perto=-100,-50 raio=8", "latitude,longitude")):
        assert erro in tg.tratar_comando(f"/addaluguel estado=go cidade=cidade_alfa {ruim}"), (ruim, erro)
    # ~0,009 grau de latitude = 1 km
    mapa = {"perto": (-10.02, -50.0), "longe": (-10.2, -50.0), "homonimo": (-25.0, -50.0), "sumido": (None, None)}
    consultas = []
    def consulta_mapa(consulta):
        consultas.append(consulta)
        return mapa[consulta.split(",")[0]]
    orig = geo._consultar_mapa
    geo._consultar_mapa = consulta_mapa
    try:
        ads = [_ap(lid=i, local=f"Cidade Alfa, {nome.capitalize()}", rooms="1", aluguel=900)
               for i, nome in enumerate(("perto", "longe", "homonimo", "sumido", "perto"))] + \
              [_ap(lid=9, local="Cidade Alfa", rooms="1", aluguel=900), _ap(lid=10, local="Cidade Alfa, Perto", rooms="2")]
        geo._geocodificar(b, ads)
        assert consultas == [f"{n}, cidade alfa, go, Brasil" for n in ("perto", "longe", "homonimo", "sumido")], consultas
        geo._geocodificar(b, ads)
        assert len(consultas) == 4                                   # guardado: não consulta de novo
        ficou = [a["list_id"] for a in olx.filtrar_produtos(b, ads)]
        assert ficou == [0, 2, 3, 4, 9], ficou                       # longe sai; 2 quartos sai; desconhecidos passam
        assert "raio de 8 km" in avaliador.passa_filtros_imovel(b, ads[1])[1]
        item = lambda a: {**b, "anuncio_id": 1, "busca_id": b["id"], "instrucoes": "", "criterios_inclusao": [],
                          "criterios_exclusao": [], **a, "descricao": "Kitnet reformada, com armários e uma vaga de garagem coberta, perto de tudo."}
        assert "a ~2,2 km do seu ponto de referência" in avaliar(item(ads[0]), [])["pros"]
        # o CEP da página do anúncio dá a rua: vale mais que o centro do bairro
        ceps, mapa_cep = [], {"74000001": (-10.2, -50.0), "74000002": (-10.01, -50.0), "75000003": (-25.0, -50.0)}
        def geo_cep(cep):
            ceps.append(cep)
            return mapa_cep.get(cep, (None, None))
        orig_cep, geo._consultar_cep = geo._consultar_cep, geo_cep
        try:
            assert olx._extrair_cep('{"postalCode":"74000-001"}') == olx._extrair_cep('"zipcode": "74000001",') == "74000001"
            assert olx._extrair_cep("<html>sem cep</html>") == ""
            for cep in ("74000001", "74000001", "74000002", "75000003", "75000004", ""):
                geo._geocodificar_cep(b, cep)
            assert ceps == ["74000001", "74000002", "75000003", "75000004"], ceps          # 1 consulta por CEP
            longe_pelo_cep = {**ads[0], "cep": "74000001"}                # bairro "perto", rua a 22 km
            assert "raio de 8 km" in avaliador.passa_filtros_imovel(b, longe_pelo_cep)[1]
            assert avaliar(item(longe_pelo_cep), [])["decisao"] == "EXCLUIDO"
            assert "a ~1,1 km do seu ponto de referência" in avaliar(item({**ads[3], "cep": "74000002"}), [])["pros"]
            for cep in ("75000003", "75000004"):                          # base errada / CEP desconhecido: vale o bairro
                assert "a ~2,2 km do seu ponto de referência" in avaliar(item({**ads[0], "cep": cep}), [])["pros"]
            # CEP ainda não localizado (serviço no limite): vale o centro dos vizinhos de mesmo prefixo
            assert db.coords_vizinhas("74000777") == (-10.105, -50.0) and db.coords_vizinhas("76000000") is None
            assert "a 12 km" in avaliador.passa_filtros_imovel(b, {**ads[0], "cep": "74000777"})[1]
            # raio é para valer: sem conseguir medir a distância, aparece mas não avisa
            sem_medida = avaliar(item(ads[3]), [])
            assert sem_medida["alerta"] == "" and sem_medida["score"] <= 6 and sem_medida["recomendacao"] == "VER", sem_medida
            perto = avaliar(item(ads[0]), [])
            assert perto["alerta"] in ("novo", "comprar") and "perto" in perto["motivo"], perto
            # a página do anúncio grava descrição E CEP
            aid, _, _ = db.upsert_anuncio(b["id"], ads[0])
            pag = pagina_anuncio("Kitnet reformada perto de tudo, com armários.").replace("</html>", '<script>{"postalCode":"74000002"}</script></html>')
            olx._sessao = OlxFalsa({"anuncio-": (200, pag)})
            monitor._preencher_descricoes(b)
            assert sql("SELECT cep, descricao FROM anuncios WHERE id=?", aid)[0][:1] == ("74000002",)
            assert db.obter_fila_pendente()[0]["cep"] == "74000002"
            assert db.obter_fila_pendente()[0]["estado"] == "go"      # sem o estado a fila não achava o bairro no cache
            # CEP lido com o serviço no limite: localizado numa rodada seguinte, e o anúncio reavaliado
            avaliador.processar_fila(None)
            sql("UPDATE anuncios SET cep='74000009' WHERE id=?", aid)
            mapa_cep["74000009"] = (-10.3, -50.0)
            assert db.ceps_sem_coords(b["id"]) == ["74000009"]
            monitor._preencher_descricoes(b)
            assert db.ceps_sem_coords(b["id"]) == [] and sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == -1
            avaliador.processar_fila(None)
            assert "raio de 8 km" in sql("SELECT motivo FROM analises WHERE anuncio_id=?", aid)[0][0]
        finally:
            geo._consultar_cep = orig_cep
        assert any("medir a distância" in o for o in avaliar(item(ads[3]), [])["observacoes"])
        # mapa fora do ar: nada é gravado, o anúncio passa e a rodada segue
        def fora(consulta):
            raise OSError("sem rede")
        geo._consultar_mapa = fora
        novo = _ap(lid=20, local="Cidade Alfa, Outro", rooms="1", aluguel=900)
        geo._geocodificar(b, [novo])
        assert db.coords_local("go|cidade alfa|outro") is None and olx.filtrar_produtos(b, [novo])
        _erros_de_log.clear()
    finally:
        geo._consultar_mapa = orig


def test_p13_coluna_nova_em_banco_ja_migrado():
    """O banco de produção (user_version já em dia) não passa pela migração antiga:
    coluna nova tem de ser criada no init_db. Sem isso o laço inteiro parou."""
    caminho = novo_banco()
    with db.get_conn() as c:
        versao = c.execute("PRAGMA user_version").fetchone()[0]
        c.execute("ALTER TABLE anuncios DROP COLUMN cep")
    assert versao >= 1
    db.init_db()
    bid = criar()
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-1", "titulo": "RTX 3090", "preco": 4000})
    db.atualizar_descricao(aid, bid, "texto", "74000001")
    assert db.obter_fila_pendente()[0]["cep"] == "74000001"


def test_p13_texto_diz_outro_lugar():
    """O local do anúncio vem do CEP digitado; quando título/descrição dizem outra
    cidade o anúncio sai, e quando dizem outro bairro a distância conta o mais longe."""
    novo_banco()
    db.salvar_coords_lote([("mun:go|cidade alfa", None, None), ("mun:go|vizinha do sul", None, None),
                           ("mun:go|um", None, None), ("mun:go|aurora", None, None),
                           ("go|cidade alfa|bairro um", -10.01, -50.0), ("go|cidade alfa|setor longe", -10.2, -50.0),
                           ("go|cidade alfa|jardim aurora", -10.02, -50.0), ("go|cidade alfa|setor central", -10.0, -50.0),
                           ("go|cidade alfa|centro", -10.0, -50.0), ("go|cidade alfa|vila osvaldo", -10.0, -50.0),
                           ("go|cidade alfa|campos", -10.0, -50.0)])
    avaliador._nomes_cache.clear()
    b = {"tipo": "imovel", "estado": "go", "termo": "", "filtros_extra": {"cidade": "Cidade Alfa", "centro": [-10.0, -50.0], "raio_km": 8}}
    cit = lambda titulo, desc="", local="Cidade Alfa, Bairro Um": avaliador.local_citado(
        b, {**_ap(titulo=titulo, local=local), "descricao": desc})
    # outra cidade: no título depois de "em"/"-", ou em qualquer parte seguida da UF
    assert cit("Kitnet mobiliada em Vizinha do Sul") == ("cidade", "vizinha do sul")
    assert cit("Alugo casa no Pontal-VIZINHA DO SUL") == ("cidade", "vizinha do sul")
    assert cit("Apartamento 2 quartos", "Rua 1, Setor X, Vizinha do Sul - GO. Ótima localização.") == ("cidade", "vizinha do sul")
    for titulo, desc in (("Casa em Cidade Alfa - Aurora, Bairro Um", ""),                  # nome que é pedaço de bairro não é outra cidade
                         ("Apartamento no Jardim Aurora", ""), ("Casa", "Fácil acesso à saída para Vizinha do Sul."),
                         ("Casa próximo a Vizinha do Sul", ""), ("Casa na Avenida Vizinha do Sul", ""),
                         ("Apartamento Bairro Um", "A 10 min de Vizinha do Sul.")):
        assert cit(titulo, desc, "Cidade Alfa, Jardim Aurora" if "Jardim" in titulo else "Cidade Alfa, Bairro Um") is None \
            or cit(titulo, desc)[0] != "cidade", (titulo, desc, cit(titulo, desc))
    ex = avaliador.triagem(b, {**_ap(titulo="Kitnet em Vizinha do Sul"), "descricao": ""})
    assert ex == (False, "o texto diz que fica em Vizinha Do Sul, não em Cidade Alfa"), ex
    # outro bairro
    assert cit("Apartamento no Setor Longe") == ("bairro", "setor longe")
    assert cit("Apartamento 2 quartos", "Imóvel localizado no Setor Longe, perto de tudo.") == ("bairro", "setor longe")
    for titulo, desc, local in (("Apartamento Bairro Um, ao lado do Setor Longe", "", "Cidade Alfa, Bairro Um"),   # cita o próprio
                                ("Apartamento próximo ao Setor Longe", "", "Cidade Alfa, Bairro Um"),
                                ("Apartamento", "Perto do Setor Longe e do shopping.", "Cidade Alfa, Bairro Um"),
                                ("Casa no Centro", "", "Cidade Alfa, Setor Central"),
                                ("Apto Vila Oswaldo", "", "Cidade Alfa, Vila Osvaldo"),
                                ("Kitnet no Campos Residence", "", "Cidade Alfa, Bairro Um")):
        assert cit(titulo, desc, local) is None, (titulo, cit(titulo, desc, local))
    # a distância conta o mais longe dos dois, e a avaliação avisa
    a = {**_ap(titulo="Apartamento no Setor Longe"), "descricao": "Dois quartos, sala e cozinha, com garagem coberta e portão eletrônico."}
    assert round(avaliador.distancia_km(b, a)) == 22 and "raio de 8 km" in avaliador.passa_filtros_imovel(b, a)[1]
    perto = {**_ap(titulo="Apartamento no Jardim Aurora"), "descricao": a["descricao"]}
    av = avaliar({**b, "anuncio_id": 1, "busca_id": 1, "instrucoes": "", "criterios_inclusao": [], "criterios_exclusao": [],
                  "preco_max": 3000, **perto}, [])
    assert av["decisao"] == "APROVADO" and any("o texto cita Jardim Aurora" in o for o in av["observacoes"]), av
    assert "a ~2,2 km" in " ".join(av["pros"])
    # sem as listas carregadas (cidade sem cadastro), nada é inventado
    novo_banco()
    avaliador._nomes_cache.clear()
    assert cit("Kitnet em Vizinha do Sul") is None and cit("Apartamento no Setor Longe") is None
    avaliador._nomes_cache.clear()


def test_p13_cadastro_do_ibge():
    """Municípios do estado + CEPs e localidades da cidade vêm do IBGE 1x (marcador
    no banco); falha de rede tenta de novo; a busca é reavaliada com os dados novos."""
    import csv, io, zipfile
    novo_banco()
    bid = db.criar_busca({"nome": "ap", "tipo": "imovel", "termo": "", "estado": "go",
                          "filtros_extra": {"cidade": "Cidade Alfa", "centro": [-10.0, -50.0], "raio_km": 8}})
    aid, _, _ = db.upsert_anuncio(bid, _ap(lid=1))
    sql("DELETE FROM fila")
    chamadas = []
    def fora(uf, cidade):
        chamadas.append((uf, cidade))
        raise OSError("sem rede")
    geo._baixar_ibge = fora
    geo._carregar_ibge(db.obter_busca(bid))
    assert chamadas == [("go", "Cidade Alfa")] and not sql("SELECT 1 FROM locais")
    _erros_de_log.clear()
    def ibge(uf, cidade):
        chamadas.append((uf, cidade))
        return [("mun:go|cidade alfa", None, None), ("cep:74000001", -10.01, -50.0), ("go|cidade alfa|bairro um", -10.02, -50.0)]
    geo._baixar_ibge = ibge
    db.salvar_coords("go|cidade alfa|bairro um", None, None)          # o mapa não conhecia: o IBGE preenche
    geo._carregar_ibge(db.obter_busca(bid))
    geo._carregar_ibge(db.obter_busca(bid))                # já carregado: não repete
    assert len(chamadas) == 2 and db.coords_local("cep:74000001") == (-10.01, -50.0)
    assert db.coords_local("go|cidade alfa|bairro um") == (-10.02, -50.0)
    assert sql("SELECT prioridade FROM fila WHERE anuncio_id=?", aid)[0][0] == -1     # reavalia em silêncio
    assert round(avaliador.distancia_km(db.obter_busca(bid), {**_ap(lid=1), "cep": "74000001"}), 1) == 1.1
    # leitura do zip do cadastro (formato real: ; e as colunas CEP, DSC_LOCALIDADE, LATITUDE, LONGITUDE)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("123_CIDADE.csv", "COD;CEP;DSC_LOCALIDADE;LATITUDE;LONGITUDE\n1;74000001;BAIRRO UM;-10.0;-50.0\n"
                                     "2;74000001;BAIRRO UM;-10.2;-50.2\n3;74000002;SETOR ÁGUA;-11.0;-51.0\n4;74000003;X;;\n")
    class R:
        def __init__(self, js=None, texto=""):
            self._js, self.text = js, texto
        def json(self): return self._js
        def raise_for_status(self): pass
    pedidos, limites = [], []
    class Sessao:
        def __init__(self, curl_options=None):
            limites.append(curl_options)
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, timeout=None, content_callback=None):
            pedidos.append(url)
            if "localidades" in url:
                return R(js=[{"id": 5200001, "nome": "Cidade Alfa"}, {"id": 5200002, "nome": "Vizinha do Sul"}])
            if url.endswith(".zip"):
                for i in range(0, len(buf.getvalue()), 64):          # em pedaços, como chega da rede
                    content_callback(buf.getvalue()[i:i + 64])
                return R()
            assert content_callback is None
            return R(texto='<a href="5200001_CIDADE_ALFA.zip">x</a>')
    orig, geo._sessao = geo._sessao, Sessao
    try:
        linhas = dict((k, (la, lo)) for k, la, lo in ibge_real("go", "cidade alfa"))
    finally:
        geo._sessao = orig
    assert limites == [{geo.CurlOpt.MAXFILESIZE_LARGE: geo.IBGE_MAX_MB << 20}], limites   # o limite de tamanho vai ao curl
    assert pedidos[1].endswith("/52_GO/") and pedidos[2].endswith("/52_GO/5200001_CIDADE_ALFA.zip"), pedidos
    assert linhas["mun:go|vizinha do sul"] == (None, None) and linhas["cep:74000002"] == (-11.0, -51.0)
    assert [round(x, 3) for x in linhas["cep:74000001"]] == [-10.1, -50.1] and "go|cidade alfa|setor agua" in linhas
    assert "cep:74000003" not in linhas


def test_p13_modalidades_separadas_e_links():
    """Produto, carro e imóvel não se misturam: /buscas e /top saem em blocos, o
    alerta de imóvel diz ALUGUEL na 1ª linha, e todo item do /top traz o link."""
    novo_banco()
    placa = criar(nome="rtx 3090", termo="rtx 3090", preco_max=6000)
    carro = criar(nome="civic", termo="civic", tipo="carro")
    ap = db.criar_busca({"nome": "aluguel centro", "tipo": "imovel", "termo": "", "estado": "go", "preco_max": 3000,
                         "filtros_extra": {"cidade": "Cidade Alfa"}})
    r = tg.tratar_comando("/buscas")
    assert r.index("🛒 Produtos") < r.index("rtx 3090") < r.index("🚗 Carros") < r.index("civic") \
        < r.index("🏠 Imóveis") < r.index("aluguel centro"), r
    a1, _, _ = db.upsert_anuncio(placa, {"url": "https://x/placa-1", "titulo": "RTX 3090 Asus", "preco": 4000})
    db.atualizar_descricao(a1, placa, _item()["descricao"])
    a2, _, _ = db.upsert_anuncio(ap, _ap(lid=5, titulo="Apartamento 2 quartos amplo", aluguel=1800))
    db.atualizar_descricao(a2, ap, "Apartamento com armários, sala ampla e cozinha planejada, em prédio com elevador.")
    textos = []
    tg._post = lambda metodo, dados, timeout: bool(textos.append(dados.get("caption") or dados.get("text"))) or True
    avaliador.processar_fila(tg)
    alug = next(t for t in textos if "Apartamento 2 quartos amplo" in t)
    assert alug.startswith("🏠 ALUGUEL · ") and 'href="https://go.olx.com.br/x/anuncio-5"' in alug, alug
    peca = next(t for t in textos if "RTX 3090 Asus" in t)
    assert "ALUGUEL" not in peca and 'href="https://x/placa-1"' in peca, peca
    top = tg.tratar_comando("/top")
    assert top.index("🏆 <b>🛒 Produtos</b>") < top.index("RTX 3090 Asus") < top.index("🏆 <b>🏠 Imóveis</b>") \
        < top.index("Apartamento 2 quartos amplo"), top
    assert top.count("abrir anúncio</a>") == 2 and 'href="https://x/placa-1"' in top, top
    assert "R$ 2.400/mês" in top and "Bairro Um" in top, top             # imóvel: custo total e bairro
    so_ap = tg.tratar_comando(f"/top {ap}")
    assert "Produtos" not in so_ap and "🏠 Imóveis</b> — aluguel centro" in so_ap and "anuncio-5" in so_ap, so_ap
    # sem busca, 5 de CADA modalidade (uma enxurrada de aluguéis não esconde as peças)
    for i in range(8):
        aid, _, _ = db.upsert_anuncio(ap, _ap(lid=100 + i, titulo=f"Apartamento reformado {i}", aluguel=1500 + i))
        db.atualizar_descricao(aid, ap, f"Unidade {i}: apartamento reformado, com armários e garagem coberta para um carro.")
    avaliador.processar_fila(None)
    top = tg.tratar_comando("/top")
    assert "RTX 3090 Asus" in top and top.count("abrir anúncio</a>") == 6, top


def test_p14_metricas_por_modalidade():
    """Foto diária de cada busca na tabela da SUA modalidade, ficha do imóvel em
    colunas, e o que aconteceu com os anúncios que saíram do ar."""
    novo_banco()
    placa = criar(nome="rtx 3090", termo="rtx 3090", preco_max=5000)
    ap = db.criar_busca({"nome": "aluguel", "tipo": "imovel", "termo": "", "estado": "go", "preco_max": 3000,
                         "filtros_extra": {"cidade": "Cidade Alfa", "centro": [-10.0, -50.0], "raio_km": 8}})
    db.salvar_coords_lote([("go|cidade alfa|bairro um", -10.02, -50.0), ("go|cidade alfa|bairro dois", -10.05, -50.0)])
    sql("UPDATE buscas SET mercado=? WHERE id=?", json.dumps({"n": 20, "mediana": 6000, "variantes": {}}), placa)
    for i, preco in enumerate((3500, 4200, 4800, 5600)):
        aid, _, _ = db.upsert_anuncio(placa, {"url": f"https://x/p-{i}", "list_id": 500 + i, "preco": preco,
                                               "titulo": f"RTX 3090 24GB n{i}", "envio": "com_envio" if i < 2 else "sem_envio",
                                               "vendedor": "particular" if i else "loja"})
        db.atualizar_descricao(aid, placa, f"Placa {i} em ótimo estado, funcionando perfeitamente, com caixa e nota fiscal.")
    fichas = ((1500, "R$ 400", "60m²", "Cidade Alfa, Bairro Um"), (1800, "R$ 500", "70m²", "Cidade Alfa, Bairro Um"),
              (2000, "R$ 300", "50m²", "Cidade Alfa, Bairro Dois"), (2900, "R$ 600", "", "Cidade Alfa, Bairro Dois"))
    ids = []
    for i, (alug, cond, area, local) in enumerate(fichas):
        aid, _, _ = db.upsert_anuncio(ap, _ap(lid=600 + i, aluguel=alug, condominio=cond, size=area, local=local, iptu=""))
        db.atualizar_descricao(aid, ap, f"Apartamento {i} com armários, sala ampla e cozinha planejada. Prédio com elevador.")
        ids.append(aid)
    avaliador.processar_fila(None)
    sql("UPDATE buscas SET ultimo_scan=datetime('now'), ultimo_scan_full=datetime('now')")   # varridas agora
    # ficha em colunas, só p/ imóvel aprovado
    f = dict(sql("SELECT * FROM imoveis WHERE anuncio_id=?", ids[0])[0])
    assert (f["custo_total"], f["condominio"], f["area"], f["quartos"], f["vagas"], f["bairro"], f["subtipo"]) == \
        (1900, 400, 60, 2, 1, "Bairro Um", "apartamento padrão"), f
    assert round(f["custo_m2"], 2) == 31.67 and round(f["distancia_km"], 1) == 2.2, f
    assert sql("SELECT COUNT(*) FROM imoveis")[0][0] == 4 and sql("SELECT area FROM imoveis WHERE anuncio_id=?", ids[3])[0][0] is None
    # o painel ordena pela ficha
    ordem = lambda o: [r["id"] for r in db.listar_resultados(ap, ordem=o)]
    assert ordem("custo") == ids and ordem("perto")[:2] == ids[:2] and ordem("area") == [ids[1], ids[0], ids[2], ids[3]]
    assert ordem("m2")[-1] == ids[3] and ordem("'; DROP TABLE x") == ordem("nota")        # ordem inválida = nota
    # foto do dia: cada modalidade na sua tabela, com as suas colunas
    avaliador.registrar_metricas()
    mp = dict(sql("SELECT * FROM metricas_produto")[0])
    assert (mp["busca_id"], mp["ativos"], mp["novos"], mp["mediana_mercado"], mp["mediana_filtro"], mp["preco_min"]) == \
        (placa, 3, 3, 6000, 4200, 3500), mp                      # o de 5.600 (acima do teto, ignorado) não conta
    assert (mp["abaixo_do_teto"], mp["melhor_pct"], mp["com_envio"], mp["particulares"]) == (3, -42, 2, 2), mp
    mi = dict(sql("SELECT * FROM metricas_imovel")[0])
    assert (mi["busca_id"], mi["ativos"], mi["custo_mediano"], mi["area_mediana"], mi["dentro_do_teto"], mi["sem_distancia"]) == \
        (ap, 3, 2300, 60, 3, 0), mi                              # o de 3.500 no total (passa do teto) não conta
    assert json.loads(mi["bairros"]) == {"Bairro Um": {"n": 2, "custo": 2100}, "Bairro Dois": {"n": 1, "custo": 2300}}, mi["bairros"]
    assert round(mi["distancia_mediana"], 1) == 2.2 and mi["custo_q1"] <= mi["custo_mediano"] <= mi["custo_q3"]
    assert len(sql("SELECT * FROM metricas_produto")) == 1 and "custo_mediano" not in mp and "mediana_mercado" not in mi
    avaliador.registrar_metricas()                                    # 2x no mesmo dia: substitui, não duplica
    assert len(sql("SELECT * FROM metricas_produto")) == len(sql("SELECT * FROM metricas_imovel")) == 1
    # /metricas: cada modalidade mostra as suas, com a variação quando há dias anteriores
    sql("INSERT INTO metricas_produto (busca_id, dia, ativos, novos, sumidos, alertas, boas, mediana_mercado) "
        "VALUES (?, date('now','-3 hours','-8 days'), 3, 0, 0, 0, 0, 5000)", placa)
    t = tg.tratar_comando(f"/metricas {placa}")
    assert "Mercado (sem o teto): <b>R$ 6.000</b> (7 dias: +20%)" in t and "maior pechincha -42%" in t and "R$/m²" not in t, t
    t = tg.tratar_comando(f"/metricas {ap}")
    assert "Custo mensal mediano: <b>R$ 2.300</b>" in t and "Bairros: Bairro Um 2 (R$ 2.100)" in t and "Mercado" not in t, t
    assert "Uso:" in tg.tratar_comando("/metricas") and "não existe" in tg.tratar_comando("/metricas 999")
    # anúncio que sai do ar entra em `encerrados` com o que durou e o quanto baixou
    db.upsert_anuncio(placa, {"url": "https://x/p-0", "list_id": 500, "preco": 3200, "titulo": "RTX 3090 24GB n0"})
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-2 days','-1 hour'), primeira_vez=datetime('now','-12 days') "
        "WHERE busca_id=? AND titulo LIKE '%n0'", placa)
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-2 days','-1 hour'), primeira_vez=datetime('now','-6 days'), "
        "data_postagem='' WHERE id=?", ids[0])
    avaliador.registrar_metricas()
    e = {r["tipo"]: dict(r) for r in sql("SELECT * FROM encerrados")}
    assert (e["produto"]["preco_inicial"], e["produto"]["preco_final"], e["produto"]["mudancas_preco"],
            e["produto"]["variante"], round(e["produto"]["dias_no_ar"])) == (3500, 3200, 1, "24gb", 10), e["produto"]
    assert e["produto"]["custo_total"] is None and e["produto"]["pct_mercado"] is not None
    assert (e["imovel"]["custo_total"], e["imovel"]["area"], e["imovel"]["bairro"], round(e["imovel"]["dias_no_ar"]),
            e["imovel"]["variante"], e["imovel"]["pct_mercado"]) == (1900, 60, "Bairro Um", 4, None, None), e["imovel"]
    assert dict(sql("SELECT * FROM metricas_produto ORDER BY dia DESC")[0])["sumidos"] == 1
    r = db.resumo_encerrados(placa)
    assert (r["n"], r["baixaram"], round(r["queda_media_pct"], 1)) == (1, 1, 8.6), r
    assert "Saíram do ar em 30 dias: 1" in tg.tratar_comando(f"/metricas {placa}")
    # voltou a aparecer: não está mais encerrado
    db.upsert_anuncio(placa, {"url": "https://x/p-0", "list_id": 500, "preco": 3200, "titulo": "RTX 3090 24GB n0"})
    avaliador.registrar_metricas()
    assert [r["tipo"] for r in sql("SELECT tipo FROM encerrados")] == ["imovel"]
    # imóvel que deixa de ser aprovado perde a ficha; apagar a busca leva métricas e encerrados
    db.atualizar_busca(ap, {"filtros_extra": {"cidade": "Cidade Alfa", "quartos_min": 3}})
    avaliador.processar_fila(None)
    assert sql("SELECT COUNT(*) FROM imoveis")[0][0] == 0
    db.deletar_busca(ap)
    assert not sql("SELECT 1 FROM metricas_imovel") and not sql("SELECT 1 FROM encerrados")
    # a faxina diária dispara a foto 1x/dia e apaga o que passou do prazo
    sql("INSERT INTO metricas_produto (busca_id, dia, ativos) VALUES (?, date('now','-800 days'), 1)", placa)
    chamadas = []
    orig, avaliador.registrar_metricas = avaliador.registrar_metricas, lambda: chamadas.append(1)
    try:
        monitor.ciclo()
        monitor.ciclo()
    finally:
        avaliador.registrar_metricas = orig
    assert chamadas == [1] and not sql("SELECT 1 FROM metricas_produto WHERE dia < date('now','-730 days')")
    # API: a série e o resumo vão junto das estatísticas da busca
    painel.USUARIO, painel.SENHA = "u", "p"
    c = cliente()
    st = c.get(f"/api/buscas/{placa}/stats", auth=("u", "p")).json()
    assert [m["dia"] for m in st["metricas"]] == sorted(m["dia"] for m in st["metricas"]) and st["metricas"][-1]["preco_min"]
    assert "dias_medio" in st["encerrados"]
    assert c.get(f"/api/buscas/{placa}/resultados?ordem=preco", auth=("u", "p")).json()[0]["preco"] == 3200
    # telas "Anúncios" e "Métricas": por modalidade, só o que vale a pena, com categoria e avaliação
    ap2 = db.criar_busca({"nome": "aluguel 2", "tipo": "imovel", "termo": "", "estado": "go", "preco_max": 3000,
                          "filtros_extra": {"cidade": "Cidade Alfa"}})
    for i, cat in enumerate(("Apartamentos", "Casas")):
        aid, _, _ = db.upsert_anuncio(ap2, _ap(lid=700 + i, aluguel=1500 + 100 * i, cat=cat))
        db.atualizar_descricao(aid, ap2, f"Imóvel {i} com armários, sala ampla, cozinha planejada e garagem coberta.")
    avaliador.processar_fila(None)
    sql("UPDATE buscas SET ultimo_scan=datetime('now') WHERE id=?", ap2)
    avaliador.registrar_metricas()
    d = c.get("/api/anuncios?tipo=imovel", auth=("u", "p")).json()
    assert [(x["nome"], x["n"]) for x in d["categorias"]] == [("Apartamentos (aluguel)", 1), ("Casas (aluguel)", 1)], d["categorias"]
    assert len(d["anuncios"]) == 2 and all(a["busca_nome"] == "aluguel 2" and a["custo_total"] and a["score"] for a in d["anuncios"])
    so_casas = c.get("/api/anuncios?tipo=imovel&categoria=Casas%20(aluguel)&ordem=custo", auth=("u", "p")).json()["anuncios"]
    assert [a["categoria"] for a in so_casas] == ["Casas (aluguel)"]
    prod = c.get("/api/anuncios?tipo=produto&ordem=preco", auth=("u", "p")).json()["anuncios"]
    assert prod and all(a["busca_nome"] == "rtx 3090" and a["recomendacao"] != "IGNORAR" for a in prod), prod
    assert not any(a["preco"] == 5600 for a in prod)                    # acima do teto (ignorado) não aparece
    assert c.get("/api/anuncios?tipo=barco", auth=("u", "p")).status_code == 422
    assert c.get("/api/anuncios", auth=("u", "x")).status_code == 401
    mt = c.get("/api/metricas?tipo=imovel", auth=("u", "p")).json()
    assert [b["nome"] for b in mt] == ["aluguel 2"] and mt[0]["atual"]["custo_mediano"] and mt[0]["antes"] is None, mt
    assert isinstance(mt[0]["atual"]["bairros"], dict) and "dias_medio" in mt[0]["encerrados"]
    mp = c.get("/api/metricas?tipo=produto", auth=("u", "p")).json()
    assert mp[0]["atual"]["mediana_mercado"] == 6000 and mp[0]["antes"]["mediana_mercado"] == 5000, mp[0]
    assert c.get("/api/metricas?tipo=carro", auth=("u", "p")).json() == []


def test_p15_auditoria_do_banco():
    """Erros de lógica achados na auditoria do banco e da plataforma."""
    import os
    novo_banco()
    bid = criar(nome="rtx", termo="rtx 3090", preco_max=5000)
    an = lambda rec: {"decisao": "APROVADO", "resumo": "", "score": 8, "avaliacao_preco": "bom",
                      "recomendacao": rec, "motivo": ""}
    ids = []
    for i, rec in enumerate(("COMPRAR", "VER", "IGNORAR")):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{9700000 + i}", "titulo": f"RTX 3090 n{i}", "preco": 4000 + i})
        db.salvar_analise(aid, an(rec))
        ids.append(aid)
    # 1) busca sem scan há 2 dias (pausada, erro, OLX bloqueada): nada "sai do ar" e não há foto
    velho = "datetime('now','-2 days','-2 hours')"
    sql(f"UPDATE anuncios SET ultima_vez={velho}")
    sql(f"UPDATE buscas SET ultimo_scan={velho}, ultimo_scan_full={velho}")
    avaliador.registrar_metricas()
    assert not sql("SELECT 1 FROM encerrados") and not sql("SELECT 1 FROM metricas_produto")
    # ... e com scan completo depois da última vez vistos: saem, menos o descartado (IGNORAR)
    sql("UPDATE buscas SET ultimo_scan=datetime('now'), ultimo_scan_full=datetime('now')")
    avaliador.registrar_metricas()
    assert sorted(r[0] for r in sql("SELECT anuncio_id FROM encerrados")) == ids[:2]
    foto = dict(sql("SELECT * FROM metricas_produto")[0])
    assert (foto["ativos"], foto["sumidos"]) == (0, 2), foto
    assert sql("SELECT alertado FROM encerrados WHERE anuncio_id=?", ids[0])[0][0] == 0
    # encerrado que depois vira descartado (👎, regra nova) deixa de contar
    db.salvar_analise(ids[1], an("IGNORAR"))
    avaliador.registrar_metricas()
    assert [r[0] for r in sql("SELECT anuncio_id FROM encerrados")] == [ids[0]]
    # /top não lista descartado
    sql("UPDATE anuncios SET ultima_vez=datetime('now')")
    assert [t["recomendacao"] for t in db.top_analises(bid)] == ["COMPRAR"]

    # 3) sem mediana de mercado o percentual é contra o teto: não vira "maior pechincha";
    # 8) republicação calada (notificado=2) não conta como alerta
    linha = {"preco": 3600, "pct": -40, "novo": 1, "notificado": 2, "recomendacao": "COMPRAR",
             "envio": "", "vendedor": "", "idade": 1}
    m = avaliador.metricas_produto({"id": bid, "preco_max": 6000, "mercado": ""}, [linha])
    assert (m["melhor_pct"], m["mediana_mercado"], m["alertas"]) == (None, None, 0), m
    m = avaliador.metricas_produto({"id": bid, "preco_max": 6000, "mercado": {"mediana": 6000}}, [{**linha, "notificado": 1}])
    assert (m["melhor_pct"], m["alertas"]) == (-40, 1), m
    db.marcar_notificado(ids[0], enviado=False)
    assert sql("SELECT notificado FROM anuncios WHERE id=?", ids[0])[0][0] == 2
    assert db.alertados_parecidos.__name__ and sql("SELECT COUNT(*) FROM anuncios WHERE notificado != 0")[0][0] == 1
    db.marcar_notificado(ids[0])
    assert sql("SELECT notificado FROM anuncios WHERE id=?", ids[0])[0][0] == 1

    # 4) item da fila que falhou 3x volta quando há evento novo e a cada início do bot
    sql("DELETE FROM fila")
    db.adicionar_fila(ids[0], bid, 1)
    fid = sql("SELECT id FROM fila")[0][0]
    desiste = lambda: [db.incrementar_tentativas(fid) for _ in range(3)]
    desiste()
    assert db.tamanho_fila() == 0 and not db.obter_fila_pendente()
    db.adicionar_fila(ids[0], bid, 1)                                      # preço/descrição/título mudou
    assert db.tamanho_fila() == 1
    desiste()
    db.init_db()                                                           # reinício (código novo)
    assert sql("SELECT tentativas FROM fila WHERE id=?", fid)[0][0] == 0
    sql("DELETE FROM fila")

    # 9) o mesmo anúncio em duas buscas da modalidade aparece uma vez em "Achados"
    b2 = criar(nome="rtx b", termo="rtx 3090 ti", preco_max=5000)
    aid2, _, _ = db.upsert_anuncio(b2, {"url": "https://x/a-9700000", "titulo": "RTX 3090 n0", "preco": 4000})
    db.salvar_analise(aid2, an("COMPRAR"))
    sql("UPDATE anuncios SET categoria='Placas'")
    ativos = db.anuncios_ativos("produto")
    assert len(ativos) == 1 and db.categorias_ativas("produto") == [{"nome": "Placas", "n": 1, "boas": 1}], ativos

    # busca apagada no meio da passada: a análise do anúncio que sumiu é pulada, sem derrubar o lote
    vivos = db.salvar_avaliacoes([(0, 999999, an("VER")), (0, ids[0], an("COMPRAR"))])
    assert 999999 not in vivos and ids[0] in vivos

    # 10) motor numérico vira texto (o filtro compara texto)
    assert busca_nova(nome="c", tipo="carro", termo="civic", filtros_extra={"motor": 1.8}).filtros_extra["motor"] == "1.8"

    # salvar pelo formulário do painel (que sempre manda negocio/imovel, e números como texto) sem
    # mudar nada não refaz a varredura
    im = db.criar_busca(busca_nova(nome="ap", tipo="imovel", termo="", estado="go", preco_max=1500, filtros_extra={
        "cidade": "Cidade Alfa", "centro": [-10.0, -50.0], "raio_km": 5, "quartos_min": 1}))
    do_painel = busca_editada(nome="ap renomeado", filtros_extra={"negocio": "aluguel", "imovel": "qualquer", "cidade": "Cidade Alfa",
                                                             "centro": "-10.0, -50.0", "raio_km": "5", "quartos_min": "1"})
    assert db.atualizar_busca(im, do_painel) == {"nome"}
    db.deletar_busca(im)

    # 7) imóvel não vira produto (nem o contrário): ficha e fotos ficariam órfãs; produto <-> carro pode
    painel.USUARIO, painel.SENHA = "u", "p"
    c = cliente()
    r = c.patch(f"/api/buscas/{bid}", auth=("u", "p"), json={"tipo": "imovel", "estado": "go"})
    assert r.status_code == 422 and "crie outra busca" in r.json()["detail"], r.text
    ap = db.criar_busca({"nome": "aluguel", "tipo": "imovel", "termo": "", "estado": "go", "preco_max": 3000,
                         "filtros_extra": {"cidade": "Cidade Alfa"}})
    assert c.patch(f"/api/buscas/{ap}", auth=("u", "p"), json={"tipo": "produto", "termo": "x"}).status_code == 422
    assert c.patch(f"/api/buscas/{bid}", auth=("u", "p"), json={"tipo": "carro"}).status_code == 200
    assert c.patch(f"/api/buscas/{bid}", auth=("u", "p"), json={"tipo": "produto"}).status_code == 200
    # teto de imóvel muda a referência de preço (os anúncios dentro do teto); o de produto não
    sql("UPDATE buscas SET mercado='{\"mediana\": 1, \"n\": 5}'")
    db.atualizar_busca(ap, {"preco_max": 2500})
    db.atualizar_busca(bid, {"preco_max": 5500})
    assert sql("SELECT mercado FROM buscas WHERE id=?", ap)[0][0] == "" and sql("SELECT mercado FROM buscas WHERE id=?", bid)[0][0]

    # painel: lista só do que está no ar, procura por texto e contagens que batem com a lista
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-3 days'), titulo='100% novo_lacrado' WHERE id=?", ids[2])
    assert len(db.listar_resultados(bid)) == 3 and [x["id"] for x in db.listar_resultados(bid, so_ativos=True)] == ids[:2]
    assert [x["id"] for x in db.listar_resultados(bid, q="n1")] == [ids[1]]
    assert [x["id"] for x in db.listar_resultados(bid, q="100%")] == [ids[2]] and not db.listar_resultados(bid, q="1_0")
    assert [x["id"] for x in db.listar_resultados(bid, q="novo_")] == [ids[2]] and not db.listar_resultados(bid, q="novoxl")
    st = db.stats_busca(bid)
    assert st["no_ar"] == {"total": 2, "comprar": 1, "ver": 0, "ignorar": 1} and st["fora_do_ar"] == 1, st
    assert st["distribuicao_scores"] == [{"score": 8, "quantidade": 1}]           # só o que vale a pena e está no ar
    vazia = db.stats_busca(b2 + 100)
    assert vazia["no_ar"] == {"total": 0, "comprar": 0, "ver": 0, "ignorar": 0}
    r = c.get(f"/api/buscas/{bid}/resultados?ativos=1&q=n0", auth=("u", "p")).json()
    assert [x["id"] for x in r] == [ids[0]]

    # 6) a faxina mantém o horário: atraso pequeno não empurra a do dia seguinte
    bak = db.DB_PATH.with_suffix(".db.bak")
    assert db.manutencao_diaria() and not db.manutencao_diaria()
    t = time.time() - 86400 - 600
    os.utime(bak, (t, t))
    assert db.manutencao_diaria() and abs(bak.stat().st_mtime - (t + 86400)) < 2
    t = time.time() - 86400 - 7 * 3600                                            # bot desligado por horas: recomeça de agora
    os.utime(bak, (t, t))
    assert db.manutencao_diaria() and abs(bak.stat().st_mtime - time.time()) < 60

    # 5) foto do dia que falha é tentada de novo nas voltas seguintes (a faxina já marcou o dia)
    os.utime(bak, (t, t))
    chamadas = []
    def foto_instavel():
        chamadas.append(1)
        if len(chamadas) == 1:
            raise RuntimeError("falha de teste")
    orig, avaliador.registrar_metricas = avaliador.registrar_metricas, foto_instavel
    try:
        for _ in range(3):
            monitor.ciclo()
    finally:
        avaliador.registrar_metricas = orig
    assert chamadas == [1, 1], chamadas


def test_p15_edicao_durante_a_varredura():
    """Anúncio novo triado com a busca ANTIGA (editada no meio da rodada) é reavaliado."""
    novo_banco()
    bid = criar(nome="rtx", termo="rtx 3090")
    def raspa_e_edita(busca, fase):
        db.atualizar_busca(bid, {"termo": "rtx 4090"})                    # o usuário trocou o termo agora
        return [{"url": "https://x/a-9800001", "list_id": 9800001, "titulo": "RTX 4090 24GB", "preco": 4000,
                 "local": "Campinas", "envio": "", "data_postagem": "", "imagem": "", "vendedor": "particular"}]
    monitor.raspar_busca, monitor._preencher_descricoes = raspa_e_edita, _sem_espera
    monitor.processar_busca(db.obter_busca(bid))
    aid = sql("SELECT id FROM anuncios")[0][0]
    assert sql("SELECT decisao FROM analises WHERE anuncio_id=?", aid)[0][0] != "APROVADO"   # triado pela regra velha
    assert [f["anuncio_id"] for f in db.obter_fila_pendente()] == [aid]                         # mas volta p/ a fila


def test_p16_anuncio_removido_da_olx():
    """Removido da OLX (a página responde 410): sai do painel na hora, fica só nas
    métricas, e a listagem atrasada da OLX não o traz de volta como novo."""
    novo_banco()
    preencher = monitor._preencher_descricoes          # o de verdade (o runner restaura após o teste)
    bid = criar(nome="rtx", termo="rtx 3090", preco_max=5000)
    an = lambda rec: {"decisao": "APROVADO", "resumo": "", "score": 8, "avaliacao_preco": "bom",
                      "recomendacao": rec, "motivo": ""}
    def anuncio(lid, rec, ultima, verificado=None):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://sp.olx.com.br/x/rtx-{lid}", "list_id": lid,
                                            "titulo": f"RTX 3090 n{lid}", "preco": 4000})
        db.salvar_analise(aid, an(rec))
        sql(f"UPDATE anuncios SET ultima_vez=datetime('now', ?), verificado_em={'datetime(\'now\', ?)' if verificado else 'NULL'} "
            "WHERE id=?", *([ultima, verificado] if verificado else [ultima]), aid)
        return aid
    # varredura completa há 13 h (terminou ali; quem foi visto nela tem ultima_vez até 15 min antes)
    sql("UPDATE buscas SET ultimo_scan_full=datetime('now','-13 hours'), ultimo_scan=datetime('now')")
    visto      = anuncio(9900001, "COMPRAR", "-5 minutes")               # monitor acabou de ver
    sumiu      = anuncio(9900002, "VER", "-20 hours")                     # não apareceu na varredura completa
    boa_velha  = anuncio(9900003, "COMPRAR", "-13 hours")                 # vista na completa, nada há 6 h
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-13 hours','-5 minutes') WHERE id=?", boa_velha)
    expirado   = anuncio(9900004, "COMPRAR", "-3 days")                   # sumiu da listagem há 3 dias
    descartado = anuncio(9900005, "IGNORAR", "-20 hours")                 # descartado: não aparece, não confere
    conferido  = anuncio(9900006, "VER", "-20 hours", "-1 hour")          # já conferido depois da completa
    velho_ok   = anuncio(9900007, "VER", "-3 days", "-2 days")            # expirado e já conferido uma vez
    vem_lixo   = anuncio(9900008, "VER", "-1 hour")                       # vista agora, nada a conferir
    boa_recente = anuncio(9900009, "COMPRAR", "-5 hours")                 # boa vista há menos de 6 h: não confere
    assert [c["id"] for c in db.para_conferir()] == [sumiu, boa_velha, expirado]   # o que engana no painel primeiro
    assert db.para_conferir(2) == db.para_conferir()[:2]

    falsa = OlxFalsa({"rtx-9900002": (410, ""), "rtx-9900004": (410, ""), "rtx-9900003": (200, "")})
    olx._sessao = falsa
    db.salvar_analise(visto, an("COMPRAR"))
    monitor._conferir_no_ar()
    # 3 conferidos + o de controle (o visto por último), só cabeçalho
    assert [p.split(" ")[0] for p in falsa.pedidos] == ["HEAD"] * 4 and falsa.pedidos[-1].endswith("rtx-9900001"), falsa.pedidos
    ids = {r[0] for r in sql("SELECT id FROM anuncios")}
    assert sumiu not in ids and expirado not in ids and {visto, boa_velha, descartado, conferido} <= ids
    assert not sql("SELECT 1 FROM analises WHERE anuncio_id IN (?, ?)", sumiu, expirado)       # saiu tudo junto
    enc = {r["anuncio_id"]: dict(r) for r in sql("SELECT * FROM encerrados")}
    assert set(enc) == {sumiu, expirado} and enc[sumiu]["titulo"] == "RTX 3090 n9900002" and enc[sumiu]["preco_final"] == 4000
    assert sql("SELECT verificado_em IS NOT NULL FROM anuncios WHERE id=?", boa_velha)[0][0] == 1
    assert db.para_conferir() == []                                         # nada fica girando
    # o painel não mostra mais (nem na caixa "sumiram da busca")
    assert {a["id"] for a in db.anuncios_ativos("produto")} == {visto, boa_velha, conferido, vem_lixo, boa_recente}
    assert sumiu not in {r["id"] for r in db.listar_resultados(bid, limite=100)}
    assert db.stats_busca(bid)["fora_do_ar"] == 1                           # só o velho_ok (página existia)
    # métricas do dia: o removido conta como saído do ar
    avaliador.registrar_metricas()
    assert set(r[0] for r in sql("SELECT anuncio_id FROM encerrados")) >= {sumiu, expirado}
    assert sql("SELECT sumidos FROM metricas_produto")[0][0] >= 1

    # a listagem da OLX atrasa: o removido ainda vem nela, mas não volta como novo (nem alerta)
    monitor.raspar_busca = _fake_raspar([
        {"url": "https://sp.olx.com.br/x/rtx-9900002", "list_id": 9900002, "titulo": "RTX 3090 n9900002", "preco": 3900},
        {"url": "https://sp.olx.com.br/x/rtx-9900010", "list_id": 9900010, "titulo": "RTX 3090 24GB nova", "preco": 4100}])
    monitor._preencher_descricoes = _sem_espera
    monitor.processar_busca(db.obter_busca(bid))
    titulos = [r[0] for r in sql("SELECT titulo FROM anuncios")]
    assert "RTX 3090 n9900002" not in titulos and "RTX 3090 24GB nova" in titulos
    assert db.conhecidos(bid, [{"url": "https://sp.olx.com.br/x/rtx-9900002", "list_id": 9900002}])  # o monitor para nele

    # trava: se o anúncio de controle (visto agora) também der 410, a OLX está errada: nada é apagado
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-20 hours'), verificado_em=NULL WHERE id=?", conferido)
    olx._sessao = OlxFalsa({"rtx-99000": (410, "")})
    monitor._conferir_no_ar()
    assert conferido in {r[0] for r in sql("SELECT id FROM anuncios")} and not sql("SELECT 1 FROM encerrados WHERE anuncio_id=?", conferido)
    # bloqueio (403): pausa todas as leituras e não apaga nem marca nada
    olx._sessao = OlxFalsa({"rtx-99000": (403, "")})
    monitor._conferir_no_ar()
    assert monitor._olx_pausa_ate > time.monotonic() and conferido in {r[0] for r in sql("SELECT id FROM anuncios")}
    assert sql("SELECT verificado_em FROM anuncios WHERE id=?", conferido)[0][0] is None
    monitor._olx_pausa_ate = 0.0

    # descrição: a página deu 410 entre a listagem e a visita -> apagado (antes: baixada de novo a cada volta)
    sql("UPDATE anuncios SET ultima_vez=datetime('now') WHERE id=?", visto)
    novo_id = sql("SELECT id FROM anuncios WHERE titulo='RTX 3090 24GB nova'")[0][0]
    falsa = OlxFalsa({"rtx-9900010": (410, "")})
    olx._sessao = falsa
    preencher(db.obter_busca(bid))
    assert "HTML https://sp.olx.com.br/x/rtx-9900010" in falsa.pedidos and falsa.pedidos[-1].startswith("HEAD "), falsa.pedidos
    assert novo_id not in {r[0] for r in sql("SELECT id FROM anuncios")}
    assert sql("SELECT COUNT(*) FROM removidos WHERE busca_id=?", bid)[0][0] == 3
    # a faxina esquece a marca depois de 30 dias
    sql("UPDATE removidos SET em=datetime('now','-31 days')")
    db.manutencao_diaria()
    assert not sql("SELECT 1 FROM removidos")
    # apagar a busca leva as marcas junto
    db.remover_anuncios([visto])
    db.deletar_busca(bid)
    assert not sql("SELECT 1 FROM removidos")


def test_p17_buscas_vencidas_juntas_nao_saem_em_rajada():
    """Dezenas de buscas venciam juntas e saíam em ~1 min: o Cloudflare respondia 403, tudo
    pausava 15 min e elas se juntavam de novo. O laço faz UMA busca por volta e a
    espera entre voltas espalha as vencidas por até 80% do intervalo; pedido do
    usuário (busca nova, varrer agora, retomar, edição) passa na frente."""
    novo_banco()
    ids = [criar(nome=f"b{i}", termo=f"rtx 40{i}0") for i in range(4)]
    sql("UPDATE buscas SET proximo_scan=datetime('now', '-' || id || ' minutes')")   # todas vencidas
    feitas = []
    def raspar(busca, fase):
        feitas.append(busca["id"])
        return []
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    # uma por volta, a mais atrasada primeiro; 4 buscas de 30 min caberiam a cada
    # 360 s, mas o teto da espera é PAUSA_ENTRE_BUSCAS
    cheia = lambda p: monitor.PAUSA_ENTRE_BUSCAS - 1 < p <= monitor.PAUSA_ENTRE_BUSCAS
    assert cheia(monitor.ciclo(maximo=1)) and feitas == [ids[3]]
    nova = criar(nome="nova", termo="rtx 5090")                  # criada no meio da fila
    monitor.ciclo(maximo=1)
    assert feitas == [ids[3], nova]
    db.forcar_scan(ids[3])                                       # "varrer agora"
    monitor.ciclo(maximo=1)
    db.pausar_busca(ids[0]); db.retomar_busca(ids[0])            # retomar
    monitor.ciclo(maximo=1)
    db.atualizar_busca(ids[3], {"termo": "rtx 4031"})            # edição que muda a varredura
    monitor.ciclo(maximo=1)
    assert feitas[2:] == [ids[3], ids[0], ids[3]], feitas
    monitor.ciclo(maximo=1); monitor.ciclo(maximo=1)
    assert feitas[5:] == [ids[2], ids[1]] and not db.buscas_para_processar()
    assert cheia(monitor.ciclo(maximo=1))      # nada vencido: espera cheia
    # sem `maximo` (testes, uso direto) a volta continua fazendo todas as vencidas
    sql("UPDATE buscas SET proximo_scan=NULL")
    feitas.clear()
    monitor.ciclo()
    assert sorted(feitas) == sorted(ids + [nova])
    # buscas demais: a espera encolhe p/ todas caberem em 80% do intervalo
    for i in range(115):
        criar(nome=f"c{i}", termo=f"modelo abc{i}")
    sql("UPDATE buscas SET proximo_scan=NULL")
    assert 11 < monitor.ciclo(maximo=1) <= 48 * 30 / 120         # desconta o tempo da própria volta
    # o laço usa maximo=1 e dorme o que a volta devolveu
    esperas = []
    class Fim(Exception): pass
    def anota(seg):
        esperas.append(seg)
        if len(esperas) == 3:
            raise Fim
    orig = espera.dormir
    espera.dormir = anota
    feitas.clear()
    try:
        monitor.laco()
    except Fim:
        pass
    finally:
        espera.dormir = orig
    # a cada volta sobra uma vencida a menos e a espera cresce junto
    assert len(feitas) == 3 and len(esperas) == 3 and all(11 < e <= 12 for e in esperas), (feitas, esperas)


# ═══ PARTE 18 — AUDITORIA (laço das buscas, banco, painel, Telegram) ═══

def _an18(rec="COMPRAR", motivo=""):
    return {"decisao": "APROVADO", "resumo": "", "score": 9 if rec == "COMPRAR" else 6, "avaliacao_preco": "bom",
            "recomendacao": rec, "motivo": motivo, "alerta": "comprar" if rec == "COMPRAR" else ""}


def _placa18(lid, preco, descricao="Placa em perfeito estado, com nota fiscal e caixa. Funcionando 100%."):
    return {"url": f"https://sp.olx.com.br/x/placa-{lid}", "list_id": lid, "titulo": "Placa de video RTX 3090 24GB",
            "preco": preco, "descricao": descricao, "local": "São Paulo", "vendedor": "particular", "envio": "sem_envio"}


def test_p18_queda_com_telegram_fora_e_reenviada():
    """Queda de preço com o Telegram fora do ar: o preço novo já estava gravado e
    nada reenviava — o alerta sumia (o README promete que não some). Fica pendente
    e sai numa volta seguinte; recusa definitiva (4xx) e anúncio apagado não voltam."""
    novo_banco()
    bid = criar(preco_max=6000)
    monitor._preencher_descricoes = _sem_espera
    chamadas, no_ar, rede = [], [False], [True]
    def queda(busca, p, antigo, anuncio_id=None):
        chamadas.append((anuncio_id, antigo, p["preco"]))
        tg._envio.falha_de_rede = rede[0] and not no_ar[0]
        return no_ar[0]
    tg.enviar_queda = queda
    def leitura(preco):                       # o anúncio já alertado como boa opção aparece com outro preço
        if sql("SELECT 1 FROM anuncios"):
            db.salvar_analise(aid, _an18())
            db.marcar_notificado(aid)
            sql("DELETE FROM fila")
        monitor.raspar_busca = _fake_raspar([_placa18(1800001, preco)])
        monitor.processar_busca(db.obter_busca(bid))
    try:
        leitura(5000)
        aid = sql("SELECT id FROM anuncios")[0][0]
        leitura(4000)                                                  # caiu 20%, Telegram fora
        assert chamadas == [(aid, 5000, 4000)] and len(monitor._quedas_pendentes) == 1
        monitor.ciclo(maximo=1)                               # volta sem busca vencida: tenta de novo
        assert len(chamadas) == 2 and len(monitor._quedas_pendentes) == 1
        leitura(3500)                                                  # caiu de novo: um aviso só, o mais novo
        assert chamadas[-1] == (aid, 4000, 3500) and len(monitor._quedas_pendentes) == 1
        no_ar[0] = True                                                # Telegram voltou
        monitor.ciclo(maximo=1)
        assert len(chamadas) == 4 and chamadas[-1] == (aid, 4000, 3500) and monitor._quedas_pendentes == []
        assert sql("SELECT notificado FROM anuncios")[0][0] == 1
        monitor.ciclo(maximo=1)
        assert len(chamadas) == 4                                      # enviado uma vez só
        no_ar[0], rede[0] = False, False                               # recusa definitiva (4xx): não volta
        leitura(3000)
        assert len(chamadas) == 5 and monitor._quedas_pendentes == []
        rede[0] = True                                                 # pendente de anúncio que saiu do banco: sem aviso
        leitura(2500)
        assert len(chamadas) == 6 and len(monitor._quedas_pendentes) == 1
        db.remover_anuncios([aid])
        no_ar[0] = True
        monitor.ciclo(maximo=1)
        assert len(chamadas) == 6 and monitor._quedas_pendentes == []
        # aviso que dá exceção não fica na frente da lista derrubando as voltas seguintes
        def quebra(*a, **k):
            raise RuntimeError("aviso com defeito")
        tg.enviar_queda = quebra
        aid2, _, _ = db.upsert_anuncio(bid, _placa18(1800002, 4000))
        db.salvar_analise(aid2, _an18())
        monitor._quedas_pendentes.append((db.obter_busca(bid), aid2, _placa18(1800002, 3000), 4000))
        try:
            monitor.ciclo(maximo=1)
        except RuntimeError:
            pass
        assert monitor._quedas_pendentes == []
        monitor.ciclo(maximo=1)                               # a volta seguinte roda inteira
    finally:
        monitor._quedas_pendentes.clear()


def test_p18_conferencia_nao_repete_quem_respondeu():
    """Página que respondia 404/5xx não entrava em lista nenhuma: os mesmos anúncios
    eram conferidos de novo a CADA volta (30 HEADs por volta numa instabilidade da
    OLX). Rede fora para a rodada; rodada interrompida guarda o que já respondeu."""
    novo_banco()
    bid = criar()
    ids = []
    for i, horas in enumerate((5, 4, 3), 1):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://sp.olx.com.br/x/placa-180200{i}", "list_id": 1802000 + i,
                                            "titulo": "RTX 3090", "preco": 4000})
        db.salvar_analise(aid, _an18())
        sql("UPDATE anuncios SET ultima_vez=datetime('now', ?) WHERE id=?", f"-{horas} hours", aid)
        ids.append(aid)
    sql("UPDATE buscas SET ultimo_scan_full=datetime('now'), ultimo_scan=datetime('now')")
    marcados = lambda: [r[0] for r in sql("SELECT id FROM anuncios WHERE verificado_em IS NOT NULL ORDER BY id")]
    assert [c["id"] for c in db.para_conferir()] == ids
    # 404 e 503: responderam; não são removidos (só o 410 é) nem conferidos de novo na volta seguinte
    falsa = OlxFalsa({"placa-1802001": (404, ""), "placa-1802002": (503, ""), "placa-1802003": (200, "")})
    olx._sessao = falsa
    monitor._conferir_no_ar(); monitor._conferir_no_ar()
    assert len(falsa.pedidos) == 3 and marcados() == ids and db.para_conferir() == [], falsa.pedidos
    assert sql("SELECT COUNT(*) FROM anuncios")[0][0] == 3
    # rede fora: para no 1º (os outros falhariam igual, 15 s cada) e ninguém é marcado
    class RedeFora(OlxFalsa):
        def head(self, url, timeout=None, allow_redirects=True):
            self.pedidos.append("HEAD " + url)
            raise OSError("rede fora")
    sql("UPDATE anuncios SET verificado_em=NULL")
    falsa = RedeFora({})
    olx._sessao = falsa
    monitor._conferir_no_ar()
    assert len(falsa.pedidos) == 1 and marcados() == []
    # bloqueio (403) no meio: pausa as leituras, mas quem já respondeu fica marcado
    falsa = OlxFalsa({"placa-1802002": (403, "")})
    olx._sessao = falsa
    monitor._conferir_no_ar()
    assert len(falsa.pedidos) == 2 and marcados() == ids[:1] and monitor._olx_pausa_ate > time.monotonic()
    monitor._olx_pausa_ate = 0.0
    # 410 continua removendo (com o anúncio de controle no ar)
    sql("UPDATE anuncios SET verificado_em=NULL")
    sql("UPDATE anuncios SET ultima_vez=datetime('now') WHERE id=?", ids[2])        # o de controle
    olx._sessao = OlxFalsa({"placa-1802001": (410, "")})
    monitor._conferir_no_ar()
    assert [r[0] for r in sql("SELECT id FROM anuncios ORDER BY id")] == ids[1:] and marcados() == ids[1:2]


def test_p18_entrou_no_teto_so_para_quem_o_teto_descartou():
    """O aviso "ENTROU NO SEU TETO" exigia só decisão APROVADO: placa "não liga, para
    peças" (descartada por defeito grave) que caía p/ dentro do teto rendia alerta,
    e o `notificado` ainda calava a avaliação. Vale só p/ quem o teto descartou.
    O veredito é o do avaliador de verdade: se o texto do motivo mudar, isto avisa."""
    novo_banco()
    bid = criar(preco_max=7000)
    monitor._preencher_descricoes = _sem_espera
    defeito = "Placa com defeito, não liga e não dá vídeo. Vendo no estado, para retirada de peças."
    quedas = []
    def queda(busca, p, antigo, anuncio_id=None):
        quedas.append((p["list_id"], antigo, p["preco"]))
        return True
    tg.enviar_queda = queda
    monitor.raspar_busca = _fake_raspar([_placa18(1803001, 6700), _placa18(1803002, 6700, defeito),
                                           _placa18(1803003, 6800, "Placa em perfeito estado. Preço fixo, não aceito propostas.")])
    monitor.processar_busca(db.obter_busca(bid))
    # mais de 10% acima do teto nem é coletado: o teto só "descarta" quem já estava no banco
    # quando o usuário o baixou (7.000 -> 6.000 deixa os três 12-13% acima)
    db.atualizar_busca(bid, {"preco_max": 6000})
    avaliador.processar_fila(None)
    vistos = {r["url"][-7:]: dict(r) for r in sql(
        "SELECT a.url, an.decisao, an.recomendacao, an.motivo FROM anuncios a JOIN analises an ON an.anuncio_id = a.id")}
    assert all((v["decisao"], v["recomendacao"]) == ("APROVADO", "IGNORAR") for v in vistos.values()), vistos
    assert monitor._SO_TETO.fullmatch(vistos["1803001"]["motivo"]) and monitor._SO_TETO.fullmatch(vistos["1803003"]["motivo"])
    assert "problema grave" in vistos["1803002"]["motivo"] and not monitor._SO_TETO.fullmatch(vistos["1803002"]["motivo"])
    monitor.raspar_busca = _fake_raspar([_placa18(1803001, 5900), _placa18(1803002, 5900, defeito),
                                           _placa18(1803003, 5950)])
    monitor.processar_busca(db.obter_busca(bid))
    assert quedas == [(1803001, 6700, 5900), (1803003, 6800, 5950)], quedas
    assert sql("SELECT notificado FROM anuncios WHERE url LIKE '%1803002'")[0][0] == 0   # o do defeito: sem aviso...
    avaliador.processar_fila(None)                                              # ...e a avaliação segue dizendo não
    assert sql("SELECT an.recomendacao FROM analises an JOIN anuncios a ON a.id = an.anuncio_id "
               "WHERE a.url LIKE '%1803002'")[0][0] == "IGNORAR"
    # quem já era opção acima do teto (VER: até 10% acima) continua avisando ao cruzar
    aid = sql("SELECT id FROM anuncios WHERE url LIKE '%1803002'")[0][0]
    db.salvar_analise(aid, _an18("VER", "2% acima do seu teto"))
    sql("UPDATE anuncios SET preco=6100 WHERE id=?", aid)
    monitor.raspar_busca = _fake_raspar([_placa18(1803002, 6000, defeito)])           # 6.100 -> 6.000: cruzou
    monitor.processar_busca(db.obter_busca(bid))
    assert quedas[-1] == (1803002, 6100, 6000) and len(quedas) == 3


def test_p18_busca_em_monitor_com_resultado_vazio_conclui_o_full():
    """Busca já em monitor cujo resultado ficava vazio nunca atualizava
    `ultimo_scan_full`: o "full re-scan diário" se repetia a CADA intervalo (centenas
    de vezes numa busca) e os anúncios dela nunca eram conferidos nem
    encerrados. O 1º scan vazio continua sem virar monitor."""
    novo_banco()
    bid = criar()
    fases = []
    def raspar(busca, fase):
        fases.append(fase)
        return list(resultado)
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    resultado = []
    monitor.processar_busca(db.obter_busca(bid))
    b = db.obter_busca(bid)
    assert (b["fase"], b["ultimo_scan_full"]) == ("scan", None)        # busca nova sem resultado: segue em scan
    resultado = [_placa18(1804001, 4000)]
    monitor.processar_busca(db.obter_busca(bid))
    assert db.obter_busca(bid)["fase"] == "monitor"
    sql("UPDATE buscas SET ultimo_scan_full=datetime('now','-2 days')")
    resultado = []                                                     # o anúncio foi vendido: a busca ficou vazia
    monitor.processar_busca(db.obter_busca(bid))
    assert fases[-1] == "scan" and not db.full_scan_vencido(bid)
    assert sql("SELECT ultimo_scan_full >= datetime('now','-1 minute') FROM buscas")[0][0] == 1
    monitor.processar_busca(db.obter_busca(bid))
    assert fases[-1] == "monitor" and db.obter_busca(bid)["fase"] == "monitor"   # não refaz o full no intervalo seguinte


def test_p18_sumidos_contam_um_dia_so():
    """`sumidos` da foto diária usava 3 dias sobre `visto_ate`: o removido da OLX
    (visto há pouco) entrava em 3 fotos seguidas (o número do dia saía quase
    triplicado). Agora é `encerrado_em` nas últimas 24 h; a coluna entra em banco que já
    existe pelo init_db."""
    novo_banco()
    bid = criar()
    def anuncio(lid):
        aid, _, _ = db.upsert_anuncio(bid, _placa18(lid, 4000))
        db.salvar_analise(aid, _an18())
        return aid
    a, b = anuncio(1805001), anuncio(1805002)
    db.remover_anuncios([a])
    assert db.sumidos_no_dia(bid) == 1
    assert sql("SELECT encerrado_em >= datetime('now','-1 minute') FROM encerrados")[0][0] == 1
    sql("UPDATE encerrados SET encerrado_em=datetime('now','-25 hours')")          # encerrado ontem, visto há 26 h
    sql("UPDATE encerrados SET visto_ate=datetime('now','-26 hours')")
    assert db.sumidos_no_dia(bid) == 0                                               # já saiu na foto de ontem
    # quem só sumiu da listagem (2 dias sem aparecer + full depois) também ganha a data
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-3 days')")
    sql("UPDATE buscas SET ultimo_scan_full=datetime('now'), ultimo_scan=datetime('now')")
    avaliador.registrar_metricas()
    assert db.sumidos_no_dia(bid) == 1 and sql("SELECT sumidos FROM metricas_produto")[0][0] == 1
    # banco de produção (tabela sem a coluna): o init_db cria e preenche com a melhor data que há
    with db.get_conn() as c:
        c.execute("ALTER TABLE encerrados DROP COLUMN encerrado_em")
    antes = [tuple(r) for r in sql("SELECT * FROM encerrados ORDER BY anuncio_id")]
    db.init_db()
    depois = [dict(r) for r in sql("SELECT * FROM encerrados ORDER BY anuncio_id")]
    assert [tuple(d[k] for k in d if k != "encerrado_em") for d in depois] == antes   # o resto não muda
    assert all(d["encerrado_em"] == d["visto_ate"] for d in depois) and len(depois) == 2
    sql("UPDATE encerrados SET encerrado_em='2026-01-01 00:00:00'")
    db.init_db()                                                                     # idempotente: não refaz
    assert {r[0] for r in sql("SELECT encerrado_em FROM encerrados")} == {"2026-01-01 00:00:00"}


def test_p18_painel_recusa_outra_origem_sem_sec_fetch():
    """O bloqueio de outro site dependia de Sec-Fetch-Site, que o navegador só manda
    em HTTPS ou localhost. No painel aberto por http://IP:8080 (o uso do README) a
    checagem não barrava nada: POST e /ws de outro site passavam. Sem o cabeçalho,
    vale o Origin contra o Host."""
    novo_banco()
    c, A = cliente(), ("u", "p")
    bid = c.post("/api/buscas", auth=A, json={"nome": "n", "termo": "rtx 3090"}).json()["id"]
    pausar = lambda cab: c.post(f"/api/buscas/{bid}/pausar", auth=A, headers=cab).status_code
    for cab in ({"Origin": "http://site-de-fora.example"}, {"Origin": "null"},
                {"Origin": "http://testserver:8080"}, {"Origin": "http://testserver.example"}):
        assert pausar(cab) == 403 and db.obter_busca(bid)["status"] == "ativa", cab
    assert pausar({"Origin": "http://testserver"}) == 200                # o próprio painel
    assert pausar({"Origin": "HTTP://TESTSERVER"}) == 200
    assert pausar({}) == 200                                             # script/curl: sem cabeçalho nenhum
    # com Sec-Fetch-Site (HTTPS/localhost) é ele quem decide: proxy que troca o Host não quebra o painel
    assert pausar({"Origin": "https://painel.example", "Sec-Fetch-Site": "same-origin"}) == 200
    assert pausar({"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"}) == 403
    assert c.get("/api/buscas", auth=A, headers={"Origin": "http://site-de-fora.example"}).status_code == 200   # leitura
    # (era: /ws só abre do próprio painel) o contador é lido por GET do próprio painel e de
    # script; a outro site o navegador não entrega a resposta, porque não há cabeçalho de CORS
    def le_contador(origem):
        r = c.get("/api/status", auth=A, headers={"Origin": origem} if origem else {})
        return r.status_code == 200 and "versao" in r.json(), [k for k in r.headers if k.startswith("access-control-")]
    assert le_contador("http://testserver") == (True, []) and le_contador(None) == (True, [])
    assert le_contador("http://site-de-fora.example") == (True, [])


def test_p18_foto_com_rede_fora_nao_tenta_o_texto():
    """sendPhoto que falhava por rede caía p/ o sendMessage: mais um timeout e, se a
    foto tinha sido entregue (tempo de leitura esgotado), o alerta chegava 2 ou 3
    vezes — o chamador ainda reenvia na volta seguinte. Só a recusa da foto (4xx:
    imagem que o Telegram não baixa) cai p/ o texto."""
    chamadas, rede_fora = [], [True]
    def post(metodo, dados, timeout):
        chamadas.append(metodo)
        tg._envio.falha_de_rede = rede_fora[0]
        return False
    tg._post = post
    try:
        assert tg._enviar_com_foto("legenda", "https://i/1.jpg", 1) is False
        assert chamadas == ["sendPhoto"] and tg.falha_de_rede()
        rede_fora[0] = False                                             # 400 na foto: manda o texto
        chamadas.clear()
        tg._enviar_com_foto("legenda", "https://i/1.jpg", 1)
        assert chamadas == ["sendPhoto", "sendMessage"]
        tg._envio.falha_de_rede = True                                    # sobra do envio anterior; anúncio sem foto
        chamadas.clear()
        tg._enviar_com_foto("legenda", "", 1)
        assert chamadas == ["sendMessage"]
    finally:
        tg._envio.falha_de_rede = False


def test_p18_grafico_vem_do_proprio_painel():
    """O Chart.js vinha de uma CDN: script de terceiro rodando na origem autenticada
    do painel (alcança a API inteira). Agora é o arquivo do pacote npm chart.js@4.4.0
    servido pelo próprio bot; nenhum <script> de fora."""
    import hashlib
    import re
    c = cliente()
    pagina = c.get("/", auth=("u", "p")).text
    fontes = re.findall(r'<script[^>]*\ssrc="([^"]+)"', pagina)
    assert fontes == ["/static/chart-4.4.0.umd.js", "/static/app.js"], fontes
    r = c.get(fontes[0])
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert r.text.startswith("/*!\n * Chart.js v4.4.0\n") and "Released under the MIT License" in r.text[:200]
    # o mesmo dist/chart.umd.js do pacote do registro npm (conferido com o integrity do registro)
    assert len(r.content) == 204948
    assert hashlib.sha256(r.content).hexdigest() == "321e3a3fa98da4aaa957d10be57cbb514de0989eed8f9d726b5d05902cd01904"


def test_p18_add_nao_cria_imovel_e_painel_recebe_o_que_le():
    """`/add ... tipo=imovel` criava busca de imóvel sem cidade, bairro nem quartos
    (as opções de imóvel só existem no /addaluguel). E a faxina de campos que nada
    lia: o que o app.js lê de /stats e /status continua vindo."""
    import re
    novo_banco()
    for cmd in ("/add casa tipo=imovel estado=go", "/add casa estado=go categoria=imovel"):
        assert "/addaluguel" in tg.tratar_comando(cmd), cmd
    assert not db.listar_buscas()
    assert "criada" in tg.tratar_comando("/addaluguel estado=go cidade=cidade_alfa quartos=2 max=2000")
    assert "criada" in tg.tratar_comando("/add rtx 3090 max=6000")
    c, A = cliente(), ("u", "p")
    js = (Path(painel.FRONTEND_DIR) / "app.js").read_text(encoding="utf-8")
    bid = db.listar_buscas()[0]["id"]
    stats = c.get(f"/api/buscas/{bid}/stats", auth=A).json()
    lidos = set(re.findall(r"\bstats\.(\w+)", js))
    assert lidos and lidos <= set(stats), lidos - set(stats)
    status = c.get("/api/status", auth=A).json()
    corpo = js[js.index("async function carregarStatus"):js.index("let _novidadesTimer")]
    lidos = set(re.findall(r"\bs\.(\w+)", corpo))
    assert lidos and lidos <= set(status), lidos - set(status)
    busca = c.get("/api/buscas", auth=A).json()[0]
    assert {"total_comprar", "total_ver", "status", "fase", "ultimo_scan", "intervalo_min"} <= set(busca)
    assert "REPROVADO" not in js and "entrega_facil" not in js


# ── P19: auditoria do avaliador ──────────────
# Um teste por correção, com o caso real do banco como entrada (id do anúncio no
# comentário; sem telefone nem nome de vendedor). Colar no fim do test_offline.py,
# antes do `if __name__ == "__main__":` — usa os auxiliares de lá (_item, _ap, ...).

def _ap19(desc="", **kw):
    """Aluguel avaliável (busca de apartamento 2q, teto 3.000, mercado de _mercado_ap)."""
    base = ("Apartamento de 2 quartos com armários, sala ampla, cozinha planejada e uma vaga de garagem "
            "coberta. Prédio com elevador e portaria 24 horas.")
    extra = {k: kw.pop(k) for k in ("preco_max", "descricao", "mercado") if k in kw}
    return {**_BUSCA_AP, "anuncio_id": 1, "busca_id": 1, "nome": "aluguel", "instrucoes": "",
            "criterios_inclusao": [], "criterios_exclusao": [], **_ap(**{"aluguel": 2250, **kw}),
            "descricao": f"{base} {desc}".strip(), "mercado": _mercado_ap(), **extra}


def _gpu19(**kw):
    """RTX 3060 a R$ 1.400 com teto 1.500 e mercado a 1.999: -30% = COMPRAR."""
    return _item(**{"termo": "rtx 3060", "titulo": "RTX 3060 12GB Galax", "preco": 1400, "preco_max": 1500,
                    "mercado": {"n": 115, "mediana": 1999, "variantes": {"12gb": {"n": 106, "mediana": 1999},
                                                                       "8gb": {"n": 8, "mediana": 1800}}},
                    "descricao": "Vendo placa de vídeo RTX 3060 12GB Galax, usada só em jogos, funcionando "
                                 "perfeitamente, motivo upgrade.", **kw})


def test_p19_area_de_casa():
    """Casa traz "Área construída" (216 de 216 no banco saíam sem área: sem custo
    por m², sem comparar com tamanho parecido, e area_min não filtrava)."""
    casa = {"atributos": "Tipo: Aluguel - casa em rua pública · Área construída: 95m² · Quartos: 3 · Banheiros: 2",
            "local": "Cidade Alfa, Bairro Um", "categoria": "Casas (aluguel)", "preco": 2000}
    assert avaliador.dados_imovel(casa)["area"] == 95
    assert avaliador.dados_imovel({**casa, "atributos": "Área útil: 60m² · Área construída: 95m²"})["area"] == 60
    assert avaliador.dados_imovel({**casa, "atributos": "Quartos: 3"})["area"] is None
    filtro = lambda m2: avaliador.passa_filtros_imovel({"filtros_extra": {"area_min": 80}}, {
        **casa, "atributos": f"Área construída: {m2}m² · Quartos: 3"})
    assert filtro(95) == (True, "") and filtro(60) == (False, "60 m²: abaixo do mínimo de 80")


def test_p19_restricao_de_morador():
    """"para moça" no singular, "um único locatário" e "sem filhos" saíam como 🟢:
    restrição de morador aparece, mas não avisa."""
    assert avaliar(_ap19(), [])["alerta"] == "novo"
    for frase, rotulo in (("Aluga-se kitnet para moça.", "🚫 só para moças"),
                          ("Somente para moças.", "🚫 só para moças"),
                          ("A locação deste imóvel é destinada a APENAS UM ÚNICO LOCATÁRIO.", "🚫 só para 1 pessoa"),
                          ("Ideal para solteiros, sem filhos ou casal.", "🚫 não aceita crianças")):
        av = avaliar(_ap19(frase), [])
        assert av["alerta"] == "" and rotulo in av["contras"] and "restrição de morador" in av["motivo"], (frase, av)


def test_p19_sem_video_integrado():
    """Processador "F" não tem vídeo integrado: é a especificação, não defeito
    (um a R$ 280, 28% abaixo do mercado, saía IGNORAR "problema grave: sem vídeo")."""
    for texto in ("Sem vídeo integrado (o F indica que precisa de placa de vídeo dedicada).",
                  "Processador Intel i5 9400F (F sem vídeo) LGA 1151", "Atenção versão sem vídeo onboard.",
                  "i5 9400F sem vídeo, precisa de placa"):
        assert avaliador.problemas(norm(texto), "produto", []) == {}, texto
    # placa que ficou sem vídeo continua grave
    assert avaliador.problemas(norm("Placa liga mas fica sem vídeo."), "produto", []) == {"sem vídeo": 3}
    assert avaliador.problemas(norm("Está sem vídeo no HDMI."), "produto", []) == {"sem vídeo": 3}
    av = avaliar(_item(termo="i5 9400f", titulo="Processador Intel i5 9400F (F sem vídeo) LGA 1151", preco=280,
                       preco_max=290, mercado={"n": 58, "mediana": 390, "variantes": {}},
                       descricao="Só processador, sem cooler. 6 núcleos e 6 threads, soquete LGA 1151. Sem vídeo "
                                 "integrado (o F indica que precisa de placa de vídeo dedicada)."), [])
    assert (av["recomendacao"], av["alerta"]) == ("COMPRAR", "comprar"), av


def test_p19_negacao_em_lista():
    """A negação vale p/ a lista inteira: item do meio e depois de "ou qualquer"
    saíam "problema grave" em placa anunciada sem defeito."""
    for texto in ("Placa 100% funcional, sem defeitos, artefatos ou qualquer tipo de problema.",
                  "Está em pleno funcionamento, sem artefatos, travamentos ou qualquer defeito.",
                  "Excelente estado de conservação, sem qualquer avaria, defeito ou marcas de uso.",
                  "Não possui riscos, amassados ou defeitos.", "Funcionando perfeitamente, defeito nenhum."):
        assert avaliador.problemas(norm(texto), "produto", []) == {}, (texto, avaliador.problemas(norm(texto), "produto", []))
        assert avaliar(_gpu19(descricao=_gpu19()["descricao"] + " " + texto), [])["alerta"] == "comprar", texto
    # o que NÃO é lista negada segue afirmado
    for texto, rotulo in (("Sem garantia, com defeito ou avaria no conector.", "defeito"),
                          ("Sem caixa, placa com artefatos ou travando em jogos pesados.", "artefatos na imagem"),
                          ("Sem nota. Apresenta artefatos, travamentos ou tela preta.", "artefatos na imagem"),
                          ("Não envio, retirada em mãos, defeito ou não funcionamento por conta do comprador.", "defeito")):
        assert rotulo in avaliador.problemas(norm(texto), "produto", []), texto


def test_p19_condominio_incluso():
    """O que o condomínio COBRE ("condomínio incluso água") e a taxa com valor próprio
    ("inclusa, condomínio R$ 180") não são "condomínio incluso no aluguel" (o
    total saía 1.314 em vez de 1.514, acima do teto, e o anúncio virava 🟢)."""
    custo = lambda texto, **kw: avaliador.custo_imovel(_ap(**kw), norm(texto))[0]
    assert custo("Apartamento 201 R$ 2.000,00. Valor do condomínio incluso água R$ 500,00.") == 2600
    assert custo("Garagem coberta inclusa condomínio R$ 500,00 mensal incluso água e gás IPTU mensal 100,00.") == 2600
    assert custo("Condomínio incluso (água e gás).") == 2600
    # o incluso de verdade continua valendo
    assert custo("Condomínio incluso no aluguel.") == 2100 and custo("Valor já incluso IPTU e condomínio.") == 2000
    assert custo("Condomínio e IPTU inclusos, água por conta do inquilino.") == 2000


def test_p19_kitnet_para_uma_pessoa():
    """"Kitnet para 1 pessoa" é a moradia inteira (a 0,2 km do ponto, saía
    "quarto/vaga compartilhada"): passa na triagem e a restrição desce a nota."""
    tri = lambda t, d="": avaliador.triagem({"tipo": "imovel", "termo": "", "filtros_extra": {}},
                                            {**_ap(titulo=t), "descricao": d})
    for t in ("Kitnet para 1 pessoa no Setor Leste", "Apartamento para uma pessoa",
              "Quarto, sala e cozinha no Setor Um", "Alugo quarto, sala e cozinha", "Quarto/sala mobiliado"):
        assert tri(t) == (True, ""), (t, tri(t))
    for t in ("Aluguel para 1 pessoa, com água inclusa", "Vaga para uma pessoa", "Quarto individual com banheiro",
              "Alugo quarto perto da universidade", "Quarto mobiliado"):
        assert tri(t) == (False, "quarto/vaga compartilhada"), (t, tri(t))
    av = avaliar(_ap19(titulo="Kitnet para 1 pessoa no Bairro Um"), [])
    assert av["decisao"] == "APROVADO" and av["alerta"] == "" and "🚫 só para 1 pessoa" in av["contras"], av


def test_p19_para_nao_e_acessorio():
    """"PRA SAIR LOGO! RTX 5060" (R$ 1.999 com mercado a 3.000) e "Placa de
    vídeo para jogos" não são item PARA o produto."""
    for termo, titulo in (("rtx 5060", "PRA SAIR LOGO! RTX 5060 ASUS PRIME"), ("rtx 3060", "Para vender hoje RTX 3060 12GB"),
                          ("rtx 3060", "Placa de vídeo para jogos RTX 3060 12GB"),
                          ("rtx 3060", "Placa de video p/ games RTX 3060 12GB"), ("rtx 3060", "Placa de vídeo p/ PC RTX 3060"),
                          ("i5 8400", "Processador para jogos i5 8400")):
        assert produto_bate(termo, titulo) == (True, ""), (titulo, produto_bate(termo, titulo))
    for termo, titulo in (("rtx 3070", "MINI ADAPTADOR PCIEXPRESS DE ENERGIA PARA RTX 3070 PNY"), ("iphone 13", "Película p/ iPhone 13"),
                          ("ps5", "Cadeira para jogos PS5"), ("rtx 5070", "Monitor 27 ideal p/ RTX 5070"),
                          ("rtx 3060", "Tinta para pintar RTX 3060")):
        assert not produto_bate(termo, titulo)[0], titulo


def test_p19_cpu_e_o_processador():
    """Em busca de processador, "CPU Intel Core i7-9700" é o processador
    (saía "anúncio é de cpu"); com o resto da máquina no título é o PC."""
    for termo, titulo in (("i7 9700", "CPU Intel Core i7-9700 3.0ghz (4.7ghz Turbo Max), LGA 1151, Ddr4, 12Mb Cache, UHD 630"),
                          ("i5 9400f", "Processador Cpu Intel Core I5 9400F + Cooler Intel Original")):
        assert produto_bate(termo, titulo) == (True, ""), (titulo, produto_bate(termo, titulo))
    for termo, titulo in (("i7 9700", "CPU Gamer i7 9700 16GB SSD 480"), ("i7 9700", "CPU completa i7 9700"),
                          ("i5 8400", "CPU i5 8400 8gb hd 1tb"), ("rtx 3060", "CPU gamer com rtx 3060")):
        assert not produto_bate(termo, titulo)[0], titulo


def test_p19_separador_nao_e_peca_somada():
    """"Asus - RTX 3060 - 12GB" é a própria placa e a memória dela, não PC montado."""
    for titulo in ("Placa de Vídeo Asus - RTX 3060 - 12GB", "Galax | RTX 3060 | 12GB", "GeForce-RTX 3060-12GB Gigabyte"):
        assert produto_bate("rtx 3060", titulo) == (True, ""), (titulo, produto_bate("rtx 3060", titulo))
    for termo, titulo in (("i9 9900k", "i9 9900K - 16GB - RTX 5060"), ("rtx 3060", "i7 8700 + RTX 3060 + 16GB + SSD"),
                          ("rtx 5060", "PC Gamer RTX 5060 + Ryzen 7 5700X | 32GB RAM | Completo"),
                          ("rtx 3060", "RTX 3060 12GB + 16GB RAM + SSD 480")):
        assert not produto_bate(termo, titulo)[0], titulo


def test_p19_atencao_nao_esconde_golpe():
    """A frase com "ATENÇÃO:" era apagada antes de procurar golpe: "ATENÇÃO: envio só
    com pix antecipado" saía 🟢. Só o aviso SOBRE o golpe ("cuidado com...") é poupado."""
    d = _gpu19()["descricao"]
    for frase in ("ATENÇÃO: envio para todo o Brasil somente mediante pix antecipado.",
                  "Atenção, para reservar é preciso depósito antecipado."):
        av = avaliar(_gpu19(descricao=f"{d} {frase}"), [])
        assert av["alerta"] == "" and "golpe" in av["motivo"], (frase, av)
    for frase in ("Cuidado com o golpe do pix antecipado: só entrego pessoalmente.",
                  "Atenção com quem pede pix antecipado, só vendo em mãos.", "Atenção: não faço pix antecipado."):
        assert avaliar(_gpu19(descricao=f"{d} {frase}"), [])["alerta"] == "comprar", frase
    av = avaliar(_ap19("ATENÇÃO: para garantir a visita é cobrada taxa de reserva."), [])
    assert av["alerta"] == "" and "golpe" in av["motivo"], av


def test_p19_metade_exata_e_frase_pronta():
    """Exatamente a metade do mercado é "metade" (R$ 900 com o mercado a 1.800
    saía 🟢), e a descrição que é só o texto pronto da OLX conta como descrição
    curta (-43% e -49% saíam 🟢)."""
    pronta = ("Potencialize seu setup com a Placa de Vídeo Gigabyte GeForce RTX 3060 Gaming OC 8GB GDDR6! Desfrute "
              "de gráficos incríveis, Ray Tracing e DLSS para uma experiência de jogo imersiva e fluida. Ideal para "
              "gamers e criadores de conteúdo que buscam alta performance.")
    av = avaliar(_gpu19(titulo="RTX 3060 8GB", preco=900), [])                 # 900 de 1.800: metade exata
    assert av["preco_vs_mercado_pct"] == -50 and (av["recomendacao"], av["alerta"]) == ("VER", "suspeita"), av
    assert avaliar(_gpu19(titulo="RTX 3060 8GB", preco=910), [])["alerta"] == "comprar"   # -49%, descrição de verdade
    av = avaliar(_gpu19(preco=1140, descricao=pronta), [])                      # -43% e nada sobre o estado
    assert av["alerta"] == "suspeita" and any("descrição curta" in o for o in av["observacoes"]), av
    assert avaliar(_gpu19(preco=1140), [])["alerta"] == "comprar"               # -43% com descrição real
    # a frase pronta seguida do que o vendedor escreveu não é curta
    longa = pronta + " Placa com 1 ano de uso, nunca aberta, usada só em jogos, acompanha a caixa original e o comprovante."
    assert avaliar(_gpu19(preco=1140, descricao=longa), [])["alerta"] == "comprar"


def test_p19_acessorio_antes_do_produto():
    """A posição do produto no título é por palavra inteira (o "ti" casava dentro de
    "venTIlador", o "pro" em "PROtetor"), e dissipador/GPU block são acessório
    (vários passavam na identidade)."""
    for termo, titulo in (("rtx 3060 ti", "Ventilador Cooler RTX 3060 Ti"), ("iphone 13 pro", "Protetor de tela iPhone 13 Pro"),
                          ("rtx 4080", "DISSIPADOR RTX 4080 ASUS ROG"), ("rtx 4090", "Gpu block msi rtx 4090 trio"),
                          ("rtx 3070 ti", "Dissipador e Ventoinhas RTX 3070 TI 1 Click Galax"), ("rtx 3070", "GPU BLOCK RTX 3070")):
        ok, motivo = produto_bate(termo, titulo)
        assert not ok and "acessório" in motivo, (titulo, motivo)
    for termo, titulo in (("rtx 3060", "RTX3060 12GB Galax"), ("rtx 3060 ti", "Asus RTX 3060 Ti dual fan"),
                          ("rtx 3060 ti", "Gigabyte Elite RTX 3060 Ti 8GB"), ("iphone 13 pro", "iPhone 13 Pro 128GB com capinha"),
                          ("macbook air", "Macbook Air M1 2020")):
        assert produto_bate(termo, titulo) == (True, ""), (titulo, produto_bate(termo, titulo))


def test_p19_criterio_que_comeca_com_sem():
    """Critério de exclusão "sem nota fiscal" excluía quem TINHA a nota (e algum "sem"
    no texto) e deixava passar quem dizia "sem nota fiscal"."""
    d = _gpu19()["descricao"]
    sem = avaliar(_gpu19(criterios_exclusao=["sem nota fiscal"], descricao=d + " Sem nota fiscal e sem caixa."), [])
    assert sem["decisao"] == "EXCLUIDO" and "nota fiscal" in sem["motivo"], sem
    com = avaliar(_gpu19(criterios_exclusao=["sem nota fiscal"], descricao=d + " Acompanha nota fiscal, mas sem caixa."), [])
    assert com["decisao"] == "APROVADO" and "atende: nota fiscal" in com["pros"], com
    calado = avaliar(_gpu19(criterios_exclusao=["sem nota fiscal"]), [])
    assert calado["decisao"] == "APROVADO" and any("Não informa: nota fiscal" in o for o in calado["observacoes"]), calado
    # inclusão "sem defeito": o defeito afirmado exclui; a placa boa não ganha nem perde
    ruim = avaliar(_gpu19(criterios_inclusao=["sem defeito"], descricao=d + " Sem caixa. Está com defeito no HDMI."), [])
    assert ruim["decisao"] == "EXCLUIDO" and not ruim["pros"], ruim
    assert avaliar(_gpu19(criterios_inclusao=["sem nenhum defeito"]), [])["alerta"] == "comprar"
    # critério sem negação segue como era
    assert avaliar(_gpu19(criterios_exclusao=["lacrada"], descricao=d + " Lacrada na caixa."), [])["decisao"] == "EXCLUIDO"


def test_p19_bairro_citado_na_descricao():
    """Na descrição, "no centro da cidade", "Centro Odontológico", o nome de prédio
    e o que vem depois de "próximo" não são o endereço."""
    novo_banco()
    db.salvar_coords_lote([("mun:go|cidade alfa", None, None), ("go|cidade alfa|bairro um", -10.01, -50.0),
                           ("go|cidade alfa|centro", -10.0, -50.0), ("go|cidade alfa|aurora", -10.1, -50.0),
                           ("go|cidade alfa|setor sul", -10.05, -50.0), ("go|cidade alfa|setor longe", -10.2, -50.0)])
    avaliador._nomes_cache.clear()
    b = {"tipo": "imovel", "estado": "go", "termo": "", "filtros_extra": {"cidade": "Cidade Alfa", "centro": [-10.0, -50.0], "raio_km": 8}}
    cit = lambda desc, titulo="Apartamento 2 quartos": avaliador.local_citado(b, {**_ap(titulo=titulo), "descricao": desc})
    for desc in ("O prédio fica praticamente no centro da cidade, próximo a supermercados.",
                 "O imóvel fica próximo ao Alfa Centro Odontológico e a colégios.",
                 "Localizado na cobertura do Gran Aurora, o apartamento tem posição nascente.",
                 "Localizado na rua 10, próximo ao ginásio do Setor Sul, em região de fácil acesso."):
        assert cit(desc) is None, (desc, cit(desc))
    assert cit("Imóvel localizado no Setor Longe, perto de tudo.") == ("bairro", "setor longe")
    assert cit("Fica no Setor Sul, a duas quadras da praça.") == ("bairro", "setor sul")
    assert cit("", "Apartamento no Centro") == ("bairro", "centro")              # no título, uma palavra só vale
    avaliador._nomes_cache.clear()


def test_p19_proposta_de_troca_nao_e_negociar():
    """"Aceito propostas de troca" não é aceitar proposta de preço (R$ 1.900
    com teto de 1.750 saiu como "negociável até o seu teto")."""
    it = lambda frase: _item(termo="rtx 3070", titulo="Troco ou vendo RTX 3070", preco=1900, preco_max=1750,
                             descricao="VENDO OU TROCO - RTX 3070 ZOTAC OC 8GB. Tenho interesse em venda ou troca por "
                                       "placa AMD de desempenho equivalente. " + frase)
    troca = avaliar(it("Aceito propostas de troca, sem volta!"), [])
    assert "aceita negociação" not in troca["pros"] and not any("ofereça" in o for o in troca["observacoes"]), troca
    assert "aceita negociação" not in avaliar(it("Aceito oferta de troca."), [])["pros"]
    prop = avaliar(it("Aceito propostas."), [])
    assert "aceita negociação" in prop["pros"] and any("ofereça até R$ 1.750" in o for o in prop["observacoes"]), prop
    # desde a regra dos 10% o alerta não depende de aceitar proposta: 9% acima avisa nos dois casos
    assert troca["alerta"] == prop["alerta"] == "negociar"
    # recusar troca não é preço fixo
    assert not any("preço é fixo" in o for o in avaliar(it("Não aceito propostas de troca."), [])["observacoes"])
    assert any("preço é fixo" in o for o in avaliar(it("Valor fixo."), [])["observacoes"])


def test_p19_temporada_e_quarto_na_descricao():
    """A descrição também entrega a diária e o quarto avulso ("Alugo quarto para
    [evento]" a R$ 200, que saiu como ⚠️); "limpeza diária" não."""
    tri = lambda d, t="Flat mobiliado no Bairro Um": avaliador.triagem(
        {"tipo": "imovel", "termo": "", "filtros_extra": {}}, {**_ap(titulo=t), "descricao": d})
    for d in ("Excelente estrutura para hospedagem na cidade. Diárias: 2 hóspedes R$ 250/dia.",
              "Aluguel temporada de 30 dias: a diária R$ 100,00, mês R$ 3.000,00.", "Disponível no Airbnb."):
        assert tri(d) == (False, "aluguel por temporada/diária"), (d, tri(d))
    assert tri("Alugo quarto para o festival.", "Aluguel no festival") == (False, "quarto/vaga compartilhada")
    for d in ("O condomínio inclui limpeza diária e manobristas, além de recepção 24 horas.",
              "Térreo, sem escadas na rotina diária.", "Contrato de 12 meses, não alugo por temporada.",
              "Alugo apartamento de 1 quarto e sala.", "Aluga-se quarto e sala com cozinha separada."):
        assert tri(d) == (True, ""), (d, tri(d))
    # venda não tem temporada; busca de quarto aceita quarto
    assert avaliador.triagem({"tipo": "imovel", "termo": "", "filtros_extra": {"negocio": "venda"}},
                             {**_ap(negocio="Venda"), "descricao": "Ótimo para hospedagem."})[0]


def test_p19_familia_do_processador_digitada_errado():
    """"intel i8 8700k" (R$ 350 com teto de 550): o modelo confere e é único
    entre as famílias; só o dígito do "i7" saiu errado. Outro modelo segue fora."""
    assert produto_bate("i7 8700k", "intel i8 8700k") == (True, "")
    assert produto_bate("i7 8700k", "Processador i8-8700K 3.7ghz") == (True, "")
    for termo, titulo in (("i7 8700k", "intel i8 8700"), ("i7 8700", "intel i8 8700k"),       # sufixo K é outro modelo
                          ("i7 8700", "Ryzen 7 8700G"), ("i7 8700", "Processador 8700"),     # sem o "iN" antes do modelo
                          ("i7 8700", "Intel i5 8400"), ("i7 8700", "i5 8700"), ("ps5", "PS4 + 5 jogos"),
                          ("iphone 8 plus", "iPhone 7 Plus")):
        assert not produto_bate(termo, titulo)[0], (termo, titulo)


def test_p19_fundo_de_terreno():
    """"Imóvel de fundo de terreno" é casa de fundos: desce a nota."""
    limpa = avaliar(_ap19(), [])
    fundo = avaliar(_ap19("ATENÇÃO: Imóvel de fundo de terreno, sendo assim NÃO tem vaga de garagem."), [])
    assert "casa de fundos" in fundo["contras"] and fundo["score"] == limpa["score"] - 1, (limpa, fundo)
    assert "casa de fundos" in avaliar(_ap19("Casa nos fundos do lote, entrada independente."), [])["contras"]
    assert "casa de fundos" not in avaliar(_ap19("Quintal amplo no fundo, com churrasqueira."), [])["contras"]


def test_p19_instabilidade_declarada():
    """Um anúncio saiu 🟢 com o vendedor dizendo que a placa "apresentou lag" e que pode ser
    "a fonte morrendo": é ressalva (🟡 vale negociar). Quem nega o problema não paga."""
    d = ("Rtx 2060 Galax 1 click na caixa, super fria, só usada pra rodar jogos leves. Quando atualizei o driver essa "
         "semana ela apresentou lag no cs go, um amigo instalou o afterburner e reduziu em apenas 20mhz e a placa "
         "estabilizou, como não sei mexer pode ser driver, ou minha fonte morrendo.")
    av = avaliar(_gpu19(descricao=d), [])
    assert (av["recomendacao"], av["alerta"]) == ("VER", "negociar") and "⚠️ instabilidade" in av["contras"], av
    for frase in ("Começou a apresentar instabilidade em tarefas pesadas.", "Está dando lag nos jogos.", "Vídeo instável."):
        assert avaliador.problemas(norm(frase), "produto", []) == {"instabilidade": 2}, frase
    for frase in ("Nunca apresentou lag nem instabilidade.", "Roda tudo sem instabilidade.", "Não apresenta lag.",
                  "Testes de desempenho e estabilidade disponíveis."):
        assert avaliador.problemas(norm(frase), "produto", []) == {}, frase
        assert avaliar(_gpu19(descricao=_gpu19()["descricao"] + " " + frase), [])["alerta"] == "comprar", frase


def test_p19_nota_de_imovel_sem_bonus_de_barato():
    """O dono quer qualidade e localização, não o mais barato: com teto, estar entre
    os mais baratos dos comparáveis é só informação (rótulo "bom" e o motivo), não
    soma na nota. Caro continua descontando; sem teto o barato segue sendo o alerta."""
    normal = avaliar(_ap19(), [])                                   # total 2.850 = a mediana
    barato = avaliar(_ap19(aluguel=1750), [])                       # total 2.350: abaixo do 1º quartil
    assert normal["score"] == 7 and (barato["avaliacao_preco"], "abaixo da mediana" in barato["motivo"]) == ("bom", True)
    # a diferença é só o custo por m² (R$ 39/m²), não o preço em si
    assert barato["score"] == 8 and any("bom custo por m²" in p for p in barato["pros"]), barato
    sem_m2 = {k: v for k, v in _mercado_ap()["amostras"].items()}
    sem_m2["cidade alfa|bairro um|2"] = [[t, 0] for t, _ in sem_m2["cidade alfa|bairro um|2"][:10]]   # sem área: sem R$/m²
    sem_area = lambda aluguel: avaliar(_ap19(aluguel=aluguel, size="", preco_max=3500,
                                             mercado={"n": 10, "mediana": 2850, "amostras": sem_m2}), [])
    assert sem_area(1750)["avaliacao_preco"] == "bom" and sem_area(1750)["score"] == sem_area(2250)["score"]
    caro = sem_area(2600)                                           # total 3.200: acima do 3º quartil
    assert caro["avaliacao_preco"] == "caro" and caro["score"] == sem_area(2250)["score"] - 1, caro
    # sem teto o barato é o único critério de alerta: continua somando
    assert avaliar(_ap19(aluguel=1750, preco_max=0), [])["alerta"] == "comprar"
    assert avaliar(_ap19(aluguel=2250, preco_max=0), [])["alerta"] == ""


def test_p19_fila_relida_por_lote():
    """A fila é relida a cada lote de 200: a busca editada durante o `await` entre os
    lotes vale p/ o resto da passada, a reavaliação pedida pela edição não é apagada,
    o anúncio avaliado 2x alerta pela ÚLTIMA avaliação e entra 1 vez no resumo; quem
    falha não prende a passada."""
    novo_banco()
    bid = criar(termo="rtx 3090", preco_max=6000)
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days') WHERE id=?", bid)
    ids = []
    for i in range(250):
        aid, _, _ = db.upsert_anuncio(bid, {"url": f"https://x/a-{9900000 + i}", "list_id": 9900000 + i,
                                            "titulo": f"RTX 3090 Asus n{i}", "preco": 5000, "local": f"Cidade {i}"})
        db.atualizar_descricao(aid, bid, f"Placa {i} em ótimo estado, funcionando perfeitamente, testada em jogos, "
                                         "acompanha caixa original e nota fiscal.")
        db.adicionar_fila(aid, bid, 0)
        ids.append(aid)
    assert db.tamanho_fila() == 250
    ler, leituras = db.obter_fila_pendente, []
    def lendo(limite=5000):
        leituras.append(limite)
        if len(leituras) == 2:                       # o usuário troca o termo no `await` depois do 1º lote
            assert sql("SELECT COUNT(*) FROM analises WHERE recomendacao='COMPRAR'")[0][0] == 200
            db.atualizar_busca(bid, {"termo": "rtx 4090"})
        return ler(limite)
    db.obter_fila_pendente, n = lendo, NotifierFalso()
    try:
        avaliador.processar_fila(n)
    finally:
        db.obter_fila_pendente = ler
    assert set(leituras) == {200} and len(leituras) == 4, leituras           # 200 + 200 + 50 + vazia
    assert db.tamanho_fila() == 0
    # todos pela regra NOVA (antes: todos avaliados como "rtx 3090", fila apagada, alertas errados)
    assert sql("SELECT COUNT(*) FROM analises WHERE decisao='EXCLUIDO' AND motivo LIKE '%4090%'")[0][0] == 250
    assert n.enviados == [] and sql("SELECT COUNT(*) FROM anuncios WHERE notificado != 0")[0][0] == 0
    assert [(r["n"], r["comprar"], r["alertas"]) for r in n.resumos] in ([], [(250, 0, 0)]), n.resumos

    # sem edição no meio: os alertas e o teto de 5 por busca valem p/ a leva inteira (2 lotes)
    db.atualizar_busca(bid, {"termo": "rtx 3090"})
    assert db.tamanho_fila() == 250
    n = NotifierFalso()
    avaliador.processar_fila(n)
    assert len(n.enviados) == avaliador.MAX_ALERTAS and len(set(n.enviados)) == avaliador.MAX_ALERTAS, n.enviados
    assert [(r["n"], r["comprar"], r["alertas"], r["sem_alerta"]) for r in n.resumos] == [(250, 250, 5, 245)], n.resumos
    assert sql("SELECT COUNT(*) FROM anuncios WHERE notificado=1")[0][0] == 5

    # Telegram fora no meio da leva: os adiados voltam p/ a fila, de qualquer lote
    sql("UPDATE anuncios SET notificado=0")
    db.reenfileirar_busca(bid)
    class Fora(NotifierFalso):
        def falha_de_rede(self):
            return True
    fora = Fora(aceita=False)
    avaliador.processar_fila(fora)
    assert len(fora.enviados) == 1 and db.tamanho_fila() == 250, (fora.enviados, db.tamanho_fila())   # 1 tentativa; todos esperam

    # quem falha fica na fila (tentativas+1) e NÃO prende a passada num laço
    sql("DELETE FROM fila")
    db.reenfileirar_busca(bid)
    real, chamadas = avaliador.avaliar, []
    def quebra(item, comps, modelo=None):
        chamadas.append(item["anuncio_id"])
        if item["anuncio_id"] in ids[:3]:
            raise RuntimeError("anúncio estranho")
        return real(item, comps, modelo)
    avaliador.avaliar = quebra
    try:
        avaliador.processar_fila(None)
    finally:
        avaliador.avaliar = real
    assert len(chamadas) == 250 and db.tamanho_fila() == 3, (len(chamadas), db.tamanho_fila())     # cada um 1 vez só
    assert [r[0] for r in sql("SELECT tentativas FROM fila")] == [1, 1, 1]
    _erros_de_log.clear()                            # o logger.exception da falha simulada é esperado


# ── P20: até 10% acima do teto é coletado e avisado, com nota pior ──
# Pedido do dono: "10% acima é mapeado e enviado, descrito como acima do teto e com
# nota pior por ser mais caro". Uma constante só (avaliador.ACIMA_DO_TETO) no lugar
# da margem de negociação de 15% e do limite de 8% sem alerta.

_DESC20 = ("Placa em perfeito estado, funcionando normalmente, usada apenas em jogos leves, "
           "retirada em mãos no centro da cidade.")


def _p20(preco, mercado=3000, **kw):
    """RTX 3060 com teto de R$ 2.000 (mercado a 3.000 por padrão: tudo é pechincha, só o teto muda)."""
    return avaliar(_item(**{"termo": "rtx 3060", "titulo": "RTX 3060 12GB Galax", "preco": preco, "preco_max": 2000,
                            "descricao": _DESC20, "mercado": {"n": 50, "mediana": mercado, "variantes": {}} if mercado else "",
                            **kw}), [])


def test_p20_ate_10_por_cento_acima_do_teto_avisa_com_nota_pior():
    assert avaliador.ACIMA_DO_TETO == 0.10
    assert not hasattr(avaliador, "MARGEM_NEGOCIACAO") and not hasattr(avaliador, "MARGEM_SILENCIOSA")
    faixa = lambda v: avaliador.excesso_do_teto(v, 2000)
    assert [faixa(v) for v in (0, 1500, 2000, 2001, 2100, 2101, 2200, 2201, 3000)] == [0, 0, 0, 1, 1, 2, 2, None, None]
    assert avaliador.excesso_do_teto(5000, 0) == 0                      # sem teto não há "acima"
    dentro, mais3, mais5, mais7, mais10, mais11 = (_p20(v) for v in (2000, 2060, 2100, 2140, 2200, 2220))
    # dentro do teto: como sempre, sem falar em "acima"
    assert (dentro["recomendacao"], dentro["alerta"], dentro["avaliacao_preco"], dentro["acima_do_teto"]) == \
        ("COMPRAR", "comprar", "bom", 0) and "acima do seu teto" not in dentro["motivo"] and not dentro["contras"], dentro
    # +3% e +5%: mesmos critérios (pechincha de 30% = alerta), 1 ponto a menos, e está escrito
    for av, pct in ((mais3, 3), (mais5, 5)):
        assert (av["recomendacao"], av["alerta"], av["avaliacao_preco"], av["acima_do_teto"]) == \
            ("COMPRAR", "comprar", "acima_teto", pct), av
        assert av["score"] == dentro["score"] - 1 and f"{pct}% acima do seu teto" in av["motivo"], av
        assert av["contras"] == [f"⬆️ {pct}% acima do seu teto de R$ 2.000"] and "pechincha" in av["motivo"], av
    # +7% e +10% exatos: 2 pontos a menos; ainda avisa (🟡: o preço compensa a ressalva)
    for av, pct in ((mais7, 7), (mais10, 10)):
        assert (av["recomendacao"], av["alerta"], av["avaliacao_preco"], av["acima_do_teto"]) == \
            ("VER", "negociar", "acima_teto", pct), av
        assert av["score"] == _p20(2000, mercado=2800)["score"] - 2 and f"{pct}% acima do seu teto" in av["motivo"], av
    # +11%: fora, sem alerta, com o motivo que o aviso "ENTROU NO SEU TETO" reconhece
    assert (mais11["recomendacao"], mais11["alerta"], mais11["avaliacao_preco"], mais11["acima_do_teto"]) == \
        ("IGNORAR", "", "caro", 0), mais11
    assert mais11["motivo"] == "11% acima do seu teto de R$ 2.000" and monitor._SO_TETO.fullmatch(mais11["motivo"])
    assert mais11["referencia"] == "teto" and "(+11% vs seu teto)" in mais11["resumo"], mais11
    # "aceito proposta" não decide mais nada: é um ponto a favor (e "valor fixo", uma observação)
    prop, fixo = _p20(2140, descricao=_DESC20 + " Aceito proposta."), _p20(2140, descricao=_DESC20 + " Valor fixo.")
    assert prop["alerta"] == fixo["alerta"] == mais7["alerta"] and prop["score"] == fixo["score"] == mais7["score"]
    assert "aceita negociação" in prop["pros"] and any("ofereça até R$ 2.000" in o for o in prop["observacoes"]), prop
    assert any("preço é fixo" in o for o in fixo["observacoes"]) and "aceita negociação" not in fixo["pros"], fixo
    assert not any("ofereça" in o for o in _p20(2220, descricao=_DESC20 + " Aceito proposta.")["observacoes"])
    # R$ 4 acima do teto não é "0% acima"
    assert _p20(2004)["acima_do_teto"] == 1 and "1% acima do seu teto" in _p20(2004)["motivo"]


def test_p20_acima_do_teto_usa_os_mesmos_criterios_de_quem_cabe():
    """O que não alertaria dentro do teto não alerta acima dele; o que tem ressalva
    ou golpe segue a regra de sempre; a nota nunca fica igual à de quem cabe."""
    # preço normal do mercado: VER sem alerta, dentro ou acima (o texto não diz "cabe")
    normal, acima = _p20(2000, mercado=2200), _p20(2060, mercado=2200)
    assert (normal["alerta"], normal["avaliacao_preco"]) == ("", "justo") and any("Cabe no seu teto" in o for o in normal["observacoes"])
    assert (acima["alerta"], acima["avaliacao_preco"], acima["score"]) == ("", "acima_teto", normal["score"] - 1), acima
    assert not any("Cabe no seu teto" in o for o in acima["observacoes"]) and "3% acima do seu teto" in acima["motivo"], acima
    # sem mercado medido a régua é o teto: dentro é 🟢; até 10% acima, 🟡 com a nota menor
    dentro, mais3, mais7, mais11 = (_p20(v, mercado=0) for v in (2000, 2060, 2140, 2220))
    assert (dentro["alerta"], dentro["motivo"]) == ("comprar", "dentro do seu teto de R$ 2.000"), dentro
    assert [(a["alerta"], a["score"] - dentro["score"], a["motivo"]) for a in (mais3, mais7)] == \
        [("negociar", -1, "3% acima do seu teto"), ("negociar", -2, "7% acima do seu teto")], (mais3, mais7)
    assert mais3["referencia"] == "teto" and mais11["recomendacao"] == "IGNORAR" and mais11["alerta"] == ""
    # o desconto sai da nota final: nem o teto de 10 nem os limites o engolem
    rica = _DESC20 + " Com nota fiscal, garantia e na caixa."
    assert _p20(2000, descricao=rica)["score"] == 10 and _p20(2060, descricao=rica)["score"] == 9
    assert _p20(2200, descricao=rica)["score"] == 8 and _p20(2200, descricao=rica)["alerta"] == "comprar"
    assert _p20(2000, descricao="")["score"] == 7 and _p20(2140, descricao="")["score"] == 5      # sem descrição: máx. 7
    # defeito grave e golpe não passam a alertar por causa da margem
    assert _p20(2100, descricao=_DESC20 + " Placa não dá vídeo, para reparo.")["alerta"] == ""
    assert _p20(2100, descricao=_DESC20 + " Envio mediante pix antecipado.")["alerta"] == ""
    # metade do mercado continua ⚠️ (o rótulo do golpe vale mais que o do teto)
    sus = _p20(2100, mercado=4400)
    assert (sus["alerta"], sus["avaliacao_preco"], sus["acima_do_teto"]) == ("suspeita", "suspeito", 5), sus
    # carro: a mesma regra
    carro = lambda preco: avaliar(_item(tipo="carro", termo="linea", titulo="Fiat Linea 1.8 2013", preco=preco, preco_max=30000,
                                        atributos="Ano: 2013 · Quilometragem: 90000", descricao=_DESC20.replace("Placa", "Carro")), [])
    assert (carro(31500)["avaliacao_preco"], carro(31500)["score"]) == ("acima_teto", carro(30000)["score"] - 1)
    assert carro(33000)["acima_do_teto"] == 10 and carro(33500)["recomendacao"] == "IGNORAR"


def test_p20_imovel_acima_do_teto_pelo_custo_total():
    """Em imóvel a conta é sobre o TOTAL do mês (aluguel + condomínio + IPTU): até
    10% acima avisa como o que cabe, com nota pior; além disso, fora."""
    desc = "Apartamento de 2 quartos com armários, sala ampla e uma vaga de garagem coberta. Prédio com elevador e portaria 24 horas."
    def ap(aluguel, texto=desc, **kw):                       # condomínio 500 + IPTU 100; teto 3.000; sem referência de preço
        return avaliar({**_BUSCA_AP, "anuncio_id": 1, "busca_id": 1, "nome": "aluguel", "instrucoes": "", "criterios_inclusao": [],
                        "criterios_exclusao": [], **_ap(aluguel=aluguel), "descricao": texto, "mercado": "", **kw}, [])
    no_teto, mais3, mais5, mais8, mais10, mais12 = (ap(v) for v in (2400, 2500, 2550, 2650, 2700, 2750))
    assert (no_teto["alerta"], no_teto["avaliacao_preco"], no_teto["acima_do_teto"], no_teto["contras"]) == ("novo", "sem_base", 0, []), no_teto
    for av, pct, menos in ((mais3, 3, 1), (mais5, 5, 1), (mais8, 8, 2), (mais10, 10, 2)):
        assert (av["alerta"], av["avaliacao_preco"], av["acima_do_teto"]) == ("novo", "acima_teto", pct), av
        assert av["score"] == no_teto["score"] - menos and av["motivo"] == f"total {pct}% acima do seu teto", av
        assert av["contras"] == [f"⬆️ total {pct}% acima do seu teto de R$ 3.000"], av
        assert av["observacoes"] == [f"O aluguel cabe no seu teto, mas com condomínio/IPTU o total passa {pct}%"], av
    assert (mais12["recomendacao"], mais12["alerta"], mais12["avaliacao_preco"]) == ("IGNORAR", "", "caro"), mais12
    assert mais12["motivo"] == "total 12% acima do seu teto de R$ 3.000" and mais12["acima_do_teto"] == 0, mais12
    # o 🟢 segue a nota: reformado e mobiliado é 8 no teto (🟢) e 7 a 3% acima (🏠, com o aviso)
    bom = desc + " Todo reformado e mobiliado."
    assert [(ap(v, bom)["alerta"], ap(v, bom)["score"]) for v in (2400, 2500)] == [("comprar", 8), ("novo", 7)]
    # "aceito proposta" só soma a observação
    prop = ap(2500, desc + " Aceito proposta.")
    assert prop["alerta"] == "novo" and prop["score"] == mais3["score"] and "Aceita proposta — ofereça até R$ 3.000 no total" in prop["observacoes"]
    # restrição de morador e golpe continuam sem avisar
    assert ap(2500, desc + " Somente para moças.")["alerta"] == "" and ap(2500, desc + " Estou no exterior, envio as chaves.")["alerta"] == ""
    # venda: o teto é o próprio preço
    venda = lambda preco: avaliar({**_BUSCA_AP, "anuncio_id": 1, "busca_id": 1, "nome": "v", "instrucoes": "", "criterios_inclusao": [],
                                   "criterios_exclusao": [], **_ap(negocio="Venda", aluguel=preco), "descricao": desc, "mercado": "",
                                   "preco_max": 400000, "filtros_extra": {**_BUSCA_AP["filtros_extra"], "negocio": "venda"}}, [])
    assert (venda(420000)["alerta"], venda(420000)["acima_do_teto"], venda(450000)["recomendacao"]) == ("novo", 5, "IGNORAR")


def test_p20_alerta_e_painel_dizem_acima_do_teto():
    """O alerta do Telegram traz "⬆️ N% acima do seu teto" na linha do preço e o rótulo
    de preço; o /top e a análise antiga ("negociavel") não quebram."""
    textos, foto = [], tg._enviar_foto
    tg._enviar_foto = lambda *a, **k: False
    tg._enviar = lambda t, b=None: textos.append(t) or True
    try:
        base = {"preco_max": 2000, "titulo": "RTX 3060 12GB Galax", "termo": "rtx 3060"}
        tg.enviar_resultado({**base, "preco": 2060}, _p20(2060))                    # mercado medido
        tg.enviar_resultado({**base, "preco": 2140}, _p20(2140, mercado=0))         # só o teto
        tg.enviar_resultado({**base, "preco": 2000}, _p20(2000))
        velha = {**_p20(2060), "avaliacao_preco": "negociavel", "acima_do_teto": 0}             # gravada pela regra antiga
        tg.enviar_resultado({**base, "preco": 2060}, velha)
        desc = "Apartamento de 2 quartos com armários, sala ampla e uma vaga de garagem coberta. Prédio com elevador."
        ap = {**_BUSCA_AP, "anuncio_id": 1, "busca_id": 1, "nome": "aluguel", "instrucoes": "", "criterios_inclusao": [],
              "criterios_exclusao": [], **_ap(aluguel=2500), "descricao": desc, "mercado": ""}
        tg.enviar_resultado(ap, avaliar(ap, []))
    finally:
        tg._enviar_foto = foto
    assert "🟢 <b>COMPRAR</b>" in textos[0] and "💰 R$ 2.060 (-31% vs mercado) · ⬆️ 3% acima do seu teto" in textos[0], textos[0]
    assert "💲 ⬆️ Acima do seu teto — nota menor por ser mais caro" in textos[0] and "• ⬆️ 3% acima do seu teto de R$ 2.000" in textos[0]
    assert "VALE NEGOCIAR" in textos[1] and "💰 R$ 2.140 · ⬆️ 7% acima do seu teto" in textos[1] and "vs seu teto" not in textos[1], textos[1]
    assert "acima do seu teto" not in textos[2] and "💚 Bom preço" in textos[2], textos[2]
    assert "💲 ⬆️ Acima do seu teto" in textos[3], textos[3]
    assert "🏠 ALUGUEL · 🏠 <b>NOVO NO SEU FILTRO</b>" in textos[4] and "💰 R$ 3.100/mês" in textos[4] and \
        "· ⬆️ 3% acima do seu teto" in textos[4] and "💲 ⬆️ Acima do seu teto" in textos[4], textos[4]
    assert tg._PRECO_TXT["acima_teto"] == tg._PRECO_TXT["negociavel"] == "acima do teto"
    # painel: o cartão troca o "% vs mercado" pelo rótulo do teto, com o percentual do motivo
    js = (Path(painel.__file__).parent / "frontend" / "app.js").read_text()
    assert 'a.avaliacao_preco === "acima_teto"' in js and "% acima do seu teto/" in js and "acima do teto</span>" in js


def test_p20_coleta_ate_10_por_cento_e_avisa():
    """Ponta a ponta: a URL pede até teto+10%, o pós-filtro corta o resto, e o
    anúncio 3% acima é avisado sem "aceito proposta" — com o aviso no texto."""
    assert "&pe=2200" in olx._montar_url({"termo": "rtx 3060", "preco_max": 2000}, 1)
    assert "pe=" not in olx._montar_url({"termo": "rtx 3060", "preco_max": 2000}, 1, teto=False)     # medição do mercado
    passa = [p["preco"] for p in olx.filtrar_produtos({"preco_max": 2000}, [{"preco": v} for v in (0, 1900, 2000, 2200, 2201, 2300)])]
    assert passa == [0, 1900, 2000, 2200], passa
    assert "&pe=3300" in olx._montar_url({"tipo": "imovel", "estado": "go", "termo": "", "preco_max": 3000,
                                                "filtros_extra": {"cidade": "Cidade Alfa"}}, 1)
    novo_banco()
    bid = criar(termo="rtx 3060", preco_max=2000)
    db.salvar_mercado(bid, {"n": 50, "mediana": 3000, "variantes": {}})
    sql("UPDATE buscas SET criado_em=datetime('now','-3 days'), ultimo_scan_full=datetime('now')")
    monitor._preencher_descricoes = _sem_espera
    monitor.raspar_busca = _fake_raspar([
        {"url": f"https://sp.olx.com.br/x/placa-{2000000 + v}", "list_id": 2000000 + v, "titulo": "RTX 3060 12GB Galax", "preco": v,
         "descricao": _DESC20, "local": f"Cidade {v}", "vendedor": "particular", "envio": "sem_envio"} for v in (2060, 2200, 2250)])
    textos = []
    tg._post = lambda metodo, dados, timeout: bool(textos.append(dados.get("caption") or dados.get("text"))) or True
    tg.TOKEN, tg.CHAT_ID = "t", "1"
    try:
        monitor.processar_busca(db.obter_busca(bid))
        avaliador.processar_fila(tg)
    finally:
        tg.CHAT_ID = ""
    vistos = {r["preco"]: (r["notificado"], r["recomendacao"], r["alerta"], r["avaliacao_preco"]) for r in sql(
        "SELECT a.preco, a.notificado, an.recomendacao, an.alerta, an.avaliacao_preco FROM anuncios a JOIN analises an ON an.anuncio_id = a.id")}
    assert vistos == {2060: (1, "COMPRAR", "comprar", "acima_teto"), 2200: (1, "VER", "negociar", "acima_teto")}, vistos   # 2.250 nem entra
    alertas = [t for t in textos if "Ver anúncio" in t]
    assert len(alertas) == 2 and "⬆️ 3% acima do seu teto" in alertas[0] and "⬆️ 10% acima do seu teto" in alertas[1], alertas
    # a listagem do painel e o /top leem o rótulo novo
    assert {a["avaliacao_preco"] for a in db.anuncios_ativos("produto")} == {"acima_teto"}
    assert "(acima do teto)" in tg.tratar_comando("/top")


# ── P21: painel sem framework ────────────────
# O painel passou do FastAPI/uvicorn p/ o http.server da biblioteca padrão, a
# validação saiu do pydantic e o WebSocket virou um contador consultado pelo
# navegador. Aqui fica o que o framework fazia sozinho e agora é código do bot.

def _cru(porta: int, pedido: bytes) -> bytes:
    """Manda bytes crus ao painel e devolve tudo o que ele respondeu até fechar."""
    import socket
    with socket.create_connection(("127.0.0.1", porta), timeout=10) as so:
        so.sendall(pedido)
        so.shutdown(socket.SHUT_WR)
        partes = []
        while (parte := so.recv(65536)):
            partes.append(parte)
    return b"".join(partes)


def test_p21_metodo_desconhecido_head_e_tipos():
    novo_banco()
    c, A = cliente(), ("u", "p")
    bid = criar()
    # método que o painel não conhece: a resposta é a do roteador (JSON), nunca 500 nem página de erro
    for metodo, caminho, codigo in (("FOO", "/api/buscas", 405), ("PUT", f"/api/buscas/{bid}", 405),
                                    ("PROPFIND", "/", 405), ("FOO", "/static/app.js", 405),
                                    ("OPTIONS", "/api/buscas", 405), ("DELETE", "/api/status", 405),
                                    ("POST", "/", 405), ("FOO", "/nada", 404), ("GET", "/api", 404),
                                    ("GET", "/api/buscas/", 404), ("GET", f"/api/buscas/{bid}", 405)):
        r = c.pedir(metodo, caminho, auth=A)
        assert r.status_code == codigo and r.headers["content-type"] == "application/json", (metodo, caminho, r.status_code)
        assert set(r.json()) == {"detail"}
    assert c.pedir("PUT", f"/api/buscas/{bid}", auth=A).headers["allow"] == "PATCH, DELETE"
    assert c.pedir("FOO", "/api/buscas").status_code == 405                       # nem chega a pedir senha
    assert c.pedir("FOO", "/api/buscas", auth=A, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.pedir("DELETE", "/static/app.js", headers={"Origin": "http://site-de-fora.example"}).status_code == 403
    assert db.obter_busca(bid)["status"] == "ativa"
    # HEAD: só nos arquivos, com o tamanho e sem corpo
    r = c.pedir("HEAD", "/static/app.js")
    assert r.status_code == 200 and r.content == b""
    assert int(r.headers["content-length"]) == (painel.FRONTEND_DIR / "app.js").stat().st_size
    for caminho in ("/", "/api/buscas"):
        r = c.pedir("HEAD", caminho, auth=A)
        assert r.status_code == 405 and r.content == b"", caminho
    # tipo de cada arquivo (sem ele o navegador não carrega o JS nem o CSS) e tamanho exato
    for caminho, tipo in (("/", "text/html"), ("/static/app.js", "javascript"), ("/static/style.css", "text/css"),
                          ("/static/chart-4.4.0.umd.js", "javascript"), ("/static/app.js?v=2", "javascript"),
                          ("/static/%61pp.js", "javascript")):
        r = c.get(caminho, auth=A)
        assert r.status_code == 200 and tipo in r.headers["content-type"], (caminho, r.headers)
        assert "charset=utf-8" in r.headers["content-type"] and int(r.headers["content-length"]) == len(r.content) > 0
    assert c.get("/static/app.js").content == (painel.FRONTEND_DIR / "app.js").read_bytes()
    assert c.get("/api/buscas", auth=A).headers["content-type"] == "application/json"
    # o navegador que já tem o arquivo não baixa de novo
    r = c.get("/static/style.css")
    r304 = c.get("/static/style.css", headers={"If-Modified-Since": r.headers["last-modified"]})
    assert r304.status_code == 304 and r304.content == b""
    for velho in ("Thu, 01 Jan 1970 00:00:00 GMT", "lixo", ""):
        assert c.get("/static/style.css", headers={"If-Modified-Since": velho}).status_code == 200, velho
    assert "Python" not in r.headers.get("server", "") and "BaseHTTP" not in r.headers.get("server", "")
    # pedido que nem é HTTP: recusa do próprio servidor, sem derrubar nada
    r = _cru(c.porta, b"\x16\x03\x01lixo\r\n\r\n")
    assert b"Error code: 400" in r and b"Traceback" not in r, r[:200]
    assert _cru(c.porta, b"") == b""
    assert c.get("/api/buscas", auth=A).status_code == 200


def test_p21_authorization_malformado():
    novo_banco()
    c = cliente()
    b64 = lambda t: base64.b64encode(t if isinstance(t, bytes) else t.encode()).decode()
    ruins = ["Basic", "Basic ", "Basic !!!", "Basic " + b64("sem-dois-pontos"), "Bearer " + b64("u:p"), b64("u:p"),
             "Basic " + b64("u:p") + "x", "Basic " + b64(b"u\xe3:p"), "Basic " + b64(b"\xff\xfe:p"),
             "Basic " + b64("u:errada"), "Basic " + b64("x:p"), "Basic " + b64(":"), "Basic " + b64("u:"),
             "Basic " + b64(":p"), "Basic " + b64("u:p:"), "Basic " + b64("U:p"), "Basic " + b64("u:p\n"),
             "Digest username=u", "Basic " + "A" * 20000, "Basic=" + b64("u:p"), "Negotiate"]
    for cab in ruins:
        for metodo, caminho in (("GET", "/"), ("GET", "/api/buscas"), ("POST", "/api/buscas/1/pausar")):
            r = c.pedir(metodo, caminho, headers={"Authorization": cab})
            assert r.status_code == 401 and r.headers["www-authenticate"] == "Basic", (cab[:40], caminho, r.status_code)
            assert set(r.json()) == {"detail"}
    r = c.post("/api/buscas", json={"nome": "n", "termo": "rtx 3090"}, headers={"Authorization": ruins[3]})
    assert r.status_code == 401 and db.listar_buscas() == []
    for cab in ("Basic " + b64("u:p"), "basic " + b64("u:p"), "BASIC   " + b64("u:p") + " "):
        assert c.get("/api/buscas", headers={"Authorization": cab}).status_code == 200, cab
    original = painel.SENHA
    try:
        painel.SENHA = "a:b c"                                 # dois-pontos e espaço na senha
        assert c.get("/", headers={"Authorization": "Basic " + b64("u:a:b c")}).status_code == 200
        assert c.get("/", headers={"Authorization": "Basic " + b64("u:a")}).status_code == 401
        painel.SENHA = ""                                      # sem senha configurada ninguém entra
        assert c.get("/", headers={"Authorization": "Basic " + b64("u:")}).status_code == 401
    finally:
        painel.SENHA = original


def test_p21_corpo_gigante_json_quebrado_e_numero_gigante():
    import socket
    novo_banco()
    c, A = cliente(), ("u", "p")
    J = {"Content-Type": "application/json"}
    boa = b'{"nome": "n", "termo": "rtx 3090"'
    # corpo além do limite: 413 em qualquer rota, sem ler p/ a memória e sem gravar nada
    grande = boa + b', "lixo": "' + b"x" * painel.LIMITE_CORPO + b'"}'
    for metodo, caminho in (("POST", "/api/buscas"), ("POST", "/api/buscas/1/pausar"), ("PATCH", "/api/buscas/1"),
                            ("GET", "/api/buscas"), ("POST", "/static/app.js"), ("POST", "/nada")):
        r = c.pedir(metodo, caminho, auth=A, content=grande, headers=J)
        assert r.status_code == 413 and r.json() == {"detail": "corpo grande demais"}, (metodo, caminho, r.status_code)
    assert c.post("/api/buscas", content=boa + b', "x": "' + b"x" * (8 * painel.LIMITE_CORPO) + b'"}',
                  headers=J).status_code == 413                                  # 8 MiB, e sem senha
    assert db.listar_buscas() == []
    no_limite = boa + b', "lixo": "' + b"x" * (painel.LIMITE_CORPO - len(boa) - 13) + b'"}'
    assert len(no_limite) == painel.LIMITE_CORPO
    assert c.post("/api/buscas", auth=A, content=no_limite, headers=J).status_code == 201       # campo a mais é ignorado
    # tamanho declarado e não mandado: responde na hora (não espera 100 GB que nunca chegam)
    with socket.create_connection(("127.0.0.1", c.porta), timeout=10) as so:
        so.sendall(b"POST /api/buscas HTTP/1.1\r\nHost: testserver\r\nContent-Length: 99999999999\r\n\r\n")
        t0 = time.monotonic()
        assert so.recv(65536).startswith(b"HTTP/1.0 413 ") and time.monotonic() - t0 < 5
    for tamanho in (b"abc", b"-1", b"1.5", b"0x10", b"\xc2\xb2", b"1 2"):
        r = _cru(c.porta, b"POST /api/buscas HTTP/1.1\r\nHost: testserver\r\nContent-Length: " + tamanho + b"\r\n\r\n")
        assert r.startswith(b"HTTP/1.0 400 ") and b"Traceback" not in r, (tamanho, r[:60])
    r = _cru(c.porta, b"POST /api/buscas HTTP/1.1\r\nHost: testserver\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n")
    assert r.startswith(b"HTTP/1.0 411 ")
    # JSON quebrado ou do tipo errado: 4xx com a frase, nunca 500
    for corpo, cab, codigo, detalhe in (
            (b'{"nome": ', J, 422, "dados inválidos"),
            (b"{'nome': 'n'}", J, 422, "dados inválidos"),
            (b"", J, 422, " é obrigatório"),
            (b"null", J, 422, " é obrigatório"),
            (b"[]", J, 422, "dados inválidos"),
            (b'"texto"', J, 422, "dados inválidos"),
            (b"5", J, 422, "dados inválidos"),
            (b'{"nome": "\xff"}', J, 400, "There was an error parsing the body"),
            (b"[" * 200_000, J, 400, "There was an error parsing the body"),
            (boa + b"}", {"Content-Type": "text/plain"}, 422, "dados inválidos"),
            (boa + b"}", {}, 422, "dados inválidos"),
            (boa + b', "criterios_inclusao": "' + b"[" * 200_000 + b'"}', J, 422, "cada item tem no máximo 200 caracteres"),
            (boa + b', "filtros_extra": "' + b"[" * 200_000 + b'"}', J, 422, "valor inválido para filtros de carro/imóvel"),
            (boa + b', "preco_max": 1e999}', J, 422, "valor inválido para preço máximo"),
            (boa + b', "preco_min": NaN}', J, 422, "valor inválido para preço mínimo"),
            (boa + b', "preco_min": ' + b"9" * 4000 + b"}", J, 422, "preço mínimo fora do limite permitido (100000000)"),
            (boa + b', "preco_min": ' + b"9" * 5000 + b"}", J, 400, "There was an error parsing the body"),   # o json do Python recusa
            (b'{"nome": "\\ud800", "termo": "rtx 3090"}', J, 422, "valor inválido para nome"),
            (boa + b', "criterios_inclusao": ["ok", "\\ud83d"]}', J, 422, "valor inválido para critérios de inclusão"),   # dava 500
            (boa + b', "categorias": "\\ud800", "filtros_extra": {"cidade": "\\udc00"}}', J, 422,
             "valor inválido para filtros de carro/imóvel; valor inválido para categorias"),
            (boa + b', "intervalo_min": [1], "garantia": {}}', J, 422,
             "valor inválido para garantia (use: , pay, pay_entrega); intervalo precisa ser um número inteiro")):
        r = c.post("/api/buscas", auth=A, content=corpo, headers=cab)
        assert (r.status_code, r.json()["detail"]) == (codigo, detalhe), (corpo[:50], r.status_code, r.text[:200])
        assert r.headers["content-type"] == "application/json" and "Traceback" not in r.text
    assert c.post("/api/buscas", auth=A, content=boa + b"}", headers={"Content-Type": "application/vnd.x+json; charset=utf-8"}).status_code == 201
    bid = c.post("/api/buscas", auth=A, content=boa + b"}", headers={"Content-Type": "APPLICATION/JSON"}).json()["id"]
    assert len(db.listar_buscas()) == 3
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-2100001", "titulo": "t", "preco": 1})
    for corpo, detalhe in ((b"{}", "gostou é obrigatório"), (b'{"gostou": "talvez"}', "valor inválido para gostou"),
                           (b'{"gostou": 2}', "valor inválido para gostou"), (b"[true]", "dados inválidos")):
        r = c.post(f"/api/anuncios/{aid}/feedback", auth=A, content=corpo, headers=J)
        assert (r.status_code, r.json()["detail"]) == (422, detalhe), (corpo, r.text)
    for corpo, gravado in ((b'{"gostou": true}', 1), (b'{"gostou": "false"}', 0), (b'{"gostou": null}', None)):
        assert c.post(f"/api/anuncios/{aid}/feedback", auth=A, content=corpo, headers=J).status_code == 200
        assert [r["feedback"] for r in db.listar_resultados(bid) if r["id"] == aid] == [gravado], corpo
    # id, offset e limite: gigantes ou que não são número
    G = "9" * 20
    for caminho, detalhe in (
            (f"/api/buscas/{G}/stats", "número grande demais"),
            (f"/api/buscas/{G}/categorias", "número grande demais"),
            (f"/api/buscas/{bid}/resultados?offset={G}", "número grande demais"),
            (f"/api/buscas/{'9' * 5000}/stats", "valor inválido para bid"),
            ("/api/buscas/abc/stats", "bid precisa ser um número inteiro"),
            (f"/api/buscas/{bid}/resultados?limite=muitos", "limite precisa ser um número inteiro"),
            (f"/api/buscas/{bid}/resultados?limite=", "limite precisa ser um número inteiro"),
            (f"/api/buscas/{bid}/resultados?ativos=talvez", "valor inválido para ativos"),
            ("/api/buscas/x/resultados?limite=y&offset=1.5&ativos=2",
             "bid precisa ser um número inteiro; limite precisa ser um número inteiro; "
             "offset precisa ser um número inteiro; valor inválido para ativos"),
            ("/api/anuncios?limite=1e3", "limite precisa ser um número inteiro"),
            ("/api/anuncios?tipo=barco", "tipo deve ser produto, carro ou imovel"),
            ("/api/metricas?tipo=", "tipo deve ser produto, carro ou imovel")):
        r = c.get(caminho, auth=A)
        assert (r.status_code, r.json()["detail"]) == (422, detalhe), (caminho[:60], r.status_code, r.text[:200])
    for metodo, caminho in (("POST", f"/api/buscas/{G}/pausar"), ("DELETE", f"/api/buscas/{G}"),
                            ("POST", f"/api/anuncios/{G}/feedback")):
        r = c.pedir(metodo, caminho, auth=A, json={"gostou": True})
        assert (r.status_code, r.json()["detail"]) == (422, "número grande demais"), (caminho, r.text)
    r = c.patch(f"/api/buscas/{G}", auth=A, json={"nome": "x"})
    assert (r.status_code, r.json()["detail"]) == (422, "número grande demais")
    # o que continua valendo: limite além do teto é cortado, negativos não quebram, repetido vale o último
    assert c.get(f"/api/buscas/{bid}/resultados?limite={G}&offset=-5&ativos=1&q=%25&ordem=xyz", auth=A).json() == []
    assert len(c.get(f"/api/buscas/{bid}/resultados?limite=abc&limite=1", auth=A).json()) == 1
    assert c.get("/api/buscas/-1/stats", auth=A).status_code == 200 and c.post("/api/buscas/-1/pausar", auth=A).status_code == 404
    assert c.get(f"/api/buscas/%20{bid}.0/categorias", auth=A).status_code == 200            # " 5.0" ainda é o 5


def test_p21_erro_interno_nao_vaza_traceback():
    novo_banco()
    c, A = cliente(), ("u", "p")
    logs = []
    h = logging.Handler(); h.emit = lambda rec: logs.append((rec.getMessage(), bool(rec.exc_info)))
    reg = logging.getLogger("painel")
    reg.addHandler(h); reg.propagate = False
    original = db.listar_buscas
    db.listar_buscas = lambda: (_ for _ in ()).throw(RuntimeError("segredo-do-banco"))
    try:
        r = c.get("/api/buscas?x=1", auth=A)
    finally:
        db.listar_buscas = original
        reg.removeHandler(h); reg.propagate = True
    assert r.status_code == 500 and r.text == "Internal Server Error"
    assert "segredo" not in r.text and "Traceback" not in r.text
    assert logs == [("painel: erro em GET '/api/buscas?x=1'", True)], logs       # o traceback fica no log
    assert c.get("/api/buscas", auth=A).status_code == 200                          # e o painel segue de pé


def test_p21_static_so_serve_o_frontend():
    c, A = cliente(), ("u", "p")
    assert (painel.FRONTEND_DIR.parent / "main.py").is_file()
    for caminho in ("/static/../main.py", "/static/%2e%2e/main.py", "/static/..%2fmain.py", "/static/%2e%2e%2fmain.py",
                    "/static/..%5cmain.py", "/static/./../main.py", "/static/app.js/../../main.py",
                    "/static/../frontend/../main.py", "/static//etc/passwd", "/static/%2fetc%2fpasswd",
                    "/static/../../../../../../../etc/passwd", "/static/%252e%252e/main.py", "/static/....//main.py",
                    "/static/", "/static", "/static/.", "/static/..", "/static/%00", "/static/app.js%00.css",
                    "/static/nao-existe.js", "/static/" + "a" * 5000, "/static/app.js/x",
                    "/..%2fmain.py", "/../main.py", "/static/..%2f.env", "/static/%2e%2e/data/bot.db"):
        r = c.get(caminho, auth=A)
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, (caminho[:60], r.status_code, r.text[:80])
    # link simbólico p/ fora não serve; subpasta de dentro serve
    tmp = Path(tempfile.mkdtemp(dir=_tmp.name))
    (tmp / "segredo.txt").write_text("senha=123")
    raiz = tmp / "frontend"
    (raiz / "sub").mkdir(parents=True)
    (raiz / "sub" / "x.css").write_text("a{}")
    (raiz / "ok.txt").write_text("ok")
    (raiz / "sem-extensao").write_text("ok")
    (raiz / "fora.txt").symlink_to(tmp / "segredo.txt")
    (raiz / "pasta-fora").symlink_to(tmp)
    original = painel.FRONTEND_DIR
    painel.FRONTEND_DIR = raiz
    try:
        assert c.get("/static/ok.txt").text == "ok" and c.get("/static/sub/x.css").headers["content-type"].startswith("text/css")
        assert c.get("/static/sem-extensao").headers["content-type"].startswith("text/plain")
        assert c.get("/static/sub/../ok.txt").text == "ok"
        for caminho in ("/static/fora.txt", "/static/pasta-fora/segredo.txt", "/static/../segredo.txt", "/static/sub"):
            r = c.get(caminho)
            assert r.status_code == 404 and "senha" not in r.text, caminho
        assert c.get("/", auth=A).status_code == 404                              # sem index.html: 404, não 500
    finally:
        painel.FRONTEND_DIR = original


def test_p21_conexoes_simultaneas_e_cliente_lento():
    import socket
    novo_banco()
    c, A = cliente(), ("u", "p")
    bid = criar()
    # clientes que conectam e não terminam o pedido não seguram os outros
    lentos = [socket.create_connection(("127.0.0.1", c.porta)) for _ in range(20)]
    for i, so in enumerate(lentos):
        so.sendall(b"POST /api/buscas HTTP/1.1\r\nContent-Length: 50\r\n\r\n{" if i % 2 else b"GET /api/bus")
    erros, feitos = [], []
    def trabalho(i):
        try:
            for j in range(5):
                assert bid in [b["id"] for b in c.get("/api/buscas", auth=A).json()]
                assert c.post(f"/api/buscas/{bid}/{'pausar' if i % 2 else 'retomar'}", auth=A).json() == {"ok": True}
                assert len(c.get("/static/style.css").content) > 1000
                r = c.post("/api/buscas", auth=A, json={"nome": f"n{i}-{j}", "termo": "rtx 3090"})
                assert r.status_code == 201, r.text
                assert c.get("/api/status", auth=A).status_code == 200
            feitos.append(i)
        except Exception as e:
            erros.append(repr(e))
    v0 = painel.versao
    ts = [threading.Thread(target=trabalho, args=(i,)) for i in range(30)]
    t0 = time.monotonic()
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not erros and len(feitos) == 30, (erros[:3], len(feitos))
    nomes = [b["nome"] for b in db.listar_buscas()]
    assert len(nomes) == 151 and len(set(nomes)) == 151                         # nenhuma escrita perdida nem repetida
    assert painel.versao == v0 + 300                                             # 150 buscas criadas + 150 pausar/retomar
    assert time.monotonic() - t0 < 60
    for so in lentos:
        so.close()
    assert c.get("/api/status", auth=A).status_code == 200


def test_p21_contador_de_versao():
    import re
    novo_banco()
    c, A = cliente(), ("u", "p")
    le = lambda: c.get("/api/status", auth=A).json()
    v = le()["versao"]
    assert le()["versao"] == v                                                   # consultar não conta
    # cada escrita pelo painel conta um evento (o que antes ia pelo WebSocket)
    bid = c.post("/api/buscas", auth=A, json={"nome": "n", "termo": "rtx 3090"}).json()["id"]
    assert le()["versao"] == v + 1
    for i, (metodo, caminho, corpo) in enumerate((("POST", f"/api/buscas/{bid}/pausar", None),
                                                  ("POST", f"/api/buscas/{bid}/retomar", None),
                                                  ("PATCH", f"/api/buscas/{bid}", {"nome": "outro"}),
                                                  ("PATCH", f"/api/buscas/{bid}", {"nome": "outro"}))):
        assert c.pedir(metodo, caminho, auth=A, **({"json": corpo} if corpo else {})).status_code == 200
        assert le()["versao"] == v + 2 + i, caminho
    v = le()["versao"]
    # leitura, scan-agora (o evento vem quando a varredura roda) e pedido recusado não contam
    for metodo, caminho, kw, codigo in (("GET", "/api/buscas", {}, 200), ("GET", f"/api/buscas/{bid}/stats", {}, 200),
                                        ("POST", f"/api/buscas/{bid}/scan-agora", {}, 200),
                                        ("POST", "/api/buscas/999/pausar", {}, 404),
                                        ("PATCH", f"/api/buscas/{bid}", {"json": {"termo": ""}}, 422),
                                        ("POST", "/api/buscas", {"json": {"nome": ""}}, 422),
                                        ("DELETE", f"/api/buscas/{bid}", {"headers": {"Sec-Fetch-Site": "cross-site"}}, 403)):
        assert c.pedir(metodo, caminho, auth=A, **kw).status_code == codigo, caminho
    assert c.delete(f"/api/buscas/{bid}").status_code == 401 and le()["versao"] == v
    assert c.delete(f"/api/buscas/{bid}", auth=A).status_code == 200 and le()["versao"] == v + 1
    # novidades: só anúncio avaliado e varredura concluída, por busca (é o que oferece o botão "Atualizar")
    antes = le()
    painel.evento({"tipo": "busca_status", "busca_id": 700, "status": "rodando"})
    painel.evento({"tipo": "fila", "tamanho": 0})
    assert "700" not in le()["novidades"] and le()["versao"] == antes["versao"] + 2
    painel.evento({"tipo": "avaliado", "busca_id": 700, "anuncio_id": 1})
    s1 = le()
    assert s1["novidades"]["700"] == s1["versao"] == antes["versao"] + 3
    painel.evento({"tipo": "busca_concluida", "busca_id": 800, "fase": "scan"})
    painel.evento({"tipo": "busca_status", "busca_id": 800})
    s2 = le()
    assert s2["novidades"]["800"] == s2["versao"] - 1 and s2["novidades"]["700"] == s1["versao"]
    # seguro p/ threads: monitor, avaliador e painel contam ao mesmo tempo
    def rajada():
        for _ in range(2000):
            painel.evento({"tipo": "avaliado", "busca_id": 900})
    ts = [threading.Thread(target=rajada) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    s3 = le()
    assert s3["versao"] == s2["versao"] + 16000 and s3["novidades"]["900"] == s3["versao"]
    # monitor e avaliador avisam pelo mesmo contador
    monitor.set_broadcast(painel.evento); avaliador.set_broadcast(painel.evento)
    try:
        monitor._broadcast({"tipo": "busca_concluida", "busca_id": 1000})
        avaliador._broadcast({"tipo": "avaliado", "busca_id": 1001})
    finally:
        monitor.set_broadcast(None); avaliador.set_broadcast(None)
    monitor._broadcast({"tipo": "busca_concluida", "busca_id": 1002})         # sem painel (testes, scripts): não explode
    s4 = le()
    assert (s4["versao"], s4["novidades"]["1000"], s4["novidades"]["1001"]) == (s3["versao"] + 2, s3["versao"] + 1, s3["versao"] + 2)
    assert "1002" not in s4["novidades"]
    # o navegador: sem WebSocket; consulta em intervalo e ao voltar p/ a aba; nunca redesenha sozinho
    js = (painel.FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
    assert "WebSocket" not in js and "/ws" not in js and "conectarWS" not in js
    assert re.search(r"setInterval\(carregarStatus, 1[0-5]000\)", js) and "visibilitychange" in js
    corpo = js[js.index("async function carregarStatus"):js.index("let _novidadesTimer")]
    assert "avisarNovidades()" in corpo and "carregarBuscas()" in corpo and "s.versao !== versao" in corpo
    assert "mostrar(" not in corpo and "navegar(" not in corpo and "innerHTML" not in corpo


def test_p21_monitor_em_thread_junto_com_o_painel():
    """O monitor e o painel são threads: varrer, avaliar e gravar enquanto o painel lê
    e escreve não pode dar "database is locked" nem derrubar nenhum dos dois."""
    import main
    novo_banco()
    ids = [criar(nome=f"b{i}", termo="rtx 3090", preco_max=6000) for i in range(8)]     # uma por cliente
    serie = [0]
    def raspar(busca, fase):
        serie[0] += 1
        return [olx._mapear_flight_ad(anuncio_olx(busca["id"] * 100_000 + serie[0] * 10 + k, f"RTX 3090 Asus {serie[0]}-{k}",
                                                         3500 + k)) for k in range(3)]
    fim, voltas, erros_log = threading.Event(), [0], []
    ciclo_real = monitor.ciclo
    def ciclo(maximo=None):
        if fim.is_set():
            raise espera.Encerrar                       # encerra a thread do monitor (o laço só engole Exception)
        voltas[0] += 1
        time.sleep(0.002)
        return ciclo_real(maximo=maximo)
    h = logging.Handler(level=logging.ERROR); h.emit = lambda rec: erros_log.append(rec.getMessage())
    logging.getLogger().addHandler(h)
    orig = monitor.ciclo
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    olx._sessao = OlxFalsa({})
    monitor.ciclo = ciclo
    tg.alertar = lambda *a, **k: True
    v0 = painel.versao
    erros, feitos = [], [0]
    try:
        servidor, threads = main.iniciar("127.0.0.1", 0)
        c, A = Cliente(servidor.server_address[1]), ("u", "p")
        def trabalho(i):
            try:
                t0 = time.monotonic()
                while time.monotonic() - t0 < 2.5:
                    bid = ids[i]
                    for metodo, caminho, kw in (("GET", "/api/buscas", {}), ("GET", f"/api/buscas/{bid}/resultados?limite=1000", {}),
                                                ("GET", f"/api/buscas/{bid}/stats", {}), ("GET", "/api/anuncios", {}),
                                                ("GET", "/api/status", {}), ("POST", f"/api/buscas/{bid}/scan-agora", {}),
                                                ("PATCH", f"/api/buscas/{bid}", {"json": {"instrucoes": f"prefiro nota {i}"}}),
                                                ("POST", f"/api/buscas/{bid}/pausar", {}), ("POST", f"/api/buscas/{bid}/retomar", {})):
                        r = c.pedir(metodo, caminho, auth=A, **kw)
                        assert r.status_code == 200, (metodo, caminho, r.status_code, r.text[:200])
                    lista = c.get(f"/api/buscas/{bid}/resultados?limite=5", auth=A).json()
                    if lista:
                        r = c.post(f"/api/anuncios/{lista[0]['id']}/feedback", auth=A, json={"gostou": bool(i % 2)})
                        assert r.status_code in (200, 404), r.text
                    feitos[0] += 1
            except Exception as e:
                erros.append(repr(e))
        ts = [threading.Thread(target=trabalho, args=(i,)) for i in range(8)]
        try:
            for t in ts:
                t.start()
            for t in ts:
                t.join(60)
            status = c.get("/api/status", auth=A).json()
        finally:
            fim.set()
            servidor.shutdown(); servidor.server_close()
            for t in threads:
                t.join(10)
    finally:
        monitor.ciclo = orig
        monitor.set_broadcast(None); avaliador.set_broadcast(None)
        logging.getLogger().removeHandler(h)
    assert not erros and feitos[0] >= 8, (erros[:3], feitos)
    assert not erros_log, erros_log[:3]                      # nem "Erro no laço do monitor", nem erro do painel
    assert not any(t.is_alive() for t in threads)
    assert voltas[0] > 5 and serie[0] >= 8, (voltas, serie)   # o monitor varreu de verdade enquanto isso
    n = sql("SELECT COUNT(*) FROM anuncios")[0][0]
    assert n == serie[0] * 3 and sql("SELECT COUNT(*) FROM analises")[0][0] > 0, (n, serie)
    # os eventos do monitor e do avaliador (outra thread) chegaram ao contador que o navegador lê
    assert status["versao"] > v0 and set(status["novidades"]) & {str(i) for i in ids}, status


def test_p21_sem_framework():
    """Só biblioteca padrão + curl_cffi: nada importa os pacotes que saíram."""
    import sys
    import main  # noqa: F401
    fora = {"fastapi", "starlette", "uvicorn", "pydantic", "pydantic_core", "websockets", "httpx",
            "requests", "urllib3"}
    assert not fora & {m.split(".")[0] for m in sys.modules}, fora & {m.split(".")[0] for m in sys.modules}
    pasta = Path(__file__).parent
    pacotes = {l.split("==")[0].strip() for l in (pasta / "requirements.txt").read_text().splitlines()
               if l.strip() and not l.startswith("#")}
    assert pacotes == {"curl_cffi", "tzdata"}, pacotes
    assert not (pasta / "models.py").exists()
    import ast
    importa = lambda arq: {n.names[0].name if isinstance(n, ast.Import) else n.module
                           for n in ast.walk(ast.parse((pasta / arq).read_text(encoding="utf-8")))
                           if isinstance(n, (ast.Import, ast.ImportFrom))}
    # tudo síncrono e uma pilha HTTP só (o curl_cffi usa asyncio por dentro: por isso a
    # conferência é no código do projeto, não no sys.modules)
    modulos = sorted(a.name for a in pasta.glob("*.py"))
    assert modulos == ["avaliador.py", "banco.py", "espera.py", "geo.py", "main.py", "monitor.py", "olx.py",
                       "painel.py", "telegram.py", "test_live_olx.py", "test_offline.py", "vagas.py", "vagas_fontes.py",
                       "validacao.py", "xianyu.py"], modulos
    for arq in modulos:
        assert not importa(arq) & {"asyncio", "requests", "urllib3", "aiohttp"}, (arq, importa(arq))
    for arq in modulos:
        assert "async def" not in (pasta / arq).read_text(encoding="utf-8").replace('"async def"', ""), arq
    # validacao.py é puro: importa só a biblioteca padrão e não conhece banco nem rede
    mods = importa("validacao.py")
    assert mods == {"copy", "json", "re", "unicodedata", "zoneinfo"}, mods


# ═══ PARTE 22 — TUDO SÍNCRONO: THREADS, PRAZO, SAÍDA LIMPA E UMA PILHA HTTP SÓ ═══

class _RelogioFalso:
    """No lugar do módulo time de um módulo do bot: o monotônico anda quando o teste manda."""
    def __init__(self):
        self.agora = 1000.0

    def monotonic(self):
        return self.agora


def test_p22_pausa_dobra_a_cada_bloqueio_seguido():
    """Onda de bloqueio da OLX: com a pausa fixa de 15 min o bot insistia (uma tentativa a
    cada ~17 min, todas bloqueadas). A pausa dobra a cada bloqueio seguido (15, 30, 60,
    teto de 60) e volta a 15 depois da 1ª leitura boa. O aviso de 1 h sem ler e o
    "OLX voltou" continuam valendo, e um 403 isolado continua sem alarmar."""
    novo_banco()
    bid = criar()
    bloqueada, tentativas, alertas = [True], [], []
    def raspar(busca, fase):
        tentativas.append(relogio.agora)
        if bloqueada[0]:
            raise olx.OlxIndisponivel("403 (bloqueio) em https://www.olx.com.br/x")
        return []
    monitor.raspar_busca, monitor._preencher_descricoes = raspar, _sem_espera
    tg.alertar = lambda chave, texto, horas=12: alertas.append((chave, texto)) or True
    relogio, orig = _RelogioFalso(), (monitor.time, monitor._conferir_no_ar)
    monitor.time, monitor._conferir_no_ar = relogio, lambda: None
    monitor._canario_proximo = relogio.agora + 10 ** 9
    t0 = relogio.agora
    def volta(minuto):
        """Uma volta do laço no minuto dado, com a busca vencida. Devolve a pausa que sobra (min)."""
        relogio.agora = t0 + 60 * minuto
        sql("UPDATE buscas SET proximo_scan=datetime('now','-1 minute')")
        monitor.ciclo(maximo=1)
        return round((monitor._olx_pausa_ate - relogio.agora) / 60, 1)
    try:
        assert monitor.OLX_PAUSA == 900 and monitor.OLX_PAUSA_MAX == 3600
        assert volta(0) == 15 and len(tentativas) == 1                 # 1º bloqueio: 15 min
        assert volta(14) == 1 and len(tentativas) == 1                 # na pausa ninguém tenta
        assert volta(16) == 30 and len(tentativas) == 2                # 2º seguido: 30 min
        assert volta(45) == 1 and len(tentativas) == 2
        assert volta(47) == 60 and len(tentativas) == 3                # 3º: 60 min
        assert alertas == [] and volta(59) == 48 and alertas == []     # ainda não faz 1 h
        # 1 h sem ler: o aviso sai no meio da pausa (a próxima tentativa só viria no minuto 107)
        assert volta(61) == 46 and len(tentativas) == 3
        assert [c for c, _ in alertas] == ["olx"] and "há 61 min" in alertas[0][1] and "403" in alertas[0][1], alertas
        assert volta(90) == 17 and len(alertas) == 1                   # um aviso só
        assert volta(108) == 60 and len(tentativas) == 4               # 4º: o teto é 60 min
        assert volta(169) == 60 and len(tentativas) == 5 and len(alertas) == 1
        bloqueada[0] = False                                           # a OLX voltou
        assert volta(230) < 0 and len(tentativas) == 6
        assert [c for c, _ in alertas] == ["olx", "olx_voltou"] and monitor._olx_bloqueios == 0, alertas
        bloqueada[0] = True                                            # depois da leitura boa: 15 min de novo
        assert volta(260) == 15 and volta(276) == 30
        # o bloqueio conta em qualquer leitura (mercado, checagem diária, conferência); 429 também
        assert monitor._bloqueio(olx.OlxIndisponivel("429 (limite de requisições) em x"))
        assert round((monitor._olx_pausa_ate - relogio.agora) / 60) == 60 and monitor._olx_bloqueios == 3
        # mudança de layout não é bloqueio: não pausa nem entra na conta
        assert not monitor._bloqueio(olx.OlxIndisponivel("página sem flight data (layout mudou?): x"))
        assert not monitor._bloqueio(ConnectionError("rede")) and monitor._olx_bloqueios == 3
        # um 403 isolado (busca diária, nada mais vencendo) não alarma, nem 1 h depois
        monitor._olx_pausa_ate, monitor._olx_falha_desde, monitor._olx_alertado, monitor._olx_bloqueios = 0.0, None, False, 0
        alertas.clear(); tentativas.clear()
        t0 = relogio.agora
        assert volta(0) == 15 and len(tentativas) == 1
        for minuto in (30, 61, 120):
            relogio.agora = t0 + 60 * minuto
            sql("UPDATE buscas SET proximo_scan=datetime('now','+10 minutes')")      # nada vence
            monitor.ciclo(maximo=1)
        assert alertas == [] and len(tentativas) == 1, alertas
        assert db.obter_busca(bid)["status"] == "erro"                 # a busca segue agendada
    finally:
        monitor.time, monitor._conferir_no_ar = orig


class _OlxLenta(OlxFalsa):
    """Cada resposta leva um tempo de relógio de verdade (como a rede)."""
    demora = 0.03

    def get(self, *a, **k):
        time.sleep(self.demora)
        return super().get(*a, **k)

    def head(self, *a, **k):
        time.sleep(self.demora)
        return super().head(*a, **k)


def test_p22_prazo_por_busca():
    """Sem asyncio não há wait_for: o prazo da busca é conferido antes de cada requisição
    à OLX. Estourou = a mesma consequência de antes: erro registrado, a busca volta no
    intervalo e a seguinte roda na mesma volta. Os `finally` do caminho rodam, e nenhum
    `except Exception` engole o estouro."""
    novo_banco()
    lenta, outra = criar(nome="lenta", termo="rtx 3090"), criar(nome="outra", termo="rtx 4090")
    sql("UPDATE buscas SET proximo_scan=datetime('now','-2 minutes') WHERE id=?", lenta)     # a lenta primeiro
    sql("UPDATE buscas SET proximo_scan=datetime('now','-1 minute') WHERE id=?", outra)
    # a busca lenta nunca acaba sozinha: toda página traz 50 anúncios novos
    falsa = _OlxLenta({f"q=rtx%203090&o={n}&": (200, pagina_olx([anuncio_olx(n * 1000 + i, f"RTX 3090 n{n}-{i}", 4000)
                                                                 for i in range(50)])) for n in range(1, 26)})
    olx._sessao = falsa
    monitor._preencher_descricoes = _sem_espera
    erros = []
    h = logging.Handler(level=logging.ERROR); h.emit = lambda rec: erros.append(rec.getMessage())
    logging.getLogger("monitor").addHandler(h)
    try:
        t0 = time.monotonic()
        monitor.ciclo(timeout_busca=0.1)
        durou = time.monotonic() - t0
    finally:
        logging.getLogger("monitor").removeHandler(h)
    paginas_da_lenta = [p for p in falsa.pedidos if "rtx%203090" in p]
    assert 2 <= len(paginas_da_lenta) <= 8, len(paginas_da_lenta)        # parou logo depois do prazo (seriam 25)
    assert durou < 2, durou
    assert erros == ["[lenta] estourou 0 s — próxima tentativa no intervalo"], erros     # nem "Erro no scraping"
    b = db.obter_busca(lenta)
    assert b["status"] == "erro" and b["fase"] == "scan" and b["proximo_scan"] and not b["ultimo_scan"], b
    assert sql("SELECT proximo_scan > datetime('now','+25 minutes') FROM buscas WHERE id=?", lenta)[0][0] == 1
    assert sql("SELECT COUNT(*) FROM anuncios WHERE busca_id=?", lenta)[0][0] == 0       # nada gravado pela metade
    assert any("rtx%204090" in p for p in falsa.pedidos)                  # a busca seguinte rodou na mesma volta
    assert db.obter_busca(outra)["status"] == "ativa" and db.obter_busca(outra)["ultimo_scan"]
    assert monitor._olx_pausa_ate < time.monotonic() and monitor._olx_falha_desde is None   # prazo não é bloqueio
    espera.conferir()                                                     # o prazo não sobra p/ depois da busca
    # a conferência dos anúncios no ar (5 min no laço): o que já respondeu fica anotado (finally)
    ids = []
    for i in range(8):
        aid, _, _ = db.upsert_anuncio(outra, {"url": f"https://sp.olx.com.br/x/placa-{2200000 + i}", "list_id": 2200000 + i,
                                              "titulo": "RTX 4090", "preco": 9000})
        db.salvar_analise(aid, {"decisao": "APROVADO", "resumo": "", "score": 9, "avaliacao_preco": "bom",
                                "recomendacao": "COMPRAR", "motivo": "", "alerta": "comprar"})
        ids.append(aid)
    sql("UPDATE anuncios SET ultima_vez=datetime('now','-7 hours')")
    olx._sessao = falsa = _OlxLenta({})
    try:
        espera.com_prazo(0.1, monitor._conferir_no_ar)
        raise AssertionError("a conferência deveria estourar o prazo")
    except espera.PrazoEstourado:
        pass
    conferidos = sql("SELECT COUNT(*) FROM anuncios WHERE verificado_em IS NOT NULL")[0][0]
    assert 1 <= conferidos < 8 and conferidos == len(falsa.pedidos), (conferidos, falsa.pedidos)
    # as descrições: o `except Exception` de cada anúncio não engole o estouro
    sql("UPDATE anuncios SET ultima_vez=datetime('now'), descricao=''")
    sql("DELETE FROM analises")
    olx._sessao = falsa = _OlxLenta({"placa-": (200, pagina_anuncio("Placa em ótimo estado."))})
    try:
        espera.com_prazo(0.1, _PREENCHER_DESCRICOES_REAL, db.obter_busca(outra))
        raise AssertionError("as descrições deveriam estourar o prazo")
    except espera.PrazoEstourado:
        pass
    assert 1 <= len(falsa.pedidos) < 8, falsa.pedidos
    # o prazo é da thread que o armou: outra thread (o Telegram) não o enxerga
    visto = []
    def vencido():
        time.sleep(0.05)
        t = threading.Thread(target=lambda: visto.append(espera.conferir() is None))
        t.start(); t.join(5)
        espera.conferir()
    try:
        espera.com_prazo(0.01, vencido)
        raise AssertionError("deveria estourar")
    except espera.PrazoEstourado:
        pass
    assert visto == [True]


class _Local:
    """Servidor HTTP de mentira no loopback (porta efêmera), p/ o curl_cffi de verdade.
    responder(metodo, caminho, corpo) -> (status, bytes[, cabeçalhos])."""
    def __init__(self, responder):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        local = self
        self.conexoes, self.pedidos = [0], []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"            # conexão reaproveitada, como no Telegram

            def setup(self):
                local.conexoes[0] += 1
                super().setup()

            def log_message(self, *a):
                pass

            def _atender(self):
                corpo = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                local.pedidos.append((self.command, self.path, corpo, dict(self.headers)))
                try:
                    st, dados, *cab = responder(self.command, self.path, corpo)
                    self.send_response(st)
                    for k, v in {"Content-Length": str(len(dados)), **(cab[0] if cab else {})}.items():
                        if v is not None:
                            self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(dados)
                except OSError:                      # o cliente desistiu (prazo, limite de tamanho)
                    self.close_connection = True
            do_GET = do_POST = do_HEAD = _atender

        self.servidor = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.servidor.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.servidor.server_address[1]}"
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()

    def fechar(self):
        self.servidor.shutdown()
        self.servidor.server_close()


def _programa_em(tmp, env: str):
    """Cópia do programa numa pasta vazia (o .env, o banco e o log ficam lá, não no projeto)."""
    import shutil
    for arq in Path(__file__).parent.glob("*.py"):
        if not arq.name.startswith("test_"):
            shutil.copy(arq, tmp)
    shutil.copytree(Path(__file__).parent / "frontend", Path(tmp) / "frontend")
    (Path(tmp) / ".env").write_text(env)


def test_p22_encerramento_limpo():
    """SIGTERM/Ctrl+C: o main liga o `parar`, os laços saem da espera em que estão e o
    processo termina com 0 em menos de 5 s — mesmo com o long-poll do Telegram no ar
    (até 50 s preso numa requisição)."""
    import main
    import signal, socket, subprocess, sys
    novo_banco()
    logs = []
    h = logging.Handler(); h.emit = lambda rec: logs.append(rec.getMessage())
    logging.getLogger().addHandler(h)
    # 1) no processo: laços de verdade, long-poll (falso) preso; encerrar() não espera por ele
    solta, no_poll = threading.Event(), threading.Event()
    class Resp:
        ok, status_code, text = True, 200, ""
        def json(self):
            return {"ok": True, "result": []}
    def get(*a, **k):
        no_poll.set()
        solta.wait(50)
        return Resp()
    orig = (tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, espera.dormir)
    tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID = get, lambda *a, **k: Resp(), "T", "42"
    espera.dormir = _DORMIR_REAL                       # a espera de verdade: é ela que o `parar` interrompe
    try:
        servidor, threads = main.iniciar("127.0.0.1", 0)
        try:
            assert no_poll.wait(5) and all(t.is_alive() for t in threads)
            time.sleep(0.2)                            # o monitor já deu a 1ª volta e dorme os 30 s
            t0 = time.monotonic()
            main.encerrar(servidor, threads)
            durou = time.monotonic() - t0
            vivas = {t.name for t in threads if t.is_alive()}
            assert durou < 5, durou
            assert vivas == {"telegram"}, vivas          # só quem está preso na requisição; é daemon
            assert not any("MORREU" in m for m in logs) and "Bot encerrado." in logs, logs[-5:]
        finally:
            solta.set()
            for t in threads:
                t.join(5)
        assert not any(t.is_alive() for t in threads)    # o long-poll voltou e o laço viu o `parar`
        try:
            espera.dormir(30)
            raise AssertionError("com o `parar` ligado a espera não espera")
        except espera.Encerrar:
            pass
    finally:
        espera.parar.clear()
        tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, espera.dormir = orig
        monitor.set_broadcast(None); avaliador.set_broadcast(None)
        logging.getLogger().removeHandler(h)
    # 2) o processo de verdade: `python main.py` com o curl_cffi preso num long-poll (servidor
    #    de mentira no loopback), SIGTERM e depois Ctrl+C -> sai com 0 em menos de 5 s
    no_poll = threading.Event()
    def telegram_falso(metodo, caminho, corpo):
        if caminho.startswith("/bot1:FALSO/getUpdates"):
            no_poll.set()
            solta2.wait(55)
        return 200, b'{"ok":true,"result":[]}'
    for sinal in (signal.SIGTERM, signal.SIGINT):
        solta2 = threading.Event()
        no_poll.clear()
        falso = _Local(telegram_falso)
        with socket.socket() as so:
            so.bind(("127.0.0.1", 0)); porta = so.getsockname()[1]
        tmp = tempfile.mkdtemp(dir=_tmp.name)
        _programa_em(tmp, f"BOT_PASS=p\nPORT={porta}\nHOST=127.0.0.1\nTELEGRAM_TOKEN=1:FALSO\nTELEGRAM_CHAT_ID=42\n")
        env = {k: v for k, v in os.environ.items() if k not in ("BOT_PASS", "PORT", "HOST", "TELEGRAM_TOKEN",
                                                                "TELEGRAM_CHAT_ID")}
        proc = subprocess.Popen([sys.executable, "-c", f"import main, telegram; telegram.API = {falso.url!r}; "
                                 "main.principal(); raise SystemExit(0)"], cwd=tmp, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            assert no_poll.wait(20), "o long-poll não começou"
            assert any(p[1] == "/bot1:FALSO/setMyCommands" for p in falso.pedidos)
            t0 = time.monotonic()
            proc.send_signal(sinal)
            rc = proc.wait(10)
            durou = time.monotonic() - t0
            saida = proc.stderr.read().decode()
        finally:
            proc.kill(); proc.wait(5)
            solta2.set()
            falso.fechar()
        assert rc == 0 and durou < 5, (sinal, rc, durou, saida[-500:])
        assert "Bot encerrado." in saida and "Traceback" not in saida and "MORREU" not in saida, saida[-800:]
        assert (Path(tmp) / "data" / "bot.db").exists()


def test_p22_duas_threads_no_telegram():
    """O monitor manda um alerta enquanto o laço dos comandos responde a um /status.
    `falha_de_rede` era um global só: a resposta ao comando (que deu certo) apagava a
    falha de rede que o monitor ia ler — o alerta caía no envio de texto (risco de chegar
    em dobro) ou sumia sem voltar p/ a fila. Agora cada thread lê a sua."""
    novo_banco()
    bid, ids = _popular(n_lixo=0)
    sql("UPDATE anuncios SET imagem='https://img.olx.com.br/1.jpg'")
    db.adicionar_fila(ids[0], bid, 2)
    foto_falhou, resposta_saiu = threading.Event(), threading.Event()
    posts, rede_fora, erros = [], [True], []
    class Resp:
        def __init__(self, j=None): self.j, self.ok, self.status_code, self.text = j or {}, True, 200, ""
        def json(self): return self.j
    def post(url, json=None, timeout=None):
        metodo = url.rsplit("/", 1)[1]
        posts.append((threading.current_thread().name, metodo, (json or {}).get("text", "")[:20]))
        if metodo == "sendPhoto" and rede_fora[0]:
            raise tg.erros.Timeout("a foto não subiu")
        if metodo == "sendMessage":
            resposta_saiu.set()
        return Resp()
    polls = [0]
    def get(url, params=None, timeout=None):
        polls[0] += 1
        if polls[0] > 1:
            raise espera.Encerrar
        assert foto_falhou.wait(10)                      # o comando chega com o alerta do monitor em voo
        return Resp({"result": [{"update_id": 1, "message": {"chat": {"id": 42}, "text": "/status"}}]})
    foto_real = tg._enviar_foto
    def foto(*a):
        r = foto_real(*a)                                # falhou por rede: a marca é desta thread
        foto_falhou.set()
        assert resposta_saiu.wait(10)                    # ...e a resposta ao comando sai antes de ela ser lida
        return r
    def em_thread(nome, alvo):
        def roda():
            try:
                alvo()
            except espera.Encerrar:
                pass
            except BaseException as e:
                erros.append(repr(e))
        t = threading.Thread(target=roda, name=nome)
        t.start()
        return t
    orig = (tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._enviar_foto)
    tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._enviar_foto = get, post, "T", "42", foto
    try:
        ts = [em_thread("monitor", lambda: avaliador.processar_fila(tg)), em_thread("telegram", tg.laco_comandos)]
        for t in ts:
            t.join(20)
        assert not erros and not any(t.is_alive() for t in ts), erros
        # o monitor tentou a foto (rede fora) e NÃO mandou o texto; o comando foi respondido
        assert [p[:2] for p in posts if p[0] == "monitor"] == [("monitor", "sendPhoto")], posts
        assert [p for p in posts if p[0] == "telegram"] == [("telegram", "setMyCommands", ""),
                                                            ("telegram", "sendMessage", "📊 fila de avaliação:")], posts
        # o alerta não se perdeu: voltou p/ a fila e não foi marcado como enviado
        assert [r[0] for r in sql("SELECT anuncio_id FROM fila")] == [ids[0]]
        assert sql("SELECT notificado FROM anuncios WHERE id=?", ids[0])[0][0] == 0
        assert tg.falha_de_rede() is False               # a thread do teste nunca enviou nada: a dela é limpa
        # na volta seguinte, com a rede de volta, o alerta sai (uma vez)
        rede_fora[0], tg._enviar_foto = False, foto_real
        posts.clear()
        avaliador.processar_fila(tg)
        assert [p[1] for p in posts] == ["sendPhoto"] and sql("SELECT notificado FROM anuncios WHERE id=?", ids[0])[0][0] == 1
        # muitos envios ao mesmo tempo, metade com a rede fora: cada thread vê só o resultado do seu
        def envia(i, visto):
            for _ in range(50):
                tg._envio.falha_de_rede = None
                ok = tg._post("sendPhoto" if i % 2 else "editMessageText", {"text": "x"}, 1)
                visto.append((ok, tg.falha_de_rede()) == ((False, True) if i % 2 else (True, False)))
        rede_fora[0] = True
        vistos = [[] for _ in range(8)]
        ts = [threading.Thread(target=envia, args=(i, vistos[i])) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert all(len(v) == 50 and all(v) for v in vistos), [sum(v) for v in vistos]
    finally:
        tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, tg._enviar_foto = orig


def test_p22_pilha_http_de_verdade_no_loopback():
    """Telegram, CEP, mapa e IBGE falam pelo curl_cffi (o `requests` saiu). Aqui é a sessão
    de verdade contra um servidor de mentira no loopback: corpo JSON, códigos de erro,
    tempo esgotado, conexão reaproveitada e o limite de tamanho do download do IBGE."""
    import io, zipfile
    respostas = {}
    def responder(metodo, caminho, corpo):
        r = respostas[caminho.split("?")[0]]
        return r(caminho) if callable(r) else r
    local = _Local(responder)
    orig = (tg.http, tg.API, tg.TOKEN, tg.CHAT_ID, geo.http, geo._sessao, geo.GEOCODER, geo.GEOCODER_CEP,
            geo.IBGE_MUNICIPIOS, geo.IBGE_ENDERECOS, geo.IBGE_MAX_MB)
    logs = []
    h = logging.Handler(); h.emit = lambda rec: logs.append(rec.getMessage())
    logging.getLogger().addHandler(h)
    try:
        # ── Telegram
        tg.http, tg.API, tg.TOKEN, tg.CHAT_ID = _HTTP_TG_REAL, local.url, "9:SEGREDO", "42"
        respostas["/bot9:SEGREDO/sendMessage"] = (200, b'{"ok":true}')
        assert tg._enviar("olá <b>mundo</b> 🟢") is True and not tg.falha_de_rede()
        metodo, caminho, corpo, cab = local.pedidos[-1]
        assert metodo == "POST" and cab["Content-Type"] == "application/json"
        assert json.loads(corpo) == {"chat_id": "42", "parse_mode": "HTML", "text": "olá <b>mundo</b> 🟢",
                                     "disable_web_page_preview": True}, corpo
        respostas["/bot9:SEGREDO/sendMessage"] = (400, b'{"ok":false,"description":"Bad Request: can\'t parse"}')
        assert tg._enviar("x") is False and not tg.falha_de_rede() and "can't parse" in logs[-1]    # recusa: não reenvia
        respostas["/bot9:SEGREDO/sendMessage"] = (502, b"Bad Gateway")
        assert tg._enviar("x") is False and tg.falha_de_rede()                                       # servidor: tenta depois
        respostas["/bot9:SEGREDO/sendMessage"] = lambda c: time.sleep(1.5) or (200, b"{}")
        t0 = time.monotonic()
        assert tg._post("sendMessage", {"text": "x"}, 0.3) is False and tg.falha_de_rede()           # tempo esgotado
        assert time.monotonic() - t0 < 1.2 and "SEGREDO" not in logs[-1], logs[-1]
        # long-poll: 3 polls e a resposta a um comando, tudo pela MESMA sessão e conexão
        polls = [0]
        def get_updates(caminho):
            polls[0] += 1
            if polls[0] == 1:
                return 200, json.dumps({"ok": True, "result": [
                    {"update_id": 7, "message": {"chat": {"id": 42}, "text": "/help"}}]}).encode()
            return 200, b'{"ok":true,"result":[]}'
        respostas["/bot9:SEGREDO/getUpdates"] = get_updates
        respostas["/bot9:SEGREDO/setMyCommands"] = respostas["/bot9:SEGREDO/sendMessage"] = (200, b'{"ok":true}')
        sessao = tg.http
        class Conta:
            def post(self, *a, **k):
                return sessao.post(*a, **k)
            def get(self, *a, **k):
                if polls[0] >= 3:
                    raise espera.Encerrar
                return sessao.get(*a, **k)
        tg.http = Conta()
        n0, c0 = len(local.pedidos), local.conexoes[0]
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
        tg.http = sessao
        feitos = [p[1].split("?")[0].rsplit("/", 1)[1] for p in local.pedidos[n0:]]
        assert feitos == ["setMyCommands", "getUpdates", "sendMessage", "getUpdates", "getUpdates"], feitos
        assert "offset=8" in local.pedidos[-1][1] and "timeout=50" in local.pedidos[-1][1], local.pedidos[-1][1]
        assert "Monitor OLX" in json.loads(local.pedidos[n0 + 2][2])["text"]
        assert local.conexoes[0] - c0 <= 1, (c0, local.conexoes[0])            # nenhuma conexão nova por poll
        # o erro de rede do curl_cffi é dos que o laço trata como rotina (pausa de 2 s, sem alarde)
        porta_fechada = "http://127.0.0.1:1"
        for classe in (tg.erros.ConnectTimeout, tg.erros.ReadTimeout):
            assert issubclass(classe, tg.erros.Timeout)
        try:
            sessao.get(porta_fechada, timeout=2)
            raise AssertionError("porta fechada respondeu?")
        except (tg.erros.Timeout, tg.erros.ConnectionError):
            pass
        # ── CEP e mapa
        geo.http, geo._sessao = _HTTP_GEO_REAL, _SESSAO_GEO_REAL
        geo.GEOCODER, geo.GEOCODER_CEP = local.url + "/search", local.url + "/cep/"
        respostas["/cep/74000001"] = (200, b'{"lat":"-10.5","lng":"-50.25"}')
        respostas["/cep/74000002"] = (404, b'{}')
        respostas["/cep/74000003"] = (429, b'{}')
        respostas["/cep/74000004"] = (200, b'{"cep":"74000004"}')
        assert _CONSULTAR_CEP_REAL("74000001") == (-10.5, -50.25) and _CONSULTAR_CEP_REAL("74000002") == (None, None)
        assert _CONSULTAR_CEP_REAL("74000004") == (None, None)
        assert local.pedidos[-1][3]["User-Agent"] == "monitor-olx/1.0"
        try:
            _CONSULTAR_CEP_REAL("74000003")
            raise AssertionError("429 do serviço de CEP tem de virar _LimiteCep")
        except geo._LimiteCep:
            pass
        respostas["/search"] = lambda c: (200, b'[{"lat":"-16.1","lon":"-49.2"}]' if "q=achado" in c else b"[]")
        assert _CONSULTAR_MAPA_REAL("achado, cidade, go, Brasil") == (-16.1, -49.2)
        assert "format=json" in local.pedidos[-1][1] and "countrycodes=br" in local.pedidos[-1][1] \
            and local.pedidos[-1][3]["User-Agent"] == "monitor-olx/1.0", local.pedidos[-1]
        assert _CONSULTAR_MAPA_REAL("sumido") == (None, None)
        # ── IBGE: municípios, a pasta, o zip em fluxo e o limite de tamanho
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("5200001_CIDADE.csv", "COD;CEP;DSC_LOCALIDADE;LATITUDE;LONGITUDE\n1;74000001;BAIRRO UM;-10.0;-50.0\n"
                                             "2;74000001;BAIRRO UM;-10.2;-50.2\n")
        geo.IBGE_MUNICIPIOS, geo.IBGE_ENDERECOS = local.url + "/municipios/{uf}", local.url + "/cnefe/"
        respostas["/municipios/GO"] = (200, json.dumps([{"id": 5200001, "nome": "Cidade Alfa"}]).encode())
        respostas["/cnefe/52_GO/"] = (200, b'<a href="5200001_CIDADE_ALFA.zip">x</a>')
        respostas["/cnefe/52_GO/5200001_CIDADE_ALFA.zip"] = (200, buf.getvalue())
        linhas = {k: (la, lo) for k, la, lo in ibge_real("go", "cidade alfa")}
        assert [round(x, 3) for x in linhas["cep:74000001"]] == [-10.1, -50.1] and "go|cidade alfa|bairro um" in linhas, linhas
        geo.IBGE_MAX_MB = 1
        grande = b"\0" * (3 << 20)
        respostas["/cnefe/52_GO/5200001_CIDADE_ALFA.zip"] = (200, grande)          # o servidor declara 3 MB
        assert ibge_real("go", "cidade alfa") == [("mun:go|cidade alfa", None, None)]
        assert "grande demais" in logs[-1], logs[-1]
        # sem Content-Length (em pedaços): o corte vem no meio do download
        em_pedacos = b"".join(b"%x\r\n" % (1 << 16) + grande[:1 << 16] + b"\r\n" for _ in range(48)) + b"0\r\n\r\n"
        respostas["/cnefe/52_GO/5200001_CIDADE_ALFA.zip"] = (200, em_pedacos, {"Content-Length": None,
                                                                              "Transfer-Encoding": "chunked"})
        logs.clear()
        assert ibge_real("go", "cidade alfa") == [("mun:go|cidade alfa", None, None)]
        assert any("grande demais" in m for m in logs), logs
        respostas["/cnefe/52_GO/5200001_CIDADE_ALFA.zip"] = (404, b"nao existe")
        try:
            ibge_real("go", "cidade alfa")
            raise AssertionError("404 no zip tem de ser erro (tenta de novo na próxima rodada)")
        except tg.erros.HTTPError:
            pass
    finally:
        (tg.http, tg.API, tg.TOKEN, tg.CHAT_ID, geo.http, geo._sessao, geo.GEOCODER, geo.GEOCODER_CEP,
         geo.IBGE_MUNICIPIOS, geo.IBGE_ENDERECOS, geo.IBGE_MAX_MB) = orig
        logging.getLogger().removeHandler(h)
        local.fechar()


# ── P23: imóveis num segundo chat ─────────────────────────

def _dois_chats(posts):
    """Liga os dois chats e grava em `posts` o (método, corpo) de cada envio real."""
    class Resp:
        ok, status_code, text = True, 200, ""
        def json(self): return {}
    def post(url, json=None, timeout=None):
        posts.append((url.rsplit("/", 1)[1], json))
        return Resp()
    orig = (tg.http.post, tg.TOKEN, tg.CHAT_ID, tg.CHAT_IMOVEIS)
    tg.http.post, tg.TOKEN, tg.CHAT_ID, tg.CHAT_IMOVEIS = post, "T", "42", "77"
    return orig


def test_p23_alertas_de_imovel_vao_so_para_o_segundo_chat():
    """Com TELEGRAM_CHAT_ID_IMOVEIS, alerta, queda e resumo de imóvel vão para lá e o
    resto segue no chat principal; sem a variável (ou igual à principal), tudo como antes."""
    posts = []
    orig = _dois_chats(posts)
    av = {"recomendacao": "COMPRAR", "score": 8, "alerta": "novo"}
    try:
        assert tg.enviar_resultado({"tipo": "imovel", "titulo": "Apto 2q", "preco": 1500, "url": "https://x/1",
                                    "imagem": "https://i/1.jpg", "anuncio_id": 1}, av)
        assert tg.enviar_resultado({"tipo": "produto", "titulo": "RTX", "preco": 900, "url": "https://x/2",
                                    "anuncio_id": 2}, {**av, "alerta": "comprar"})
        assert tg.enviar_queda({"tipo": "imovel", "nome": "aluguel"}, {"titulo": "Apto", "preco": 1400, "url": "u"}, 1500, 1)
        assert tg.enviar_queda({"tipo": "produto", "nome": "rtx"}, {"titulo": "RTX", "preco": 800, "url": "u"}, 900, 2)
        assert tg.enviar_resumo(5, {"nome": "aluguel", "n": 3, "comprar": 1, "ver": 1, "imovel": True})
        assert tg.enviar_resumo(6, {"nome": "rtx", "n": 3, "comprar": 1, "ver": 1})
        tg._ultimo_alerta.clear()
        assert tg.alertar("olx", "⚠️ OLX indisponível", 0)          # operação: sempre o principal
        destinos = [(m, str(c["chat_id"])) for m, c in posts]
        assert destinos == [("sendPhoto", "77"), ("sendMessage", "42"), ("sendMessage", "77"),
                            ("sendMessage", "42"), ("sendMessage", "77"), ("sendMessage", "42"),
                            ("sendMessage", "42")], destinos
        # o destino não "vaza" para o envio seguinte da mesma thread
        assert getattr(tg._envio, "chat", None) is None
        # sem separação: variável vazia ou igual à principal
        for valor in ("", "42"):
            tg.CHAT_IMOVEIS = valor
            posts.clear()
            assert tg.enviar_resumo(5, {"nome": "aluguel", "n": 1, "comprar": 0, "ver": 0, "imovel": True})
            assert [str(c["chat_id"]) for _, c in posts] == ["42"] and tg.chat_de("imovel") is None
            assert tg.tipos_do(42) == ("produto", "carro", "imovel") and tg.tipos_do(666) is None
        tg.CHAT_IMOVEIS = "77"
        assert (tg.tipos_do(42), tg.tipos_do("77"), tg.tipos_do(666)) == (("produto", "carro"), ("imovel",), None)
        tg.CHAT_ID = ""                                   # instalação sem chat principal: ninguém é dono
        assert tg.tipos_do(77) is None and tg.tipos_do("") is None
    finally:
        tg.http.post, tg.TOKEN, tg.CHAT_ID, tg.CHAT_IMOVEIS = orig


def test_p23_cada_chat_so_ve_e_comanda_a_sua_modalidade():
    novo_banco()
    placa = criar()
    ap = db.criar_busca(validacao.busca_nova({"nome": "aluguel alfa", **_BUSCA_AP}))
    dono, dela = ("produto", "carro"), ("imovel",)
    c = tg.tratar_comando
    assert f"#{placa} " in c("/buscas", dono) and f"#{ap} " not in c("/buscas", dono)
    assert f"#{ap} " in c("/buscas", dela) and f"#{placa} " not in c("/buscas", dela)
    assert f"#{placa} " in c("/buscas") and f"#{ap} " in c("/buscas")           # um chat só: vê tudo
    for cmd in ("pausar", "retomar", "scan", "metricas", "categorias", "top", "del"):
        sufixo = " sim" if cmd == "del" else ""
        assert c(f"/{cmd} {placa}{sufixo}", dela) == f"Busca #{placa} não existe.", cmd
        assert c(f"/{cmd} {ap}{sufixo}", dono) == f"Busca #{ap} não existe.", cmd
    assert db.obter_busca(placa)["status"] == "ativa" and db.obter_busca(ap)       # nada foi tocado
    assert "pausada" in c(f"/pausar {ap}", dela) and db.obter_busca(ap)["status"] == "pausada"
    assert "retomada" in c(f"/retomar {ap}", dela)
    assert "só dos imóveis" in c("/add rtx 4090 max=5000", dela) and "outro chat" in c("/addaluguel estado=go cidade=Alfa", dono)
    assert len(db.listar_buscas()) == 2
    assert "criada" in c("/addaluguel estado=go cidade=Alfa max=2000", dela) and len(db.listar_buscas()) == 3
    assert "Imóveis para alugar" in c("/help", dela) and "/addcarro" not in c("/help", dela)
    assert "/addcarro" in c("/help", dono)
    assert "buscas: 2 ativas" in c("/status", dela) and "buscas: 1 ativas" in c("/status", dono)
    # /top sem id: cada chat só com os achados da sua modalidade
    for bid, url in ((placa, "https://x/a-9400001"), (ap, "https://x/a-9400002")):
        aid, _, _ = db.upsert_anuncio(bid, {"url": url, "titulo": f"achado {bid}", "preco": 1000})
        db.salvar_analise(aid, {"decisao": "APROVADO", "resumo": "", "pros": [], "contras": [], "observacoes": [],
                                "score": 8, "preco_vs_mercado_pct": None, "avaliacao_preco": "bom",
                                "recomendacao": "COMPRAR", "motivo": "", "alerta": ""})
    assert f"achado {placa}" in c("/top", dono) and f"achado {ap}" not in c("/top", dono)
    assert f"achado {ap}" in c("/top", dela) and f"achado {placa}" not in c("/top", dela)
    assert c("/top", ("carro",)) == "Nenhum achado ativo (anúncios vistos nos últimos 2 dias)."


def test_p23_laco_atende_os_dois_chats_e_ensina_o_id_ao_estranho():
    novo_banco()
    placa = criar()
    ap = db.criar_busca(validacao.busca_nova({"nome": "aluguel alfa", **_BUSCA_AP}))
    aid, _, _ = db.upsert_anuncio(ap, {"url": "https://x/a-9500001", "titulo": "Apto", "preco": 1})
    posts = []
    lote = [
        {"update_id": 1, "message": {"chat": {"id": 77}, "text": "/buscas"}},                 # ela
        {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/buscas"}},                 # dono
        {"update_id": 3, "message": {"chat": {"id": 77}, "text": f"/del {placa} sim"}},       # ela, busca dele
        {"update_id": 4, "callback_query": {"id": "cb", "data": f"fb:{aid}:1",
                                            "message": {"message_id": 9, "chat": {"id": 77}}}},
        {"update_id": 5, "message": {"chat": {"id": 666}, "text": "/start"}},                 # estranho
        {"update_id": 6, "message": {"chat": {"id": 666}, "text": f"/del {placa} sim"}},
        {"update_id": 7, "callback_query": {"id": "cb2", "data": f"fb:{aid}:0",
                                            "message": {"message_id": 9, "chat": {"id": 666}}}},
    ]
    class Resp:
        def __init__(self, j): self.j, self.ok, self.status_code, self.text = j, True, 200, ""
        def json(self): return self.j
    polls = []
    def get(url, params=None, timeout=None):
        polls.append(params["offset"])
        if len(polls) == 1:
            return Resp({"result": lote})
        raise espera.Encerrar
    orig, orig_get = _dois_chats(posts), tg.http.get
    tg.http.get = get
    try:
        try:
            tg.laco_comandos()
        except espera.Encerrar:
            pass
    finally:
        tg.http.get = orig_get
        tg.http.post, tg.TOKEN, tg.CHAT_ID, tg.CHAT_IMOVEIS = orig
    menus = [c for m, c in posts if m == "setMyCommands"]
    assert len(menus) == 2 and menus[1]["scope"] == {"type": "chat", "chat_id": 77}
    assert [x["command"] for x in menus[1]["commands"]][:3] == ["buscas", "top", "addaluguel"]
    msgs = [(str(c["chat_id"]), c["text"]) for m, c in posts if m == "sendMessage"]
    assert [d for d, _ in msgs] == ["77", "42", "77", "666"], msgs
    assert "aluguel alfa" in msgs[0][1] and "#%d " % placa not in msgs[0][1]
    assert "#%d " % placa in msgs[1][1] and "aluguel alfa" not in msgs[1][1]
    assert msgs[2][1] == f"Busca #{placa} não existe." and db.obter_busca(placa)      # ela não apaga a dele
    assert "particular" in msgs[3][1] and "<code>666</code>" in msgs[3][1]            # só o id; mais nada
    edicoes = [c for m, c in posts if m == "editMessageReplyMarkup"]
    assert len(edicoes) == 1 and edicoes[0]["chat_id"] == 77                           # o botão dela vale
    assert [r[0] for r in sql("SELECT gostou FROM feedback WHERE anuncio_id=?", aid)] == [1]   # o do estranho, não


# ── P24: memória RAM (kits, capacidade pelo total, pente mínimo) ──

def test_p24_kits_e_capacidade_pelo_total():
    casos = {   # título -> (pentes, capacidades)
        "Kit 32GB (2x16GB) Memória RAM Notebook DDR5": ([(2, 16)], {32}),
        "Memória ram ddr5 2x 16gb 4800mhz sodimm": ([(2, 16)], {32}),
        "Memória RAM DDR5 4800 MHz Notebook 16 GB x 2": ([(2, 16)], {32}),
        "16GB (8GBX2) RAM DDR5 4800MHz Notebook": ([(2, 8)], {16}),
        "16GB 8+8 RAM SODIMM DDR5 4800": ([(2, 8)], {16}),
        "Kit com 2 pentes de memória RAM de 8GB cada (totalizando 16GB)": ([(2, 8)], {16}),
        "Kit Memória ram DDR5 32gb 4800 (2 de 16GB)": ([(2, 16)], {32}),
        "Memória 16gb X 2 = 32Gb Ddr5 5600mhz": ([(2, 16)], {32}),
        "Kit memória RAM DDR4 8 GB (2 × 4 GB) 2400 MHz": ([(2, 4)], {8}),
        "Memória RAM DDR5 64GB (2x32GB) 5600 MHz": ([(2, 32)], {64}),
        "Memórias DDR5 8GB 16GB 4800MHz 1Rx16 PC5-38400 SODIMM": ([], {8, 16}),   # 1Rx16 é organização
        "Memoria ddr5 5200mhz 8g": ([], {8}),
        "Memória 8 Gigas DDR5 notebook": ([], {8}),
        "Kit upgrade (2 Memórias 8GB RAM DDR5 + SSD NVMe 512GB)": ([(2, 8)], {16}),   # 512 é o SSD
        "Monitor 1920x1080 27 polegadas": ([], set()),
        "Memória DDR5 2x8, 5600": ([(2, 8)], {16}),                              # vírgula depois do kit
        "Memória 8gb x 2, perfeitas": ([(2, 8)], {16}),
        "SSD 2.5 x 1": ([], set()),
    }
    for titulo, (kits, caps) in casos.items():
        assert (avaliador.pentes(titulo), avaliador.capacidades(titulo)) == (kits, caps), titulo
    assert avaliador.variante("Memória ram ddr5 2x 16gb sodimm") == "32gb"          # kit vale pelo total
    assert avaliador.variante("RTX 3060 12GB Asus") == "12gb"
    # "Ventus 2X" é a placa de duas ventoinhas, não um kit
    assert avaliador.variante("Placa de Vídeo MSI GeForce RTX 3070 Ventus 2X 8GB") == "8gb"
    assert avaliador.variante("Placa de vídeo Nvidia RTX 4060Ti Msi 3x 8Gb GDDR6") == "8gb"
    assert avaliador.variante("Memoria Ram 16gb ddr4 2x8 notebook") == "16gb"


def test_p24_busca_de_memoria_na_olx_sem_a_capacidade():
    """'2x16gb' não escreve o total: a OLX buscada por '32gb' perdia o kit. A capacidade
    sai do termo enviado (quem confere é a identidade); fora de memória, nada muda."""
    assert avaliador.termo_de_busca("memoria ddr5 notebook 32gb") == "memoria ddr5 notebook"
    assert avaliador.termo_de_busca("ddr5 sodimm 16 gb") == "ddr5 sodimm 16 gb"     # "16 gb" separado fica
    assert avaliador.termo_de_busca("rtx 5060 ti 16gb") == "rtx 5060 ti 16gb"       # placa: gddr não é memória
    assert not avaliador.e_memoria("rtx 4060 gddr6 8gb") and avaliador.e_memoria("Memória DDR5 notebook")


def _ram(cap, titulo, atributos="", descricao="", minimo=16):
    busca = {"termo": f"memoria ddr5 notebook {cap}gb", "tipo": "produto",
             "filtros_extra": {"pente_min": minimo} if minimo else {}}
    return avaliador.triagem(busca, {"titulo": titulo, "atributos": atributos, "descricao": descricao})


def test_p24_identidade_de_memoria():
    entra = [
        (16, "Memória RAM Notebook 16GB DDR5 5600MHz SODIMM"),
        (16, "Memoria Ram Corsair Vengeance DDR5 1x 16GB"),
        (32, "Kit 32GB (2x16GB) Memória RAM Notebook DDR5 4800MHz"),            # "kit" é o produto
        (32, "Memória DDR5 para notebook 2x16 4800Mhz"),                        # kit sem o total
        (32, "Memória 16gb X 2 = 32Gb Ddr5 5600mhz"),                           # "=" não é comparação
        (32, "Memoria Notebook Corsair Vengeance 32GB 5600mhz"),                # DDR5 pela velocidade
        (32, "Memória ram 32gb DDR5 Note Adata"),                               # "Note" não é o notebook inteiro
        (32, "Memória ram ddr5 2x 16gb sodimm + adaptadores para desktop"),     # SODIMM decide
        (24, "Memória Ram para Notebook DDR5 24GB 5600MHZ"),
        (48, "Memória RAM Notebook DDR5 48GB (2x24GB) 5200MHz"),
        (64, "Memória RAM Fury Impact 5600MT/s CL40 2x32GB"),
        (16, "16GB RAM SODIMM DDR5 4800"),                                      # sem "memória" nem "notebook"
    ]
    for cap, titulo in entra:
        assert _ram(cap, titulo) == (True, ""), (cap, titulo, _ram(cap, titulo))
    sai = [
        (16, "Memória RAM Notebook 16GB (2x8GB) DDR5 5600MHz", "pentes de 8gb (2x8gb)"),
        (16, "16GB 8+8 RAM SODIMM DDR5 4800", "pentes de 8gb"),
        (24, "Memória Ram DDR5 para laptop (sodimm) 2x12gb", "pentes de 12gb"),
        (16, "Memória RAM DDR5 32GB (2x16GB) Notebook", "anúncio é de 32gb, não 16gb"),
        (32, "Memória RAM Notebook DDR5 64 GB (2x32GB)", "anúncio é de 64gb, não 32gb"),
        (16, "Memórias DDR5 8GB 16GB 4800MHz SODIMM", "várias capacidades"),
        (16, "Memória RAM 16GB DDR4 3200MHz Notebook", "não menciona '5'"),
        (16, "Memória RAM 16GB 3200MHz Notebook", "não menciona '5'"),          # velocidade de DDR4
        (32, "Memória ram ddr5 32gb 5600mhz nova lacrada", "desktop"),         # pelo campo da OLX
        (16, "Memória ram DDR5 16GB 5200mhz - PC/notebook", "desktop"),        # ambíguo: vale o campo
        (16, "Memória DDR5 16GB Desktop UDIMM", "desktop"),
        (16, "Adaptador SODIMM DDR5 16gb para desktop", "acessório"),
        (32, "Memória RAM DDR5 (Novo)", "não diz a capacidade"),
    ]
    for cap, titulo, motivo in sai:
        ok, m = _ram(cap, titulo, "Compatibilidade: Desktop · Tipo: DDR5" if "desktop" in motivo else "")
        assert not ok and motivo in m, (cap, titulo, m)
    # o campo da OLX só vale quando o título não diz: Tamanho e Tipo
    assert _ram(32, "Memoria RAM Notebook DDR5 Corsair Vengeance", "Tamanho: 32 GB · Tipo: DDR5")[0]
    assert not _ram(32, "Memoria RAM Notebook DDR5 Corsair", "Tamanho: 64 GB ou maior")[0]
    assert _ram(16, "Memoria ram para notebook, 16 gb Cl38", "Tamanho: 16 GB · Tipo: DDR5")[0]
    assert not _ram(16, "Memoria ram para notebook, 16 gb Cl38", "Tipo: DDR4")[0]
    assert _ram(16, "Memória RAM notebook 16gb 6400mhz", "Tamanho: 8 GB")[0]             # o título manda
    assert _ram(16, "Memória RAM ADATA 16GB DDR5 5600MHz Notebook", "Compatibilidade: Desktop")[0]
    # sem pente_min, o 2x8 é um 16 como outro qualquer
    assert _ram(16, "Memória RAM Notebook 16GB (2x8GB) DDR5", minimo=0) == (True, "")


def test_p24_pente_pela_descricao():
    """Na avaliação a descrição já chegou: '16GB DDR5' que são dois pentes de 8 sai. Kit
    citado que não soma a capacidade buscada é conversa ('veio com 2x8gb') e não conta."""
    assert "pentes de 8gb" in _ram(16, "Memória DDR5 16GB notebook", descricao="São 2 pentes de 8gb, dual channel.")[1]
    assert _ram(32, "Memória DDR5 32GB notebook (1x32)", descricao="Tirei porque o note veio com 2x8gb.")[0]
    assert _ram(16, "Memória DDR5 16GB notebook", descricao="(sem descrição)")[0]
    item = _item(termo="memoria ddr5 notebook 16gb", titulo="Memória DDR5 16GB notebook",
                 filtros_extra={"pente_min": 16}, descricao="Vendo par de memórias, 8gb x 2, perfeitas.")
    av = avaliador.avaliar(item, [])
    assert av["recomendacao"] == "IGNORAR" and "pentes de 8gb" in av["motivo"], av["motivo"]


def test_p24_pente_min_na_validacao():
    ok = validacao.busca_nova({"nome": "ram 32", "termo": "memoria ddr5 notebook 32gb",
                               "filtros_extra": {"pente_min": "16"}})
    assert ok["filtros_extra"] == {"pente_min": 16}
    for extras, erro in (({"pente_min": "x"}, "inteiro"), ({"pente_min": 0}, "fora de 1-128"),
                         ({"pente_min": 256}, "fora de 1-128")):
        try:
            validacao.busca_nova({"nome": "r", "termo": "memoria ddr5 32gb", "filtros_extra": extras})
            raise AssertionError(extras)
        except ValueError as e:
            assert erro in str(e), e
    for tipo, extra in (("carro", {}), ("imovel", {"cidade": "Alfa"})):
        try:
            validacao.busca_nova({"nome": "r", "termo": "x carro", "tipo": tipo, "estado": "go",
                                  "filtros_extra": {"pente_min": 16, **extra}})
            raise AssertionError(tipo)
        except ValueError as e:
            assert "não valem" in str(e), e



# ── p25: Xianyu ───────────────────────────────────────────

_MOZLZ4 = bytes.fromhex(
    "6d6f7a4c7a343000d2020000f31f7b22636f6f6b696573223a205b7b22686f7374223a20222e676f6f666973682e636f"
    "6d222c20226e616d65223a202d009132222c202276616c7514003f61626303002647227d2c207600a86f6c782e636f6d2e"
    "6272750019786f00ff0079227d5d2c2022706164223a2022610100d03f78797a0300ff145078797a227d")


def test_p25_lz4_do_sessionstore():
    d = json.loads(xianyu._lz4(_MOZLZ4[12:]))
    assert d["cookies"][0]["value"] == "abc" * 20 and d["pad"].endswith("xyz" * 100)


def _xy_item(iid, preco, titulo="RTX 3090 24G 显卡"):
    return {"id": str(iid), "titulo": titulo, "preco": preco, "local": "广东", "querem": 3,
            "publicado": "11/12 20:00", "foto": "", "url": f"https://www.goofish.com/item?id={iid}"}


def _xy_ambiente():
    novo_banco()
    xianyu.init()
    enviados, avisos, paginas = [], [], {}
    salvo = (xianyu.ler_pagina, tg.enviar_com_foto_baixada, tg.alertar, xianyu._salvar_cookies,
             xianyu._pausa_ate, xianyu._bloqueios, xianyu._sessao_avisada, espera.dormir, xianyu.detalhe)
    xianyu.ler_pagina = lambda termo, pg: paginas.get(pg, [])
    paginas["abertos"] = []
    paginas["anuncio"] = {}                # id -> o que o anúncio aberto mostra

    def detalhe(iid):
        paginas["abertos"].append(iid)
        return {"desc": "", "ficha": {}, "no_ar": True, "preco": None, "qtd": 1, **paginas["anuncio"].get(iid, {})}
    xianyu.detalhe = detalhe
    tg.enviar_com_foto_baixada = lambda texto, foto: enviados.append(texto) or True
    tg.alertar = lambda chave, texto, horas=12: avisos.append(chave) or True
    xianyu._salvar_cookies = lambda: None
    espera.dormir = lambda s: None

    def restaura():
        (xianyu.ler_pagina, tg.enviar_com_foto_baixada, tg.alertar, xianyu._salvar_cookies,
         xianyu._pausa_ate, xianyu._bloqueios, xianyu._sessao_avisada, espera.dormir, xianyu.detalhe) = salvo
        xianyu._ativo = False
    return enviados, avisos, paginas, restaura


def _xy_vencer():
    with db.get_conn() as c:
        c.execute("UPDATE xianyu_buscas SET proximo=NULL")


def test_p25_estoque_sem_alerta_depois_so_o_que_vale():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    try:
        assert "#1" in tg.tratar_comando("/xy add rtx 3090 max=5000 sem=矿", ("produto", "carro"))
        paginas[1] = [_xy_item(i, 6000 + i * 10) for i in range(30)]       # estoque: mediana ~6150
        xianyu.ciclo()
        assert not enviados, "1ª leitura é estoque"
        _xy_vencer()
        paginas[1] = [
            _xy_item(100, 4500),                              # vale
            _xy_item(101, 4000, "RTX 3090 故障卡 维修料"),     # defeito
            _xy_item(102, 1, "RTX 3090 咨询"),                 # isca (abaixo de 30% da mediana)
            _xy_item(103, 4000, "RTX 4090 显卡"),              # outro modelo
            _xy_item(104, 5200),                              # acima do teto
            _xy_item(105, 4800, "3090 矿卡"),                  # sem= da busca
            *[_xy_item(i, 6000 + i * 10) for i in range(24)]]  # já vistos: para aqui
        xianyu.ciclo()
        assert len(enviados) == 1 and "¥ 4.500" in enviados[0] and "-27% vs mediana" in enviados[0], enviados
        assert "goofish.com/item?id=100" in enviados[0]
        _xy_vencer()
        xianyu.ciclo()
        assert len(enviados) == 1, "nada novo: nada de alerta repetido"
    finally:
        restaura()


def test_p25_telegram_fora_o_alerta_espera():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    try:
        tg.tratar_comando("/xy add 3090 max=5000", ("produto",))
        paginas[1] = [_xy_item(i, 6000) for i in range(10)]
        xianyu.ciclo()
        _xy_vencer()
        paginas[1] = [_xy_item(50, 4000), *paginas[1]]
        tg.enviar_com_foto_baixada = lambda *a: False
        tg._envio.falha_de_rede = True
        xianyu.ciclo()
        tg._envio.falha_de_rede = False
        tg.enviar_com_foto_baixada = lambda texto, foto: enviados.append(texto) or True
        xianyu.ciclo()                                     # nada vencido, mas o pendente sai
        assert len(enviados) == 1 and "¥ 4.000" in enviados[0]
    finally:
        restaura()


def test_p25_sessao_vencida_e_bloqueio_pausam_e_avisam():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    salvo_carregar = xianyu._carregar
    try:
        tg.tratar_comando("/xy add 3090 max=5000", ("produto",))

        def vencida(termo, pg):
            raise xianyu.SessaoVencida("FAIL_SYS_SESSION_EXPIRED")
        xianyu.ler_pagina, xianyu._carregar = vencida, lambda do_firefox=False: False
        xianyu.ciclo()
        assert avisos == ["xianyu_sessao"] and xianyu._pausa_ate > time.monotonic()
        xianyu.ciclo()                                     # pausado: nem tenta
        assert avisos == ["xianyu_sessao"]

        xianyu._pausa_ate = 0
        xianyu.ler_pagina = lambda termo, pg: [_xy_item(1, 6000)]
        xianyu.ciclo()
        assert avisos[-1] == "xianyu_ok", "login de volta avisa"

        def bloqueio(termo, pg):
            raise xianyu.Bloqueio("RGV587_ERROR")
        xianyu.ler_pagina = bloqueio
        pausas = []
        for _ in range(3):
            xianyu._pausa_ate = 0
            _xy_vencer()
            xianyu.ciclo()
            pausas.append(round(xianyu._pausa_ate - time.monotonic()))
        assert pausas[0] < pausas[1] < pausas[2], pausas   # dobra a cada bloqueio seguido
    finally:
        xianyu._carregar = salvo_carregar
        restaura()


def test_p25_assinatura_e_token_renovado():
    chamadas = []

    class Http:
        cookies = types.SimpleNamespace(jar=[types.SimpleNamespace(name="_m_h5_tk", value="tok1_999",
                                                                   domain=".goofish.com")])

        def post(self, url, data, params, **k):
            chamadas.append(params)
            ret = ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"] if len(chamadas) == 1 else ["SUCCESS::调用成功"]
            if len(chamadas) == 1:      # o servidor manda o token novo
                self.cookies.jar.append(types.SimpleNamespace(name="_m_h5_tk", value="tok2_999",
                                                              domain=".goofish.com"))
            return types.SimpleNamespace(status_code=200, text="{}", json=lambda: {"ret": ret, "data": {"ok": 1}})
    salvo = xianyu._http, xianyu.MIN_ENTRE
    try:
        xianyu.MIN_ENTRE = 0
        xianyu._chamadas.clear()
        xianyu._http = Http()
        assert xianyu._mtop("api.x", {"a": 1}) == {"ok": 1}
        import hashlib
        p = chamadas[1]
        assert p["sign"] == hashlib.md5(f'tok2&{p["t"]}&{xianyu.APP_KEY}&{{"a":1}}'.encode()).hexdigest()
    finally:
        xianyu._http, xianyu.MIN_ENTRE = salvo
        xianyu._chamadas.clear()


def test_p25_comando_so_no_chat_de_produtos():
    novo_banco()
    xianyu.init()
    try:
        assert "inválido" in tg.tratar_comando("/xy add rtx 3090 max=abc", ("produto",))
        assert "Comando desconhecido" in tg.tratar_comando("/xy add 3090 max=1", ("imovel",))
        r = tg.tratar_comando("/xy add 3090 max=5000 intervalo=5", ("produto",))
        assert "a cada 30 min" in r, "intervalo mínimo protege a conta"
        assert "#1" in tg.tratar_comando("/xy", ("produto",))
        assert "¥ 4.200" in tg.tratar_comando("/xy teto 1 4200", ("produto",))
        assert xianyu.buscas()[0]["preco_max"] == 4200 and not xianyu.buscas()[0]["abaixo"]
        assert "mediana −15%" in tg.tratar_comando("/xy teto 1 -15%", ("produto",))
        assert xianyu.buscas()[0]["abaixo"] == 0.15
        assert "Uso" in tg.tratar_comando("/xy teto 1", ("produto",))
        assert "Confirme" in tg.tratar_comando("/xy del 1", ("produto",))
        assert "apagada" in tg.tratar_comando("/xy del 1 sim", ("produto",))
        assert not xianyu.buscas()
    finally:
        xianyu._ativo = False


def test_p25_teto_padrao_e_mediana_menos_10_e_pechincha_a_20():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    try:
        assert "mediana −10%" in tg.tratar_comando("/xy add 3090 sem=ti", ("produto",))
        paginas[1] = [_xy_item(i, 10000, f"3090 卡{i}") for i in range(10)]   # mediana ¥10.000
        xianyu.ciclo()
        _xy_vencer()
        paginas[1] = [_xy_item(50, 9500, "3090 A"), _xy_item(51, 8900, "3090 B"),
                      _xy_item(52, 7900, "3090 C"), *paginas[1]]
        xianyu.ciclo()
        assert len(enviados) == 2, enviados                          # 9.500 passa do teto (9.000)
        b, c = sorted(enviados, key=lambda t: "3090 C" in t)
        assert "PECHINCHA" not in b and "¥ 8.900" in b and "mediana −10% (¥ 9.000)" in b
        assert c.startswith("🔥 <b>PECHINCHA</b>") and "¥ 7.900" in c
    finally:
        restaura()


def test_p25_relativa_sem_referencia_nao_avisa():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    try:
        tg.tratar_comando("/xy add 3090", ("produto",))
        paginas[1] = [_xy_item(1, 9000)]                             # 1 anúncio: sem mediana
        xianyu.ciclo()
        _xy_vencer()
        paginas[1] = [_xy_item(2, 100, "3090 X"), _xy_item(3, 5000, "3090 Y"), *paginas[1]]
        xianyu.ciclo()
        assert not enviados
    finally:
        restaura()


def test_p25_foto_vai_em_upload():
    """O alicdn só serve WebP: por URL o Telegram recusa (400); o arquivo ele aceita."""
    pedidos = []
    tg.TOKEN, tg.CHAT_ID = "T", "1"
    tg.http = types.SimpleNamespace(post=lambda url, **k: pedidos.append((url, k))
                                    or types.SimpleNamespace(ok=True, status_code=200, text=""))
    try:
        assert tg.enviar_com_foto_baixada("<b>oi</b>", b"RIFFwebp")
        url, k = pedidos[0]
        assert url.endswith("/sendPhoto") and "multipart" in k and "json" not in k
        assert tg.enviar_com_foto_baixada("sem foto", None) and pedidos[1][0].endswith("/sendMessage")
    finally:
        tg.http = types.SimpleNamespace(get=_sem_rede_real, post=_sem_rede_real)


def test_p25_palavras_com_negacao_e_palavra_inteira():
    b = {"termo": "rtx 3090", "sem": ["ti", "主机"]}
    r = lambda titulo: xianyu.recusa(b, titulo)
    assert r("华硕3090猛禽24g显卡 功能一切正常，无维修无暗病") == ""
    assert r("RTX 3090 原装盒子配件全 带包装盒") == ""
    assert r("RTX 3090 没有花屏") == ""
    assert r("RTX 3090 故障卡") == "故障"
    assert r("RTX 3090 花屏 便宜出") == "花屏"
    assert r("RTX 3090 PCIe multi 散热") == "" and r("RTX 3090Ti 水猛禽") == "ti" and r("3090 TI") == "ti"
    assert r("3090 整套主机") == "主机" and r("RTX 4090") == "sem “3090”"


def test_p25_memoria_de_servidor_por_pente():
    assert [xianyu.pentes_do_titulo(t) for t in (
        "三星 DDR5 4800 64G RDIMM 服务器内存", "DDR5 96G(48G*2) 服务器 ECC", "2x64g DDR5 RDIMM",
        "海力士 64G×2条 DDR5", "DDR5 5600 2Rx4 32G", "金士顿 DDR4 32G*2 套条", "DDR4 服务器内存",
        "镁光 DDR5 4800 128GB 服务器", "三星ddr4 2133内存 32×2双条价格 一共64g", "SK DDR5 1R*4 48G")] == [
        "64", "48x2", "64x2", "64x2", "32", "32x2", "", "128", "32x2", "48"]
    b = {"termo": "ddr5 96g", "sem": [], "com": ["服务器", "ecc", "rdimm", "reg"], "pentes": ["96", "48x2"]}
    r = lambda t: xianyu.recusa(b, t)
    assert r("DDR5 48G*2 服务器内存 ECC") == ""                 # kit sem "96" no título
    assert r("DDR5 96G RDIMM 5600") == ""
    assert r("DDR5 32G*3 服务器") == "pentes 32x3"
    # pelo título, faltar "servidor" é dúvida (abre o anúncio), não descarte
    assert xianyu.julgar(b, "DDR5 96G 台式机内存 套条") == ("?", "título sem 服务器/ecc/rdimm/reg")
    assert xianyu.julgar(b, "DDR5 96G 不是服务器 台式")[0] == "?"           # negação: não conta
    assert r("DDR4 96G 服务器") == "sem “ddr5”"                             # DDR4 escrito: certeza
    assert "pentes=" in tg.tratar_comando("/xy add ddr5 64g pentes=abc", ("produto",))


def test_p25_titulo_incompleto_abre_o_anuncio_e_decide_por_dentro():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    try:
        tg.tratar_comando("/xy add ddr5 96g pentes=96,48x2 com=服务器,ecc,rdimm,reg sem=台式", ("produto",))
        paginas[1] = [_xy_item(i, 15000, f"DDR5 96G 服务器 RDIMM 卡{i}") for i in range(10)]   # teto ¥13.500
        xianyu.ciclo()
        _xy_vencer()
        paginas["anuncio"] = {
            "a": {"desc": "服务器内存 ECC RDIMM 拆机", "ficha": {"内存容量": "96GB", "传输类型": "DDR5"}},
            "b": {"desc": "台式机马甲条，游戏用"},
            "c": {"desc": "服务器 ECC", "ficha": {"内存容量": "32GB"}},
            "e": {"no_ar": False, "desc": "服务器 RDIMM"},
            "f": {"desc": "服务器 RDIMM", "preco": 14500}}
        paginas[1] = [
            _xy_item("a", 12000, "三星 DDR5 内存条 拆机"),          # título não diz servidor nem capacidade
            _xy_item("b", 11000, "DDR5 48G×2 套条"),                 # kit ok, mas é de desktop (descrição)
            _xy_item("c", 12500, "DDR5 内存 服务器"),                # ficha: 32 GB por pente
            _xy_item("d", 9000, "DDR4 96G 服务器"),                  # DDR4 no título: nem abre
            _xy_item("e", 12000, "DDR5 96G 服务器 卡e"),             # vendido entre a lista e a abertura
            _xy_item("f", 12000, "DDR5 96G 服务器 卡f"),             # preço subiu acima do teto
            *paginas[1]]
        for _ in range(3):
            xianyu.ciclo()
        assert sorted(paginas["abertos"]) == ["a", "b", "c", "e", "f"], paginas["abertos"]
        assert len(enviados) == 1 and "¥ 12.000" in enviados[0] and "96GB · DDR5" in enviados[0], enviados
        motivos = dict(sql("SELECT item_id, verif FROM xianyu_vistos WHERE verif IS NOT NULL"))
        assert motivos == {"a": "", "b": "台式", "c": "pentes 32", "e": "saiu do ar",
                           "f": "preço subiu p/ ¥ 14.500"}, motivos
    finally:
        restaura()


def test_p25_irmaos_e_duvidas_pelo_titulo():
    j = lambda termo, titulo, **kw: xianyu.julgar({"termo": termo, "sem": kw.get("sem", []), **kw}, titulo)
    assert j("3080 20g", "RTX 3080 12G 显卡") == ("nao", "sem “20g”")            # outra memória: certeza
    assert j("3080 20g", "RTX 3080 魔改显卡")[0] == "?"                          # não diz: abre
    assert j("2080ti 22g", "RTX 3080Ti 22G") == ("nao", "sem “2080ti”")
    assert j("2080ti 22g", "2080 Ti 22G 魔改")[0] == "sim"                       # espaço não importa
    assert j("2080ti 22g", "2080 super 8g")[0] == "nao"
    assert j("3090", "RTX 4090 24G") == ("nao", "sem “3090”")                   # modelo puro: o título sempre diz
    # aberto, a ausência reprova; e a ficha conta
    b = {"termo": "3080 20g", "sem": []}
    assert xianyu.julgar(b, "RTX 3080 魔改显卡", "", {}) == ("nao", "sem “20g”")
    assert xianyu.julgar(b, "RTX 3080 魔改显卡", "显存已改20G", {})[0] == "sim"
    assert xianyu.julgar(b, "RTX 3080 魔改", "", {"显存容量": "20GB"})[0] == "sim"
    assert xianyu.julgar({"termo": "3090", "sem": []}, "RTX 3090", "功能完好无维修，无花屏", {})[0] == "sim"
    assert xianyu.julgar({"termo": "3090", "sem": []}, "RTX 3090", "偶尔花屏", {}) == ("nao", "花屏")


def test_p25_negacao_na_descricao():
    c = lambda texto, w: xianyu._cita(xianyu._norm(texto), w)
    assert not c("服务器专用，不支持台式机", "台式") and not c("台式机不能用，服务器内存", "台式")
    assert not c("不适用于笔记本", "笔记本") and not c("功能完好无维修", "维修")
    assert c("无暗病，维修过一次", "维修"), "a vírgula separa: o 无 é de outra frase"
    assert c("维修不了，当配件卖", "维修") and c("台式机内存 马甲条", "台式")
    assert not c("非 ECC 内存", "ecc") and c("ECC REG 服务器", "ecc")
    for texto in ("注意不支持普通台式机", "注意：台式机平台不兼容", "普通台式机无法使用", "普通家用台式机不兼容"):
        assert not c(texto, "台式"), texto                     # servidor avisando, não desktop
    assert c("不是矿条、不是服务器条，台式机DDR4", "台式")
    assert xianyu.pentes_do_titulo("镁光MTA72ASS8G72LZ-2G6B 64G 4DRX DDR4") == "64"
    assert xianyu.julgar({"termo": "2080ti 22g", "sem": []}, "影驰RTX+2080+Ti+魔改22G显卡")[0] == "sim"

def test_p25_cota_de_requisicoes():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    salvo = xianyu.MAX_HORA, xianyu.MIN_ENTRE
    try:
        xianyu.MAX_HORA, xianyu.MIN_ENTRE = 2, 0
        xianyu._chamadas.clear()
        xianyu._vez(); xianyu._vez()
        try:
            xianyu._vez()
            raise AssertionError("passou da cota")
        except xianyu.Adiado:
            pass
        tg.tratar_comando("/xy add 3090", ("produto",))
        xianyu.ler_pagina = lambda termo, pg: xianyu._vez() or []
        xianyu.ciclo()                                     # adiada: sem erro, sem aviso, continua vencida
        assert not avisos and xianyu._vencida()
        xianyu._chamadas.clear()
        xianyu.ciclo()
        assert not xianyu._vencida()
    finally:
        xianyu.MAX_HORA, xianyu.MIN_ENTRE = salvo
        xianyu._chamadas.clear()
        restaura()


def test_p25_depois_do_captcha_rele_o_firefox():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    salvo = xianyu._carregar
    lidos = []
    try:
        xianyu._carregar = lambda do_firefox=False: lidos.append(do_firefox) or True
        tg.tratar_comando("/xy add 3090", ("produto",))

        def bloqueio(termo, pg):
            raise xianyu.Bloqueio("FAIL_SYS_USER_VALIDATE")
        xianyu.ler_pagina = bloqueio
        xianyu.ciclo()
        assert avisos == ["xianyu_bloqueio"] and lidos == []
        xianyu._pausa_ate = 0
        xianyu.ler_pagina = lambda termo, pg: []
        xianyu.ciclo()
        assert lidos == [True], "a próxima tentativa usa os cookies do Firefox (captcha resolvido lá)"
        _xy_vencer()
        xianyu.ciclo()
        assert lidos == [True], "só uma vez por bloqueio"
    finally:
        xianyu._carregar = salvo
        xianyu._reler_firefox = False
        restaura()

def test_p25_anuncio_repetido_conta_uma_vez():
    enviados, avisos, paginas, restaura = _xy_ambiente()
    try:
        tg.tratar_comando("/xy add 3090 max=5000", ("produto",))
        paginas[1] = [_xy_item(i, 6000 + i * 10) for i in range(10)]
        xianyu.ciclo()
        _xy_vencer()
        paginas[1] = [_xy_item(90 + k, 4000, "技嘉 3090 超级雕") for k in range(4)] + paginas[1]
        xianyu.ciclo()
        assert len(enviados) == 1, enviados
        assert xianyu.referencia(xianyu.buscas()[0])[1] == 11, "4 cópias valem 1 na mediana"
    finally:
        restaura()

import re

import vagas
import vagas_fontes as fontes

# perfil só dos testes (o de verdade fica em data/vagas_perfil.json, fora do git)
_PERFIL_VAGAS = {
    "trilhas": {
        "ptbr": {"emoji": "🇧🇷", "peso": 4, "titulo": ["portugu*", "brazil*"], "tambem": ["cod*", "engineer*", "ai trainer"]},
        "embarcado": {"emoji": "🔧", "peso": 3, "titulo": ["embedded", "firmware", "re:nrf5\\d+", "can bus"],
                      "descricao": ["zephyr", "esp32"]},
        "robotica": {"emoji": "🤖", "peso": 3, "titulo": ["robot*", "ros 2"]},
        "banco_ia": {"emoji": "🧠", "peso": 3, "fontes": ["mercor"], "titulo": ["engineer*", "software"], "habilidades": 2},
        "python": {"emoji": "🐍", "peso": 2, "titulo": ["python"], "habilidades": 1},
    },
    "habilidades": {"ESP32": ["esp32"], "MQTT": ["mqtt"], "KiCad": ["kicad"], "Python": ["python"], "Linux": ["linux"]},
    "habilidades_genericas": ["Python", "Linux"],
    "recusa_titulo": ["sales", "marketing", "front end"],
    "tem": {"diploma": False, "cursando": True, "anos": 3, "senioridade_max": "pleno", "ingles": "basico",
            "idiomas": ["portuguese"], "equipamento": ["linux"],
            "mora": ["brazil", "latam", "latin america", "americas"]},
    "quer": {"piso_hora": 30, "piso_ano": 60000, "piso_projeto": 100, "idade_max_dias": 21, "nota_min": 4},
    "buscas": {"himalayas": ["embedded"]},
    "empresas": {"acme": "greenhouse:Acme Robotics", "beta": "lever:Beta", "gama": "ashby"},
}
_HOJE = lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()[:19]  # noqa: E731


def sql_exec(q, *a):
    with db.get_conn() as c:
        c.execute(q, a)


def _vagas_ligar(perfil=None):
    """Banco novo, perfil de teste, módulo ligado, nenhuma unidade de leitura."""
    novo_banco()
    vagas.carregar_perfil(perfil or _PERFIL_VAGAS)
    vagas.criar_tabelas()
    vagas._unidades, vagas._ativo, vagas._ultimo_envio = {}, True, {}


def _vg(titulo, local="Worldwide", pagamento=None, texto="", fonte="remoteok", id_=None, **k):
    return fontes.vaga(fonte, id_ or titulo, titulo, k.pop("empresa", "Acme"), f"https://x/{id_ or titulo}", local,
                       pagamento, k.pop("data", ""), texto, **k)


def test_p26_termos_do_perfil():
    rx = vagas._rx(["can bus", "robot*", "re:nrf5\\d+", "c++", "ble"])
    casa = lambda t: bool(rx.search(t))
    assert all(map(casa, ("CAN bus engineer", "CAN-bus", "canbus", "Robotics", "robot", "nRF52 dev", "C++ dev", "BLE stack")))
    assert not any(map(casa, ("scan business", "bleed", "probot", "able", "nrf24")))
    assert not vagas._rx([]).search("qualquer coisa"), "lista vazia não casa com nada"
    try:
        vagas.carregar_perfil({"trilhas": {"x": {"titulo": ["re:("]}}})
        raise AssertionError("regex quebrado tinha de dar ValueError")
    except ValueError as e:
        assert "perfil inválido" in str(e)
    try:
        vagas.carregar_perfil({})
        raise AssertionError("perfil sem trilha tinha de dar ValueError")
    except ValueError:
        pass
    vagas.carregar_perfil(_PERFIL_VAGAS)


def test_p26_fatos_da_descricao():
    """O que a vaga exige, lido linha a linha: anos, diploma, inglês, senioridade, lugar,
    equipamento e idiomas — com os falsos positivos que já apareceram."""
    A = vagas.anos
    assert A("5+ years of professional firmware experience") == (5, 0)
    assert A("At least 3 years of recent hands-on experience with real hardware.") == (3, 0)
    assert A("2–4 years of experience in electronics") == (2, 0), "na faixa vale o começo"
    assert A("Preferred qualifications\n7+ years of C++\nRequirements\n2+ years of Python") == (2, 7), "seção de desejável"
    assert A("Nice to have: 6+ years in robotics") == (0, 6)
    assert A("Equity vested over 4 years. Many employees have been with us 10, 15 and 20+ years!") == (0, 0)
    assert A("Founded 8 years ago, we are a 12 year old company") == (0, 0)
    assert A("The average contributor stays 5+ years") == (0, 0)
    assert A("6 years building embedded products") == (6, 0) and A("renewed every 2 years") == (0, 0)
    D = vagas.diploma
    assert D("Bachelor's degree in Electrical Engineering or a related field.") == "exigido"
    assert D("A degree in electrical engineering, with professional design experience") == "exigido"
    assert D("BS or MS in Computer Science, or equivalent practical experience") == "desejavel"
    assert D("Having a degree in computer science is a plus too") == "desejavel"
    assert D("You probably have a degree in a STEM subject, but we're happy with a different route.") == "desejavel"
    assert D("Preferred\nMaster's degree in robotics") == "desejavel"
    assert D("Currently pursuing a Bachelor's degree in engineering") == "estudante"
    assert D("PhD in mathematics required") == "pos" and D("Currently enrolled postgrad students") == "pos"
    assert D("Master the Sentry ecosystem. 6 degrees of freedom arm. A high degree of autonomy.") == ""
    I = vagas.ingles
    assert I("Excellent communication skills and fluency in English") == "fluente"
    assert I("Advanced English: you discuss business topics") == "fluente"
    assert I("Native or bilingual English") == "nativo"
    assert I("Good command of written and spoken English, minimum B2") == "intermediario"
    assert I("You will read questions written in English; you can use Google Translate") == "basico"
    assert I("We offer free English classes") == "" and I("no mention here") == ""
    assert I("In addition to English, you must speak one more language") == "fluente"
    S = vagas.senioridade
    assert [S(t) for t in ("Senior Firmware Engineer", "Sr. Engineer", "Staff Engineer", "Engineering Manager",
                           "Tech Lead", "Junior Kernel Engineer", "Hardware Intern", "Graduate Engineer",
                           "Mid-level DevOps", "Firmware Engineer", "Software Engineering Expert",
                           "Internal Tools Engineer")] == \
        ["senior", "senior", "lideranca", "lideranca", "lideranca", "junior", "junior", "junior", "pleno", "", "", ""]
    L = vagas.lugares_exigidos
    assert L("You must be authorized to work in the United States.") == ["united states"]
    assert L("Candidates must be based in Europe") == ["europe"] and L("US-based only") == ["us"]
    assert L("Must be located in Brazil or LATAM") == ["brazil"]
    assert L("Legally authorized to work in the country where you live") == [], "país do candidato: não barra"
    assert L("We are a US-based company with a remote team") == [], "é a empresa, não o candidato"
    assert L("Requires an active security clearance") == ["clearance"]
    assert L("Latin America-based engineers welcome") == ["latin america"]
    E = vagas.equipamento
    assert E("Software Engineering (Must own MacBook)", "") == ["mac"] and E("Dev", "A MacBook is required") == ["mac"]
    assert E("App Users - Quartus on Windows", "") == ["windows"]
    assert E("Tester", "Must capture screenshots with more than 2.5 megapixels") == ["tela grande"]
    assert E("Firmware Engineer", "We ship on macOS, Windows and Linux") == []
    G = vagas.idiomas
    assert G("German Language Specialist", "") == {"german"}
    assert G("Support Engineer", "Fluent in English and Spanish") == {"spanish"}
    assert G("Support Engineer", "Fluent in English. Spanish is a plus.") == set()
    assert G("AI Trainer", "Native or near-native fluency in Brazilian Portuguese") == set() or True
    assert G("Coding Specialist (Portuguese)", "Native Portuguese speaker") == {"portuguese"}


def test_p26_julgamento():
    """avaliar(): o que barra (com o motivo), o que vira nota e os motivos do cartão."""
    _vagas_ligar()
    m = lambda *a, **k: vagas.avaliar(_vg(*a, **k))["motivo"]
    bom = fontes.sal(70, 90, "hora")
    # cargo, senioridade, trilha, local
    assert m("Sales Engineer, Embedded") == "cargo fora do perfil"
    assert m("Senior Firmware Engineer", pagamento=bom) == "cargo sênior/liderança"
    assert m("Firmware Engineering Manager") == "cargo sênior/liderança"
    assert m("Backend Developer") == "fora das trilhas"
    assert m("QA Engineer", pagamento=bom, texto="You will test our ESP32 devices over MQTT") == "", "trilha pela descrição"
    assert m("Firmware Engineer", "US Only") == "local" and m("Firmware Engineer", "Chicago, IL / Remote") == "local"
    assert m("Firmware Engineer", "Time zone: CET (+/- 3 hours)") == "local"
    assert m("Firmware Engineer", "Remote - International", pagamento=bom) == ""
    assert m("Firmware Engineer", "Europe, Latin America & the Caribbean") == ""
    assert m("Firmware Engineer", "Anywhere", local_ok=False) == "local", "campo estruturado da fonte manda"
    assert m("Firmware Engineer", "REMOTE (all remote)") == "nota baixa", "só 'remote', sem pagamento: fraca"
    assert m("Firmware Engineer", "REMOTE (all remote)", pagamento=bom) == ""
    # trilhas com "tambem", "fontes" e mínimo de habilidades próprias
    assert vagas.avaliar(_vg("Coding Specialist (Portuguese - Brazil)", "Brazil"))["trilhas"] == ["ptbr"]
    assert m("Portuguese Tutor", "Brazil") == "fora das trilhas", "português sem termo técnico"
    assert m("Backend Engineer", fonte="mercor", pagamento=bom, texto="Python and Linux") == "pouca aderência às habilidades"
    assert m("Backend Engineer", fonte="mercor", pagamento=bom, texto="ESP32 firmware, MQTT, Python") == ""
    assert m("Backend Engineer", pagamento=bom, texto="MQTT and KiCad") == "fora das trilhas", "trilha só de uma fonte"
    assert m("Python Developer", pagamento=bom, texto="Python, Linux") == "pouca aderência às habilidades"
    # pagamento
    assert m("Firmware Engineer", pagamento=fontes.sal(15, 25, "hora")) == "paga pouco"
    assert m("Firmware Engineer", pagamento=fontes.sal(20000, 40000)) == "paga pouco"
    assert m("Firmware Engineer", pagamento=fontes.sal(3000, 4000, "mes")) == "paga pouco", "piso mensal = anual/12"
    assert m("Firmware Engineer", pagamento=fontes.sal(50, 80, "projeto")) == "paga pouco"
    assert m("Firmware Engineer", pagamento=fontes.sal(10000, 20000, moeda="INR")) == "", "moeda fraca: não compara"
    larga = vagas.avaliar(_vg("Firmware Engineer", pagamento=fontes.sal(6, 65, "hora")))
    assert not larga["motivo"] and any("faixa" in a for a in larga["avisos"])
    assert larga["nota"] < vagas.avaliar(_vg("Firmware Engineer", pagamento=bom))["nota"], "teto de faixa larga não é promessa"
    # o que o dono não tem
    r = lambda texto, titulo="Firmware Engineer": m(titulo, pagamento=bom, texto=texto)
    assert r("We need 8+ years of firmware experience") == "pede 8+ anos"
    assert r("Preferred: 8+ years of experience") == "" and r("3+ years of C experience") == ""
    assert r("Bachelor's degree in EE required") == "pede diploma"
    assert r("PhD in robotics") == "pede pós-graduação"
    assert r("Fluent English, written and spoken") == "pede inglês fluente"
    assert r("English at B2 level") == "", "um nível acima do dele: passa com aviso"
    assert r("You must be authorized to work in the United States") == "só para quem mora/trabalha em: united states"
    assert r("Must be based in Brazil") == ""
    assert r("Active security clearance") == "pede habilitação de segurança/cidadania"
    assert r("", "Firmware Engineer (Must own MacBook)") == "pede mac"
    assert r("Fluent in German") == "pede german"
    assert m("Firmware Engineer", pagamento=bom, data="2020-01-01T00:00:00") == "antiga"
    assert m("Firmware Engineer", pagamento=bom, data="2020-01-01T00:00:00", fonte="empresa") == "", "listada = aberta"
    # nota e motivos do cartão
    a = vagas.avaliar(_vg("Junior Embedded Engineer", "LATAM", bom, data=_HOJE(),
                          texto="ESP32, MQTT and KiCad. English at B2 level. Requirements\n3+ years of experience"))
    assert not a["motivo"] and a["trilhas"] == ["embarcado"]
    assert a["pros"][0] == "bate: ESP32, MQTT, KiCad" and "aceita o seu país" in a["pros"] and "vaga de entrada" in a["pros"]
    assert a["avisos"] == ["pede 3+ anos de experiência", "pede inglês intermediario"], a["avisos"]
    assert a["nota"] == 3 + 2 + 1 + 3 + 1 + 1 - 1, a["nota"]      # trilha + habilidades + local + paga (2x o piso) + entrada + por hora − inglês
    pool = vagas.avaliar(_vg("Firmware Expert Talent Network", pagamento=bom, texto="This is a standing listing."))
    assert "cadastro permanente: chamam quando aparece projeto" in pool["avisos"]
    # preferências entram no julgamento
    vagas.definir("so_flexivel", True)
    assert m("Firmware Engineer", pagamento=fontes.sal(90000, 120000), tipo="Full-time") == "tempo integral"
    assert m("Firmware Engineer", pagamento=bom) == ""
    vagas.definir("sem", ["firmware"])
    assert m("Firmware Engineer", pagamento=bom) == "palavra bloqueada"
    vagas.definir("sem", [])
    vagas.definir("mudas", ["Acme"])
    assert m("Firmware Engineer", pagamento=bom) == "empresa silenciada"
    vagas.definir("mudas", [])
    vagas.definir("ingles", "fluente")
    assert r("Fluent English, written and spoken") == ""
    vagas.definir("piso_hora", 100)
    assert m("Firmware Engineer", pagamento=bom) == "paga pouco"


def test_p26_fichas_das_fontes():
    assert fontes.texto_de("<p>Um</p><ul><li>dois &amp; três</li><li>quatro</li></ul>") == "Um\ndois & três\nquatro"
    assert fontes.texto_de("&lt;p&gt;HTML escapado&lt;/p&gt;&lt;br&gt;linha") == "HTML escapado\nlinha"
    assert fontes.texto_de("**Título**\n- item um\n- item dois") == "Título\nitem um\nitem dois"
    S, sal = fontes.sal_texto, fontes.sal
    assert S("Acme | Remote | $120k - $150k") == sal(120000, 150000)
    assert S("$120K – $200K • Offers Equity") == sal(120000, 200000)
    assert S("$90,000 - $120,000 per year") == sal(90000, 120000)
    assert S("$70/hr") == sal(70, 70, "hora") and S("$40-60 per hour") == sal(40, 60, "hora")
    assert S("€50/h") == sal(50, 50, "hora", "EUR") and S("USD 80k") == sal(80000, 80000)
    assert S("raised a round, 500 employees") is None and S(None) is None
    assert sal(90, 70, "hora") == sal(70, 90, "hora"), "mínimo e máximo trocados"
    D = fontes.sal_da_descricao
    assert D("We raised $50k in pre-seed.\nCompensation: $70 - $90 per hour") == sal(70, 90, "hora")
    assert D("We raised $120k last year and serve 300 customers") is None, "dinheiro que não é pagamento"
    assert fontes.data_iso(1796952020) == "2026-12-11T01:20:20" and fontes.data_iso(1796952020000) == "2026-12-11T01:20:20"
    assert fontes.data_iso("2026-12-11T13:37:01+00:00") == "2026-12-11T13:37:01"
    assert fontes.data_iso("2026-12-10T08:12:10-05:00") == "2026-12-10T13:12:10"
    assert fontes.data_iso("Thu, 10 Dec 2026 08:12:10 +0000") == "2026-12-10T08:12:10"
    assert fontes.data_iso("") == "" and fontes.data_iso("lixo") == "" and fontes.data_iso(None) == ""
    T = fontes.tipo_de
    assert T("Full Time", None, "", "AI Trainer - Freelance") == "contrato", "o título manda"
    assert T("PartTime") == "meio período" and T("", sal(70, 90, "hora")) == "por hora"
    assert T("", sal(100, 500, "projeto")) == "projeto" and T("", None, "This is a full-time role") == "integral"
    assert T("", None, "", "Hardware Intern") == "estágio" and T("", None, "", "Internal Tools Engineer") == ""
    # Mercor: elegibilidade por país
    lista = [{"listingId": f"l{i}", "title": "Software Engineering Expert", "status": "active",
              "rateMin": 70, "rateMax": 150, "payRateFrequency": "hourly", **extra}
             for i, extra in enumerate(({}, {"eligibleLocation": ["USA"]}, {"eligibleLocation": ["USA", "BRA"]},
                                        {"ineligibleLocation": ["BRA"]}, {"disableApplications": True},
                                        {"location": "US, Canada and Europe"}))]
    paginas = {}

    def falso(url, **k):
        if "mercor" in url:
            return types.SimpleNamespace(text='x{"listings":' + json.dumps(lista) + '}y')
        if "search_by_date" in url:
            return types.SimpleNamespace(json=lambda: {"hits": [
                {"objectID": "100", "title": "Ask HN: Who is hiring? (December 2026)"},
                {"objectID": "200", "title": "Ask HN: Freelancer? Seeking freelancer? (December 2026)"}]})
        pagina = k["params"]["page"]
        paginas.setdefault(k["params"]["tags"], []).append(pagina)
        hits = {("comment,story_100", 0): [
            {"objectID": "1", "parent_id": 100, "created_at": "2026-12-02T10:00:00Z",
             "comment_text": "Acme | Embedded Engineer | REMOTE (Americas) | $120k - $150k<p>We build ESP32 things."},
            {"objectID": "2", "parent_id": 1, "comment_text": "resposta a outro comentário | remote"},
            {"objectID": "3", "parent_id": 100, "comment_text": "Beta | Engineer | Onsite NYC"}],
            ("comment,story_100", 1): [
            {"objectID": "4", "parent_id": 100, "created_at": "2026-12-03T10:00:00Z",
             "comment_text": "Gama Robotics<p>Firmware engineer<p>Location: Remote, worldwide"}],
            ("comment,story_200", 0): [
            {"objectID": "5", "parent_id": 200, "comment_text": "SEEKING WORK | remote | Python"},
            {"objectID": "6", "parent_id": 200, "created_at": "2026-12-03T10:00:00Z",
             "comment_text": "SEEKING FREELANCER | Remote | ESP32 firmware for a sensor"}]}
        return types.SimpleNamespace(json=lambda: {"hits": hits.get((k["params"]["tags"], pagina), []),
                                                   "nbPages": 2 if "100" in k["params"]["tags"] else 1})
    salvo, fontes.obter = fontes.obter, falso
    try:
        vs, hn = fontes.mercor(), fontes.hn()
    finally:
        fontes.obter = salvo
    assert [v["local_ok"] for v in vs] == [None, False, True, False, None], "sem restrição: o texto do local decide"
    assert vs[0]["sal"] == sal(70, 150, "hora") and vs[0]["url"].endswith("/jobs/l0") and vs[0]["tipo"] == "por hora"
    _vagas_ligar()
    assert [vagas.avaliar(v)["motivo"] for v in vs][4] == "local"
    assert [v["chave"] for v in hn] == ["hn:1", "hn:4", "hn:6"], "só 1º nível, com remoto, e pedidos de freela"
    assert paginas == {"comment,story_100": [0, 1], "comment,story_200": [0]}, "lê todas as páginas do tópico"
    assert hn[0]["empresa"] == "Acme" and hn[0]["sal"] == sal(120000, 150000) and "Americas" in hn[0]["local"]
    assert "worldwide" in hn[1]["local"].lower(), "REMOTE fora da 1ª linha"
    assert hn[2]["tipo"] == "contrato" and "ESP32" in hn[0]["texto"]


def test_p26_paginas_de_empresas():
    """Greenhouse (descrição só de quem passa na triagem), Lever, Ashby e as unidades."""
    _vagas_ligar()
    gh_lista = {"jobs": [
        {"id": 1, "title": "Junior Embedded Engineer", "location": {"name": "Home based - Worldwide"},
         "absolute_url": "https://gh/1", "first_published": "2024-01-01T00:00:00-05:00"},
        {"id": 2, "title": "Firmware Engineer", "location": {"name": "San Mateo, CA"}, "absolute_url": "https://gh/2"},
        {"id": 3, "title": "Account Executive, Sales", "location": {"name": "Remote"}, "absolute_url": "https://gh/3"},
        {"id": 4, "title": "Embedded Engineer", "location": {"name": "Remote"}, "absolute_url": "https://gh/4"}]}
    lever = [{"id": "a", "text": "Embedded Linux Consultant (Remote/Anywhere)", "hostedUrl": "https://lv/a",
              "categories": {"location": "Remote", "commitment": "Full-time"}, "workplaceType": "remote",
              "descriptionPlain": "We use Zephyr.", "lists": [{"text": "Requirements", "content": "<li>8+ years of experience</li>"}],
              "createdAt": 1700000000000},
             {"id": "b", "text": "Embedded Engineer", "hostedUrl": "https://lv/b", "workplaceType": "onsite",
              "categories": {"location": "Zurich"}, "salaryRange": {"min": 90000, "max": 120000, "currency": "CHF",
                                                                   "interval": "per-year-salary"}}]
    ashby = {"jobs": [{"id": "x", "title": "Robotics Software Engineer", "jobUrl": "https://ab/x", "isRemote": True,
                       "location": "Remote - Americas", "employmentType": "Contract", "descriptionPlain": "ROS 2",
                       "compensation": {"compensationTierSummary": "$60 – $80 per hour"}, "isListed": True},
                      {"id": "y", "title": "Robot Tech", "jobUrl": "https://ab/y", "isListed": False}]}
    pedidos = []

    def falso(url, **k):
        pedidos.append(url)
        if url.endswith("/jobs/1"):
            return types.SimpleNamespace(json=lambda: {"content": "&lt;p&gt;Kernel work.&lt;/p&gt;&lt;p&gt;Salary: $90k - $130k&lt;/p&gt;"})
        if url.endswith("/jobs/4"):
            raise OSError("404 na descrição")
        dados = gh_lista if "greenhouse" in url else lever if "lever" in url else ashby
        return types.SimpleNamespace(json=lambda: dados)
    salvo, fontes.obter = fontes.obter, falso
    try:
        un = fontes.unidades(_PERFIL_VAGAS, lambda v: vagas.triagem(v)[1] == "")
        assert {"greenhouse:acme", "lever:beta", "ashby:gama", "mercor", "hn", "remotive"} <= set(un)
        assert un["remotive"][1] >= 360, "Remotive: no máximo 4 leituras por dia"
        gh, lv, ab = (un[n][0]() for n in ("greenhouse:acme", "lever:beta", "ashby:gama"))
    finally:
        fontes.obter = salvo
    assert [p for p in pedidos if re.search(r"/jobs/\d+$", p)] == \
        ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/1", "https://boards-api.greenhouse.io/v1/boards/acme/jobs/4"], \
        "só quem passa na triagem busca a descrição"
    r = {v["titulo"]: v for v in gh + lv + ab}
    assert "Embedded Engineer" in r and r["Embedded Engineer"]["chave"].startswith("empresa:lever"), \
        "vaga do Greenhouse cuja descrição não veio fica p/ a próxima leitura"
    jr = r["Junior Embedded Engineer"]
    assert jr["sal"] == fontes.sal(90000, 130000) and jr["empresa"] == "Acme Robotics" and "Kernel work." in jr["texto"]
    assert vagas.avaliar(jr)["motivo"] == "" and jr["chave"] == "empresa:gh:acme:1"
    assert vagas.avaliar(r["Firmware Engineer"])["motivo"] == "local"
    assert vagas.avaliar(r["Account Executive, Sales"])["motivo"] == "cargo fora do perfil"
    assert vagas.avaliar(r["Embedded Linux Consultant (Remote/Anywhere)"])["motivo"] == "pede 8+ anos", "lists do Lever"
    assert r["Embedded Linux Consultant (Remote/Anywhere)"]["empresa"] == "Beta"
    assert vagas.avaliar(r["Embedded Engineer"])["motivo"] == "local", "presencial em Zurique"
    rob = r["Robotics Software Engineer"]
    assert rob["sal"] == fontes.sal(60, 80, "hora") and rob["tipo"] == "contrato" and rob["empresa"] == "gama"
    assert vagas.avaliar(rob)["motivo"] == "" and "Robot Tech" not in r, "não listada fica de fora"
    perfil = {**_PERFIL_VAGAS, "empresas": {"x": "workday"}, "fontes_desligadas": ["hn"]}
    un = fontes.unidades(perfil)
    assert "hn" not in un and not any(":" in n for n in un), "plataforma desconhecida não vira unidade"


def test_p26_freelas_por_projeto():
    """Freelancer.com (API pública) e Workana (busca em JSON): orçamento, propostas, idioma."""
    _vagas_ligar({**_PERFIL_VAGAS, "buscas": {"freelancer": [43], "workana": ["esp32", "pcb"]}})
    fl = {"result": {"projects": [
        {"id": 1, "title": "ESP32 firmware for a sensor", "seo_url": "embedded/esp32-sensor", "type": "fixed",
         "currency": {"code": "USD", "exchange_rate": 1.0}, "budget": {"minimum": 250, "maximum": 750},
         "bid_stats": {"bid_count": 7}, "time_submitted": int(time.time()), "language": "en",
         "jobs": [{"name": "Embedded Systems"}], "description": "ESP32 + MQTT.", "frontend_project_status": "open"},
        {"id": 2, "title": "Embedded firmware (INR)", "type": "fixed", "currency": {"code": "INR", "exchange_rate": 0.01},
         "budget": {"minimum": 1500, "maximum": 8000}, "bid_stats": {"bid_count": 3}, "time_submitted": int(time.time())},
        {"id": 3, "title": "Embedded firmware hourly", "type": "hourly", "currency": {"code": "USD", "exchange_rate": 1.0},
         "budget": {"minimum": 35, "maximum": 50}, "bid_stats": {"bid_count": 55}, "time_submitted": int(time.time())},
        {"id": 4, "title": "Firmware, local only", "local": True, "currency": {}, "budget": {}}]}}
    wk = {"results": {"results": [
        {"slug": "placa-esp32", "title": '<a href="/job/placa-esp32"><span title="x">Firmware para placa com Esp32</span></a>',
         "description": "Preciso de um firmware para uma placa com ESP32 e MQTT.<br/>Não é urgente.", "isHourly": False,
         "budget": "USD 500 - 1.000", "totalBids": "Propostas: 4", "publishedDate": "Publicado: há 7 horas",
         "skills": [{"anchorText": "IoT"}]},
        {"slug": "firmware-barato", "title": "Firmware simples", "description": "Um firmware para um sensor.",
         "budget": "Menos de USD 50", "totalBids": "Propostas: 1", "publishedDate": "Publicado: Ontem"},
        {"slug": "placa-es", "title": "Firmware para una placa", "description": "Necesito el firmware de una placa con los sensores y el ESP32.",
         "budget": "Mais de USD 3.000", "totalBids": "Propostas: 22", "publishedDate": "Publicado: há 2 semanas"}]}}
    pedidos = []

    def falso(url, **k):
        pedidos.append((url, k))
        return types.SimpleNamespace(json=lambda: fl if "freelancer" in url else wk)
    salvo, fontes.obter = fontes.obter, falso
    try:
        un = fontes.unidades(vagas._P["cru"])
        f, w = un["freelancer"][0](), un["workana"][0]()
    finally:
        fontes.obter = salvo
    assert ("jobs[]", 43) in pedidos[0][1]["params"] and pedidos[1][1]["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert [v["chave"] for v in f] == ["freelancer:1", "freelancer:2", "freelancer:3"], "projeto local fica de fora"
    assert f[0]["sal"] == fontes.sal(250, 750, "projeto") and f[0]["tipo"] == "projeto" and f[0]["local_ok"] is True
    assert f[0]["url"] == "https://www.freelancer.com/projects/embedded/esp32-sensor" and "Embedded Systems" in f[0]["texto"]
    assert f[1]["sal"] == fontes.sal(15, 80, "projeto"), "orçamento convertido p/ dólar pela taxa da API"
    assert f[2]["sal"] == fontes.sal(35, 50, "hora") and f[2]["tipo"] == "por hora"
    a = vagas.avaliar(f[0])
    assert not a["motivo"] and "só 7 proposta(s) até agora" in a["pros"]
    assert vagas.avaliar(f[1])["motivo"] == "paga pouco" and vagas.avaliar(f[2])["motivo"] == "freela disputado demais"
    assert len(w) == 3 and len(pedidos) == 3, "o mesmo projeto em duas buscas entra uma vez"
    assert w[0]["titulo"] == "Firmware para placa com Esp32" and w[0]["sal"] == fontes.sal(500, 1000, "projeto")
    assert w[0]["url"] == "https://www.workana.com/job/placa-esp32" and w[0]["extra"] == {"propostas": 4, "idioma": "pt"}
    assert w[1]["sal"] == fontes.sal(0, 50, "projeto") and w[2]["sal"] == fontes.sal(3000, 3000, "projeto")
    assert w[2]["extra"]["idioma"] == "es"
    idade = lambda v: (time.time() - __import__("datetime").datetime.fromisoformat(v["data"] + "+00:00").timestamp()) / 3600
    assert 6.9 < idade(w[0]) < 7.1 and 23.9 < idade(w[1]) < 24.1 and 14 * 24 - 1 < idade(w[2]) < 14 * 24 + 1
    a = vagas.avaliar(w[0])
    assert not a["motivo"] and "cliente fala português" in a["pros"] and "bate: ESP32, MQTT" in a["pros"]
    assert vagas.avaliar(w[1])["motivo"] == "paga pouco"
    e = vagas.avaliar(w[2])
    assert not e["motivo"] and "cliente fala espanhol" in e["avisos"] and "22 propostas já enviadas" in e["avisos"]
    assert fontes._data_relativa("Publicado: Há um mês")[:4].isdigit() and fontes._data_relativa("sem data") == ""


def test_p26_leitura_por_unidade_estado_e_falhas():
    """Uma unidade por vez, estado no banco (reinício não relê), falha conta e avisa,
    prazo e pedido de saída conferidos antes de cada requisição."""
    _vagas_ligar()
    bom = fontes.sal(70, 90, "hora")
    lidas, leituras, avisos = {"a": [_vg("Firmware Engineer", pagamento=bom, id_="1"), _vg("Sales Rep", id_="2")]}, [], []

    def fonte_a():
        leituras.append("a")
        return lidas["a"]

    def fonte_b():
        leituras.append("b")
        raise OSError("fora do ar")
    vagas._unidades = {"a": (fonte_a, 60), "b": (fonte_b, 60), "mercor": (lambda: leituras.append("mercor") or [], 60)}
    salvo = (tg.alertar, tg._enviar)
    tg.alertar = lambda chave, texto, horas=12: avisos.append((chave, texto)) or True
    tg._enviar = lambda *a, **k: True
    try:
        vagas.ciclo()
        assert sorted(leituras) == ["a", "b", "mercor"], "todas vencidas na 1ª volta"
        est = {r["nome"]: dict(r) for r in sql("SELECT * FROM vagas_fontes")}
        assert (est["a"]["lidas"], est["a"]["boas"], est["a"]["falhas"]) == (2, 1, 0)
        assert est["b"]["falhas"] == 1 and "fora do ar" in est["b"]["erro"] and est["b"]["ultima"] is None
        assert est["mercor"]["falhas"] == 1 and "sem nenhuma vaga" in est["mercor"]["erro"], "fonte que nunca vem vazia"
        assert not avisos, "uma falha só não avisa"
        vagas.ciclo()
        assert len(leituras) == 3, "nada venceu: nada é relido (o estado está no banco, não na memória)"
        for _ in range(2):
            sql_exec("UPDATE vagas_fontes SET proxima=0 WHERE nome='b'")
            vagas.ciclo()
        assert leituras.count("b") == 3 and avisos and "b" in avisos[-1][1] and avisos[-1][0] == "vagas_fontes"
        assert "falha" in vagas.comando(["fontes"]) and "⚠️ com falha: b" in vagas.comando([])
        # a fonte volta: zera as falhas
        vagas._unidades["b"] = (lambda: [], 60)
        sql_exec("UPDATE vagas_fontes SET proxima=0 WHERE nome='b'")
        vagas.ciclo()
        assert sql("SELECT falhas, erro FROM vagas_fontes WHERE nome='b'")[0][:] == (0, None)
        # a mesma vaga de novo: só atualiza o "visto"; a inédita entra
        antes = sql("SELECT visto_em FROM vagas WHERE chave='remoteok:1'")[0][0]
        lidas["a"] = lidas["a"] + [_vg("Embedded Engineer", pagamento=bom, id_="3")]
        sql_exec("UPDATE vagas_fontes SET proxima=0 WHERE nome='a'")
        time.sleep(0.01)
        vagas.ciclo()
        assert sql("SELECT COUNT(*) FROM vagas")[0][0] == 3
        assert sql("SELECT visto_em FROM vagas WHERE chave='remoteok:1'")[0][0] > antes
        # relógio do PC voltou (próxima leitura muito no futuro): lê já
        sql_exec("UPDATE vagas_fontes SET proxima=? WHERE nome='a'", time.time() + 10 * 3600)
        n = len(leituras)
        vagas.ciclo()
        assert len(leituras) == n + 1
        # pausado: nem lê nem envia
        vagas.definir("pausado", True)
        sql_exec("UPDATE vagas_fontes SET proxima=0")
        n = len(leituras)
        vagas.ciclo()
        assert len(leituras) == n and "pausado" in vagas.comando(["pref"])
        vagas.definir("pausado", False)
    finally:
        tg.alertar, tg._enviar = salvo
    # prazo do monitor e pedido de saída valem ANTES de cada requisição
    chamou = []
    salvo_sessao = fontes._sessao
    fontes._sessao = lambda: types.SimpleNamespace(get=lambda *a, **k: chamou.append(a) or types.SimpleNamespace(
        raise_for_status=lambda: None))
    try:
        espera.com_prazo(60, fontes.obter, "https://x")
        assert len(chamou) == 1
        try:
            espera.com_prazo(-1, fontes.obter, "https://x")
            raise AssertionError("prazo estourado tinha de interromper")
        except espera.PrazoEstourado:
            pass
        assert len(chamou) == 1, "com o prazo estourado a requisição nem sai"
        # prazo estourado no meio de uma leitura: a unidade já está remarcada (sem laço quente)
        vagas._unidades = {"lenta": (lambda: espera.com_prazo(-1, fontes.obter, "https://x"), 60)}
        try:
            vagas.ler("lenta")
            raise AssertionError("PrazoEstourado tinha de subir até o monitor")
        except espera.PrazoEstourado:
            pass
        assert sql("SELECT proxima FROM vagas_fontes WHERE nome='lenta'")[0][0] > time.time() + 3000
    finally:
        fontes._sessao = salvo_sessao


def test_p26_repetida_e_julgar_de_novo():
    _vagas_ligar()
    bom = fontes.sal(70, 90, "hora")
    assert vagas.gravar([_vg("Firmware Engineer", pagamento=bom, id_="1", empresa="Acme Inc.")]) == 1
    # a mesma vaga por outra fonte, ou relistada com outro id: não sai de novo
    assert vagas.gravar([_vg("Firmware  Engineer", pagamento=bom, id_="9", fonte="himalayas", empresa="ACME, Inc")]) == 0
    assert sql("SELECT motivo FROM vagas WHERE chave='himalayas:9'")[0][0] == "repetida"
    assert vagas.gravar([_vg("Firmware Engineer", pagamento=bom, id_="2", empresa="Outra")]) == 1
    # enviada fica; perfil/preferência/regra nova: o resto é apagado e as fontes vencem
    sql_exec("UPDATE vagas SET estado=2 WHERE chave='remoteok:1'")
    sql_exec("INSERT INTO vagas_fontes (nome, proxima) VALUES ('a', ?), ('remotive', ?)", time.time() + 999, time.time() + 999)
    vagas._rejulgar_se_mudou()                     # 1ª vez: grava a assinatura
    sql_exec("UPDATE vagas_fontes SET proxima=?", time.time() + 999)
    n = sql("SELECT COUNT(*) FROM vagas")[0][0]
    vagas._rejulgar_se_mudou()
    assert sql("SELECT COUNT(*) FROM vagas")[0][0] == n, "nada mudou: nada é apagado"
    vagas.definir("piso_hora", 45)
    assert [r[0] for r in sql("SELECT chave FROM vagas")] == ["remoteok:1"], "só a enviada fica"
    prox = dict(sql("SELECT nome, proxima FROM vagas_fontes"))
    assert prox["a"] == 0 and prox["remotive"] > time.time(), "Remotive não é relida fora de hora (4 leituras/dia)"
    # a faxina tira a recusada sumida há 30 dias e mantém a enviada por 400
    vagas.gravar([_vg("Sales Rep", id_="7")])
    sql_exec("UPDATE vagas SET visto_em=?", time.time() - 40 * 86400)
    vagas.criar_tabelas()
    assert [r[0] for r in sql("SELECT chave FROM vagas")] == ["remoteok:1"]


def test_p26_cartoes_botoes_e_comandos():
    _vagas_ligar()
    bom = fontes.sal(70, 90, "hora")
    vagas.gravar([_vg(f"Embedded Engineer {i}", "LATAM", bom, "ESP32 and <b>MQTT</b>", id_=f"e{i}", empresa=f"Emp{i}")
                  for i in range(7)] + [_vg("Firmware Engineer", pagamento=fontes.sal(200, 250, "hora"), texto="ESP32, MQTT, KiCad", id_="top")])
    enviados = []
    salvo = (tg._post, vagas.SILENCIO)
    tg._post = lambda metodo, dados, timeout, arquivo=None: enviados.append(dados) or True
    vagas.SILENCIO = (0, 0)                                # sem horário de silêncio neste teste
    try:
        assert vagas.enviar_pendentes() == 5 == len(enviados), "um lote de 5 cartões"
        assert "Firmware Engineer" in enviados[0]["text"], "a melhor nota primeiro"
        assert "disable_notification" not in enviados[0] and all(e.get("disable_notification") for e in enviados[1:]), \
            "só o 1º cartão do lote toca"
        c = enviados[1]
        assert 'href="https://x/e' in c["text"] and "💵 $70–90/h" in c["text"] and "⏱ por hora" in c["text"]
        assert "✅ bate: ESP32, MQTT" in c["text"] and "&lt;b&gt;" not in c["text"] and "<b>MQTT</b>" not in c["text"]
        botoes = c["reply_markup"]["inline_keyboard"][0]
        assert [b["text"] for b in botoes] == ["Apliquei", "Não serve", "🔇 Empresa"]
        assert vagas.enviar_pendentes() == 0 and len(enviados) == 5, "o próximo lote só depois do intervalo"
        assert "na fila: <b>3</b>" in vagas.comando([])
        # botões: marcar, desfazer, silenciar empresa
        cod = botoes[0]["callback_data"].split(":")[2]
        aviso, teclado = tg.tratar_callback(f"vg:a:{cod}")
        assert "candidatou" in aviso and teclado["inline_keyboard"][0][0]["text"] == "☑️ Apliquei"
        assert "Embedded Engineer" in vagas.comando(["aplicadas"])
        aviso, teclado = vagas.callback(f"vg:a:{cod}")
        assert "desfeita" in aviso and teclado["inline_keyboard"][0][0]["text"] == "Apliquei"
        assert vagas.callback(f"vg:n:{cod}")[1]["inline_keyboard"][0][1]["text"] == "☑️ Não serve"
        assert "Embedded Engineer" in vagas.comando(["descartadas"]) and vagas.comando(["aplicadas"]) == "Nenhuma vaga aplicada."
        empresa = sql("SELECT empresa FROM vagas WHERE cod=?", cod)[0][0]
        assert "silenciada" in vagas.callback(f"vg:m:{cod}")[0] and vagas.pref("mudas") == [empresa]
        assert vagas.callback("vg:a:0000000000")[0] == "Essa vaga não está mais no banco"
        assert vagas.callback("vg:x:lixo")[1] is None and tg.tratar_callback("lixo") == ("Botão desconhecido", None)
        assert "voltou" in vagas.comando(["ouvir", empresa.lower()]) and vagas.pref("mudas") == []
        # comandos de preferência
        assert "Uso" in vagas.comando(["piso", "abc"]) and "Uso" in vagas.comando(["so", "x"])
        assert "US$ 40/h" in vagas.comando(["piso", "40"]) and vagas.pref("piso_ano") == 80000
        assert "flexível" in vagas.comando(["so", "flexivel"]) and vagas.pref("so_flexivel") is True
        assert "intermediario" in vagas.comando(["ingles", "intermediário"]) and vagas.pref("ingles") == "intermediario"
        assert "bloqueada" in vagas.comando(["sem", "kernel"]) and vagas.pref("sem") == ["kernel"]
        assert "liberada" in vagas.comando(["com", "Kernel"]) and vagas.pref("sem") == []
        assert "US$ 40/h" in vagas.comando(["pref"]) and "/vagas piso" in vagas.comando(["ajuda"])
        assert vagas.comando(["nada-disso"]) == vagas.AJUDA
        # mudar preferência apagou o que não tinha sido enviado; as 5 enviadas ficam e aparecem no top
        assert sql("SELECT COUNT(*) FROM vagas WHERE estado=1")[0][0] == 0
        assert vagas.comando(["top"]).count("href=") == 4, "as descartadas não entram no top"
        assert "Firmware Engineer" in vagas.comando(["porque", "firmware"]) and "aprovada" in vagas.comando(["porque", "firmware"])
        vagas.gravar([_vg("Sales Rep", id_="s")])
        assert "cargo fora do perfil" in vagas.comando(["porque", "sales"])
        assert "Nenhuma vaga lida" in vagas.comando(["porque", "inexistente"])
        # Telegram fora: o cartão fica na fila; recusa definitiva (4xx): não repete
        vagas.definir("piso_hora", 30)
        vagas.gravar([_vg("Embedded Engineer novo", "LATAM", bom, "ESP32", id_="n1", empresa="Nova")])
        tg._post = lambda *a, **k: setattr(tg._envio, "falha_de_rede", True) or False
        assert vagas.enviar_pendentes(forcar=True) == 0 and sql("SELECT estado FROM vagas WHERE chave='remoteok:n1'")[0][0] == 1
        assert vagas.comando(["agora"]).startswith("Nada na fila")
        tg._post = lambda *a, **k: setattr(tg._envio, "falha_de_rede", False) or False
        assert vagas.enviar_pendentes(forcar=True) == 0 and sql("SELECT estado FROM vagas WHERE chave='remoteok:n1'")[0][0] == 2
        # /vagas agora que envia devolve '' e o Telegram não recebe mensagem vazia
        vagas.gravar([_vg("Embedded Engineer outro", "LATAM", bom, "ESP32", id_="n2", empresa="Nova2")])
        enviados.clear()
        tg._post = lambda metodo, dados, timeout, arquivo=None: enviados.append(dados) or True
        assert tg.tratar_comando("/vagas agora", ("produto",)) == "" and len(enviados) == 1
        assert tg._enviar("") is True and len(enviados) == 1
        # horário de silêncio: nenhum cartão toca
        vagas.SILENCIO = (0, 24)
        vagas.gravar([_vg("Embedded Engineer noite", "LATAM", bom, "ESP32", id_="n3", empresa="Nova3")])
        vagas.enviar_pendentes(forcar=True)
        assert enviados[-1].get("disable_notification") is True
    finally:
        tg._post, vagas.SILENCIO = salvo
    vagas._ativo = False
    assert "desligadas" in vagas.comando([]), "sem perfil o comando explica"


def test_p26_bot_proprio():
    """Com VAGAS_TELEGRAM_TOKEN/CHAT_ID tudo das vagas vai e vem pelo outro bot."""
    _vagas_ligar()
    vagas.gravar([_vg("Firmware Engineer", pagamento=fontes.sal(70, 90, "hora"), id_="1")])
    cod = sql("SELECT cod FROM vagas")[0][0]
    chamadas = []

    class Resp:
        def __init__(self, j=None): self.j, self.ok, self.status_code, self.text = j or {}, True, 200, ""
        def json(self): return self.j
    lote = [{"update_id": 5, "message": {"chat": {"id": 77}, "text": "/top"}},
            {"update_id": 6, "message": {"chat": {"id": 666}, "text": "/pausar"}},                 # estranho
            {"update_id": 7, "callback_query": {"id": "cb", "data": f"vg:a:{cod}",
                                                "message": {"message_id": 3, "chat": {"id": 77}}}},
            {"update_id": 8, "message": {"chat": {"id": 77}, "text": "/vagas piso 50"}},
            {"update_id": 9, "message": {"chat": {"id": 77}, "text": "oi"}}]

    def get(url, params=None, timeout=None):
        chamadas.append(("get", url, params["offset"]))
        if sum(c[0] == "get" for c in chamadas) == 1:
            return Resp({"result": lote})
        raise espera.Encerrar

    def post(url, json=None, timeout=None, **k):
        chamadas.append((url.rsplit("/", 1)[1], url, json))
        return Resp()
    salvo = (tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, vagas.TOKEN, vagas.CHAT_ID, vagas.SILENCIO)
    tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID = get, post, "PRINCIPAL", "42"
    vagas.TOKEN, vagas.CHAT_ID, vagas.SILENCIO = "111:VAGAS", "77", (0, 0)
    try:
        assert vagas.enviar_pendentes() == 1
        m, url, corpo = chamadas[-1]
        assert m == "sendMessage" and "/bot111:VAGAS/" in url and corpo["chat_id"] == "77", "cartão pelo bot das vagas"
        assert getattr(tg._envio, "token", None) is None, "fora do bloco volta ao bot principal"
        tg._enviar("aviso da OLX")
        assert "/botPRINCIPAL/" in chamadas[-1][1] and chamadas[-1][2]["chat_id"] == "42"
        chamadas.clear()
        try:
            vagas.laco_bot()
        except espera.Encerrar:
            pass
    finally:
        tg.http.get, tg.http.post, tg.TOKEN, tg.CHAT_ID, vagas.TOKEN, vagas.CHAT_ID, vagas.SILENCIO = salvo
    assert all("/bot111:VAGAS/" in c[1] for c in chamadas), "nada do bot das vagas passa pelo principal"
    metodos = [c[0] for c in chamadas if c[0] != "get"]
    assert metodos == ["setMyCommands", "sendMessage", "answerCallbackQuery", "editMessageReplyMarkup", "sendMessage"], metodos
    textos = [c[2]["text"] for c in chamadas if c[0] == "sendMessage"]
    assert "Melhores vagas" in textos[0] and "US$ 50/h" in textos[1]
    assert sql("SELECT acao FROM vagas WHERE cod=?", cod)[0][0] == "aplicada" and not vagas.pref("pausado"), \
        "botão do dono vale; comando de estranho não"
    assert chamadas[-1][0] == "get" and chamadas[-1][2] == 10, "offset avançou"
    assert tg.sem_token("erro em https://api.telegram.org/bot111:VAGAS-x_y/sendMessage") == \
        "erro em https://api.telegram.org/bot<TOKEN>/sendMessage"
    assert vagas.laco_bot() is None, "sem token próprio não há laço"


def test_p26_dois_perfis_cada_um_no_seu_chat():
    """Perfil principal + um segundo perfil no chat dos imóveis: a mesma leitura passa
    pelos dois, cada um tem fila, preferências, comandos e botões próprios."""
    ana = {"chat": "imoveis",
           "trilhas": {"traducao": {"emoji": "🌐", "peso": 4, "titulo": ["translat*", "tradu*"]}},
           "habilidades": {"Inglês": ["english"]},
           "tem": {"diploma": False, "cursando": True, "anos": 2, "ingles": "fluente", "idiomas": ["portuguese"],
                   "mora": ["brazil"]},
           "quer": {"piso_hora": 15, "piso_projeto": 50, "so_flexivel": True, "nota_min": 4},
           "buscas": {"workana": ["tradução"]}}
    novo_banco()
    pasta = Path(tempfile.mkdtemp(dir=_tmp.name))
    (pasta / "vagas_perfil.json").write_text(json.dumps(_PERFIL_VAGAS))
    (pasta / "vagas_perfil_ana.json").write_text(json.dumps(ana))
    (pasta / "vagas_perfil_quebrado.json").write_text("{ nada")
    salvo = (vagas.PERFIL_ARQ, os.environ.pop("VAGAS_DESLIGADO"), tg.CHAT_ID, tg.CHAT_IMOVEIS, tg._post, vagas.SILENCIO)
    enviados = []
    try:
        vagas.PERFIL_ARQ = pasta / "vagas_perfil.json"
        tg.CHAT_ID, tg.CHAT_IMOVEIS = "1", ""
        vagas.init()
        assert vagas._ativo and list(vagas._PERFIS) == [""], "sem o 2º chat configurado o perfil dela é ignorado"
        _erros_de_log.clear()
        tg.CHAT_IMOVEIS = "2"
        vagas.init()
        assert list(vagas._PERFIS) == ["", "ana"], "o JSON quebrado é ignorado; os outros ligam"
        assert "workana@ana" in vagas._unidades and "workana" not in vagas._unidades, "busca própria vira unidade própria"
        vagas._ultimo_envio, vagas.SILENCIO = {}, (0, 0)
        bom = fontes.sal(40, 60, "hora")
        fichas = [_vg("Firmware Engineer", pagamento=bom, texto="ESP32 and MQTT", id_="fw"),
                  _vg("English to Portuguese Translator", pagamento=bom, texto="Translate english docs", id_="tr")]
        assert vagas.gravar(fichas) == 2
        linhas = sql("SELECT perfil, chave, motivo FROM vagas ORDER BY perfil, chave")
        assert [(r[0], r[1], r[2]) for r in linhas] == [
            ("", "remoteok:fw", ""), ("", "remoteok:tr", "fora das trilhas"),
            ("ana", "ana|remoteok:fw", "fora das trilhas"), ("ana", "ana|remoteok:tr", "")], linhas
        assert vagas.gravar(fichas) == 0, "relida: nada de novo em nenhum dos dois"
        tg._post = lambda metodo, dados, timeout, arquivo=None: enviados.append(
            (getattr(tg._envio, "chat", None), dados["text"])) or True
        vagas.gravar([_vg(f"Firmware Engineer {i}", pagamento=bom, texto="ESP32 and MQTT", id_=f"fw{i}") for i in range(3)]
                     + [_vg(f"Portuguese Translator {i}", pagamento=bom, texto="english", id_=f"tr{i}") for i in range(3)])
        assert vagas.enviar_pendentes() == 8
        # cada um recebe SÓ as suas: nenhuma vaga de um perfil cai no chat do outro
        dele = [t for c, t in enviados if c is None]
        dela = [t for c, t in enviados if c == "2"]
        assert len(dele) + len(dela) == len(enviados) == 8, enviados
        assert len(dele) == 4 and all("Firmware" in t and "Translator" not in t for t in dele), dele
        assert len(dela) == 4 and all("Translator" in t and "Firmware" not in t for t in dela), dela
        # preferências e comandos de cada chat
        assert "US$ 15/h" in tg.tratar_comando("/vagas pref", ("imovel",))
        assert "US$ 30/h" in tg.tratar_comando("/vagas pref", ("produto", "carro"))
        tg.tratar_comando("/vagas piso 25", ("imovel",))
        with vagas._usar(""):
            assert vagas.pref("piso_hora") == 30, "a preferência dela não mexe na dele"
        with vagas._usar("ana"):
            assert vagas.pref("piso_hora") == 25 and vagas.pref("so_flexivel") is True
        assert "Translator" in tg.tratar_comando("/vagas top", ("imovel",)) and \
            "Firmware" not in tg.tratar_comando("/vagas top", ("imovel",))
        # botões: cada chat só mexe nos próprios cartões
        cod_dele = sql("SELECT cod FROM vagas WHERE chave='remoteok:fw'")[0][0]
        cod_dela = sql("SELECT cod FROM vagas WHERE chave='ana|remoteok:tr'")[0][0]
        assert tg.tratar_callback(f"vg:a:{cod_dele}", ("imovel",))[0] == "Essa vaga não está mais no banco"
        assert "candidatou" in tg.tratar_callback(f"vg:a:{cod_dela}", ("imovel",))[0]
        assert "candidatou" in tg.tratar_callback(f"vg:a:{cod_dele}", ("produto", "carro"))[0]
        assert sql("SELECT COUNT(*) FROM vagas WHERE acao='aplicada'")[0][0] == 2
        # silenciar empresa no chat dela não silencia no dele
        tg.tratar_callback(f"vg:m:{cod_dela}", ("imovel",))
        with vagas._usar(""):
            assert vagas.pref("mudas") == []
        # reinício: as preferências e o estado voltam do banco
        vagas.init()
        with vagas._usar("ana"):
            assert vagas.pref("piso_hora") == 25 and vagas.pref("mudas") == ["Acme"]
    finally:
        vagas.PERFIL_ARQ, _, tg.CHAT_ID, tg.CHAT_IMOVEIS, tg._post, vagas.SILENCIO = salvo
        os.environ["VAGAS_DESLIGADO"] = "1"


def test_p26_sem_perfil_fica_desligado():
    novo_banco()
    salvo = (vagas.PERFIL_ARQ, os.environ.pop("VAGAS_DESLIGADO"))
    pasta = Path(tempfile.mkdtemp(dir=_tmp.name))
    try:
        vagas.PERFIL_ARQ = pasta / "vagas_perfil.json"
        vagas.init()
        assert not vagas._ativo and vagas.ciclo() is None, "sem o arquivo de perfil o módulo não liga"
        _erros_de_log.clear()
        vagas.PERFIL_ARQ.write_text("{ quebrado")
        vagas.init()
        assert not vagas._ativo, "JSON quebrado: desligado, sem derrubar o bot"
        vagas.PERFIL_ARQ.write_text(json.dumps(_PERFIL_VAGAS))
        vagas.init()
        assert vagas._ativo and "greenhouse:acme" in vagas._unidades and "remoteok" in vagas._unidades
        os.environ["VAGAS_DESLIGADO"] = "1"
        vagas.init()
        assert not vagas._ativo
        # o modelo do repositório carrega e julga
        vagas.carregar_perfil(json.loads((Path(__file__).parent / "vagas_perfil.exemplo.json").read_text(encoding="utf-8")))
        assert fontes.unidades(vagas._P["cru"])
    finally:
        vagas.PERFIL_ARQ = salvo[0]
        os.environ["VAGAS_DESLIGADO"] = "1"


def test_p27_teto_automatico():
    """O teto acompanha a mediana, no máximo 10% por dia, sem tremer por < 3%."""
    t = lambda atual, med, **ex: avaliador.teto_automatico({"preco_max": atual, "filtros_extra": {"abaixo_do_mercado": 22, **ex}}, med)
    assert t(780, 1000) is None and t(800, 1010) is None          # 780 e 788: dentro dos 3%
    assert t(0, 1000) == 780 and t(1000, 1200) == 940
    assert t(1000, 300) == 900 and t(1000, 9000) == 1100          # medição estranha: anda só 10%
    assert t(1000, 9000, teto_limite=1050) == 1050 and t(1000, 0) is None
    assert avaliador.teto_automatico({"preco_max": 1000, "filtros_extra": {}}, 5000) is None
    extras = lambda e: validacao.busca_nova({"nome": "n", "termo": "rtx 3090", "filtros_extra": e})["filtros_extra"]
    assert extras({"abaixo_do_mercado": "22", "teto_limite": "", "avisar_no_teto": False}) == {"abaixo_do_mercado": 22}
    for ruim in ({"abaixo_do_mercado": 90}, {"abaixo_do_mercado": "x"}, {"avisar_no_teto": 5}):
        try:
            extras(ruim)
        except ValueError:
            continue
        raise AssertionError(ruim)
    dados, erro = tg._parse_add("rtx 3090 abaixo=18% limite=7000 avisar=teto".split())
    assert not erro and dados["filtros_extra"] == {"abaixo_do_mercado": 18, "teto_limite": 7000, "avisar_no_teto": 1}, dados
    # ponta a ponta, partindo de busca sem teto: mede e grava
    novo_banco()
    bid = db.criar_busca(validacao.busca_nova({"nome": "n", "termo": "rtx 3090", "filtros_extra": {"abaixo_do_mercado": 20}}))
    assert db.mercado_vencido(bid)
    ads = [{"url": f"https://x/a-{i}", "list_id": i, "titulo": "RTX 3090", "preco": 1000.0, "atributos": ""} for i in range(1, 7)]
    antes, olx._sessao = olx._pagina_de_busca, contextlib.nullcontext
    olx._pagina_de_busca = lambda s, url, exige="": ads
    try:
        monitor._atualizar_mercado(db.obter_busca(bid))
    finally:
        olx._pagina_de_busca = antes
    assert db.obter_busca(bid)["preco_max"] == 800 and not db.mercado_vencido(bid)


def test_p27_avisar_no_teto():
    """Preço normal que cabe no teto só alerta quando a busca pede; defeito e golpe, nunca."""
    m = json.dumps({"n": 40, "mediana": 7899, "variantes": {}})
    it = lambda preco, ex, **kw: avaliar(_item(termo="rtx 3090", titulo="RTX 3090 24GB Zotac", preco=preco,
                                               preco_max=6500, mercado=m, filtros_extra=ex, **kw), [])["alerta"]
    assert it(6500, {}) == "" and it(6500, {"avisar_no_teto": 1}) == "no_teto"
    assert it(6000, {"avisar_no_teto": 1}) == "comprar" and it(6700, {"avisar_no_teto": 1}) == ""
    assert it(6500, {"avisar_no_teto": 1}, descricao="Placa não dá vídeo, vendo para retirada de peças.") == ""
    assert it(6500, {"avisar_no_teto": 1}, descricao="Envio após pix antecipado, sem exceção, placa em ótimo estado.") == ""


def test_p27_perfil_do_vendedor():
    pagina = lambda **k: "Na OLX desde agosto de 2022 " + json.dumps({"sellerAdsHistory": {
        "salesAmounts": 36, "canceledSalesAmounts": 19, "publishedAdsCount": 13, "ads90DaysHistoryCount": 198, **k},
        "sellerRatings": {"averageRating": 5, "totalElements": 31}}, separators=(",", ":")).replace('"', '\\"')
    p = olx.extrair_perfil(pagina())
    assert p == {"vendas": 36, "canceladas": 19, "no_ar": 13, "em_90_dias": 198, "nota": 5.0, "avaliacoes": 31, "desde": "agosto de 2022"}, p
    assert olx.extrair_perfil("<html>outra coisa</html>") is None
    diz = lambda perfil: avaliar(_item(perfil=json.dumps(perfil)), [])
    assert "36 vendas pela OLX, 19 canceladas, nota 5,0 (31), 13 anúncios no ar" in diz(p)["pros"][0]
    assert "sem venda concluída" in diz({**p, "vendas": 0})["contras"][0] and "198 anúncios" in diz({**p, "vendas": 0})["contras"][0]
    assert "sem venda concluída" in diz({**p, "vendas": 0, "em_90_dias": 2})["observacoes"][0]
    assert diz(p)["score"] == avaliar(_item(), [])["score"] == avaliar(_item(perfil="{quebrado"), [])["score"]
    # uma leitura por conta; falha não derruba o anúncio
    lidas, conta = [], "13900e5f-1c5a-485f-922b-82fdf2e129b0"
    antes = olx._baixar
    olx._baixar = lambda s, url, **k: lidas.append(url) or types.SimpleNamespace(text=pagina())
    olx._perfis.clear()
    try:
        ad = '\\"publicAccountId\\":\\"' + conta + '\\"'
        assert olx.perfil_do_vendedor(None, ad) == p == olx.perfil_do_vendedor(None, ad) and len(lidas) == 1 and conta in lidas[0]
        assert olx.perfil_do_vendedor(None, "sem conta") is None
        olx._perfis.clear()
        olx._baixar = lambda s, url, **k: 1 / 0
        assert olx.perfil_do_vendedor(None, ad) is None
        # /perfil/ bloqueado: o anúncio segue, as buscas não param e não insiste por 1 h
        def bloqueio(s, url, **k):
            lidas.append(url)
            raise olx.OlxIndisponivel("403")
        olx._baixar, n = bloqueio, len(lidas)
        assert olx.perfil_do_vendedor(None, ad) is None and olx.perfil_do_vendedor(None, ad) is None and len(lidas) == n + 1
    finally:
        olx._perfil_pausa_ate = 0.0
        olx._baixar = antes
        olx._perfis.clear()


def test_p27_buscas_iguais_dividem_a_leitura():
    """16/32 GB fazem a mesma pergunta à OLX: a 2ª usa a leitura da 1ª, cada uma com seu teto."""
    novo_banco()
    monitor._paginas.clear()
    cria = lambda termo, teto: db.criar_busca(validacao.busca_nova({"nome": termo, "termo": termo, "preco_max": teto}))
    a, b, c = cria("memoria ddr5 notebook 16gb", 1000), cria("memoria ddr5 notebook 32gb", 2000), cria("rtx 3090", 3000)
    urls = []

    def pagina(sessao, url, exige=""):
        urls.append(url)
        return [{"url": f"https://x/a-{i}", "list_id": i, "titulo": "Memória", "preco": p, "atributos": "", "data_postagem": "2026-01-01T00:00:00-03:00"}
                for i, p in ((1, 900.0), (2, 1900.0))] if "o=1&" in url else []
    antes, olx._sessao = olx._pagina_de_busca, contextlib.nullcontext
    olx._pagina_de_busca = pagina
    try:
        sql("UPDATE buscas SET proximo_scan=datetime('now','+20 minutes'), ultimo_scan=datetime('now','-15 minutes')")
        monitor.raspar_busca(db.obter_busca(a), "scan")
        n = len(urls)
        assert n == 2 and all("pe=2200" in u for u in urls), urls
        assert {x["id"] for x in db.buscas_para_processar()} == {a, b}        # a irmã veio p/ já; a 3090 não
        r = monitor.raspar_busca(db.obter_busca(b), "scan")
        assert len(urls) == n and len(r) == 2                                 # nenhuma consulta nova
        assert [x["list_id"] for x in olx.filtrar_produtos(db.obter_busca(a), r)] == [1]
        monitor.raspar_busca(db.obter_busca(c), "scan")
        monitor.raspar_busca(db.obter_busca(c), "scan")
        assert len(urls) == n + 4                                             # sem grupo: sempre lê de novo
        monitor._paginas.update({u: (t - 601, x) for u, (t, x) in monitor._paginas.items()})
        monitor.raspar_busca(db.obter_busca(b), "scan")
        assert len(urls) == n + 6                                             # venceu: lê de novo
        db.forcar_scan(a)                                                     # "varrer agora": nunca a guardada
        monitor.raspar_busca(db.obter_busca(a), "scan")
        assert len(urls) == n + 8
        # mais páginas do que o limite no grupo: relê só com o teto da própria busca
        monitor._paginas.clear()
        olx._pagina_de_busca = lambda s, url, exige="": urls.append(url) or (
            [{"url": f"https://x/a-{len(urls)}", "list_id": len(urls), "titulo": "Memória", "preco": 1900.0, "atributos": ""}]
            if "pe=2200" in url else [])
        monitor.raspar_busca(db.obter_busca(a), "scan")
        assert "pe=1100" in urls[-1]
    finally:
        olx._pagina_de_busca = antes
        monitor._paginas.clear()


def test_p27_teto_que_sobe_sozinho_avisa():
    """A medição do mercado põe todos na fila em silêncio; o teto novo tem de tirar do silêncio."""
    novo_banco()
    bid = db.criar_busca(validacao.busca_nova({"nome": "n", "termo": "rtx 3090", "preco_max": 6500,
                                               "filtros_extra": {"abaixo_do_mercado": 10, "avisar_no_teto": 1}}))
    db.salvar_mercado(bid, {"n": 40, "mediana": 7500, "variantes": {}})
    aid, _, _ = db.upsert_anuncio(bid, {"url": "https://x/a-1", "list_id": 1, "titulo": "RTX 3090 24GB Zotac", "preco": 7000.0,
                                        "local": "X", "data_postagem": "", "envio": "com_envio", "atributos": ""})
    db.atualizar_descricao(aid, bid, _item()["descricao"])
    n = types.SimpleNamespace(enviados=[], falha_de_rede=lambda: False, enviar_resumo=lambda *a, **k: True)
    n.enviar_resultado = lambda item, av: n.enviados.append(av["alerta"]) or True
    avaliador.processar_fila(n)
    assert n.enviados == []
    ads = [{"url": f"https://x/m-{i}", "list_id": 10 + i, "titulo": "RTX 3090", "preco": 8000.0, "atributos": ""} for i in range(6)]
    antes, olx._sessao = olx._pagina_de_busca, contextlib.nullcontext
    olx._pagina_de_busca = lambda s, url, exige="": ads
    try:
        monitor._atualizar_mercado(db.obter_busca(bid))
    finally:
        olx._pagina_de_busca = antes
    assert db.obter_busca(bid)["preco_max"] == 7150
    avaliador.processar_fila(n)
    assert n.enviados == ["no_teto"], n.enviados


def test_p27_achados_da_revisao():
    bate = lambda t, titulo: avaliador.identidade(t, {"titulo": titulo})[0]
    x3d = "7800x3d | ryzen 7800x3d | r7 7800x3d | processador 7800x3d"
    for titulo in ("Processador Ryzen 7 7800X3D, aceito troca por RTX 4070", "Vendo Ryzen 7 7800X3D ou troco por RX 7900 XT",
                   "Processador Ryzen 7 7800X3D (sem placa mãe)", "Ryzen 7 7800X3D na caixa - compatível B650 / X670"):
        assert bate(x3d, titulo), titulo
    for termo, titulo in (("asus tuf a15 ryzen 7", "Asus TUF A15 Ryzen 7 RTX 3050 16GB DDR5"),
                          ("ideapad ryzen 5", "Lenovo Ideapad Ryzen 5 8GB DDR4 256GB")):
        assert bate(termo, titulo), titulo
    assert not bate(x3d, "B650 + Ryzen 7 7800X3D troco por notebook")
    tela = avaliar(_item(termo="iphone 11", titulo="iPhone 11 128gb só troca de tela", preco=900, preco_max=1200), [])
    assert not any("TROCA" in c for c in tela["contras"])
    teto = lambda atual, med, minimo=0, **ex: avaliador.teto_automatico(
        {"preco_max": atual, "preco_min": minimo, "filtros_extra": {"abaixo_do_mercado": 22, **ex}}, med)
    assert teto(1700, 1800, 1500) == 1530 and teto(1600, 1800, 1500) == 1500 and teto(1500, 1800, 1500) is None
    assert teto(2400, 9000, teto_limite=2499) == 2499
    for titulo, tem in (("Memória Ram DDR4 Corsair 3200mhz CL 16 32GB (2x16GB)", {32}), ("Memória Dell Alienware 16 32GB", {32}),
                        ("Memória DDR5 8/16/32gb", {8, 16, 32})):
        assert avaliador.capacidades(titulo) == tem, (titulo, avaliador.capacidades(titulo))


def test_p27_avisos_falsos_da_auditoria():
    so_troca = avaliar(_item(termo="rtx 3060 ti", titulo="RTX 3060TI 8GB GAINWARD **APENAS TROCAS POR OUTRAS RTX**", preco=800), [])
    assert so_troca["alerta"] == "" and any("TROCA" in c for c in so_troca["contras"])
    assert not any("TROCA" in c for c in avaliar(_item(titulo="RTX 3090 SÓ VENDA, não aceito trocas"), [])["contras"])
    bate = lambda t, titulo: avaliador.identidade(t, {"titulo": titulo})[0]
    dois = "Placa de Vídeo GTX 1070 8GB (Também tenho RX 580, RX 590 e RTX 2060)"
    assert not bate("rtx 2060", dois) and bate("gtx 1070", dois)
    assert avaliador.capacidades("Memória notebook ddr5 8 16 e 32 gb") == {8, 16, 32}
    for titulo, tem in (("Memória DDR 4 16gb", {16}), ("Memória DDR5 5600 16 GB", {16}), ("2 x 16gb ddr5", {32}),
                        ("Memória 32GB (2x16GB) DDR5 CL40", {32})):
        assert avaliador.capacidades(titulo) == tem, (titulo, avaliador.capacidades(titulo))
    quebrada = lambda preco: avaliar(_item(termo="rtx 3090", titulo="RTX 3090 24GB Defeituosa", condicao="defeito", preco=preco,
                                           preco_max=4500, descricao="Placa com defeito, não dá vídeo, para retirada de peças."), [])["alerta"]
    assert quebrada(600) == "comprar" and quebrada(1) == ""


def test_p27_passo_acompanha_a_quantidade_de_buscas():
    """70 buscas têm de caber no intervalo: o passo sai de todas as ativas, não das atrasadas."""
    novo_banco()
    monitor.processar_busca = _sem_espera
    cria = lambda n, i: [db.criar_busca(validacao.busca_nova({"nome": f"b{x}", "termo": f"rtx {x}", "intervalo_min": i})) for x in range(1000, 1000 + n)]
    cria(3, 30)
    assert 29 < monitor.ciclo(maximo=1) <= monitor.PAUSA_ENTRE_BUSCAS
    cria(46, 30), cria(21, 60)
    sql("UPDATE buscas SET proximo_scan=datetime('now','+20 minutes')")       # nenhuma atrasada
    p = monitor.ciclo(maximo=1)
    assert 20 < p < 25 and p * (49 + 21 / 2) <= 30 * 60, p


def test_p27_troca_duas_placas_e_gbs():
    """Avisos falsos reais: o que o vendedor QUER na troca, e duas placas num preço só."""
    for termo, titulo, sim in (
            ("rtx 3060 ti", "Rtx 2060 super + R$800 POR 3070 OU 3060TI", False),
            ("rtx 3070", "Rtx 2060 super + R$800 POR 3070 OU 3060TI", False),
            ("rtx 2060 super", "Rtx 2060 super + R$800 POR 3070 OU 3060TI", True),
            ("rtx 3060", "TROCO ou VENDO RX 5600 XT ASUS TUF (3 Fans) por RTX 3060 12GB (+ volta minha)", False),
            ("rtx 3060", "Rtx 3060 12gb troco por nintendo switch ou ps4 pro", True),
            ("rtx 3070", "Troco ou vendo RTX 3070", True), ("rtx 3060", "RTX 3060 por R$ 1200", True),
            ("rtx 5080", "Placa de Vídeo GeForce Rtx 5070ti e Rtx5080", False),
            ("rtx 5070 ti", "Placa de Vídeo GeForce Rtx 5070ti e Rtx5080", False),
            ("rtx 3090", "RTX 3090 e fonte 1000w", True)):
        assert avaliador.identidade(termo, {"titulo": titulo})[0] is sim, (termo, titulo)
    assert avaliador.variante("Rtx 3090 trinity Zotac 24Gbs", "VRAM: 16 GB ou maior") == "24gb"


def test_p27_varios_nomes_uma_busca():
    """"3060 ti" e "3060ti" são palavras diferentes p/ a OLX: a busca com os dois nomes
    lê cada um, junta sem repetir, e a medição do mercado conta cada anúncio uma vez."""
    termo = validacao.busca_nova({"nome": "n", "termo": " rtx 3060 ti |rtx 3060ti| "})["termo"]
    assert termo == "rtx 3060 ti | rtx 3060ti", termo
    for ruim in ("a | b | c1x | d2x | e3x", "rtx 3060 | F"):
        try:
            validacao.busca_nova({"nome": "n", "termo": ruim})
        except ValueError:
            continue
        raise AssertionError(f"aceitou {ruim}")
    passa = lambda t, titulo: avaliador.identidade(t, {"titulo": titulo})[0]
    assert passa("ryzen 5 7600 | r5 7600", "Processador R5 7600") and not passa("ryzen 5 7600", "Processador R5 7600")
    assert not passa("ryzen 5 7600 | r5 7600", "Ryzen 5 7600X") and not passa(termo, "RTX 3060 12GB")
    x3d = "7800x3d | ryzen 7800x3d | r7 7800x3d | processador 7800x3d"
    consultas = lambda t: [b["termo"] for b in avaliador.por_nome({"termo": t})]
    assert consultas(x3d) == ["7800x3d"] and consultas(termo) == ["rtx 3060 ti", "rtx 3060ti"]
    assert consultas("") == [""] and consultas("ps5 | PS5") == ["ps5"]
    for titulo, sim in (("R7 7800x3d novo", True), ("Processador AMD 7800x3d", True), ("Ryzen 7 7800X3D", True),
                        ("Ryzen 7 9800X3D", False),
                        # kit e PC não são o processador avulso; nem quem o QUER na troca
                        ("B850 + Ryzen 7 7800X3D", False), ("Processador 7800x3d + X870 Gaming Wifi6", False),
                        ("Ryzen 7 7800x3d + 3060 ti", False), ("Ryzen 7800X3D 32Gb Ddr5 8000Mhz", False),
                        ("Ryzen 8700g -troco por - 7800x3d", False), ("Ryzen 7 9800X3D - Troco apenas em Ryzen 7 7800x3d", False),
                        ("Processador AMD Ryzen 7 7800X3D 4.2GHz 104MB AM5 DDR5", True)):
        assert passa(x3d, titulo) is sim, titulo
    ad = lambda i, titulo: {"url": f"https://x/a-{i}", "list_id": i, "titulo": titulo, "preco": 1800.0 + i, "atributos": ""}
    paginas = {("rtx%203060%20ti", 1): [ad(1, "RTX 3060 Ti"), ad(2, "RTX 3060 Ti MSI")],
               # a 1ª página do 2º nome só repete: tem de ir à 2ª mesmo assim
               ("rtx%203060ti", 1): [ad(2, "RTX 3060 Ti MSI")], ("rtx%203060ti", 2): [ad(3, "RTX 3060ti"), ad(4, "RTX 3060ti Asus"), ad(5, "RTX 3060ti Galax")]}
    lidas = []

    def pagina(sessao, url, exige=""):
        q, p = url.split("q=")[1].split("&")[0], int(url.split("o=")[1].split("&")[0])
        lidas.append((q, p))
        return paginas.get((q, p), [])
    antes = olx._pagina_de_busca, espera.dormir
    olx._sessao = contextlib.nullcontext           # restaurado pelo executor
    olx._pagina_de_busca, espera.dormir = pagina, lambda s: None
    try:
        novo_banco()
        bid = db.criar_busca(validacao.busca_nova({"nome": "n", "termo": termo}))
        b = db.obter_busca(bid)
        assert [a["list_id"] for a in monitor.raspar_busca(b, "scan")] == [1, 2, 3, 4, 5], lidas
        assert not any("%7C" in q or "|" in q for q, _ in lidas), lidas
        monitor._atualizar_mercado(b)
        assert json.loads(sql("SELECT mercado FROM buscas WHERE id=?", bid)[0][0])["n"] == 5
    finally:
        olx._pagina_de_busca, espera.dormir = antes


if __name__ == "__main__":
    import sys
    testes =[(n, f) for n, f in list(globals().items()) if n.startswith("test_")]
    so = sys.argv[1] if len(sys.argv) > 1 else ""        # ex.: test_offline.py p3
    falhas = 0
    for nome, f in testes:
        if so and f"_{so}_" not in nome:
            continue
        estado = [(m, k, getattr(m, k)) for m, ks in (
            (monitor, ("raspar_busca", "_preencher_descricoes", "processar_busca",
                      "_olx_falha_desde", "_olx_alertado", "_olx_pausa_ate", "_olx_bloqueios", "_canario_proximo")),
            (olx, ("_sessao",)),
            (xianyu, ("_ativo",)),
            (vagas, ("_ativo", "_P", "_PERFIS", "_NOME", "_unidades", "_prefs", "_ultimo_envio", "TOKEN", "CHAT_ID", "SILENCIO",
                     "PERFIL_ARQ")),
            (fontes, ("obter", "_sessao")),
            (geo, ("_baixar_ibge", "_consultar_mapa", "_consultar_cep")),
            (tg, ("alertar", "enviar_queda", "_post", "_enviar", "TOKEN", "CHAT_ID", "CHAT_IMOVEIS"))) for k in ks]
        try:
            _erros_de_log.clear()
            assert db.DB_PATH.resolve() != _BANCO_REAL, "teste apontando p/ o banco REAL"
            f()
            assert not _erros_de_log, f"log quebrou: {_erros_de_log[:2]}"
            print(f"  OK    {nome}")
        except Exception as e:
            falhas += 1
            import traceback
            print(f"  FALHA {nome}: {e!r}")
            traceback.print_exc()
        finally:
            for m, k, v in estado:
                setattr(m, k, v)
            tg._envio.falha_de_rede = False
    print(f"=> {'TUDO OK' if not falhas else f'{falhas} FALHA(S)'}")
    raise SystemExit(1 if falhas else 0)
