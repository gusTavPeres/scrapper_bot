"""
vagas.py — vagas remotas no perfil do dono: lê as fontes, julga e manda as boas no Telegram

O motor é geral; QUEM PROCURA fica em data/vagas_perfil.json (fora do git; modelo em
vagas_perfil.exemplo.json): as trilhas de interesse, as habilidades, o que a pessoa tem
(diploma, anos de experiência, inglês, equipamento, onde mora), o que quer (piso de
pagamento, só trabalho flexível...), as empresas a acompanhar e as buscas das fontes.
Sem o arquivo de perfil o módulo fica desligado.

Mais gente: data/vagas_perfil_<nome>.json, com "chat": "imoveis" (o segundo chat do
bot, ver telegram.py). As fontes são lidas uma vez e cada perfil julga tudo o que foi
lido; cada um tem fila, preferências, botões e /vagas no próprio chat.

De cada vaga o motor tira FATOS da descrição — anos exigidos, diploma, nível de inglês,
senioridade, onde é preciso morar, equipamento, idiomas, tipo de contrato, pagamento —
e compara com o perfil: o que o dono não tem barra a vaga (com o motivo gravado); o
resto vira nota, e os motivos da nota vão escritos no cartão ("bate: ESP32, MQTT",
"pede inglês intermediário"). Só passa quem atinge a nota mínima.

As fontes (vagas_fontes.py) são lidas uma unidade por vez, cada uma no seu intervalo,
com o estado no banco (reinício não relê tudo, fonte que falha 3 vezes seguidas avisa).
As aprovadas saem em cartões com botões (Apliquei / Não serve / silenciar empresa),
poucos por vez, a melhor primeiro. Preferências mudam pelo Telegram: /vagas pref.

Com VAGAS_TELEGRAM_TOKEN e VAGAS_TELEGRAM_CHAT_ID no .env as vagas têm bot próprio
(envio, comandos e botões); sem eles, vão pelo bot principal do projeto.
"""
import gc
import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import banco as db
import espera
import telegram
import vagas_fontes as fontes
from validacao import FUSO

logger = logging.getLogger(__name__)

# ── AJUSTES DO MOTOR (o que é do dono fica no perfil) ─────

PERFIL_ARQ = Path(__file__).parent / "data" / "vagas_perfil.json"
VERSAO_REGRAS = 3            # some 1 quando uma regra do motor mudar: o que não foi enviado é julgado de novo
ORCAMENTO = 20               # s de leitura por volta do monitor (a OLX usa o mesmo laço)
MAX_POR_VOLTA = 6            # unidades (fontes/empresas) lidas por volta
ENVIO_MIN = 30               # min entre lotes de cartões
MAX_ENVIO = 5                # cartões por lote; o resto sai nos próximos
SILENCIO = (23, 7)           # entre essas horas (do FUSO) os cartões chegam sem som
FALHAS_AVISO = 3             # leituras seguidas com erro até avisar
GUARDA_FORA = 30             # dias: vaga recusada que não aparece mais sai do banco
GUARDA_ENVIADA = 400         # dias: a enviada fica (é ela que impede repetir)
ABERTA_DIAS = 3              # vista há menos que isso = ainda está no ar (p/ o /vagas top)
SEM_IDADE = {"mercor", "empresa"}   # nessas fontes, listada = aberta (a data de publicação não envelhece)
NUNCA_VAZIA = {"mercor", "remoteok", "wwr", "jobicy", "workingnomads", "hn", "freelancer", "workana"}   # 0 vagas = formato mudou
MUITAS_PROPOSTAS = 40        # freela com isso de propostas já enviadas não vale o tempo
MOEDA_FORTE = {"USD", "EUR", "GBP", "CHF", "CAD", "AUD"}

TOKEN = os.getenv("VAGAS_TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("VAGAS_TELEGRAM_CHAT_ID", "")

_ativo = False
_PERFIS: dict[str, dict] = {}              # nome -> perfil compilado ("" = o principal, vem primeiro)
_P: dict = {}                              # o perfil em uso (ver _usar)
_NOME = ""
_trava = threading.RLock()                 # o monitor e um comando do Telegram não trocam o perfil um do outro
_unidades: dict[str, tuple] = {}           # nome -> (função, intervalo em min)
_ultimo_envio: dict[str, float] = {}       # perfil -> relógio monotônico do último lote


# ── PERFIL ────────────────────────────────────────────────

def _rx(termos) -> re.Pattern:
    """Lista de termos do perfil -> regex. Termo simples = palavra ou expressão inteira
    (o espaço casa com hífen ou nada: "can bus" pega "CAN-bus" e "canbus"); "robot*" =
    começo de palavra; "re:..." = regex cru. Lista vazia não casa com nada."""
    partes = []
    for t in termos or []:
        t = str(t)
        if t.startswith("re:"):
            partes.append(f"(?:{t[3:]})")
            continue
        nucleo = r"[\s\-]?".join(re.escape(p) for p in t.rstrip("*").split())
        partes.append(rf"(?<!\w){nucleo}" + (r"\w*" if t.endswith("*") else r"(?!\w)"))
    return re.compile("|".join(partes) or r"(?!)", re.I)


@lru_cache(maxsize=8)
def _rx_de(termos: tuple) -> re.Pattern:
    return _rx(termos)


@contextmanager
def _usar(nome: str):
    """Dentro do bloco, o julgamento, as preferências, a fila e o envio são os do perfil `nome`."""
    global _P, _NOME
    with _trava:
        antes = _P, _NOME
        _P, _NOME = _PERFIS[nome], nome
        try:
            yield
        finally:
            _P, _NOME = antes


def carregar_perfil(d: dict, nome: str = ""):
    """Compila um perfil (o dict do JSON) e o deixa como o único. Campo inválido =
    ValueError dizendo qual."""
    global _PERFIS, _P, _NOME
    _PERFIS = {nome: _compilar(d, nome)}
    _P, _NOME = _PERFIS[nome], nome


def _compilar(d: dict, nome: str = "") -> dict:
    try:
        tem, quer = dict(d.get("tem") or {}), dict(d.get("quer") or {})
        trilhas = {}
        for nome, t in (d.get("trilhas") or {}).items():
            trilhas[nome] = {"peso": int(t.get("peso", 2)), "emoji": str(t.get("emoji", "•")),
                             "titulo": _rx(t.get("titulo")), "tambem": _rx(t.get("tambem")) if t.get("tambem") else None,
                             "descricao": _rx(t.get("descricao")), "fontes": set(t.get("fontes") or []),
                             "habilidades": int(t.get("habilidades", 0))}
        if not trilhas:
            raise ValueError("sem nenhuma trilha")
        chat = str(d.get("chat") or "principal")
        if chat not in ("principal", "imoveis"):
            raise ValueError(f"chat {chat!r}: use 'principal' ou 'imoveis'")
        p = {"cru": d, "nome": nome, "chat": chat, "trilhas": trilhas, "tem": tem, "quer": quer,
             "habilidades": [(nome, _rx(termos)) for nome, termos in (d.get("habilidades") or {}).items()],
             "genericas": set(d.get("habilidades_genericas") or []),
             "recusa": _rx(d.get("recusa_titulo")), "mora": _rx(tem.get("mora")),
             "idiomas": {str(i).lower() for i in tem.get("idiomas") or []},
             "equipamento": {str(e).lower() for e in tem.get("equipamento") or []}}
    except (re.error, TypeError, AttributeError) as e:
        raise ValueError(f"perfil inválido: {e}") from e
    return p


def _assinatura() -> str:
    """Muda quando o perfil, uma preferência que entra no julgamento ou uma regra do
    motor muda: é o sinal para julgar de novo o que ainda não foi enviado."""
    prefs = {k: pref(k) for k in ("piso_hora", "piso_ano", "piso_projeto", "so_flexivel", "ingles", "sem", "mudas")}
    cru = json.dumps([VERSAO_REGRAS, _P.get("cru"), prefs], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.md5(cru.encode()).hexdigest()


# ── FATOS (o que a vaga exige, lido da descrição linha a linha) ──

_DESEJAVEL = re.compile(r"\bideal|preferr|nice[- ]to[- ]have|\bbonus|\ba plus\b|\bpluses\b|desirable|desired|"
                        r"preferably|good to have|would be (?:great|nice|a plus)|not required|optional|"
                        r"advantage|desejáve|diferencia", re.I)
_SECAO = re.compile(r"require|must[- ]have|minimum|qualification|what you(?:'|’)?ll (?:bring|need|do)|"
                    r"what we(?:'|’)?re looking for|who you are|about you|your profile|responsibilit|"
                    r"the role|about the|requisito|você", re.I)


def _linhas(texto: str):
    """(linha, é desejável?): 'desejável' vale da linha-título de seção ("Preferred",
    "Nice to have", "Ideal qualifications") até o próximo título, ou na própria linha."""
    desej = False
    for linha in texto.split("\n"):
        titulo = len(linha.split()) <= 8 and not linha.rstrip().endswith((".", ";", ","))
        if titulo and _DESEJAVEL.search(linha):
            desej = True
        elif titulo and _SECAO.search(linha):
            desej = False
        yield linha, desej or bool(_DESEJAVEL.search(linha))


_ANOS = re.compile(r"(?<![\d.$,])(\d{1,2})\s*(\+)?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?(or more\s+)?"
                   r"(?:years?|yrs?|anos)\b(?!['’]?\s*(?:old|ago))", re.I)
_ANOS_EXP = re.compile(r"experienc|experiênc|background|expertise|track record|hands-on|professional|commercial|"
                       r"industry|working|worked|managing|leading|building|developing|programming|designing|"
                       r"writing|shipping|operating|supporting|testing|practice", re.I)
_ANOS_NAO = re.compile(r"vest|been with|stays?\b|tenure|founded|in business|anniversar|warranty|history|"
                       r"over the (?:last|past|next)|(?:last|past|next|first|every|within|for over) \d", re.I)


def anos(texto: str) -> tuple[int, int]:
    """(anos de experiência exigidos, anos só desejáveis): o maior de cada. Numa faixa
    ("2–4 years") vale o começo. "N+ years" e "at least N years" contam sempre; "N years"
    solto só em linha que fala de experiência; tempo de casa, vesting etc. não contam."""
    exig = des = 0
    for linha, desej in _linhas(texto):
        for m in _ANOS.finditer(linha):
            n = int(m[1])
            if n > 20 or _ANOS_NAO.search(linha[max(0, m.start() - 40):m.end() + 25]):
                continue
            if not (m[2] or m[3] or _ANOS_EXP.search(linha)
                    or re.search(r"(?:at least|minimum(?: of)?|min\.?|mínimo de)\s*$", linha[:m.start()], re.I)):
                continue
            if desej:
                des = max(des, n)
            else:
                exig = max(exig, n)
    return exig, des


_GRAU = re.compile(r"\bbachelor|\bmaster(?:['’]s|s)?\s+(?:degree|of|in|or)\b|\bmaster['’]s\b|\bmsc\b|\bbsc\b|"
                   r"\bb\.s\.|\bm\.s\.|\bbs/ms\b|\bbs or ms\b|\bdegree\b|\bph\.?d\b|\bdoctora|\bundergraduate\b|"
                   r"\bpostgrad|\bgraduação\b|\bensino superior\b|\bformação superior\b", re.I)
_GRAU_NAO = re.compile(r"degrees? of|high degree|some degree|\d+[- ]degree|degree of freedom", re.I)
_GRAU_EQUIV = re.compile(r"equivalent|or (?:a )?compelling|or similar|or relevant|or comparable|in lieu|probably|"
                         r"different route|alternative path|not a (?:must|requirement)|"
                         r"or \d\+? years|self[- ]taught|not required|no degree|ou experiência", re.I)
_POS = re.compile(r"\bph\.?d\b|doctora|postgrad|\bmaster", re.I)
_GRADUACAO = re.compile(r"bachelor|\bbsc?\b|\bb\.s\.|undergraduate|graduação", re.I)
_ESTUDANTE = re.compile(r"currently (?:enrolled|pursuing|studying)|\bstudents?\b|recent graduate|final[- ]year|"
                        r"penultimate|cursando|estudante", re.I)
_ORDEM_GRAU = ("", "desejavel", "estudante", "exigido", "pos")


def diploma(texto: str) -> str:
    """'' | 'desejavel' | 'estudante' (pede quem ainda cursa a graduação) | 'exigido'
    (graduação completa) | 'pos' (mestrado/doutorado exigido). Vale o mais forte."""
    achado = ""
    for linha, desej in _linhas(texto):
        if not _GRAU.search(linha) or _GRAU_NAO.search(linha):
            continue
        pos = bool(_POS.search(linha)) and not _GRADUACAO.search(linha)
        if desej or _GRAU_EQUIV.search(linha):
            v = "desejavel"
        elif _ESTUDANTE.search(linha):
            v = "pos" if pos else "estudante"
        else:
            v = "pos" if pos else "exigido"
        if _ORDEM_GRAU.index(v) > _ORDEM_GRAU.index(achado):
            achado = v
    return achado


NIVEIS = ("", "basico", "intermediario", "fluente", "nativo")
_INGLES = (("nativo", re.compile(r"native|bilingual|mother tongue|\bc2\b")),
           ("fluente", re.compile(r"fluen|advanced|proficien|excellent|strong|professional|\bc1\b|business[- ]level|"
                                  r"high level|impeccable|exceptional|outstanding|avançado")),
           ("intermediario", re.compile(r"\bb1\b|\bb2\b|intermedi|good|solid|working|conversational|upper|"
                                        r"comfortable|competent|effective|clear|able to communicate")),
           ("basico", re.compile(r"read|google translate|instructions|basic|básico")))


def ingles(texto: str) -> str:
    """O maior nível de inglês que a vaga pede: '' (não diz) | basico | intermediario |
    fluente | nativo. Lê só o que está perto da palavra "English"."""
    achado = ""
    for linha in texto.split("\n"):
        for m in re.finditer(r"\benglish\b|\binglês\b", linha, re.I):
            perto = linha[max(0, m.start() - 90):m.end() + 60].lower()
            if re.search(r"english (?:classes|lessons|courses|training)|other than english|non-english|aulas de inglês", perto):
                continue
            v = "fluente" if "in addition to english" in perto else \
                next((n for n, rx in _INGLES if rx.search(perto)), "")
            if NIVEIS.index(v) > NIVEIS.index(achado):
                achado = v
    return achado


_SENIORIDADE = (("lideranca", re.compile(r"\bstaff\b|principal|\blead\b|\bhead\b|director|\bvp\b|vice president|"
                                         r"manager|architect|\bchief\b|distinguished|\bfellow\b|gerente|diretor")),
                ("senior", re.compile(r"\bsenior\b|\bsr\.?\b|sênior|\biii\b|\biv\b")),
                ("junior", re.compile(r"junior|júnior|\bjr\.?\b|graduate|associate|entry[- ]level|trainee|"
                                      r"\bintern\b|internship|estági|apprentice|early career|new grad")),
                ("pleno", re.compile(r"mid[- ]level|\bmid\b|\bpleno\b|\bii\b|intermediate")))


def senioridade(titulo: str) -> str:
    """'' | junior | pleno | senior | lideranca, pelo título."""
    t = titulo.lower()
    return next((n for n, rx in _SENIORIDADE if rx.search(t)), "")


_LUGAR = (r"u\.?s\.?a?\.?|united states|uk|united kingdom|britain|eu|european union|europe|eea|emea|canada|"
          r"north america|australia|new zealand|germany|france|spain|portugal|italy|netherlands|poland|ireland|"
          r"sweden|switzerland|india|philippines|singapore|japan|china|mexico|argentina|colombia|chile|israel|"
          r"turkey|nigeria|kenya|south africa|egypt|pakistan|ukraine|romania|apac|asia|brazil|brasil|latam|"
          r"latin america|south america")
_SO_LA = re.compile(
    rf"(?:authori[sz]ed|authori[sz]ation|eligible|eligibility|legally (?:able|permitted|allowed)|right|permission)"
    rf" to work in (?:the )?(?P<a>{_LUGAR})\b|"
    rf"\b(?:must|need to|should|required to) (?:be |currently )?(?:located|based|reside|residing|live|living|resident)"
    rf"(?: and work)? in (?:the )?(?P<b>{_LUGAR})\b|"
    rf"(?<![\w-])(?P<c>{_LUGAR})[- ](?:based|residents?|citizens?)\b(?! (?:company|startup|team|client|customer|firm))|"
    rf"\b(?:only|exclusively) (?:open|available|hiring|considering|accepting)[^.\n]{{0,40}}\b(?:in|from|within) "
    rf"(?:the )?(?P<d>{_LUGAR})\b|"
    rf"\b(?:located|based|residing|live) in (?:the )?(?P<e>{_LUGAR})\b[^.\n]{{0,30}}\b(?:only|required|is required|a must)\b|"
    rf"\bwork authori[sz]ation (?:in|for) (?:the )?(?P<f>{_LUGAR})\b|"
    rf"\b(?P<g>u\.?s\.?) (?:work authori[sz]ation|citizen(?:ship)?|persons?\b)", re.I)
_HABILITACAO = re.compile(r"security clearance|\bclearance\b|\bitar\b|green card|\bts/sci\b|public trust", re.I)


def lugares_exigidos(texto: str) -> list[str]:
    """Onde a vaga diz que é preciso morar ou ter autorização de trabalho (em minúsculas),
    mais 'clearance' quando pede habilitação de segurança/cidadania."""
    achados = []
    for linha in texto.split("\n"):
        for m in _SO_LA.finditer(linha):
            lugar = next(g for g in m.groups() if g).lower().strip(". ")
            if lugar not in achados:
                achados.append(lugar)
        if _HABILITACAO.search(linha) and "clearance" not in achados:
            achados.append("clearance")
    return achados


_EQUIPAMENTO = (
    ("mac", re.compile(r"must (?:own|have)(?: access to)? an? (?:apple )?mac|own a macbook|must own macbook|"
                       r"macbook (?:is )?required|requires? an? mac|macos (?:device|machine|computer) (?:is )?required|"
                       r"apple silicon (?:mac )?(?:is )?required", re.I)),
    ("windows", re.compile(r"windows (?:pc|machine|computer|device|laptop) (?:is )?required|must (?:own|have) a windows", re.I)),
    ("tela grande", re.compile(r"more than 2\.5 megapixels|(?:qhd|1440p|4k) (?:monitor|display) (?:is )?required|"
                               r"dual[- ]monitor (?:setup )?(?:is )?required", re.I)),
    ("iphone", re.compile(r"must (?:own|have) an iphone|iphone (?:is )?required", re.I)),
)
_EQUIP_TITULO = (("mac", re.compile(r"\bmacos\b|\bmacbook\b|\bon mac\b", re.I)),
                 ("windows", re.compile(r"\bon windows\b", re.I)))


def equipamento(titulo: str, texto: str) -> list[str]:
    """Equipamento que a vaga exige do candidato: mac, windows, tela grande, iphone."""
    return [n for n, rx in _EQUIP_TITULO if rx.search(titulo)] + \
           [n for n, rx in _EQUIPAMENTO if rx.search(texto) and not any(n == t for t, r in _EQUIP_TITULO if r.search(titulo))]


_LINGUAS = ("spanish|german|french|italian|dutch|polish|japanese|korean|chinese|mandarin|cantonese|arabic|hindi|"
            "turkish|russian|swedish|danish|norwegian|finnish|hebrew|greek|czech|hungarian|romanian|ukrainian|thai|"
            "vietnamese|indonesian|malay|tagalog|filipino|bengali|urdu|persian|farsi|swahili|portuguese|"
            "pashto|oromo|amharic|somali|yoruba|igbo|hausa|zulu|xhosa|tamil|telugu|marathi|gujarati|punjabi|kannada|"
            "malayalam|nepali|sinhala|burmese|khmer|lao|mongolian|kazakh|uzbek|azerbaijani|georgian|armenian|albanian|"
            "serbian|croatian|bosnian|slovak|slovenian|bulgarian|lithuanian|latvian|estonian|icelandic|catalan|basque|"
            "galician|maori|haitian|creole|tigrinya|kinyarwanda|cebuano|javanese|"
            "français|francês|francesa|espanhol|alemão|alemã|italiano|japonês|chinês|mandarim|russo|árabe")
_LINGUA_EXIGIDA = re.compile(
    rf"\b(?:native|fluent|fluency|proficien\w+|bilingual)\s+(?:level\s+)?(?:in\s+|of\s+)?(?:both\s+)?(?:english\s*(?:and|&|,|/)\s*)?"
    rf"(?P<a>{_LINGUAS})\b|"
    rf"\b(?P<b>{_LINGUAS})\s*(?:\((?:native|fluent|c1|c2)[^)]*\)|native|fluency|speakers?\b|speaking\b|"
    rf"language (?:skills|proficiency) (?:is |are )?required)", re.I)
_LINGUA_PT = {"français": "french", "francês": "french", "francesa": "french", "espanhol": "spanish",
              "alemão": "german", "alemã": "german", "italiano": "italian", "japonês": "japanese", "chinês": "chinese",
              "mandarim": "chinese", "russo": "russian", "árabe": "arabic"}
_LINGUA_TITULO = re.compile(rf"\b(?P<a>{_LINGUAS})\b", re.I)


def idiomas(titulo: str, texto: str) -> set[str]:
    """Idiomas (fora o inglês) que a vaga exige em nível fluente/nativo, ou que estão no
    título (vaga de idioma). Linha de "desejável" não conta."""
    achados = {_LINGUA_PT.get(m["a"].lower(), m["a"].lower()) for m in _LINGUA_TITULO.finditer(titulo)}
    for linha, desej in _linhas(texto):
        if not desej:
            achados |= {_LINGUA_PT.get(l := (m["a"] or m["b"]).lower(), l) for m in _LINGUA_EXIGIDA.finditer(linha)}
    return achados


_CADASTRO = re.compile(r"talent network|talent pool|talent community|standing listing|not a specific job opening|"
                       r"general application|future opportunities|expression of interest|banco de talentos", re.I)


# ── JULGAMENTO ────────────────────────────────────────────

_MUNDO = re.compile(r"worldwide|anywhere|global|international|any location|any country|\bearth\b|everywhere|"
                    r"qualquer lugar|todo o mundo", re.I)
_SO_REMOTO = re.compile(r"remote|remoto|fully|100%|\ball\b|work from home|wfh|home[- ]based|\bor\b|\band\b|"
                        r"first|only|job|position|[()/,;|&+\-.:\s]", re.I)


def local_aceita(v: dict) -> bool | None:
    """True = aceita quem mora onde o dono mora; False = não; None = não diz."""
    if v["local_ok"] is not None:
        return v["local_ok"]
    loc = v["local"]
    if _MUNDO.search(loc) or _P["mora"].search(loc):
        return True
    return None if not _SO_REMOTO.sub("", loc) else False


def _trilhas(v: dict) -> list[str]:
    titulo, achadas = v["titulo"], []
    for nome, t in _P["trilhas"].items():
        if t["fontes"] and v["fonte"] not in t["fontes"]:
            continue
        if t["titulo"].search(titulo) and (not t["tambem"] or t["tambem"].search(titulo)):
            achadas.append(nome)
    if not achadas and v["texto"]:     # título neutro, mas a descrição cita o que é a cara do dono
        achadas = [n for n, t in _P["trilhas"].items()
                   if not t["fontes"] and t["descricao"].search(v["texto"])][:1]
    return achadas


def triagem(v: dict) -> tuple[list[str], str]:
    """O que dá para decidir só com o título e o local: (trilhas, motivo de recusa).
    É também o que decide se vale buscar a descrição nas fontes que a cobram à parte."""
    titulo = v["titulo"]
    if _P["recusa"].search(titulo):
        return [], "cargo fora do perfil"
    nivel = senioridade(titulo)
    maximo = _P["tem"].get("senioridade_max", "pleno")
    if nivel == "lideranca" or (nivel == "senior" and maximo != "senior"):
        return [], "cargo sênior/liderança"
    if (alvo := pref("sem")) and _rx_de(tuple(alvo)).search(titulo):
        return [], "palavra bloqueada"
    if v["empresa"].lower() in {m.lower() for m in pref("mudas") or []}:
        return [], "empresa silenciada"
    trilhas = _trilhas(v)
    if not trilhas:
        return [], "fora das trilhas"
    if local_aceita(v) is False:
        return trilhas, "local"
    return trilhas, ""


def _piso(s: dict | None) -> float | None:
    """O mínimo que o dono aceita na unidade do pagamento da vaga (None = não dá p/ comparar)."""
    if not s or s["moeda"] not in MOEDA_FORTE:
        return None
    return {"hora": pref("piso_hora"), "ano": pref("piso_ano"), "mes": (pref("piso_ano") or 0) / 12,
            "projeto": pref("piso_projeto")}.get(s["per"]) or None


def avaliar(v: dict) -> dict:
    """{'trilhas', 'nota', 'motivo', 'pros', 'avisos'}; motivo '' = aprovada."""
    trilhas, motivo = triagem(v)
    r = {"trilhas": trilhas, "nota": 0, "motivo": motivo, "pros": [], "avisos": []}
    if motivo:
        return r
    tem, pros, avisos = _P["tem"], r["pros"], r["avisos"]
    titulo, texto, s = v["titulo"], v["texto"], v["sal"]
    inteiro = f"{titulo}\n{texto}"

    def fora(porque: str) -> dict:
        r["motivo"] = porque
        return r

    # trilha genérica (marcada no perfil com "habilidades": N) só vale se a vaga citar
    # N habilidades do dono: "Backend Engineer" bem pago não é vaga para ele
    habs = [nome for nome, rx in _P["habilidades"] if rx.search(inteiro)]
    proprias = [h for h in habs if h not in _P["genericas"]]     # "Python", "Linux" toda vaga cita
    trilhas[:] = [n for n in trilhas if len(proprias) >= _P["trilhas"][n]["habilidades"]]
    if not trilhas:
        return fora("pouca aderência às habilidades")
    piso = _piso(s)
    if piso and s["max"] < piso:
        return fora("paga pouco")
    nivel = senioridade(titulo)
    exig, des = anos(texto)
    if exig > int(tem.get("anos", 99)):
        return fora(f"pede {exig}+ anos")
    grau = diploma(texto)
    if grau == "pos" and not tem.get("pos"):
        return fora("pede pós-graduação")
    if grau == "exigido" and not tem.get("diploma"):
        return fora("pede diploma")
    if grau == "estudante" and not (tem.get("cursando") or tem.get("diploma")):
        return fora("pede estudante de graduação")
    pedido = NIVEIS.index(ingles(texto))
    tenho = NIVEIS.index(pref("ingles") if pref("ingles") in NIVEIS else "fluente")
    if pedido - tenho >= 2 or (NIVEIS[pedido] == "nativo" and tenho < pedido):    # nativo não se improvisa
        return fora(f"pede inglês {NIVEIS[pedido]}")
    for lugar in lugares_exigidos(texto):
        if lugar == "clearance":
            return fora("pede habilitação de segurança/cidadania")
        if not _P["mora"].search(lugar):
            return fora(f"só para quem mora/trabalha em: {lugar}")
    if falta := [e for e in equipamento(titulo, texto) if e not in _P["equipamento"]]:
        return fora(f"pede {falta[0]}")
    if falta := sorted(idiomas(titulo, texto) - _P["idiomas"]):
        return fora(f"pede {falta[0]}")
    propostas = int(v["extra"].get("propostas") or 0)
    if propostas >= MUITAS_PROPOSTAS:
        return fora("freela disputado demais")
    flexivel = v["tipo"] in ("por hora", "por tarefa", "projeto", "contrato", "meio período", "estágio")
    if pref("so_flexivel") and v["tipo"] == "integral":
        return fora("tempo integral")
    if v["data"] and v["fonte"] not in SEM_IDADE:
        idade = datetime.now(timezone.utc) - datetime.fromisoformat(v["data"]).replace(tzinfo=timezone.utc)
        if idade.days > int(_P["quer"].get("idade_max_dias", 21)):
            return fora("antiga")

    # a nota, com os motivos que vão no cartão
    nota = max(_P["trilhas"][n]["peso"] for n in trilhas) + (len(trilhas) > 1)
    if habs:
        nota += 2 if len(proprias) >= 3 else 1 if proprias else 0
        pros.append("bate: " + ", ".join((proprias + [h for h in habs if h not in proprias])[:5]))
    if local_aceita(v):
        nota += 1
        if "propostas" not in v["extra"]:      # em freela por projeto isso é óbvio
            pros.append("aceita o seu país")
    if piso:
        largo = s["per"] == "hora" and s["min"] < piso / 2      # "$6–65/h conforme o país": o teto não é promessa
        nota += 1 if largo else 2 + (s["max"] >= 2 * piso)
        if largo:
            avisos.append("faixa de pagamento larga: o valor depende do país/da avaliação")
    elif s and s["moeda"] not in MOEDA_FORTE:
        avisos.append(f"paga em {s['moeda']}")
    if "portuguese" in idiomas(titulo, texto) or re.search(r"portugu[eê]s|brazilian|pt-br", inteiro, re.I):
        nota += 1
        pros.append("pede português")
    if nivel == "junior":
        nota += 1
        pros.append("vaga de entrada")
    if flexivel:
        nota += 1
    if exig and exig >= int(tem.get("anos", 99)):
        avisos.append(f"pede {exig}+ anos de experiência")
    elif des > int(tem.get("anos", 99)):
        avisos.append(f"prefere {des}+ anos de experiência")
    if grau == "desejavel" and not tem.get("diploma"):
        avisos.append("diploma é desejável")
    if grau == "estudante":
        pros.append("para quem ainda estuda")
    if pedido - tenho == 1:
        nota -= 1
        avisos.append(f"pede inglês {NIVEIS[pedido]}")
    if "propostas" in v["extra"]:          # freela: quanto mais proposta, menor a chance
        if propostas >= 20:
            nota -= 1
            avisos.append(f"{propostas} propostas já enviadas")
        else:
            pros.append(f"só {propostas} proposta(s) até agora" if propostas else "nenhuma proposta ainda")
    if v["extra"].get("idioma") == "pt":
        nota += 1
        pros.append("cliente fala português")
    elif v["extra"].get("idioma") == "es":
        avisos.append("cliente fala espanhol")
    if _CADASTRO.search(inteiro):
        nota -= 1
        avisos.append("cadastro permanente: chamam quando aparece projeto")
    r["nota"] = nota
    if nota < int(_P["quer"].get("nota_min", 4)):
        return fora("nota baixa")
    return r


# ── BANCO ─────────────────────────────────────────────────

_COLUNAS = (("tipo", "TEXT"), ("pros", "TEXT"), ("avisos", "TEXT"), ("par", "TEXT"), ("cod", "TEXT"),
            ("acao", "TEXT"), ("enviada_em", "REAL"), ("perfil", "TEXT DEFAULT ''"))


def init():
    """Liga o módulo: tabelas, perfil, unidades de leitura. Sem perfil (ou com
    VAGAS_DESLIGADO no ambiente) fica desligado, e o resto do bot segue igual."""
    global _ativo, _unidades, _PERFIS, _P, _NOME
    _ativo = False
    if os.getenv("VAGAS_DESLIGADO"):
        return
    if not PERFIL_ARQ.exists():
        logger.info(f"vagas: sem {PERFIL_ARQ.name} em data/ — módulo desligado (modelo: vagas_perfil.exemplo.json)")
        return
    perfis = {}
    for arq in [PERFIL_ARQ] + sorted(PERFIL_ARQ.parent.glob(PERFIL_ARQ.stem + "_*.json")):
        nome = arq.stem[len(PERFIL_ARQ.stem) + 1:]
        try:
            p = _compilar(json.loads(arq.read_text(encoding="utf-8")), nome)
        except ValueError as e:                # JSON quebrado também é ValueError
            logger.error(f"vagas: {arq.name}: {e} — " + ("módulo desligado" if not nome else "perfil ignorado"))
            if not nome:
                return
            continue
        if p["chat"] == "imoveis" and not telegram._separado():
            logger.error(f"vagas: {arq.name} quer o chat dos imóveis, mas TELEGRAM_CHAT_ID_IMOVEIS não está "
                         "configurado — perfil ignorado")
            continue
        perfis[nome] = p
    _PERFIS = perfis
    _P, _NOME = perfis[""], ""
    criar_tabelas()
    _unidades = _montar_unidades()
    _ativo = True
    for nome in _PERFIS:
        with _usar(nome):
            _rejulgar_se_mudou()
    logger.info(f"vagas: ligado — {len(_unidades)} unidades de leitura, perfis: "
                + ", ".join(n or "principal" for n in _PERFIS) + (", bot próprio" if TOKEN and CHAT_ID else ""))


def _montar_unidades() -> dict[str, tuple]:
    """As fontes do perfil principal, as empresas de todos e, de cada outro perfil, as
    buscas próprias (himalayas@nome, freelancer@nome, workana@nome). Tudo o que é lido
    passa por todos os perfis."""
    def interessa(v):
        for nome in _PERFIS:
            with _usar(nome):
                if triagem(v)[1] == "":
                    return True
        return False
    principal = dict(_PERFIS[""]["cru"])
    principal["empresas"] = {}
    for p in _PERFIS.values():
        principal["empresas"].update(p["cru"].get("empresas") or {})
    u = fontes.unidades(principal, interessa)
    for nome, p in _PERFIS.items():
        buscas = p["cru"].get("buscas") or {}
        if not nome or not buscas:
            continue
        extra = fontes.unidades({"buscas": buscas}, interessa)
        u.update({f"{un}@{nome}": extra[un] for un in ("himalayas", "freelancer", "workana") if buscas.get(un) and un in extra})
    return u


def criar_tabelas():
    with db.get_conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS vagas (
            chave     TEXT PRIMARY KEY,           -- fonte:id
            fonte     TEXT, titulo TEXT, empresa TEXT, local TEXT, url TEXT,
            salario   TEXT,                       -- JSON {min,max,per,moeda} ou NULL
            trilhas   TEXT,                       -- JSON
            nota      INTEGER DEFAULT 0,
            motivo    TEXT,                       -- '' = aprovada
            publicada TEXT,
            visto_em  REAL,                       -- última vez que a fonte a listou
            estado    INTEGER DEFAULT 0,          -- 0 fora, 1 a enviar, 2 enviada
            tipo      TEXT,                       -- por hora / projeto / contrato / meio período / integral...
            pros      TEXT, avisos TEXT,          -- JSON: os motivos da nota (vão no cartão)
            par       TEXT,                       -- empresa|título normalizados: a mesma vaga em outra fonte
            cod       TEXT,                       -- id curto dos botões
            acao      TEXT,                       -- aplicada / descartada (botões)
            enviada_em REAL
        );
        CREATE TABLE IF NOT EXISTS vagas_fontes (
            nome TEXT PRIMARY KEY, proxima REAL, ultima REAL, lidas INTEGER, boas INTEGER,
            falhas INTEGER DEFAULT 0, erro TEXT
        );
        CREATE TABLE IF NOT EXISTS vagas_pref (chave TEXT PRIMARY KEY, valor TEXT);
        """)
        tem = {r[1] for r in c.execute("PRAGMA table_info(vagas)")}
        for col, tipo in _COLUNAS:            # tabela criada por versão anterior
            if col not in tem:
                c.execute(f"ALTER TABLE vagas ADD COLUMN {col} {tipo}")
        c.executescript("CREATE INDEX IF NOT EXISTS vagas_par ON vagas(par);"
                        "CREATE INDEX IF NOT EXISTS vagas_cod ON vagas(cod);"
                        "CREATE INDEX IF NOT EXISTS vagas_perfil ON vagas(perfil, estado);")
        agora = time.time()
        c.execute("DELETE FROM vagas WHERE (estado != 2 AND visto_em < ?) OR visto_em < ?",
                  (agora - GUARDA_FORA * 86400, agora - GUARDA_ENVIADA * 86400))
    _ler_prefs()


def _linhas_sql(q, *a) -> list[dict]:
    with db.get_conn() as c:
        return [dict(r) for r in c.execute(q, a).fetchall()]


def _par(v: dict) -> str:
    n = lambda t: re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()  # noqa: E731
    return f"{n(v['empresa'])}|{n(v['titulo'])}"


def _cod(chave: str) -> str:
    return hashlib.md5(chave.encode()).hexdigest()[:10]


def _ch(chave: str) -> str:
    """A chave da vaga no banco: a da fonte no perfil principal, 'nome|fonte:id' nos outros."""
    return f"{_NOME}|{chave}" if _NOME else chave


def gravar(fichas: list[dict]) -> int:
    """Passa as fichas por todos os perfis (ver _gravar). Devolve quantas foram aprovadas."""
    boas = 0
    for nome in _PERFIS:
        with _usar(nome):
            boas += _gravar(fichas)
    return boas


def _gravar(fichas: list[dict]) -> int:
    """No perfil em uso: marca como vistas as que já conhece e julga e grava as inéditas.
    A mesma vaga (empresa + título) já enviada ou na fila por outra fonte, ou relistada
    com outro id, entra como 'repetida' e não sai de novo."""
    agora, boas = time.time(), 0
    with db.get_conn() as c:
        conhecidas = {r[0] for r in c.execute("SELECT chave FROM vagas WHERE perfil=?", (_NOME,))}
        c.executemany("UPDATE vagas SET visto_em=? WHERE chave=?",
                      [(agora, _ch(v["chave"])) for v in fichas if _ch(v["chave"]) in conhecidas])
        for v in fichas:
            chave = _ch(v["chave"])
            if chave in conhecidas:
                continue
            conhecidas.add(chave)
            a, par = avaliar(v), _par(v)
            if not a["motivo"] and c.execute("SELECT 1 FROM vagas WHERE par=? AND estado>0 AND perfil=?",
                                             (par, _NOME)).fetchone():
                a["motivo"] = "repetida"
            boas += not a["motivo"]
            c.execute("INSERT INTO vagas (chave, fonte, titulo, empresa, local, url, salario, trilhas, nota, motivo, "
                      "publicada, visto_em, estado, tipo, pros, avisos, par, cod, perfil) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (chave, v["fonte"], v["titulo"], v["empresa"], v["local"], v["url"],
                       json.dumps(v["sal"]) if v["sal"] else None, json.dumps(a["trilhas"]), a["nota"], a["motivo"],
                       v["data"], agora, 0 if a["motivo"] else 1, v["tipo"],
                       json.dumps(a["pros"], ensure_ascii=False), json.dumps(a["avisos"], ensure_ascii=False),
                       par, _cod(chave), _NOME))
    return boas


def _rejulgar_se_mudou():
    """Perfil, preferência ou regra mudou: o que ainda não foi enviado sai do banco e
    as unidades vencem — as fontes são relidas e tudo é julgado com a regra nova. O
    que já foi enviado fica (não se repete). ponytail: reler em vez de guardar o texto
    de cada vaga; a Remotive (4 leituras/dia) respeita o intervalo dela mesmo assim."""
    nova = _assinatura()
    with db.get_conn() as c:
        atual = c.execute("SELECT valor FROM vagas_pref WHERE chave=?", (_k("_regras"),)).fetchone()
        if atual and atual[0] == nova:
            return
        c.execute("DELETE FROM vagas WHERE estado != 2 AND perfil=?", (_NOME,))
        c.execute("UPDATE vagas_fontes SET proxima = CASE WHEN nome='remotive' THEN proxima ELSE 0 END")
        c.execute("INSERT INTO vagas_pref (chave, valor) VALUES (?, ?) "
                  "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor", (_k("_regras"), nova))
    if atual:
        logger.info(f"vagas: perfil/regras mudaram ({_NOME or 'principal'}) — o que não foi enviado será relido e julgado de novo")


# ── PREFERÊNCIAS (mudam pelo Telegram; o padrão vem do perfil) ──

_PADRAO = {"piso_hora": 0, "piso_ano": 0, "piso_projeto": 0, "so_flexivel": False, "ingles": "fluente",
           "sem": [], "mudas": [], "pausado": False}


_prefs: dict = {}                          # cópia em memória da tabela vagas_pref (o julgamento lê a cada vaga)


def _k(chave: str) -> str:
    """A chave da preferência no banco: sem prefixo no perfil principal, 'nome:chave' nos outros."""
    return f"{_NOME}:{chave}" if _NOME else chave


def _ler_prefs():
    global _prefs
    with db.get_conn() as c:
        _prefs = {k: json.loads(v) for k, v in c.execute("SELECT chave, valor FROM vagas_pref")
                  if not k.rpartition(":")[2].startswith("_")}


def pref(chave: str):
    """Valor em vigor no perfil em uso: o gravado pelo Telegram, senão o do perfil
    ("quer"; inglês em "tem"), senão o padrão do motor."""
    if _k(chave) in _prefs:
        return _prefs[_k(chave)]
    if chave == "ingles":
        return _P.get("tem", {}).get("ingles", _PADRAO["ingles"])
    return _P.get("quer", {}).get(chave, _PADRAO[chave])


def definir(chave: str, valor):
    with db.get_conn() as c:
        c.execute("INSERT INTO vagas_pref (chave, valor) VALUES (?, ?) "
                  "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor", (_k(chave), json.dumps(valor, ensure_ascii=False)))
    _prefs[_k(chave)] = valor
    if chave != "pausado":
        _rejulgar_se_mudou()


# ── TELEGRAM ──────────────────────────────────────────────

_TIPO_TXT = {"por hora": "⏱ por hora", "por tarefa": "⏱ por tarefa", "projeto": "📦 por projeto",
             "contrato": "📝 contrato", "meio período": "🕐 meio período", "integral": "🏢 integral",
             "estágio": "🎓 estágio"}


def sal_txt(s: dict | None) -> str:
    if not s:
        return ""
    sim = {"USD": "$", "EUR": "€", "GBP": "£", "BRL": "R$ "}.get(s["moeda"], s["moeda"] + " ")
    if s["per"] in ("ano", "mes") and s["max"] >= 10_000:
        f = lambda v: f"{v / 1000:.0f}k"  # noqa: E731
    else:
        f = lambda v: f"{v:.0f}"          # noqa: E731
    suf = {"ano": "/ano", "mes": "/mês", "hora": "/h", "tarefa": "/tarefa", "projeto": " (projeto)"}[s["per"]]
    faixa = f(s["min"]) if s["min"] == s["max"] else f"{f(s['min'])}–{f(s['max'])}"
    return f"💵 {sim}{faixa}{suf}"


def _idade_txt(publicada: str) -> str:
    if not publicada:
        return ""
    dias = (datetime.now(timezone.utc) - datetime.fromisoformat(publicada).replace(tzinfo=timezone.utc)).days
    return "hoje" if dias <= 0 else "ontem" if dias == 1 else f"há {dias} dias" if dias < 60 else f"há {dias // 30} meses"


def cartao(v: dict, curto=False) -> str:
    """O texto de uma vaga (linha do banco). `curto` = sem os motivos (listas)."""
    esc = telegram.esc
    emojis = "".join(_P["trilhas"].get(t, {}).get("emoji", "") for t in json.loads(v["trilhas"] or "[]"))
    s = json.loads(v["salario"]) if v["salario"] else None
    info = " · ".join(x for x in (esc(v["empresa"]), f"🌎 {esc(v['local'] or '?')}", sal_txt(s),
                                  _TIPO_TXT.get(v.get("tipo") or "", ""),
                                  _idade_txt(v["publicada"]) if v["fonte"] not in SEM_IDADE else "") if x)
    linhas = [f"{emojis} <a href=\"{esc(v['url'])}\"><b>{esc(v['titulo'])}</b></a>".strip(), info]
    if not curto:
        if pros := json.loads(v.get("pros") or "[]"):
            linhas.append("✅ " + esc(" · ".join(pros)))
        if avisos := json.loads(v.get("avisos") or "[]"):
            linhas.append("⚠️ " + esc(" · ".join(avisos)))
    return "\n".join(linhas)


def teclado(cod: str, acao: str | None = None) -> dict:
    return {"inline_keyboard": [[
        {"text": ("☑️ " if acao == "aplicada" else "") + "Apliquei", "callback_data": f"vg:a:{cod}"},
        {"text": ("☑️ " if acao == "descartada" else "") + "Não serve", "callback_data": f"vg:n:{cod}"},
        {"text": "🔇 Empresa", "callback_data": f"vg:m:{cod}"}]]}


@contextmanager
def _destino():
    """Para onde vão as mensagens do perfil em uso: o chat dos imóveis (pelo bot
    principal) ou o principal (pelo bot próprio das vagas, se houver)."""
    if _P.get("chat") == "imoveis":
        with telegram._para(telegram.CHAT_IMOVEIS):
            yield
    else:
        with telegram.por_bot(TOKEN, CHAT_ID):
            yield


def _mandar(texto: str, botoes: dict | None = None, mudo=False) -> bool | None:
    """True = entregue; False = Telegram/rede fora (tentar depois); None = recusado de vez."""
    with _destino():
        if telegram._enviar(texto, botoes, mudo=mudo):
            return True
        return False if telegram.falha_de_rede() else None


def enviar_pendentes(forcar=False) -> int:
    """Os cartões da fila de cada perfil (ver _enviar_fila). Devolve quantos saíram."""
    enviados = 0
    for nome in _PERFIS:
        with _usar(nome):
            if not pref("pausado"):
                enviados += _enviar_fila(forcar)
    return enviados


def _enviar_fila(forcar=False) -> int:
    """No perfil em uso: até MAX_ENVIO cartões da fila, a melhor nota primeiro; um lote
    a cada ENVIO_MIN minutos."""
    if not forcar and time.monotonic() - _ultimo_envio.get(_NOME, -1e18) < ENVIO_MIN * 60:
        return 0
    lote = _linhas_sql("SELECT * FROM vagas WHERE estado=1 AND perfil=? ORDER BY nota DESC, publicada DESC LIMIT ?",
                       _NOME, MAX_ENVIO)
    hora, enviados = datetime.now(FUSO).hour, 0
    ini, fim = SILENCIO                      # (23, 7) atravessa a meia-noite; (0, 0) = nunca
    quieto = ini <= hora < fim if ini <= fim else hora >= ini or hora < fim
    for i, v in enumerate(lote):
        ok = _mandar(cartao(v), teclado(v["cod"]), mudo=quieto or i > 0)
        if ok is False:
            break                          # Telegram fora: o resto espera a próxima volta
        with db.get_conn() as c:           # entregue ou recusado de vez (4xx): não repete
            c.execute("UPDATE vagas SET estado=2, enviada_em=? WHERE chave=?", (time.time(), v["chave"]))
        enviados += bool(ok)
    if lote:
        _ultimo_envio[_NOME] = time.monotonic()
    if enviados:
        resto = _linhas_sql("SELECT COUNT(*) n FROM vagas WHERE estado=1 AND perfil=?", _NOME)[0]["n"]
        logger.info(f"vagas: {enviados} cartão(ões) enviado(s) ({_NOME or 'principal'}), {resto} na fila")
    return enviados


def perfil_do_chat(tipos) -> str | None:
    """O perfil de vagas do chat que mandou o comando (pelas modalidades que ele enxerga,
    ver telegram.tipos_do); None = esse chat não tem vagas."""
    if not _ativo or not tipos:
        return None
    imoveis = tuple(tipos) == ("imovel",)
    return next((n for n, p in _PERFIS.items() if (p["chat"] == "imoveis") == imoveis), None)


def callback(dados: str, perfil: str | None = None) -> tuple[str, dict | None]:
    """Clique num botão de cartão ('vg:<a|n|m>:<cod>') -> (aviso, teclado novo). Com
    `perfil`, só vale para as vagas desse perfil (o chat de um não mexe nas do outro)."""
    m = re.fullmatch(r"vg:([anm]):([0-9a-f]{10})", dados or "")
    v = _linhas_sql("SELECT * FROM vagas WHERE cod=?", m[2]) if m else []
    if not v or (perfil is not None and (v[0].get("perfil") or "") != perfil) or (v[0].get("perfil") or "") not in _PERFIS:
        return "Essa vaga não está mais no banco", None
    v = v[0]
    with _usar(v.get("perfil") or ""):
        return _callback(m[1], v)


def _callback(acao: str, v: dict) -> tuple[str, dict | None]:
    if acao == "m":
        mudas = pref("mudas") or []
        if v["empresa"] not in mudas:
            definir("mudas", mudas + [v["empresa"]])
        return f"🔇 {v['empresa']} silenciada (desfazer: /vagas ouvir {v['empresa']})", None
    nova = {"a": "aplicada", "n": "descartada"}[acao]
    nova = None if v["acao"] == nova else nova           # clicar de novo desfaz
    with db.get_conn() as c:
        c.execute("UPDATE vagas SET acao=? WHERE chave=?", (nova, v["chave"]))
    return ({"aplicada": "✅ Anotado: você se candidatou", "descartada": "👎 Anotado: não serve",
             None: "Marcação desfeita"}[nova], teclado(v["cod"], nova))


AJUDA = (
    "💼 <b>Vagas remotas</b>\n"
    "<code>/vagas</code> — situação · <code>/vagas top</code> — as melhores no ar · "
    "<code>/vagas agora</code> — manda o próximo lote já\n"
    "<code>/vagas aplicadas</code> · <code>/vagas descartadas</code> · "
    "<code>/vagas porque &lt;palavra&gt;</code> — por que uma vaga não chegou\n"
    "<code>/vagas fontes</code> — leitura de cada fonte\n"
    "<b>Preferências</b> (<code>/vagas pref</code>):\n"
    "<code>/vagas piso 40</code> — mínimo em US$/h (o anual acompanha: ×2000)\n"
    "<code>/vagas so flexivel</code> | <code>/vagas so tudo</code> — só por hora/projeto/meio período, ou tudo\n"
    "<code>/vagas ingles basico|intermediario|fluente</code> — o SEU nível\n"
    "<code>/vagas sem &lt;palavra&gt;</code> | <code>/vagas com &lt;palavra&gt;</code> — bloquear/liberar palavra no título\n"
    "<code>/vagas ouvir &lt;empresa&gt;</code> — volta a ouvir empresa silenciada\n"
    "<code>/vagas pausar</code> | <code>/vagas retomar</code>"
)


def _lista(titulo: str, linhas: list[dict], vazio: str) -> str:
    if not linhas:
        return vazio
    return f"💼 <b>{titulo}</b>\n\n" + "\n\n".join(cartao(v, curto=True) for v in linhas)


def _prefs_txt() -> str:
    esc = telegram.esc
    return (f"piso: US$ {pref('piso_hora'):g}/h · US$ {pref('piso_ano'):,.0f}/ano".replace(",", ".")
            + f" · US$ {pref('piso_projeto'):g}/projeto\n"
            f"tipo: {'só flexível (hora/projeto/meio período)' if pref('so_flexivel') else 'tudo'}"
            f" · seu inglês: {esc(pref('ingles'))}\n"
            f"palavras bloqueadas: {esc(', '.join(pref('sem') or []) or '—')}\n"
            f"empresas silenciadas: {esc(', '.join(pref('mudas') or []) or '—')}"
            + ("\n⏸ <b>pausado</b>" if pref("pausado") else ""))


def comando(args: list[str], perfil: str = "") -> str:
    """/vagas <sub> ... no perfil dado -> resposta em HTML ('' = a resposta já foi enviada)."""
    if not _ativo:
        return "Vagas desligadas: falta o perfil em data/vagas_perfil.json (modelo: vagas_perfil.exemplo.json)."
    if perfil not in _PERFIS:
        return "Este chat não tem perfil de vagas."
    with _usar(perfil):
        return _comando(args)


def _comando(args: list[str]) -> str:
    esc = telegram.esc
    sub, resto = (args[0].lower() if args else ""), " ".join(args[1:]).strip()
    no_ar = time.time() - ABERTA_DIAS * 86400
    if sub in ("", "status"):
        n = {r["estado"]: r["n"] for r in _linhas_sql("SELECT estado, COUNT(*) n FROM vagas WHERE perfil=? GROUP BY estado", _NOME)}
        acoes = {r["acao"]: r["n"] for r in _linhas_sql(
            "SELECT acao, COUNT(*) n FROM vagas WHERE acao IS NOT NULL AND perfil=? GROUP BY acao", _NOME)}
        ruins = _linhas_sql("SELECT nome FROM vagas_fontes WHERE falhas >= ?", FALHAS_AVISO)
        lidas = _linhas_sql("SELECT COUNT(*) n FROM vagas_fontes WHERE ultima IS NOT NULL")[0]["n"]
        return "\n".join([
            "💼 <b>Vagas remotas</b>",
            f"na fila: <b>{n.get(1, 0)}</b> · enviadas: {n.get(2, 0)} · recusadas: {n.get(0, 0)}",
            f"você marcou: {acoes.get('aplicada', 0)} aplicada(s), {acoes.get('descartada', 0)} descartada(s)",
            f"fontes: {lidas}/{len(_unidades)} já lidas"
            + (f" · ⚠️ com falha: {esc(', '.join(r['nome'] for r in ruins))}" if ruins else " · todas ok"),
            "", _prefs_txt(), "", "Comandos: /vagas ajuda"])
    if sub in ("ajuda", "help"):
        return AJUDA
    if sub == "agora":
        return "" if _enviar_fila(forcar=True) else "Nada na fila agora (ou o Telegram recusou)."
    if sub == "top":
        return _lista("Melhores vagas no ar", _linhas_sql(
            "SELECT * FROM vagas WHERE motivo='' AND visto_em > ? AND COALESCE(acao,'') != 'descartada' AND perfil=? "
            "ORDER BY nota DESC, publicada DESC LIMIT 10", no_ar, _NOME), "Nenhuma vaga aprovada no ar agora.")
    if sub in ("aplicadas", "descartadas"):
        return _lista(f"Vagas {sub}", _linhas_sql(
            "SELECT * FROM vagas WHERE acao=? AND perfil=? ORDER BY enviada_em DESC LIMIT 20", sub[:-1], _NOME),
            f"Nenhuma vaga {sub[:-1]}.")
    if sub == "porque":
        if len(resto) < 3:
            return "Uso: <code>/vagas porque &lt;palavra do título ou empresa&gt;</code>"
        achadas = _linhas_sql("SELECT titulo, empresa, motivo, estado, nota FROM vagas WHERE (titulo LIKE ? OR empresa LIKE ?) "
                              "AND perfil=? ORDER BY visto_em DESC LIMIT 15", f"%{resto}%", f"%{resto}%", _NOME)
        if not achadas:
            return f"Nenhuma vaga lida com “{esc(resto)}”."
        return "\n".join(f"• {esc(v['titulo'][:70])} — {esc(v['empresa'])}: "
                         + (f"<b>aprovada</b> (nota {v['nota']})" if not v["motivo"] else esc(v["motivo"]))
                         for v in achadas)
    if sub == "fontes":
        est = {r["nome"]: r for r in _linhas_sql("SELECT * FROM vagas_fontes")}
        linhas, empresas = ["💼 <b>Fontes</b>"], [0, 0, 0]
        for nome in _unidades:
            e = est.get(nome) or {}
            if ":" in nome and not (e.get("falhas") or 0):      # empresas saudáveis: só o total
                empresas[0] += 1
                empresas[1] += e.get("lidas") or 0
                empresas[2] += e.get("boas") or 0
                continue
            quando = datetime.fromtimestamp(e["ultima"], FUSO).strftime("%d/%m %H:%M") if e.get("ultima") else "ainda não lida"
            linhas.append(f"• {esc(nome)}: {quando}" + (f" · {e.get('lidas') or 0} lidas, {e.get('boas') or 0} novas boas" if e.get("ultima") else "")
                          + (f" · ⚠️ {e['falhas']} falha(s): {esc((e.get('erro') or '')[:80])}" if e.get("falhas") else ""))
        linhas.append(f"• páginas de empresas: {empresas[0]} ok · {empresas[1]} vagas lidas, {empresas[2]} novas boas na última volta")
        return "\n".join(linhas)
    if sub == "pref":
        return "⚙️ <b>Preferências</b>\n" + _prefs_txt() + "\n\nMudar: /vagas ajuda"
    if sub == "piso":
        try:
            valor = float(resto.replace(",", ".").lstrip("$"))
            if not 0 <= valor <= 1000:
                raise ValueError
        except ValueError:
            return "Uso: <code>/vagas piso 40</code> (US$ por hora; 0 = sem piso)"
        definir("piso_hora", valor)
        definir("piso_ano", valor * 2000)
        return f"✅ Piso: US$ {valor:g}/h (US$ {valor * 2000:,.0f}/ano). As vagas ainda não enviadas serão julgadas de novo.".replace(",", ".")
    if sub == "so":
        if resto not in ("flexivel", "flexível", "tudo"):
            return "Uso: <code>/vagas so flexivel</code> (hora/projeto/meio período) ou <code>/vagas so tudo</code>"
        definir("so_flexivel", resto != "tudo")
        return "✅ " + ("Só trabalho flexível: tempo integral fica de fora." if resto != "tudo" else "Todos os tipos de contrato.")
    if sub in ("ingles", "inglês"):
        nivel = resto.replace("á", "a").replace("ç", "c")
        if nivel not in NIVEIS[1:]:
            return "Uso: <code>/vagas ingles basico|intermediario|fluente|nativo</code> — o SEU nível"
        definir("ingles", nivel)
        return (f"✅ Seu inglês: {nivel}. Passa a vaga que pede até um nível acima (com aviso); "
                "mais que isso, fica de fora.")
    if sub in ("sem", "com"):
        if len(resto) < 2:
            return f"Uso: <code>/vagas {sub} &lt;palavra&gt;</code>"
        atual = [p for p in pref("sem") or [] if p.lower() != resto.lower()]
        definir("sem", atual + [resto] if sub == "sem" else atual)
        return f"✅ “{esc(resto)}” " + ("bloqueada nos títulos." if sub == "sem" else "liberada.")
    if sub == "ouvir":
        atual = pref("mudas") or []
        if resto.lower() not in {m.lower() for m in atual}:
            return f"“{esc(resto)}” não está silenciada. Silenciadas: {esc(', '.join(atual) or '—')}"
        definir("mudas", [m for m in atual if m.lower() != resto.lower()])
        return f"✅ {esc(resto)} voltou."
    if sub in ("pausar", "retomar"):
        definir("pausado", sub == "pausar")
        return "⏸ Vagas pausadas: nada é lido nem enviado até /vagas retomar." if sub == "pausar" else "▶ Vagas retomadas."
    return AJUDA


# ── BOT PRÓPRIO (opcional) ────────────────────────────────

_MENU = [("top", "as melhores vagas no ar"), ("agora", "manda o próximo lote já"), ("status", "situação"),
         ("aplicadas", "onde você se candidatou"), ("pref", "preferências"), ("fontes", "leitura das fontes"),
         ("pausar", "pausa leitura e envio"), ("retomar", "retoma"), ("ajuda", "todos os comandos")]


def laco_bot():
    """Long-poll do bot próprio das vagas (só com VAGAS_TELEGRAM_TOKEN/CHAT_ID): os
    mesmos subcomandos de /vagas como comandos diretos (/top, /agora, /pref...) e os
    botões dos cartões. Só o chat configurado é atendido."""
    if not (TOKEN and CHAT_ID):
        return
    api = f"{telegram.API}/bot{TOKEN}"
    try:
        telegram.http.post(f"{api}/setMyCommands", timeout=10, json={
            "commands": [{"command": c, "description": d} for c, d in _MENU]})
    except Exception as e:
        logger.warning(f"vagas: setMyCommands: {telegram.sem_token(e)}")
    logger.info("vagas: bot próprio escutando comandos")
    offset = 0
    while not espera.parar.is_set():
        try:
            dados = telegram.http.get(f"{api}/getUpdates", params={"timeout": 50, "offset": offset}, timeout=60).json()
            if not dados.get("ok", True):
                raise telegram._Recusa(dados)
            for up in dados.get("result", []):
                offset = up["update_id"] + 1
                cq, msg = up.get("callback_query"), up.get("message") or {}
                chat = ((cq.get("message") if cq else msg) or {}).get("chat", {}).get("id")
                if str(chat) != str(CHAT_ID):
                    continue
                if cq:
                    aviso, botoes = callback(cq.get("data", ""))
                    chamadas = [("answerCallbackQuery", {"callback_query_id": cq["id"], "text": aviso})]
                    if botoes:
                        chamadas.append(("editMessageReplyMarkup", {
                            "chat_id": chat, "message_id": cq["message"]["message_id"], "reply_markup": botoes}))
                    for metodo, corpo in chamadas:
                        rr = telegram.http.post(f"{api}/{metodo}", json=corpo, timeout=10)
                        if not rr.ok:
                            logger.warning(f"vagas: {metodo}: {rr.status_code} {rr.text[:150]}")
                    continue
                texto = msg.get("text", "")
                if not texto.startswith("/"):
                    continue
                partes = texto.strip().split()
                cmd = partes[0].lstrip("/").split("@")[0].lower()
                logger.info(f"vagas: comando {texto!r}")
                try:
                    resposta = comando(partes[1:] if cmd == "vagas" else
                                       ["ajuda"] if cmd == "start" else [cmd] + partes[1:])
                except Exception as e:
                    logger.exception("vagas: falha no comando")
                    resposta = f"❌ erro interno: {telegram.esc(e)}"
                if resposta:
                    _mandar(resposta)
        except (telegram.erros.Timeout, telegram.erros.ConnectionError):
            pausa = 2
        except Exception as e:
            logger.warning(f"vagas: polling: {telegram.sem_token(e)}")
            pausa = getattr(e, "espera", 5)
        else:
            continue
        gc.collect()           # o ciclo frame<->exceção prende a conexão (ver telegram.laco_comandos)
        if espera.parar.wait(pausa):
            break


# ── O LAÇO (chamado pelo monitor a cada volta) ────────────

def _vencida() -> str | None:
    """A unidade que mais passou da hora (None = nenhuma). Relógio de parede, porque o
    estado sobrevive ao reinício; 'proxima' muito no futuro = o relógio do PC voltou."""
    agora = time.time()
    est = {r["nome"]: r["proxima"] for r in _linhas_sql("SELECT nome, proxima FROM vagas_fontes")}
    melhor, atraso = None, -1.0
    for nome, (_, intervalo) in _unidades.items():
        prox = est.get(nome) or 0
        if prox > agora + 1.1 * intervalo * 60:
            prox = 0
        if prox <= agora and agora - prox > atraso:
            melhor, atraso = nome, agora - prox
    return melhor


def _anotar(nome: str, **campos):
    cols = ", ".join(f"{k}=excluded.{k}" for k in campos)
    with db.get_conn() as c:
        c.execute(f"INSERT INTO vagas_fontes (nome, {', '.join(campos)}) VALUES (?{', ?' * len(campos)}) "
                  f"ON CONFLICT(nome) DO UPDATE SET {cols}", (nome, *campos.values()))


def ler(nome: str):
    """Lê uma unidade, grava as vagas e anota o resultado. A próxima leitura é marcada
    ANTES: erro, prazo estourado ou pedido de saída no meio não viram leitura em laço."""
    func, intervalo = _unidades[nome]
    agora = time.time()
    _anotar(nome, proxima=agora + intervalo * 60)
    try:
        fichas = func()
        if not fichas and nome.split("@")[0] in NUNCA_VAZIA:
            raise ValueError("a fonte respondeu sem nenhuma vaga (formato mudou?)")
    except Exception as e:
        falhas = (_linhas_sql("SELECT falhas FROM vagas_fontes WHERE nome=?", nome) or [{"falhas": 0}])[0]["falhas"] or 0
        _anotar(nome, falhas=falhas + 1, erro=telegram.sem_token(repr(e))[:200])
        logger.warning(f"vagas [{nome}] falhou ({falhas + 1}x): {telegram.sem_token(repr(e))[:200]}")
        return
    boas = gravar(fichas)
    _anotar(nome, ultima=agora, lidas=len(fichas), boas=boas, falhas=0, erro=None)
    if boas or ":" not in nome:
        logger.info(f"vagas [{nome}]: {len(fichas)} lidas, {boas} nova(s) aprovada(s)")


def _avisar_falhas():
    ruins = _linhas_sql("SELECT nome, erro FROM vagas_fontes WHERE falhas >= ? ORDER BY nome", FALHAS_AVISO)
    ruins = [r for r in ruins if r["nome"] in _unidades]
    if ruins:
        telegram.alertar("vagas_fontes", "⚠️ <b>Vagas</b>: fonte(s) falhando há várias leituras:\n" + "\n".join(
            f"• {telegram.esc(r['nome'])}: {telegram.esc((r['erro'] or '')[:100])}" for r in ruins[:15])
            + "\nDetalhe: /vagas fontes", 24)


def ciclo():
    if not _ativo:
        return
    pausados = 0
    for nome in _PERFIS:
        with _usar(nome):
            pausados += bool(pref("pausado"))
    if pausados == len(_PERFIS):           # todo mundo pausado: nem lê
        return
    fim = time.monotonic() + ORCAMENTO
    for _ in range(MAX_POR_VOLTA):
        if time.monotonic() > fim or not (nome := _vencida()):
            break
        ler(nome)
    _avisar_falhas()
    enviar_pendentes()


# ── ENSAIO (sem banco de produção e sem Telegram) ─────────

def ensaio(nomes: list[str]):
    """./venv/bin/python vagas.py [unidade ...] — lê as fontes e mostra o julgamento."""
    """./venv/bin/python vagas.py [--perfil nome] [unidade ...] — lê as fontes e mostra o
    julgamento de cada perfil (ou só do perfil pedido). Não grava nada nem manda Telegram."""
    global _PERFIS, _P, _NOME
    from collections import Counter
    so = None
    if nomes[:1] == ["--perfil"]:
        so, nomes = nomes[1], nomes[2:]
    arqs = [PERFIL_ARQ] + sorted(PERFIL_ARQ.parent.glob(PERFIL_ARQ.stem + "_*.json"))
    _PERFIS = {a.stem[len(PERFIL_ARQ.stem) + 1:]: _compilar(json.loads(a.read_text(encoding="utf-8")),
                                                        a.stem[len(PERFIL_ARQ.stem) + 1:]) for a in arqs}
    _P, _NOME = _PERFIS[""], ""
    unidades = _montar_unidades()
    fichas = []
    for nome in nomes or unidades:
        try:
            fichas += unidades[nome][0]()
        except Exception as e:
            print(f"== {nome}: FALHOU {e!r}")
    for perfil in _PERFIS:
        if so is not None and perfil != so:
            continue
        motivos, boas, vistas = Counter(), [], set()
        with _usar(perfil):
            for v in fichas:
                if v["chave"] in vistas:
                    continue
                vistas.add(v["chave"])
                a = avaliar(v)
                motivos[a["motivo"] or "APROVADA"] += 1
                if not a["motivo"]:
                    boas.append((a, v))
        print(f"\n===== perfil {perfil or 'principal'}: {len(boas)} aprovada(s) =====")
        for a, v in sorted(boas, key=lambda x: -x[0]["nota"]):
            print(f"{a['nota']:2} {','.join(a['trilhas']):22} {v['titulo'][:60]:60} | {v['empresa'][:16]:16} | "
                  f"{v['local'][:26]:26} | {sal_txt(v['sal'])} | {v['tipo']}\n      + {' · '.join(a['pros'])}"
                  + (f"\n      ! {' · '.join(a['avisos'])}" if a["avisos"] else ""))
        print(dict(motivos.most_common()))


if __name__ == "__main__":
    import sys
    ensaio(sys.argv[1:])
