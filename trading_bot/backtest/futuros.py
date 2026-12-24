"""Backtest de minicontratos da B3 (WIN/WDO) em regime de day trade.

Por que não reaproveitar o motor spot:

1. **Preço é ponto, não porcentagem.** No WIN o stop natural é "150
   pontos", não "1%". Converter para porcentagem a cada candle introduz
   uma distorção que muda com o nível do índice.
2. **Custo é fixo por contrato, não proporcional.** Emolumento e
   deslizamento valem alguns reais por contrato, indiferentes ao tamanho
   da conta. Em porcentagem isso vira um número diferente a cada dia.
3. **Vender é simétrico.** Futuro não tem aluguel: vender é tão barato
   quanto comprar. O viés long-only do spot não se aplica.
4. **Day trade fecha no fim do pregão.** Posição não atravessa a noite, e
   o gap de abertura nunca entra na conta. Sem isso o backtest captura
   lucros que a regra do operador proíbe.

Mantém as travas que o projeto já aprendeu a exigir: decisão no candle
FECHADO, entrada na abertura do candle seguinte, stop com prioridade
sobre o alvo quando os dois caberiam no mesmo candle, e referência de
entradas aleatórias para comparação.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import time as dtime
from typing import Any, ClassVar, Optional

import numpy as np
import pandas as pd

from ..core import indicators
from ..core.models import Direction
from ..core.strategies import get_strategy
from ..core.strategies.base import Strategy
from .spot import p_binomial_cauda

logger = logging.getLogger(__name__)


def breakeven_pontos(stop: float, alvo: float, custo: float) -> float:
    """Acerto necessário para empatar, em %, dado stop/alvo/custo em pontos.

    O custo entra DOS DOIS LADOS: encolhe o ganho e aumenta a perda. É o
    mesmo raciocínio do motor spot — ignorar isso é a armadilha que faz
    uma estratégia perdedora parecer vencedora no papel.
    """
    ganho = max(alvo - custo, 0.0)
    perda = stop + custo
    if ganho <= 0:
        return 100.0
    payoff = ganho / perda
    return 100.0 / (1.0 + payoff)


@dataclass(slots=True)
class TradeFuturos:
    entrada_em: Any
    saida_em: Any
    direcao: str              # "COMPRA" ou "VENDA"
    preco_entrada: float
    preco_saida: float
    contratos: int
    motivo: str               # "alvo", "stop", "fim do pregão", "saída da estratégia", "tempo"
    pontos_brutos: float
    custo_reais: float
    resultado_reais: float
    barras: int


@dataclass(slots=True)
class ResultadoFuturos:
    estrategia: str
    simbolo: str
    valor_ponto: float
    stop_pontos: float
    alvo_pontos: float
    custo_pontos: float
    contratos: int
    capital_inicial: float
    candles_testados: int = 0
    trades: list[TradeFuturos] = field(default_factory=list)
    curva: list[float] = field(default_factory=list)

    # ClassVar, não campo: sem isso o dataclass os transforma em
    # parâmetros do construtor e eles somem como constantes.
    ALPHA: ClassVar[float] = 0.05
    N_COMPARACOES: ClassVar[int] = 6   # 5 estratégias + WPR; tudo conta

    @property
    def total(self) -> int:
        return len(self.trades)

    @property
    def vitorias(self) -> int:
        return sum(1 for t in self.trades if t.resultado_reais > 0)

    @property
    def derrotas(self) -> int:
        return sum(1 for t in self.trades if t.resultado_reais < 0)

    @property
    def acerto(self) -> float:
        n = self.vitorias + self.derrotas
        return self.vitorias / n * 100.0 if n else 0.0

    @property
    def lucro_reais(self) -> float:
        return sum(t.resultado_reais for t in self.trades)

    @property
    def custo_total(self) -> float:
        return sum(t.custo_reais for t in self.trades)

    @property
    def payoff(self) -> float:
        g = [t.resultado_reais for t in self.trades if t.resultado_reais > 0]
        p = [abs(t.resultado_reais) for t in self.trades if t.resultado_reais < 0]
        if not g or not p:
            return 0.0
        return (sum(g) / len(g)) / (sum(p) / len(p))

    @property
    def breakeven(self) -> float:
        """Equilíbrio pelo payoff OBSERVADO, não pelo nominal.

        A lição custou caro: quando a estratégia fecha pela própria regra,
        o ganho médio deixa de ser o alvo, e usar o equilíbrio nominal faz
        o relatório anunciar margem positiva para quem perdeu dinheiro.
        """
        r = self.payoff
        return 100.0 / (1.0 + r) if r > 0 else 100.0

    @property
    def saidas_por_sinal(self) -> int:
        return sum(1 for t in self.trades if t.motivo == "saída da estratégia")

    @property
    def rebaixamento_pct(self) -> float:
        if not self.curva:
            return 0.0
        pico, maior = self.curva[0], 0.0
        for v in self.curva:
            pico = max(pico, v)
            if pico > 0:
                maior = max(maior, (pico - v) / pico * 100.0)
        return maior

    @property
    def p_valor(self) -> float:
        n = self.vitorias + self.derrotas
        if n == 0:
            return 1.0
        return p_binomial_cauda(self.vitorias, n, self.breakeven / 100.0)

    @property
    def exposicao_pct(self) -> float:
        if not self.candles_testados:
            return 0.0
        return min(100.0, sum(t.barras for t in self.trades) / self.candles_testados * 100.0)

    def veredito(self) -> str:
        if self.total < 30:
            return "amostra insuficiente — não confie neste resultado"
        if self.lucro_reais <= 0:
            return "REPROVADA: perde dinheiro depois dos custos"
        alpha = self.ALPHA / self.N_COMPARACOES
        if self.p_valor > alpha:
            return (f"NÃO COMPROVADA: lucro pode ser sorte "
                    f"(p={self.p_valor:.3f}, exigido <{alpha:.3f})")
        if self.rebaixamento_pct > 30:
            return "ARRISCADA: lucrativa, mas com rebaixamento alto demais"
        return "APROVADA: lucro consistente, estatisticamente significativo"

    def resumo(self) -> dict:
        return {
            "estrategia": self.estrategia,
            "simbolo": self.simbolo,
            "trades": self.total,
            "acerto": round(self.acerto, 2),
            "payoff": round(self.payoff, 2),
            "breakeven": round(self.breakeven, 2),
            "lucro_reais": round(self.lucro_reais, 2),
            "custo_total": round(self.custo_total, 2),
            "rebaixamento_pct": round(self.rebaixamento_pct, 2),
            "p_valor": round(self.p_valor, 4),
            "exposicao_pct": round(self.exposicao_pct, 1),
            "saidas_por_sinal": self.saidas_por_sinal,
            "candles_testados": self.candles_testados,
            "veredito": self.veredito(),
        }


class _EntradaAleatoria:
    """Sorteia entradas com a mesma frequência da estratégia real.

    Sem esta linha de base, qualquer acerto parece mérito quando pode ser
    só a mecânica das barreiras: stop curto com alvo longo erra muito por
    construção, e isso nada tem a ver com previsão.
    """

    name = "aleatório"

    def __init__(self, prob: float, seed: int, permitir_venda: bool = True):
        self._rng = np.random.default_rng(seed)
        self._prob = prob
        self._permitir_venda = permitir_venda

    def evaluate(self, df: pd.DataFrame):
        from ..core.models import Signal
        if self._rng.random() >= self._prob:
            return Signal.none(self.name, "sem entrada")
        if self._permitir_venda and self._rng.random() < 0.5:
            return Signal(Direction.PUT, 1.0, self.name, "sorteio", {})
        return Signal(Direction.CALL, 1.0, self.name, "sorteio", {})

    def required_candles(self) -> int:
        return 60


class FuturosBacktester:
    """Motor de backtest para WIN/WDO em day trade.

    Args:
        stop_pontos / alvo_pontos: barreiras em pontos do contrato.
        custo_pontos: custo de ida+volta por contrato, em pontos. Inclui
            emolumento, corretagem e deslizamento. No WIN, 1 tick = 5
            pontos = R$ 1,00 por contrato, então 10 pontos equivalem a
            dois ticks de atrito — premissa realista, não otimista.
        fechar_as: hora de encerramento compulsório do day trade.
    """

    def __init__(self, strategy_config, *, valor_ponto: float, tick: float,
                 stop_pontos: float, alvo_pontos: float,
                 custo_pontos: float = 10.0, contratos: int = 1,
                 capital_inicial: float = 5000.0,
                 fechar_as: dtime = dtime(17, 30),
                 max_barras: int = 0):
        self.cfg = strategy_config
        self.valor_ponto = float(valor_ponto)
        self.tick = float(tick)
        self.stop_pontos = float(stop_pontos)
        self.alvo_pontos = float(alvo_pontos)
        self.custo_pontos = float(custo_pontos)
        self.contratos = int(contratos)
        self.capital_inicial = float(capital_inicial)
        self.fechar_as = fechar_as
        self.max_barras = int(max_barras)

    # ------------------------------------------------------------------ #

    def _preparar(self, candles: pd.DataFrame) -> pd.DataFrame:
        data = indicators.enrich(candles, self.cfg).reset_index(drop=True)
        ts = pd.to_datetime(data["timestamp"])
        data["_dia"] = ts.dt.date
        data["_hora"] = ts.dt.time
        return data

    def run(self, candles: pd.DataFrame, nome_estrategia: str,
            simbolo: str = "WIN$", strategy=None) -> ResultadoFuturos:
        data = self._preparar(candles)
        if strategy is None:
            strategy = get_strategy(nome_estrategia, self.cfg)

        res = ResultadoFuturos(
            estrategia=nome_estrategia, simbolo=simbolo,
            valor_ponto=self.valor_ponto, stop_pontos=self.stop_pontos,
            alvo_pontos=self.alvo_pontos, custo_pontos=self.custo_pontos,
            contratos=self.contratos, capital_inicial=self.capital_inicial,
            candles_testados=len(data),
        )

        aquecimento = strategy.required_candles()
        if len(data) <= aquecimento + 3:
            logger.warning("candles insuficientes para %s", nome_estrategia)
            return res

        capital = self.capital_inicial
        res.curva.append(capital)

        checa_saida = (
            getattr(type(strategy), "should_exit", Strategy.should_exit)
            is not Strategy.should_exit
        )

        custo_reais = self.custo_pontos * self.valor_ponto * self.contratos
        dias = data["_dia"].to_numpy()
        horas = data["_hora"].to_numpy()
        i = aquecimento

        while i < len(data) - 2:
            sinal = strategy.evaluate(data.iloc[: i + 1])
            if not sinal.is_actionable:
                i += 1
                continue

            comprado = sinal.direction is Direction.CALL
            idx_ent = i + 1

            # Não abre posição que já nasceria fechada pela regra do dia.
            if horas[idx_ent] >= self.fechar_as:
                i += 1
                continue

            entrada = float(data["open"].iloc[idx_ent])
            if comprado:
                stop = entrada - self.stop_pontos
                alvo = entrada + self.alvo_pontos
            else:
                stop = entrada + self.stop_pontos
                alvo = entrada - self.alvo_pontos

            limite = len(data) - 1
            if self.max_barras:
                limite = min(limite, idx_ent + self.max_barras)

            idx_saida = None
            preco_saida = 0.0
            motivo = ""
            direcao = Direction.CALL if comprado else Direction.PUT

            for j in range(idx_ent, limite + 1):
                alta = float(data["high"].iloc[j])
                baixa = float(data["low"].iloc[j])

                # Stop antes do alvo: quando os dois caberiam no mesmo
                # candle não há como saber a ordem, e supor o melhor caso
                # é exatamente como se fabrica um backtest mentiroso.
                if comprado and baixa <= stop:
                    idx_saida, preco_saida, motivo = j, stop, "stop"
                    break
                if not comprado and alta >= stop:
                    idx_saida, preco_saida, motivo = j, stop, "stop"
                    break
                if comprado and alta >= alvo:
                    idx_saida, preco_saida, motivo = j, alvo, "alvo"
                    break
                if not comprado and baixa <= alvo:
                    idx_saida, preco_saida, motivo = j, alvo, "alvo"
                    break

                # Encerramento do day trade: vira o pregão ou bate a hora.
                vira_o_dia = j + 1 <= limite and dias[j + 1] != dias[j]
                if horas[j] >= self.fechar_as or vira_o_dia or j == limite:
                    idx_saida = j
                    preco_saida = float(data["close"].iloc[j])
                    motivo = "fim do pregão"
                    break

                if checa_saida and j + 1 <= limite:
                    if strategy.should_exit(data.iloc[: j + 1], direcao):
                        idx_saida = j + 1
                        preco_saida = float(data["open"].iloc[idx_saida])
                        motivo = "saída da estratégia"
                        break

            if idx_saida is None:
                idx_saida = limite
                preco_saida = float(data["close"].iloc[idx_saida])
                motivo = "tempo"

            pontos = (preco_saida - entrada) if comprado else (entrada - preco_saida)
            resultado = pontos * self.valor_ponto * self.contratos - custo_reais
            capital += resultado

            res.trades.append(TradeFuturos(
                entrada_em=data["timestamp"].iloc[idx_ent],
                saida_em=data["timestamp"].iloc[idx_saida],
                direcao="COMPRA" if comprado else "VENDA",
                preco_entrada=entrada, preco_saida=preco_saida,
                contratos=self.contratos, motivo=motivo,
                pontos_brutos=round(pontos, 2), custo_reais=round(custo_reais, 2),
                resultado_reais=round(resultado, 2),
                barras=idx_saida - idx_ent,
            ))
            res.curva.append(capital)
            i = idx_saida + 1   # uma posição por vez

        return res

    # ------------------------------------------------------------------ #

    def densidade(self, candles: pd.DataFrame, nome: str) -> float:
        """Fração de candles em que a estratégia quer entrar."""
        r = self.run(candles, nome)
        return r.total / max(1, r.candles_testados)

    def referencia_aleatoria(self, candles: pd.DataFrame, trades_alvo: int,
                             simbolo: str, sementes: int = 7) -> dict:
        """Média de várias sementes de entradas sorteadas.

        Uma semente só é anedota: a faixa entre sementes mostra quanta
        variação o acaso produz sozinho nesta mecânica de barreiras.
        """
        data_len = max(1, len(candles))
        prob = min(1.0, trades_alvo / data_len * 3)
        acertos, lucros, totais = [], [], []
        for s in range(sementes):
            r = self.run(candles, "aleatório", simbolo,
                         strategy=_EntradaAleatoria(prob, seed=s))
            if r.total:
                acertos.append(r.acerto)
                lucros.append(r.lucro_reais)
                totais.append(r.total)
        if not acertos:
            return {}
        return {
            "estrategia": "aleatório (%d sementes)" % sementes,
            "trades": int(np.mean(totais)),
            "acerto": round(float(np.mean(acertos)), 2),
            "acerto_min": round(float(np.min(acertos)), 2),
            "acerto_max": round(float(np.max(acertos)), 2),
            "lucro_reais": round(float(np.mean(lucros)), 2),
        }

    def comparar(self, candles: pd.DataFrame, nomes: list[str],
                 simbolo: str) -> list[dict]:
        saida = []
        for nome in nomes:
            try:
                saida.append(self.run(candles, nome, simbolo).resumo())
            except Exception as exc:  # pragma: no cover - proteção de loop
                logger.exception("falha em %s", nome)
                saida.append({"estrategia": nome, "erro": str(exc)})
        return saida
