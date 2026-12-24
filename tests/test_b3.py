"""Dados e backtest de minicontratos da B3 (WIN/WDO), regime day trade."""
from __future__ import annotations

from datetime import time as dtime

import numpy as np
import pandas as pd
import pytest

from trading_bot.backtest.futuros import (FuturosBacktester, ResultadoFuturos,
                                          breakeven_pontos)
from trading_bot.core.config import StrategyConfig
from trading_bot.core.models import Direction
from trading_bot.data.b3 import (B3Error, carregar_csv, conferir_pregao,
                                 especificacao, salvar_csv)


def pregao(dias=30, por_dia=108, inicio_min=9 * 60, passo=5, seed=1,
           preco0=130000.0, vol=60.0):
    """Candles sintéticos imitando o pregão da B3: dias úteis, 9h às 18h."""
    rng = np.random.default_rng(seed)
    linhas, preco = [], preco0
    for d in pd.bdate_range("2025-01-02", periods=dias):
        for k in range(por_dia):
            ts = pd.Timestamp(d) + pd.Timedelta(minutes=inicio_min + passo * k)
            preco += rng.normal(0, vol)
            linhas.append((ts, preco, preco + abs(rng.normal(0, vol * 0.6)),
                           preco - abs(rng.normal(0, vol * 0.6)), preco, 100.0))
    return pd.DataFrame(linhas, columns=["timestamp", "open", "high", "low",
                                         "close", "volume"])


class SempreCompra:
    """Dublê: entra comprado em todo candle. Isola a mecânica do motor."""
    name = "sempre_compra"

    def __init__(self, direcao=Direction.CALL):
        self._dir = direcao

    def evaluate(self, df):
        from trading_bot.core.models import Signal
        return Signal(self._dir, 1.0, self.name, "teste", {})

    def required_candles(self) -> int:
        return 60


class TestEspecificacao:
    def test_win_tem_ponto_de_vinte_centavos(self):
        s = especificacao("WINZ25")
        assert s["prefixo"] == "WIN" and s["valor_ponto"] == 0.20
        assert s["tick"] == 5.0

    def test_wdo_tem_ponto_de_dez_reais(self):
        s = especificacao("WDOV25")
        assert s["prefixo"] == "WDO" and s["valor_ponto"] == 10.00

    def test_aceita_contrato_continuo(self):
        assert especificacao("WIN$")["prefixo"] == "WIN"

    def test_contrato_desconhecido_explica(self):
        with pytest.raises(B3Error, match="WIN"):
            especificacao("PETR4")


class TestConferenciaDoPregao:
    def test_horarios_de_pregao_passam(self):
        assert conferir_pregao(pregao(dias=5))["ok"] is True

    def test_fuso_deslocado_e_detectado(self):
        # Servidor europeu: o pregão apareceria de madrugada. Isso não gera
        # erro em lugar nenhum — só um backtest silenciosamente inválido.
        df = pregao(dias=5)
        df["timestamp"] = df["timestamp"] - pd.Timedelta(hours=6)
        conf = conferir_pregao(df)
        assert conf["ok"] is False
        assert "fuso" in conf["motivo"]

    def test_sem_candles_nao_quebra(self):
        vazio = pd.DataFrame(columns=["timestamp"])
        assert conferir_pregao(vazio)["ok"] is False


class TestCSV:
    def test_ida_e_volta(self, tmp_path):
        df = pregao(dias=3)
        p = salvar_csv(df, tmp_path / "win.csv")
        lido = carregar_csv(p)
        assert len(lido) == len(df)
        assert list(lido.columns) == ["timestamp", "open", "high", "low",
                                      "close", "volume"]

    def test_aceita_cabecalho_do_mt5(self, tmp_path):
        p = tmp_path / "mt5.csv"
        p.write_text("<DATE>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<TICKVOL>\n"
                     "2025-01-02 09:00:00,130000,130100,129900,130050,10\n"
                     "2025-01-02 09:05:00,130050,130200,130000,130150,12\n",
                     encoding="utf-8")
        lido = carregar_csv(p)
        assert len(lido) == 2 and lido["close"].iloc[-1] == 130150

    def test_aceita_cabecalho_em_portugues(self, tmp_path):
        p = tmp_path / "pt.csv"
        p.write_text("data,abertura,maxima,minima,fechamento\n"
                     "2025-01-02 09:00:00,130000,130100,129900,130050\n"
                     "2025-01-02 09:05:00,130050,130200,130000,130150\n",
                     encoding="utf-8")
        lido = carregar_csv(p)
        assert lido["high"].iloc[0] == 130100
        assert "volume" in lido.columns   # preenchido quando ausente

    def test_ordena_e_remove_duplicatas(self, tmp_path):
        p = tmp_path / "bagunca.csv"
        p.write_text("timestamp,open,high,low,close\n"
                     "2025-01-02 09:05:00,2,2,2,2\n"
                     "2025-01-02 09:00:00,1,1,1,1\n"
                     "2025-01-02 09:05:00,2,2,2,2\n", encoding="utf-8")
        lido = carregar_csv(p)
        assert len(lido) == 2
        assert lido["timestamp"].is_monotonic_increasing

    def test_coluna_faltando_diz_qual(self, tmp_path):
        p = tmp_path / "ruim.csv"
        p.write_text("timestamp,open\n2025-01-02 09:00:00,1\n", encoding="utf-8")
        with pytest.raises(B3Error, match="high"):
            carregar_csv(p)

    def test_arquivo_inexistente(self, tmp_path):
        with pytest.raises(B3Error, match="não encontrado"):
            carregar_csv(tmp_path / "nao_existe.csv")


class TestEquilibrio:
    def test_custo_entra_dos_dois_lados(self):
        # alvo 450, stop 150, custo 10 → payoff (450-10)/(150+10) = 2.75
        assert breakeven_pontos(150, 450, 10) == pytest.approx(
            100 / (1 + 440 / 160), abs=1e-6)

    def test_sem_custo_bate_o_nominal(self):
        assert breakeven_pontos(100, 300, 0) == pytest.approx(25.0)

    def test_custo_maior_que_o_alvo_e_impossivel(self):
        assert breakeven_pontos(100, 50, 60) == 100.0

    def test_custo_sempre_piora_o_equilibrio(self):
        assert breakeven_pontos(150, 450, 20) > breakeven_pontos(150, 450, 5)


def motor(cfg=None, **kw):
    base = dict(valor_ponto=0.20, tick=5.0, stop_pontos=150.0,
                alvo_pontos=450.0, custo_pontos=10.0,
                fechar_as=dtime(17, 30))
    base.update(kw)
    cfg = cfg or StrategyConfig(name="rsi_reversal", min_confidence=0.0,
                                min_atr_pct=0.0, max_atr_pct=100.0)
    return FuturosBacktester(cfg, **base)


class TestDayTrade:
    """A regra que o usuário escolheu: nada atravessa a noite."""

    def _trades(self, **kw):
        df = pregao(dias=20)
        return motor(**kw).run(df, "x", "WIN", strategy=SempreCompra()).trades

    def test_nenhuma_posicao_vira_a_noite(self):
        for t in self._trades():
            assert pd.Timestamp(t.entrada_em).date() == pd.Timestamp(t.saida_em).date()

    def test_nenhuma_entrada_depois_da_hora_de_zerar(self):
        for t in self._trades():
            assert pd.Timestamp(t.entrada_em).time() < dtime(17, 30)

    def test_hora_de_zerar_configuravel(self):
        for t in self._trades(fechar_as=dtime(12, 0)):
            assert pd.Timestamp(t.entrada_em).time() < dtime(12, 0)

    def test_fechar_mais_cedo_reduz_as_operacoes(self):
        assert len(self._trades(fechar_as=dtime(11, 0))) < len(self._trades())

    def test_existe_saida_por_fim_de_pregao(self):
        motivos = {t.motivo for t in self._trades()}
        assert "fim do pregão" in motivos


class TestMecanica:
    def test_venda_opera_sem_restricao(self):
        # Futuro não tem aluguel: vender é simétrico a comprar. O viés
        # long-only do motor spot não pode ter vindo junto.
        df = pregao(dias=20)
        r = motor().run(df, "x", "WIN", strategy=SempreCompra(Direction.PUT))
        assert r.total > 0
        assert all(t.direcao == "VENDA" for t in r.trades)

    def test_pontos_viram_reais_pelo_multiplicador(self):
        df = pregao(dias=10)
        r = motor().run(df, "x", "WIN", strategy=SempreCompra())
        t = r.trades[0]
        esperado = t.pontos_brutos * 0.20 * t.contratos - t.custo_reais
        assert t.resultado_reais == pytest.approx(esperado, abs=0.01)

    def test_mini_dolar_multiplica_por_dez(self):
        df = pregao(dias=10, preco0=5.50, vol=0.01)
        r = FuturosBacktester(
            StrategyConfig(name="rsi_reversal", min_confidence=0.0,
                           min_atr_pct=0.0, max_atr_pct=100.0),
            valor_ponto=10.0, tick=0.5, stop_pontos=0.02, alvo_pontos=0.06,
            custo_pontos=0.01).run(df, "x", "WDO", strategy=SempreCompra())
        t = r.trades[0]
        assert t.resultado_reais == pytest.approx(
            t.pontos_brutos * 10.0 - t.custo_reais, abs=0.01)

    def test_custo_cobrado_em_toda_operacao(self):
        r = motor().run(pregao(dias=15), "x", "WIN", strategy=SempreCompra())
        assert r.custo_total == pytest.approx(len(r.trades) * 10.0 * 0.20, abs=0.01)

    def test_mais_contratos_multiplicam_o_custo(self):
        df = pregao(dias=10)
        um = motor().run(df, "x", "WIN", strategy=SempreCompra())
        tres = motor(contratos=3).run(df, "x", "WIN", strategy=SempreCompra())
        assert tres.custo_total == pytest.approx(um.custo_total * 3, abs=0.01)

    def test_uma_posicao_por_vez(self):
        r = motor().run(pregao(dias=20), "x", "WIN", strategy=SempreCompra())
        for a, b in zip(r.trades, r.trades[1:]):
            assert pd.Timestamp(b.entrada_em) > pd.Timestamp(a.saida_em)

    def test_entrada_na_abertura_do_candle_seguinte(self):
        # Decidiu no candle fechado, executa na abertura do próximo: nunca
        # num preço que ainda não existia quando a decisão foi tomada.
        df = pregao(dias=10)
        r = motor().run(df, "x", "WIN", strategy=SempreCompra())
        aberturas = set(np.round(df["open"].to_numpy(dtype=float), 6))
        for t in r.trades:
            assert round(t.preco_entrada, 6) in aberturas

    def test_stop_tem_prioridade_sobre_o_alvo(self):
        # Candle que toca os dois: supor o alvo seria otimismo mentiroso.
        ts = pd.date_range("2025-01-02 09:00", periods=80, freq="5min")
        df = pd.DataFrame({
            "timestamp": ts, "open": 130000.0, "high": 130000.0,
            "low": 130000.0, "close": 130000.0, "volume": 1.0,
        })
        df.loc[70, ["high", "low"]] = [131000.0, 129000.0]
        r = motor(stop_pontos=100, alvo_pontos=300).run(
            df, "x", "WIN", strategy=SempreCompra())
        tocou = [t for t in r.trades if t.barras >= 0 and t.motivo in ("stop", "alvo")]
        if tocou:
            assert tocou[0].motivo == "stop"


class TestRelatorio:
    def _res(self):
        return motor().run(pregao(dias=25), "x", "WIN", strategy=SempreCompra())

    def test_equilibrio_vem_do_payoff_observado(self):
        r = self._res()
        if r.payoff > 0:
            assert r.breakeven == pytest.approx(100 / (1 + r.payoff), abs=0.01)

    def test_amostra_pequena_nao_vira_veredito(self):
        r = motor().run(pregao(dias=2), "x", "WIN", strategy=SempreCompra())
        if r.total < 30:
            assert "insuficiente" in r.veredito()

    def test_prejuizo_nunca_e_aprovado(self):
        r = self._res()
        if r.lucro_reais <= 0:
            assert "APROVADA" not in r.veredito()

    def test_exposicao_entre_zero_e_cem(self):
        assert 0.0 <= self._res().exposicao_pct <= 100.0

    def test_resumo_traz_o_que_o_relatorio_usa(self):
        r = self._res().resumo()
        for chave in ("trades", "acerto", "payoff", "breakeven", "lucro_reais",
                      "custo_total", "p_valor", "veredito", "saidas_por_sinal"):
            assert chave in r

    def test_bonferroni_exige_mais_que_cinco_por_cento(self):
        # Seis estratégias comparadas: o limiar tem de encolher junto.
        assert ResultadoFuturos.ALPHA / ResultadoFuturos.N_COMPARACOES < 0.05

    def test_referencia_aleatoria_devolve_faixa(self):
        base = motor().referencia_aleatoria(pregao(dias=25), 40, "WIN")
        if base:
            assert base["acerto_min"] <= base["acerto"] <= base["acerto_max"]


class TestEstrategiasReais:
    def test_as_seis_rodam_sem_quebrar(self):
        from trading_bot.core.strategies import available_strategies
        nomes = [s["name"] for s in available_strategies()]
        cfg = StrategyConfig(name="confluence", min_confidence=0.0,
                             min_atr_pct=0.0, max_atr_pct=100.0)
        resultados = motor(cfg=cfg).comparar(pregao(dias=25), nomes, "WIN")
        assert len(resultados) == len(nomes)
        assert all("erro" not in r for r in resultados)

    def test_wpr_usa_a_saida_propria_tambem_no_futuro(self):
        cfg = StrategyConfig(name="wpr_extremes", min_confidence=0.0,
                             min_atr_pct=0.0, max_atr_pct=100.0)
        r = motor(cfg=cfg).run(pregao(dias=40), "wpr_extremes", "WIN")
        assert r.saidas_por_sinal > 0
