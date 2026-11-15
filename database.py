"""
database.py — Camada de dados SQLite

Regra permanente: TODO timestamp comparado em SQL é gerado EM SQL
(datetime('now'), UTC com espaço). Hora local do Python em formato ISO ('T')
comparada com isso fez o bot rodar só ~3h/dia por meses ('T' > ' ').

Estado de uma busca = duas colunas independentes:
  status  'ativa' | 'pausada' | 'erro'   (só o usuário pausa; só o scan seta erro)
  fase    'scan'  | 'monitor'            (scan = varre tudo; monitor = só as novidades)
Antes o status recebia o nome da fase ('monitor') no início do scan; uma
interrupção no meio deixava a busca fora de buscas_para_processar PARA SEMPRE.
"""
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent / "data" / "bot.db"
VERSAO_SCHEMA = 1


@contextmanager
def get_conn():
    """Conexão com commit no sucesso e close SEMPRE.
    (`with sqlite3.connect()` NÃO fecha — vazava 1 fd por chamada até
    estourar o limite de 1024 e derrubar o scheduler.)"""
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS buscas (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            nome            TEXT NOT NULL,
            tipo            TEXT NOT NULL DEFAULT 'produto',  -- produto | carro | imovel
            termo           TEXT NOT NULL,
            criterios_inclusao  TEXT DEFAULT '[]',
            criterios_exclusao  TEXT DEFAULT '[]',
            estado          TEXT DEFAULT 'brasil',
            preco_min       INTEGER DEFAULT 0,
            preco_max       INTEGER DEFAULT 0,
            filtro_envio    TEXT DEFAULT 'qualquer',
            filtro_vendedor TEXT DEFAULT 'qualquer',
            garantia        TEXT DEFAULT '',
            instrucoes      TEXT DEFAULT '',
            filtros_extra   TEXT DEFAULT '{}',
            condicao        TEXT DEFAULT 'funcionando',  -- funcionando | defeito | qualquer
            categorias      TEXT DEFAULT '[]',           -- filtro opcional (categorias da OLX)
            mercado         TEXT DEFAULT '',             -- mediana sem o teto (JSON, 1x/dia)
            intervalo_min   INTEGER DEFAULT 30,
            status          TEXT DEFAULT 'ativa',
            fase            TEXT DEFAULT 'scan',
            criado_em       TEXT DEFAULT (datetime('now')),
            ultimo_scan     TEXT,
            proximo_scan    TEXT,
            ultimo_scan_full TEXT
        );

        CREATE TABLE IF NOT EXISTS anuncios (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            busca_id        INTEGER NOT NULL REFERENCES buscas(id) ON DELETE CASCADE,
            url             TEXT NOT NULL,
            hash            TEXT NOT NULL,
            titulo          TEXT,
            preco           REAL,
            local           TEXT,
            data_postagem   TEXT,
            envio           TEXT,
            descricao       TEXT,
            imagem          TEXT DEFAULT '',
            vendedor        TEXT DEFAULT '',
            atributos       TEXT DEFAULT '',
            categoria       TEXT DEFAULT '',                 -- taxonomia da própria OLX
            primeira_vez    TEXT DEFAULT (datetime('now')),
            ultima_vez      TEXT DEFAULT (datetime('now')),
            notificado      INTEGER DEFAULT 0,
            UNIQUE(busca_id, hash)
        );

        CREATE TABLE IF NOT EXISTS analises (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            anuncio_id          INTEGER NOT NULL REFERENCES anuncios(id) ON DELETE CASCADE,
            decisao             TEXT,
            resumo              TEXT,
            pros                TEXT DEFAULT '[]',
            contras             TEXT DEFAULT '[]',
            observacoes         TEXT DEFAULT '[]',
            score               INTEGER,
            preco_vs_mercado_pct INTEGER,
            avaliacao_preco     TEXT,
            recomendacao        TEXT,
            motivo              TEXT,
            alerta              TEXT DEFAULT '',
            gerado_em           TEXT DEFAULT (datetime('now')),
            UNIQUE(anuncio_id)
        );

        CREATE TABLE IF NOT EXISTS historico_precos (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            anuncio_id  INTEGER NOT NULL REFERENCES anuncios(id) ON DELETE CASCADE,
            preco       REAL,
            registrado_em TEXT DEFAULT (datetime('now'))
        );
        """)
        if "alerta" not in {r[1] for r in conn.execute("PRAGMA table_info(analises)")}:
            conn.execute("ALTER TABLE analises ADD COLUMN alerta TEXT DEFAULT ''")
        # fora do _migrar_v1 (que só roda em banco antigo): o banco de produção já
        # migrado ficou sem a coluna e o laço inteiro parou
        if "cep" not in {r[1] for r in conn.execute("PRAGMA table_info(anuncios)")}:
            conn.execute("ALTER TABLE anuncios ADD COLUMN cep TEXT DEFAULT ''")
        if "mercado" not in {r[1] for r in conn.execute("PRAGMA table_info(buscas)")}:
            conn.execute("ALTER TABLE buscas ADD COLUMN mercado TEXT DEFAULT ''")
        # última vez que a página do anúncio respondeu "no ar" (conferência pelo cabeçalho)
        if "verificado_em" not in {r[1] for r in conn.execute("PRAGMA table_info(anuncios)")}:
            conn.execute("ALTER TABLE anuncios ADD COLUMN verificado_em TEXT")
        versao = conn.execute("PRAGMA user_version").fetchone()[0]
        if versao < 1:
            _migrar_v1(conn)
        conn.executescript("""
        -- prioridade: 2 monitor/preço mudou, 1 scan/descrição nova, 0 edição,
        -- -1 reavaliação silenciosa (não notifica)
        CREATE TABLE IF NOT EXISTS fila (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            anuncio_id  INTEGER NOT NULL REFERENCES anuncios(id) ON DELETE CASCADE,
            busca_id    INTEGER NOT NULL,
            prioridade  INTEGER DEFAULT 0,
            tentativas  INTEGER DEFAULT 0,
            criado_em   TEXT DEFAULT (datetime('now')),
            UNIQUE(anuncio_id)
        );
        -- 👍/👎 do usuário. Guarda CÓPIA do texto: o aprendizado sobrevive à
        -- remoção da busca/anúncio (anuncio_id vira NULL)
        -- ficha do imóvel em colunas (preenchida na avaliação): o painel filtra e
        -- ordena por elas e as métricas diárias saem daqui, sem reler o texto
        CREATE TABLE IF NOT EXISTS imoveis (
            anuncio_id   INTEGER PRIMARY KEY REFERENCES anuncios(id) ON DELETE CASCADE,
            custo_total  REAL,      -- aluguel + condomínio + IPTU (ou o preço, em venda)
            condominio   REAL, iptu REAL,
            area         REAL, quartos INTEGER, vagas INTEGER,
            custo_m2     REAL,
            distancia_km REAL,      -- ao ponto de referência da busca (NULL = não medida)
            cidade       TEXT, bairro TEXT,
            subtipo      TEXT       -- "apartamento padrão", "casa em rua pública", "kitchenette"...
        );
        -- foto diária de cada busca: uma tabela por modalidade, porque o que importa
        -- num produto (mercado, pechinchas, envio) não é o que importa num aluguel
        -- (custo total, R$/m², distância, bairros)
        CREATE TABLE IF NOT EXISTS metricas_produto (
            busca_id        INTEGER NOT NULL REFERENCES buscas(id) ON DELETE CASCADE,
            dia             TEXT NOT NULL,         -- data de Brasília
            ativos          INTEGER, novos INTEGER, sumidos INTEGER,
            alertas         INTEGER, boas INTEGER,  -- boas = COMPRAR ativos
            mediana_mercado REAL,      -- a busca SEM o teto (o mercado de verdade)
            mediana_filtro  REAL,      -- os que o filtro coletou
            preco_min       REAL,
            abaixo_do_teto  INTEGER,
            melhor_pct      INTEGER,   -- o mais abaixo do mercado, em %
            com_envio       INTEGER, particulares INTEGER,
            dias_no_ar      REAL,      -- mediana dos ativos
            PRIMARY KEY (busca_id, dia)
        );
        CREATE TABLE IF NOT EXISTS metricas_imovel (
            busca_id          INTEGER NOT NULL REFERENCES buscas(id) ON DELETE CASCADE,
            dia               TEXT NOT NULL,
            ativos            INTEGER, novos INTEGER, sumidos INTEGER,
            alertas           INTEGER, boas INTEGER,
            custo_mediano     REAL, custo_q1 REAL, custo_q3 REAL,
            m2_mediano        REAL,     -- R$/m² do custo total
            area_mediana      REAL,
            distancia_mediana REAL,
            dentro_do_teto    INTEGER,
            sem_distancia     INTEGER,
            dias_no_ar        REAL,
            bairros           TEXT,     -- JSON {bairro: {"n": .., "custo": mediana}}, os 10 com mais anúncios
            PRIMARY KEY (busca_id, dia)
        );
        -- o que aconteceu com cada anúncio aprovado que saiu do ar (o anúncio em si
        -- é apagado depois; isto fica 400 dias): quanto durou, quanto baixou
        CREATE TABLE IF NOT EXISTS encerrados (
            anuncio_id     INTEGER PRIMARY KEY,
            busca_id       INTEGER NOT NULL REFERENCES buscas(id) ON DELETE CASCADE,
            tipo           TEXT, titulo TEXT, local TEXT,
            preco_inicial  REAL, preco_final REAL, mudancas_preco INTEGER,
            publicado_em   TEXT, visto_ate TEXT, dias_no_ar REAL,
            score          INTEGER, recomendacao TEXT, alertado INTEGER,
            variante       TEXT, pct_mercado INTEGER,                    -- produto
            custo_total    REAL, area REAL, quartos INTEGER,             -- imóvel
            bairro         TEXT, distancia_km REAL
        );
        CREATE INDEX IF NOT EXISTS idx_encerrados_busca ON encerrados(busca_id, visto_ate);
        -- anúncios que a OLX confirmou removidos (410) e o bot apagou: se a listagem
        -- da OLX (que demora a se atualizar) ainda os trouxer, não voltam como novos
        -- nem geram alerta de novo
        CREATE TABLE IF NOT EXISTS removidos (
            busca_id  INTEGER NOT NULL REFERENCES buscas(id) ON DELETE CASCADE,
            hash      TEXT NOT NULL,
            em        TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (busca_id, hash)
        );
        -- centro de cada bairro (geocodificado 1x); lat NULL = não encontrado
        CREATE TABLE IF NOT EXISTS locais (
            chave TEXT PRIMARY KEY, lat REAL, lon REAL
        );
        CREATE TABLE IF NOT EXISTS feedback (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            anuncio_id      INTEGER UNIQUE REFERENCES anuncios(id) ON DELETE SET NULL,
            termo           TEXT, titulo TEXT, descricao TEXT, atributos TEXT,
            vendedor        TEXT, categoria TEXT, preco REAL, avaliacao_preco TEXT,
            gostou          INTEGER NOT NULL,
            criado_em       TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_anuncios_busca ON anuncios(busca_id);
        CREATE INDEX IF NOT EXISTS idx_fila_prioridade ON fila(prioridade DESC, criado_em);
        """)
        conn.execute(f"PRAGMA user_version={VERSAO_SCHEMA}")
        # regra nova vale p/ o que já está no banco: todo início (= todo deploy)
        # reavalia tudo em silêncio (~1 ms cada; a faxina diária mantém o banco
        # pequeno). Antes ficava o veredito velho, inclusive no histórico do painel
        conn.execute("""INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade)
                        SELECT id, busca_id, -1 FROM anuncios""")
        # quem desistiu após 3 falhas ganha nova chance com o código novo (antes
        # ficava fora da avaliação para sempre)
        conn.execute("UPDATE fila SET tentativas=0 WHERE tentativas > 0")


def _migrar_v1(conn):
    """Banco da era LLM/Xianyu -> avaliador por regras."""
    tabelas = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(buscas)")}
    if "llm_fila" in tabelas:
        conn.execute("ALTER TABLE llm_fila RENAME TO fila")
    conn.execute("DROP TABLE IF EXISTS llm_cache")
    conn.execute("DROP INDEX IF EXISTS idx_anuncios_hash")       # redundante c/ o UNIQUE
    conn.execute("DROP INDEX IF EXISTS idx_analises_anuncio")    # idem
    if "plataforma" in cols:                                      # Xianyu removido
        conn.execute("DELETE FROM buscas WHERE plataforma='xianyu'")
        conn.execute("ALTER TABLE buscas DROP COLUMN plataforma")
    if "ordenacao" in cols:                                       # sf= nunca funcionou
        conn.execute("ALTER TABLE buscas DROP COLUMN ordenacao")
    if "condicao" not in cols:
        conn.execute("ALTER TABLE buscas ADD COLUMN condicao TEXT DEFAULT 'funcionando'")
    if "categorias" not in cols:
        conn.execute("ALTER TABLE buscas ADD COLUMN categorias TEXT DEFAULT '[]'")
    if "categoria" not in {r[1] for r in conn.execute("PRAGMA table_info(anuncios)")}:
        conn.execute("ALTER TABLE anuncios ADD COLUMN categoria TEXT DEFAULT ''")
    conn.execute("UPDATE buscas SET status='ativa' "
                 "WHERE status IS NULL OR status NOT IN ('pausada', 'erro')")
    # buscas criadas pela web tinham critérios com JSON duplo ('"[]"')
    for r in conn.execute("SELECT id, criterios_inclusao, criterios_exclusao FROM buscas").fetchall():
        for col in ("criterios_inclusao", "criterios_exclusao"):
            v = r[col]
            while isinstance(v, str) and v.startswith('"'):
                v = json.loads(v)
            if v != r[col]:
                conn.execute(f"UPDATE buscas SET {col}=? WHERE id=?", (v, r["id"]))
    # visitas da era do seletor CSS que não acharam descrição: tenta de novo
    conn.execute("""UPDATE anuncios SET descricao='' WHERE descricao='(sem descrição)'
                    AND id NOT IN (SELECT anuncio_id FROM analises WHERE recomendacao='IGNORAR')""")
    if "fila" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
        # avaliador novo: reavalia tudo SEM notificar (o que já estava na fila notifica)
        conn.execute("""INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade)
                        SELECT id, busca_id, -1 FROM anuncios""")


def manutencao_diaria() -> bool:
    """1x/dia (True quando rodou): apaga o que não serve mais e faz backup
    consistente (VACUUM INTO em data/bot.db.bak). Descartado não visto há 30 dias
    e qualquer anúncio não visto há 180 saem — antes o banco só crescia (8,8 mil
    anúncios, 97% lixo). Anúncio com 👍/👎 fica: o classificador guarda cópia, mas
    o painel mostra. Métricas ficam 2 anos; anúncios encerrados, 400 dias."""
    bak = DB_PATH.with_suffix(".db.bak")
    anterior = bak.stat().st_mtime if bak.exists() else 0
    if 0 <= time.time() - anterior < 86400:                               # futuro = relógio voltou
        return False
    with get_conn() as conn:
        conn.execute("DELETE FROM encerrados WHERE visto_ate < datetime('now','-400 days')")
        conn.execute("DELETE FROM removidos WHERE em < datetime('now','-30 days')")
        for tabela in ("metricas_produto", "metricas_imovel"):
            conn.execute(f"DELETE FROM {tabela} WHERE dia < date('now','-730 days')")
    with get_conn() as conn:
        apagados = conn.execute("""
            DELETE FROM anuncios WHERE id NOT IN (SELECT anuncio_id FROM feedback
                                                  WHERE anuncio_id IS NOT NULL)
              AND (ultima_vez < datetime('now','-180 days')
                   OR (ultima_vez < datetime('now','-30 days')
                       AND id IN (SELECT anuncio_id FROM analises WHERE recomendacao='IGNORAR')))
        """).rowcount
    tmp = DB_PATH.with_suffix(".db.tmp")
    tmp.unlink(missing_ok=True)
    with get_conn() as conn:
        conn.execute("VACUUM INTO ?", (str(tmp),))
    tmp.replace(bak)
    # âncora no horário: contando 24 h a partir do FIM de cada faxina, ela saía ~20 s
    # mais tarde por dia (e 40 min a cada reinício na hora), até cruzar a meia-noite e
    # deixar um dia sem foto. Atraso de até 6 h mantém a hora; mais que isso recomeça
    if 0 <= time.time() - anterior - 86400 < 6 * 3600:
        os.utime(bak, (anterior + 86400, anterior + 86400))
    ram = f"; RAM {r} MB" if (r := ram_mb()) else ""     # tendência visível sem ferramenta
    logger.info(f"faxina diária: {apagados} anúncios velhos apagados; backup {bak.name} "
                f"({bak.stat().st_size // 1024} KB){ram}")
    return True


# ── MÉTRICAS, FICHAS E ENCERRADOS ─────────────────────────

_CAMPOS_FICHA = ("custo_total", "condominio", "iptu", "area", "quartos", "vagas", "custo_m2",
                 "distancia_km", "cidade", "bairro", "subtipo")


def salvar_fichas(fichas: list[tuple[int, dict]], sem_ficha: list[int] = ()):
    """Fichas de imóvel da leva avaliada; `sem_ficha` = anúncios que deixaram de
    ser aprovados (a ficha velha sairia nas métricas)."""
    with get_conn() as conn:
        conn.executemany(
            f"INSERT OR REPLACE INTO imoveis (anuncio_id, {', '.join(_CAMPOS_FICHA)}) "
            f"VALUES (?, {', '.join('?' * len(_CAMPOS_FICHA))})",
            [(aid, *(f.get(k) for k in _CAMPOS_FICHA)) for aid, f in fichas])
        conn.executemany("DELETE FROM imoveis WHERE anuncio_id=?", [(a,) for a in sem_ficha])


def hoje() -> str:
    """Data de Brasília (o dia das métricas)."""
    with get_conn() as conn:
        return conn.execute("SELECT date('now','-3 hours')").fetchone()[0]


_IDADE = "julianday('now') - julianday(COALESCE(datetime(NULLIF(a.data_postagem,'')), a.primeira_vez))"


def ativos_para_metricas(busca_id: int) -> list[dict]:
    """Anúncios ativos da busca que valem a pena (aprovados e não ignorados: fora
    o que passou do teto, o golpe e o produto com defeito grave), com o que as
    métricas do dia usam."""
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(f"""
            SELECT a.preco, a.envio, a.vendedor, a.notificado,
                   (a.primeira_vez >= datetime('now','-1 day')) AS novo, {_IDADE} AS idade,
                   an.recomendacao, an.preco_vs_mercado_pct AS pct,
                   im.custo_total, im.area, im.custo_m2, im.distancia_km, im.bairro
            FROM anuncios a JOIN analises an ON an.anuncio_id = a.id AND an.decisao = 'APROVADO'
                 AND an.recomendacao != 'IGNORAR'
            LEFT JOIN imoveis im ON im.anuncio_id = a.id
            WHERE a.busca_id=? AND a.ultima_vez >= datetime('now','-2 days')""", (busca_id,))]


def salvar_metricas(tabela: str, busca_id: int, m: dict):
    assert tabela in ("metricas_produto", "metricas_imovel")
    campos = ["busca_id", "dia", *m]
    with get_conn() as conn:
        conn.execute(f"INSERT OR REPLACE INTO {tabela} ({', '.join(campos)}) "
                     f"VALUES ({', '.join('?' * len(campos))})", (busca_id, hoje(), *m.values()))


def metricas_da_busca(busca_id: int, dias: int = 60) -> list[dict]:
    """A série diária da busca (a mais antiga primeiro), da tabela da modalidade dela."""
    with get_conn() as conn:
        b = conn.execute("SELECT tipo FROM buscas WHERE id=?", (busca_id,)).fetchone()
        if not b:
            return []
        tabela = "metricas_imovel" if b["tipo"] == "imovel" else "metricas_produto"
        rows = conn.execute(f"SELECT * FROM {tabela} WHERE busca_id=? ORDER BY dia DESC LIMIT ?",
                            (busca_id, dias)).fetchall()
        return [_row_to_dict(r) for r in reversed(rows)]


_ATIVO_BOM = """a.ultima_vez >= datetime('now','-2 days') AND an.decisao = 'APROVADO'
                AND an.recomendacao != 'IGNORAR'"""


def anuncios_ativos(tipo: str, categoria: str = None, ordem: str = "nota", limite: int = 300) -> list[dict]:
    """Anúncios ativos que valem a pena, de TODAS as buscas de uma modalidade,
    com a avaliação (e a ficha, em imóvel) — a tela "Anúncios" do painel."""
    filtro = "AND a.categoria=?" if categoria else ""
    with get_conn() as conn:
        rows = conn.execute(f"""
            SELECT a.*, an.decisao, an.resumo, an.pros, an.contras, an.observacoes, an.score,
                   an.preco_vs_mercado_pct, an.avaliacao_preco, an.recomendacao, an.motivo,
                   an.gerado_em, an.alerta, 1 AS ativo, b.nome AS busca_nome,
                   (SELECT gostou FROM feedback fb WHERE fb.anuncio_id = a.id) AS feedback,
                   im.custo_total, im.condominio, im.iptu, im.area, im.quartos, im.vagas,
                   im.custo_m2, im.distancia_km, im.bairro, im.subtipo
            FROM anuncios a
            JOIN buscas b ON b.id = a.busca_id AND b.tipo = ?
            JOIN analises an ON an.anuncio_id = a.id
            LEFT JOIN imoveis im ON im.anuncio_id = a.id
            WHERE {_ATIVO_BOM} {filtro}
            ORDER BY {_ORDENS.get(ordem, _ORDENS["nota"])} LIMIT ?
        """, [tipo] + ([categoria] if categoria else []) + [limite]).fetchall()
        # o mesmo anúncio pode cair em duas buscas da modalidade: aparece uma vez (a melhor posição)
        vistos = set()
        return [_row_to_dict(r) for r in rows if not (r["hash"] in vistos or vistos.add(r["hash"]))]


def categorias_ativas(tipo: str) -> list[dict]:
    """Categorias da OLX entre os anúncios ativos da modalidade, com contagem e boas opções."""
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(f"""
            SELECT a.categoria AS nome, COUNT(DISTINCT a.hash) AS n,
                   COUNT(DISTINCT CASE WHEN an.recomendacao = 'COMPRAR' THEN a.hash END) AS boas
            FROM anuncios a
            JOIN buscas b ON b.id = a.busca_id AND b.tipo = ?
            JOIN analises an ON an.anuncio_id = a.id
            WHERE {_ATIVO_BOM} AND a.categoria != ''
            GROUP BY a.categoria ORDER BY n DESC, a.categoria""", (tipo,))]


def painel_metricas(tipo: str) -> list[dict]:
    """Por busca da modalidade: a última foto diária (`atual`), a de 7+ dias antes
    (`antes`, p/ a variação) e o resumo dos encerrados — a tela "Métricas"."""
    tabela = "metricas_imovel" if tipo == "imovel" else "metricas_produto"
    out = []
    with get_conn() as conn:
        buscas = conn.execute("SELECT id, nome, preco_max, status FROM buscas WHERE tipo=? ORDER BY nome",
                              (tipo,)).fetchall()
        for b in buscas:
            atual = conn.execute(f"SELECT * FROM {tabela} WHERE busca_id=? ORDER BY dia DESC LIMIT 1",
                                 (b["id"],)).fetchone()
            antes = atual and conn.execute(
                f"SELECT * FROM {tabela} WHERE busca_id=? AND dia <= date(?, '-7 days') ORDER BY dia DESC LIMIT 1",
                (b["id"], atual["dia"])).fetchone()
            out.append({**dict(b), "atual": _row_to_dict(atual) if atual else None,
                        "antes": _row_to_dict(antes) if antes else None})
    for b in out:
        b["encerrados"] = resumo_encerrados(b["id"])
    return out


# Saiu do ar = 2 dias sem aparecer E a busca fez um scan completo pelo menos 1 dia
# depois da última vez em que o anúncio foi visto. Só o tempo não basta: busca
# pausada, com erro ou com a OLX bloqueada por 2 dias "encerrava" todos os anúncios
# (e ao voltar o histórico era apagado)
_SAIU_DO_AR = """a.ultima_vez < datetime('now','-2 days')
                 AND a.ultima_vez < datetime(b.ultimo_scan_full, '-1 day')"""


def buscas_varridas() -> set[int]:
    """Buscas com scan bem-sucedido nos últimos 2 dias: só delas dá p/ dizer o que
    está no ar (a foto diária das outras seria "0 ativos")."""
    with get_conn() as conn:
        return {r[0] for r in conn.execute(
            "SELECT id FROM buscas WHERE ultimo_scan >= datetime('now','-2 days')")}


def registrar_encerrados() -> list[dict]:
    """Aprovados que saíram do ar (2 dias sem aparecer) entram em `encerrados`; quem
    voltou a aparecer sai de lá. Devolve os recém-encerrados (id, título, atributos)
    p/ o chamador completar o que só o avaliador sabe (variante do produto)."""
    with get_conn() as conn:
        conn.execute("DELETE FROM encerrados WHERE anuncio_id IN "
                     "(SELECT id FROM anuncios WHERE ultima_vez >= datetime('now','-2 days'))")
        # só conta o que o usuário viu como opção: o que virou descartado depois
        # (👎, regra nova, passou do teto) sai, e nunca entra
        conn.execute("""DELETE FROM encerrados WHERE recomendacao = 'IGNORAR' OR anuncio_id IN
                        (SELECT anuncio_id FROM analises
                          WHERE decisao != 'APROVADO' OR recomendacao = 'IGNORAR')""")
        return _encerrar(conn, _SAIU_DO_AR)


def _encerrar(conn, onde: str, params=()) -> list[dict]:
    """Grava em `encerrados` os aprovados (não descartados) que casam com `onde` e
    devolve os que entraram agora (id, título, atributos, tipo)."""
    novos = [dict(r) for r in conn.execute(f"""
            SELECT a.id, a.titulo, a.atributos, b.tipo FROM anuncios a
            JOIN buscas b ON b.id = a.busca_id
            JOIN analises an ON an.anuncio_id = a.id AND an.decisao = 'APROVADO'
                 AND an.recomendacao != 'IGNORAR'
            WHERE {onde}
              AND a.id NOT IN (SELECT anuncio_id FROM encerrados)""", params)]
    conn.execute(f"""
            INSERT OR IGNORE INTO encerrados
              (anuncio_id, busca_id, tipo, titulo, local, preco_inicial, preco_final, mudancas_preco,
               publicado_em, visto_ate, dias_no_ar, score, recomendacao, alertado, pct_mercado,
               custo_total, area, quartos, bairro, distancia_km)
            SELECT a.id, a.busca_id, b.tipo, a.titulo, a.local,
                   COALESCE((SELECT preco FROM historico_precos WHERE anuncio_id=a.id AND preco > 0
                             ORDER BY id LIMIT 1), a.preco),
                   a.preco,
                   MAX(0, (SELECT COUNT(*) FROM historico_precos WHERE anuncio_id=a.id) - 1),
                   COALESCE(datetime(NULLIF(a.data_postagem,'')), a.primeira_vez), a.ultima_vez,
                   MAX(0, julianday(a.ultima_vez)
                          - julianday(COALESCE(datetime(NULLIF(a.data_postagem,'')), a.primeira_vez))),
                   an.score, an.recomendacao, a.notificado = 1,
                   -- sem mediana medida o percentual é contra o TETO, não contra o mercado
                   CASE WHEN b.tipo != 'imovel' AND json_valid(b.mercado)
                        THEN CASE WHEN json_extract(b.mercado, '$.mediana') IS NOT NULL
                                  THEN an.preco_vs_mercado_pct END END,
                   im.custo_total, im.area, im.quartos, im.bairro, im.distancia_km
            FROM anuncios a
            JOIN buscas b ON b.id = a.busca_id
            JOIN analises an ON an.anuncio_id = a.id AND an.decisao = 'APROVADO'
                 AND an.recomendacao != 'IGNORAR'
            LEFT JOIN imoveis im ON im.anuncio_id = a.id
            WHERE {onde}""", params)
    return novos


# ── ANÚNCIO REMOVIDO DA OLX ───────────────────────────────
# A listagem só diz "não apareceu"; a página do anúncio diz "removido" (HTTP 410).
# Removido de verdade: fica só o resumo em `encerrados` (as métricas) e o anúncio
# sai do banco, levando avaliação, ficha, histórico e fila (ON DELETE CASCADE).

_EVIDENCIA = "MAX(a.ultima_vez, COALESCE(a.verificado_em, ''))"     # última prova de que estava no ar


def para_conferir(limite: int = 30) -> list[dict]:
    """Anúncios que o painel mostra (ou mostrou) como opção e precisam da conferência:
    1. não apareceram na última varredura completa da busca (a maioria já saiu do ar).
       A margem de 15 min é o teto de duração de uma varredura (timeout por busca):
       quem foi visto nela tem `ultima_vez` depois disso. Os que já sumiram da
       listagem há 2 dias são conferidos uma vez só;
    2. boas opções sem nenhuma prova de vida há 12 h (o monitor só relê as
       primeiras páginas; as do fundo só a varredura completa diária renova)."""
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(f"""
            SELECT a.id, a.url FROM anuncios a
            JOIN buscas b ON b.id = a.busca_id
            JOIN analises an ON an.anuncio_id = a.id AND an.decisao = 'APROVADO'
                 AND an.recomendacao != 'IGNORAR'
            WHERE a.url LIKE 'https://%'
              AND (({_EVIDENCIA} < datetime(b.ultimo_scan_full, '-15 minutes')
                    AND (a.ultima_vez >= datetime('now','-2 days') OR a.verificado_em IS NULL))
                OR (an.recomendacao = 'COMPRAR' AND a.ultima_vez >= datetime('now','-2 days')
                    AND {_EVIDENCIA} < datetime('now','-12 hours')))
            -- primeiro o que o painel mostra como disponível (o que engana), depois o resto
            ORDER BY a.ultima_vez >= datetime('now','-2 days') DESC,
                     {_EVIDENCIA} < datetime(b.ultimo_scan_full, '-15 minutes') DESC, {_EVIDENCIA}
            LIMIT ?""", (limite,))]


def controle_no_ar(exceto: list[int]) -> str | None:
    """URL do anúncio visto por último numa listagem: se ELE também der "removido",
    a OLX está respondendo errado e nada é apagado."""
    with get_conn() as conn:
        r = conn.execute(f"""SELECT url FROM anuncios WHERE url LIKE 'https://%'
                             AND id NOT IN ({','.join('?' * len(exceto))})
                             ORDER BY ultima_vez DESC LIMIT 1""", exceto).fetchone()
        return r[0] if r else None


def marcar_conferidos(ids: list[int]):
    with get_conn() as conn:
        conn.executemany("UPDATE anuncios SET verificado_em=datetime('now') WHERE id=?", [(i,) for i in ids])


def remover_anuncios(ids: list[int]) -> list[dict]:
    """Removidos da OLX: resumo em `encerrados` (se valiam a pena), marca p/ a
    listagem atrasada não os trazer de volta e apaga. Devolve os encerrados agora."""
    if not ids:
        return []
    marcas = ",".join("?" * len(ids))
    with get_conn() as conn:
        novos = _encerrar(conn, f"a.id IN ({marcas})", ids)
        conn.execute(f"INSERT OR IGNORE INTO removidos (busca_id, hash) "
                     f"SELECT busca_id, hash FROM anuncios WHERE id IN ({marcas})", ids)
        conn.execute(f"DELETE FROM anuncios WHERE id IN ({marcas})", ids)
    return novos


def sem_removidos(busca_id: int, produtos: list[dict]) -> list[dict]:
    """Tira da listagem o que a OLX já confirmou removido (o índice de busca dela atrasa)."""
    if not produtos:
        return produtos
    with get_conn() as conn:
        fora = {r[0] for r in conn.execute("SELECT hash FROM removidos WHERE busca_id=?", (busca_id,))}
    return [p for p in produtos if hash_anuncio(p.get("url", ""), p.get("list_id")) not in fora] if fora else produtos


def salvar_variantes(pares: list[tuple[str, int]]):
    with get_conn() as conn:
        conn.executemany("UPDATE encerrados SET variante=? WHERE anuncio_id=?", pares)


def sumidos_no_dia(busca_id: int) -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM encerrados WHERE busca_id=? "
                            "AND visto_ate >= datetime('now','-3 days')", (busca_id,)).fetchone()[0]


def resumo_encerrados(busca_id: int, dias: int = 30) -> dict:
    """Quanto duram e quanto baixam os anúncios da busca que saíram do ar."""
    with get_conn() as conn:
        r = conn.execute("""
            SELECT COUNT(*) AS n, AVG(dias_no_ar) AS dias_medio,
                   AVG(CASE WHEN recomendacao='COMPRAR' THEN dias_no_ar END) AS dias_medio_boas,
                   SUM(preco_final < preco_inicial) AS baixaram,
                   AVG(CASE WHEN preco_final < preco_inicial AND preco_inicial > 0
                            THEN 100.0 * (preco_inicial - preco_final) / preco_inicial END) AS queda_media_pct
            FROM encerrados WHERE busca_id=? AND visto_ate >= datetime('now', ?)""",
                         (busca_id, f"-{int(dias)} days")).fetchone()
        return dict(r)


def ram_mb() -> int | None:
    """RAM (RSS) do processo em MB; None fora do Linux."""
    try:
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") >> 20
    except (OSError, ValueError, AttributeError):
        return None


def _proximo(intervalo_min: int) -> str:
    """'+N seconds' com ±5% de variação: as buscas não disparam sempre juntas
    no mesmo segundo (padrão fixo é assinatura de robô)."""
    seg = int(intervalo_min) * 60
    return f"+{seg + random.randint(-seg // 20, seg // 20)} seconds"


# ── BUSCAS ────────────────────────────────────────────────

_CAMPOS_BUSCA = ("nome", "tipo", "termo", "criterios_inclusao", "criterios_exclusao",
                 "estado", "preco_min", "preco_max", "filtro_envio", "filtro_vendedor",
                 "garantia", "instrucoes", "filtros_extra", "condicao", "categorias",
                 "intervalo_min")
# mudou o QUE se raspa -> volta p/ fase scan; mudou COMO se julga -> reavalia
_MUDA_SCAN = {"tipo", "termo", "estado", "preco_min", "preco_max", "filtro_envio",
              "filtro_vendedor", "garantia", "filtros_extra"}
_MUDA_AVALIACAO = {"tipo", "termo", "criterios_inclusao", "criterios_exclusao",
                   "instrucoes", "filtros_extra", "condicao", "categorias", "preco_max"}
# mudou o produto/onde se procura -> a mediana de mercado medida não vale mais
_MUDA_MERCADO = {"tipo", "termo", "estado", "filtro_vendedor", "filtros_extra", "categorias", "condicao"}


def _serializar(campos: dict) -> dict:
    return {k: (json.dumps(v, ensure_ascii=False, sort_keys=True) if isinstance(v, (list, dict)) else v)
            for k, v in campos.items() if k in _CAMPOS_BUSCA}


def criar_busca(dados: dict) -> int:
    """`dados` já validado por models.BuscaCreate (listas/dicts ainda nativos)."""
    # status/fase EXPLÍCITOS: o banco de produção nasceu com DEFAULT 'pendente'
    # (schema antigo) e busca nova ficava fora de buscas_para_processar
    campos = {**_serializar(dados), "status": "ativa", "fase": "scan"}
    with get_conn() as conn:
        cur = conn.execute(
            f"INSERT INTO buscas ({', '.join(campos)}) VALUES ({', '.join(':' + k for k in campos)})",
            campos)
        return cur.lastrowid


def atualizar_busca(busca_id: int, dados: dict) -> set:
    """Aplica só os campos que MUDARAM; retorna o conjunto deles."""
    atual = obter_busca(busca_id)
    if not atual:
        return set()
    novos = _serializar(dados)
    mudou = {k for k, v in novos.items() if _serializar({k: atual.get(k)}).get(k) != v}
    if not mudou:
        return mudou
    with get_conn() as conn:
        sets = ", ".join(f"{k}=:{k}" for k in mudou)
        conn.execute(f"UPDATE buscas SET {sets} WHERE id=:id",
                     {**{k: novos[k] for k in mudou}, "id": busca_id})
        if mudou & _MUDA_SCAN:
            conn.execute("UPDATE buscas SET fase='scan', proximo_scan=datetime('now') "
                         "WHERE id=?", (busca_id,))
        # em imóvel a referência de preço são os anúncios DENTRO do teto: mudou o teto, mudou ela
        if mudou & _MUDA_MERCADO or ("preco_max" in mudou and atual["tipo"] == "imovel"):
            conn.execute("UPDATE buscas SET mercado='' WHERE id=?", (busca_id,))
    if mudou & _MUDA_AVALIACAO:
        reenfileirar_busca(busca_id)
    return mudou


def reenfileirar_busca(busca_id: int):
    """Reavalia todos os anúncios da busca (podendo alertar): as regras dela mudaram."""
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade) "
                     "SELECT id, busca_id, 0 FROM anuncios WHERE busca_id=?", (busca_id,))


def listar_buscas() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT b.*,
                   (SELECT COUNT(*) FROM anuncios a WHERE a.busca_id=b.id) AS total_anuncios,
                   (SELECT COUNT(*) FROM anuncios a JOIN analises an ON an.anuncio_id=a.id
                     WHERE a.busca_id=b.id AND an.recomendacao='COMPRAR'
                       AND a.ultima_vez >= datetime('now','-2 days')) AS total_comprar,
                   (SELECT COUNT(*) FROM anuncios a JOIN analises an ON an.anuncio_id=a.id
                     WHERE a.busca_id=b.id AND an.recomendacao='VER'
                       AND a.ultima_vez >= datetime('now','-2 days')) AS total_ver,
                   (SELECT COUNT(*) FROM fila f WHERE f.busca_id=b.id AND f.tentativas < 3) AS fila_pendente
            FROM buscas b
            ORDER BY b.id DESC
        """).fetchall()
        return [_row_to_dict(r) for r in rows]


def obter_busca(busca_id: int) -> Optional[dict]:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM buscas WHERE id=?", (busca_id,)).fetchone()
        return _row_to_dict(r) if r else None


def deletar_busca(busca_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM buscas WHERE id=?", (busca_id,))


def pausar_busca(busca_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE buscas SET status='pausada' WHERE id=?", (busca_id,))


def retomar_busca(busca_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE buscas SET status='ativa', proximo_scan=datetime('now') "
                     "WHERE id=?", (busca_id,))


def forcar_scan(busca_id: int):
    """Agenda scan imediato. NÃO mexe no status: /scan numa busca pausada
    antes a despausava para sempre."""
    with get_conn() as conn:
        conn.execute("UPDATE buscas SET proximo_scan=datetime('now') WHERE id=?", (busca_id,))


def buscas_para_processar() -> list[dict]:
    """Buscas não pausadas cujo proximo_scan já passou ('erro' também: uma
    falha de rede não pode matar a busca). Agendada para além de 1 intervalo
    (+10%) é impossível: o relógio do PC voltou no tempo (boot com hora
    adiantada, corrigida depois pelo NTP) -> roda já; senão o bot ficaria
    parado até o relógio alcançar a hora agendada."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM buscas
            WHERE status IN ('ativa', 'erro')
              AND (proximo_scan IS NULL OR proximo_scan <= datetime('now')
                   OR proximo_scan > datetime('now', '+' || (intervalo_min * 66) || ' seconds'))
            ORDER BY proximo_scan ASC
        """).fetchall()
        return [_row_to_dict(r) for r in rows]


def sem_sucesso_ha(busca_id: int, horas: int = 6) -> bool:
    """Busca com mais de `horas` sem nenhum scan bem-sucedido (falha persistente)."""
    with get_conn() as conn:
        r = conn.execute(f"""SELECT COALESCE(ultimo_scan, criado_em) < datetime('now', '-{int(horas)} hours')
                             FROM buscas WHERE id=?""", (busca_id,)).fetchone()
        return bool(r and r[0])


def full_scan_vencido(busca_id: int) -> bool:
    """True se a busca não faz um scan COMPLETO há 24h. O monitor só lê as
    novidades; sem o full diário, ultima_vez dos anúncios profundos apodrece e
    não dá pra saber o que expirou. Data no futuro = relógio voltou: vencido."""
    with get_conn() as conn:
        r = conn.execute(
            "SELECT ultimo_scan_full IS NULL OR ultimo_scan_full <= datetime('now','-1 day') "
            "OR ultimo_scan_full > datetime('now','+10 minutes') "
            "FROM buscas WHERE id=?", (busca_id,)).fetchone()
        return bool(r and r[0])


def mercado_vencido(busca_id: int) -> bool:
    """Busca com teto sem medição de mercado nas últimas 24 h (ou do futuro:
    relógio voltou)."""
    with get_conn() as conn:
        # CASE: json_extract em '' dá erro de JSON e o SQL não garante curto-circuito
        r = conn.execute("""SELECT CASE WHEN (preco_max > 0 OR tipo = 'imovel') AND json_valid(mercado)
                            THEN COALESCE(
                                json_extract(mercado, '$.em') <= datetime('now', '-1 day')
                                OR json_extract(mercado, '$.em') > datetime('now', '+10 minutes'), 1)
                            ELSE preco_max > 0 OR tipo = 'imovel' END
                            FROM buscas WHERE id=?""", (busca_id,)).fetchone()
        return bool(r and r[0])


def salvar_mercado(busca_id: int, resumo: dict):
    """Guarda a medição (hora em SQL, como todo timestamp comparado) e reavalia
    em silêncio os anúncios da busca: a nota depende da mediana."""
    with get_conn() as conn:
        conn.execute("UPDATE buscas SET mercado=json_set(?, '$.em', datetime('now')) WHERE id=?",
                     (json.dumps(resumo, ensure_ascii=False), busca_id))
        conn.execute("INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade) "
                     "SELECT id, busca_id, -1 FROM anuncios WHERE busca_id=?", (busca_id,))


def concluir_scan(busca_id: int, intervalo_min: int, scan_completo: bool):
    """Fim de scan com sucesso. Pausa feita DURANTE o scan é preservada."""
    with get_conn() as conn:
        conn.execute("""
            UPDATE buscas SET
              status = CASE WHEN status='pausada' THEN status ELSE 'ativa' END,
              fase = CASE WHEN :completo THEN 'monitor' ELSE fase END,
              ultimo_scan_full = CASE WHEN :completo THEN datetime('now') ELSE ultimo_scan_full END,
              ultimo_scan = datetime('now'),
              proximo_scan = datetime('now', :intervalo)
            WHERE id = :id
        """, {"completo": scan_completo, "intervalo": _proximo(intervalo_min), "id": busca_id})


def registrar_erro(busca_id: int, intervalo_min: int):
    """Falha: marca erro e agenda a próxima tentativa (senão retry a cada 30 s)."""
    with get_conn() as conn:
        conn.execute("""
            UPDATE buscas SET
              status = CASE WHEN status='pausada' THEN status ELSE 'erro' END,
              proximo_scan = datetime('now', ?)
            WHERE id = ?
        """, (_proximo(intervalo_min), busca_id))


# ── ANÚNCIOS ──────────────────────────────────────────────

_RE_ID_URL = re.compile(r"-(\d{6,})/?$")


def hash_anuncio(url: str, list_id=None) -> str:
    """Chave: listId da OLX (estável mesmo se o slug da URL mudar) com
    fallback p/ o id embutido no fim da URL, senão a URL inteira."""
    if not list_id:
        m = _RE_ID_URL.search(url or "")
        list_id = m.group(1) if m else None
    chave = str(list_id) if list_id else (url or "")
    return hashlib.md5(chave.encode()).hexdigest()


def upsert_anuncio(busca_id: int, dados: dict) -> tuple[int, bool, float | None]:
    """Insere ou atualiza anúncio. Retorna (id, novo, preco_antigo).
    preco_antigo != None quando o preço MUDOU (p/ alerta de queda); a mudança
    registra histórico e re-enfileira p/ reavaliação. Anúncio já visto tem os
    metadados atualizados (os da era do fallback CSS não tinham imagem,
    vendedor nem atributos, e a data era relativa: 'Hoje, 18:35')."""
    h = hash_anuncio(dados.get("url", ""), dados.get("list_id"))
    preco = dados.get("preco") or 0
    with get_conn() as conn:
        existente = conn.execute(
            "SELECT id, preco, titulo FROM anuncios WHERE busca_id=? AND hash=?", (busca_id, h)
        ).fetchone()

        if existente:
            aid = existente["id"]
            conn.execute("""
                UPDATE anuncios SET ultima_vez=datetime('now'),
                  url=COALESCE(NULLIF(:url,''), url),
                  titulo=COALESCE(NULLIF(:titulo,''), titulo),
                  local=COALESCE(NULLIF(:local,''), local),
                  data_postagem=COALESCE(NULLIF(:data_postagem,''), data_postagem),
                  envio=COALESCE(NULLIF(:envio,''), envio),
                  imagem=COALESCE(NULLIF(:imagem,''), imagem),
                  vendedor=COALESCE(NULLIF(:vendedor,''), vendedor),
                  atributos=COALESCE(NULLIF(:atributos,''), atributos),
                  categoria=COALESCE(NULLIF(:categoria,''), categoria)
                WHERE id=:id
            """, {k: dados.get(k, "") for k in ("url", "titulo", "local", "data_postagem", "envio",
                                                 "imagem", "vendedor", "atributos", "categoria")}
               | {"id": aid})
            if dados.get("titulo") and dados["titulo"] != existente["titulo"]:
                # vendedor editou o título (ex.: corrigiu o modelo): reavalia
                conn.execute(_ENFILEIRA, (aid, busca_id, 2))
            if preco > 0 and existente["preco"] != preco:
                conn.execute("INSERT INTO historico_precos (anuncio_id, preco) VALUES (?, ?)",
                             (aid, preco))
                conn.execute("UPDATE anuncios SET preco=? WHERE id=?", (preco, aid))
                conn.execute(_ENFILEIRA, (aid, busca_id, 2))
                return aid, False, existente["preco"]
            return aid, False, None

        cur = conn.execute("""
            INSERT INTO anuncios
              (busca_id, url, hash, titulo, preco, local, data_postagem, envio,
               descricao, imagem, vendedor, atributos, categoria)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (busca_id, dados.get("url", ""), h, dados.get("titulo", ""), preco,
              dados.get("local", ""), dados.get("data_postagem", ""), dados.get("envio", ""),
              dados.get("descricao", ""), dados.get("imagem", ""), dados.get("vendedor", ""),
              dados.get("atributos", ""), dados.get("categoria", "")))
        conn.execute("INSERT INTO historico_precos (anuncio_id, preco) VALUES (?, ?)",
                     (cur.lastrowid, preco))
        return cur.lastrowid, True, None


def conhecidos(busca_id: int, anuncios: list[dict]) -> set[str]:
    """Hashes dos `anuncios` que a busca já tem no banco."""
    hashes = [hash_anuncio(a.get("url", ""), a.get("list_id")) for a in anuncios]
    if not hashes:
        return set()
    with get_conn() as conn:
        return {r[0] for r in conn.execute(
            f"SELECT hash FROM anuncios WHERE busca_id=? AND hash IN ({','.join('?' * len(hashes))}) "
            f"UNION SELECT hash FROM removidos WHERE busca_id=? AND hash IN ({','.join('?' * len(hashes))})",
            [busca_id, *hashes, busca_id, *hashes])}


def anuncios_sem_descricao(busca_id: int, limite: int = 30) -> list[dict]:
    """Anúncios ATIVOS da busca ainda sem descrição. IGNORADO fica de fora:
    buscar descrição de produto errado era 1 visita desperdiçada por anúncio."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT a.id, a.url, a.local FROM anuncios a
            LEFT JOIN analises an ON an.anuncio_id = a.id
            WHERE a.busca_id=? AND (a.descricao IS NULL OR a.descricao='')
              AND (an.recomendacao IS NULL OR an.recomendacao != 'IGNORAR')
              AND a.ultima_vez >= datetime('now','-2 days')
            ORDER BY a.primeira_vez DESC LIMIT ?
        """, (busca_id, limite)).fetchall()
        return [dict(r) for r in rows]


def atualizar_descricao(anuncio_id: int, busca_id: int, descricao: str, cep: str = ""):
    """Grava a descrição (e o CEP, que só a página do anúncio traz) e
    re-enfileira: a avaliação só-título é inferior."""
    with get_conn() as conn:
        conn.execute("UPDATE anuncios SET descricao=?, cep=COALESCE(NULLIF(?, ''), cep) WHERE id=?",
                     (descricao, cep, anuncio_id))
        conn.execute(_ENFILEIRA, (anuncio_id, busca_id, 1))


# Evento que pode alertar (anúncio novo, descrição, preço, título) sobe a
# prioridade de quem já está na fila. Com INSERT OR IGNORE, o anúncio que um
# reinício ou um 👍 tinha posto em -1 (silencioso) ficava -1: o alerta sumia
_ENFILEIRA = """INSERT INTO fila (anuncio_id, busca_id, prioridade) VALUES (?, ?, ?)
                ON CONFLICT(anuncio_id) DO UPDATE SET prioridade=MAX(prioridade, excluded.prioridade),
                                                      tentativas=0"""             # evento novo: quem tinha desistido tenta de novo


def adicionar_fila(anuncio_id: int, busca_id: int, prioridade: int = 0):
    with get_conn() as conn:
        conn.execute(_ENFILEIRA, (anuncio_id, busca_id, prioridade))


def obter_fila_pendente(limite: int = 5000) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT f.id as fila_id, f.anuncio_id, f.busca_id, f.tentativas, f.prioridade,
                   a.titulo, a.preco, a.local, a.envio, a.descricao, a.url,
                   a.imagem, a.vendedor, a.atributos, a.categoria, a.notificado, a.data_postagem, a.cep,
                   b.criado_em,
                   (a.ultima_vez >= datetime('now','-2 days')) AS ativo,
                   (SELECT gostou FROM feedback fb WHERE fb.anuncio_id = a.id) AS feedback,
                   b.termo, b.tipo, b.criterios_inclusao, b.criterios_exclusao,
                   b.nome, b.instrucoes, b.condicao, b.categorias, b.preco_max, b.mercado,
                   b.filtros_extra, b.estado
            FROM fila f
            JOIN anuncios a ON a.id = f.anuncio_id
            JOIN buscas   b ON b.id = f.busca_id
            WHERE f.tentativas < 3
            ORDER BY f.prioridade DESC, f.criado_em ASC
            LIMIT ?
        """, (limite,)).fetchall()
        return [_row_to_dict(r) for r in rows]


def incrementar_tentativas(fila_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE fila SET tentativas=tentativas+1 WHERE id=?", (fila_id,))


def tamanho_fila() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM fila WHERE tentativas < 3").fetchone()[0]


def categorias_da_busca(busca_id: int) -> list[tuple[str, int]]:
    """Categorias da OLX entre os anúncios ativos da busca, mais comuns primeiro."""
    with get_conn() as conn:
        return [tuple(r) for r in conn.execute("""
            SELECT categoria, COUNT(*) FROM anuncios
            WHERE busca_id=? AND categoria != '' AND ultima_vez >= datetime('now','-2 days')
            GROUP BY 1 ORDER BY 2 DESC, 1
        """, (busca_id,))]


def anuncios_comparaveis(busca_id: int) -> list[dict]:
    """Base do preço de referência: anúncios da busca vistos nos últimos 30 dias.
    O avaliador filtra os de identidade errada (a média antiga incluía cabos,
    notebooks e outros modelos: R$3.691 vs R$12.017 reais numa busca de 4090)."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT id, titulo, atributos, descricao, preco, categoria, local, cep FROM anuncios
            WHERE busca_id=? AND preco > 0 AND ultima_vez >= datetime('now','-30 days')
        """, (busca_id,)).fetchall()
        return [dict(r) for r in rows]


# ── ANÁLISES ──────────────────────────────────────────────

_SQL_ANALISE = """
    INSERT OR REPLACE INTO analises
      (anuncio_id, decisao, resumo, pros, contras, observacoes,
       score, preco_vs_mercado_pct, avaliacao_preco, recomendacao, motivo, alerta)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _params_analise(anuncio_id: int, av: dict) -> tuple:
    return (anuncio_id, av.get("decisao"), av.get("resumo"),
            json.dumps(av.get("pros", []), ensure_ascii=False),
            json.dumps(av.get("contras", []), ensure_ascii=False),
            json.dumps(av.get("observacoes", []), ensure_ascii=False),
            av.get("score"), av.get("preco_vs_mercado_pct"), av.get("avaliacao_preco"),
            av.get("recomendacao"), av.get("motivo"), av.get("alerta") or "")


def salvar_analise(anuncio_id: int, av: dict):
    with get_conn() as conn:
        conn.execute(_SQL_ANALISE, _params_analise(anuncio_id, av))


def salvar_avaliacoes(lote: list[tuple[int, int, dict]]) -> set[int]:
    """[(fila_id, anuncio_id, avaliacao)] numa transação só (1 commit por
    anúncio tornava a reavaliação de ~9 mil anúncios lenta)."""
    with get_conn() as conn:
        # busca apagada no meio da passada leva os anúncios junto: gravar a análise
        # deles estourava a chave estrangeira e derrubava a passada (e os alertas dela)
        vivos = {r[0] for r in conn.execute("SELECT id FROM anuncios")} if lote else set()
        for fila_id, anuncio_id, av in lote:
            if anuncio_id in vivos:
                conn.execute(_SQL_ANALISE, _params_analise(anuncio_id, av))
            conn.execute("DELETE FROM fila WHERE id=?", (fila_id,))
        return vivos


def busca_recente(busca_id: int) -> bool:
    """Criada há menos de 24h — o usuário ainda espera o resultado do 1º scan."""
    with get_conn() as conn:
        r = conn.execute("SELECT criado_em >= datetime('now','-1 day') FROM buscas "
                         "WHERE id=?", (busca_id,)).fetchone()
        return bool(r and r[0])


def analise_de(anuncio_id: int) -> dict | None:
    """decisao/recomendacao/alerta salvos do anúncio (None se ainda não avaliado)."""
    with get_conn() as conn:
        r = conn.execute("SELECT decisao, recomendacao, alerta FROM analises WHERE anuncio_id=?",
                         (anuncio_id,)).fetchone()
        return dict(r) if r else None


def alertados_parecidos(busca_id: int, anuncio_id: int, preco: float) -> list[dict]:
    """Já alertados da busca nos últimos 14 dias com preço até 10% abaixo ou 3%
    acima: candidatos a 'o mesmo anúncio, republicado' (quem decide é
    avaliador.republicacao). Repostado 3%+ mais barato é novidade (mesmo limiar
    do alerta de queda): fica de fora."""
    if not preco:
        return []
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("""
            SELECT id, titulo, local, preco, url, atributos, substr(descricao, 1, 300) AS descricao,
                   primeira_vez >= datetime('now', '-1 day') AS recente FROM anuncios
            WHERE busca_id=? AND id!=? AND notificado != 0
              AND preco BETWEEN ? AND ? AND primeira_vez >= datetime('now','-14 days')
        """, (busca_id, anuncio_id, preco * 0.9, preco * 1.03))]


def coords_local(chave: str):
    """(lat, lon) do bairro já geocodificado; (None, None) = não achado; None = nunca consultado."""
    with get_conn() as conn:
        r = conn.execute("SELECT lat, lon FROM locais WHERE chave=?", (chave,)).fetchone()
        return tuple(r) if r else None


def ceps_sem_coords(busca_id: int, limite: int = 40) -> list[str]:
    """CEPs de anúncios ativos da busca ainda não localizados (os mais novos primeiro)."""
    with get_conn() as conn:
        return [r[0] for r in conn.execute("""
            SELECT cep FROM anuncios WHERE busca_id=? AND cep != ''
              AND ultima_vez >= datetime('now','-2 days')
              AND 'cep:' || cep NOT IN (SELECT chave FROM locais)
            GROUP BY cep ORDER BY MAX(primeira_vez) DESC LIMIT ?""", (busca_id, limite))]


def reavaliar_cep(busca_id: int, cep: str):
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade) "
                     "SELECT id, busca_id, -1 FROM anuncios WHERE busca_id=? AND cep=?", (busca_id, cep))


def salvar_coords_lote(linhas: list[tuple]):
    """[(chave, lat, lon)] numa transação; não troca coordenada que já existe."""
    with get_conn() as conn:
        conn.executemany("""INSERT INTO locais (chave, lat, lon) VALUES (?, ?, ?)
                            ON CONFLICT(chave) DO UPDATE SET lat=excluded.lat, lon=excluded.lon
                            WHERE locais.lat IS NULL AND excluded.lat IS NOT NULL""", linhas)


def nomes_locais(prefixo: str) -> list[str]:
    """Nomes guardados sob um prefixo ('go|cidade|' = bairros; 'mun:go|' = municípios)."""
    with get_conn() as conn:
        return [r[0] for r in conn.execute("SELECT substr(chave, ?) FROM locais WHERE chave >= ? AND chave < ?",
                                           (len(prefixo) + 1, prefixo, prefixo + "\uffff"))]


def reavaliar_imoveis():
    """Em silêncio, todas as buscas de imóvel (o cadastro de uma cidade serve a todas as dela)."""
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade) "
                     "SELECT a.id, a.busca_id, -1 FROM anuncios a JOIN buscas b ON b.id = a.busca_id "
                     "WHERE b.tipo = 'imovel'")


def coords_vizinhas(cep: str):
    """Centro dos CEPs já localizados com os mesmos 5 primeiros dígitos (None se nenhum)."""
    with get_conn() as conn:
        r = conn.execute("SELECT AVG(lat), AVG(lon) FROM locais WHERE chave LIKE ? AND lat IS NOT NULL",
                         (f"cep:{cep[:5]}%",)).fetchone()
        return tuple(r) if r and r[0] is not None else None


def salvar_coords(chave: str, lat, lon):
    with get_conn() as conn:
        conn.execute("INSERT OR REPLACE INTO locais (chave, lat, lon) VALUES (?, ?, ?)", (chave, lat, lon))


def marcar_notificado(anuncio_id: int, enviado: bool = True):
    """1 = alerta enviado; 2 = calado de propósito (republicação do que já foi enviado):
    não alerta mais, mas não conta como alerta nas métricas."""
    with get_conn() as conn:
        conn.execute("UPDATE anuncios SET notificado=? WHERE id=?", (1 if enviado else 2, anuncio_id))


# ordenações do painel; as de imóvel usam a ficha (NULL sempre por último)
_ORDENS = {
    "nota":    "an.score DESC NULLS LAST, a.primeira_vez DESC",
    "recente": "a.primeira_vez DESC",
    "preco":   "a.preco = 0, a.preco ASC",
    "perto":   "im.distancia_km IS NULL, im.distancia_km ASC",
    "custo":   "im.custo_total IS NULL, im.custo_total ASC",
    "m2":      "im.custo_m2 IS NULL, im.custo_m2 ASC",
    "area":    "im.area IS NULL, im.area DESC",
}


def listar_resultados(busca_id: int, recomendacao: str = None,
                      limite: int = 50, offset: int = 0, ordem: str = "nota",
                      so_ativos: bool = False, q: str = "") -> list[dict]:
    with get_conn() as conn:
        filtro = "AND an.recomendacao=?" if recomendacao else ""
        params = [busca_id]
        if recomendacao:
            params.append(recomendacao)
        if so_ativos:
            filtro += " AND a.ultima_vez >= datetime('now','-2 days')"
        if q:
            # ponytail: LIKE do SQLite só ignora maiúsculas em ASCII ("sao" não acha "são");
            # FTS5 se a busca por texto virar uso pesado
            filtro += " AND (a.titulo LIKE ? ESCAPE '\\' OR a.local LIKE ? ESCAPE '\\')"
            padrao = "%" + re.sub(r"([\\%_])", r"\\\1", q) + "%"
            params += [padrao, padrao]
        params += [limite, offset]

        rows = conn.execute(f"""
            SELECT a.*, an.decisao, an.resumo, an.pros, an.contras,
                   an.observacoes, an.score, an.preco_vs_mercado_pct,
                   an.avaliacao_preco, an.recomendacao, an.motivo, an.gerado_em, an.alerta,
                   (a.ultima_vez >= datetime('now','-2 days')) AS ativo,
                   (SELECT gostou FROM feedback fb WHERE fb.anuncio_id = a.id) AS feedback,
                   im.custo_total, im.condominio, im.iptu, im.area, im.quartos, im.vagas,
                   im.custo_m2, im.distancia_km, im.bairro, im.subtipo
            FROM anuncios a
            LEFT JOIN analises an ON an.anuncio_id = a.id
            LEFT JOIN imoveis im ON im.anuncio_id = a.id
            WHERE a.busca_id=? {filtro}
            ORDER BY ativo DESC, {_ORDENS.get(ordem, _ORDENS["nota"])}
            LIMIT ? OFFSET ?
        """, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def stats_busca(busca_id: int) -> dict:
    with get_conn() as conn:
        stats = conn.execute("""
            SELECT
                COUNT(a.id) as total,
                AVG(an.score) as score_medio,
                MIN(NULLIF(a.preco, 0)) as preco_min,      -- "a combinar" (0) não é preço
                MAX(a.preco) as preco_max,
                AVG(NULLIF(a.preco, 0)) as preco_medio,
                COUNT(CASE WHEN an.recomendacao='COMPRAR' THEN 1 END) as qtd_comprar,
                COUNT(CASE WHEN an.recomendacao='VER' THEN 1 END) as qtd_ver,
                COUNT(CASE WHEN an.recomendacao='IGNORAR' THEN 1 END) as qtd_ignorar
            FROM anuncios a
            LEFT JOIN analises an ON an.anuncio_id = a.id
            WHERE a.busca_id=? AND (an.decisao IS NULL OR an.decisao='APROVADO')
        """, (busca_id,)).fetchone()

        historico = conn.execute("""
            SELECT DATE(hp.registrado_em, '-3 hours') as dia,     -- dia de Brasília, não UTC
                   AVG(hp.preco) as preco_medio,
                   MIN(hp.preco) as preco_min,
                   COUNT(*) as quantidade
            FROM historico_precos hp
            JOIN anuncios a ON a.id = hp.anuncio_id
            JOIN analises an ON an.anuncio_id = a.id AND an.decisao='APROVADO'
            WHERE a.busca_id=? AND hp.preco > 0
            GROUP BY DATE(hp.registrado_em, '-3 hours')
            ORDER BY dia DESC
            LIMIT 30
        """, (busca_id,)).fetchall()

        scores = conn.execute("""
            SELECT an.score, COUNT(*) as quantidade
            FROM analises an
            JOIN anuncios a ON a.id = an.anuncio_id
            WHERE a.busca_id=? AND an.score IS NOT NULL
              -- só o que a tela lista como "vale a pena": os descartados (nota 1)
              -- eram centenas e achatavam o gráfico
              AND an.decisao='APROVADO' AND an.recomendacao != 'IGNORAR'
              AND a.ultima_vez >= datetime('now','-2 days')
            GROUP BY an.score
            ORDER BY an.score
        """, (busca_id,)).fetchall()

        # o que a tela mostra por padrão: só o que está NO AR (as contagens acima
        # incluem quem já saiu do ar e não batiam com a lista)
        no_ar = conn.execute("""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(an.recomendacao='COMPRAR'), 0) AS comprar,
                   COALESCE(SUM(an.recomendacao='VER'), 0) AS ver,
                   COALESCE(SUM(an.recomendacao='IGNORAR'), 0) AS ignorar
            FROM anuncios a LEFT JOIN analises an ON an.anuncio_id = a.id
            WHERE a.busca_id=? AND a.ultima_vez >= datetime('now','-2 days')
        """, (busca_id,)).fetchone()
        fora_do_ar = conn.execute("SELECT COUNT(*) FROM anuncios WHERE busca_id=? "
                                  "AND ultima_vez < datetime('now','-2 days')", (busca_id,)).fetchone()[0]

    return {
        **_row_to_dict(stats),
        "historico_precos": [_row_to_dict(r) for r in historico],
        "distribuicao_scores": [_row_to_dict(r) for r in scores],
        "no_ar": dict(no_ar), "fora_do_ar": fora_do_ar,
        "metricas": metricas_da_busca(busca_id),          # série diária da modalidade
        "encerrados": resumo_encerrados(busca_id),
    }


def top_analises(busca_id: int = None, n: int = 5) -> list[dict]:
    """Top-N por score (p/ o /top do Telegram): de uma busca, ou — sem busca — os
    N de CADA modalidade (produto, carro, imóvel), que não se comparam. Só
    anúncios ATIVOS: quem não é visto há 2 dias provavelmente expirou."""
    with get_conn() as conn:
        filtro = "AND a.busca_id=?" if busca_id else ""
        params = ([busca_id] if busca_id else []) + [n]
        rows = conn.execute(f"""
            SELECT * FROM (
                SELECT a.titulo, a.preco, a.url, a.vendedor, a.local, an.score, an.recomendacao,
                       an.avaliacao_preco, an.resumo, b.nome, b.tipo,
                       ROW_NUMBER() OVER (PARTITION BY b.tipo ORDER BY an.score DESC, a.preco ASC) AS pos
                FROM analises an
                JOIN anuncios a ON a.id = an.anuncio_id
                JOIN buscas b ON b.id = a.busca_id
                WHERE a.ultima_vez >= datetime('now', '-2 days')
                  AND an.decisao = 'APROVADO' AND an.recomendacao != 'IGNORAR' {filtro})
            WHERE pos <= ?
            ORDER BY CASE tipo WHEN 'produto' THEN 0 WHEN 'carro' THEN 1 ELSE 2 END, pos
        """, params).fetchall()
        return [dict(r) for r in rows]


# ── FEEDBACK (classificador) ──────────────────────────────

def registrar_feedback(anuncio_id: int, gostou) -> bool:
    """gostou: True/False grava (sobrescreve); None remove. False se o anúncio não existe.
    Reenfileira os anúncios ATIVOS em silêncio: o modelo mudou."""
    with get_conn() as conn:
        a = conn.execute("""
            SELECT a.id, b.termo, a.titulo, a.descricao, a.atributos, a.vendedor,
                   a.categoria, a.preco, an.avaliacao_preco
            FROM anuncios a JOIN buscas b ON b.id = a.busca_id
            LEFT JOIN analises an ON an.anuncio_id = a.id WHERE a.id=?
        """, (anuncio_id,)).fetchone()
        if not a:
            return False
        if gostou is None:
            conn.execute("DELETE FROM feedback WHERE anuncio_id=?", (anuncio_id,))
        else:
            conn.execute("""
                INSERT INTO feedback (anuncio_id, termo, titulo, descricao, atributos, vendedor,
                                      categoria, preco, avaliacao_preco, gostou)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(anuncio_id) DO UPDATE SET gostou=excluded.gostou,
                    criado_em=datetime('now')
            """, (*tuple(a), int(bool(gostou))))
        conn.execute("""INSERT OR IGNORE INTO fila (anuncio_id, busca_id, prioridade)
                        SELECT id, busca_id, -1 FROM anuncios
                        WHERE ultima_vez >= datetime('now','-2 days')""")
        return True


def feedbacks() -> list[dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM feedback")]


# ── HELPERS ───────────────────────────────────────────────

def _row_to_dict(row) -> dict:
    if row is None:
        return {}
    d = dict(row)
    for k in ("pros", "contras", "observacoes", "criterios_inclusao", "criterios_exclusao",
              "filtros_extra", "categorias", "mercado", "bairros"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d
