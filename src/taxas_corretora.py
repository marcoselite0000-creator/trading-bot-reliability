# -*- coding: utf-8 -*-
"""
ARBX TAXAS CORRETORA — busca as taxas EXATAS dentro de cada corretora (via ccxt, SOMENTE LEITURA).

Objetivo: detectar dentro da corretora as taxas exatas de transacao. Antes o sistema
usava taxas fixas de um JSON (config_taxas) — erradas quando a corretora tem tier diferente (ex.:
Bybit taker 0,055% e nao 0,10%) ou taxa de saque cripto MUITO diferente por corretora (Binance
BEP20 0,01 USDT vs Bybit 0,20 = 20x). Aqui a gente le a taxa REAL:
  - taker/maker: fetch_trading_fees() (tier autenticado); fallback market['taker'] (ex.: KuCoin).
  - saque cripto USDT por rede: fetch_deposit_withdraw_fees(['USDT']).
  - desconto BNB (Binance): se 'pagar taxa com BNB' esta ligado, taker/maker x0,75.
A UNICA taxa que a API nao da e o saque FIAT (PIX em R$) — essa continua no config.

Escreve dados/taxas_vivas_state.json. O sistema/taxas.py PREFERE essas taxas vivas quando existem.
NUNCA cria ordem/saque — so fetch_* de leitura.
"""
import os, sys, json, time
from datetime import datetime, timezone

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
try:
    import forcar_ipv4  # noqa: F401
except Exception:
    pass
RAIZ = os.path.dirname(AQUI)
DADOS = os.path.join(RAIZ, "dados")
CHAVES = os.path.join(RAIZ, "config", "chaves.json")
STATE = os.path.join(DADOS, "taxas_vivas_state.json")
os.makedirs(DADOS, exist_ok=True)

PRECISA_SENHA = {"kucoin", "okx", "bitget", "cryptocom", "coinex"}
# nome da rede no ccxt -> chave de rede usada no config_taxas/rede_transfer_cex
NET_MAP = {
    "BEP20": "bsc", "BSC": "bsc", "BNB SMART CHAIN": "bsc",
    "TRC20": "tron", "TRX": "tron", "TRON": "tron",
    "ERC20": "ethereum", "ETH": "ethereum", "ETHEREUM": "ethereum",
    "MATIC": "polygon_pos", "POLYGON": "polygon_pos", "POLYGON POS": "polygon_pos",
    "ARBONE": "arbitrum", "ARBITRUM": "arbitrum", "ARBITRUM ONE": "arbitrum",
    "OPTIMISM": "optimism", "OP": "optimism", "SOL": "solana", "SOLANA": "solana",
}
# BTC/USDT primeiro DE PROPOSITO: e o par cripto universal e representa o custo das rotas
# cripto→cripto (as sem limite). A taxa dos pares BRL e caso a parte e vive em
# config_taxas.taker_par_pct — a Bybit cobra 0,20% no BRL e 0,10% no cripto, sao numeros
# diferentes e misturar os dois foi o erro de 28/07.
_PARES_REF = ("BTC/USDT", "ETH/USDT", "USDT/USDC", "USDT/BRL")


def _chaves():
    try:
        return json.load(open(CHAVES, encoding="utf-8"))
    except Exception:
        return {}


def _ex(cid, cred):
    import ccxt
    cfg = {"apiKey": cred.get("api_key"), "secret": cred.get("api_secret"),
           "enableRateLimit": True, "timeout": 15000}
    if cred.get("senha"):
        cfg["password"] = cred["senha"]
    ex = getattr(ccxt, cid)(cfg)
    try:                       # assina com a hora do servidor (relogio local pode estar torto)
        import ccxt_relogio
        ccxt_relogio.sincronizar(ex, cid)
    except Exception:
        pass
    return ex


def _trading_fee(ex):
    """(taker, maker, fonte) em FRACAO (0.001 = 0,1%). A taxa SPOT real da CONTA.

    ACHADO 31/07 — a versao anterior lia taxa de FUTUROS achando que era tier VIP de spot.
    Ela chamava `fetch_trading_fees()` (plural) sem categoria. Na Bybit o ccxt assume
    category=linear, entao o retorno eram os 809 contratos PERPETUOS: maker 0,02% / taker
    0,055% — que sao exatamente as taxas de futuros da Bybit. O endpoint autenticado da conta
    (/v5/account/fee-rate category=spot) diz a verdade: **0,10% maker E taker no spot**.
    O comentario do modulo ("Bybit taker 0,055% e nao 0,10%") registrava o proprio engano.

    Efeito: o sistema subestimava o custo de cada perna na Bybit pela METADE. Nas rotas SEM
    LIMITE (cripto→cripto), onde o breakeven inteiro e ~0,1%, um erro de 0,08pp por perna
    decide entre lucro e prejuizo — e era sempre a favor de operar, o pior tipo de erro.
    A correcao de 28/07 (taxa por PAR) so pegava pares BRL; os pares cripto seguiam errados.

    Ordem de confianca, medida em 31/07 nas 6 corretoras:
      1. fetch_trading_fee(par)  — autenticado POR SIMBOLO, e a taxa da conta. Unica que
         acertou OKX (0,40% taker; market dizia 0,15%) e Bybit spot (0,10%).
      2. market(par)             — default publico do ccxt. Bom fallback (MEXC/KuCoin nao
         suportam o singular), mas erra pra baixo no OKX.
      3. fetch_trading_fees()    — ULTIMO recurso e so se der pra confirmar que e spot.
    Divergiu? fica com a MAIOR (pessimista): nunca prometer lucro que a taxa vai comer.
    """
    cands = []
    par_ref = None
    for p in _PARES_REF:
        if p in getattr(ex, "markets", {}) and (ex.market(p) or {}).get("spot"):
            par_ref = p
            break
    if par_ref:
        # 1) taxa da CONTA para este simbolo (a verdade)
        try:
            f = ex.fetch_trading_fee(par_ref)
            if f.get("taker") is not None:
                cands.append((float(f["taker"]),
                              float(f["maker"]) if f.get("maker") is not None else None,
                              "fetch_trading_fee"))
        except Exception:
            pass
        # 2) default publico do mercado spot
        try:
            m = ex.market(par_ref)
            if m.get("taker") is not None:
                cands.append((float(m["taker"]),
                              float(m["maker"]) if m.get("maker") is not None else None,
                              "market"))
        except Exception:
            pass
    # 3) plural — SO se o par de referencia aparecer nele (prova de que e spot, nao futuros)
    if not cands:
        try:
            tf = ex.fetch_trading_fees()
            v = tf.get(par_ref) if par_ref else None
            if isinstance(v, dict) and v.get("taker") is not None:
                cands.append((float(v["taker"]),
                              float(v["maker"]) if v.get("maker") is not None else None,
                              "fetch_trading_fees"))
        except Exception:
            pass
    if not cands:
        return None, None, "indisponivel"
    # QUEM MANDA: a fonte AUTENTICADA. `fetch_trading_fee` e a taxa DESTA CONTA; `market` e o
    # default publico (VIP 0). Conta com tier melhor legitimamente paga menos que o publico —
    # entao pegar o max() aqui inventaria custo que a conta nao tem (na Bitget: 0,2% publico
    # contra 0,1% da conta dele, o dobro). So quando NAO ha fonte autenticada e que vale a
    # regra pessimista entre as publicas.
    aut = [c for c in cands if c[2] == "fetch_trading_fee"]
    escolhidas = aut or cands
    if aut:
        taker, maker = aut[0][0], aut[0][1]
    else:
        taker = max(c[0] for c in escolhidas)
        makers = [c[1] for c in escolhidas if c[1] is not None]
        maker = max(makers) if makers else None
    fontes = "+".join(sorted({c[2] for c in cands}))
    outros = sorted({round(c[0] * 100, 4) for c in cands})
    if len(outros) > 1:
        fontes += (f" (conta={taker*100:.4f}%, fontes viram {outros})" if aut
                   else f" (divergiu, usei a maior de {outros})")
    return taker, maker, fontes


def _normalizar_rede(net):
    """Nome de rede da corretora -> chave do config. Robusto ao formato de cada uma.

    🔴 09/08 — o `NET_MAP.get(nome.upper())` era casamento EXATO e a MEXC publica
    "Polygon(MATIC)", "Optimism(OP)", "Tron(TRC20)", "Arbitrum One(ARB)". Nenhum casava, entao a
    taxa ficava guardada sob a chave crua e `saque_usdt(cid,"polygon_pos")` nao achava nada e
    caia no default de 1,0 USDT. A Polygon da MEXC custa 0,0065 — o sistema cobrava 150x isso.
    Mesmo defeito que ja custou caro aqui duas vezes: descasamento de identificador."""
    s = str(net).upper().strip()
    if s in NET_MAP:
        return NET_MAP[s]
    if "(" in s:                       # "POLYGON(MATIC)" -> tenta "POLYGON" e depois "MATIC"
        fora = s.split("(")[0].strip()
        dentro = s.split("(", 1)[1].split(")")[0].strip()
        for cand in (fora, dentro):
            if cand in NET_MAP:
                return NET_MAP[cand]
    return s.lower()


def _saque_usdt(ex):
    """{rede_config: taxa_usdt} do saque de USDT por rede (a taxa REAL dessa corretora)."""
    out = {}
    try:
        wf = ex.fetch_deposit_withdraw_fees(["USDT"])
        nets = ((wf.get("USDT") or {}).get("networks")) or {}
        for net, info in nets.items():
            fee = (info.get("withdraw") or {}).get("fee")
            if fee is None:
                continue
            key = _normalizar_rede(net)
            fee = float(fee)
            if key not in out or fee < out[key]:   # se colidir, fica a mais barata
                out[key] = fee
    except Exception:
        pass
    return out


def coletar_uma(cid, cred, bnb_burn=False):
    if cid in PRECISA_SENHA and not cred.get("senha"):
        return {"id": cid, "erro": "precisa passphrase"}
    try:
        ex = _ex(cid, cred)
        ex.load_markets()
        taker, maker, fonte = _trading_fee(ex)
        saque = _saque_usdt(ex)
        bnb = False
        if cid == "binance" and bnb_burn and taker is not None:
            taker = taker * 0.75
            maker = maker * 0.75 if maker is not None else maker
            bnb = True
        return {
            "id": cid, "ok": True,
            "taker_pct": (round(taker * 100, 4) if taker is not None else None),
            "maker_pct": (round(maker * 100, 4) if maker is not None else None),
            "bnb_aplicado": bnb, "saque_usdt": saque, "fonte": fonte,
        }
    except Exception as e:
        return {"id": cid, "erro": str(e)[:90]}


def snapshot(chaves=None, bnb_burn_map=None):
    ch = chaves if chaves is not None else _chaves()
    bmap = bnb_burn_map or {}
    conectadas = [cid for cid, c in ch.items()
                  if c.get("api_key") and cid != "carteira_polygon"]
    import concurrent.futures as cf
    corr = {}
    if conectadas:
        with cf.ThreadPoolExecutor(max_workers=min(6, len(conectadas))) as p:
            for r in p.map(lambda cid: coletar_uma(cid, ch[cid], bmap.get(cid, False)), conectadas):
                corr[r["id"]] = r
    return {"corretoras": corr, "n": len(conectadas),
            "n_ok": sum(1 for r in corr.values() if r.get("ok")),
            "ts": datetime.now(timezone.utc).isoformat(),
            "hora": datetime.now().strftime("%H:%M:%S")}


def escrever_atomico(caminho, obj):
    tmp = caminho + f".tmp{os.getpid()}"
    for _ in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1, default=str)
            os.replace(tmp, caminho); return
        except (PermissionError, OSError):
            time.sleep(0.12)


def coletar_e_gravar(chaves=None, bnb_burn_map=None):
    s = snapshot(chaves, bnb_burn_map)
    escrever_atomico(STATE, s)
    return s


def selftest():
    print("=== selftest taxas_corretora ===")
    ok = tot = 0
    def chk(n, c):
        nonlocal ok, tot; tot += 1
        print(f"  [{'OK' if c else 'FALHOU'}] {n}"); ok += (1 if c else 0)

    class Fake:
        """Simula a Bybit: o plural devolve FUTUROS, o singular devolve o SPOT da conta."""
        def __init__(self, plural=None, singular=None, mercado=None, spot=True):
            self._p, self._s, self._m = plural, singular, mercado
            self.markets = {"BTC/USDT": {"spot": spot, **(mercado or {})}}
        def market(self, p):
            return self.markets.get(p) or {}
        def fetch_trading_fees(self):
            if self._p is None: raise Exception("nao suportado")
            return self._p
        def fetch_trading_fee(self, p):
            if self._s is None: raise Exception("nao suportado")
            return self._s

    # o caso real: plural = futuros (0,02/0,055), singular = spot da conta (0,10/0,10)
    bybit = Fake(plural={"BTC/USDT": {"maker": 0.0002, "taker": 0.00055}},
                 singular={"maker": 0.001, "taker": 0.001},
                 mercado={"maker": 0.001, "taker": 0.001})
    tk, mk, fonte = _trading_fee(bybit)
    chk("nao usa a taxa de FUTUROS quando existe a spot da conta", tk == 0.001 and mk == 0.001)
    chk("e a fonte diz de onde veio", "fetch_trading_fee" in fonte)

    # a fonte AUTENTICADA manda: e a taxa DESTA conta, nao o default publico
    okx = Fake(singular={"maker": 0.001, "taker": 0.004},      # conta: 0,40%
               mercado={"maker": 0.001, "taker": 0.0015})       # publico: 0,15%
    tk2, _mk2, fonte2 = _trading_fee(okx)
    chk("conta MAIS CARA que o publico: usa a da conta (OKX 0,40%)", tk2 == 0.004)
    chk("e registra as fontes", "conta=" in fonte2)
    # e o inverso: conta com tier melhor NAO pode ser inflada pelo publico (caso Bitget)
    bitget = Fake(singular={"maker": 0.001, "taker": 0.001},    # conta: 0,10%
                  mercado={"maker": 0.002, "taker": 0.002})     # publico VIP0: 0,20%
    tk2b, mk2b, _f = _trading_fee(bitget)
    chk("conta MAIS BARATA que o publico: usa a da conta (Bitget 0,10%, nao 0,20%)",
        tk2b == 0.001 and mk2b == 0.001)
    # sem fonte autenticada, aí sim vale a regra pessimista
    so_publicas = Fake(mercado={"maker": 0.002, "taker": 0.002})
    so_publicas.markets = {"BTC/USDT": {"spot": True, "maker": 0.002, "taker": 0.002}}
    tk2c, _m, fonte2c = _trading_fee(so_publicas)
    chk("sem fonte autenticada, fica com a publica", tk2c == 0.002 and "market" in fonte2c)

    # sem singular (MEXC/KuCoin), cai no market
    mexc = Fake(mercado={"maker": 0.0, "taker": 0.0005})
    tk3, mk3, fonte3 = _trading_fee(mexc)
    chk("sem o singular, usa o market", tk3 == 0.0005 and fonte3 == "market")
    chk("maker ZERO e preservado (nao vira default)", mk3 == 0.0)

    # par de referencia que NAO e spot nao serve
    fut = Fake(singular={"maker": 0.0002, "taker": 0.00055},
               mercado={"maker": 0.0002, "taker": 0.00055}, spot=False)
    tk4, _m, fonte4 = _trading_fee(fut)
    chk("par nao-spot nao vira taxa de spot", tk4 is None and fonte4 == "indisponivel")

    # plural so entra se o par de referencia estiver nele
    so_plural = Fake(plural={"BTC/USDT": {"maker": 0.001, "taker": 0.001}})
    so_plural.markets = {"BTC/USDT": {"spot": True}}
    tk5, _m5, fonte5 = _trading_fee(so_plural)
    chk("plural vale quando traz o par spot de referencia",
        tk5 == 0.001 and fonte5 == "fetch_trading_fees")
    plural_sem_par = Fake(plural={"XYZ/USDT:USDT": {"maker": 0.0002, "taker": 0.00055}})
    plural_sem_par.markets = {"BTC/USDT": {"spot": True}}
    tk6, _m6, _f6 = _trading_fee(plural_sem_par)
    chk("plural SEM o par de referencia e ignorado (era o buraco da Bybit)", tk6 is None)

    chk("BTC/USDT e o par de referencia primario", _PARES_REF[0] == "BTC/USDT")
    print(f"\n=== {ok}/{tot} ===")
    return ok == tot


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)
    s = coletar_e_gravar()
    print(f"taxas vivas: {s['n_ok']}/{s['n']} corretoras lidas")
    for cid, r in s["corretoras"].items():
        if r.get("ok"):
            print(f"  {cid:12} taker {r['taker_pct']}% maker {r['maker_pct']}%"
                  f"{' (BNB)' if r['bnb_aplicado'] else ''} · saque USDT {r['saque_usdt']} [{r['fonte']}]")
        else:
            print(f"  {cid:12} ERRO: {r['erro']}")
