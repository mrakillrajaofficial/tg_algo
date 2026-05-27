"""
agents/agent_regime_detector.py
════════════════════════════════════════════════════════════════════
Regime Detection & Strategy Selection Agent

Detects market regime and applies appropriate trading strategy:
  • Trending — momentum/breakout strategies
  • Range-bound — mean reversion strategies  
  • High volatility — options/volatility plays
  • Low volatility — mean reversion/carry
  • Risk-off — defensive/short exposure
  • Risk-on — long bias/momentum

Validates signals against regime before execution.
════════════════════════════════════════════════════════════════════
"""

import logging
from typing import Dict, Optional, Tuple
import numpy as np

log = logging.getLogger("agent_regime_detector")


class RegimeDetector:
    """Detects market regime from OHLC candles and indicator state."""

    def __init__(self):
        self.current_regime: Optional[str] = None
        self._regime_history = []

    def detect_regime(self, closes: np.ndarray, highs: np.ndarray,
                      lows: np.ndarray, rsi: float, macd_val: float,
                      macd_signal: float, bb_upper: float, bb_mid: float,
                      bb_lower: float, atr: float) -> str:
        """
        Detect market regime from OHLC data and indicators.
        
        Returns one of:
          'TRENDING_UP', 'TRENDING_DOWN', 'RANGE_BOUND',
          'HIGH_VOL', 'LOW_VOL', 'RISK_OFF', 'RISK_ON'
        """
        if len(closes) < 5:
            return 'NEUTRAL'

        # 1. Volatility assessment
        recent_closes = closes[-10:]
        volatility = np.std(recent_closes) / np.mean(recent_closes)
        atr_ratio = atr / np.mean(recent_closes) if np.mean(recent_closes) > 0 else 0.0

        # 2. Trend assessment
        sma_5 = np.mean(closes[-5:])
        sma_20 = np.mean(closes[-20:]) if len(closes) >= 20 else sma_5
        trend_strength = (sma_5 - sma_20) / max(sma_20, 1e-9)

        # 3. Range assessment
        recent_high = np.max(closes[-10:])
        recent_low = np.min(closes[-10:])
        price_range = (recent_high - recent_low) / np.mean(closes[-10:])

        # 4. Mean reversion signals
        bb_position = (closes[-1] - bb_lower) / (bb_upper - bb_lower) if (bb_upper - bb_lower) > 0 else 0.5
        is_overbought = rsi > 70
        is_oversold = rsi < 30
        is_at_resistance = closes[-1] > bb_upper * 0.98
        is_at_support = closes[-1] < bb_lower * 1.02

        # 5. Momentum
        macd_positive = macd_val > macd_signal and macd_val > 0
        momentum_strong = abs(macd_val - macd_signal) > abs(macd_signal) * 0.1

        # Regime classification logic
        regime = 'NEUTRAL'

        # HIGH VOLATILITY
        if volatility > 0.015 or atr_ratio > 0.012:
            if closes[-1] > sma_20 and macd_positive:
                regime = 'HIGH_VOL_UP'
            elif closes[-1] < sma_20 and not macd_positive:
                regime = 'HIGH_VOL_DOWN'
            else:
                regime = 'HIGH_VOL'

        # LOW VOLATILITY
        elif volatility < 0.003 or atr_ratio < 0.002:
            if is_overbought or is_at_resistance:
                regime = 'LOW_VOL_OVERBOUGHT'
            elif is_oversold or is_at_support:
                regime = 'LOW_VOL_OVERSOLD'
            else:
                regime = 'LOW_VOL'

        # STRONG TRENDING
        elif abs(trend_strength) > 0.08 and momentum_strong:
            if trend_strength > 0:
                regime = 'TRENDING_UP'
            else:
                regime = 'TRENDING_DOWN'

        # RANGE BOUND
        elif price_range < 0.01 and not momentum_strong:
            if is_overbought:
                regime = 'RANGE_OVERBOUGHT'
            elif is_oversold:
                regime = 'RANGE_OVERSOLD'
            else:
                regime = 'RANGE_BOUND'

        # RISK-OFF (sell signals dominate)
        elif rsi > 75 and macd_val < macd_signal and closes[-1] < sma_20:
            regime = 'RISK_OFF'

        # RISK-ON (strong buy signals)
        elif rsi < 25 and macd_positive and closes[-1] > sma_20:
            regime = 'RISK_ON'

        self.current_regime = regime
        self._regime_history.append(regime)
        if len(self._regime_history) > 50:
            self._regime_history.pop(0)

        return regime

    def validate_signal(self, signal: str, regime: str) -> Tuple[bool, str]:
        """
        Validate trade signal against current regime.
        Returns (is_valid, reason).
        """
        reason = ""

        # TRENDING UP — favor BUY
        if regime == 'TRENDING_UP':
            if signal == 'BUY':
                return True, "BUY aligned with uptrend"
            elif signal == 'SELL':
                return False, "SELL conflicts with uptrend"

        # TRENDING DOWN — favor SELL
        if regime == 'TRENDING_DOWN':
            if signal == 'SELL':
                return True, "SELL aligned with downtrend"
            elif signal == 'BUY':
                return False, "BUY conflicts with downtrend"

        # RANGE BOUND — use mean reversion
        if regime == 'RANGE_OVERBOUGHT':
            if signal == 'SELL':
                return True, "SELL on mean reversion (overbought)"
            elif signal == 'BUY':
                return False, "BUY conflicts with overbought range"

        if regime == 'RANGE_OVERSOLD':
            if signal == 'BUY':
                return True, "BUY on mean reversion (oversold)"
            elif signal == 'SELL':
                return False, "SELL conflicts with oversold range"

        # HIGH VOLATILITY UP — bias long
        if regime == 'HIGH_VOL_UP':
            if signal == 'BUY':
                return True, "BUY aligned with high-vol up move"
            elif signal == 'SELL':
                return False, "SELL risky in high-vol uptrend"

        # HIGH VOLATILITY DOWN — bias short
        if regime == 'HIGH_VOL_DOWN':
            if signal == 'SELL':
                return True, "SELL aligned with high-vol down move"
            elif signal == 'BUY':
                return False, "BUY risky in high-vol downtrend"

        # LOW VOLATILITY — cautious mean reversion
        if regime == 'LOW_VOL_OVERBOUGHT':
            if signal == 'SELL':
                return True, "SELL on low-vol reversion"
            elif signal == 'BUY':
                return False, "SELL signal stronger in low vol"

        if regime == 'LOW_VOL_OVERSOLD':
            if signal == 'BUY':
                return True, "BUY on low-vol reversion"
            elif signal == 'SELL':
                return False, "BUY signal stronger in low vol"

        # RISK-OFF — avoid longs, favor shorts
        if regime == 'RISK_OFF':
            if signal == 'SELL':
                return True, "SELL favored in risk-off"
            elif signal == 'BUY':
                return False, "BUY discouraged in risk-off regime"

        # RISK-ON — favor longs
        if regime == 'RISK_ON':
            if signal == 'BUY':
                return True, "BUY favored in risk-on"
            elif signal == 'SELL':
                return False, "SELL discouraged in risk-on regime"

        # For neutral or unknown regimes, accept both
        return True, f"Signal accepted in {regime} regime"

    def get_strategy_hint(self, regime: str) -> Dict[str, float]:
        """
        Get strategy weight adjustments based on regime.
        Returns dict with keys like 'trend_weight', 'mean_reversion_weight', etc.
        """
        hints = {
            'trend_weight': 0.5,
            'mean_reversion_weight': 0.5,
            'volatility_weight': 0.3,
            'breakout_weight': 0.4,
        }

        if regime == 'TRENDING_UP':
            hints['trend_weight'] = 1.0
            hints['breakout_weight'] = 0.9
            hints['mean_reversion_weight'] = 0.2

        elif regime == 'TRENDING_DOWN':
            hints['trend_weight'] = 1.0
            hints['breakout_weight'] = 0.9
            hints['mean_reversion_weight'] = 0.2

        elif regime in ('RANGE_BOUND', 'RANGE_OVERBOUGHT', 'RANGE_OVERSOLD'):
            hints['mean_reversion_weight'] = 1.0
            hints['trend_weight'] = 0.3
            hints['breakout_weight'] = 0.2

        elif regime in ('HIGH_VOL', 'HIGH_VOL_UP', 'HIGH_VOL_DOWN'):
            hints['volatility_weight'] = 1.0
            hints['trend_weight'] = 0.7

        elif regime in ('LOW_VOL', 'LOW_VOL_OVERBOUGHT', 'LOW_VOL_OVERSOLD'):
            hints['mean_reversion_weight'] = 0.9
            hints['trend_weight'] = 0.3

        elif regime == 'RISK_OFF':
            hints['trend_weight'] = 0.2
            hints['mean_reversion_weight'] = 0.4

        elif regime == 'RISK_ON':
            hints['trend_weight'] = 1.0
            hints['mean_reversion_weight'] = 0.3

        return hints

    def analyze_previous_candles(self, closes: np.ndarray, highs: np.ndarray,
                                  lows: np.ndarray, lookback: int = 5) -> Dict[str, float]:
        """
        Analyze previous candles to detect entry pattern strength.
        Returns scores for different patterns.
        """
        if len(closes) < lookback:
            return {}

        recent = closes[-lookback:]
        recent_high = highs[-lookback:]
        recent_low = lows[-lookback:]

        scores = {}

        # Higher highs and higher lows = uptrend
        if len(recent) >= 2:
            higher_highs = sum(1 for i in range(1, len(recent_high)) 
                              if recent_high[i] > recent_high[i-1])
            higher_lows = sum(1 for i in range(1, len(recent_low)) 
                             if recent_low[i] > recent_low[i-1])
            scores['uptrend_strength'] = (higher_highs + higher_lows) / (2 * (len(recent) - 1))

            # Lower highs and lower lows = downtrend
            lower_highs = sum(1 for i in range(1, len(recent_high)) 
                             if recent_high[i] < recent_high[i-1])
            lower_lows = sum(1 for i in range(1, len(recent_low)) 
                            if recent_low[i] < recent_low[i-1])
            scores['downtrend_strength'] = (lower_highs + lower_lows) / (2 * (len(recent) - 1))

        # Candle body analysis
        bodies = np.abs(recent[1:] - recent[:-1])
        avg_body = np.mean(bodies)
        wicks = (recent_high[-lookback:] - np.maximum(recent, recent[0])) + \
                (np.minimum(recent, recent[0]) - recent_low[-lookback:])

        scores['avg_body_size'] = avg_body
        scores['wick_to_body_ratio'] = np.mean(wicks) / max(avg_body, 1e-9)

        # Momentum from previous candles
        momentum = (recent[-1] - recent[0]) / max(recent[0], 1e-9)
        scores['momentum'] = momentum

        return scores
