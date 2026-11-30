# Daily closing prices, ten sessions (fixture series)

Sessions are numbered from 0, so the last of the ten sessions is session 9. Every close is a whole number in one and the same unit (the
engine works in integer minor units per share). The same series is in closing_prices.csv.

| Session | Close |
|---|---|
| 0 | 100 |
| 1 | 100 |
| 2 | 100 |
| 3 | 100 |
| 4 | 100 |
| 5 | 100 |
| 6 | 100 |
| 7 | 400 |
| 8 | 400 |
| 9 | 400 |

## How a simple moving average is defined for this series

- The moving average of length n at session t is the mean of the n closes that end at session t, inclusive (sessions t-n+1 up to t).
- The window is a count of observations (sessions), not a span of calendar days.
- There is no value before enough history exists: if t+1 is less than n, the moving average at session t is undefined (no value).
  It is not zero and it is not a shorter average, because a mean over four observations is a different statistic from a mean over five.
- The first session with a value is session n-1.
- The mean is computed in integer arithmetic: the sum of the n closes divided by n, truncating toward zero.
