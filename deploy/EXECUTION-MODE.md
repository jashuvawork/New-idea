# Execution mode

**Current mode: PAPER for everything (calls and puts) since Dec 31 2026, on the owner's instruction.**

- No real orders are sent to the broker. `ENABLE_LIVE_TRADING=false`, `PAPER_TRADING=true`.
- A normal deploy keeps this mode: `deploy/ec2-post-deploy-execution.sh` stays on paper while
  `ENABLE_LIVE_TRADING` is not `true` in the server env.
- Going back to live needs the owner's explicit yes for that switch.
- Check: `/api/deployment/status` -> `flags.enableLiveTrading` is `false` and `flags.paperTrading` is `true`.
