"""
validacao.py — validação na fronteira (painel web E Telegram), só biblioteca padrão.
Cada função devolve o dict normalizado ou levanta ValueError com a frase que o
usuário vê (vários erros numa busca saem juntos, separados por "; ").
"""
import copy
import json
import re
import unicodedata
from zoneinfo import ZoneInfo

# horário da OLX (Brasil): fixo, p/ não depender do fuso da máquina/container
FUSO = ZoneInfo("America/Sao_Paulo")

UFS = {"ac", "al", "ap", "am", "ba", "ce", "df", "es", "go", "ma", "mt", "ms", "mg", "pa",
       "pb", "pr", "pe", "pi", "rj", "rn", "rs", "ro", "rr", "sc", "sp", "se", "to"}

# o nome do campo como o usuário o conhece (os demais aparecem com o próprio nome)
_NOMES = {"preco_min": "preço mínimo", "preco_max": "preço máximo", "intervalo_min": "intervalo",
          "filtro_envio": "envio", "filtro_vendedor": "vendedor", "filtros_extra": "filtros de carro/imóvel",
          "criterios_inclusao": "critérios de inclusão", "criterios_exclusao": "critérios de exclusão",
          "instrucoes": "regras"}

_RE_QUER_DEFEITO = re.compile(r"defeit|quebrad|para pecas|retirada de pecas|sucata|nao liga|"
                              r"nao funciona|sem video|nao da video|para reparo|queimad")


def _sem_acento(t: str) -> str:
    t = unicodedata.normalize("NFKD", (t or "").lower())
    return "".join(c for c in t if not unicodedata.combining(c))


# ── TIPOS ─────────────────────────────────────────────────

def inteiro(nome: str, v) -> int:
    """Inteiro vindo do JSON, da URL ou do Telegram: 5, 5.0, "5", " +5 ", "1_000", "5.0"."""
    if isinstance(v, int):                       # bool incluído: true = 1
        return int(v)
    if isinstance(v, float):
        if v != v or abs(v) >= 2 ** 63:          # nan, infinito ou além do INTEGER do SQLite
            raise ValueError(f"valor inválido para {nome}")
        if v % 1:
            raise ValueError(f"{nome} precisa ser um número inteiro")
        return int(v)
    if isinstance(v, str) and (m := re.fullmatch(r"([+-]?\d+(?:_\d+)*)(?:\.0+)?", v.strip(), re.ASCII)):
        if len(m.group(1)) > 4300:               # o próprio int() do Python recusa além disso
            raise ValueError(f"valor inválido para {nome}")
        return int(m.group(1))
    raise ValueError(f"{nome} precisa ser um número inteiro")


def booleano(nome: str, v) -> bool:
    """true/false do JSON, 1/0, e os textos da URL ("1", "true", "on", "yes"...)."""
    if isinstance(v, str):
        v = {"1": True, "on": True, "t": True, "true": True, "y": True, "yes": True,
             "0": False, "off": False, "f": False, "false": False, "n": False, "no": False}.get(v.lower())
    if isinstance(v, (bool, int, float)) and v in (0, 1):
        return bool(v)
    raise ValueError(f"valor inválido para {nome}")


def _faixa(nome: str, v, minimo: int, maximo: int) -> int:
    v = inteiro(nome, v)
    if not minimo <= v <= maximo:
        raise ValueError(f"{nome} fora do limite permitido ({minimo if v < minimo else maximo})")
    return v


def _opcao(nome: str, v, opcoes: tuple) -> str:
    if not (isinstance(v, str) and v in opcoes):
        raise ValueError(f"valor inválido para {nome} (use: {', '.join(opcoes)})")
    return v


def _texto(nome: str, v, maximo: int, minimo: int = 0) -> str:
    if not isinstance(v, str):
        raise ValueError(f"valor inválido para {nome}")
    # sem caracteres de controle (um NUL num nome corrompia o log inteiro)
    v = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", v).strip()
    if len(v) < minimo:
        raise ValueError(f"{nome} é obrigatório")
    if len(v) > maximo:
        raise ValueError(f"{nome} longo demais")
    return v


def _termo(nome: str, v) -> str:
    v = _texto(nome, v, 100)
    # "F", "T", "Lu" casam com tudo na OLX (1.250 anúncios cada): o termo
    # precisa de uma palavra de 3+ letras ou um modelo com número (ps5, s23)
    # "a | b" = nomes do mesmo produto; cada um é uma consulta a mais por rodada
    partes = [p.strip() for p in v.split("|") if p.strip()]
    if len(partes) > 4:
        raise ValueError("no máximo 4 nomes por busca")
    for p in partes:
        if not re.search(r"[^\W_]{3,}|(?=\w*\d)[^\W_]{2,}", p) and len(re.findall(r"[^\W_]{2,}", p)) < 2:
            raise ValueError("termo genérico demais — use ao menos uma palavra de 3 letras ou o modelo")
    return " | ".join(partes)


def _estado(nome: str, v) -> str:
    if v is None:
        raise ValueError(f"valor inválido para {nome}")
    v = str(v).strip().lower() or "brasil"
    if v != "brasil" and v not in UFS:
        raise ValueError("estado deve ser 'brasil' ou uma UF (ex.: go)")
    return v


def _lista(nome: str, v, maximo: int) -> list:
    """Lista de textos; aceita também "a, b" e o JSON em texto ('["a", "b"]')."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, RecursionError):     # RecursionError: "[[[[..." aos milhares
            v = v.split(",")
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"valor inválido para {nome}")
    v = [str(x).strip() for x in v if str(x).strip()]
    if any(len(x) > 200 for x in v):
        raise ValueError("cada item tem no máximo 200 caracteres")
    if len(v) > maximo:
        raise ValueError(f"{nome} longo demais")
    return v


_EXTRAS_CARRO = {"ano_min", "ano_max", "km_max", "motor"}
# pente_min: memória, tamanho mínimo do pente em GB (kit de pentes menores sai)
# abaixo_do_mercado: o teto acompanha a mediana do dia, N% abaixo · teto_limite: até onde
# ele pode subir sozinho · avisar_no_teto: alerta tudo que cabe no teto, sem exigir pechincha
_EXTRAS_PRODUTO = {"pente_min", "abaixo_do_mercado", "teto_limite", "avisar_no_teto"}
_EXTRAS_IMOVEL = {"negocio", "imovel", "cidade", "bairros", "quartos_min", "quartos_max", "vagas_min",
                  "area_min", "centro", "raio_km"}


def _extras(nome: str, v) -> dict:
    """Filtros de carro e de imóvel (dict, ou o JSON dele em texto)."""
    if v is None:
        raise ValueError(f"valor inválido para {nome}")
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except RecursionError:                   # "[[[[..." aos milhares
            raise ValueError(f"valor inválido para {nome}") from None
    if not isinstance(v, dict) or set(v) - _EXTRAS_CARRO - _EXTRAS_IMOVEL - _EXTRAS_PRODUTO:
        raise ValueError("filtros_extra aceita só "
                         + ", ".join(sorted(_EXTRAS_CARRO | _EXTRAS_IMOVEL | _EXTRAS_PRODUTO)))
    v = dict(v)
    for k, opcoes in (("negocio", ("aluguel", "venda")),
                      ("imovel", ("apartamento", "casa", "quarto", "qualquer"))):
        if k in v and v[k] not in opcoes:
            raise ValueError(f"{k} deve ser um de: {', '.join(opcoes)}")
        # o padrão não se grava: o formulário do painel sempre manda "aluguel"/"qualquer",
        # e só renomear a busca "mudava" os filtros e refazia a varredura inteira
        if v.get(k) == ("aluguel" if k == "negocio" else "qualquer"):
            del v[k]
    if "cidade" in v:
        if not isinstance(v["cidade"], str):
            raise ValueError("cidade inválida (use o nome, ex.: Campinas)")
        v["cidade"] = re.sub(r"\s+", " ", str(v["cidade"]).replace("_", " ")).strip()
        if not re.fullmatch(r"[^\W\d_](?:[^\W\d_]|[ '.-]){1,59}", v["cidade"]):
            raise ValueError("cidade inválida (use o nome, ex.: Campinas)")
    if "bairros" in v:
        b = v["bairros"].split(",") if isinstance(v["bairros"], str) else v["bairros"]
        if not isinstance(b, list) or not all(isinstance(x, str) for x in b):
            raise ValueError("bairros deve ser uma lista de nomes")
        v["bairros"] = [re.sub(r"\s+", " ", str(x).replace("_", " ")).strip() for x in b if str(x).strip()]
        if len(v["bairros"]) > 10 or any(not 2 <= len(x) <= 60 or not re.search(r"[^\W\d_]{2}", x)
                                         for x in v["bairros"]):
            raise ValueError("bairros: até 10 nomes, cada um com 2 a 60 letras")
        if not v["bairros"]:
            del v["bairros"]
    for k in _EXTRAS_PRODUTO - {"pente_min"}:       # vazio/0/desmarcado = desligado, não se grava
        if k in v and v[k] in (None, "", 0, "0", False):
            del v[k]
    # número vindo como texto ("2011") era gravado como texto e todo scan
    # quebrava comparando int com str: a busca ficava em erro p/ sempre
    if "centro" in v:               # "lat, lon" (painel/Telegram) ou [lat, lon]
        c = v["centro"]
        try:
            c = [float(x) for x in (c.split(",") if isinstance(c, str) else c)]
            if len(c) != 2 or not (-90 <= c[0] <= 90 and -180 <= c[1] <= 180):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError("centro deve ser 'latitude,longitude' (ex.: -23.55,-46.63)") from None
        v["centro"] = c
    for k, maximo in (("quartos_min", 5), ("quartos_max", 5), ("vagas_min", 5), ("area_min", 10_000),
                      ("raio_km", 200), ("pente_min", 128), ("abaixo_do_mercado", 60),
                      ("teto_limite", 100_000_000), ("avisar_no_teto", 1)):
        if k in v:
            try:
                v[k] = int(v[k])
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{k} deve ser um número inteiro") from None
            if not 1 <= v[k] <= maximo:
                raise ValueError(f"{k} fora de 1-{maximo}")
    if v.get("quartos_min") and v.get("quartos_max") and v["quartos_min"] > v["quartos_max"]:
        raise ValueError("quartos_min maior que quartos_max")
    for k in ("ano_min", "ano_max", "km_max"):
        if k in v:
            try:
                v[k] = int(v[k])
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{k} deve ser um número inteiro") from None
    for k in ("ano_min", "ano_max"):
        if k in v and not 1950 <= v[k] <= 2100:
            raise ValueError(f"{k} fora de 1950-2100")
    if v.get("ano_min") and v.get("ano_max") and v["ano_min"] > v["ano_max"]:
        raise ValueError("ano_min maior que ano_max")
    if "km_max" in v and not 0 <= v["km_max"] <= 10_000_000:
        raise ValueError("km_max fora de 0-10.000.000")
    if "motor" in v:
        v["motor"] = str(v["motor"])      # 1.8 numérico passava e o filtro (texto) rejeitava todo carro
        if not re.fullmatch(r"\d\.\d", v["motor"]):
            raise ValueError("motor deve ser como 1.8")
    return v


# ── BUSCA ─────────────────────────────────────────────────

_ENVIO    = ("qualquer", "com_envio", "sem_envio", "frete_gratis")
_VENDEDOR = ("qualquer", "particular", "loja")
# "pay" = Garantia da OLX; "pay_entrega" = garantia + entrega (pós-filtro)
_GARANTIA = ("", "pay", "pay_entrega")
# intenção explícita: "defeito" = procuro peça quebrada/para peças (defeito conta A FAVOR)
_CONDICAO = ("funcionando", "defeito", "qualquer")

# campo: (regra, valor de quem não mandou). A ordem é a das mensagens de erro.
# Todos são editáveis (antes o PATCH descartava termo, estado, instruções,
# vendedor e tipo EM SILÊNCIO).
_CAMPOS = {
    "nome":               (lambda n, v: _texto(n, v, 100, minimo=1), None),          # obrigatório
    "tipo":               (lambda n, v: _opcao(n, v, ("produto", "carro", "imovel")), "produto"),
    "termo":              (_termo, ""),
    "criterios_inclusao": (lambda n, v: _lista(n, v, 20), []),
    "criterios_exclusao": (lambda n, v: _lista(n, v, 20), []),
    "estado":             (_estado, "brasil"),
    "preco_min":          (lambda n, v: _faixa(n, v, 0, 100_000_000), 0),
    "preco_max":          (lambda n, v: _faixa(n, v, 0, 100_000_000), 0),
    "filtro_envio":       (lambda n, v: _opcao(n, v, _ENVIO), "qualquer"),
    "filtro_vendedor":    (lambda n, v: _opcao(n, v, _VENDEDOR), "qualquer"),
    "instrucoes":         (lambda n, v: _texto(n, v, 1000), ""),
    "filtros_extra":      (_extras, {}),
    "garantia":           (lambda n, v: _opcao(n, v, _GARANTIA), ""),
    "condicao":           (lambda n, v: _opcao(n, v, _CONDICAO), "funcionando"),
    "categorias":         (lambda n, v: _lista(n, v, 30), []),
    "intervalo_min":      (lambda n, v: _faixa(n, v, 5, 1440), 30),
}


def _campos(dados, criar: bool) -> dict:
    """Valida campo a campo e junta os erros; campo desconhecido é ignorado."""
    if not isinstance(dados, dict):
        raise ValueError("dados inválidos")
    b, erros = {}, []
    for campo, (regra, padrao) in _CAMPOS.items():
        nome = _NOMES.get(campo, campo)
        if campo not in dados:
            if criar and padrao is None:
                erros.append(f"{nome} é obrigatório")
            elif criar:
                b[campo] = copy.copy(padrao)             # [] e {} não são compartilhados entre buscas
            continue
        if dados[campo] is None and not criar:           # null na edição = não mexe
            continue
        try:
            # "\ud800" solto (meio emoji) passa no JSON e o SQLite não grava: num critério dava erro 500
            json.dumps(dados[campo], ensure_ascii=False).encode()
        except (TypeError, ValueError, RecursionError):
            erros.append(f"valor inválido para {nome}")
            continue
        try:
            b[campo] = regra(nome, dados[campo])
        except ValueError as e:
            erros.append(str(e))
    if erros:
        raise ValueError("; ".join(dict.fromkeys(erros)))
    return b


def incoerencia(b: dict) -> str | None:
    """Regras entre campos, as mesmas ao criar e ao editar (None = tudo certo)."""
    extras, tipo = b.get("filtros_extra") or {}, b.get("tipo")
    if b.get("preco_min") and b.get("preco_max") and b["preco_min"] > b["preco_max"]:
        return "preço mínimo maior que o preço máximo"
    if set(extras) & (_EXTRAS_IMOVEL if tipo != "imovel" else _EXTRAS_CARRO) \
            or (set(extras) & _EXTRAS_PRODUTO and tipo != "produto"):
        return f"esses filtros não valem para busca de {tipo}"
    if tipo == "imovel":
        # cidade só existe dentro de um estado; o Brasil inteiro são centenas de
        # milhares de anúncios e o scan só alcança os 1.250 mais novos
        if (b.get("estado") or "brasil") == "brasil":
            return "busca de imóvel exige o estado (ex.: estado=go)"
        if extras.get("bairros") and not extras.get("cidade"):
            return "bairros exigem a cidade"
        if bool(extras.get("raio_km")) != bool(extras.get("centro")):
            return "o raio exige o ponto de referência (perto=latitude,longitude) e vice-versa"
        return None
    if not b.get("termo") and tipo != "carro":
        return "termo obrigatório (só carro e imóvel aceitam busca sem termo)"
    if not b.get("termo") and not (extras or b.get("preco_min") or b.get("preco_max")):
        # mesma regra do /addcarro: "todos os carros do Brasil" sem filtro nenhum não
        return "busca de carros sem modelo exige ao menos um filtro (ano, km, motor ou preço)"
    return None


def busca_nova(dados: dict) -> dict:
    """Busca a criar: todos os campos, com os padrões de quem não mandou."""
    b = _campos(dados, criar=True)
    # "/add rtx 3090 com defeito" sem condicao= explícita: deduz a intenção
    # (negado não conta: critério "sem defeito" é o contrário de pedir defeito)
    # negação vale até o fim da oração: "sem nenhum defeito", "nunca foi quebrado"
    pedido = re.sub(r"\b(?:sem|nao|nunca|nenhuma?|nada de)\b.*?(?=\bcom\b|[,;.]|$)", " ",
                    _sem_acento(f"{b['termo']}. {'. '.join(b['criterios_inclusao'])}"))
    if "condicao" not in dados and _RE_QUER_DEFEITO.search(pedido):
        b["condicao"] = "defeito"
    if b["tipo"] == "imovel":
        b["condicao"] = "funcionando"          # "apartamento para reforma" não é "peça com defeito"
    if (erro := incoerencia(b)):
        raise ValueError(erro)
    return b


def busca_editada(dados: dict) -> dict:
    """Edição: só os campos enviados (a coerência com o resto da busca é de quem grava)."""
    return _campos(dados, criar=False)


def feedback(dados: dict) -> dict:
    """👍/👎 de um anúncio; None remove a avaliação."""
    if not isinstance(dados, dict):
        raise ValueError("dados inválidos")
    if "gostou" not in dados:
        raise ValueError("gostou é obrigatório")
    return {"gostou": None if dados["gostou"] is None else booleano("gostou", dados["gostou"])}


# ── AVALIAÇÃO ─────────────────────────────────────────────

def avaliacao(*, decisao, resumo, score, avaliacao_preco, recomendacao, motivo, pros=(), contras=(),
              observacoes=(), preco_vs_mercado_pct=None, alerta="", referencia="", custo="",
              acima_do_teto=0, ficha=None) -> dict:
    """O veredito de um anúncio, conferido antes de ir p/ o banco e p/ o alerta."""
    a = {
        "decisao":      _opcao("decisao", decisao, ("APROVADO", "EXCLUIDO")),
        "resumo":       resumo,
        "pros":         list(pros),
        "contras":      list(contras),
        "observacoes":  list(observacoes),
        "score":        _faixa("score", score, 1, 10),
        "preco_vs_mercado_pct": None if preco_vs_mercado_pct is None else inteiro("preco_vs_mercado_pct",
                                                                                  preco_vs_mercado_pct),
        # "acima_teto" = até 10% acima do teto do usuário (avisa, com nota pior)
        "avaliacao_preco": _opcao("avaliacao_preco", avaliacao_preco,
                                  ("bom", "justo", "caro", "suspeito", "sem_base", "acima_teto")),
        "recomendacao": _opcao("recomendacao", recomendacao, ("COMPRAR", "VER", "IGNORAR")),
        "motivo":       motivo,
        # o que vira alerta no Telegram: "comprar" (🟢) ou "negociar" (🟡: o preço
        # compensa uma ressalva); "" não notifica
        # "novo" (imóvel): anúncio novo que cabe no teto e nos filtros, a preço normal
        "alerta":       _opcao("alerta", alerta, ("", "comprar", "negociar", "suspeita", "novo", "no_teto")),
        # contra o quê o preco_vs_mercado_pct foi medido (rótulo do alerta; não vai p/ o banco)
        "referencia":   _opcao("referencia", referencia, ("", "teto", "mercado", "bairro", "cidade")),
        # imóvel: "R$ 3.264/mês (aluguel R$ 2.350 + cond. R$ 500 + IPTU R$ 414)" (não vai p/ o banco)
        "custo":        custo,
        # % acima do teto, quando o anúncio só entra pela margem de 10% (0 = cabe; não vai p/ o banco)
        "acima_do_teto": inteiro("acima_do_teto", acima_do_teto),
        # imóvel: a ficha em números (custo total, área, distância...) -> tabela `imoveis`
        "ficha":        dict(ficha or {}),
    }
    if not all(isinstance(x, str) for x in (resumo, motivo, custo, *a["pros"], *a["contras"], *a["observacoes"])):
        raise ValueError("avaliação com texto que não é texto")
    if a["decisao"] == "EXCLUIDO":
        a["recomendacao"], a["alerta"] = "IGNORAR", ""
    return a
