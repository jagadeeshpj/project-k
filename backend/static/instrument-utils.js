const byKey = new Map();
const equityKey = /^(NSE|BSE)_EQ\|(.+)$/;
const primaryVenue = /^(NSE|BSE):(.+)$/;

export function registerInstruments(rows) {
  for (const row of rows || []) {
    const symbol = row.trading_symbol || row.symbol;
    const key = row.instrument_key || (row.isin && row.exchange ? `${row.exchange}_EQ|${row.isin}` : null);
    if (key && symbol && equityKey.test(key)) byKey.set(key, symbol.replace(primaryVenue, "$2"));
  }
}

export function displayLabel(identifier, exchange) {
  if (!identifier || identifier === "—") return "—";
  const text = String(identifier);
  const qualified = text.match(equityKey) || text.match(primaryVenue);
  const venue = qualified?.[1] || exchange || "NSE";
  const raw = qualified?.[2] || text;
  const symbol = byKey.get(`${venue}_EQ|${raw}`) || (/^IN[A-Z0-9]{10}$/.test(raw) ? "Unidentified instrument" : raw);
  return `${symbol} · ${venue}`;
}
