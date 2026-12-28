---
name: portfolio-ledger-accounting
description: Maintain accurate NEXUS paper-trading ledger, holdings, fees, cash balances, average prices and portfolio performance.
---

# Portfolio Ledger Accounting

- Store monetary values using integer paise.
- Use atomic database transactions for ledger changes.
- Maintain an auditable transaction history.
- Calculate weighted average cost correctly.
- Separate realized and unrealized P&L.
- Include brokerage, taxes, exchange charges and configured fees.
- Reconcile cash, holdings and ledger balances.
- Handle partial sells, multiple buys, reversals and corporate actions.
- Prevent duplicate transactions and negative unintended balances.
- Test rounding, precision and concurrent updates.
- Never represent paper-trading returns as actual broker profits.
