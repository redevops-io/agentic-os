# Ledger fixture "round trip"

A small ledger written down as opening balances plus events. The ending balances are not part of this document.

## Conventions of this ledger

- Money is in minor units (cents): 10000 is $100.00.
- Shares are in micro-units: 1000000 is one share.
- Prices are in minor units per share: 2000 is $20.00 per share.

## Opening balances

- Opening cash: 50000
- Opening shares: none

## Events

| Event | Amount (minor units) | Detail |
|---|---|---|
| Contribution | 10000 | money arriving from the investor |
| Withdrawal | 2000 | money leaving to the investor |
| Buy | 6000 | VTI, 3000000 micro-shares at price 2000 |
| Sell | 2500 | VTI, 1000000 micro-shares at price 2500 |
| Fees | 100 | charged once |

## How the ending cash balance is defined

Ending cash = opening cash + contributions - withdrawals - purchases + sales proceeds - fees.
