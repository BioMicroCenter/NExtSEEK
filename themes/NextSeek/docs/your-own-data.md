# Using NExtSEEK and Nessie for your own data

A new install knows the sample types and assays that came with its seed. Your lab's data may need types and assays it does not have yet. This page says how to check, how to add what is missing, how to keep the repository's context files in step, and how Nessie picks up the change. It ends with one worked example.

Two things make up each definition:

| What | Where it lives | Who edits it |
|---|---|---|
| A sample type | A SEEK sample type whose title is the code (for example `A.PCR`), with its attributes, plus a definition row in NExtSEEK's `sample_types_context` table | SEEK, then the Definitions admin page |
| An assay | A NExtSEEK internal assay, plus a definition row in the `assay_context` table with the same name | The Definitions admin page |

NExtSEEK joins a definition to its SEEK sample type by the title, never by an id, so the SEEK title and the code must match exactly.

## 1. Check what your site already has

* **The catalogs.** The [Sample Types catalog](/seek/sampletypes/) and the [Assays catalog](/seek/assays/) list every definition on your site, with a filter box. A type's detail page is `/seek/sampletypes/<code>/`, for example `/seek/sampletypes/D.PCR/`. See [Sample types](sample-types.md) and [Assays](assays.md).
* **The Definitions admin page.** [Definitions](/seek/admin/definitions/), tab **Needs attention**, lists the SEEK sample types and internal assays that have no definition yet. You need an administrator account. See [Admin pages](admin-pages.md#definitions).
* **The API.** `GET /nextseek_api/definitions/export/` returns the whole catalog in one call, for any signed-in user: the `sample_types` and `assays` rows, the connections seen in the data, the attributes, and `needs_definition`.

```bash
curl -u "<your-login>:<your-password>" "https://<your-site>/nextseek_api/definitions/export/" > definitions-export.json
```

* **The repository.** `context/sample_types.json` and `context/assays.json` hold one row per sample type and per assay. They are a snapshot of the reference production site's catalog, not of yours: a fresh install loads its definitions from the seed in `startup/seed/`, which is older. To know what your own site holds, use the catalogs or the API.

## 2. Add what is missing

All of these steps need an administrator account.

### A new sample type

1. In SEEK, the companion site that runs beside NExtSEEK, create a sample type whose title is the code, and give it the attributes your samples carry. Follow the house rules for required attributes on the [Sample types](sample-types.md#required-and-optional-attributes) page: a UID, a Scientist, and for data types a Parent and the data file fields.
2. Open [Definitions](/seek/admin/definitions/), tab **Needs attention**. The new code is listed under the SEEK sample types with no definition. Click **Create**.
3. On the **Sample types** tab, pick the type and fill in its name, description, tags, **When to use** and **Similar to**, then sort its fields into the required, standard and possible tiers.
4. On the **Clades** tab, assign the type to its clade. See [Sample types](sample-types.md#the-four-clades).
5. To add a field later, use the **Attributes** tab. SEEK itself does not allow this.

### A new assay

1. On the **Assay map** tab of [Definitions](/seek/admin/definitions/), click **Add an internal assay** and give it the assay's name. Connect the SEEK assays that belong to it on the same tab.
2. On **Needs attention**, the new name is listed under the internal assays with no definition. Click **Create**.
3. On the **Assays** tab, fill in its description, tags, other names, **When to use**, **Similar to**, and the sample types it takes and makes. Write those as codes: a comma separates groups and `or` separates alternatives (`TIS or CEL, AB`). The page refuses a code that is not a SEEK sample type on your site.

### What the sync fills in

You write the words and choose each field's tier. The sync keeps the rest of each row current from SEEK, the Clades tab and the data: the SEEK id, the clade, which fields are in the three metadata lists (a field new in SEEK joins the possible tier, a field SEEK requires joins the required tier), the parent and child lists, and the internal assay id. It does this only when `docker/nextseek.env` holds this line, which install does not set:

```bash
NEXTSEEK_GRAPH_SYNC_CONTEXT=write
```

Before you set it, see what the sync would change on your site:

```bash
docker exec nextseek uv run --no-sync python manage.py graph_sync --context --dry-run
```

The app reads `docker/nextseek.env` when its containers start, so recreate both after the edit:

```bash
docker compose up -d --no-deps --force-recreate nextseek web
```

Until then a note at the top of the Definitions page says the sync is off.

## 3. Define them in the context files

The repository's context files are where a definition is written down in git. Each key is the database column name.

| File | Table | One row per | Owned by |
|---|---|---|---|
| `context/sample_types.json` | `sample_types_context` | sample type (`sample_type` code) | your site's database |
| `context/assays.json` | `assay_context` | assay (`assay_name`) | your site's database |
| `context/projects.json` | `projects_context` | project or investigation | the file, edited by hand |
| `context/assay_mappings.json` | `internal_assays` and `assays_internal_assays` | change to the SEEK assay to internal assay map | the file, edited by hand |

The columns of the two definition files:

| Column | `sample_types.json` | `assays.json` |
|---|---|---|
| Key | `sample_type` | `assay_name` |
| Written by people | `name`, `description`, `Tags`, `repository_attributes`, `sampletype_file_link`, `when_to_use`, `similar_types` | `Description`, `Tags`, `Alternative_Assay_Names`, `Required_Parent_Sample_Types`, `Optional_Parent_Sample_Types`, `Children_Sample_Types`, `Critical_Attributes`, `AssociatedRepository`, `AssaySheet_Link`, `Protocols_UIDs`, `Protocols_Phrases`, `when_to_use`, `similar_types` |
| Kept by the sync, from SEEK, the Clades tab and the data | `sampletype_id`, `clade`, `required_metadata`, `standard_metadata`, `possible_metadata_fields`, `parent_sampletypes`, `child_sampletypes`, `associated_assay_parents`, `associated_assay_children` | `internal_assay_id` |

`when_to_use` is plain text ("Use this when ...; use X instead when ..."). `similar_types` is a list of `{"code", "differs"}` pairs: sample type codes in `sample_types.json`, assay names in `assays.json`. Lists such as `Tags` and the metadata fields are comma-separated text. A `null` is an empty cell.

For these two files your site's database is the source of truth: you edit on the Definitions page, then copy the result into git. From the repository root:

```bash
curl -u "<your-login>:<your-password>" "https://<your-site>/nextseek_api/definitions/export/" > /tmp/definitions-export.json
python3 scripts/context_gen.py --emit snapshot --from /tmp/definitions-export.json
python3 scripts/context_gen.py --emit exports --table all
```

`--emit snapshot` rewrites `context/sample_types.json` and `context/assays.json` to hold exactly the rows of the export, keeping each file's column order, so the git diff shows only what changed. A row your site does not hold leaves the files. `--emit exports` then rewrites Nessie's copies in `NessieAI/chat_nextseek/src/chat_nextseek/context/` from them. Commit both in the same change.

!!! warning
    Do not write these two files back over a database by hand. `scripts/context_gen.py --emit update` refuses them unless you pass `--snapshot-copy`, and with it the script deletes every row the file does not name, including definitions made on the site.

`projects.json` and `assay_mappings.json` work the other way round: the file is the source. You edit the file, `scripts/context_gen.py --emit update` turns it into re-runnable SQL, and an administrator applies that SQL to the `dmac` database after a backup.

`context/README.md` and `scripts/README.md` (group C) are the full reference for the generator, the hand-owned files and the review rules.

## 4. How Nessie picks them up

Nessie reads the definitions in two places.

* **The app.** It rewrites its copies of the catalog from your site's database when it starts, at most once per UTC day per container. A new container always refreshes, because the marker that records the day's refresh lives inside the container. A running app keeps what it read at its start, so a definition saved on the Definitions page reaches these copies when `web` and `nextseek` are next recreated (a rebuild does this) or start on a later UTC day.
* **Nessie's Claude Code container (`cc-agent`).** Its image copies some context files out of the checkout when it is built and never refreshes them: of the generated catalog files, `min_sampletypes_db.json` and `projects_db.json`, plus `capabilities.md` (the full list is `CANONICAL_CONTEXT_FILES` in `startup/lib/layout.py`). After you commit new exports, rebuild both images:

```bash
./startup.sh rebuild
./startup.sh rebuild --component cc-agent
```

If you skip the second rebuild, the stack health check `cc-agent context` fails and names the files that differ.

## 5. A worked example: PCR reads and PCR values

The reference catalog splits PCR work into a run and an analysis. The run, assay `Polymerase Chain Reaction (PCR)`, takes `RNA` or `DNA` and makes `D.PCR` data files. The analysis, assay `PCR Analysis`, takes `D.PCR` and makes `A.PCR` values. Here are the rows as `context/sample_types.json` and `context/assays.json` hold them, trimmed to the columns this page discusses.

`A.PCR`, the analysis type:

```json
{
  "sample_type": "A.PCR",
  "sampletype_id": null,
  "name": "PCR Analysis",
  "clade": null,
  "Tags": "PCR analysis, qPCR analysis, A.PCR, delta-delta Ct, ddCt, fold change, relative expression, relative quantification, absolute quantification, copy number, ddPCR analysis, Sanger analysis, standard curve",
  "required_metadata": null,
  "parent_sampletypes": null,
  "when_to_use": "Use this when the paper reports a value computed from qPCR, ddPCR or Sanger reads (a fold change, relative expression, copies per sample); use D.PCR for the Ct values and curves as read, and A.GEX for expression values from sequencing or arrays.",
  "similar_types": [
    {
      "code": "D.PCR",
      "differs": "D.PCR holds the Ct values, curves, droplet counts and traces as read; A.PCR holds the values computed from them."
    },
    {
      "code": "A.GEX",
      "differs": "A.GEX is expression values from sequencing or arrays; A.PCR is expression or copy values computed from PCR reads."
    }
  ]
}
```

`PCR Analysis`, the assay that makes it:

```json
{
  "assay_name": "PCR Analysis",
  "internal_assay_id": null,
  "Tags": "PCR analysis, qPCR analysis, delta-delta Ct, relative quantification, absolute quantification, ddPCR analysis",
  "Required_Parent_Sample_Types": "D.PCR",
  "Children_Sample_Types": "A.PCR",
  "when_to_use": "Use this when values are computed from qPCR, ddPCR or Sanger reads (A.PCR). Use Polymerase Chain Reaction (PCR) instead for the run that makes the reads (D.PCR), and Gene Expression Analysis for expression from sequencing reads."
}
```

Both rows also carry a `description` (`Description` for the assay), left out here for length.

Every column the sync keeps is `null` in these two rows. The sync writes them only on a site where SEEK has a sample type titled `A.PCR`, an internal assay named `PCR Analysis` exists, and the sync is switched on. `D.PCR`, the type the run makes, has those columns filled:

```json
{
  "sample_type": "D.PCR",
  "sampletype_id": 116,
  "name": "PCR Sequencing Data File",
  "clade": "Raw",
  "required_metadata": "UID, File_PrimaryData, Link_PrimaryData, Checksum_PrimaryData, Scientist, Parent",
  "standard_metadata": "Protocol, Repository, RepositoryID, ExtractionKit, SynthesisKit, PrimerSource, Instrument, NormalizationGene, QuantificationMethod, GeneTargets",
  "possible_metadata_fields": "Type, PrimerSequences, Publish_uri, Software, Notes, Name, DOI, PMID",
  "parent_sampletypes": "RNA, DNA",
  "associated_assay_parents": "Polymerase Chain Reaction (PCR)"
}
```

Its assay, `Polymerase Chain Reaction (PCR)`, has `"internal_assay_id": 137`, `"Required_Parent_Sample_Types": "RNA or DNA"` and `"Children_Sample_Types": "D.PCR"`.

To add the analysis on your own site, end to end:

1. In SEEK, create a sample type titled `A.PCR` with a UID, a Scientist, a Parent and the data file fields.
2. On [Definitions](/seek/admin/definitions/), **Needs attention**, click **Create** beside `A.PCR`. On **Sample types**, paste its name, description, tags and **When to use** from the row above, and write **Similar to** one line per type, as in the box below this list.
3. On **Assay map**, add the internal assay `PCR Analysis`. On **Needs attention**, click **Create** beside it. On **Assays**, set its parents to `D.PCR` and its children to `A.PCR`, and paste its text.
4. On **Clades**, put `A.PCR` in the Analyzed clade. With `NEXTSEEK_GRAPH_SYNC_CONTEXT=write`, the sync then fills in `sampletype_id`, `clade`, the metadata lists and `internal_assay_id`, the way the `D.PCR` row above has them.
5. Save the export, run `--emit snapshot` and `--emit exports`, and commit the changed files.
6. Run `./startup.sh rebuild` and `./startup.sh rebuild --component cc-agent`. The first one recreates `web` and `nextseek`, so the app's copies refresh too.

The **Similar to** box for `A.PCR` in step 2:

```
D.PCR | D.PCR holds the Ct values, curves, droplet counts and traces as read; A.PCR holds the values computed from them.
A.GEX | A.GEX is expression values from sequencing or arrays; A.PCR is expression or copy values computed from PCR reads.
```
