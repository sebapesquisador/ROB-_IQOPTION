"""Dados de WIN e WDO (B3) pelo MetaTrader 5.

A B3 não tem endpoint público e gratuito como a Binance. O caminho
realista para o trader pessoa física é o MetaTrader 5: a corretora
brasileira dá o terminal, e o pacote `MetaTrader5` expõe o histórico em
Python. O terminal só roda em Windows — por isso a coleta é um comando
separado que grava CSV. Quem testa depois lê o CSV, em qualquer máquina.

Essa separação não é burocracia: congelar os candles num arquivo é o que
torna o resultado reproduzível. Backtest que baixa dados a cada execução
muda de resposta sozinho e não dá para auditar.

ARMADILHA DO FUSO: o MT5 entrega o horário do SERVIDOR da corretora, que
nem sempre é o de Brasília. Como a lógica de day trade depende de saber
quando o pregão abre e fecha, um deslocamento de duas horas destrói o
teste em silêncio. Por isso `conferir_pregao()` existe e o comando de
coleta sempre a executa.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

COLUNAS = ["timestamp", "open", "high", "low", "close", "volume"]

# Especificações da B3. O valor do ponto é o que converte pontos em reais
# e, portanto, o que decide se uma estratégia paga ou não os custos.
CONTRATOS = {
    "WIN": {
        "nome": "mini índice",
        "valor_ponto": 0.20,     # R$ por ponto, por contrato
        "tick": 5.0,             # variação mínima, em pontos
        "descricao": "Ibovespa futuro, 20% do contrato cheio (IND)",
    },
    "WDO": {
        "nome": "mini dólar",
        "valor_ponto": 10.00,    # R$ por ponto, por contrato
        "tick": 0.5,             # variação mínima, em pontos
        "descricao": "dólar futuro, 20% do contrato cheio (DOL)",
    },
}


class B3Error(RuntimeError):
    """Falha ao obter ou interpretar dados da B3."""


def especificacao(symbol: str) -> dict:
    """Devolve a ficha do contrato a partir do código (WINQ25 → WIN)."""
    s = (symbol or "").strip().upper()
    for prefixo, spec in CONTRATOS.items():
        if s.startswith(prefixo):
            return {"prefixo": prefixo, **spec}
    raise B3Error(
        f"Contrato '{symbol}' não reconhecido. Use um código que comece com "
        f"WIN (mini índice) ou WDO (mini dólar) — por exemplo WIN$ ou WINZ25."
    )


def coletar_mt5(symbol: str, timeframe_min: int, n_candles: int) -> pd.DataFrame:
    """Baixa candles do terminal MetaTrader 5 já aberto.

    Exige Windows com o MT5 instalado e logado. Usa o contrato contínuo
    (WIN$, WDO$) quando disponível: contratos com vencimento viram pó a
    cada dois meses, e emendar a série à mão introduz saltos artificiais.
    """
    try:
        import MetaTrader5 as mt5  # type: ignore
    except ImportError as exc:
        raise B3Error(
            "Pacote MetaTrader5 não instalado. No Windows, com o venv ativo:\n"
            "    python -m pip install MetaTrader5"
        ) from exc

    # O MT5 só aceita alguns períodos. Mapeamos os úteis para day trade.
    tabela = {
        1: mt5.TIMEFRAME_M1, 2: mt5.TIMEFRAME_M2, 3: mt5.TIMEFRAME_M3,
        5: mt5.TIMEFRAME_M5, 10: mt5.TIMEFRAME_M10, 15: mt5.TIMEFRAME_M15,
        30: mt5.TIMEFRAME_M30, 60: mt5.TIMEFRAME_H1,
    }
    if timeframe_min not in tabela:
        raise B3Error(
            f"Período de {timeframe_min} min não suportado pelo MT5. "
            f"Use um destes: {sorted(tabela)}"
        )

    if not mt5.initialize():
        raise B3Error(
            f"Não foi possível falar com o MetaTrader 5 (erro {mt5.last_error()}).\n"
            "  Abra o terminal, faça login na corretora e deixe-o aberto."
        )

    try:
        # Sem selecionar, símbolos fora do Observação de Mercado retornam vazio.
        if not mt5.symbol_select(symbol, True):
            raise B3Error(
                f"O símbolo '{symbol}' não existe nesta corretora ou não pôde "
                f"ser selecionado.\n  Confira o nome exato no Observação de "
                f"Mercado do MT5 (costuma ser WIN$ ou WIN$N para o contínuo)."
            )
        rates = mt5.copy_rates_from_pos(symbol, tabela[timeframe_min], 0, n_candles)
    finally:
        mt5.shutdown()

    if rates is None or len(rates) == 0:
        raise B3Error(
            f"O MT5 não devolveu candles de '{symbol}'. Normalmente é histórico "
            f"ainda não baixado: abra o gráfico desse ativo no terminal, role "
            f"para trás até carregar, e rode de novo."
        )

    df = pd.DataFrame(rates)
    df["timestamp"] = pd.to_datetime(df["time"], unit="s")
    volume = "real_volume" if "real_volume" in df and df["real_volume"].sum() else "tick_volume"
    df["volume"] = df[volume].astype(float)
    return df[COLUNAS].reset_index(drop=True)


def conferir_pregao(df: pd.DataFrame) -> dict:
    """Checa se os horários parecem o pregão da B3 (≈9h às 18h).

    Vale por um teste de sanidade do fuso. Se o MT5 estiver entregando
    hora de servidor europeu, os candles aparecem de madrugada e o filtro
    de day trade cortaria o pregão inteiro — sem erro nenhum na tela,
    só um backtest vazio ou errado.
    """
    if df.empty:
        return {"ok": False, "motivo": "sem candles", "primeira_hora": None,
                "ultima_hora": None, "fora_do_pregao_pct": 100.0}

    horas = pd.to_datetime(df["timestamp"]).dt.hour
    dentro = horas.between(9, 18)
    fora_pct = float((~dentro).sum()) / len(df) * 100.0
    return {
        "ok": fora_pct < 5.0,
        "motivo": ("horários compatíveis com o pregão" if fora_pct < 5.0 else
                   "a maioria dos candles está fora de 9h-18h — provável fuso "
                   "do servidor diferente do de Brasília"),
        "primeira_hora": int(horas.min()),
        "ultima_hora": int(horas.max()),
        "fora_do_pregao_pct": round(fora_pct, 1),
    }


def salvar_csv(df: pd.DataFrame, caminho: str | Path) -> Path:
    p = Path(caminho)
    p.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(p, index=False)
    return p


def carregar_csv(caminho: str | Path) -> pd.DataFrame:
    """Lê candles de um CSV, aceitando os nomes de coluna mais comuns.

    Tolerante de propósito: exportações de MT5, Profit e TradingView usam
    cabeçalhos diferentes para a mesma coisa, e obrigar o usuário a
    renomear coluna à mão é um convite ao erro.
    """
    p = Path(caminho)
    if not p.exists():
        raise B3Error(f"Arquivo não encontrado: {p}")

    df = pd.read_csv(p)
    renomear = {}
    for col in df.columns:
        c = col.strip().lower()
        if c in ("time", "date", "datetime", "data", "hora", "<date>"):
            renomear[col] = "timestamp"
        elif c in ("abertura", "<open>"):
            renomear[col] = "open"
        elif c in ("maxima", "máxima", "max", "<high>"):
            renomear[col] = "high"
        elif c in ("minima", "mínima", "min", "<low>"):
            renomear[col] = "low"
        elif c in ("fechamento", "ultimo", "último", "close*", "<close>"):
            renomear[col] = "close"
        elif c in ("tick_volume", "real_volume", "vol", "<tickvol>", "quantidade"):
            renomear.setdefault(col, "volume")
        elif c != col:
            renomear[col] = c
    df = df.rename(columns=renomear)

    faltando = [c for c in ("timestamp", "open", "high", "low", "close") if c not in df.columns]
    if faltando:
        raise B3Error(
            f"O CSV não tem as colunas {faltando}. Encontrei: {list(df.columns)}.\n"
            f"  Esperado: timestamp, open, high, low, close (volume é opcional)."
        )

    df["timestamp"] = pd.to_datetime(df["timestamp"])
    if "volume" not in df.columns:
        df["volume"] = 1.0
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df.sort_values("timestamp").drop_duplicates("timestamp")
    return df[COLUNAS].reset_index(drop=True)
