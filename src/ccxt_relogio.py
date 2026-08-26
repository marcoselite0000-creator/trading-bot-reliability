# -*- coding: utf-8 -*-
"""
ARBX RELOGIO — corrige o desvio de relogio da maquina nas chamadas ASSINADAS do ccxt.

PROBLEMA (achado 22/07): o relogio desta maquina estava ~7,6s ATRASADO. Toda requisicao
assinada carrega um timestamp; a corretora rejeita se ele estiver fora da janela dela:
  MEXC   -> "Timestamp for this request is outside of the recvWindow" (janela 5s)
  Bybit  -> "invalid request, please check your server timestamp"
  KuCoin -> "Invalid KC-API-TIMESTAMP"
Parecia key invalida, mas a key estava certa — era o relogio.

SOLUCAO: perguntamos a hora do SERVIDOR da corretora e passamos a assinar com ela.
O ccxt usa self.nonce() como timestamp de TODA chamada assinada, entao trocar o nonce
corrige tudo de uma vez, em qualquer corretora. Cacheado por corretora (TTL 5min) p/ nao
gastar uma chamada extra a cada uso.

Isso NAO mexe no relogio do Windows — e so no nosso cliente. (Vale sincronizar o
relogio do sistema tambem: Configuracoes > Hora e idioma > "Sincronizar agora".)
"""
import time

_CACHE = {}          # cid -> (diff_ms, ts_medido)
_TTL_S = 300
LIMITE_AVISO_MS = 1000


def desvio(ex, cid=None, forcar=False):
    """Diferenca (servidor - local) em ms. Usa cache por corretora."""
    cid = cid or getattr(ex, "id", "?")
    agora = time.time()
    c = _CACHE.get(cid)
    if c and not forcar and agora - c[1] < _TTL_S:
        return c[0]
    try:
        d = int(ex.fetch_time() - ex.milliseconds())
    except Exception:
        return (c[0] if c else 0)
    _CACHE[cid] = (d, agora)
    return d


def sincronizar(ex, cid=None):
    """Faz o ccxt assinar com a hora do servidor. Retorna o desvio aplicado (ms).
    Seguro: se a corretora nao responder a hora, deixa como estava."""
    cid = cid or getattr(ex, "id", "?")
    try:
        d = desvio(ex, cid)
        if not isinstance(getattr(ex, "options", None), dict):
            ex.options = {}
        ex.options["recvWindow"] = max(int(ex.options.get("recvWindow") or 0), 60000)
        if abs(d) >= LIMITE_AVISO_MS:
            ex.options["adjustForTimeDifference"] = True
            ex.options["timeDifference"] = d
            ex.nonce = lambda: ex.milliseconds() + d      # <- vale p/ TODA chamada assinada
        return d
    except Exception:
        return 0


def selftest():
    print("=== selftest ccxt_relogio (mock, sem rede) ===")
    ok = tot = 0
    def chk(n, c):
        nonlocal ok, tot; tot += 1
        print(f"  [{'OK' if c else 'FALHOU'}] {n}"); ok += (1 if c else 0)

    class FakeEx:
        id = "fake"
        def __init__(self, atraso_ms):
            self.options = {}
            self._atraso = atraso_ms
            self.chamadas = 0
        def milliseconds(self):
            return 1_000_000
        def fetch_time(self):
            self.chamadas += 1
            return 1_000_000 + self._atraso

    _CACHE.clear()
    ex = FakeEx(7650)                       # servidor 7,65s a frente (nosso caso real)
    d = sincronizar(ex, "fake")
    chk("mede o desvio certo (+7650ms)", d == 7650)
    chk("nonce passa a somar o desvio", ex.nonce() == 1_000_000 + 7650)
    chk("recvWindow ampliado p/ 60s", ex.options.get("recvWindow") == 60000)
    chk("marca adjustForTimeDifference", ex.options.get("adjustForTimeDifference") is True)
    n0 = ex.chamadas
    sincronizar(ex, "fake")                 # 2a vez: tem que vir do cache
    chk("cache evita nova chamada de hora", ex.chamadas == n0)

    _CACHE.clear()
    ex2 = FakeEx(120)                       # desvio pequeno: nao precisa mexer no nonce
    sincronizar(ex2, "fake2")
    chk("desvio pequeno nao troca o nonce", not hasattr(ex2, "nonce") or ex2.nonce() == 1_000_000)

    _CACHE.clear()
    class ExRuim(FakeEx):
        def fetch_time(self):
            raise RuntimeError("sem rede")
    ex3 = ExRuim(0)
    chk("corretora sem fetch_time nao quebra", sincronizar(ex3, "fake3") == 0)
    print(f"\n=== {ok}/{tot} ===")
    return ok == tot


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)
    print(__doc__)
