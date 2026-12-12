"""
xianyu.py — buscas no Xianyu (闲鱼, goofish.com): só o preço, alerta no mesmo Telegram

Separado da OLX de propósito: as regras do avaliador são em português e o caminho
da OLX (descrição, 410, mercado por variante) não serve aqui. Cada busca é
específica (o termo já diz o produto): lê os anúncios MAIS RECENTES, descarta por
palavra (defeito, "compro", aluguel + as da busca), e avisa o que custa até o teto
em ¥. Referência: a mediana dos anúncios da própria busca vistos em 30 dias.

Login: sem conta a API recusa (RGV587). O bot usa a sessão de quem o roda: os
cookies do Firefox (cookies.sqlite + os de sessão, que só existem no
sessionstore) e, depois, a cópia que ele mesmo mantém em data/. Sessão vencida =
aviso no Telegram para entrar de novo no goofish.com pelo Firefox. Captcha ou
bloqueio = pausa e aviso: o bot nunca tenta resolver.
"""
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import statistics
import tempfile
import time
from datetime import datetime
from pathlib import Path

from curl_cffi import requests

import banco as db
import espera
import telegram
from validacao import FUSO

logger = logging.getLogger(__name__)

# ── AJUSTES ───────────────────────────────────────────────

APP_KEY = "34839810"                       # o do site goofish.com
API = "https://h5api.m.goofish.com/h5/{api}/1.0/"
COOKIES = Path(__file__).parent / "data" / "xianyu_cookies.json"
INTERVALO_MIN = 30                         # min; a conta é a do usuário: nada de rajada
PAGINAS = 3                                # 90 anúncios por volta (mais recentes primeiro)
PISO_MEDIANA = 0.3                         # abaixo de 30% da mediana = isca ("¥1, pergunte")
ABAIXO_PADRAO = 0.10                       # teto padrão: a mediana da busca menos 10%
PECHINCHA = 0.20                           # 20%+ abaixo da mediana: o alerta diz PECHINCHA
MAX_ALERTAS = 5                            # por volta, como na OLX
PAUSA_BLOQUEIO = 3600                      # s; dobra a cada bloqueio seguido, até 6 h
PAUSA_SESSAO = 1800                        # s entre releituras do Firefox com a sessão vencida
# ponytail: lista fixa de palavras; anúncio que fala de defeito de outro jeito passa.
# A busca acrescenta as dela com sem=. Nada de "配件"/"包装盒": "caixa e acessórios
# completos" (原装盒子配件全, 带包装盒) é anúncio BOM e era descartado
RECUSA = ("故障", "坏卡", "已坏", "坏了", "坏的", "维修", "花屏", "不亮", "报废", "求购", "收购",
          "回收", "出租", "租赁", "空盒", "仅盒", "只有盒")
NEGA = "无没不非未零"                       # 无维修无暗病 = "sem reparo": não é defeito

_ativo = False                             # init() liga; sem ele (testes, Docker sem Firefox) nada roda
_pausa_ate = 0.0
_bloqueios = 0
_sessao_avisada = False
_http = None


class SessaoVencida(Exception):
    pass


class Bloqueio(Exception):
    pass


# ── BANCO ─────────────────────────────────────────────────

def init():
    global _ativo
    with db.get_conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS xianyu_buscas (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            termo         TEXT NOT NULL,
            preco_max     REAL NOT NULL,            -- teto fixo em ¥ (0 = relativo, ver abaixo)
            abaixo        REAL DEFAULT 0,           -- teto = mediana × (1 − abaixo)
            preco_min     REAL DEFAULT 0,
            sem           TEXT DEFAULT '[]',        -- palavras que descartam (JSON)
            com           TEXT DEFAULT '[]',        -- ao menos uma tem de estar no título (JSON)
            pentes        TEXT DEFAULT '[]',        -- configurações aceitas: "64", "48x2" (JSON)
            intervalo_min INTEGER DEFAULT 60,
            ativa         INTEGER DEFAULT 1,
            proximo       REAL,                     -- time.time() da próxima leitura
            ultimo        REAL,
            criado_em     TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS xianyu_vistos (
            busca_id  INTEGER NOT NULL REFERENCES xianyu_buscas(id) ON DELETE CASCADE,
            item_id   TEXT NOT NULL,
            titulo    TEXT,
            preco     REAL,
            dados     TEXT,                         -- o anúncio p/ o alerta (JSON)
            visto_em  REAL,
            alerta    INTEGER DEFAULT 0,            -- 0 não, 1 a enviar, 2 enviado
            PRIMARY KEY (busca_id, item_id)
        );
        """)
        tem = {r[1] for r in c.execute("PRAGMA table_info(xianyu_buscas)")}
        for col, tipo in (("abaixo", "REAL DEFAULT 0"), ("com", "TEXT DEFAULT '[]'"), ("pentes", "TEXT DEFAULT '[]'")):
            if col not in tem:                  # tabela criada por versão anterior
                c.execute(f"ALTER TABLE xianyu_buscas ADD COLUMN {col} {tipo}")
    _ativo = True


def _linhas(q, *a):
    with db.get_conn() as c:
        return [dict(r) for r in c.execute(q, a).fetchall()]


def buscas() -> list[dict]:
    return [{**b, **{k: json.loads(b[k] or "[]") for k in ("sem", "com", "pentes")}}
            for b in _linhas("SELECT * FROM xianyu_buscas ORDER BY id")]


def _vencida() -> dict | None:
    agora = time.time()
    # proximo muito no futuro = relógio do PC andou para trás: roda já (lição da OLX)
    for b in buscas():
        if b["ativa"] and (not b["proximo"] or b["proximo"] <= agora
                           or b["proximo"] > agora + 1.1 * b["intervalo_min"] * 60):
            return b
    return None


def _reagendar(b: dict, minutos=None):
    with db.get_conn() as c:
        c.execute("UPDATE xianyu_buscas SET proximo=?, ultimo=? WHERE id=?",
                  (time.time() + (minutos or b["intervalo_min"]) * 60, time.time(), b["id"]))


# ── SESSÃO (cookies do Firefox) ───────────────────────────

def _lz4(b: bytes) -> bytes:
    """Bloco LZ4 (o sessionstore do Firefox é mozLz4) sem dependência nova: só roda
    quando a sessão é recarregada."""
    out, i, n = bytearray(), 0, len(b)
    while i < n:
        tok = b[i]; i += 1
        lit = tok >> 4
        if lit == 15:
            while True:
                x = b[i]; i += 1; lit += x
                if x != 255:
                    break
        out += b[i:i + lit]; i += lit
        if i >= n:
            break
        off = b[i] | b[i + 1] << 8; i += 2
        ml = tok & 15
        if ml == 15:
            while True:
                x = b[i]; i += 1; ml += x
                if x != 255:
                    break
        ml += 4
        ini = len(out) - off
        if off >= ml:
            out += out[ini:ini + ml]
        else:                                   # cópia que se sobrepõe: byte a byte
            for k in range(ml):
                out.append(out[ini + k])
    return bytes(out)


def _perfis() -> list[str]:
    if os.getenv("XIANYU_FIREFOX"):
        return [os.getenv("XIANYU_FIREFOX")]
    casa = os.path.expanduser("~")
    achados = glob.glob(f"{casa}/snap/firefox/common/.mozilla/firefox/*/cookies.sqlite") + \
        glob.glob(f"{casa}/.mozilla/firefox/*/cookies.sqlite")
    return [os.path.dirname(f) for f in sorted(achados, key=os.path.getmtime, reverse=True)]


def cookies_do_firefox() -> dict:
    """Cookies do goofish.com do perfil mais recente que tenha login (unb)."""
    for perfil in _perfis():
        ck = {}
        with tempfile.TemporaryDirectory() as t:     # o Firefox aberto trava o arquivo: lê a cópia
            for suf in ("", "-wal"):
                if os.path.exists(f"{perfil}/cookies.sqlite{suf}"):
                    shutil.copy(f"{perfil}/cookies.sqlite{suf}", f"{t}/c.sqlite{suf}")
            con = sqlite3.connect(f"{t}/c.sqlite")
            try:
                ck = dict(con.execute("SELECT name, value FROM moz_cookies WHERE host LIKE '%goofish.com'"))
            except sqlite3.Error:
                pass
            finally:
                con.close()
        # cookies de sessão (cookie2, _tb_token_): só no sessionstore. Aberto, o
        # Firefox escreve o recovery; fechado, o sessionstore
        for nome in ("sessionstore-backups/recovery.jsonlz4", "sessionstore.jsonlz4"):
            try:
                dados = json.loads(_lz4(Path(perfil, nome).read_bytes()[12:]))
            except (OSError, ValueError, IndexError):
                continue
            ck.update({c["name"]: c["value"] for c in dados.get("cookies", [])
                       if c.get("host", "").endswith("goofish.com")})
            break
        if ck.get("unb") and ck.get("cookie2"):
            return ck
    return {}


def _salvar_cookies():
    ck = {c.name: c.value for c in _http.cookies.jar if c.domain.endswith("goofish.com")}
    COOKIES.parent.mkdir(exist_ok=True)
    fd = os.open(COOKIES, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # é a conta dele
    with os.fdopen(fd, "w") as f:
        json.dump(ck, f)


def _nova_sessao(ck: dict):
    global _http
    _http = requests.Session(impersonate="chrome")
    for k, v in ck.items():
        _http.cookies.set(k, v, domain=".goofish.com")


def _carregar(do_firefox=False) -> bool:
    ck = {}
    if not do_firefox and COOKIES.exists():
        ck = json.loads(COOKIES.read_text())
    ck = ck or cookies_do_firefox()
    if not ck:
        return False
    _nova_sessao(ck)
    return True


def _mtop(api: str, dados: dict) -> dict:
    """Chamada assinada à API do site. Token vencido vem com o novo no Set-Cookie:
    refaz uma vez."""
    if _http is None and not _carregar():
        raise SessaoVencida("nenhum login do goofish.com no Firefox")
    corpo = json.dumps(dados, separators=(",", ":"), ensure_ascii=False)
    for _ in range(2):
        espera.conferir()
        # o jar pode ter o token em .goofish.com e no host da API: o mais novo é o último
        tk = ([c.value for c in _http.cookies.jar if c.name == "_m_h5_tk"] or [""])[-1].split("_")[0]
        t = str(int(time.time() * 1000))
        r = _http.post(API.format(api=api), data={"data": corpo}, timeout=20, params={
            "jsv": "2.7.2", "appKey": APP_KEY, "t": t, "v": "1.0", "api": api,
            "sign": hashlib.md5(f"{tk}&{t}&{APP_KEY}&{corpo}".encode()).hexdigest(),
            "type": "originaljson", "dataType": "json", "timeout": "20000",
            "accountSite": "xianyu", "sessionOption": "AutoLoginOnly"},
            headers={"Referer": "https://www.goofish.com/", "Origin": "https://www.goofish.com"})
        if r.status_code in (403, 419, 429):
            raise Bloqueio(f"HTTP {r.status_code}")
        j = r.json()
        ret = " ".join(j.get("ret") or [])
        # vencido (sic: EXOIRED), vazio ou inválido: o novo vem no Set-Cookie desta resposta
        if any(k in ret for k in ("TOKEN_EXOIRED", "TOKEN_EMPTY", "TOKEN_ILLEGAL")):
            continue
        if "SESSION_EXPIRED" in ret or "FAIL_SYS_LOGIN" in ret:
            raise SessaoVencida(ret)
        if "RGV587" in ret or "USER_VALIDATE" in ret or "x5sec" in r.text[:2000]:
            raise Bloqueio(ret or "captcha")
        if not ret.startswith("SUCCESS"):
            raise RuntimeError(f"Xianyu respondeu {ret[:120]!r}")
        return j.get("data") or {}
    raise SessaoVencida(ret)


# ── BUSCA ─────────────────────────────────────────────────

def ler_pagina(termo: str, pagina: int) -> list[dict]:
    d = _mtop("mtop.taobao.idlemtopsearch.pc.search", {
        "pageNumber": pagina, "keyword": termo, "fromFilter": True, "rowsPerPage": 30,
        "sortValue": "desc", "sortField": "create", "customDistance": "", "gps": "",
        "propValueStr": {}, "customGps": "", "searchReqFromPage": "pcSearch",
        "extraFilterValue": "{}", "userPositionJson": "{}"})
    itens = []
    for r in d.get("resultList") or []:
        m = ((r.get("data") or {}).get("item") or {}).get("main") or {}
        a, e = (m.get("clickParam") or {}).get("args") or {}, m.get("exContent") or {}
        iid = str(a.get("id") or e.get("itemId") or "")
        if not iid or a.get("item_type", "goods") != "goods":     # anúncio pago/outros blocos
            continue
        try:
            preco = float(a.get("price") or 0)
        except ValueError:
            preco = 0.0
        pub = int(a.get("publishTime") or 0) / 1000
        itens.append({
            "id": iid, "titulo": e.get("title") or "", "preco": preco,
            "local": e.get("area") or "", "querem": int(a.get("wantNum") or 0),
            "publicado": datetime.fromtimestamp(pub, FUSO).strftime("%d/%m %H:%M") if pub else "",
            "foto": (e.get("picUrl") or "").replace("http://", "https://", 1),
            "url": f"https://www.goofish.com/item?id={iid}"})
    return itens


def _cita(t: str, w: str) -> bool:
    """Palavra latina: inteira (sem=ti não pega "multi", pega "3090ti"). Chinesa: em
    qualquer ponto, menos logo depois de uma negação (无维修, 没有花屏)."""
    w = w.lower()
    if w.isascii():
        return re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", t) is not None
    return any(not (t[m.start() - 1:m.start()] in tuple(NEGA) or t[max(0, m.start() - 2):m.start()] == "没有")
               for m in re.finditer(re.escape(w), t))


_CAPACIDADES = {8, 16, 24, 32, 48, 64, 96, 128, 256}
_KIT = (re.compile(r"(?<!\d)(\d{1,3})\s*g(?:b)?\s*[x×*✖]\s*(\d)(?!\d)"),     # 48G*2, 64gx2
        re.compile(r"(?<![\d.])(\d)\s*[x×*✖]\s*(\d{1,3})\s*g"),              # 2x48G, 2*64g
        re.compile(r"(?<!\d)(\d{2,3})\s*[x×*✖]\s*(\d)(?!\d)"))                # 32×2 (sem o g)
_CAP = re.compile(r"(?<!\d)(\d{1,3})\s*g(?:b)?(?![a-z])")


def pentes_do_titulo(t: str) -> str:
    """Configuração de memória do título: "48x2" (2 pentes de 48) ou "64" (1 pente).
    Kit só quando escrito (48G*2, 2x48G); capacidade sozinha = 1 pente. "" = não diz.
    ponytail: "64G 两根" fica como 1 pente: "有两根" (tenho duas p/ vender, preço de uma)
    é mais comum do que kit escrito por extenso"""
    t = t.lower()
    for i, rx in enumerate(_KIT):
        for m in rx.finditer(t):
            cap, qtd = (int(m[2]), int(m[1])) if i == 1 else (int(m[1]), int(m[2]))
            if cap in _CAPACIDADES and qtd >= 1:
                return str(cap) if qtd == 1 else f"{cap}x{qtd}"
    caps = [int(c) for c in _CAP.findall(t) if int(c) in _CAPACIDADES]
    return str(caps[0]) if caps else ""


def recusa(b: dict, titulo: str) -> str:
    """O motivo que descarta o anúncio ("" = passa). Número do termo (modelo) tem de
    estar no título: a busca do Xianyu é solta e devolve vizinhos (3090 -> 4090). Com
    pentes= a capacidade do termo (96g) não é exigida: o kit 48G*2 não escreve 96."""
    t = titulo.lower()
    for p in b["termo"].lower().split():
        if b.get("pentes") and re.fullmatch(r"\d+g(?:b)?", p):
            continue
        if any(ch.isdigit() for ch in p) and p not in t.replace(" ", ""):
            return f"sem “{p}” no título"
    if b.get("com") and not any(_cita(t, w) for w in b["com"]):
        return f"sem {'/'.join(b['com'])}"
    if b.get("pentes") and (cfg := pentes_do_titulo(t)) not in b["pentes"]:
        return f"pentes {cfg or '?'}"
    return next((w for w in (*RECUSA, *b["sem"]) if _cita(t, w)), "")


def _chave(i: dict) -> tuple:
    """O mesmo anúncio repetido pelo vendedor (mesmo título e preço) conta uma vez."""
    return (re.sub(r"\s+", "", i["titulo"] or "")[:40], i["preco"])


def referencia(b: dict) -> tuple[float, int]:
    """Mediana (¥) e tamanho da amostra: anúncios da busca vistos em 30 dias que
    passam nas palavras; abaixo de 5 anúncios não há referência."""
    unicos = {_chave(v): v["preco"] for v in _linhas(
        "SELECT titulo, preco FROM xianyu_vistos WHERE busca_id=? AND preco>0 AND visto_em>?",
        b["id"], time.time() - 30 * 86400) if not recusa(b, v["titulo"] or "")}
    precos = list(unicos.values())
    return (statistics.median(precos), len(precos)) if len(precos) >= 5 else (0.0, len(precos))


def _gravar(b: dict, itens: list[dict], elegivel) -> int:
    """Grava os ainda não vistos (alerta=1 nos que valem aviso) e devolve quantos eram novos."""
    with db.get_conn() as c:
        ja = {r[0] for r in c.execute(
            f"SELECT item_id FROM xianyu_vistos WHERE busca_id=? AND item_id IN ({','.join('?' * len(itens))})",
            (b["id"], *[i["id"] for i in itens]))}
        novos = [i for i in itens if i["id"] not in ja]
        # repetição do mesmo anúncio (vendedor republica/duplica): um alerta só
        iguais = {_chave(dict(titulo=r[0], preco=r[1])) for r in c.execute(
            "SELECT titulo, preco FROM xianyu_vistos WHERE busca_id=?", (b["id"],))}
        linhas = []
        for i in novos:
            linhas.append((b["id"], i["id"], i["titulo"], i["preco"], json.dumps(i, ensure_ascii=False),
                           time.time(), 1 if elegivel(i) and _chave(i) not in iguais else 0))
            iguais.add(_chave(i))
        c.executemany("INSERT INTO xianyu_vistos VALUES (?,?,?,?,?,?,?)", linhas)
    return len(novos)


def teto(b: dict, mediana: float) -> float:
    """Teto em ¥: o fixo, ou a mediana menos o desconto (0 = sem referência ainda: não avisa)."""
    return mediana * (1 - b["abaixo"]) if b.get("abaixo") else b["preco_max"]


def _teto_txt(b: dict, mediana: float = 0) -> str:
    if not b.get("abaixo"):
        return _cny(b["preco_max"])
    return f"mediana −{b['abaixo'] * 100:.0f}%" + (f" ({_cny(teto(b, mediana))})" if mediana else "")


def _ler_teto(v: str | None) -> tuple[float, float]:
    """max= da busca -> (fixo, abaixo). Vazio = padrão; "-10%"/"10%" = relativo; número = fixo."""
    if not v:
        return 0.0, ABAIXO_PADRAO
    if v.endswith("%"):
        pct = abs(float(v.rstrip("%")))
        if not 0 < pct < 100:
            raise ValueError(v)
        return 0.0, pct / 100
    if float(v) <= 0:
        raise ValueError(v)
    return float(v), 0.0


def rodar(b: dict):
    """Uma leitura: as páginas mais recentes até a primeira com algo já visto. A 1ª
    leitura da busca é o estoque (grava sem avisar, como na OLX)."""
    estoque = not _linhas("SELECT 1 FROM xianyu_vistos WHERE busca_id=? LIMIT 1", b["id"])
    mediana, _ = referencia(b)
    piso = max(b["preco_min"] or 0, PISO_MEDIANA * mediana)

    limite = teto(b, mediana)

    def elegivel(i):
        return not estoque and piso <= i["preco"] <= limite and i["preco"] > 0 \
            and not recusa(b, i["titulo"])

    total = 0
    for pagina in range(1, PAGINAS + 1):
        itens = ler_pagina(b["termo"], pagina)
        if not itens:
            break
        novos = _gravar(b, itens, elegivel)
        total += novos
        if novos < len(itens):                     # alcançou o que já tinha visto
            break
        espera.dormir(3)
    _reagendar(b)
    logger.info(f"[xianyu #{b['id']} {b['termo']}] {total} novos" + (" (estoque, sem alerta)" if estoque else ""))


def _texto(b: dict, i: dict) -> str:
    mediana, n = referencia(b)
    ref = (f" ({(i['preco'] / mediana - 1) * 100:+.0f}% vs mediana {_cny(mediana)} de {n})"
           if mediana else " (sem referência ainda)")
    esc = telegram.esc
    selo = "🔥 <b>PECHINCHA</b> · " if mediana and i["preco"] <= mediana * (1 - PECHINCHA) else ""
    return (f"{selo}🇨🇳 <b>XIANYU</b> · {esc(b['termo'])}\n"
            f"💰 <b>{_cny(i['preco'])}</b>{ref} · teto {_teto_txt(b, mediana)}\n"
            f"{esc(i['titulo'][:200])}\n"
            f"📍 {esc(i['local'] or '?')} · publicado {esc(i['publicado'])}"
            + (f" · {i['querem']} querem" if i.get("querem") else "") +
            f"\n🔗 <a href=\"{esc(i['url'])}\">abrir no Xianyu</a>")


def _cny(v) -> str:
    return "¥ " + f"{v or 0:,.0f}".replace(",", ".")


def _baixar_foto(url: str) -> bytes | None:
    """A foto do anúncio (sem login: é CDN pública). Falhou = alerta sem foto."""
    try:
        espera.conferir()
        r = requests.get(url, impersonate="chrome", timeout=15)
        return r.content if r.status_code == 200 and len(r.content) < 5_000_000 else None
    except Exception:          # foto não segura o alerta
        return None


def enviar_pendentes():
    """Alertas marcados e ainda não entregues (Telegram fora na volta anterior)."""
    for v in _linhas("SELECT v.*, b.termo FROM xianyu_vistos v JOIN xianyu_buscas b ON b.id=v.busca_id "
                     "WHERE v.alerta=1 ORDER BY v.visto_em LIMIT ?", MAX_ALERTAS):
        b = next(x for x in buscas() if x["id"] == v["busca_id"])
        i = json.loads(v["dados"])
        if not telegram.enviar_com_foto_baixada(_texto(b, i), _baixar_foto(i.get("foto"))):
            if telegram.falha_de_rede():
                return                             # tenta na próxima volta
        with db.get_conn() as c:                   # entregue ou recusado de vez (4xx): não repete
            c.execute("UPDATE xianyu_vistos SET alerta=2 WHERE busca_id=? AND item_id=?",
                      (v["busca_id"], v["item_id"]))
        logger.info(f"alerta xianyu: [{b['termo']}] {_cny(i['preco'])} {i['titulo'][:50]}")


# ── O LAÇO (chamado pelo monitor a cada volta) ────────────

def ciclo():
    global _pausa_ate, _bloqueios, _sessao_avisada
    if not _ativo or time.monotonic() < _pausa_ate:
        return
    enviar_pendentes()
    b = _vencida()
    if not b:
        return
    try:
        try:
            rodar(b)
        except SessaoVencida:
            # a sessão em uso venceu: relê o Firefox (o usuário pode ter entrado de novo)
            if not _carregar(do_firefox=True):
                raise
            rodar(b)
        _salvar_cookies()
        _bloqueios = 0
        if _sessao_avisada:
            _sessao_avisada = False
            telegram.alertar("xianyu_ok", "✅ <b>Xianyu</b>: login ok, buscas rodando de novo.", 0)
        enviar_pendentes()
    except SessaoVencida as e:
        _pausa_ate = time.monotonic() + PAUSA_SESSAO
        _sessao_avisada = True
        logger.warning(f"xianyu: sessão vencida ({e}); relendo o Firefox em {PAUSA_SESSAO // 60} min")
        telegram.alertar("xianyu_sessao",
                         "🔑 <b>Xianyu</b>: o login venceu. Entre de novo no goofish.com pelo "
                         "Firefox (SMS) que o bot pega a sessão sozinho em até 30 min.", 12)
    except Bloqueio as e:
        pausa = min(PAUSA_BLOQUEIO * 2 ** _bloqueios, 6 * 3600)
        _bloqueios += 1
        _pausa_ate = time.monotonic() + pausa
        logger.warning(f"xianyu: bloqueio/captcha ({e}); pausado por {pausa // 60} min")
        telegram.alertar("xianyu_bloqueio",
                         f"⛔ <b>Xianyu</b> pediu verificação ({telegram.esc(str(e)[:60])}). Buscas "
                         f"pausadas por {pausa // 60} min; se repetir, abra o goofish.com no Firefox "
                         "e resolva por lá.", 12)
    except (espera.Encerrar, espera.PrazoEstourado):
        raise
    except Exception as e:
        logger.warning(f"[xianyu #{b['id']}] falhou: {e!r}")
        _reagendar(b)


# ── COMANDO /xy ───────────────────────────────────────────

AJUDA = (
    "🇨🇳 <b>Xianyu</b> — buscas específicas, só pelo preço (¥)\n\n"
    "<code>/xy add &lt;termo&gt; [max=-10%|5000] [min=1000] [sem=矿,ti] [intervalo=60]</code>\n"
    "   max: sem nada = mediana −10% (acompanha o mercado); -15% = outro desconto; 5000 = fixo em ¥\n"
    "   termo em chinês ou modelo (o número do modelo tem de estar no título)\n"
    "   seja específico: a mediana é dos anúncios da busca (ex.: sem=ti,整机 tira Ti e PC completo)\n"
    "   sem= palavras que descartam (além de defeito/compro/aluguel)\n"
    "   com= ao menos uma tem de estar no título (ex.: com=服务器,ecc,rdimm)\n"
    "   pentes= memória: 64 = 1 pente de 64 GB; 96,48x2 = 1×96 ou 2×48\n"
    "<code>/xy</code> — lista · <code>/xy teto &lt;id&gt; &lt;-10%|¥&gt;</code> · <code>/xy pausar|retomar &lt;id&gt;</code> · "
    "<code>/xy del &lt;id&gt; sim</code>\n\n"
    "Alerta: anúncio novo até o teto, com a diferença p/ a mediana da busca; "
    "🔥 PECHINCHA quando está 20%+ abaixo dela. Sem 5 anúncios de referência, a busca relativa não avisa."
)


def comando(args: list[str]) -> str:
    esc = telegram.esc
    if not args:
        bs = buscas()
        if not bs:
            return AJUDA
        linhas = ["🇨🇳 <b>Buscas no Xianyu</b>"]
        for b in bs:
            mediana, n = referencia(b)
            linhas.append(f"#{b['id']} <b>{esc(b['termo'])}</b> até {_teto_txt(b, mediana)}"
                          + ("" if b["ativa"] else " · pausada")
                          + (f" · mediana {_cny(mediana)} ({n})" if mediana else f" · {n} vistos"))
        return "\n".join(linhas) + "\n\n/xy add … p/ nova busca"
    sub = args[0].lower()
    if sub == "add":
        termo, op = [], {}
        for a in args[1:]:
            k, sep, v = a.partition("=")
            if sep and k.lower() in ("max", "min", "sem", "com", "pentes", "intervalo"):
                op[k.lower()] = v
            else:
                termo.append(a)
        try:
            preco_max, abaixo = _ler_teto(op.get("max"))
            preco_min = float(op.get("min") or 0)
            intervalo = max(INTERVALO_MIN, int(op.get("intervalo") or 60))
        except ValueError:
            return "Teto inválido: <code>max=-10%</code> ou <code>max=5000</code>\n\n" + AJUDA
        if not termo:
            return AJUDA
        sem, com = ([s for s in op.get(k, "").split(",") if s] for k in ("sem", "com"))
        pentes = [p.lower().replace("*", "x").replace("×", "x").rstrip("g") for p in op.get("pentes", "").split(",") if p]
        if not all(re.fullmatch(r"\d+(x\d)?", p) for p in pentes):
            return "pentes= aceita capacidade por pente: <code>pentes=64</code> ou <code>pentes=96,48x2</code>"
        js = lambda v: json.dumps(v, ensure_ascii=False)
        with db.get_conn() as c:
            bid = c.execute("INSERT INTO xianyu_buscas (termo, preco_max, abaixo, preco_min, sem, com, pentes, "
                            "intervalo_min) VALUES (?,?,?,?,?,?,?,?)",
                            (" ".join(termo), preco_max, abaixo, preco_min, js(sem), js(com), js(pentes),
                             intervalo)).lastrowid
        b = {"preco_max": preco_max, "abaixo": abaixo}
        return (f"✅ Xianyu <b>#{bid}</b>: “{esc(' '.join(termo))}” até {_teto_txt(b)}"
                + (f", mín. {_cny(preco_min)}" if preco_min else "")
                + (f", só com {esc('/'.join(com))}" if com else "")
                + (f", pentes {esc(' ou '.join(pentes))}" if pentes else "")
                + (f", sem {esc(', '.join(sem))}" if sem else "")
                + f" · a cada {intervalo} min\nA 1ª leitura só guarda o estoque; avisa os novos depois.")
    if sub in ("pausar", "retomar", "del", "teto"):
        try:
            bid = int(args[1].lstrip("#"))
        except (IndexError, ValueError):
            return f"Uso: /xy {sub} &lt;id&gt;" + (" &lt;-10%|¥&gt;" if sub == "teto" else "")
        if not _linhas("SELECT 1 FROM xianyu_buscas WHERE id=?", bid):
            return f"Busca Xianyu #{bid} não existe."
        with db.get_conn() as c:
            if sub == "teto":
                try:
                    fixo, abaixo = _ler_teto(args[2])
                except (IndexError, ValueError):
                    return f"Uso: /xy teto {bid} &lt;-10%|¥&gt;"
                # o que já foi visto não volta a alertar: o teto novo vale p/ os novos
                c.execute("UPDATE xianyu_buscas SET preco_max=?, abaixo=? WHERE id=?", (fixo, abaixo, bid))
                return (f"✅ Busca Xianyu #{bid}: teto agora {_teto_txt({'preco_max': fixo, 'abaixo': abaixo})} "
                        "(vale p/ os anúncios novos).")
            if sub == "del":
                if len(args) < 3 or args[2].lower() not in ("sim", "s"):
                    return f"Apagar a busca Xianyu #{bid}? Confirme com <code>/xy del {bid} sim</code>"
                c.execute("DELETE FROM xianyu_buscas WHERE id=?", (bid,))
                return f"🗑 Busca Xianyu #{bid} apagada."
            c.execute("UPDATE xianyu_buscas SET ativa=?, proximo=NULL WHERE id=?", (int(sub == "retomar"), bid))
        return f"{'▶' if sub == 'retomar' else '⏸'} Busca Xianyu #{bid} {'retomada' if sub == 'retomar' else 'pausada'}."
    return AJUDA
