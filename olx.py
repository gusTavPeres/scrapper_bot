"""
olx.py — leitura da OLX: sessão HTTP, URL e filtros da busca, anúncios e descrição

Extração SEM navegador: HTTP com impressão TLS de Chrome (curl_cffi — um cliente
HTTP comum leva 403 do Cloudflare). A busca vem do payload RSC do Next.js
(header `RSC: 1`: só os dados, 3,4x menor que o HTML, anúncios idênticos em 12
páginas testadas); se não vier, o mesmo JSON é lido dos <script>
self.__next_f.push do HTML. A descrição vem do JSON-LD da página do anúncio
(lá o RSC é ignorado). OLX não manda ETag/Last-Modified (no-store): sem
requisição condicional possível — o incremental é o monitor parar no conhecido.
Sem flight data = falha explícita (OlxIndisponivel), nunca raspar às cegas:
o fallback CSS antigo escondeu por meses que só ~5 de 50 anúncios entravam.
"""
import html
import json
import logging
import re
import time
from datetime import datetime
from urllib.parse import quote

from curl_cffi.requests import Session

import avaliador
import espera
import telegram
from validacao import FUSO

logger = logging.getLogger(__name__)


class OlxIndisponivel(Exception):
    """403 do Cloudflare ou página sem flight data (layout mudou)."""


class LocalDesconhecido(Exception):
    """A OLX não reconheceu a cidade da busca de imóvel."""


class AnuncioRemovido(Exception):
    """A página do anúncio respondeu 410 (Gone): o anúncio saiu da OLX."""


# ── EXTRAÇÃO ──────────────────────────────────────────────

_RE_SCRIPT = re.compile(r"<script[^>]*>(.*?)</script>", re.S)
_RE_LDJSON = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S)
_JSON = json.JSONDecoder()


def _extrair_preco(texto) -> float:
    if isinstance(texto, bool) or not texto:
        return 0.0
    if isinstance(texto, (int, float)):          # número já pronto: "1500.5" não é 15005
        return float(texto)
    nums = re.sub(r"[^\d,]", "", str(texto)).replace(",", ".")
    try:
        return float(nums)
    except Exception:
        return 0.0


def _achar_array_json(texto: str, chave: str):
    """Acha `chave` no texto e parseia o array JSON que a segue. Retorna list ou
    None. raw_decode lê só aquele valor (em C: 11x mais rápido que casar
    colchetes em Python, ~7 ms -> 0,6 ms numa página de 50 anúncios)."""
    # só se o VALOR da chave for uma lista ("ads": null seguido de outra lista
    # qualquer não pode virar a lista de anúncios)
    m = re.search(re.escape(chave) + r"\s*:\s*\[", texto)
    if not m:
        return None
    try:
        return _JSON.raw_decode(texto, m.end() - 1)[0]
    except ValueError:
        return None


def _mapear_flight_ad(ad: dict) -> dict | None:
    """Um anúncio do JSON da OLX -> dict do upsert_anuncio. None se incompleto
    (inclui os espaços de propaganda, que vêm só com advertisingId). Cada campo
    tem o tipo checado: formato inesperado vira vazio, não exceção."""
    if not isinstance(ad, dict):
        return None
    url, titulo = ad.get("url"), ad.get("subject")
    if not (isinstance(url, str) and url and isinstance(titulo, str) and titulo.strip()):
        return None
    d = lambda k: ad.get(k) if isinstance(ad.get(k), dict) else {}
    lista = lambda k: ad.get(k) if isinstance(ad.get(k), list) else []
    texto = lambda k: ad.get(k).strip() if isinstance(ad.get(k), str) else ""
    preco = _extrair_preco(ad.get("price") or ad.get("priceValue"))
    atributos = []
    if texto("oldPrice"):
        atributos.append(f"Preço anterior: {texto('oldPrice')} (baixou)")
    # 12: imóvel traz condomínio, IPTU, área, quartos, banheiros, vagas e os detalhes
    for p in lista("properties")[:12]:
        if isinstance(p, dict) and p.get("label") and p.get("value") \
                and p.get("name") != "category":
            atributos.append(f"{p['label']}: {p['value']}")
    try:
        data = (datetime.fromtimestamp(int(ad["date"]), FUSO).isoformat(timespec="seconds")
                if ad.get("date") else "")
    except Exception:
        data = ""
    categoria = texto("category") or texto("categoryName")
    # imóvel: venda e aluguel vêm na MESMA categoria ("Apartamentos"); separar
    # deixa a mediana e o /categorias com sentido (aluguel 3 mil x venda 1 milhão)
    for p in lista("properties"):
        if isinstance(p, dict) and p.get("name") == "real_estate_type" and categoria \
                and (m := re.match(r"(Venda|Aluguel) - ", str(p.get("value")))):
            categoria += f" ({m.group(1).lower()})"
    imgs = lista("images")
    imagem = imgs[0].get("original") if imgs and isinstance(imgs[0], dict) else ""
    entrega = bool(d("olxDelivery").get("enabled") or ad.get("olxDeliveryBadgeEnabled") is True)
    return {
        "url":            url,
        "list_id":        ad.get("listId") if isinstance(ad.get("listId"), (int, str)) else None,
        "titulo":         titulo.strip(),
        "preco":          preco,
        "data_postagem":  data,
        "local":          texto("location"),
        "envio":          "com_envio" if entrega else "sem_envio",
        "vendedor":       "loja" if ad.get("professionalAd") is True else "particular",
        "imagem":         imagem if isinstance(imagem, str) else "",
        "atributos":      " · ".join(atributos),
        "categoria":      categoria,
        "olx_pay":        bool(d("olxPay").get("enabled") or ad.get("olxPayBadgeEnabled") is True),
        "descricao":      "",
    }


def _texto_flight(scripts: list[str]) -> str:
    """Junta os chunks de `self.__next_f.push([1,"..."])` dos <script> inline.
    O array self.__next_f em RUNTIME vem vazio (o Next consome após hidratar) —
    ler dele fez o bot cair no fallback CSS por meses (~5 de 50 anúncios/pág)."""
    dec = json.JSONDecoder()
    partes = []
    for s in scripts:
        pos = 0
        while (i := s.find("self.__next_f.push(", pos)) >= 0:
            pos = i + 19
            try:
                arr, _ = dec.raw_decode(s, pos)
            except ValueError:
                continue
            if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], str):
                partes.append(arr[1])
    return "".join(partes)


def extrair_anuncios(pagina_html: str) -> list[dict] | None:
    """Do HTML: junta o flight data dos <script> e lê os anúncios."""
    return _anuncios_do_flight(
        _texto_flight([s for s in _RE_SCRIPT.findall(pagina_html) if "__next_f" in s]))


def _anuncios_do_flight(texto: str) -> list[dict] | None:
    """None = SEM flight data (layout mudou). [] = busca sem resultados (os
    cards visíveis são recomendações fora da busca — nunca ingerir)."""
    if len(texto) < 1000:
        return None
    if '"ads"' not in texto:
        # busca vazia vem com "ads":[] e totalOfAds 0; sem a lista E sem o total
        # zerado = formato novo. Tratar como "vazia" deixaria o bot cego em silêncio
        return [] if re.search(r'"totalOfAds"\s*:\s*0\b', texto) else None
    lista = _achar_array_json(texto, '"ads"')
    if lista is None and re.search(r'"ads"\s*:\s*\[', texto):
        return None        # lista que abre e não fecha = resposta truncada, não "fim"
    produtos = []
    for ad in lista or []:
        try:
            if (p := _mapear_flight_ad(ad)):
                produtos.append(p)
        except Exception as e:      # 1 anúncio fora do formato não derruba a página
            logger.warning(f"anúncio ignorado (formato inesperado): {e!r}")
    return produtos


def _achar_chave(obj, chave: str):
    """Primeiro valor string não vazio de `chave` em qualquer nível do JSON."""
    if isinstance(obj, dict):
        if isinstance(obj.get(chave), str) and obj[chave].strip():
            return obj[chave]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            if (achado := _achar_chave(v, chave)):
                return achado
    return None


def extrair_descricao(pagina_html: str) -> str:
    """Descrição do anúncio pelo JSON-LD (schema.org) da página. Produto traz
    no topo; carro vem como Person > makesOffer > ... > description."""
    for bloco in _RE_LDJSON.findall(pagina_html):
        try:
            desc = _achar_chave(json.loads(bloco), "description")
        except ValueError:
            continue
        if desc:
            txt = re.sub(r"<br\s*/?>", "\n", desc)
            return html.unescape(re.sub(r"<[^>]+>", " ", txt)).strip()[:2000]
    return ""


def _extrair_cep(pagina_html: str) -> str:
    m = re.search(r'"(?:postalCode|zipcode)"\s*:\s*"(\d{5})-?(\d{3})"', pagina_html)
    return m.group(1) + m.group(2) if m else ""


def extrair_perfil(pagina_html: str) -> dict | None:
    """Histórico público do vendedor (página /perfil/<conta>): vendas pela Garantia da
    OLX, canceladas, nota e anúncios. None = a página não trouxe."""
    t = html.unescape(pagina_html).replace('\\"', '"')
    n = lambda k: int(m.group(1)) if (m := re.search(rf'"{k}":(\d+)', t)) else None
    if n("salesAmounts") is None:
        return None
    nota = re.search(r'"averageRating":([\d.]+)', t)
    desde = re.search(r"Na OLX desde ([a-zç]+ de \d{4})", t)      # a 1ª é a do dono do perfil
    return {"vendas": n("salesAmounts"), "canceladas": n("canceledSalesAmounts") or 0,
            "no_ar": n("publishedAdsCount") or 0, "em_90_dias": n("ads90DaysHistoryCount") or 0,
            "nota": float(nota.group(1)) if nota else 0, "avaliacoes": int(m.group(1)) if (
                m := re.search(r'"averageRating":[\d.]+,"totalElements":(\d+)', t)) else 0,
            "desde": desde.group(1) if desde else ""}


_perfis: dict[str, tuple[float, dict | None]] = {}       # conta -> (quando, perfil): 1 leitura por dia
_perfil_pausa_ate = 0.0            # /perfil/ bloqueado: 1 h sem tentar (as buscas seguem)


def perfil_do_vendedor(sessao, pagina_html: str) -> dict | None:
    """Perfil de quem anunciou, a partir da página do anúncio. É um extra: qualquer
    falha vira None e o anúncio segue sem ele."""
    global _perfil_pausa_ate
    m = re.search(r'publicAccountId\W{1,8}([0-9a-f]{8}-[0-9a-f-]{27})', html.unescape(pagina_html))
    if not m:
        return None
    agora, conta = time.monotonic(), m.group(1)
    if conta not in _perfis or agora - _perfis[conta][0] > 86400:
        if agora < _perfil_pausa_ate:
            return None
        if len(_perfis) > 500:
            _perfis.clear()
        try:
            espera.dormir(1.0)
            _perfis[conta] = (agora, extrair_perfil(_baixar(sessao, f"https://www.olx.com.br/perfil/{conta}").text))
        except OlxIndisponivel as e:       # não pode pausar as buscas nem perder a descrição já lida
            _perfil_pausa_ate = agora + 3600
            logger.warning(f"perfil do vendedor bloqueado, 1 h sem tentar: {e}")
            return None
        except Exception as e:
            logger.debug(f"perfil do vendedor: {e!r}")
            return None
    return _perfis[conta][1]


# ── REQUISIÇÕES ───────────────────────────────────────────

def _sessao() -> Session:
    return Session(impersonate="chrome")


def _baixar(sessao, url: str, **kw):
    espera.conferir()                  # prazo da busca e pedido de saída: antes de cada requisição
    r = sessao.get(url, timeout=30, **kw)
    if r.status_code in (403, 429):
        raise OlxIndisponivel(f"{r.status_code} ({'bloqueio' if r.status_code == 403 else 'limite de requisições'}) em {url}")
    if r.status_code == 410:
        raise AnuncioRemovido(url)
    r.raise_for_status()
    return r


def _status_anuncio(sessao, url: str) -> int | None:
    """Só o cabeçalho da página do anúncio (HEAD: 0 bytes, contra 500-750 KB da
    página). 410 = removido; 200 = no ar; None = rede falhou (tenta outra hora)."""
    espera.conferir()
    try:
        r = sessao.head(url, timeout=15, allow_redirects=False)
    except Exception as e:
        logger.debug(f"conferência {url[:60]}: {e!r}")
        return None
    if r.status_code in (403, 429):
        raise OlxIndisponivel(f"{r.status_code} ({'bloqueio' if r.status_code == 403 else 'limite de requisições'}) em {url}")
    return r.status_code


def _faltando(texto: str, lidos: int, url: str) -> str | None:
    """A OLX declara o total da busca (totalOfAds/pageSize): página que deveria
    trazer N anúncios e rendeu bem menos = campo renomeado ou formato novo. É o
    defeito silencioso: o bot já passou meses lendo 5 de 50 sem nenhum erro."""
    total, tam = re.search(r'"totalOfAds"\s*:\s*(\d+)', texto), re.search(r'"pageSize"\s*:\s*(\d+)', texto)
    if not (total and tam):
        return None
    pagina = int(m.group(1)) if (m := re.search(r"[?&]o=(\d+)", url)) else 1
    esperado = max(0, min(int(tam.group(1)), int(total.group(1)) - (pagina - 1) * int(tam.group(1))))
    if esperado >= 5 and lidos < 0.8 * esperado:
        return f"a OLX declarou {esperado} anúncios na página e o bot leu só {lidos}"
    return None


def _pagina_de_busca(sessao, url: str, exige: str = "") -> list[dict] | None:
    """Payload RSC (3,4x menor) e, se não vier no formato esperado, o HTML.
    Confere o lido com o total que a própria OLX declara. `exige`: filtro que a
    OLX tem de ecoar na resposta (cidade): nome errado ela ignora em silêncio e
    devolve o Brasil inteiro."""
    # "&_rsc" já na URL: sem ele a OLX responde 307 p/ a mesma URL com "&_rsc" e
    # cada página custava 2 requisições (medido: 0,24 s e 1 ida ao Cloudflare a mais)
    r = _baixar(sessao, url + "&_rsc", headers={"RSC": "1"})
    texto = r.text if "x-component" in (r.headers.get("content-type") or "") else ""
    ads = _anuncios_do_flight(texto) if texto else None
    if ads is None:
        html_ = _baixar(sessao, url).text
        texto = _texto_flight([s for s in _RE_SCRIPT.findall(html_) if "__next_f" in s])
        ads = _anuncios_do_flight(texto)
    if ads is not None and exige and not re.search(r'"loc_(?:municipality|neighbourhood)_id"', texto):
        raise LocalDesconhecido("a resposta veio sem o filtro de local")
    if ads is not None and (falta := _faltando(texto, len(ads), url)):
        logger.warning(f"formato da OLX: {falta} ({url})")
        telegram.alertar("olx_formato",
                         f"⚠️ A OLX pode ter mudado o formato: {falta}. Anúncios podem "
                         "estar passando sem alerta — o bot precisa de ajuste.", 24)
    return ads


# ── URL E FILTROS ─────────────────────────────────────────

def _montar_url(busca: dict, pagina: int, teto: bool = True) -> str:
    estado   = busca.get("estado") or "brasil"
    termo    = quote(avaliador.termo_de_busca(busca.get("termo") or ""))
    preco_min = busca.get("preco_min") or 0
    preco_max = busca.get("preco_max") or 0
    vendedor  = busca.get("filtro_vendedor") or "qualquer"

    # sf=1 = ordem por DATA (verificado no campo "sort" do JSON da OLX). O
    # antigo sf=3 era "relevance": o monitor (págs 1-2) nunca via os novos.
    # A ordenação escolhida pelo usuário não importa: o scan lê tudo e o
    # monitor só faz sentido por data.
    params = "&sf=1"
    if preco_min > 0: params += f"&ps={int(preco_min)}"
    # até 10% acima do teto também é coletado e avisado (com nota pior)
    if preco_max > 0 and teto:          # sem teto: medição do mercado (_atualizar_mercado)
        params += f"&pe={round(preco_max * (1 + avaliador.ACIMA_DO_TETO))}"
    # semântica REAL da OLX (verificada): f=p -> particular, f=c -> loja/comercial
    if vendedor == "particular": params += "&f=p"
    elif vendedor == "loja":     params += "&f=c"

    # a busca geral (/brasil?q=) alcança TODAS as categorias, carros e imóveis
    # inclusive; a URL da categoria serve p/ os filtros
    # dela (ano rs/re) e p/ "carro sem modelo" = categoria inteira
    tipo = busca.get("tipo", "produto")
    extras = busca.get("filtros_extra") or {}
    if isinstance(extras, str):
        try:
            extras = json.loads(extras)
        except Exception:
            extras = {}
    uf = f"/estado-{estado}" if estado != "brasil" else ""
    if tipo == "carro":
        base = f"https://www.olx.com.br/autos-e-pecas/carros-vans-e-utilitarios{uf}"
        if extras.get("ano_min"):
            params += f"&rs={extras['ano_min']}"
        if extras.get("ano_max"):
            params += f"&re={extras['ano_max']}"
    elif tipo == "imovel":
        # formato verificado na OLX: /imoveis/<aluguel|venda>[/apartamentos|/casas]
        # /estado-uf[/cidade[/bairro]]. Região ("grande-sao-paulo") não
        # existe mais: a OLX redireciona p/ o estado inteiro
        seg = {"apartamento": "/apartamentos", "casa": "/casas"}.get(extras.get("imovel"), "")
        base = f"https://www.olx.com.br/imoveis/{extras.get('negocio') or 'aluguel'}{seg}{uf}"
        if extras.get("cidade") and uf:
            base += "/" + _slug(extras["cidade"])
            bairros = extras.get("bairros") or []
            # 1 bairro: direto na URL; vários: a cidade toda e o filtro local escolhe
            # (bairro que a OLX não reconhece ela ignora: o filtro local garante)
            if len(bairros) == 1:
                base += "/" + _slug(bairros[0])
        if extras.get("quartos_min") or extras.get("quartos_max"):   # lista: "ros" repetido (5 = "5 ou mais")
            params += "".join(f"&ros={n}" for n in range(min(extras.get("quartos_min") or 1, 5),
                                                         min(extras.get("quartos_max") or 5, 5) + 1))
        if extras.get("vagas_min"):
            params += "".join(f"&gsp={n}" for n in range(min(extras["vagas_min"], 5), 6))
        if extras.get("area_min"):
            params += f"&ss={extras['area_min']}"
    else:
        # /go?q= devolve 0 resultados + 80 recomendações
        base = f"https://www.olx.com.br{uf or '/brasil'}"
    q = f"q={termo}&" if termo else ""     # carro sem modelo = categoria inteira
    return f"{base}?{q}o={pagina}{params}"


def _slug(nome: str) -> str:
    """'São José dos Campos' -> 'sao-jose-dos-campos' (como a OLX escreve na URL)."""
    return re.sub(r"[^a-z0-9]+", "-", avaliador.norm(nome)).strip("-")


def filtrar_produtos(busca: dict, produtos: list[dict]) -> list[dict]:
    """Aplica faixa de preço, envio, vendedor e garantia da busca. A URL da OLX
    já filtra preço/vendedor (o pós-filtro é a rede de segurança); envio e
    garantia não existem na URL (o parâmetro olx_pay_and_ship é ignorado pela OLX — verificado)."""
    pmin = busca.get("preco_min") or 0
    pmax = busca.get("preco_max") or 0
    fe = busca.get("filtro_envio") or "qualquer"
    garantia = (busca.get("garantia") or "").lower()
    if busca.get("tipo") == "imovel":
        garantia = ""                       # Garantia da OLX é de produto
    out = []
    for p in produtos:
        preco = p.get("preco") or 0
        if preco:                       # preço 0 = "a combinar" -> deixa o avaliador julgar
            if pmin and preco < pmin:
                continue
            if avaliador.excesso_do_teto(preco, pmax) is None:      # mais de 10% acima do teto
                continue
        if busca.get("tipo") == "imovel":
            if not avaliador.passa_filtros_imovel(busca, p)[0]:
                continue
            fe = "qualquer"                 # imóvel não tem envio
        if fe == "frete_gratis" and p.get("envio") not in ("frete_gratis", "com_envio"):
            continue
        if fe == "com_envio" and p.get("envio") == "sem_envio":
            continue
        if fe == "sem_envio" and p.get("envio") != "sem_envio":
            continue
        fv = busca.get("filtro_vendedor") or "qualquer"
        if fv in ("particular", "loja") and p.get("vendedor") and p["vendedor"] != fv:
            continue
        if garantia and "olx_pay" in p:
            if not p["olx_pay"] or ("entrega" in garantia and p.get("envio") == "sem_envio"):
                continue
        if not _passa_filtros_carro(busca, p):
            continue
        out.append(p)
    return out


def _passa_filtros_carro(busca: dict, p: dict) -> bool:
    """Pós-filtros determinísticos de carro (ano/km/motor) sobre título+atributos.
    Info ausente no anúncio -> passa (o avaliador decide com as instruções)."""
    extras = busca.get("filtros_extra") or {}
    if isinstance(extras, str):
        try:
            extras = json.loads(extras)
        except Exception:
            extras = {}
    if not extras:
        return True
    titulo = p.get("titulo") or ""
    texto = f"{titulo} {p.get('atributos') or ''}".lower()

    anos = re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", titulo)
    if anos and (extras.get("ano_min") or extras.get("ano_max")):
        ano = int(anos[-1])          # padrão OLX: ano no fim do título
        if extras.get("ano_min") and ano < extras["ano_min"]:
            return False
        if extras.get("ano_max") and ano > extras["ano_max"]:
            return False

    if extras.get("km_max"):
        # atributo da OLX vem "Quilometragem: 150000" (sem sufixo km)
        m = (re.search(r"quilometragem:\s*([\d.]{1,9})", texto)
             or re.search(r"([\d.]{2,7})\s*km\b", texto))
        if m:
            try:
                if int(m.group(1).replace(".", "")) > extras["km_max"]:
                    return False
            except ValueError:
                pass

    if extras.get("motor"):
        litragens = re.findall(r"\b(\d\.\d)\b", titulo)
        if litragens and extras["motor"] not in litragens:
            return False
    return True


# ── CANÁRIO ───────────────────────────────────────────────

# Checagem diária da OLX numa busca ampla e estável: pega mudança de formato
# mesmo com as buscas do usuário quietas (preço que some, descrição que sai
# vazia, ordenação que muda — tudo isso falhava em silêncio). 2 requisições/dia
CANARIO_URL = "https://www.olx.com.br/brasil?q=geladeira&o=1&sf=1"


def canario() -> tuple[int, list[str]]:
    """Lê a busca ampla e a página de 1 anúncio dela -> (anúncios lidos, problemas
    de formato). Bloqueio e falha de rede saem como exceção: não são formato."""
    with _sessao() as sessao:
        ads = _pagina_de_busca(sessao, CANARIO_URL) or []
        problemas = [f"só {len(ads)} anúncios numa busca que traz ~50"] if len(ads) < 40 else []
        for campo, ok in (("preço", lambda a: a["preco"] > 0), ("id", lambda a: a["list_id"]),
                          ("data", lambda a: a["data_postagem"]), ("local", lambda a: a["local"]),
                          ("foto", lambda a: a["imagem"])):
            if ads and sum(1 for a in ads if ok(a)) < 0.8 * len(ads):
                problemas.append(f"{campo} faltando na maioria")
        datas = [a["data_postagem"] for a in ads if a["data_postagem"]]
        if datas and sum(x < y for x, y in zip(datas, datas[1:])) > 0.2 * len(datas):
            problemas.append("não vem mais em ordem de data (o monitor perderia os novos)")
        if ads:
            espera.dormir(1.5)
            try:
                desc = extrair_descricao(_baixar(sessao, ads[0]["url"]).text)
            except OlxIndisponivel:
                raise
            except Exception:      # 404/5xx na página do anúncio: é defeito a avisar
                desc = ""
            if len(desc) < 10:
                problemas.append("a descrição do anúncio não sai mais")
    return len(ads), problemas
