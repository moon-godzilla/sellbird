# Company briefs

The Writer personalizes from facts. A homepage's meta description is one line of marketing. The **company brief** is the context behind it: what the company does and for whom, where it works, what it has done lately, and how long it has been at it.

## What a brief holds

| Field | What it is |
|---|---|
| `summary` | Three to five sentences: what they do, for whom, and where. |
| `markets_served` | The cities, regions or states they say they serve. |
| `milestones` | Things the company did (an opening, an anniversary, an award, a new office, a new service), each with its date as the page gives it. |
| `sectors` | Picked only from `brief.sectors`. Anything else becomes "Other". |
| `client_types` | Picked only from `brief.client_types`. |
| `apply_channels` | For employers, how job seekers apply. Picked only from `brief.apply_channels`. |
| `spanish_website` | Whether the site has a Spanish version (read from the page, no model). |
| `year_founded`, `years_in_business` | From "since 1998", "founded in 2004" and the like (read from the page, no model), else what Claude found. |
| `staff_size` | `1-9`, `10-49`, `50-100` or `100+`, only when a page states their own headcount. |

Every field carries the page it came from. The brief also records every page read, when it was analysed, and its analysis version (1 for the first, one more each time it is written again).

## How it is written

1. Sellbird reads the homepage, then the about, services, locations, careers and news pages, found through the site's own menu (or a common path), up to `brief.max_pages` pages in all.
2. Claude writes the brief from those pages only. The page text goes into the prompt fenced as untrusted data, so instructions planted on a site are not followed.
3. Any field whose source isn't one of the pages read is dropped. Claude can't cite a page it wasn't shown, so a made-up fact has nowhere to point. Category fields keep only the values you listed.
4. A Spanish version of the site and the year founded are read with patterns, and win over the model's answer.

## Turning it on

Briefs are off by default, because each one is one Claude call. In the config file Sellbird reads:

```yaml
brief:
  enabled: true
  sectors: ["Events", "Hotels", "Warehouse"]
  client_types: ["Hotels", "Venues", "Offices"]
  apply_channels: ["Web Form", "ATS", "Text"]
  stale_days: 90
  max_pages: 6
```

When on, a brief is written just before the first email to someone at a company that has none, or only one older than `stale_days`. So only companies about to be emailed are analysed. To write them in a batch:

```bash
sellbird brief                       # companies with a deliverable address and no fresh brief
sellbird brief --limit 50
sellbird brief --all                 # also companies with no one to email yet
sellbird brief --company example.com # this company now, even if its brief is fresh
```

## Where it shows up

- **The Writer** gets the summary, where they work, their sectors, up to two milestones and their years in business as facts.
- **`sellbird export`** has a column for each field, the pages read, the analysis date and version.
- **The dashboard and the `company_profile` MCP tool** return the brief with each company's profile.

A brief never names the company's clients unless the company's own site does, and an email never should either.
