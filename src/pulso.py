# -*- coding: utf-8 -*-
"""PULSO — sinal de vida de cada componente, declarado por ele mesmo.

POR QUE ISTO EXISTE (04/08). O painel mostrava DOIS componentes offline e os dois estavam
perfeitamente vivos:

  · `alerta_spread` — está configurado com `intervalo_s: 6000` (100 min). O painel tinha o
    TTL cravado em 300s. O componente cumpria a cadência que o DONO pediu e era declarado
    morto por isso.
  · `monitor_brla`  — o painel media vida pela idade do `monitor_log.csv`. Só que aquele CSV
    é um log de OPORTUNIDADE: só ganha linha quando alguma moeda está abaixo do par. Passaram
    12h sem oportunidade, o arquivo não mudou, e "não achei nada" virou "morri".

Os dois erros são o mesmo erro: **medir vida por subproduto.** Um subproduto some quando o
trabalho não produz nada — que é justamente o estado normal de um vigia.

E o custo não é cosmético. Painel que grita lobo ensina o dono a ignorar o indicador; depois
disso, uma queda de verdade fica visualmente idêntica a um falso positivo. Um monitor em que
não se confia é pior que monitor nenhum, porque dá a sensação de cobertura.

A REGRA AQUI: quem sabe a cadência é o componente, não o painel. Ele bate o pulso a cada volta
do laço — achando coisa ou não — e **declara junto de quanto em quanto tempo bate**. O painel
só compara idade contra a cadência declarada, com folga. Ninguém precisa adivinhar.
"""
import os, sys, json, time
from datetime import datetime, timezone

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.dirname(AQUI)
PULSOS = os.path.join(RAIZ, "dados", "pulso")

FOLGA_PADRAO = 3.0        # 3 cadências sem bater = offline (1 perdida ainda é hipótese)
INTERVALO_PADRAO_S = 60.0


def _caminho(nome):
    return os.path.join(PULSOS, f"{''.join(c for c in str(nome) if c.isalnum() or c in '_-')}.json")


def bater(nome, intervalo_s=None, detalhe=None):
    """Bate o pulso. Chame a CADA volta do laço, tenha achado algo ou não.

    `intervalo_s` é a cadência real do componente — se ela vem de configuração
    (como em `alerta_spread`), passe o valor de configuração, não a constante do código.
    Nunca levanta exceção: um pulso que derruba o componente que ele deveria vigiar seria
    pior que não ter pulso."""
    # 🔴 O PULSO ALIMENTA A SENTINELA (23/08). A sentinela mata o componente que não completa
    # uma volta dentro do limite — e na primeira versão ela só recebia sinal quando a FUNÇÃO do
    # laço retornava. Como laço de componente não retorna nunca, ela matou o `autobot` saudável
    # 120s depois de subir: eu tinha construído exatamente o matador de inocentes que este
    # projeto já produziu duas vezes.
    # O encaixe certo estava pronto: todo componente já bate pulso a cada volta. Quem bate
    # pulso está andando, por definição — é o mesmo fato, e agora uma coisa alimenta a outra.
    try:
        import sentinela as _sent
        # 🔴 PROTEÇÃO UNIVERSAL, SEM TOCAR EM NENHUM COMPONENTE (23/08). Quatro componentes
        # ganharam a sentinela por edição; os outros dez também viram zumbi no log (saldos 173×,
        # usdt_arb 87×) e teriam de ser editados um a um — cada edição um risco.
        # Como TODOS já batem pulso, a primeira batida liga o vigia sozinha, com a cadência que
        # o próprio componente declara. Quem pulsa ganha a defesa de graça, e quem não pulsa
        # continua exatamente como estava.
        _sent.ligar_uma_vez(nome, intervalo_s or INTERVALO_PADRAO_S)
        _sent.volta_ok()
    except Exception:
        pass
    try:
        os.makedirs(PULSOS, exist_ok=True)
        agora = time.time()
        # CADÊNCIA MEDIDA, não só declarada (04/08). `intervalo_s` costuma ser o SLEEP, e o
        # período real é sleep + trabalho. O `monitor_brla` declara 120s e leva ~137s por volta
        # porque varre DEX e 6 CEX antes de dormir. Julgar pelo declarado reaproxima o limite
        # do normal e recria o alarme falso que este módulo existe para matar.
        # Guarda-se o MAIOR período já observado: o pico é que define o que é anormal.
        ant = ler(nome) or {}
        # 🔴 11/08 — O PERÍODO MEDIDO NÃO PODE ATRAVESSAR TROCA DE PROCESSO. O período é uma
        # medida DAQUELE processo rodando AQUELE código. Ao aposentar o motor antigo (que
        # levava 3.605s por volta, porque a volta era a posição inteira) e subir o novo (20s),
        # o arquivo continuou dizendo 3.605s: o substituto herdou a lentidão do antecessor e a
        # janela cega virou 3 HORAS — o motor poderia morrer de madrugada e o painel mostraria
        # ONLINE até de manhã. Processo novo começa a medir do zero; só o `intervalo_s` que ele
        # DECLARA vale desde a primeira batida.
        mesmo_processo = ant.get("pid") == os.getpid()
        medido = ant.get("periodo_medido_s") if mesmo_processo else None
        if ant.get("epoch") and mesmo_processo:
            delta = agora - float(ant["epoch"])
            if 0 < delta < 86400:
                medido = max(float(medido or 0), delta)
        d = {"nome": nome, "ts": datetime.now(timezone.utc).isoformat(),
             "epoch": agora, "pid": os.getpid(),
             "intervalo_s": float(intervalo_s) if intervalo_s else None,
             "periodo_medido_s": round(medido, 1) if medido else None}
        if detalhe is not None:
            d["detalhe"] = detalhe
        p = _caminho(nome)
        tmp = p + f".tmp{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def ler(nome):
    try:
        with open(_caminho(nome), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _pid_de_pe(pid):
    """Esse pid ainda é um python vivo? `None`/erro -> True (na dúvida, não acuso de morto).

    Confere o NOME do processo junto: o Windows reusa número de pid, e um pid reciclado já
    fez o cadeado de um motor achar que havia outro rodando (05/08, 5,6h fora do ar)."""
    if not pid:
        return True
    try:
        import psutil
        pr = psutil.Process(int(pid))
        return "python" in (pr.name() or "").lower()
    except Exception as e:
        if e.__class__.__name__ == "NoSuchProcess":
            return False
        return True          # psutil ausente ou sem permissão: não é prova de morte


def estado(nome, folga=FOLGA_PADRAO, agora=None):
    """Vivo ou não, e POR QUÊ — a explicação importa tanto quanto o veredito.

    Devolve `online: None` quando não há pulso nenhum: "não sei" não é "morto". Componente
    antigo que ainda não bate pulso cairia como offline para sempre, e o painel voltaria a
    mentir — só que na direção contrária."""
    p = ler(nome)
    if not p:
        return {"online": None, "idade_s": None, "intervalo_s": None,
                "motivo": "sem pulso — este componente ainda não bate (não é sinal de queda)"}
    agora = time.time() if agora is None else agora
    idade = agora - float(p.get("epoch") or 0)
    # o maior entre o que ele DIZ e o que ele FAZ — quem manda no que é anormal é o pior caso
    intervalo = max(float(p.get("intervalo_s") or INTERVALO_PADRAO_S),
                    float(p.get("periodo_medido_s") or 0))
    limite = intervalo * folga
    ok = idade <= limite
    # 🔴 11/08 — PULSO ÓRFÃO. O arquivo de pulso sobrevive ao processo. Quando aposentei o
    # motor antigo, o pulso dele ficou no disco dizendo "BTC bingx→bybit abortado" e o painel
    # leu aquilo como estado atual. Enquanto a cadência declarada for longa (aquele motor
    # declarava 3600s), um pulso de processo MORTO passa por vivo por horas.
    # O arquivo já guarda o pid: se aquele pid não existe mais, isto é um retrato, não um sinal
    # de vida. (Windows recicla número de PID — por isso confere também o nome do processo.)
    if ok and not _pid_de_pe(p.get("pid")):
        ok = False
        return {"online": False, "idade_s": round(idade, 1), "intervalo_s": intervalo,
                "limite_s": round(limite, 1), "pid": p.get("pid"), "detalhe": p.get("detalhe"),
                "motivo": f"pulso órfão: o processo {p.get('pid')} não existe mais — "
                          f"este arquivo é o retrato de quem já morreu, não sinal de vida"}
    return {
        "online": ok, "idade_s": round(idade, 1), "intervalo_s": intervalo,
        "limite_s": round(limite, 1), "pid": p.get("pid"), "detalhe": p.get("detalhe"),
        "motivo": (f"bateu há {idade:.0f}s · cadência {intervalo:.0f}s" if ok else
                   f"sem bater há {idade:.0f}s — mais que {folga:g}× a cadência de "
                   f"{intervalo:.0f}s que ele mesmo declara"),
    }


def selftest():
    global PULSOS
    print("=== selftest pulso ===")
    ok = tot = 0

    def _c(n, c):
        nonlocal ok, tot
        tot += 1
        print(f"  [{'OK' if c else 'FALHOU'}] {n}")
        ok += (1 if c else 0)
    # PULSO ÓRFÃO — o defeito que fez o painel mostrar o motor aposentado como se fosse o atual
    _c("o próprio processo conta como de pé", _pid_de_pe(os.getpid()))
    import tempfile as _tf0
    _a0 = PULSOS
    PULSOS = _tf0.mkdtemp()
    try:
        # herança de cadência entre processos: o motor novo herdava 3.605s do aposentado
        bater("zz_heranca", intervalo_s=20.0)
        _d = ler("zz_heranca"); _d["periodo_medido_s"] = 3605.0; _d["pid"] = 99999998
        with open(_caminho("zz_heranca"), "w", encoding="utf-8") as _f:
            json.dump(_d, _f)
        bater("zz_heranca", intervalo_s=20.0)          # processo NOVO batendo
        _c("processo novo NÃO herda o período medido do anterior (3.605s virava janela de 3h)",
           ler("zz_heranca").get("periodo_medido_s") in (None, 0))
        _c("e a cadência que vale é a que ele declara",
           estado("zz_heranca")["intervalo_s"] == 20.0)
    finally:
        PULSOS = _a0
    _c("pid inexistente (99999999) não está de pé", not _pid_de_pe(99999999))
    _c("sem pid, não acuso de morto (pulso antigo não tinha o campo)", _pid_de_pe(None))
    import tempfile as _tf
    _antigo = PULSOS
    PULSOS = _tf.mkdtemp()
    try:
        bater("fantasma", intervalo_s=3600.0)
        _p = ler("fantasma"); _p["pid"] = 99999999
        with open(_caminho("fantasma"), "w", encoding="utf-8") as _f:
            json.dump(_p, _f)
        _e = estado("fantasma")
        _c("pulso recente de processo MORTO é offline, não online", _e["online"] is False)
        _c("e o motivo diz que é órfão", "órfão" in _e["motivo"])
        _p["pid"] = os.getpid()
        with open(_caminho("fantasma"), "w", encoding="utf-8") as _f:
            json.dump(_p, _f)
        _c("mesmo pulso com pid vivo volta a ser online", estado("fantasma")["online"] is True)
    finally:
        PULSOS = _antigo

    def chk(n, c):
        nonlocal ok, tot
        tot += 1
        print(f"  [{'OK' if c else 'FALHOU'}] {n}")
        ok += (1 if c else 0)

    NOME = "_teste_pulso"
    alvo = _caminho(NOME)
    try:
        chk("sem pulso, o veredito é 'não sei' — NUNCA 'morto'",
            estado(NOME)["online"] is None)

        chk("bate o pulso", bater(NOME, intervalo_s=60) is True)
        e = estado(NOME)
        chk("recém-batido está online", e["online"] is True)
        chk("e guarda a cadência declarada", e["intervalo_s"] == 60)
        chk("o motivo explica, não só classifica", "cadência" in e["motivo"])

        agora = time.time()
        # ESTE É O CASO DO alerta_spread: cadência de 6000s, painel julgava com 300s.
        bater(NOME, intervalo_s=6000)
        e_lento = estado(NOME, agora=agora + 1200)     # 20 min depois
        chk("componente LENTO (6000s) continua online 20 min depois — o caso do alerta_spread",
            e_lento["online"] is True)
        chk("com TTL fixo de 300s ele seria declarado morto (o bug que isto corrige)",
            1200 > 300)

        e_morto = estado(NOME, agora=agora + 6000 * 3 + 10)
        chk("passadas 3 cadências sem bater, aí sim é offline", e_morto["online"] is False)
        chk("e o motivo cita a cadência que ELE declara", "6000" in e_morto["motivo"])

        # uma cadência perdida ainda não é queda — vigia pisca, rede engasga
        e_1x = estado(NOME, agora=agora + 6000 + 10)
        chk("UMA cadência perdida não derruba (folga de 3×)", e_1x["online"] is True)

        # sem cadência declarada, usa o padrão em vez de virar divisão por zero
        bater(NOME)
        chk("sem cadência declarada, assume o padrão",
            estado(NOME)["intervalo_s"] == INTERVALO_PADRAO_S)

        bater(NOME, intervalo_s=30, detalhe={"achou": 0})
        chk("o detalhe do componente viaja junto (0 achados NÃO é sinal de morte)",
            estado(NOME)["detalhe"] == {"achou": 0})

        chk("nome com caminho não escapa da pasta de pulsos",
            os.path.dirname(os.path.abspath(_caminho("../../etc/x")))
            == os.path.abspath(PULSOS))

        # CADÊNCIA MEDIDA: o caso do monitor_brla, que declara 120s e leva ~137s por volta.
        try: os.remove(alvo)
        except OSError: pass
        bater(NOME, intervalo_s=120)
        time.sleep(0.35)
        bater(NOME, intervalo_s=120)              # 2ª batida: agora há período observado
        pm = (ler(NOME) or {}).get("periodo_medido_s")
        chk("o pulso MEDE o período real entre batidas", pm is not None and pm >= 0.3)
        _e = estado(NOME)
        chk("e o limite usa o MAIOR entre declarado e medido",
            _e["intervalo_s"] == max(120.0, pm))
        # com trabalho MAIS LENTO que o sleep declarado, o limite acompanha em vez de acusar
        bater(NOME, intervalo_s=1)
        time.sleep(0.4)
        bater(NOME, intervalo_s=1)
        _lento = estado(NOME, agora=time.time() + 1.0)
        chk("componente mais lento que o sleep que declara NÃO cai como offline",
            _lento["online"] is True)
    finally:
        try: os.remove(alvo)
        except OSError: pass
        try: os.remove(_caminho("../../etc/x"))
        except OSError: pass

    print(f"\n=== {ok}/{tot} ===")
    return ok == tot


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)
    # sem argumento: mostra o pulso de todo mundo
    if not os.path.isdir(PULSOS):
        print("nenhum pulso ainda — os componentes precisam chamar pulso.bater()")
        sys.exit(0)
    nomes = sorted(f[:-5] for f in os.listdir(PULSOS) if f.endswith(".json"))
    print(f"{'componente':20s} {'estado':9s} {'idade':>9s} {'cadência':>10s}   motivo")
    print("-" * 96)
    for n in nomes:
        e = estado(n)
        mark = {True: "ONLINE", False: "OFFLINE", None: "SEM PULSO"}[e["online"]]
        print(f"{n:20s} {mark:9s} {(str(e['idade_s']) + 's'):>9s} "
              f"{(str(e['intervalo_s']) + 's' if e['intervalo_s'] else '-'):>10s}   {e['motivo']}")


def trabalhando(nome, fase="", intervalo_s=60.0, _ultimo={}):
    """Batida DURANTE um trabalho longo. -> True se bateu agora.

    🔴 POR QUE ISTO EXISTE (19/08). Varredura lenta (`pontes` leva minutos, `inversa` mais de
    70s) so batia pulso ao TERMINAR a volta. Entre uma volta e outra o componente ficava mudo
    e o painel dizia "sem prova de vida — so o PID": exatamente a cara de um motor morto.
    O painel levantou a duvida: por que ha motores offline? Nao havia — havia motor calado.

    Bater no meio do trabalho nao e afrouxar a prova — e a prova certa para quem demora: o
    componente diz "estou na fase X", e quem le sabe que ele progride. Tem passo minimo para
    nao virar escrita a cada iteracao."""
    import time as _t
    agora = _t.time()
    ult = _ultimo.get(nome, 0.0)
    if agora - ult < max(5.0, float(intervalo_s) / 4.0):
        return False
    _ultimo[nome] = agora
    try:
        bater(nome, intervalo_s=float(intervalo_s), detalhe={"fase": fase or "trabalhando"})
        return True
    except Exception:
        return False
