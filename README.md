# seo-tracker

A small self-hosted SEO tracker. It covers the everyday parts of a paid SEO suite with free or cheap data
sources, in one container with a SQLite file:

- **Search Console sync**: query x page x country x device x day, 16 months of history, then a daily update.
- **Rank tracker**: a list of keywords per country, with daily position, clicks, impressions, CTR and the
  ranking URL from Search Console. It shows the change over 7 and 28 days and raises alerts on drops of more
  than 3 positions or a change of ranking URL.
- **Cannibalization**: queries where two or more of your URLs share impressions, with each URL's share and
  position.
- **Opportunities**: queries at positions 4-20 with a CTR below the usual curve, ranked by the clicks you would
  gain in the top 3. It also lists pages losing clicks compared with the previous period.
- **Site audit**: crawls your sitemaps and checks:
  - status codes, redirects and redirect chains;
  - title and meta description (missing, length, duplicates), H1, canonical;
  - hreflang reciprocity, noindex pages listed in the sitemap, JSON-LD presence and validity;
  - broken internal links.

  Each run is compared with the previous one.
- **Core Web Vitals**: a weekly PageSpeed Insights run (lab and CrUX field data) for a list of URLs, on mobile
  and desktop.
- **SERP and competitors** (optional, needs an API key): the top 100 for each keyword and country, your rank
  next to your competitors', share of voice, new entries into the top 10 and big moves. Results come from
  official APIs only (DataForSEO, Serper, Brave). It never scrapes search engine pages. A hard monthly budget
  cap is built in.
- **Backlinks** (free): referring domains for you and your competitors from the
  [Common Crawl](https://commoncrawl.org/web-graphs) domain-level web graph, released about every quarter. It
  shows what is new or lost between releases, the overlap with each competitor, and a **link gap** list:
  domains that link to several competitors but not to you. Paid hooks are available for DataForSEO Backlinks
  and Moz.
- **UI, API and CLI**:
  - a server-rendered dashboard per site, with CSV export of every table;
  - a JSON API at `/api/s/<site>/<view>`;
  - a CLI with compact text reports, for terminals and scripts.

Several sites can share one instance.

## Quick start

```bash
cp .env.example .env && chmod 600 .env      # set GSC_SERVICE_ACCOUNT_JSON_B64 at least
docker compose up -d --build
docker exec seo-tracker seo-tracker seed --file examples/example.json   # or: site-add example.com
docker exec seo-tracker seo-tracker gsc-sites      # properties the service account can read
docker exec seo-tracker seo-tracker sync           # first run backfills 16 months (newest days first)
docker exec seo-tracker seo-tracker report --days 28
```

The UI listens on `127.0.0.1:8470` and has no login, so do not expose it. To open it from your machine, use
an SSH tunnel: `ssh -L 8470:127.0.0.1:8470 your-server`, then go to http://127.0.0.1:8470.

### Search Console access

1. Create a service account in Google Cloud and enable the "Google Search Console API".
2. Add the service account's e-mail as a user of the property (restricted access is enough).
3. Put the base64 of its JSON key in `GSC_SERVICE_ACCOUNT_JSON_B64`.

Both `sc-domain:example.com` and URL-prefix properties work.

## CLI

| Command | What it shows |
|---|---|
| `report [--days 28] [--country fra]` | totals vs previous period, top queries/pages/countries, tracked keywords, cannibalization top 10, alerts |
| `keywords [--window 7] [--all]` | tracked keywords; `--add "kw" --country fra,usa`, `--remove`, `--history "kw" --country fra` |
| `cannibal [--days 28] [--detail] [--query x]` | queries split across URLs |
| `opps [--days 28]` | striking-distance queries, pages losing clicks |
| `audit [--run] [--code title_duplicate]` | latest audit by issue type, new/fixed vs previous run |
| `psi [--run] [--add-url URL]` | latest PageSpeed scores and Web Vitals |
| `serp [--run] [--sov] [--moves]` | SERP ranks vs competitors, share of voice, movements |
| `competitors [--add d] [--domain d]` | competitor set; per-domain view (SERPs + backlinks) |
| `backlinks [--run] [--gap] [--new\|--lost] [--of d] [--releases]` | Common Crawl referring domains |
| `alerts`, `status`, `sites`, `gsc-sites`, `sync` | housekeeping |

Every report command accepts `--site <domain>` (needed with several sites) and `--json`.

## Schedule (UTC, inside the container)

| Job | When |
|---|---|
| GSC sync and keyword alerts | daily at 05:41 |
| SERP | daily at 06:23; each keyword is refreshed every `SERP_EVERY_DAYS` |
| Audit | Monday at 03:07 |
| PageSpeed | Sunday at 04:17 |
| Common Crawl check | Wednesday at 02:13; it processes a new graph release once |

Each job holds a file lock, so a CLI run and a scheduled run never overlap. `SEO_DISABLED_JOBS=serp,psi`
turns off single jobs, and `SEO_SCHEDULER=0` turns off all of them.

## SERP providers and cost

Google has served 10 results per page since 2025, so every provider bills the top 100 as 10 requests or
units. `SERP_MONTHLY_CAP` is a hard limit in the provider's own unit for each calendar month. Without it, a
cap of 1000 units applies.

| Provider | Unit | Price (Nov 2026) | Notes |
|---|---|---|---|
| DataForSEO (standard queue) | SERP page of 10 | $0.0006 | cheapest for top 100; $50 minimum top-up |
| Serper.dev | credit = 10 results | $1 / 1k (50k pack) | 2,500 free credits once; synchronous; desktop only |
| Brave Search API | request of 20 | $5 / 1k ($5 free monthly) | Brave's own index, not Google. Its standard terms forbid storing results, so only the latest snapshot is kept |
| Google Custom Search JSON | 10 results | - | closed to new customers, ends 2027-01-01 |

## Common Crawl backlinks

The domain graph is large: 145M domains and 1.7B edges, about 8 GB compressed. The job never stores it. It
streams the files three times through `gzip | mawk` and keeps only the edges that point to your domains and
your competitors' domains:

1. find the target ids in the vertices file;
2. filter the edges file;
3. resolve the names of the referring domains with a merge join.

Memory use stays flat, and temporary files (a few MB to a few hundred MB) are deleted at the end. A release
takes about 30 to 60 minutes on one CPU, and most of that time is the 6.6 GB edges download. Common Crawl is
a sample of the web, so counts are lower than in commercial link indexes. It is still good enough to see
trends and to find link-gap domains.

## Development

```bash
pip install -e ".[test]" && pytest -q
```

## License

MIT. See [LICENSE](LICENSE).
