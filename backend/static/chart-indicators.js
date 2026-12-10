function ema(values, period) {
  const result = Array(values.length).fill(null);
  if (values.length < period) return result;
  let average = values.slice(0, period).reduce((sum, value) => sum + value, 0) / period;
  result[period - 1] = average;
  const weight = 2 / (period + 1);
  for (let index = period; index < values.length; index++) {
    average += weight * (values[index] - average);
    result[index] = average;
  }
  return result;
}

export function indicators(bars, kind, intraday) {
  const closes = bars.map((bar) => bar.close);
  const points = (values) => values.flatMap((value, index) => value == null ? [] : [{ time: bars[index].time, value }]);
  if (kind === "EMA") return [{ values: points(ema(closes, 20)), color: "#69aef1" }];
  if (kind === "RSI") {
    const rsi = Array(bars.length).fill(null);
    let gain = 0;
    let loss = 0;
    for (let index = 1; index < bars.length; index++) {
      const difference = closes[index] - closes[index - 1];
      gain = gain * (index <= 14 ? 1 : 13 / 14) + Math.max(difference, 0) / 14;
      loss = loss * (index <= 14 ? 1 : 13 / 14) - Math.min(difference, 0) / 14;
      if (index >= 14) rsi[index] = loss === 0 ? (gain === 0 ? 50 : 100) : 100 - 100 / (1 + gain / loss);
    }
    return [{ values: points(rsi), color: "#aa9af5", pane: 1 }];
  }
  if (kind === "MACD") {
    const fast = ema(closes, 12);
    const slow = ema(closes, 26);
    const macd = slow.slice(25).map((value, index) => fast[index + 25] - value);
    const pad = Array(25).fill(null);
    return [{ values: points(pad.concat(macd)), color: "#69aef1", pane: 1 },
      { values: points(pad.concat(ema(macd, 9))), color: "#efb96c", pane: 1 }];
  }
  if (kind === "VWAP" && intraday) {
    let day = null;
    let volume = 0;
    let weighted = 0;
    const values = bars.map((bar) => {
      const current = Math.floor((bar.time + 19800) / 86400);
      if (day !== current) { day = current; volume = 0; weighted = 0; }
      volume += bar.volume;
      weighted += bar.volume * (bar.high + bar.low + bar.close) / 3;
      return volume ? weighted / volume : null;
    });
    return [{ values: points(values), color: "#55c5a6" }];
  }
  return [];
}
