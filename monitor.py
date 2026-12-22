"""
monitor.py — o laço das buscas
  Fase SCAN:      varre TODAS as páginas (1º scan e full re-scan diário)
  Fase MONITOR:   a cada intervalo, as págs mais novas (por DATA) até o já conhecido
  Avaliação:      avaliador.py (regras) ao fim de cada volta

Uma thread só (main.py), uma busca por volta. A leitura da OLX fica em olx.py e
as coordenadas de imóvel em geo.py; aqui estão a ordem das coisas, o que fazer
quando a OLX bloqueia e as conferências que rodam entre uma busca e outra.
"""
import ctypes
import gc
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import avaliador
import banco as db
import espera
import geo
import olx
import telegram
import vagas
import xianyu
from olx import AnuncioRemovido, LocalDesconhecido, OlxIndisponivel

logger = logging.getLogger(__name__)

# ── AJUSTES ───────────────────────────────────────────────

PAUSA_ENTRE_BUSCAS = 30           # s entre duas voltas do laço (menos, se há buscas demais vencidas)
# Bloqueio da OLX só vira alerta quando as falhas seguem por 1 h sem nenhuma
# leitura boa no meio: o Cloudflare às vezes dá 403 em ondas de ~30 min e o bot
# se recupera sozinho; avisar já na 1ª falha seria alarme falso. Conta da 1ª
# falha, não do último sucesso:
# busca diária com um 403 isolado não pode alarmar.
OLX_ALERTA_APOS = 3600
# 403/429: TODAS as buscas esperam, senão cada uma bate sozinha no bloqueio.
# Insistir no bloqueio só piora o histórico do IP: a pausa começa em 15 min e
# dobra a cada bloqueio seguido, sem leitura boa no meio (15, 30, 60, 60...).
# Com a pausa fixa de 15 min, numa onda de bloqueio o bot insistia: uma tentativa
# a cada ~17 min, todas bloqueadas. A 1ª leitura boa volta a pausa p/ 15 min.
OLX_PAUSA = 900
OLX_PAUSA_MAX = 3600
RAM_MAX = 200          # MB; o normal é ~76


# ── EVENTOS P/ O PAINEL ───────────────────────────────────

_broadcast_fn = None         # painel.evento: conta o evento p/ o navegador que consulta /api/status


def set_broadcast(fn):
    global _broadcast_fn
    _broadcast_fn = fn


def _broadcast(msg: dict):
    if _broadcast_fn:
        _broadcast_fn(msg)


# ── RASPAGEM ──────────────────────────────────────────────

def _ja_lido(ads: list[dict], busca: dict) -> bool:
    """Página sem nada que passe nos filtros locais (ex.: busca "com envio" e só
    anúncios sem envio): o monitor só para quando o mais velho dela é anterior à
    última leitura. Antes parava ali e o novo da pág. 2 esperava o full diário."""
    try:
        ultimo = datetime.fromisoformat(busca["ultimo_scan"]).replace(tzinfo=timezone.utc)
        return min(datetime.fromisoformat(a["data_postagem"]) for a in ads) < ultimo
    except (KeyError, TypeError, ValueError):
        return True        # sem datas: para, como antes


_paginas: dict[str, tuple[float, list[dict]]] = {}      # url -> (quando, anúncios), só de grupo
VALE_PAGINA = 600                  # s: a leitura de uma busca do grupo serve às outras


def _grupo(busca: dict) -> list[dict]:
    """Buscas ativas que perguntam o MESMO à OLX e só diferem no teto ou no que o avaliador
    confere depois (memória de 16/32/64 GB; a placa boa e a com defeito)."""
    if busca.get("tipo", "produto") != "produto":
        return []
    consulta = lambda b: [olx._montar_url({**b, "preco_max": 0}, 1) for b in avaliador.por_nome(b)]
    alvo = consulta(busca)
    g = [b for b in db.buscas_ativas() if b["tipo"] == "produto" and consulta(b) == alvo]
    return g if len(g) > 1 and any(b["id"] == busca.get("id") for b in g) else []


def _ler_pagina(sessao, url: str, grupo: list[dict], exige: str = "", fresca: bool = False) -> list[dict] | None:
    """Página da OLX, com a pausa entre leituras; em grupo, reaproveita (sem pausa) a que
    outra busca dele leu há pouco. `fresca`: o usuário pediu p/ varrer agora."""
    agora = time.monotonic()
    vale = min([VALE_PAGINA] + [30 * b["intervalo_min"] for b in grupo])     # até meio intervalo
    if grupo and not fresca and url in _paginas and agora - _paginas[url][0] < vale:
        return [dict(a) for a in _paginas[url][1]]
    espera.dormir(1.5)
    ads = olx._pagina_de_busca(sessao, url, exige=exige)
    if grupo and ads is not None:
        for u in [u for u, (t, _) in _paginas.items() if agora - t >= VALE_PAGINA]:
            del _paginas[u]
        _paginas[url] = (agora, [dict(a) for a in ads])
        db.adiantar([b["id"] for b in grupo], VALE_PAGINA // 60)
    return ads


def raspar_busca(busca: dict, fase: str, em_grupo: bool = True) -> list[dict]:
    """SCAN: todas as páginas (até 25). MONITOR: as mais novas por data, até a
    primeira página sem NENHUM anúncio novo p/ o banco (antes eram 2 fixas: mais
    de 100 anúncios novos entre dois scans = os excedentes só no full diário)."""
    todos, vistos = [], set()
    # imóvel com cidade: a OLX ecoa o filtro de local; se não ecoou, não reconheceu
    exige = "loc_" if busca.get("tipo") == "imovel" and avaliador._extras(busca).get("cidade") else ""
    # ponytail: 25 págs (~1250 anúncios) cobre qualquer busca útil; suba se precisar
    max_pags = 25 if fase == "scan" else 10
    # em grupo, todas consultam até o maior teto (0 = sem teto): a mesma URL, uma leitura só.
    # O teto de cada uma é aplicado depois, em filtrar_produtos
    grupo = _grupo(busca) if em_grupo else []
    fresca = busca.get("proximo_scan", "") is None         # busca nova, editada ou "varrer agora"
    tetos = [b["preco_max"] or 0 for b in grupo]
    comum = {"preco_max": 0 if 0 in tetos else max(tetos)} if grupo else {}
    with olx._sessao() as sessao:
        for um in avaliador.por_nome(busca):                   # "a | b": lê cada nome e junta
            lidos = set()                                      # deste nome: decide onde parar
            for pagina in range(1, max_pags + 1):
                url = olx._montar_url({**um, **comum}, pagina)
                logger.info(f"  [{busca['nome']}] pág {pagina}: {url}")
                ads = None
                for _ in range(2):                    # resposta truncada ocasional: 1 retry
                    # só na 1ª página: basta p/ saber se a cidade existe
                    ads = _ler_pagina(sessao, url, grupo, exige if pagina == 1 else "", fresca)
                    if ads is not None:
                        break
                    espera.dormir(3)
                if ads is None:
                    raise OlxIndisponivel(f"página sem flight data (layout mudou?): {url}")
                novos = [a for a in ads if (a["list_id"] or a["url"]) not in lidos]
                if not novos:                         # fim dos resultados
                    break
                lidos.update(a["list_id"] or a["url"] for a in novos)
                ineditos = [a for a in novos if (a["list_id"] or a["url"]) not in vistos]
                vistos.update(a["list_id"] or a["url"] for a in ineditos)
                todos.extend(ineditos)
                geo._geocodificar(busca, ineditos)
                # alcançou o que já tinha visto (descartado pelos filtros locais nunca é
                # gravado: se contasse como "novo", o monitor nunca pararia cedo)
                relevantes = olx.filtrar_produtos(busca, novos)
                if fase == "monitor" and (len(db.conhecidos(busca["id"], relevantes)) == len(relevantes)
                                          if relevantes else _ja_lido(novos, busca)):
                    break
            else:
                if grupo:
                    # o teto do grupo trouxe páginas demais: os mais velhos desta busca
                    # ficariam além do limite. Relê só com o teto dela
                    return raspar_busca(busca, fase, em_grupo=False)
    return todos


def _preencher_descricoes(busca: dict, limite: int = 60):
    """Baixa a descrição dos anúncios ativos que ainda não têm (os critérios
    costumam viver nela)."""
    pendentes = db.anuncios_sem_descricao(busca["id"], limite)
    if not pendentes and not (avaliador._extras(busca).get("centro") and db.ceps_sem_coords(busca["id"], 1)):
        return
    ok, removidos = 0, []
    with olx._sessao() as sessao:
        for a in pendentes:
            try:
                pagina = olx._baixar(sessao, a["url"]).text
                desc, cep = olx.extrair_descricao(pagina), olx._extrair_cep(pagina)
                geo._geocodificar_cep(busca, cep)
                # '(sem descrição)' marca visita feita — evita refetch eterno
                perfil = olx.perfil_do_vendedor(sessao, pagina) if busca.get("tipo", "produto") == "produto" else None
                db.atualizar_descricao(a["id"], busca["id"], desc or "(sem descrição)", cep,
                                       json.dumps(perfil, ensure_ascii=False) if perfil else "")
                ok += 1
            except OlxIndisponivel:
                raise
            except AnuncioRemovido:               # saiu da OLX entre a listagem e agora
                removidos.append(a["id"])
            except Exception as e:                # tenta de novo no próximo ciclo
                logger.debug(f"descrição {a['url'][:60]}: {e}")
            espera.dormir(1.0)                    # pausa também após falha (sem rajada)
        _apagar_removidos(sessao, removidos, f"descrição, {busca.get('nome')}")
    # CEPs lidos enquanto o serviço estava no limite: localiza agora e reavalia
    # (em silêncio) os anúncios deles — o que estiver fora do raio sai
    for cep in db.ceps_sem_coords(busca["id"]) if avaliador._extras(busca).get("centro") else []:
        if time.monotonic() < geo._cep_pausa_ate:
            break
        geo._geocodificar_cep(busca, cep)
        if db.coords_local(f"cep:{cep}") is not None:
            db.reavaliar_cep(busca["id"], cep)
        espera.dormir(1.0)
    if ok:
        logger.info(f"[{busca.get('nome')}] {ok} descrições preenchidas")


# ── MERCADO ───────────────────────────────────────────────

def _atualizar_mercado(busca: dict):
    """Mediana do MERCADO: a busca SEM o teto, até 5 páginas (as mais novas),
    só o produto certo e sem defeito; 1x/dia. Com teto, a OLX só devolve até
    teto+15% e a nota não sabe se o preço é pechincha ou só o normal. Amostra
    pequena/dispersa também fica registrada (senão remediria a cada rodada);
    falha não derruba a busca: tenta de novo na próxima."""
    nome = busca.get("nome")
    if busca.get("tipo") == "imovel":
        return _atualizar_mercado_imovel(busca)
    try:
        precos, vistos, grupo = [], set(), _grupo(busca)
        with olx._sessao() as sessao:
            for um in avaliador.por_nome(busca):
                lidos = set()
                for pagina in range(1, 6):
                    ads = _ler_pagina(sessao, olx._montar_url(um, pagina, teto=False), grupo)
                    novos = [a for a in ads or [] if (a["list_id"] or a["url"]) not in lidos]
                    if not novos:
                        break
                    lidos.update(a["list_id"] or a["url"] for a in novos)
                    precos += [(a["preco"], avaliador.variante(a["titulo"], a["atributos"])) for a in novos
                               if (a["list_id"] or a["url"]) not in vistos
                               and a["preco"] > 0 and avaliador.triagem(busca, a)[0]
                               and not avaliador.tem_defeito(a, busca.get("tipo"))]
                    vistos |= lidos
        if _editada(busca, db._MUDA_MERCADO):
            return                 # editada durante a medição: a mediana é do termo antigo
        resumo = avaliador.resumo_mercado(precos)
        db.salvar_mercado(busca["id"], resumo or {"n": len(precos)})
        logger.info(f"[{nome}] mercado: " + (
            f"mediana {avaliador._brl(resumo['mediana'])} de {resumo['n']} anúncios" + "".join(
                f"; {v}: {avaliador._brl(g['mediana'])} ({g['n']})" for v, g in resumo["variantes"].items())
            if resumo else f"amostra pequena ou dispersa demais ({len(precos)} anúncios), sem referência"))
        if resumo and (novo := avaliador.teto_automatico(busca, resumo["mediana"])):
            db.atualizar_busca(busca["id"], {"preco_max": novo})
            logger.info(f"[{nome}] teto automático: {avaliador._brl(busca.get('preco_max') or 0)} -> {avaliador._brl(novo)}")
    except Exception as e:
        logger.warning(f"[{nome}] medição de mercado falhou: {e}")
        _bloqueio(e)


def _atualizar_mercado_imovel(busca: dict):
    """Referência de preço do imóvel: os PRÓPRIOS anúncios da busca (30 dias), por
    bairro, quartos e tamanho — sem requisição nenhuma. O mercado geral da cidade
    foi testado e não serve: quem procura até R$ 2.000 está nos 20% mais baratos
    dele, então tudo saía "abaixo do mercado" e kitnet real de R$ 600 saía como
    golpe. O que interessa é qual é barato ENTRE os que cabem no filtro."""
    amostra = [c for c in db.anuncios_comparaveis(busca["id"]) if avaliador.triagem(busca, c)[0]]
    if (teto := busca.get("preco_max") or 0):
        # só o que cabe (ou quase) no teto: o coletado vai até +10% no ALUGUEL, e com
        # condomínio passa muito do teto — puxava a mediana e metade virava "barato"
        amostra = [c for c in amostra
                   if avaliador.excesso_do_teto(avaliador.custo_imovel(c)[0], teto) is not None]
    if _editada(busca, db._MUDA_MERCADO):
        return
    resumo = avaliador.resumo_mercado_imovel(amostra)
    db.salvar_mercado(busca["id"], resumo or {"n": len(amostra)})
    logger.info(f"[{busca.get('nome')}] referência de preço: " + (
        f"{resumo['n']} imóveis do filtro em {len(resumo['amostras'])} grupos (bairro/quartos), "
        f"custo mediano {avaliador._brl(resumo['mediana'])}"
        if resumo else f"amostra pequena ({len(amostra)} imóveis), sem referência"))


# ── ANÚNCIOS QUE SAÍRAM DO AR ─────────────────────────────

def _apagar_removidos(sessao, ids: list[int], origem: str):
    """Apaga (guardando as métricas) os que a OLX disse removidos, depois de conferir
    um anúncio sabidamente no ar: se ele também der 410, a OLX está respondendo
    errado (manutenção, bloqueio disfarçado) e apagar tudo seria um desastre: os
    anúncios voltariam na próxima listagem como novos e gerariam alertas repetidos."""
    if not ids:
        return
    controle = db.controle_no_ar(ids)
    if controle and olx._status_anuncio(sessao, controle) != 200:
        logger.warning(f"conferência ({origem}): o anúncio de controle também não respondeu "
                       f"200; nada apagado ({len(ids)} pareciam removidos)")
        return
    encerrados = avaliador.encerrar_removidos(ids)
    logger.info(f"{len(ids)} anúncio(s) removido(s) da OLX apagado(s) ({origem}); "
                f"{len(encerrados)} guardado(s) nas métricas")


def _conferir_no_ar(limite: int = 30):
    """Confere pelo cabeçalho os anúncios que o painel mostra como disponíveis e que
    perderam a prova de vida (db.para_conferir). Sem isto, anúncio removido
    continuava "disponível" até 3 dias: a listagem só diz "não apareceu", e as
    páginas do fundo só são relidas na varredura completa diária."""
    pendentes = db.para_conferir(limite)
    if not pendentes:
        return
    removidos, vivos = [], []
    try:
        with olx._sessao() as sessao:
            try:
                for a in pendentes:
                    st = olx._status_anuncio(sessao, a["url"])
                    if st is None:          # rede fora: os outros falhariam igual (15 s cada)
                        break
                    # qualquer resposta que não seja 410 vale como conferido até o próximo
                    # prazo: 404/5xx não entravam em lista nenhuma e o mesmo anúncio era
                    # conferido de novo a CADA volta (30 HEADs por volta numa instabilidade)
                    (removidos if st == 410 else vivos).append(a["id"])
                    espera.dormir(1.0)
            finally:
                # também na rodada interrompida (403 no meio, 5 min estourados): o que já
                # respondeu não é pedido de novo
                db.marcar_conferidos(vivos)
            _apagar_removidos(sessao, removidos, "conferência")
    except Exception as e:                      # bloqueio/rede: nada apagado, tenta na próxima volta
        _bloqueio(e)
        logger.info(f"conferência dos anúncios no ar interrompida: {e!r}")


# ── BLOQUEIO DA OLX ───────────────────────────────────────

_olx_falha_desde = None           # 1ª falha da sequência atual (relógio monotônico)
_olx_erro = ""                    # a falha mais recente dela (vai no texto do aviso)
_olx_alertado = False
_olx_pausa_ate = 0.0
_olx_bloqueios = 0                # bloqueios seguidos, sem leitura boa no meio


def _bloqueio(e: Exception) -> bool:
    """403/429 em QUALQUER leitura (busca, mercado, checagem diária): TODAS as
    buscas esperam; a pausa dobra a cada bloqueio seguido (ver OLX_PAUSA)."""
    global _olx_pausa_ate, _olx_bloqueios
    if isinstance(e, OlxIndisponivel) and re.match(r"(403|429) ", str(e)):
        pausa = min(OLX_PAUSA * 2 ** _olx_bloqueios, OLX_PAUSA_MAX)
        _olx_bloqueios += 1
        _olx_pausa_ate = time.monotonic() + pausa
        logger.info(f"bloqueio da OLX: buscas pausadas por {pausa // 60} min")
        return True
    return False


def _olx_respondeu():
    global _olx_falha_desde, _olx_alertado, _olx_bloqueios
    _olx_falha_desde = None
    _olx_bloqueios = 0            # leitura boa: o próximo bloqueio volta a pausar OLX_PAUSA
    if _olx_alertado:
        _olx_alertado = False
        telegram.alertar("olx_voltou", "✅ <b>OLX voltou</b>: o bot está lendo os anúncios de novo.", 0)


def _olx_falhou(e: Exception):
    global _olx_falha_desde, _olx_erro
    if _olx_falha_desde is None:
        _olx_falha_desde = time.monotonic()
    _olx_erro = str(e)
    _avisar_olx_fora()


def _avisar_olx_fora():
    """O aviso de OLX_ALERTA_APOS. Sai numa leitura que falha e, numa onda de
    bloqueios, também no meio da pausa (ver ciclo)."""
    global _olx_alertado
    parado = time.monotonic() - _olx_falha_desde
    if parado >= OLX_ALERTA_APOS and not _olx_alertado:
        _olx_alertado = telegram.alertar(
            "olx",
            f"⚠️ <b>OLX indisponível</b> há {parado / 60:.0f} min: {telegram.esc(_olx_erro)}\n"
            "Bloqueio ou mudança de layout. O bot continua tentando e avisa quando voltar.", 0)


# ── VIGIA DE RAM ──────────────────────────────────────────

try:   # glibc: devolve ao sistema a memória livre presa no heap fragmentado
    _malloc_trim = ctypes.CDLL("libc.so.6").malloc_trim
except (OSError, AttributeError):          # macOS, Windows, musl: não tem
    _malloc_trim = None
_ram_base = 0


def _vigiar_ram():
    """Depois de cada rodada com busca: gc.collect + malloc_trim (devolve ao
    sistema o que foi liberado) e 1 linha no log quando a RAM fica 5+ MB acima
    da última anotação, com o detalhe que mostra onde ela está."""
    global _ram_base
    gc.collect()          # ciclos de exceção (ver telegram.py) antes: lixo vivo o trim não solta
    if _malloc_trim:
        _malloc_trim(0)
    ram = db.ram_mb()
    if not ram:
        return
    if ram > RAM_MAX:
        # ponytail: rede de segurança p/ vazamento futuro; a linha "RAM subiu" mostra
        # o evento. Aqui (fim da rodada) nada está em voo: sem envio ao Telegram nem
        # escrita no banco pela metade
        logger.critical(f"RAM em {ram} MB (limite {RAM_MAX}{_detalhe_ram()}): reiniciando o processo")
        os._exit(1)        # Restart=on-failure (systemd) / restart: unless-stopped (compose)
    if _ram_base and ram >= _ram_base + 5:
        logger.info(f"RAM subiu: {ram} MB (+{ram - _ram_base} MB desde a última anotação{_detalhe_ram()})")
    if not _ram_base or ram >= _ram_base + 5 or ram < _ram_base:
        _ram_base = ram


def _detalhe_ram() -> str:
    """Onde está a memória: anônima x páginas de arquivo (bibliotecas) e objetos
    Python vivos — separa vazamento em Python, nativo e fragmentação."""
    try:
        st = {k: int(v.split()[0]) >> 10 for k, v in (l.split(":", 1) for l in
              Path("/proc/self/status").read_text().splitlines() if l.startswith("Rss"))}
        return (f"; anônima {st['RssAnon']} MB, arquivos {st['RssFile']} MB, "
                f"{sys.getallocatedblocks() // 1000} mil objetos Python")
    except (OSError, KeyError, ValueError):
        return ""


# ── CHECAGEM DIÁRIA DO FORMATO ────────────────────────────

_canario_proximo = time.monotonic() + 3600        # 1ª: 1 h depois de subir


def _canario():
    """Roda a checagem diária (olx.canario), marca a próxima e avisa o que ela achou."""
    global _canario_proximo
    _canario_proximo = time.monotonic() + 86400
    try:
        lidos, problemas = olx.canario()
    except Exception as e:             # bloqueio/rede: não é formato; tenta em 1 h
        _canario_proximo = time.monotonic() + 3600
        _bloqueio(e)
        (logger.info if isinstance(e, OlxIndisponivel) else logger.warning)(
            f"checagem diária da OLX adiada 1 h: {e!r}")
        return
    if problemas:
        logger.warning("checagem diária da OLX: " + "; ".join(problemas))
        telegram.alertar("olx_canario", "⚠️ Checagem diária da OLX falhou: " + "; ".join(problemas)
                         + ". O bot precisa de ajuste.", 24)
    else:
        logger.info(f"checagem diária da OLX ok: {lidos} anúncios completos, por data, com descrição")


# ── QUEDAS DE PREÇO ───────────────────────────────────────

# Queda de preço que o Telegram não recebeu por falha de rede: o preço novo já está
# no banco (a leitura seguinte não vê mais a queda) e a fila de avaliação não refaz
# este aviso — o alerta sumia. Fica aqui e sai numa volta seguinte.
# ponytail: em memória; reinício com o Telegram fora perde as pendentes. Tabela se acontecer
_quedas_pendentes: list[tuple] = []      # (busca, anuncio_id, anúncio, preço antigo)
_SO_TETO = re.compile(r"\d+% acima do seu teto[^;]*")      # motivo do avaliador sem mais nada


def _enviar_quedas(novas=()):
    """Envia as quedas desta leitura e as que ficaram de voltas anteriores. Na 1ª
    falha de rede as restantes esperam junto (sem gastar um timeout em cada);
    recusa definitiva (4xx) não volta: só o log do envio."""
    # a mais nova de cada anúncio: duas quedas com o Telegram fora = um aviso só
    _quedas_pendentes[:] = {q[1]: q for q in [*_quedas_pendentes, *novas]}.values()
    while _quedas_pendentes:
        # sai da lista ANTES do envio: um aviso que desse exceção ficaria na frente e
        # derrubaria todas as voltas seguintes
        q = busca, anuncio_id, p, antigo = _quedas_pendentes.pop(0)
        if not db.analise_de(anuncio_id):         # apagado enquanto esperava: sem aviso
            continue
        # já avisado com link: a reavaliação (pode virar COMPRAR) não manda de novo
        if telegram.enviar_queda(busca, p, antigo, anuncio_id):
            db.marcar_notificado(anuncio_id)
            logger.info(f"alerta queda enviado: [{busca.get('nome')}] {p['titulo'][:50]} "
                        f"{antigo:.0f} -> {p['preco']:.0f}")
        elif telegram.falha_de_rede():
            _quedas_pendentes.insert(0, q)
            del _quedas_pendentes[:-50]           # ponytail: teto de 50 (as mais novas)
            logger.warning(f"Telegram fora do ar: {len(_quedas_pendentes)} queda(s) de preço "
                           "adiada(s) p/ a próxima volta")
            return


# ── O LAÇO ────────────────────────────────────────────────

ultimo_ciclo = time.monotonic()   # heartbeat lido pelo watchdog do main.py
_metricas_tentativas = 0


def _editada(antes: dict, campos: set) -> bool:
    """A busca foi editada (ou apagada) enquanto a rodada corria?"""
    atual = db.obter_busca(antes["id"])
    return not atual or any(atual.get(k) != antes.get(k) for k in campos)


def processar_busca(busca: dict):
    """Raspa, grava, faz a triagem de identidade e baixa descrições. O STATUS
    não é tocado no início: uma interrupção no meio (timeout, reinício,
    desligamento) deixa a busca exatamente como estava, ainda processável."""
    bid, nome = busca["id"], busca.get("nome", str(busca["id"]))
    fase = busca.get("fase") or "scan"
    # full re-scan diário: renova ultima_vez de TODOS os anúncios (detecção de
    # expirados) e pega o que o monitor não alcança
    if fase == "monitor" and db.full_scan_vencido(bid):
        fase = "scan"
        logger.info(f"[{nome}] full re-scan diário")
    logger.info(f"[{nome}] Iniciando fase: {fase.upper()}")
    _broadcast({"tipo": "busca_status", "busca_id": bid, "status": "rodando"})

    try:
        produtos = raspar_busca(busca, fase)
        brutos = len(produtos)
        produtos = db.sem_removidos(bid, olx.filtrar_produtos(busca, produtos))
        logger.info(f"[{nome}] {len(produtos)} anúncios coletados"
                    + (f" ({brutos - len(produtos)} filtrados)" if brutos != len(produtos) else ""))

        novos, descartados, quedas = 0, 0, []
        for p in produtos:
            anuncio_id, novo, preco_antigo = db.upsert_anuncio(bid, p)
            if novo:
                novos += 1
                # triagem de identidade JÁ na entrada: ~97% dos resultados da OLX
                # são outro produto, e antes cada um custava 1 visita à página
                ok, motivo = avaliador.triagem(busca, p)
                if ok:
                    db.adicionar_fila(anuncio_id, bid, prioridade=1 if fase == "scan" else 2)
                else:
                    descartados += 1
                    db.salvar_analise(anuncio_id, avaliador.excluido(p["titulo"], motivo))
            elif preco_antigo and 0 < p["preco"] < preco_antigo:
                queda = preco_antigo - p["preco"]
                an = db.analise_de(anuncio_id) or {}
                teto = busca.get("preco_max") or 0
                # >=3% E >=R$50 num anúncio já aprovado; ou cruzou o teto do usuário
                # (estava acima, coletado pela margem de 10%, e agora cabe)
                if (queda >= 0.03 * preco_antigo and queda >= 50
                        and an.get("recomendacao") in ("COMPRAR", "VER")) \
                        or (teto and busca.get("tipo") != "imovel" and preco_antigo > teto >= p["preco"]
                            and an.get("decisao") == "APROVADO"
                            # descartado só por estar acima do teto. Defeito grave, golpe
                            # ou só-troca que cruza o teto não é "ENTROU NO SEU TETO"
                            and (an.get("recomendacao") != "IGNORAR"
                                 or _SO_TETO.fullmatch(an.get("motivo") or ""))):
                    quedas.append((busca, anuncio_id, p, preco_antigo))

        logger.info(f"[{nome}] {novos} novos ({descartados} descartados na triagem)")
        _enviar_quedas(quedas)

        # descrição antes da avaliação (novos + backfill), só de quem passou na triagem
        _preencher_descricoes(busca)
        # só agora a OLX "respondeu": página de anúncio bloqueada (403) sem isto
        # zerava o contador a cada rodada e o aviso de 1 h nunca saía
        _olx_respondeu()

        if _editada(busca, db._MUDA_AVALIACAO):
            # os anúncios novos desta rodada foram triados com a busca ANTIGA; o
            # descartado na triagem nem entra na fila e nunca seria reavaliado
            db.reenfileirar_busca(bid)
        if _editada(busca, db._MUDA_SCAN | db._MUDA_MERCADO):
            # a edição já reagendou um scan completo: concluir aqui o desfaria (e
            # mediria o mercado do termo antigo)
            logger.info(f"[{nome}] editada durante a rodada: novo scan já agendado")
            return
        # 1º scan vazio NÃO vira monitor (erro silencioso / busca sem resultado ainda).
        # Conta o que a OLX devolveu, não o que passou nos filtros locais: busca
        # com tudo filtrado refazia o scan completo (25 págs) a cada intervalo.
        # Busca já em monitor cujo resultado ficou vazio conclui o full diário: sem
        # isso ele se repetia a CADA intervalo (centenas de vezes numa busca) e os anúncios
        # dela nunca eram conferidos nem encerrados (ultimo_scan_full parado)
        db.concluir_scan(bid, busca["intervalo_min"],
                         scan_completo=fase == "scan" and (brutos > 0 or busca.get("fase") == "monitor"))
        _broadcast({"tipo": "busca_concluida", "busca_id": bid, "fase": fase,
                    "novos": novos, "total": len(produtos)})
        if db.mercado_vencido(bid):
            _atualizar_mercado(busca)

    except Exception as e:
        logger.error(f"[{nome}] Erro no scraping: {e}")
        db.registrar_erro(bid, busca["intervalo_min"])
        if isinstance(e, OlxIndisponivel):
            _olx_falhou(e)
        # bloqueio pausa tudo e tem o aviso de 1 h; qualquer outra falha (layout de
        # UMA categoria mudou, rede) avisa após 6 h — antes, "layout mudou" de uma
        # busca ficava mudo se as outras lessem normal (zeravam o contador global)
        cidade = busca.get("tipo") == "imovel" and avaliador._extras(busca).get("cidade")
        if isinstance(e, LocalDesconhecido) or (cidade and not busca.get("ultimo_scan")
                                                and not isinstance(e, OlxIndisponivel)):
            # nome de cidade errado: a OLX ora ignora o local, ora devolve erro 5xx.
            # Busca que nunca leu nada avisa já (as outras falhas esperam 6 h)
            telegram.alertar(
                f"local:{bid}",
                f"⚠️ <b>{telegram.esc(nome)}</b>: a OLX não reconheceu a cidade "
                f"“{telegram.esc(cidade)}” — confira o nome e o estado "
                f"({telegram.esc(str(e)[:80])})", 24)
        elif not _bloqueio(e) and db.sem_sucesso_ha(bid, 6):
            telegram.alertar(
                f"falha:{bid}",
                f"⚠️ <b>{telegram.esc(nome)}</b> está falhando há mais de 6 h: "
                f"{telegram.esc(type(e).__name__)}: {telegram.esc(str(e)[:150])}")
        _broadcast({"tipo": "busca_status", "busca_id": bid, "status": "erro"})


def ciclo(timeout_busca: float = 900, maximo: int | None = None) -> float:
    """Uma volta: buscas vencidas (até `maximo`, as mais atrasadas primeiro; pedido
    do usuário — busca nova, "varrer agora", retomar — na frente), depois a fila de
    avaliação. Devolve quantos segundos esperar até a próxima volta."""
    global ultimo_ciclo
    if _quedas_pendentes:
        _enviar_quedas()
    # numa onda de bloqueios a pausa chega a 60 min, e a próxima tentativa (que é
    # quem dá o aviso de 1 h sem ler) fica longe: o aviso sai daqui, na hora certa.
    # Só na onda (2+ bloqueios seguidos): um 403 isolado continua sem alarmar
    if _olx_bloqueios >= 2 and _olx_falha_desde is not None and time.monotonic() < _olx_pausa_ate:
        _avisar_olx_fora()
    vencidas = db.buscas_para_processar() if time.monotonic() >= _olx_pausa_ate else []
    buscas = vencidas[:maximo]
    # Buscas que vencem juntas (todas, depois de uma pausa por bloqueio) saíam em
    # rajada: dezenas de buscas em ~1 min, e o Cloudflare respondia com 403 — que pausava
    # tudo por 15 min e juntava as buscas de novo (vários bloqueios por dia). O laço faz
    # uma por volta, num passo que dá conta de TODAS as ativas em 80% do intervalo delas.
    # O passo saía das vencidas: com 70 buscas ele só encurtava depois de ~60 atrasadas,
    # e cada uma acabava lida na metade da frequência pedida
    inicio = time.monotonic()
    por_minuto = sum(1 / b["intervalo_min"] for b in db.buscas_ativas())
    passo = min(PAUSA_ENTRE_BUSCAS, 48 / por_minuto) if por_minuto else PAUSA_ENTRE_BUSCAS
    for busca in buscas:
        if time.monotonic() < _olx_pausa_ate:      # a anterior levou 403 agora
            break
        # relida: a lista é do início do ciclo, e a busca pode ter sido pausada,
        # apagada ou editada enquanto as anteriores rodavam
        busca = db.obter_busca(busca["id"])
        if not busca or busca["status"] == "pausada":
            continue
        ultimo_ciclo = time.monotonic()           # heartbeat por busca, não por ciclo
        try:
            # 15 min por busca: uma travada não congela o resto p/ sempre
            espera.com_prazo(timeout_busca, processar_busca, busca)
        except espera.PrazoEstourado:
            # antes o estouro saía do for: as buscas seguintes eram puladas
            # e esta ficava sem proximo_scan
            logger.error(f"[{busca['nome']}] estourou {timeout_busca:.0f} s — "
                         "próxima tentativa no intervalo")
            db.registrar_erro(busca["id"], busca["intervalo_min"])
    if time.monotonic() >= _olx_pausa_ate:
        ultimo_ciclo = time.monotonic()
        try:
            espera.com_prazo(300, _conferir_no_ar)
        except espera.PrazoEstourado:
            logger.warning("conferência dos anúncios no ar passou de 5 min; continua na próxima volta")
    if time.monotonic() >= max(_canario_proximo, _olx_pausa_ate):
        _canario()
    # Xianyu: independente da pausa da OLX (outro site); uma busca por volta, no máx. 5 min
    ultimo_ciclo = time.monotonic()
    try:
        espera.com_prazo(300, xianyu.ciclo)
    except espera.PrazoEstourado:
        logger.warning("busca do Xianyu passou de 5 min; continua na próxima volta")
    # vagas remotas: algumas unidades de leitura por volta (o módulo tem orçamento próprio);
    # o prazo vale entre as requisições
    ultimo_ciclo = time.monotonic()
    try:
        espera.com_prazo(120, vagas.ciclo)
    except espera.PrazoEstourado:
        logger.warning("leitura de vagas passou de 2 min; continua na próxima volta")
    avaliador.processar_fila(telegram)
    global _metricas_tentativas
    if db.manutencao_diaria():
        _metricas_tentativas = 3
    if _metricas_tentativas:
        # a faxina já marcou o dia como feito: se a foto falhasse aqui, só haveria
        # outra chance 24 h depois (um dia sem foto). Tenta nas próximas voltas
        try:
            avaliador.registrar_metricas()
            _metricas_tentativas = 0
        except Exception:
            _metricas_tentativas -= 1
            logger.exception(f"foto diária das métricas falhou ({_metricas_tentativas} tentativa(s) restantes)")
    if buscas:
        _vigiar_ram()
    # de início a início: o tempo da própria leitura não atrasa a fila
    return max(5, passo - (time.monotonic() - inicio))


def laco():
    """O laço principal: uma volta atrás da outra, até o main.py mandar parar
    (a espera levanta espera.Encerrar)."""
    global ultimo_ciclo
    logger.info("Monitor iniciado.")
    while True:
        ultimo_ciclo = time.monotonic()
        pausa = PAUSA_ENTRE_BUSCAS
        try:
            pausa = ciclo(maximo=1)
        except Exception:
            logger.exception("Erro no laço do monitor")
        espera.dormir(pausa)
