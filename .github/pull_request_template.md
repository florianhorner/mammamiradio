## Summary

<!-- What changed and why -->

## Test plan

<!-- How was this tested? -->

## QA Impact

Classification: Player / Admin / Both / None
Reason:
- Touched surfaces:
- Why this QA scope is sufficient:
QA performed:
<!-- List only QA that was run or reused. Write "not applicable" for a surface this change can't affect. -->
- Player QA: run / reused / not applicable
- Admin QA: run / reused / not applicable

---

## Admin Panel Standards
<!-- Required when `mammamiradio/web/templates/admin.html` or `mammamiradio/web/templates/listener.html` changed. -->
<!-- CI will fail on admin panel PRs that omit this section. Skip if no HTML files changed. -->

- [ ] Token cost counter (`api_cost_estimate_usd`) and cost split (`cost_breakdown`) still visible in Engine Room
- [ ] Play button uses `var(--ok)` (blue) for playing state — not golden
- [ ] Station name reads from `localStorage.stationName`
- [ ] `<span class="mi">` present in `<h1>` in every modified HTML file
- [ ] Tricolor div present below `<h1>` (`.tricolor-stripe` on admin, `.tricolor-band` on listener)
- [ ] No green used for any success/connected state (colorblind safety)
- [ ] QA Impact records the required Player/Admin QA results, justified reuse, or why a surface is unaffected
