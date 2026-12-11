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
core is recreated, by the steps below.

SEEK search returns missing or no results from step 2 until the reindex has finished, so
pick a quiet time.

1. Write down how many records of each type the index holds now, to compare with in step 6:

   ```bash
   docker compose exec solr curl -s 'http://localhost:8983/solr/seek/select?q=*:*&rows=0&facet=true&facet.field=class_name&facet.mincount=1'
   ```

2. Remove the `solr` container. Stopping it is not enough: Docker refuses to remove a
   volume that a stopped container still uses.

   ```bash
   docker compose rm -sf solr
   ```

3. Find this instance's volume name. It is `seek-solr-data` with the instance's
   `INSTANCE_PREFIX` in front; on a host that runs two instances, the bare name is the
   other instance's index.

   ```bash
   docker compose config | grep 'name:.*seek-solr-data'
   ```

   Remove that volume and create it again with the same name (the index is regenerable;
   nothing to back up):

   ```bash
   docker volume rm <that name>
   docker volume create <that name>
   ```

4. `docker compose up -d --no-deps solr` and wait for it to report healthy. Healthy means
   the core answers, not that it runs the new config or holds any records.
5. `docker compose exec seek bundle exec rake seek:reindex_all`, then let `seek_workers`
   drain the reindex jobs.
6. Check that the reindex worked. An empty job queue does not show it: SEEK logs a reindex
   job that fails or passes its 2-hour limit, and drops it from the queue. Repeat the count
   from step 1: no type may be missing or lower than before (if the index was already
   incomplete, compare with what SEEK itself lists). Then look for logged failures (no
   output is good):

   ```bash
   docker compose exec seek_workers grep 'Error executing job for ReindexAllJob' log/production.log
   ```

   If either check fails, fix the cause and repeat step 5.

Upstream's instructions: https://docs.seek4science.org/tech/docker/docker-compose (Solr).
The volume removal is outside what the deploy skill does on a box, so it needs the
operator's approval each time (`DEPLOYMENT.md` §3.2).

## Updating to a new SEEK release

Replace `solr/seek/conf/` with the same folder from the new upstream tag, change the tag
named above, compare the `solr` service in upstream's `docker-compose.yml` with ours, and
apply the change on each box as above.
