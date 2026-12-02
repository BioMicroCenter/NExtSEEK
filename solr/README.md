# `solr/`

## What this is

SEEK's Solr core configuration, vendored unchanged from upstream SEEK
(`seek4science/seek`, tag `v1.18.6`, folder `solr/seek/conf/`). The compose service
`solr` runs the stock `solr:8.11.4` image and mounts `solr/seek/conf/` as
`/opt/solr/server/solr/configsets/seek_config/conf`, the layout upstream's own
`docker-compose.yml` uses from SEEK 1.18 on. Before this, the stack ran
`fairdom/seek-solr:8.11`, which baked an older copy of the same config into the image.

Nothing here is NExtSEEK code. Do not edit these files by hand: SEEK's indexing code
expects the fields upstream's schema declares.

## Surface

| Path | Used by | What it is |
|---|---|---|
| `solr/seek/conf/` | compose service `solr`, which mounts it as the `seek_config` configset | the `seek` core's configset: `schema.xml`, `solrconfig.xml`, word lists and `lang/` |

## How a config change takes effect

`solr-precreate seek` copies the configset into the `seek-solr-data` volume only when the
core does not exist yet. A changed file here does nothing to a running box until the
core is recreated:

1. Stop `solr` and remove `seek-solr-data` (the index is regenerable; nothing to back up),
   then create the external volume again with the same name.
2. `docker compose up -d --no-deps solr` and wait for it to report healthy.
3. `docker compose exec seek bundle exec rake seek:reindex_all`, then let `seek_workers`
   drain the reindex jobs.

Upstream's instructions: https://docs.seek4science.org/tech/docker/docker-compose (Solr).
The volume removal is outside what the deploy skill does on a box, so it needs the
operator's approval each time (`DEPLOYMENT.md` §3.2).

## Updating to a new SEEK release

Replace `solr/seek/conf/` with the same folder from the new upstream tag, change the tag
named above, compare the `solr` service in upstream's `docker-compose.yml` with ours, and
apply the change on each box as above.
