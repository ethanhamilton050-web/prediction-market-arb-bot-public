# Approved-pair record TEMPLATE

> COPY this file to `<pair-id>.md` and fill EVERY field only after the pair has
> passed all phases of `safety/market-pairing-procedure.md`. The loader in
> `event_matcher.py` SKIPS any record whose `platform_a_market_id` or
> `platform_b_market_id` is blank — so this template can never authorize a trade.
>
> Do NOT shortcut this. A bad pair = guaranteed -100% on that arb (the 2024
> gov-shutdown trap). No code review substitutes for reading both specs verbatim.

```
pair_id:                    <unique slug, e.g. kalshi-poly-fomc-26jul>
platform_a:                 Kalshi
platform_a_market_id:       <LEAVE BLANK until approved>
platform_a_spec_url:        <link>
platform_a_spec_snapshot:   safety/spec-snapshots/<pair-id>/platform-a.txt
platform_b:                 Polymarket
platform_b_market_id:       <LEAVE BLANK until approved>
platform_b_spec_snapshot:   safety/spec-snapshots/<pair-id>/platform-b.txt

canonical_event_label:      "<human label, e.g. FOMC rate decision — July 2026 meeting>"

matching_check_answers:
  1_event_identity:         <verbatim, both sides>
  2_resolution_trigger:     <verbatim, both sides>
  3_resolution_time:        <verbatim, both sides — TZ stated; the gov-shutdown killer>
  4_resolution_source:      <verbatim, both sides>
  5_scope_inclusion:        <verbatim, both sides>
  6_cancellation:           <verbatim, both sides>
  7_rounding_threshold:     <verbatim, both sides>

historical_sanity_examples: <2-3 past markets reviewed + outcomes>

approved_by:                <operator name>
approved_at:                <ISO timestamp>
approved_for_max_position:  <$ — start small, e.g. 50>
revalidate_after:           <ISO date — max 60 days out per Phase F>
```
