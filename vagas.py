"""
vagas.py — vagas remotas (pagas em dólar) no perfil do dono, num resumo no Telegram

Lê APIs/feeds públicos de vagas remotas, uma fonte por volta do monitor, cada uma no
seu intervalo. Fica o que bate com uma TRILHA do perfil (embarcado, robótica, IA/
código, Linux, Python), aceita quem mora no Brasil e não paga mixaria. O que entra
vai num resumo (até MAX_RESUMO vagas, um a cada RESUMO_MIN minutos), melhor nota
primeiro. Vaga já vista não volta.

Fontes: Mercor (treino de IA com código, $/h, a maioria aceita qualquer país),
RemoteOK, Remotive, Himalayas, Jobicy, We Work Remotely, Working Nomads e o
"Who is hiring?"/"Seeking freelancer" mensal do Hacker News.
"""
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

from curl_cffi import requests

import banco as db
import telegram

logger = logging.getLogger(__name__)

# ── AJUSTES ───────────────────────────────────────────────

IDADE_MAX_DIAS = 21          # vaga publicada antes disso não interessa (Mercor: listagem ativa vale)
MIN_ANO_USD = 60_000         # salário declarado abaixo disso = fora (desconhecido passa)
MIN_HORA_USD = 30            # o dono: "40/h, 4 h por dia todo dia, já é muita grana"
NOTA_MIN = 4                 # só manda as boas: trilha forte + (salário ok ou Brasil/mundo explícito)
RESUMO_MIN = 30              # min entre resumos no Telegram
MAX_RESUMO = 10              # vagas por resumo; o resto sai nos próximos
GUARDA_DIAS = 120            # vaga vista some do banco depois disso

# trilha: (peso, regex no TÍTULO). ponytail: palavra-chave, não semântica; ajuste aqui.
TRILHAS = {
    "embarcado": (3, r"embedded|firmware|zephyr|\brtos\b|freertos|nrf5\d|\bnordic\b|esp32|esp-idf|stm32|"
                     r"microcontroller|\bmcu\b|bare[- ]?metal|\biot\b|hardware|electronics?|\bpcb\b|"
                     r"bluetooth|\bble\b|can ?bus|yocto|embedded linux"),
    "robotica": (3, r"robot\w*|\bros ?2?\b|autonom\w+|perception|\bslam\b|motion control|"
                    r"mechatronic\w*|drone|\buav\b|computer vision"),
    "ptbr": (4, r"(?!)"),        # marcada em avaliar(): português + termo técnico no título
    "ia": (3, r"ai trainer|ai training|\brlhf\b|coding expert|software engineering expert|ai tutor|"
              r"code review\w*|llm|ai evaluat\w*|prompt engineer\w*|annotat\w+|post-training"),
    "linux": (3, r"\blinux\b|kernel|ubuntu|device drivers?"),
    "devops": (2, r"devops|\bsre\b|site reliability"),
    "python": (2, r"\bpython\b|automation|scrap\w+|crawler"),
}
# na descrição só os termos inequívocos (python/linux na descrição = toda vaga)
FORTE_NA_DESCRICAO = r"zephyr|nrf5\d|esp32|esp-idf|freertos|\bros ?2\b|stm32|embedded linux|yocto"
# Mercor é toda de treino de IA: qualquer vaga técnica de lá é trilha "ia"
MERCOR_TECNICA = r"software|engineer|coding|\bcode|developer|programm|infrastructure|codebase|open source"
RECUSA_TITULO = r"director|\bvp\b|vice president|head of|manager|sales|marketing|recruit\w*|" \
                r"account exec|customer success|business develop\w*|accountant|lawyer|attorney|" \
                r"voice act\w*|voice talent|\bactor|language specialist|translat\w*|linguist|civil|chemi\w+|biolog\w*|" \
                r"\bstaff\b|principal|\blead\b|mechanical engineer\w*|intern\b|internship|research scientist|" \
                r"front-?end|\bios\b|dubbing|tutor|instructor|interpreter|transcri\w+|audio engineer|\bph\.?d\b|" \
                r"machine learning|\bml\b|mlops|data scien\w+|offensive|office & productivity"
# vaga em português do Brasil + técnica: o caminho dele com inglês básico
PTBR = r"portugu\w+|brazil\w*|pt-br"
PTBR_TECNICA = r"cod\w+|software|json|math\w*|engineer\w*|program\w+|ai trainer|evaluat\w*|data|python"

# requisito que o dono não tem: some a vaga (na descrição inteira).
# ponytail: frases comuns em inglês; jeito novo de dizer o mesmo passa
REQUISITO = (
    (r"must own (a )?mac|own a macbook|macbook (is )?required|requires? (a )?macbook|macos device required", "MacBook"),
    (r"(authori[sz]ed|authori[sz]ation|eligible|legally (able|permitted)) to work in the "
     r"(us|u\.s\.|united states|uk|united kingdom|eu|european union|canada|australia)|"
     r"(us|u\.s\.) work authori[sz]ation|(us|u\.s\.) (citizen|person)|green card|security clearance|"
     r"\bclearance\b|\bitar\b|must (be )?(located|based|reside|residing|live) in the "
     r"(us|u\.s\.|united states|uk|eu)|(us|u\.s\.)[- ]based (only|candidates)|"
     r"(only|currently) (accepting|considering) (applicants|candidates) (from|in|located in) the "
     r"(us|u\.s\.|united states)|within the (contiguous )?(us|u\.s\.|united states) only", "morar/autorização no exterior"),
    (r"ph\.?d\.? (is |degree )?required|(must|need to) (have|hold) a ph\.?d|doctorate required|"
     r"currently enrolled in a ph\.?d", "doutorado"),
    (r"licensed (physician|attorney|nurse|pharmacist|professional engineer)|\bpe license|board[- ]certified|"
     r"active (bar|medical) license", "licença profissional"),
    (r"native (or near-native )?(speaker|fluency|proficiency) (in|of) (?!english|portuguese)[a-z]+|"
     r"native[- ](level )?(?!english|portuguese)(german|french|spanish|japanese|korean|chinese|mandarin|"
     r"italian|dutch|polish|arabic|hindi|turkish|russian|swedish|danish|norwegian|finnish|hebrew)", "idioma nativo"),
    (r"\b(?:[4-9]|1\d)\+? (?:or more )?years", "4+ anos de experiência"),
    (r"(bachelor|master)'?s?( degree)? (is |are )?required|must (have|hold) (a |an )?(bachelor|master|degree)|"
     r"\b(bs|ms|bsc|msc|b\.s\.|m\.s\.)( degree)? required|completed (bachelor|master)'?s?|"
     r"master'?s (degree )?or (a )?ph\.?d|- a degree in|\bph\.?d\b -|\bph\.?d\b \w+ - ai trainer", "diploma"),
    # o equipamento dele: Linux (26.04) e um monitor 1080p
    (r"more than 2\.5 megapixels|\bon windows\b|running \*?\*?linux ubuntu 24\.04", "equipamento"),
)
EMOJI = {"ptbr": "🇧🇷", "embarcado": "🔧", "robotica": "🤖", "ia": "🧠", "linux": "🐧", "devops": "🛠", "python": "🐍"}

# local em texto livre: passa se cita o Brasil/LATAM/mundo; se não diz nada além de
# "remote" é "?" (passa); qualquer outro lugar (Chicago, CET, US...) não passa.
# ponytail: lista curta de aceitos; lugar novo que inclua o Brasil cai fora até entrar aqui
ACEITA_LOCAL = r"worldwide|anywhere|global|latam|latin america|south america|\bamericas\b|brazil|" \
               r"brasil|utc ?-3|gmt ?-3"
SO_REMOTO = r"remote|remoto|fully|100%|all|work from home|wfh|\bor\b|\band\b|[()/,;|&+\-.:\s]"

INTERVALO = {"mercor": 60, "remoteok": 60, "wwr": 60, "workingnomads": 60, "himalayas": 120,
             "jobicy": 180, "remotive": 360, "hn": 360, "empresas": 15}   # Remotive pede no máx. 4 leituras/dia

# bot próprio p/ as vagas; vazio = vai no bot da OLX (fase de teste)
TOKEN = os.getenv("VAGAS_TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("VAGAS_TELEGRAM_CHAT_ID", "")

_ativo = False
_proxima: dict[str, float] = {}
_ultimo_resumo = 0.0
_estado: dict[str, str] = {}          # fonte -> "12 lidas, 3 no perfil" (p/ o /vagas)
_http = None


def _sessao():
    global _http
    if _http is None:
        _http = requests.Session(impersonate="chrome")
    return _http


def _get(url: str, **k):
    r = _sessao().get(url, timeout=30, **k)
    r.raise_for_status()
    return r


def _limpo(t) -> str:
    """HTML -> texto de uma linha."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(t or "")))).strip()


def _num(v) -> float | None:
    try:
        v = float(v)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _sal(mn, mx, per="ano", moeda="USD") -> dict | None:
    mn, mx = _num(mn), _num(mx)
    if not (mn or mx):
        return None
    return {"min": mn or mx, "max": mx or mn, "per": per, "moeda": (moeda or "USD").upper()}


def _sal_texto(t: str) -> dict | None:
    """'$120k - $150k', '$70/hr', 'USD 90,000' no texto livre."""
    t = t.replace(",", "")
    if m := re.search(r"\$\s?(\d{2,3}(?:\.\d)?)\s?k(?:\s?[-–to]+\s?\$?\s?(\d{2,3}(?:\.\d)?)\s?k)?", t, re.I):
        return _sal(float(m[1]) * 1000, float(m[2] or m[1]) * 1000)
    if m := re.search(r"\$\s?(\d{2,3})(?:\s?[-–]\s?\$?(\d{2,3}))?\s?(?:/\s?(?:h|hr|hour)\b|per hour|an hour)", t, re.I):
        return _sal(m[1], m[2] or m[1], "hora")
    return None


def _data(v) -> str:
    """ISO (UTC) a partir de epoch ou ISO com fuso; '' se não der."""
    try:
        d = datetime.fromtimestamp(float(v), timezone.utc) if str(v).isdigit() else \
            datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()[:19]
    except (TypeError, ValueError, OverflowError):
        return ""


def _tipo(texto: str, sal: dict | None, dado: str = "") -> str:
    """'por hora', 'contrato', 'meio período', 'integral' ou '' (não diz)."""
    d = (dado or "").lower()
    if sal and sal["per"] in ("hora", "tarefa"):
        return "por " + sal["per"]
    for rx, nome in ((r"part[- ]?time|parttime", "meio período"), (r"contract|freelanc|contractor", "contrato"),
                     (r"full[- ]?time|fulltime|permanent", "integral")):
        if re.search(rx, d):
            return nome
    for rx, nome in ((r"\bfreelanc\w*|\bcontract(or)? (role|position)|\b1099\b", "contrato"),
                     (r"\bpart[- ]time\b", "meio período"), (r"\bfull[- ]time\b", "integral")):
        if re.search(rx, texto.lower()):
            return nome
    return ""


def _vaga(fonte, id_, titulo, empresa, url, local="", sal=None, data="", texto="", local_ok=None, tipo=""):
    return {"chave": f"{fonte}:{id_}", "fonte": fonte, "titulo": _limpo(titulo)[:140],
            "empresa": _limpo(empresa)[:60], "url": url, "local": _limpo(local)[:80], "sal": sal,
            "data": _data(data) if data else "", "texto": _limpo(texto)[:30000], "local_ok": local_ok,
            "tipo": _tipo(_limpo(texto), sal, tipo)}


# ── FONTES (cada uma devolve uma lista de _vaga) ─────────

def mercor() -> list[dict]:
    t = _get("https://work.mercor.com/explore").text
    i = t.find('"listings":[')
    if i < 0:
        raise ValueError("Mercor: página sem 'listings' (formato novo?)")
    lista, _ = json.JSONDecoder().raw_decode(t, i + len('"listings":'))
    out = []
    for x in lista:
        if x.get("status") != "active" or x.get("disableApplications") or x.get("isPrivate"):
            continue
        ok = all("BRA" not in (x.get(k) or []) for k in ("ineligibleLocation", "ineligibleResidenceLocation")) \
            and all(not x.get(k) or "BRA" in x[k] for k in ("eligibleLocation", "eligibleResidenceLocation"))
        # sem restrição no campo: o texto do local decide ("US, Canada and Europe" não serve)
        ok = (True if any("BRA" in (x.get(k) or []) for k in ("eligibleLocation", "eligibleResidenceLocation"))
              else None) if ok else False
        per = {"hourly": "hora", "per-task": "tarefa"}.get(x.get("payRateFrequency"), "ano")
        out.append(_vaga("mercor", x["listingId"], x.get("title"), x.get("companyName") or "Mercor",
                         f"https://work.mercor.com/jobs/{x['listingId']}", x.get("location") or "Remote",
                         _sal(x.get("rateMin"), x.get("rateMax"), per), "", x.get("description"), ok))
    return out


def remoteok() -> list[dict]:
    out = []
    for x in _get("https://remoteok.com/api").json()[1:]:   # [0] = termos de uso
        out.append(_vaga("remoteok", x.get("id"), x.get("position"), x.get("company"), x.get("url"),
                         x.get("location"), _sal(x.get("salary_min"), x.get("salary_max")), x.get("date"),
                         f"{' '.join(x.get('tags') or [])} {x.get('description', '')}"))
    return out


def remotive() -> list[dict]:
    out = []
    for x in _get("https://remotive.com/api/remote-jobs?category=software-dev").json()["jobs"]:
        out.append(_vaga("remotive", x["id"], x.get("title"), x.get("company_name"), x.get("url"),
                         x.get("candidate_required_location"), _sal_texto(x.get("salary") or ""),
                         x.get("publication_date"), f"{' '.join(x.get('tags') or [])} {x.get('description', '')}"))
    return out


def himalayas() -> list[dict]:
    out, vistos = [], set()
    for q in ("embedded", "firmware", "robotics", "ai trainer", "portuguese ai trainer", "brazilian portuguese"):
        for x in _get("https://himalayas.app/jobs/api/search", params={"q": q}).json().get("jobs", []):
            if x["guid"] in vistos:
                continue
            vistos.add(x["guid"])
            paises, fusos = x.get("locationRestrictions") or [], x.get("timezoneRestrictions") or []
            ok = (not paises or "Brazil" in paises) and (not fusos or -3 in fusos)
            per = "hora" if x.get("salaryPeriod") == "hourly" else "ano"
            onde = ", ".join(paises) if len(paises) <= 4 else f"{len(paises)} países, inclui Brasil" if ok \
                else f"{len(paises)} países"
            out.append(_vaga("himalayas", x["guid"], x.get("title"), x.get("companyName"),
                             x.get("applicationLink") or x["guid"], onde or "Worldwide",
                             _sal(x.get("minSalary"), x.get("maxSalary"), per, x.get("currency")),
                             x.get("pubDate"), f"{' '.join(x.get('categories') or [])} {x.get('description', '')}", ok))
    return out


def jobicy() -> list[dict]:
    out = []
    for x in _get("https://jobicy.com/api/v2/remote-jobs", params={"count": 100}).json().get("jobs", []):
        out.append(_vaga("jobicy", x["id"], x.get("jobTitle"), x.get("companyName"), x.get("url"), x.get("jobGeo"),
                         _sal(x.get("annualSalaryMin"), x.get("annualSalaryMax"), "ano", x.get("salaryCurrency")),
                         x.get("pubDate"), f"{x.get('jobIndustry')} {x.get('jobDescription', '')}"))
    return out


def wwr() -> list[dict]:
    out = []
    for it in re.findall(r"<item>(.*?)</item>", _get("https://weworkremotely.com/remote-jobs.rss").text, re.S):
        tag = lambda n: _limpo((re.search(rf"<{n}>(.*?)</{n}>", it, re.S) or [None, ""])[1])  # noqa: E731
        empresa, _, titulo = tag("title").partition(": ")
        out.append(_vaga("wwr", tag("guid") or tag("link"), titulo or empresa, empresa, tag("link"),
                         tag("region"), None, _data_rss(tag("pubDate")), f"{tag('skills')} {tag('description')}"))
    return out


def _data_rss(v: str) -> str:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(v).isoformat()
    except (TypeError, ValueError):
        return ""


def workingnomads() -> list[dict]:
    out = []
    for x in _get("https://www.workingnomads.com/api/exposed_jobs/").json():
        out.append(_vaga("workingnomads", x["url"], x.get("title"), x.get("company_name"), x["url"],
                         x.get("location"), None, x.get("pub_date"), f"{x.get('tags')} {x.get('description', '')}"))
    return out


def hn() -> list[dict]:
    """Comentários de 1º nível do último 'Who is hiring?' e do 'Freelancer?' do mês."""
    hist = _get("https://hn.algolia.com/api/v1/search_by_date",
                params={"tags": "story,author_whoishiring", "hitsPerPage": 10}).json()["hits"]
    out = []
    for nome in ("who is hiring", "freelancer"):
        st = next((h for h in hist if nome in h["title"].lower()), None)
        if not st:
            continue
        sid = int(st["objectID"])
        for c in _get("https://hn.algolia.com/api/v1/search",
                      params={"tags": f"comment,story_{sid}", "hitsPerPage": 1000}).json()["hits"]:
            if c.get("parent_id") != sid or not c.get("comment_text"):
                continue
            linha1 = _limpo(re.split(r"<p>", c["comment_text"], maxsplit=1)[0])
            if nome == "freelancer" and not linha1.upper().startswith("SEEKING FREELANCER"):
                continue                       # o resto é gente se oferecendo
            if not re.search(r"remote", linha1, re.I):
                continue
            # 'Acme | Embedded Eng | REMOTE (US) | $150k': o local fica nos pedaços depois do 1º
            pedacos = [p.strip() for p in linha1.split("|")]
            out.append(_vaga("hn", c["objectID"], linha1, pedacos[0],
                             f"https://news.ycombinator.com/item?id={c['objectID']}",
                             " ".join(p for p in pedacos if re.search(r"remote", p, re.I)),
                             _sal_texto(linha1), c.get("created_at"), c["comment_text"]))
    return out


# empresas com página de vagas pública (Greenhouse, Lever, Ashby): embarcados/Linux,
# robótica, treino de IA e remotas que contratam fora dos EUA. Conferidas em 12/2026;
# empresa que muda de plataforma só falha (aviso no /vagas)
EMPRESAS = {
    "canonical": "gh", "toradex": "gh", "collabora": "lever", "gitlab": "gh", "grafanalabs": "gh",
    "elastic": "gh", "mongodb": "gh", "chainguard": "gh", "tailscale": "gh", "vercel": "gh", "netlify": "gh",
    "samsara": "gh", "verkada": "gh", "oura": "gh", "whoop": "ashby", "eightsleep": "ashby",
    "foxglove": "ashby", "anybotics": "lever", "dexterity": "lever", "polymath": "ashby", "sanctuary": "ashby",
    "standardbots": "ashby", "serverobotics": "ashby", "physicalintelligence": "ashby", "wayve": "ashby",
    "1x": "ashby", "skydio": "ashby", "figureai": "gh", "agilityrobotics": "gh", "apptronik": "gh",
    "formic": "gh", "locusrobotics": "gh", "outrider": "gh", "tenstorrent": "gh",
    "scaleai": "gh", "snorkelai": "gh", "handshake": "ashby", "invisibletech": "gh", "turing": "gh",
    "labelbox": "gh", "toloka": "gh", "prolific": "gh", "toptal": "lever", "posthog": "ashby",
    "supabase": "ashby", "kong": "ashby", "sentry": "ashby", "zapier": "ashby", "terminal": "ashby",
}
POR_VEZ = 10                 # empresas por leitura (a fonte roda a cada 15 min: todas em ~1 h 15)
_fila_empresas: list[str] = []


def _remota(*textos) -> bool:
    return any(re.search(r"remote|remoto|anywhere|worldwide|distributed|home[- ]based", t or "", re.I)
               for t in textos)


def _greenhouse(slug: str) -> list[dict]:
    out = []
    for x in _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json()["jobs"]:
        loc, id_ = (x.get("location") or {}).get("name", ""), f"gh:{slug}:{x['id']}"
        v = _vaga("empresa", id_, x.get("title"), x.get("company_name") or slug,
                  x.get("absolute_url"), loc, None, x.get("first_published") or x.get("updated_at"),
                  local_ok=None if _remota(loc) else False)
        # descrição só de quem passa no título e no local (a lista sem conteúdo é leve)
        if avaliar(v)[2] == "":
            d = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{x['id']}").json()
            texto = html.unescape(d.get("content") or "")
            v = _vaga("empresa", id_, v["titulo"], v["empresa"], v["url"], loc, _sal_texto(_limpo(texto)),
                      v["data"], texto, v["local_ok"])
        out.append(v)
    return out


def _lever(slug: str) -> list[dict]:
    out = []
    for x in _get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}).json():
        cat = x.get("categories") or {}
        loc = ", ".join(cat.get("allLocations") or [cat.get("location") or ""])
        sr = x.get("salaryRange") or {}
        per = {"per-hour-wage": "hora"}.get(sr.get("interval"), "ano")
        texto = " ".join([x.get("descriptionPlain") or "", x.get("additionalPlain") or ""]
                         + [f"{li.get('text')} {_limpo(li.get('content'))}" for li in x.get("lists") or []])
        out.append(_vaga("empresa", f"lever:{slug}:{x['id']}", x.get("text"), slug, x.get("hostedUrl"), loc,
                         _sal(sr.get("min"), sr.get("max"), per, sr.get("currency")) if sr else _sal_texto(texto),
                         x.get("createdAt", 0) // 1000 or "", texto,
                         None if x.get("workplaceType") == "remote" or _remota(loc) else False,
                         cat.get("commitment") or ""))
    return out


def _ashby(slug: str) -> list[dict]:
    out = []
    for x in _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                  params={"includeCompensation": "true"}).json()["jobs"]:
        if not x.get("isListed", True):
            continue
        locs = [x.get("location") or ""] + [s.get("location", "") for s in x.get("secondaryLocations") or []]
        comp = (x.get("compensation") or {}).get("compensationTierSummary") or ""
        out.append(_vaga("empresa", f"ashby:{slug}:{x['id']}", x.get("title"), slug, x.get("jobUrl"),
                         ", ".join(l for l in locs if l), _sal_texto(comp), x.get("publishedAt"),
                         x.get("descriptionPlain") or "",
                         None if x.get("isRemote") or x.get("workplaceType") == "Remote" or _remota(*locs) else False,
                         x.get("employmentType") or ""))
    return out


def empresas() -> list[dict]:
    """POR_VEZ empresas por leitura, em rodízio."""
    global _fila_empresas
    if not _fila_empresas:
        _fila_empresas = list(EMPRESAS)
    lote, _fila_empresas = _fila_empresas[:POR_VEZ], _fila_empresas[POR_VEZ:]
    out = []
    for slug in lote:
        try:
            out += {"gh": _greenhouse, "lever": _lever, "ashby": _ashby}[EMPRESAS[slug]](slug)
        except Exception as e:             # uma empresa fora não derruba o lote
            logger.warning(f"vagas: empresa {slug} falhou: {e!r}")
    return out


FONTES = {"mercor": mercor, "remoteok": remoteok, "remotive": remotive, "himalayas": himalayas,
          "jobicy": jobicy, "wwr": wwr, "workingnomads": workingnomads, "hn": hn, "empresas": empresas}


# ── FILTRO ────────────────────────────────────────────────

def local_aceita(v: dict) -> bool | None:
    """True = aceita quem mora no Brasil, False = não, None = não diz."""
    if v["local_ok"] is not None:
        return v["local_ok"]
    loc = v["local"].lower()
    if re.search(ACEITA_LOCAL, loc):
        return True
    return None if not re.sub(SO_REMOTO, "", loc) else False


def _usd(sal: dict) -> bool:
    return sal["moeda"] in ("USD", "EUR", "GBP", "CHF", "CAD", "AUD")


def avaliar(v: dict) -> tuple[list[str], int, str]:
    """(trilhas, nota, motivo de recusa ou '')."""
    t = v["titulo"].lower()
    if re.search(RECUSA_TITULO, t):
        return [], 0, "cargo"
    trilhas = [n for n, (_, rx) in TRILHAS.items() if re.search(rx, t)]
    if re.search(PTBR, t) and re.search(PTBR_TECNICA, t):
        trilhas.insert(0, "ptbr")
    if re.search(r"macos|macbook|\bmac\b", t):
        return trilhas, 0, "pede MacBook"
    if not trilhas and v["fonte"] == "mercor" and re.search(MERCOR_TECNICA, t):
        trilhas = ["ia"]
    if not trilhas and re.search(FORTE_NA_DESCRICAO, v["texto"].lower()):
        trilhas = ["embarcado"]
    if not trilhas:
        return [], 0, "fora do perfil"
    loc = local_aceita(v)
    if loc is False:
        return trilhas, 0, "local"
    s = v["sal"]
    if s and _usd(s) and ((s["per"] == "ano" and s["max"] < MIN_ANO_USD)
                          or (s["per"] == "hora" and s["max"] < MIN_HORA_USD)):
        return trilhas, 0, "salário"
    texto = f"{v['titulo']} {v['texto']}".lower()
    if falta := next((nome for rx, nome in REQUISITO if re.search(rx, texto)), ""):
        return trilhas, 0, f"pede {falta}"
    if v["data"] and v["fonte"] not in ("mercor", "empresa"):   # na página da empresa, listada = aberta
        idade = datetime.now(timezone.utc) - datetime.fromisoformat(v["data"]).replace(tzinfo=timezone.utc)
        if idade.days > IDADE_MAX_DIAS:
            return trilhas, 0, "antiga"
    nota = max(TRILHAS[n][0] for n in trilhas) + len(trilhas) - 1 + (1 if loc else 0)
    if s and _usd(s):                      # salário declarado e acima do piso vale muito
        nota += 2 + ((s["per"] == "hora" and s["max"] >= 60) or (s["per"] == "ano" and s["max"] >= 120_000))
    if re.search(r"portuguese|português|brazilian", texto):
        nota += 1                          # português é vantagem dele
    if re.search(r"junior|\bjr\b|graduate|associate|entry[- ]level|mid[- ]level|\bmid\b", v["titulo"].lower()):
        nota += 1                          # vaga que ele consegue de fato
    if nota < NOTA_MIN:
        return trilhas, nota, "nota baixa"
    return trilhas, nota, ""


# ── BANCO ─────────────────────────────────────────────────

def init():
    global _ativo
    if os.getenv("VAGAS_DESLIGADO"):        # testes e quem não quer o recurso
        return
    with db.get_conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS vagas (
            chave     TEXT PRIMARY KEY,           -- fonte:id
            fonte     TEXT, titulo TEXT, empresa TEXT, local TEXT, url TEXT,
            salario   TEXT,                       -- JSON {min,max,per,moeda} ou NULL
            trilhas   TEXT,                       -- JSON
            nota      INTEGER DEFAULT 0,
            motivo    TEXT,                       -- '' = no perfil
            publicada TEXT,
            visto_em  REAL,
            estado    INTEGER DEFAULT 0,          -- 0 fora, 1 a enviar, 2 enviada
            tipo      TEXT                        -- por hora / contrato / meio período / integral
        );
        """)
        if "tipo" not in {r[1] for r in c.execute("PRAGMA table_info(vagas)")}:
            c.execute("ALTER TABLE vagas ADD COLUMN tipo TEXT")
        c.execute("DELETE FROM vagas WHERE visto_em < ?", (time.time() - GUARDA_DIAS * 86400,))
        # o que não foi enviado é relido e julgado de novo: regra nova vale p/ tudo que não saiu
        c.execute("DELETE FROM vagas WHERE estado != 2")
    _ativo = True


def gravar(vagas: list[dict]) -> int:
    """Grava as inéditas; devolve quantas entraram no perfil."""
    novas = 0
    with db.get_conn() as c:
        conhecidas = {r[0] for r in c.execute("SELECT chave FROM vagas")}
        for v in vagas:
            if v["chave"] in conhecidas:
                continue
            conhecidas.add(v["chave"])
            trilhas, nota, motivo = avaliar(v)
            novas += not motivo
            c.execute("INSERT INTO vagas (chave, fonte, titulo, empresa, local, url, salario, trilhas, nota, "
                      "motivo, publicada, visto_em, estado, tipo) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (v["chave"], v["fonte"], v["titulo"], v["empresa"], v["local"], v["url"],
                       json.dumps(v["sal"]) if v["sal"] else None, json.dumps(trilhas), nota, motivo,
                       v["data"], time.time(), 0 if motivo else 1, v["tipo"]))
    return novas


# ── TELEGRAM ──────────────────────────────────────────────

def _sal_txt(s: dict | None) -> str:
    if not s:
        return ""
    sim = {"USD": "$", "EUR": "€", "GBP": "£"}.get(s["moeda"], s["moeda"] + " ")
    if s["per"] == "ano":
        f = lambda v: f"{v / 1000:.0f}k"  # noqa: E731
        suf = "/ano"
    else:
        f = lambda v: f"{v:.0f}"          # noqa: E731
        suf = "/h" if s["per"] == "hora" else "/tarefa"
    faixa = f(s["min"]) if s["min"] == s["max"] else f"{f(s['min'])}–{f(s['max'])}"
    return f"💵 {sim}{faixa}{suf}"


def _linha(v: dict) -> str:
    esc = telegram.esc
    tr = json.loads(v["trilhas"])
    info = " · ".join(x for x in (f"🌎 {esc(v['local'] or '?')}",
                                  _sal_txt(json.loads(v["salario"]) if v["salario"] else None),
                                  {"por hora": "⏱ por hora", "por tarefa": "⏱ por tarefa", "contrato": "📝 contrato", "meio período": "🕐 meio período",
                                   "integral": "🏢 integral"}.get(v.get("tipo") or "", ""), v["fonte"]) if x)
    return (f"{''.join(EMOJI[t] for t in tr)} <a href=\"{esc(v['url'])}\"><b>{esc(v['titulo'])}</b></a>"
            f" — {esc(v['empresa'])}\n   {info}")


def _enviar(texto: str) -> bool | None:
    """True = entregue; False = Telegram/rede fora (tenta depois); None = recusado de vez (4xx)."""
    if not (TOKEN and CHAT_ID):
        if telegram._enviar(texto):
            return True
        return False if telegram.falha_de_rede() else None
    for parte in telegram._partes(texto):
        try:
            r = telegram.http.post(f"{telegram.API}/bot{TOKEN}/sendMessage", timeout=10, json={
                "chat_id": CHAT_ID, "text": parte, "parse_mode": "HTML", "disable_web_page_preview": True})
        except Exception as e:
            logger.error(f"vagas: Telegram fora: {telegram.sem_token(e)}")
            return False
        if not r.ok:
            logger.error(f"vagas: Telegram recusou ({r.status_code}): {r.text[:200]}")
            return False if r.status_code == 429 or r.status_code >= 500 else None
    return True


def _pendentes(limite: int) -> list[dict]:
    with db.get_conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM vagas WHERE estado=1 ORDER BY nota DESC, publicada DESC LIMIT ?", (limite,))]


def enviar_resumo(forcar=False) -> bool:
    global _ultimo_resumo
    if not forcar and time.monotonic() - _ultimo_resumo < RESUMO_MIN * 60:
        return False
    lote = _pendentes(MAX_RESUMO)
    if not lote:
        return False
    with db.get_conn() as c:
        resto = c.execute("SELECT COUNT(*) FROM vagas WHERE estado=1").fetchone()[0] - len(lote)
    texto = (f"💼 <b>Vagas remotas</b> · {len(lote)} nova(s)\n\n" + "\n\n".join(map(_linha, lote))
             + (f"\n\n+{resto} na fila (próximo resumo em {RESUMO_MIN} min)" if resto > 0 else ""))
    if _enviar(texto) is False:
        return False                       # Telegram fora: tenta na próxima volta
    _ultimo_resumo = time.monotonic()
    with db.get_conn() as c:               # entregue ou recusado de vez (4xx): não repete
        c.executemany("UPDATE vagas SET estado=2 WHERE chave=?", [(v["chave"],) for v in lote])
    logger.info(f"vagas: resumo com {len(lote)} (+{max(resto, 0)} na fila)")
    return True


# ── O LAÇO (chamado pelo monitor a cada volta) ────────────

def ciclo():
    if not _ativo:
        return
    agora = time.monotonic()
    fonte = next((f for f in FONTES if _proxima.get(f, 0) <= agora), None)
    if fonte:
        _proxima[fonte] = agora + INTERVALO[fonte] * 60
        try:
            lidas = FONTES[fonte]()
            novas = gravar(lidas)
            _estado[fonte] = f"{len(lidas)} lidas, {novas} nova(s) no perfil · {datetime.now():%H:%M}"
        except Exception as e:             # uma fonte fora não para as outras
            _estado[fonte] = f"falhou {datetime.now():%H:%M}: {str(e)[:60]}"
            logger.warning(f"vagas [{fonte}] falhou: {e!r}")
    enviar_resumo()


AJUDA = ("💼 <b>Vagas remotas</b>\n"
         "<code>/vagas</code> — estado das fontes · <code>/vagas agora</code> — manda o próximo resumo já · "
         "<code>/vagas top</code> — as 10 melhores dos últimos 14 dias")


def comando(args: list[str]) -> str:
    sub = (args[0].lower() if args else "")
    if sub == "agora":
        return "" if enviar_resumo(forcar=True) else "Nada na fila (ou Telegram fora)."
    if sub == "top":
        with db.get_conn() as c:
            linhas = [dict(r) for r in c.execute(
                "SELECT * FROM vagas WHERE motivo='' AND visto_em > ? ORDER BY nota DESC, publicada DESC "
                "LIMIT 10", (time.time() - 14 * 86400,))]
        return ("💼 <b>Melhores vagas (14 dias)</b>\n\n" + "\n\n".join(map(_linha, linhas))) if linhas \
            else "Nenhuma vaga no perfil nos últimos 14 dias."
    with db.get_conn() as c:
        cont = dict(c.execute("SELECT estado, COUNT(*) FROM vagas GROUP BY estado").fetchall())
    linhas = [AJUDA, "", f"Na fila: {cont.get(1, 0)} · enviadas: {cont.get(2, 0)} · fora do perfil: {cont.get(0, 0)}"]
    linhas += [f"• {f}: {telegram.esc(_estado.get(f, 'ainda não lida'))}" for f in FONTES]
    return "\n".join(linhas)


if __name__ == "__main__":     # ensaio sem Telegram: ./venv/bin/python vagas.py [fonte]
    import sys
    POR_VEZ = len(EMPRESAS)    # ensaio: todas as empresas de uma vez
    for nome in sys.argv[1:] or FONTES:
        try:
            vs = FONTES[nome]()
        except Exception as e:
            print(f"== {nome}: FALHOU {e!r}")
            continue
        boas = [(avaliar(v), v) for v in vs]
        ok = sorted([(a, v) for a, v in boas if not a[2]], key=lambda x: -x[0][1])
        print(f"== {nome}: {len(vs)} lidas, {len(ok)} no perfil")
        from collections import Counter
        print("   recusas:", dict(Counter(a[2] for a, _ in boas if a[2]).most_common()))
        for (tr, nota, _), v in ok:
            print(f"  {nota} {','.join(tr):16} {v['titulo'][:58]:58} | {v['empresa'][:14]:14} | {v['local'][:28]:28} | "
                  f"{_sal_txt(v['sal'])} | {v['tipo']} | {v['data'][:10]} | {v['url']}")
