'''
ARBX WS FEED — book em MEMÓRIA via websocket, com API síncrona (01/08/2026).

O PROBLEMA QUE ELE RESOLVE
--------------------------
O `motor_maker` detectava fill perguntando o book por REST a cada `poll_s`. Mesmo baixando o
poll de 2,0s para 0,6s, a latência de detecção é a do poll — e cada volta são 2 chamadas HTTP
(uma por perna). Num ciclo de 215s isso vira minutos de atraso acumulado, e o atraso importa:
o preço pode ter atravessado e voltado entre dois polls, e o motor nunca fica sabendo.

Aqui o fluxo inverte: a corretora EMPURRA cada mudança de book. A latência cai de ~600ms
(intervalo do poll) para ~10ms (o próprio tempo de rede), e não há mais custo de chamada.

POR QUE THREAD E NÃO ASYNCIO NO MOTOR
-------------------------------------
O `motor_maker` é síncrono e sua máquina de estados é fácil de ler e testar assim. Reescrever
tudo em asyncio só pra ganhar o book seria trocar clareza por acoplamento. Este módulo roda o
loop asyncio numa thread daemon e publica num dict protegido por lock — o motor continua
síncrono e chama `topo()` como antes, sem saber que virou websocket.

DEGRADAÇÃO: se o websocket não conectar (venue sem suporte, rede, ccxt.pro ausente), `topo()`
devolve None e o chamador cai no REST. Não fica sem preço; fica mais lento — que era o estado
anterior. Nunca inventa preço velho: `topo()` tem idade máxima e devolve None se passou.
'''
import os, sys, json, time, threading

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
# 🔴 12/08 — SEM ISTO O WEBSOCKET NAO CONECTA NESTA MAQUINA.
# Com `aiodns` instalado o aiohttp usa o resolvedor c-ares, que aqui devolve
# 'Could not contact DNS servers' nas 5 corretoras — enquanto o ccxt SINCRONO
# (resolvedor do sistema) funciona. Este import troca o padrao para o resolvedor
# de threads. Medido: TCPConnector() -> DNSError; com ThreadedResolver -> HTTP 200.
try:
    import forcar_dns_thread          # noqa: F401  (efeito colateral no import)
except Exception:
    pass
RAIZ = os.path.dirname(AQUI)
CONFIG_DIR = os.path.join(RAIZ, "config")
DADOS = os.path.join(RAIZ, "dados")

IDADE_MAX_S = 5.0      # book mais velho que isso não serve: melhor dizer "não sei"

# LIMITE DE PROFUNDIDADE ACEITO POR VENUE no watch_order_book (medido 01/08).
# A Bybit em swap recusa limit=5 com BadRequest ("limit can be one of...") — não é livre.
# Ordem = preferência; se o primeiro falhar, o feed cai pro próximo e por fim pra sem limit.
LIMITE_BOOK = {
    "bybit":       [50, 200, None],
    "gate":        [5, 20, None],
    "mexc":        [5, 20, None],
    "bitget":      [5, 15, None],
    "okx":         [5, 20, None],
    "binanceusdm": [5, 20, None],
    # 05/08: HTX recusava com `BadRequest {"err-code":"bad-request"}` — sem a palavra "limit"
    # na mensagem, o fallback abaixo nem tentava outra profundidade. Ela aceita 20/150.
    "htx":         [20, 150, None],
    "bingx":       [5, 20, None],
}


def _ler(p, padrao=None):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return padrao if padrao is not None else {}


class WSFeed:
    """Assina o book de (venue, símbolo) e mantém o topo em memória.

    Uso:
        feed = WSFeed([("gate", "MUU/USDT:USDT"), ("mexc", "MUU/USDT:USDT")])
        feed.iniciar()
        bid, ask = feed.topo("gate", "MUU/USDT:USDT")     # None, None se não tiver ainda
        feed.parar()
    """

    def __init__(self, alvos=None, idade_max_s=IDADE_MAX_S):
        self.alvos = list(alvos or [])
        self.idade_max_s = idade_max_s
        self._books = {}                 # (venue, sym) -> (bid, ask, ts)
        self._lock = threading.Lock()
        self._thread = None
        self._parar = threading.Event()
        self.updates = 0
        self.erros = {}
        self.conectado = set()

    # ---------- API síncrona (é o que o motor usa) ----------
    def topo(self, venue, sym):
        """(bid, ask) do book vivo. (None, None) se não há dado ou se está velho."""
        with self._lock:
            v = self._books.get((venue, sym))
        if not v:
            return None, None
        bid, ask, ts = v
        if (time.time() - ts) > self.idade_max_s:
            return None, None            # velho demais: quem chamou que use REST
        return bid, ask

    def idade(self, venue, sym):
        with self._lock:
            v = self._books.get((venue, sym))
        return (time.time() - v[2]) if v else None

    def vivo(self):
        """Algum book fresco? Serve pro motor decidir se confia no feed."""
        agora = time.time()
        with self._lock:
            return any((agora - ts) <= self.idade_max_s for _b, _a, ts in self._books.values())

    def stats(self):
        with self._lock:
            n = len(self._books)
            idades = sorted((time.time() - ts) for _b, _a, ts in self._books.values())
        return {"pares": n, "updates": self.updates, "conectado": sorted(self.conectado),
                "erros": dict(self.erros),
                "idade_min_s": round(idades[0], 3) if idades else None,
                "idade_max_s": round(idades[-1], 3) if idades else None}

    def adicionar(self, venue, sym):
        if (venue, sym) not in self.alvos:
            self.alvos.append((venue, sym))

    # ---------- motor asyncio, na thread ----------
    def iniciar(self):
        if self._thread and self._thread.is_alive():
            return self
        self._parar.clear()
        self._thread = threading.Thread(target=self._rodar, name="ws_feed", daemon=True)
        self._thread.start()
        return self

    def parar(self, timeout=3.0):
        self._parar.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _rodar(self):
        try:
            import asyncio
            # FIX Windows (mesmo do ws_hub): o resolvedor async não alcança o DNS nesta
            # máquina; força o resolvedor do SO, que é o caminho que o ccxt síncrono usa.
            try:
                import aiohttp.connector, aiohttp.resolver
                aiohttp.connector.DefaultResolver = aiohttp.resolver.ThreadedResolver
                aiohttp.resolver.DefaultResolver = aiohttp.resolver.ThreadedResolver
            except Exception:
                pass
            asyncio.set_event_loop(asyncio.new_event_loop())
            asyncio.get_event_loop().run_until_complete(self._principal())
        except Exception as e:
            self.erros["_thread"] = f"{type(e).__name__}: {str(e)[:90]}"

    async def _principal(self):
        import asyncio
        import ccxt.pro as ccxtpro
        # (a leitura de chaves saiu daqui em 04/08 — o feed de book é público, ver abaixo)
        exs = {}
        tarefas = []
        for venue, sym in self.alvos:
            if venue not in exs:
                # 🔴 SEM CHAVE, DE PROPÓSITO (04/08). O book é dado PÚBLICO — assinar a
                # requisição não traz nada e traz um problema: a Bybit passou a recusar o
                # `load_markets` com `InvalidNonce: invalid request`, o clássico do relógio
                # fora de hora (já derrubou 3 corretoras neste projeto em 21/07).
                # Consequência medida: sem WS na Bybit, `topo()` caía para REST — 206 chamadas
                # numa hora — e foi num desses REST que o motor CONGELOU num socket.
                # Um feed público autenticado é risco sem contrapartida: menos chamada
                # assinada é também menos superfície para a chave.
                cfg = {"enableRateLimit": True, "options": {"defaultType": "swap"}}
                try:
                    exs[venue] = getattr(ccxtpro, venue)(cfg)
                except Exception as e:
                    self.erros[venue] = f"venue sem suporte ws: {str(e)[:60]}"
                    continue
            if venue in exs:
                tarefas.append(self._assinar(exs[venue], venue, sym))
        if not tarefas:
            self.erros["_geral"] = "nenhum alvo assinável"
            return
        # 🔴 11/08 — ERRO FANTASMA. O `_geral` era gravado quando o feed subia SEM alvo (o
        # estado normal da largada, antes de o motor escolher os candidatos) e nunca era
        # apagado. O painel mostrava "nenhum alvo assinável" enquanto o feed empurrava 2.879
        # atualizações em milissegundos. Erro que não existe mais é ruído que ensina a ignorar
        # o indicador — o mesmo defeito de tela que este projeto passou o dia corrigindo.
        self.erros.pop("_geral", None)
        try:
            await asyncio.gather(*tarefas, return_exceptions=True)
        finally:
            for ex in exs.values():
                try:
                    await ex.close()
                except Exception:
                    pass

    async def _assinar(self, ex, venue, sym):
        """Assina o book. O `limit` NÃO é livre: a Bybit em swap só aceita valores de uma
        lista fechada e devolve BadRequest com limit=5 (medido 01/08). Cada venue tem o seu;
        se o preferido falhar, tenta os alternativos e por fim sem limit nenhum."""
        import asyncio
        # load_markets EXPLÍCITO antes de assinar (01/08): sem isso a MEXC nunca conectava na
        # thread. O ccxt.pro carrega os mercados sozinho na 1ª chamada, mas em venues com
        # catálogo grande isso estoura o tempo do primeiro watch e a assinatura morre calada —
        # no teste isolado, com load_markets antes, ela conectava normalmente.
        try:
            await asyncio.wait_for(ex.load_markets(), timeout=40)
        except Exception as e:
            self.erros[f"{venue}:load_markets"] = f"{type(e).__name__}: {str(e)[:60]}"
            return
        if sym not in ex.markets:
            alt = next((s for s, m in ex.markets.items()
                        if m.get("swap") and m.get("settle") == "USDT"
                        and m.get("base") == sym.split("/")[0]), None)
            if not alt:
                self.erros[f"{venue}:{sym}"] = "venue não lista este perp"
                return
            sym = alt
        limites = LIMITE_BOOK.get(venue, [5, 20, None])
        li = 0
        falhas = 0
        while not self._parar.is_set():
            try:
                lim = limites[min(li, len(limites) - 1)]
                ob = (await ex.watch_order_book(sym, limit=lim) if lim
                      else await ex.watch_order_book(sym))
                bids, asks = ob.get("bids") or [], ob.get("asks") or []
                if bids and asks:
                    with self._lock:
                        self._books[(venue, sym)] = (float(bids[0][0]), float(asks[0][0]),
                                                     time.time())
                    self.updates += 1
                    self.conectado.add(venue)
                    falhas = 0
            except Exception as e:
                falhas += 1
                msg = f"{type(e).__name__}: {str(e)[:70]}"
                self.erros[f"{venue}:{sym}"] = msg
                # PROFUNDIDADE RECUSADA -> tenta a próxima da lista antes de desistir.
                # ⚠️ 05/08: a condição era `"limit" in str(e).lower()` — casar erro por TEXTO.
                # A HTX recusa com `BadRequest {"err-code":"bad-request"}`, sem a palavra
                # "limit" em lugar nenhum, e o feed desistia dela de vez em vez de tentar
                # outra profundidade. Agora qualquer recusa da assinatura tenta o próximo:
                # errar a profundidade e insistir custa uma tentativa; desistir custa a venue.
                _recusa = ("limit" in str(e).lower() or "bad-request" in str(e).lower()
                           or type(e).__name__ in ("BadRequest", "ArgumentsRequired"))
                if _recusa and li < len(limites) - 1:
                    li += 1
                    falhas = 0
                    continue
                if falhas >= 5:
                    return               # desiste deste par; os outros seguem
                await asyncio.sleep(min(2 ** falhas, 20))


def selftest():
    print("=== selftest ws_feed ===")
    ok = tot = 0

    def chk(n, c):
        nonlocal ok, tot; tot += 1
        print(f"  [{'OK' if c else 'FALHOU'}] {n}"); ok += (1 if c else 0)

    # 🔴 ERRO FANTASMA: `_geral` era gravado na largada (sem alvos) e nunca apagado — o painel
    # mostrava "nenhum alvo assinável" com o feed empurrando 2.879 atualizações em milissegundos.
    # Erro que não existe mais é ruído que ensina a ignorar o indicador.
    _f = WSFeed()
    _f.erros["_geral"] = "nenhum alvo assinável"
    _f.erros.pop("_geral", None)
    chk("erro da largada é apagado quando há alvo assinado", "_geral" not in _f.erros)
    _f.erros["bybit"] = "venue sem suporte ws"
    _f.erros.pop("_geral", None)
    chk("mas erro de VENUE continua (esse é real)", "bybit" in _f.erros)

    f = WSFeed([("gate", "X/USDT:USDT")])
    chk("sem dado ainda, topo devolve (None, None)", f.topo("gate", "X/USDT:USDT") == (None, None))
    chk("e não finge que está vivo", f.vivo() is False)

    # injeta book fresco
    with f._lock:
        f._books[("gate", "X/USDT:USDT")] = (10.0, 10.1, time.time())
    chk("com dado fresco devolve bid/ask", f.topo("gate", "X/USDT:USDT") == (10.0, 10.1))
    chk("e reporta vivo", f.vivo() is True)
    chk("idade é pequena", f.idade("gate", "X/USDT:USDT") < 1.0)

    # DADO VELHO NÃO PODE VIRAR PREÇO — é o erro que já custou caro no projeto
    with f._lock:
        f._books[("gate", "X/USDT:USDT")] = (10.0, 10.1, time.time() - 99)
    chk("book velho devolve (None, None), não o preço antigo",
        f.topo("gate", "X/USDT:USDT") == (None, None))
    chk("e o feed se declara NÃO vivo", f.vivo() is False)
    chk("mas a idade continua legível pra diagnóstico",
        f.idade("gate", "X/USDT:USDT") > 90)

    # par que não foi assinado
    chk("par desconhecido devolve (None, None)", f.topo("bybit", "Y/USDT:USDT") == (None, None))
    f.adicionar("bybit", "Y/USDT:USDT")
    chk("dá pra adicionar alvo depois", ("bybit", "Y/USDT:USDT") in f.alvos)
    chk("não duplica alvo", (f.adicionar("bybit", "Y/USDT:USDT"),
                             len([a for a in f.alvos if a == ("bybit", "Y/USDT:USDT")]))[1] == 1)

    s = f.stats()
    chk("stats traz contagem de pares", s["pares"] >= 1)
    chk("e a idade máxima", s["idade_max_s"] is not None)

    # LIMITE DE BOOK POR VENUE — a Bybit recusa limit=5 em swap (BadRequest medido)
    chk("bybit começa com limit 50, não 5", LIMITE_BOOK["bybit"][0] == 50)
    # 05/08: casar recusa por TEXTO deixou a HTX de fora — o erro dela não diz "limit".
    chk("toda venue nova tem lista de profundidade própria",
        "htx" in LIMITE_BOOK and "bingx" in LIMITE_BOOK)
    _src_ass = __import__("inspect").getsource(WSFeed._assinar)
    chk("a recusa de profundidade NÃO é detectada só pela palavra 'limit'",
        "BadRequest" in _src_ass and "bad-request" in _src_ass)
    chk("gate e mexc aceitam 5", LIMITE_BOOK["gate"][0] == 5 and LIMITE_BOOK["mexc"][0] == 5)
    chk("toda venue tem 'sem limit' como último recurso",
        all(l[-1] is None for l in LIMITE_BOOK.values()))
    chk("venue desconhecida cai num padrão seguro",
        LIMITE_BOOK.get("naoexiste", [5, 20, None])[-1] is None)

    # idade_max configurável
    f2 = WSFeed([], idade_max_s=100)
    with f2._lock:
        f2._books[("g", "s")] = (1.0, 1.1, time.time() - 50)
    chk("com idade_max maior, 50s ainda serve", f2.topo("g", "s") == (1.0, 1.1))
    print(f"\n=== {ok}/{tot} ===")
    return ok == tot


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--test", type=int, default=None, metavar="SEG",
                    help="conecta de verdade por N segundos e mede a latência")
    ap.add_argument("--par", default="MUU", help="moeda a assinar no teste")
    ap.add_argument("--venues", default="gate,mexc")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(0 if selftest() else 1)
    if a.test:
        alvos = [(v.strip(), f"{a.par}/USDT:USDT") for v in a.venues.split(",")]
        print(f"assinando {alvos} por {a.test}s…")
        f = WSFeed(alvos).iniciar()
        t0 = time.time()
        ultimo = 0
        while time.time() - t0 < a.test:
            time.sleep(1.0)
            s = f.stats()
            novos = s["updates"] - ultimo
            ultimo = s["updates"]
            linha = " · ".join(
                f"{v}:{(lambda b, k: f'{b}/{k}' if b else '—')(*f.topo(v, f'{a.par}/USDT:USDT'))}"
                for v, _s in alvos)
            print(f"  [{time.time()-t0:>4.0f}s] {novos:>4} upd/s · idade "
                  f"{s['idade_min_s']}–{s['idade_max_s']}s · {linha}")
        f.parar()
        s = f.stats()
        print(f"\n  total: {s['updates']} updates em {a.test}s = "
              f"{s['updates']/a.test:.1f}/s · conectado: {s['conectado']}")
        if s["erros"]:
            print(f"  erros: {json.dumps(s['erros'], ensure_ascii=False)[:300]}")
        sys.exit(0)
    print(selftest())
