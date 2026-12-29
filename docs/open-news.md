# Open news: collector, adapter and completeness count

RSS feeds hold only recent items, so a live feed cannot answer a question about last week. The collector polls feeds you choose, adds the public [GDELT](https://www.gdeltproject.org/) files, and keeps the result in one SQLite file. The tools read that file through an adapter.

Only **title, link and time** are stored. Article pages are never requested, and summaries, article text and bylines in a feed are not read.

## Before you start
1. Copy `outlets.example.csv` to `outlets.csv` (git ignores it) and list your outlets.
2. **Read the terms of each outlet yourself.** Write `allowed`, `unclear` or `forbidden` in `feed_use`, with the page you read and the date. Only `allowed` feeds are polled. This is a record of your own reading, not legal advice.
3. Choose a contact address. It goes into the user agent of every request, so that a site can reach you.

| Column | Meaning |
|---|---|
| `outlet` | Name to show. One outlet can have several rows (one per feed) |
| `domain` | Its domain. The longest match wins, so `city.news.example` can be separate from `news.example` |
| `feed_url` | RSS or Atom address; may be empty for an outlet that is read from GDELT only |
| `active` | `yes` polls the feed. `no` keeps the outlet for GDELT and for the counts |
| `feed_use` | `allowed`, `unclear` or `forbidden`, from the outlet's terms |
| `terms_url`, `checked_on` | Page that you read, and the date (`YYYY-MM-DD`). Required for `allowed` |

`feed_use` is about polling the outlet's feed. GDELT rows come from GDELT, not from the outlet: leave an outlet out of the file if you do not want it at all.

## Collect
```bash
python -m slmcp.collector rss --contact https://example.org/contact
python -m slmcp.collector gdelt --contact https://example.org/contact --hours 6
python -m slmcp.collector report --hours 24
```
Run `rss` and `gdelt` from a scheduler, for example every 30 to 60 minutes. Each GDELT file is read once; a late file is asked for again by a later run that reaches back far enough, so let `--hours` overlap.

## Limits that are on by default
| Limit | Default |
|---|---|
| robots.txt | Read before the feed, once per run. If it cannot be read, the feed is skipped |
| Requests to one host | At least 5 seconds apart (not for GDELT's file storage) |
| 429 and 5xx | Two more tries with a growing pause. A `Retry-After` above 60 seconds ends the try |
| Unchanged feeds | `ETag` and `If-Modified-Since` are used, so an unchanged feed is not downloaded again |
| Redirects | Followed only inside the same outlet, after the same checks |
| Titles | Deleted after 90 days at the end of every `rss` and `gdelt` run (`--keep-days`); `purge` does only that |
| Paywalls and logins | Not touched: only the feed address is requested |

## Remove an article
```bash
python -m slmcp.collector remove --item-url https://news.example/article         # only counts
python -m slmcp.collector remove --item-url https://news.example/article --yes   # deletes and blocks
```
The database keeps a hash of the address, not the address, so that no later run stores the article again. Your backups and exports are not changed: apply the removal there too.

`export` writes a CSV without titles. **Do not publish the database**: titles belong to the publishers, and a link can repeat the words of the title, names of people included.

## Read it with the tools
```yaml
data_source:
  adapter: plugin
  module: slmcp.adapters.open_news:OpenNews
  options: {path: news.db}
```
Some feeds give no usable time. The adapter then uses the time the item was first seen, which can be hours later. `time_from(url)` tells which one a post has, and `coverage(start, end)` counts both per outlet and names the listed outlets without any headline.

## How complete is it?
```bash
python -m slmcp.coverage --db news.db --days 7 --out coverage.csv
```
For each outlet: articles from RSS, from GDELT and from both, the share that one source found of the other, and an estimate of the real number with a 95% range (Chapman's estimate for two overlapping lists; Chao 1987 for the range).

- There is no estimate with fewer than 7 shared articles, with only one source, or when under 95% of the period's GDELT files were read.
- The two sources are not independent: a widely read story is more likely to be in both. The estimate is therefore usually **too low**.
- The count stops 24 hours ago (`--lag-hours`), because GDELT can be slow.
- It says nothing about outlets that are not in your file.

If you use or share GDELT data, cite the GDELT Project with a link to https://www.gdeltproject.org/.
