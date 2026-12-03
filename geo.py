"""
geo.py — raio de imóvel: onde fica cada CEP e cada bairro

As coordenadas vêm do cadastro de endereços do Censo 2022 do IBGE (CNEFE, 1
arquivo por cidade, baixado 1x); um serviço de CEP e o OpenStreetMap (Nominatim)
cobrem o que faltar. Tudo fica guardado na tabela `locais`.
"""
import logging
import re
import time

from curl_cffi import CurlECode, CurlOpt
from curl_cffi.requests import Session
from curl_cffi.requests.exceptions import RequestException

import avaliador
import banco as db
import espera

logger = logging.getLogger(__name__)

GEOCODER = "https://nominatim.openstreetmap.org/search"
GEOCODER_CEP = "https://cep.awesomeapi.com.br/json/"
IBGE_MUNICIPIOS = "https://servicodados.ibge.gov.br/api/v1/localidades/estados/{uf}/municipios"
IBGE_ENDERECOS = ("https://ftp.ibge.gov.br/Cadastro_Nacional_de_Enderecos_para_Fins_Estatisticos/"
                  "Censo_Demografico_2022/Arquivos_CNEFE/CSV/Municipio/")
IBGE_MAX_MB = 250          # zip da cidade (uma capital média tem ~20 MB)


def _sessao(**kw) -> Session:
    """Sessão comum (sem imitar navegador: aqui ninguém bloqueia), com o
    User-Agent que identifica o programa, como o OpenStreetMap pede."""
    return Session(headers={"User-Agent": "monitor-olx/1.0"}, **kw)


http = _sessao()           # serviço de CEP e mapa; só a thread do monitor usa


def _consultar_mapa(consulta: str):
    r = http.get(GEOCODER, params={"q": consulta, "format": "json", "limit": 1, "countrycodes": "br"},
                 timeout=15)
    r.raise_for_status()
    achados = r.json()
    return (float(achados[0]["lat"]), float(achados[0]["lon"])) if achados else (None, None)


class _LimiteCep(Exception):
    pass


_cep_pausa_ate = 0.0        # o serviço gratuito limita as consultas (429): espera 1 h


def _consultar_cep(cep: str):
    r = http.get(GEOCODER_CEP + cep, timeout=15)
    if r.status_code in (400, 404):
        return None, None
    if r.status_code == 429:
        raise _LimiteCep()
    r.raise_for_status()
    d = r.json()
    return (float(d["lat"]), float(d["lng"])) if d.get("lat") and d.get("lng") else (None, None)


def _geocodificar_cep(busca: dict, cep: str):
    """Busca com raio: coordenadas do CEP do anúncio (1x por CEP). A mais de 100 km
    do ponto de referência é erro da base: vale como não achado e fica o bairro.
    Falha de rede não grava nada."""
    global _cep_pausa_ate
    centro = avaliador._extras(busca).get("centro")
    if busca.get("tipo") != "imovel" or not centro or not cep or db.coords_local(f"cep:{cep}") is not None \
            or time.monotonic() < _cep_pausa_ate:
        return
    try:
        lat, lon = _consultar_cep(cep)
    except _LimiteCep:
        _cep_pausa_ate = time.monotonic() + 3600
        logger.info("serviço de CEP no limite de consultas: 1 h só com o centro do bairro")
        return
    except Exception as e:
        logger.warning(f"geocodificação do CEP falhou: {e!r}")
        return
    db.salvar_coords(f"cep:{cep}", lat, lon)
    if lat is not None and (avaliador.distancia_km(busca, {"cep": cep}) or 0) > 100:
        db.salvar_coords(f"cep:{cep}", None, None)


def _baixar_ibge(uf: str, cidade: str) -> list[tuple]:
    """Do IBGE, sem limite de consultas: os municípios do estado e, do cadastro de
    endereços do Censo 2022 da cidade (1 zip, lido em fluxo e apagado), o centro de
    cada CEP e de cada localidade (bairro). -> [(chave, lat, lon)] p/ a tabela
    `locais`. Numa capital: ~780 mil endereços -> ~13 mil CEPs, em ~3 s."""
    import csv
    import io
    import tempfile
    import zipfile
    ceps, locais = {}, {}
    # o limite de tamanho é do próprio curl: recusa pelo Content-Length antes de
    # baixar e, se o servidor não o mandar, corta o download ao passar do limite
    with tempfile.TemporaryFile() as tmp, _sessao(curl_options={CurlOpt.MAXFILESIZE_LARGE: IBGE_MAX_MB << 20}) as ibge:
        muns = ibge.get(IBGE_MUNICIPIOS.format(uf=uf.upper()), timeout=30).json()
        linhas = [(f"mun:{uf}|{avaliador.norm(m['nome'])}", None, None) for m in muns]
        alvo = next((m for m in muns if avaliador._palavras(m["nome"]) == avaliador._palavras(cidade)), None)
        if not alvo:
            return linhas
        pasta = f"{IBGE_ENDERECOS}{str(alvo['id'])[:2]}_{uf.upper()}/"
        m = re.search(rf'href="({alvo["id"]}_[^"]+\.zip)"', ibge.get(pasta, timeout=30).text)
        if not m:
            return linhas
        try:        # em fluxo, direto p/ o arquivo temporário: o zip nunca fica inteiro na memória
            ibge.get(pasta + m.group(1), timeout=120, content_callback=tmp.write).raise_for_status()
        except RequestException as e:
            if e.code != CurlECode.FILESIZE_EXCEEDED:
                raise
            logger.info(f"cadastro de endereços de {cidade} grande demais: fica o serviço de CEP")
            return linhas
        with zipfile.ZipFile(tmp) as z, z.open(z.namelist()[0]) as f:
            leitor = csv.reader(io.TextIOWrapper(f, encoding="utf-8"), delimiter=";")
            cab = next(leitor)
            ic, il, ila, ilo = (cab.index(k) for k in ("CEP", "DSC_LOCALIDADE", "LATITUDE", "LONGITUDE"))
            for linha in leitor:
                try:
                    lat, lon = float(linha[ila]), float(linha[ilo])
                except (ValueError, IndexError):
                    continue
                for d, k in ((ceps, linha[ic]), (locais, avaliador.norm(linha[il]).strip())):
                    if k:
                        v = d.setdefault(k, [0.0, 0.0, 0])
                        v[0] += lat; v[1] += lon; v[2] += 1
    cid = avaliador.norm(alvo["nome"]).strip()
    linhas += [(f"cep:{k}", v[0] / v[2], v[1] / v[2]) for k, v in ceps.items() if re.fullmatch(r"\d{8}", k)]
    linhas += [(f"{uf}|{cid}|{k}", v[0] / v[2], v[1] / v[2]) for k, v in locais.items()]
    return linhas


def _carregar_ibge(busca: dict):
    """1x por cidade (marcador em `locais`); falha de rede tenta de novo na próxima rodada."""
    uf, cidade = avaliador.norm(busca.get("estado")), avaliador._extras(busca).get("cidade")
    if not cidade or uf in ("", "brasil"):
        return
    marca = f"ibge:{uf}|{avaliador._palavras(cidade)}"
    if db.coords_local(marca) is not None:
        return
    try:
        linhas = _baixar_ibge(uf, cidade)
    except Exception as e:
        logger.warning(f"cadastro de endereços do IBGE ({cidade}): {e!r}")
        return
    db.salvar_coords_lote(linhas + [(marca, 1.0, 1.0)])
    db.reavaliar_imoveis()
    avaliador._nomes_cache.clear()
    logger.info(f"IBGE: {sum(1 for l in linhas if l[0].startswith('cep:'))} CEPs e "
                f"{sum(1 for l in linhas if l[0].count('|') == 2)} localidades de {cidade} guardados")


def _geocodificar(busca: dict, ads: list[dict]):
    """Busca com raio: acha (1x, guardado p/ sempre) o centro de cada bairro novo
    no OpenStreetMap — 1 consulta por segundo, como o serviço pede. Resultado a
    mais de 100 km do ponto de referência é homônimo de outra cidade: conta como
    não achado. Falha de rede não grava nada (tenta na próxima rodada) e o
    anúncio passa sem a distância."""
    extras = avaliador._extras(busca)
    if busca.get("tipo") != "imovel":
        return
    _carregar_ibge(busca)          # também sem raio: é quem diz se o texto cita outro lugar
    if not extras.get("centro"):
        return
    uf = busca.get("estado") or ""
    for chave in dict.fromkeys(avaliador.chave_local(uf, a) for a in ads):
        if not chave or db.coords_local(chave) is not None:
            continue
        _, cidade, bairro = chave.split("|")
        try:
            lat, lon = _consultar_mapa(f"{bairro}, {cidade}, {uf}, Brasil")
        except Exception as e:
            logger.warning(f"geocodificação de '{bairro}' falhou: {e!r}")
            return
        db.salvar_coords(chave, lat, lon)
        d = avaliador.distancia_km(busca, {"local": f"{cidade}, {bairro}"}) if lat is not None else None
        if d is not None and d > 100:
            db.salvar_coords(chave, None, None)
        espera.dormir(1.1)

