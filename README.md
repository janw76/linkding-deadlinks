# linkding-deadlinks

A small helper for [Linkding](https://github.com/sissbruecker/linkding) that
checks every bookmark of one user, active and archived. It puts a tag
(default `dead`) on the links that are gone, and a second tag (default
`bot-blocked`) on the links that answer but refuse an automated visitor.
Every run checks everything again, so a link that works again loses its tag.
With the tags in place, the dead and the unjudgeable bookmarks are one click
away in Linkding.

One Python file, standard library only, Python 3.9 or newer. No packages to
install.

## What counts as dead, blocked or neither

A link is checked with one GET request (redirects are followed, the body is
not downloaded). The final answer decides:

| Result | Counts as |
| --- | --- |
| HTTP 2xx | alive |
| HTTP 404 or 410 | dead |
| DNS says the name does not exist (`EAI_NONAME`) | dead |
| Connection refused | dead |
| HTTP 401, 403 or 429 | bot-blocked |
| Anything else: other 4xx, every 5xx, timeouts, TLS or certificate errors, connection reset, redirect loops, a redirect to a non-http scheme, temporary DNS errors, a network that is down | inconclusive |

Bot-blocked means the site answers but turns the tool away: a bot check, a
login wall or a rate limit. The link may be fine for a human, so it is not
called dead, but you get a tag to look at it yourself.

Inconclusive is deliberate. A flaky server answers 5xx and a slow one times
out. Those links may be fine, so the run changes nothing for them. The short
dead list also means a network outage on your side does not tag your whole
collection.

Bookmarks whose URL is not `http` or `https` (`javascript:`, `file:`,
`mailto:`, `about:`, `ftp:` and so on), or cannot be parsed, are skipped:
never tagged, and an existing tag is never removed.

## The fail-count rule

A single result is not enough. For each bookmark the tool keeps the number of
consecutive runs that came out dead and the number that came out blocked.
`FAILS_BEFORE_TAG` (default 3) is the threshold for both tags.

* alive: both counts go back to 0, and both tags are removed if carried.
* dead: the dead count goes up by one and the blocked count goes to 0. The
  bot-blocked tag is removed at once, because the site gave a definite answer.
  When the dead count reaches the threshold and the bookmark does not carry
  the dead tag yet, the dead tag is added.
* blocked: the blocked count goes up by one. Nothing else changes until it
  reaches the threshold. Then the bot-blocked tag is added, the dead tag is
  removed if carried, and the dead count goes to 0.
* inconclusive: counts and tags stay exactly as they are.

So a bookmark carries at most one of the two tags after a run, and a change
of tags is sent as a single update per bookmark.

If the URL of a bookmark changes, both counts start again from 0. Tag names
are matched case-insensitively, so `Dead` counts as the dead tag. A tag set by
hand follows the same rules, starting from counts of 0: either tag is removed
as soon as the link answers 2xx; a dead result removes the bot-blocked tag and
leaves the dead tag; a blocked result leaves both tags until the threshold is
reached; an inconclusive result leaves both.

Only these two tags are touched. All other tags of a bookmark are sent back
as they were received.

## Setup

Create an API token in Linkding under Settings, Integrations. The token
belongs to one user, and the tool sees only that user's bookmarks.

Try it first with `--dry-run`. It checks everything and prints what it would
do, but changes no tag and writes no state file:

```sh
export LINKDING_URL=https://linkding.example.com
export LINKDING_TOKEN=your-api-token
python3 linkding_deadlinks.py --dry-run
```

Then run it for real:

```sh
python3 linkding_deadlinks.py
```

### Configuration

All settings are environment variables.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LINKDING_URL` | required | Base URL of your Linkding, with or without a trailing slash. Redirects on the API are not followed, so use the final URL (for example `https://`). |
| `LINKDING_TOKEN` | required | API token. Never printed. |
| `DEAD_TAG` | `dead` | Tag for dead links. |
| `BLOCKED_TAG` | `bot-blocked` | Tag for links that refuse automated visitors. Must differ from `DEAD_TAG` (ignoring case); neither tag may be empty or contain whitespace. |
| `FAILS_BEFORE_TAG` | `3` | Consecutive dead (or blocked) runs before the tag is added. At least 1. |
| `STATE_FILE` | `~/.local/state/linkding-deadlinks/state.json` | Where the counts are kept. The directory is created. |
| `CHECK_DELAY` | `0.5` | Seconds to wait between link checks. A finite number, 0 or more. |
| `CHECK_TIMEOUT` | `20` | Seconds before a link check gives up (inconclusive). A finite number above 0. |
| `USER_AGENT` | `Mozilla/5.0 (compatible; linkding-deadlinks)` | User-Agent sent when checking links. |

The standard `http_proxy`, `https_proxy` and `no_proxy` environment variables
are honoured, both for the link checks and for the calls to Linkding.

### Output

One line per tag added or removed, then one summary line:

```
tagged 42: https://example.com/old-page dead (404)
cleared 17: https://example.org/back dead (200)
tagged 51: https://example.net/members bot-blocked (403)
checked=380 tagged=1 cleared=1 blocked=1 unblocked=0 failing=3 inconclusive=5 skipped=2
```

`tagged` and `cleared` count the dead tag added and removed in this run;
`blocked` and `unblocked` do the same for the bot-blocked tag. `failing` is
the number of bookmarks that came out dead or blocked in this run and got no
tag added (not yet at the threshold, or already tagged). `inconclusive` is the
number of inconclusive results. `skipped` is the number of bookmarks that were
not checked at all. With `--dry-run` the lines start with `[dry-run]` and the
numbers show what would have happened.

The exit code is 0 on success; 1 if Linkding could not be read, a tag update
failed or the state file could not be written; 2 for bad configuration; and
130 if the run was interrupted with Ctrl-C.

### Daily run with cron

Run it once a day. `flock -n` makes sure two runs never overlap:

```cron
17 4 * * * LINKDING_URL=https://linkding.example.com LINKDING_TOKEN=your-api-token flock -n /tmp/linkding-deadlinks.lock python3 /path/to/linkding_deadlinks.py >> /tmp/linkding-deadlinks.log 2>&1
```

With the default of 3 fails, a link must be dead on three days in a row
before it is tagged.

## State file

A small JSON file with, for each bookmark id, its URL, the count of
consecutive dead runs and the count of consecutive blocked runs. It is written
once at the end of a run, atomically. Entries of bookmarks that no longer
exist are dropped. If the file is missing, the counts start from zero. An
entry in an unknown or older shape counts as missing. If the file cannot be
read, a warning goes to stderr and the counts start from zero; nothing is
untagged because of that.

If Linkding cannot be reached, answers 401 or 403, or any page of the bookmark
list fails (this includes a malformed answer, and a server that ignores the
paging offset and keeps promising more pages), the run stops with an error and changes nothing: no
tag, no state. If a single tag update fails, the error is printed, that
bookmark's previous state is kept so the next run retries, the others carry
on, and the exit code is 1. Stopping the run with Ctrl-C or SIGTERM writes no
state; tags already set stay and the next run catches up.

## Limits

* Soft 404s (a page that says "not found" but answers 200) and parked or
  re-sold domains look alive. There is no content inspection.
* A link that is only dead for you (a firewall, a private network) is checked
  from the machine that runs the tool.
* One Linkding user per token. Run it once per user to cover several users.
* Links are checked one after another, with a pause in between. A large
  collection takes a while.
* There is no guard against "too many dead links at once". A broken network
  is harmless because it only produces inconclusive results. But a DNS
  resolver that wrongly says "no such name" for every host would be believed,
  and so would a host firewall that rejects outbound connections (every link
  looks "connection refused"). The fail-count rule delays the damage, and the
  tags come off again on the next good run.
* Updating the tag goes through Linkding's API with only the tag list in the
  request. In Linkding 1.47 this also updates the bookmark's modified date
  (`date_modified`), so tagged and untagged bookmarks move in the "modified"
  order. Nothing else was seen to change.

## Tests

```sh
python3 -m unittest -v
```

The tests run offline against fake servers on 127.0.0.1.

## License

MIT, see [LICENSE](LICENSE).
