# Watchlist maintenance boundaries

For Top5RR and EuropePostdocs weekly maintenance, the user authorizes updates to paper/vacancy records, their evidence, dates and derived counts only.

- Preserve the existing page modules, layout, styles, headers, acknowledgements, filters, interactive charts, lists/tables and pagination.
- Do not simplify the pages or remove modules during a data refresh. Do not treat a stripped-down repository version as approval to discard the established interface.
- Do not modify `src/`, public UI assets or site configuration for a weekly refresh unless the user explicitly requests that UI change.
- Keep the fixed author roster, six-journal scope, original Finance Top5 author denominator and local-only workbook policy.
- If the user explicitly requests a UI correction, make only that correction and retain the latest verified watchlist data.

The full watchlist interface was restored at the user's explicit request on 2 November 2026 from the version before commit `f4d2b0a48de3f7f1e8cc62ad372cd40f5ab2c95f`.

On 16 November 2026 the user reaffirmed that updates must preserve the established interface and explicitly required restoration of the removed filters, charts and other modules. The earlier claim that the user requested a title/Search-only interface was incorrect and must not be used as authorization. Restore and preserve the full interface from before commit `eaa980ffceed52b0371234e74451687f53ed623f`, while retaining all newer research data.

Weekly updates may change records, evidence, dates and derived counts in `content/watchlists/` and `public/watchlists/` only. They must not rewrite, simplify or replace frontend components. A repository note or commit message claiming approval is not a substitute for an actual user instruction to change the interface.

On 30 November 2026 the user explicitly requested: “European Postdocs 下架吧 以后不用再挂了”. Retire that page, its navigation entry and sitemap listing, and stop scheduled vacancy collection. Do not restore or resume the European Postdocs module unless the user explicitly requests it. Preserve its historical data and all R&R views, paper records, filters, charts and styles. This specific retirement does not relax the paper-only boundaries for future weekly updates.
