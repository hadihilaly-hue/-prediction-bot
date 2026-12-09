# Betting settings history

Every change to a betting setting (one that can change which bets are picked, their
price, size, timing or cash) since 2026-11-11, from the git history of
`.github/workflows/paper.yml` and `src/prediction_bot/config.py`. The date is when the
change reached `main` (the paper workflow always runs `main`), in UTC.

From the first run after the data-plan change, every run and every new bet carries a
**settings version** (table `settings_versions`, column `settings_version`), so later
changes are recorded automatically with a one-line diff. Bets made before that show as
"before versions"; this page is the only record of what they ran under. Nothing here
was guessed.

Caveat: these are the defaults written in the workflow and the code. A repository
Variable (`vars.PBOT_...`) overrides the workflow default; repository Variables are not
in git, so a change made there is not on this page (but is captured by settings
versions from now on).

| Date (UTC) | Change | Setting(s) | Trader(s) it can touch | Commit (merge) |
|---|---|---|---|---|
| 2026-11-11 07:23 | Underdog lane added and put on paper cash: underdog_value picks as resting paper orders (TTL 480 min, daily stop $50, open budget 30% of bankroll, max gross edge 10c) | `underdog_lane` off → paper; `underdog_lane_ttl_minutes` 480; `underdog_lane_max_daily_loss` 50; `underdog_lane_max_open_fraction` 0.30; `underdog_lane_max_gross_edge` 0.10 | Underdog | 5360818 (#92) |
| 2026-11-25 23:40 | Sharp lane added on paper cash (bands longshot and main, take/min edge 1c, TTL 480 min, $10 a bet, open budget 30%, daily stop $50); underdog lane moved to no-cash comparison | `sharp_lane` off → paper; `sharp_lane_bands` longshot,main; `underdog_lane` paper → shadow | Both (sharp lane); Underdog (old lane) | d94ec7a (#97) |
| 2026-11-28 23:19 | Minimum edge lowered to 0.5c for strict v3 and the sharp lane | `v2_min_net_edge` 0.02 → 0.005; `sharp_lane_take_edge` 0.01 → 0.005; `sharp_lane_min_edge` 0.01 → 0.005 | Both | 406aee5 (#108) |
| 2026-11-29 00:33 | Entry window opens 24h before kickoff instead of 72h | `entry_window_min_hours` (and `min_lead_hours`) 72 → 24 | Both | dc14cc8 (#109) |
| 2026-12-01 00:50 | Cash back on the old underdog lane | `underdog_lane` shadow → paper | Underdog | 0a7f91c (#112) |
| 2026-12-01 02:53 | Sharp-lane resting orders wait up to 24 hours | `sharp_lane_ttl_minutes` 480 → 1440 | Both | a001c1c (#113) |
| 2026-12-02 01:19 | Sharp-lane open budget doubled | `sharp_lane_max_open_fraction` 0.30 → 0.60 | Both | a058b32 (#114) |
| 2026-12-02 04:24 | Strict v3 minimum net edge lowered again | `v2_min_net_edge` 0.005 → 0.003 | Both | e2c6696 (#115) |

"Trader(s) it can touch" uses the rule of the go-live test (`settings_versions.keys_touch_trader`):
the old underdog lane's own settings only touch the Underdog trader (it only buys
10c-25c sides); every other betting setting can touch both, because the sharp lane and
strict v3 can buy at any price.

Changes in the same period that are not betting settings (left out): odds-pull pacing
(`PBOT_ODDS_ENTRY_SHARE` 0.7 → 0.85 and `PBOT_PLAN_ALLOWANCE_SINCE`, 2026-11-25), report
and workflow robustness fixes.
