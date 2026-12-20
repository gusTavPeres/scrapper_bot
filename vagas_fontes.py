"""
vagas_fontes.py — de onde vêm as vagas: uma função por fonte, todas devolvem a mesma ficha

Cada fonte lê uma API ou um feed público (sem login) e devolve fichas feitas por
vaga(). Nada aqui julga a vaga — isso é do vagas.py. Fonte nova = uma função, uma
linha em unidades() e um teste com uma resposta de verdade recortada.

A ficha:
    chave     "fonte:id" estável (é por ela que a vaga não se repete)
    titulo, empresa, url
    local     texto mostrado ao dono
    local_ok  True/False quando a fonte DIZ (campo estruturado) se aceita o país do
              dono; None = o vagas.py decide pelo texto do local
    sal       {"min","max","per": ano|mes|hora|tarefa|projeto,"moeda"} ou None
    data      publicação, ISO em UTC ("" = a fonte não diz)
    texto     descrição em texto puro, um tópico por linha (as regras leem por linha)
    tipo      "por hora"|"por tarefa"|"projeto"|"contrato"|"meio período"|"integral"|
              "estágio"|"" (não diz)
    extra     o que só algumas fontes têm (propostas, horas/semana, idioma...)
"""
import html
import json
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial

from curl_cffi import requests

import espera

logger = logging.getLogger(__name__)

TEXTO_MAX = 30_000           # caracteres de descrição guardados por ficha (só em memória)
_http = None


def _sessao():
    global _http
    if _http is None:
        _http = requests.Session(impersonate="chrome")
    return _http


def obter(url: str, **k):
    """GET (aceita params= e headers=) com o prazo e o pedido de saída conferidos ANTES (espera.conferir): uma
    fonte lenta não segura o laço do monitor além do prazo dado em com_prazo()."""
    espera.conferir()
    r = _sessao().get(url, timeout=30, **k)
    r.raise_for_status()
    return r


# ── FICHA ─────────────────────────────────────────────────

_BLOCO = re.compile(r"<\s*/?\s*(?:p|div|li|ul|ol|br|h[1-6]|tr|td|section|article)\b[^>]*>", re.I)


def texto_de(t) -> str:
    """HTML, markdown ou texto -> texto puro com um tópico por linha. Alguns ATS
    mandam o HTML escapado (&lt;p&gt;): desfaz antes e depois de tirar as tags."""
    t = html.unescape(str(t or ""))
    t = _BLOCO.sub("\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    linhas = (re.sub(r"[ \t\r\f\v\xa0]+", " ", l).strip(" -*•·#\t") for l in t.split("\n"))
    return "\n".join(l for l in linhas if l)


def _linha(t) -> str:
    """Texto de uma linha só (título, empresa, local)."""
    return re.sub(r"\s+", " ", texto_de(t)).strip()


def _num(v) -> float | None:
    try:
        v = float(v)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def sal(mn, mx, per="ano", moeda="USD") -> dict | None:
    mn, mx = _num(mn), _num(mx)
    if not (mn or mx):
        return None
    mn, mx = mn or mx, mx or mn
    return {"min": min(mn, mx), "max": max(mn, mx), "per": per, "moeda": (moeda or "USD").upper()}


_MOEDA = r"(?:US\$|USD\s?|\$|€|£)"
_SAL_K = re.compile(rf"{_MOEDA}\s?(\d{{2,3}}(?:\.\d)?)\s?k\b(?:\s?(?:-|–|—|to)\s?{_MOEDA}?\s?(\d{{2,3}}(?:\.\d)?)\s?k\b)?", re.I)
_SAL_MIL = re.compile(rf"{_MOEDA}\s?(\d{{2,3}})[,.](\d{{3}})\b(?:\s?(?:-|–|—|to)\s?{_MOEDA}?\s?(\d{{2,3}})[,.](\d{{3}})\b)?", re.I)
_SAL_HORA = re.compile(rf"{_MOEDA}\s?(\d{{1,3}}(?:\.\d{{1,2}})?)(?:\s?(?:-|–|—|to)\s?{_MOEDA}?\s?(\d{{1,3}}(?:\.\d{{1,2}})?))?"
                       r"\s?(?:/\s?(?:h|hr|hour)\b|per hour|an hour|hourly)", re.I)


def _moeda_de(trecho: str) -> str:
    return "EUR" if "€" in trecho else "GBP" if "£" in trecho else "USD"


def sal_texto(t: str) -> dict | None:
    """Pagamento escrito em texto livre CURTO (campo de salário, 1ª linha, resumo de
    remuneração): '$120k – $150k', '$90,000 - $120,000', '$70/hr', '$40-60 per hour'.
    ponytail: só os formatos comuns; não leia a descrição inteira com isto (um
    "$50k de investimento" viraria salário) — o chamador escolhe o trecho."""
    t = str(t or "")
    if m := _SAL_HORA.search(t):
        return sal(m[1], m[2] or m[1], "hora", _moeda_de(m[0]))
    if m := _SAL_K.search(t):
        return sal(float(m[1]) * 1000, float(m[2] or m[1]) * 1000, "ano", _moeda_de(m[0]))
    if m := _SAL_MIL.search(t):
        return sal(int(m[1] + m[2]), int((m[3] or m[1]) + (m[4] or m[2])), "ano", _moeda_de(m[0]))
    return None


_LINHA_PAGA = re.compile(r"salary|compensation|pay range|base pay|pay rate|hourly rate|rate:|remunera|"
                         r"earn|per hour|/\s?h(?:ou)?r\b|\bOTE\b", re.I)


def sal_da_descricao(texto: str) -> dict | None:
    """Pagamento declarado na descrição: só em linha que fala de pagamento."""
    for linha in texto.split("\n"):
        if _LINHA_PAGA.search(linha) and (s := sal_texto(linha)):
            return s
    return None


def data_iso(v) -> str:
    """ISO em UTC a partir de epoch (s ou ms), ISO com/sem fuso ou data de RSS; '' se não der."""
    if v in (None, "", 0):
        return ""
    try:
        s = str(v).strip()
        if re.fullmatch(r"\d{9,13}(?:\.\d+)?", s):
            n = float(s)
            d = datetime.fromtimestamp(n / 1000 if n > 1e11 else n, timezone.utc)
        elif re.match(r"[A-Za-z]{3},", s):
            d = parsedate_to_datetime(s)
        else:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()[:19]
    except (TypeError, ValueError, OverflowError, IndexError):
        return ""


_TIPOS = ((r"intern(?:ship)?\b|estági|trainee", "estágio"),
          (r"part[- ]?time|parttime|meio período", "meio período"),
          (r"freelanc|contract|contractor|temporary|1099|\bpj\b", "contrato"),
          (r"full[- ]?time|fulltime|permanent|\bclt\b", "integral"))


def tipo_de(dado: str = "", pagamento: dict | None = None, texto: str = "", titulo: str = "") -> str:
    """Tipo de contrato: o título manda ("... - Freelance", "Intern"), depois o campo da
    fonte, depois o pagamento por hora/tarefa/projeto e, por último, o que a descrição
    diz com todas as letras."""
    for d in (titulo.lower(), (dado or "").lower()):
        for rx, nome in _TIPOS:
            if re.search(rx, d):
                return nome
    if pagamento and pagamento["per"] in ("hora", "tarefa", "projeto"):
        return "projeto" if pagamento["per"] == "projeto" else "por " + pagamento["per"]
    t = texto.lower()
    for rx, nome in ((r"\binternship\b|\bestágio\b", "estágio"), (r"\bpart[- ]time\b", "meio período"),
                     (r"\bfreelanc\w*|\bindependent contractor|\bcontract (?:role|position)\b|\b1099\b", "contrato"),
                     (r"\bfull[- ]time\b", "integral")):
        if re.search(rx, t):
            return nome
    return ""


def vaga(fonte, id_, titulo, empresa, url, local="", pagamento=None, data="", texto="", local_ok=None,
         tipo="", **extra) -> dict:
    texto = texto_de(texto)[:TEXTO_MAX]
    return {"chave": f"{fonte}:{id_}", "fonte": fonte, "titulo": _linha(titulo)[:140],
            "empresa": _linha(empresa)[:60], "url": str(url or ""), "local": _linha(local)[:80],
            "local_ok": local_ok, "sal": pagamento, "data": data_iso(data), "texto": texto,
            "tipo": tipo_de(tipo, pagamento, texto, str(titulo or "")), "extra": extra}


# ── AGREGADORES ───────────────────────────────────────────

def mercor(pais: str = "BRA") -> list[dict]:
    """Treino/avaliação de IA por hora. A página /explore traz as listagens no JSON de
    hidratação; a elegibilidade por país vem em campos próprios."""
    t = obter("https://work.mercor.com/explore").text
    i = t.find('"listings":[')
    if i < 0:
        raise ValueError("Mercor: página sem 'listings' (formato novo?)")
    lista, _ = json.JSONDecoder().raw_decode(t, i + len('"listings":'))
    out = []
    for x in lista:
        if x.get("status") != "active" or x.get("disableApplications") or x.get("isPrivate"):
            continue
        fora = any(pais in (x.get(k) or []) for k in ("ineligibleLocation", "ineligibleResidenceLocation"))
        restrito = any(x.get(k) and pais not in x[k] for k in ("eligibleLocation", "eligibleResidenceLocation"))
        cita = any(pais in (x.get(k) or []) for k in ("eligibleLocation", "eligibleResidenceLocation"))
        # sem restrição nos campos: o texto do local decide ("US, Canada and Europe" não serve)
        ok = False if fora or restrito else True if cita else None
        per = {"hourly": "hora", "per-task": "tarefa"}.get(x.get("payRateFrequency"), "ano")
        out.append(vaga("mercor", x["listingId"], x.get("title"), x.get("companyName") or "Mercor",
                        f"https://work.mercor.com/jobs/{x['listingId']}", x.get("location") or "Remote",
                        sal(x.get("rateMin"), x.get("rateMax"), per), x.get("createdAt"), x.get("description"), ok,
                        horas_semana=x.get("hoursPerWeek"), compromisso=x.get("commitment")))
    return out


def remoteok() -> list[dict]:
    out = []
    for x in obter("https://remoteok.com/api").json()[1:]:   # [0] = termos de uso
        out.append(vaga("remoteok", x.get("id"), x.get("position"), x.get("company"), x.get("url"),
                        x.get("location"), sal(x.get("salary_min"), x.get("salary_max")), x.get("date"),
                        f"{', '.join(x.get('tags') or [])}\n{x.get('description', '')}"))
    return out


def remotive() -> list[dict]:
    """A Remotive pede no máximo 4 leituras por dia: o intervalo em unidades() garante."""
    out = []
    for x in obter("https://remotive.com/api/remote-jobs?category=software-dev").json()["jobs"]:
        out.append(vaga("remotive", x["id"], x.get("title"), x.get("company_name"), x.get("url"),
                        x.get("candidate_required_location"), sal_texto(x.get("salary")),
                        x.get("publication_date"), f"{', '.join(x.get('tags') or [])}\n{x.get('description', '')}",
                        tipo=x.get("job_type") or ""))
    return out


def himalayas(buscas: list[str], pais: str = "Brazil", fuso: int = -3) -> list[dict]:
    out, vistos = [], set()
    for q in buscas:
        for x in obter("https://himalayas.app/jobs/api/search", params={"q": q}).json().get("jobs", []):
            if x["guid"] in vistos:
                continue
            vistos.add(x["guid"])
            paises, fusos = x.get("locationRestrictions") or [], x.get("timezoneRestrictions") or []
            ok = (not paises or pais in paises) and (not fusos or fuso in fusos)
            per = {"hourly": "hora", "monthly": "mes"}.get(x.get("salaryPeriod"), "ano")
            onde = ", ".join(paises) if len(paises) <= 4 else \
                f"{len(paises)} países" + (f", inclui {pais}" if ok else "")
            out.append(vaga("himalayas", x["guid"], x.get("title"), x.get("companyName"),
                            x.get("applicationLink") or x["guid"], onde or "Worldwide",
                            sal(x.get("minSalary"), x.get("maxSalary"), per, x.get("currency")), x.get("pubDate"),
                            f"{', '.join(x.get('categories') or [])}\n{x.get('description', '')}", ok,
                            x.get("employmentType") or ""))
    return out


def jobicy() -> list[dict]:
    out = []
    for x in obter("https://jobicy.com/api/v2/remote-jobs", params={"count": 100}).json().get("jobs", []):
        tipo = x.get("jobType")
        out.append(vaga("jobicy", x["id"], x.get("jobTitle"), x.get("companyName"), x.get("url"), x.get("jobGeo"),
                        sal(x.get("annualSalaryMin"), x.get("annualSalaryMax"), "ano", x.get("salaryCurrency")),
                        x.get("pubDate"), x.get("jobDescription") or x.get("jobExcerpt"),
                        tipo=" ".join(tipo) if isinstance(tipo, list) else tipo or ""))
    return out


def wwr() -> list[dict]:
    out = []
    for it in re.findall(r"<item>(.*?)</item>", obter("https://weworkremotely.com/remote-jobs.rss").text, re.S):
        def tag(n):
            m = re.search(rf"<{n}>(.*?)</{n}>", it, re.S)
            return re.sub(r"^<!\[CDATA\[|\]\]>$", "", m[1].strip()) if m else ""
        empresa, _, titulo = _linha(tag("title")).partition(": ")
        out.append(vaga("wwr", _linha(tag("guid")) or _linha(tag("link")), titulo or empresa, empresa,
                        _linha(tag("link")), tag("region"), None, _linha(tag("pubDate")),
                        f"{tag('skills')}\n{tag('description')}", tipo=tag("type")))
    return out


def workingnomads() -> list[dict]:
    out = []
    for x in obter("https://www.workingnomads.com/api/exposed_jobs/").json():
        out.append(vaga("workingnomads", x["url"], x.get("title"), x.get("company_name"), x["url"],
                        x.get("location"), None, x.get("pub_date"), f"{x.get('tags')}\n{x.get('description', '')}"))
    return out


def hn() -> list[dict]:
    """Comentários de 1º nível do último 'Who is hiring?' e os pedidos ('SEEKING
    FREELANCER') do 'Freelancer?' do mês, pela API da Algolia."""
    hist = obter("https://hn.algolia.com/api/v1/search_by_date",
                 params={"tags": "story,author_whoishiring", "hitsPerPage": 10}).json()["hits"]
    out = []
    for nome in ("who is hiring", "freelancer"):
        st = next((h for h in hist if nome in h["title"].lower()), None)
        if not st:
            continue
        sid = int(st["objectID"])
        pagina = 0
        while True:
            r = obter("https://hn.algolia.com/api/v1/search", params={
                "tags": f"comment,story_{sid}", "hitsPerPage": 1000, "page": pagina}).json()
            for c in r["hits"]:
                if c.get("parent_id") != sid or not c.get("comment_text"):
                    continue
                corpo = texto_de(c["comment_text"])
                linha1 = corpo.split("\n", 1)[0]
                if nome == "freelancer" and not linha1.upper().startswith("SEEKING FREELANCER"):
                    continue                   # o resto é gente se oferecendo
                if not re.search(r"remote", corpo[:600], re.I):
                    continue
                # 'Acme | Embedded Eng | REMOTE (US) | $150k': o local é o pedaço que fala em remoto
                pedacos = [p.strip() for p in linha1.split("|")]
                onde = " ".join(p for p in pedacos if re.search(r"remote", p, re.I)) or \
                    next((l for l in corpo.split("\n")[:6] if re.search(r"remote", l, re.I)), "")[:80]
                out.append(vaga("hn", c["objectID"], linha1, pedacos[0],
                                f"https://news.ycombinator.com/item?id={c['objectID']}", onde,
                                sal_texto(linha1), c.get("created_at"), corpo,
                                tipo="contrato" if nome == "freelancer" else ""))
            pagina += 1
            if pagina >= r.get("nbPages", 1):
                break
    return out


# ── FREELAS POR PROJETO ───────────────────────────────────

def freelancer(habilidades: list[int]) -> list[dict]:
    """Projetos abertos no Freelancer.com pelas habilidades (ids de "jobs" da API pública
    deles), os atualizados por último primeiro. Orçamento convertido para dólar pela
    taxa que a própria API informa."""
    params = [("jobs[]", j) for j in habilidades] + [("limit", 100), ("compact", "true"), ("job_details", "true"),
                                                     ("full_description", "true"), ("sort_field", "time_updated")]
    out = []
    for x in obter("https://www.freelancer.com/api/projects/0.1/projects/active/", params=params).json()["result"]["projects"]:
        if x.get("local") or x.get("nonpublic") or x.get("deleted") or x.get("frontend_project_status", "open") != "open":
            continue
        moeda, b = x.get("currency") or {}, x.get("budget") or {}
        taxa = _num(moeda.get("exchange_rate"))
        per = "hora" if x.get("type") == "hourly" else "projeto"
        paga = sal((b.get("minimum") or 0) * taxa, (b.get("maximum") or 0) * taxa, per) if taxa else \
            sal(b.get("minimum"), b.get("maximum"), per, moeda.get("code"))
        nomes = ", ".join(j.get("name", "") for j in x.get("jobs") or [])
        out.append(vaga("freelancer", x["id"], x.get("title"), "Freelancer.com",
                        f"https://www.freelancer.com/projects/{x.get('seo_url') or x['id']}", "Remoto (freela)",
                        paga, x.get("time_submitted") or x.get("submitdate"),
                        f"{nomes}\n{x.get('description') or x.get('preview_description') or ''}", True,
                        propostas=(x.get("bid_stats") or {}).get("bid_count") or 0, idioma=x.get("language") or ""))
    return out


def _pt_ou_es(texto: str) -> str:
    """'pt' ou 'es' pelo que o texto tem de mais típico (os projetos do Workana vêm nos dois)."""
    t = f" {texto.lower()} "
    pt = len(re.findall(r"ção\b|ções\b| não | com | para | você| uma | e | em | os | do | da ", t))
    es = len(re.findall(r"ción\b|ciones\b| con | y | el | los | una | del | las | en la | se | que ", t))
    return "pt" if pt >= es else "es"


_HA = re.compile(r"h[áa]\s+(um|uma|\d+)\s+(minuto|hora|dia|semana|m[eê]s|mes|ano)", re.I)


def _data_relativa(t: str, agora: datetime | None = None) -> str:
    """'Publicado: há 7 horas' / 'Ontem' / 'há 2 semanas' / 'Há um mês' -> ISO aproximado."""
    from datetime import timedelta
    agora = agora or datetime.now(timezone.utc)
    t = (t or "").lower()
    if "ontem" in t:
        delta = timedelta(days=1)
    elif m := _HA.search(t):
        n = 1 if m[1] in ("um", "uma") else int(m[1])
        delta = timedelta(**{{"minuto": "minutes", "hora": "hours", "dia": "days", "semana": "weeks"}.get(m[2], "days"):
                             n * {"mês": 30, "mes": 30, "ano": 365}.get(m[2], 1)})
    elif "hoje" in t or "agora" in t or "instante" in t:
        delta = timedelta()
    else:
        return ""
    return (agora - delta).isoformat()[:19]


def workana(buscas: list[str]) -> list[dict]:
    """Projetos do Workana (clientes da América Latina, texto em português/espanhol,
    orçamento em dólar): a busca do site respondida em JSON, a 1ª página de cada termo."""
    out, vistos = [], set()
    for q in buscas:
        dados = obter("https://www.workana.com/jobs", params={"query": q, "language": "pt"},
                      headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}).json()
        for x in (dados.get("results") or {}).get("results") or []:
            if x["slug"] in vistos:
                continue
            vistos.add(x["slug"])
            orc = _linha(x.get("budget")).replace(".", "")          # "USD 500 - 1.000", "Menos de USD 50", "Mais de USD 3.000"
            nums = [int(n) for n in re.findall(r"\d+", orc)]
            moeda = (re.search(r"[A-Z]{3}", orc) or ["USD"])[0]
            per = "hora" if x.get("isHourly") else "projeto"
            paga = sal(nums[0] if len(nums) > 1 or "mais" in orc.lower() else 0, nums[-1], per, moeda) if nums else None
            m = re.search(r"\d+", _linha(x.get("totalBids")))
            habil = ", ".join(h.get("anchorText", "") for h in x.get("skills") or [])
            out.append(vaga("workana", x["slug"], x.get("title"), "Workana", f"https://www.workana.com/job/{x['slug']}",
                            "Remoto (freela)", paga, _data_relativa(_linha(x.get("publishedDate"))),
                            f"{habil}\n{x.get('description') or ''}", True,
                            propostas=int(m[0]) if m else 0,
                            idioma=_pt_ou_es(f"{_linha(x.get('title'))} {_linha(x.get('description'))}")))
    return out


# ── PÁGINAS DE EMPRESAS (ATS) ─────────────────────────────

_REMOTA = re.compile(r"remote|remoto|anywhere|worldwide|distributed|home[- ]based|work from home|global", re.I)


def _remota(*textos) -> bool:
    return any(_REMOTA.search(t or "") for t in textos)


def greenhouse(slug: str, nome: str = "", interessa=None) -> list[dict]:
    """A listagem vem sem a descrição (leve); a descrição só é buscada para as vagas
    que `interessa(ficha)` aprova pelo título e pelo local."""
    out = []
    for x in obter(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json()["jobs"]:
        loc = (x.get("location") or {}).get("name", "")
        campos = dict(fonte="empresa", id_=f"gh:{slug}:{x['id']}", titulo=x.get("title"),
                      empresa=nome or x.get("company_name") or slug, url=x.get("absolute_url"), local=loc,
                      data=x.get("first_published") or x.get("updated_at"),
                      local_ok=None if _remota(loc) else False)
        v = vaga(**campos)
        if interessa and interessa(v):
            try:
                d = obter(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{x['id']}").json()
            except Exception as e:             # sem a descrição não dá p/ julgar: fica p/ a próxima leitura
                logger.warning(f"vagas: {slug}: descrição da vaga {x['id']} não veio: {e!r}"[:200])
                continue
            texto = texto_de(d.get("content"))
            v = vaga(**campos, texto=texto, pagamento=sal_da_descricao(texto))
        out.append(v)
    return out


def lever(slug: str, nome: str = "", interessa=None) -> list[dict]:
    out = []
    for x in obter(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}).json():
        cat = x.get("categories") or {}
        loc = ", ".join(cat.get("allLocations") or [cat.get("location") or ""])
        sr = x.get("salaryRange") or {}
        per = {"per-hour-wage": "hora", "per-month-salary": "mes"}.get(sr.get("interval"), "ano")
        texto = "\n".join([x.get("descriptionPlain") or ""]
                          + [f"{li.get('text')}\n{texto_de(li.get('content'))}" for li in x.get("lists") or []]
                          + [x.get("additionalPlain") or ""])
        out.append(vaga("empresa", f"lever:{slug}:{x['id']}", x.get("text"), nome or slug, x.get("hostedUrl"), loc,
                        sal(sr.get("min"), sr.get("max"), per, sr.get("currency")) or sal_da_descricao(texto),
                        x.get("createdAt"), texto,
                        None if x.get("workplaceType") == "remote" or _remota(loc) else False,
                        cat.get("commitment") or ""))
    return out


def ashby(slug: str, nome: str = "", interessa=None) -> list[dict]:
    out = []
    for x in obter(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                   params={"includeCompensation": "true"}).json()["jobs"]:
        if not x.get("isListed", True):
            continue
        locs = [x.get("location") or ""] + [s.get("location", "") for s in x.get("secondaryLocations") or []]
        comp = (x.get("compensation") or {}).get("compensationTierSummary") or ""
        out.append(vaga("empresa", f"ashby:{slug}:{x['id']}", x.get("title"), nome or slug, x.get("jobUrl"),
                        ", ".join(l for l in locs if l), sal_texto(comp), x.get("publishedAt"),
                        x.get("descriptionPlain") or x.get("descriptionHtml"),
                        None if x.get("isRemote") or x.get("workplaceType") == "Remote" or _remota(*locs) else False,
                        x.get("employmentType") or ""))
    return out


ATS = {"greenhouse": greenhouse, "gh": greenhouse, "lever": lever, "ashby": ashby}


# ── O QUE LER, E DE QUANTO EM QUANTO TEMPO ────────────────

INTERVALO_EMPRESA = 120      # min; cada empresa é uma unidade de leitura


def unidades(perfil: dict, interessa=None) -> dict[str, tuple]:
    """nome -> (função sem argumentos, intervalo em minutos). As fontes fixas e uma
    unidade por empresa do perfil ("slug": "ats" ou "ats:Nome exibido")."""
    b = perfil.get("buscas") or {}
    u = {
        "mercor": (mercor, 60),
        "remoteok": (remoteok, 60),
        "wwr": (wwr, 60),
        "workingnomads": (workingnomads, 60),
        "himalayas": (partial(himalayas, b.get("himalayas") or []), 120),
        "jobicy": (jobicy, 180),
        "remotive": (remotive, 360),          # no máx. 4 leituras por dia
        "hn": (hn, 360),
    }
    if b.get("freelancer"):
        u["freelancer"] = (partial(freelancer, b["freelancer"]), 60)
    if b.get("workana"):
        u["workana"] = (partial(workana, b["workana"]), 120)
    for slug, v in (perfil.get("empresas") or {}).items():
        ats, _, nome = str(v).partition(":")
        if ats not in ATS:
            logger.warning(f"vagas: empresa {slug}: plataforma desconhecida {ats!r}")
            continue
        u[f"{ats}:{slug}"] = (partial(ATS[ats], slug, nome, interessa), INTERVALO_EMPRESA)
    return {n: f for n, f in u.items() if n not in (perfil.get("fontes_desligadas") or [])}
