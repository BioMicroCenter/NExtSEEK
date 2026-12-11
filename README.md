# NExtSEEK

A Django/Mezzanine extension of the FAIRDOM SEEK platform for active scientific data curation,
with a graph-backed sample database (Neo4j) and an embedded AI assistant, Nessie, for
natural-language questions about samples, assays and projects. This repo brings up the whole
stack in Docker.

## Quick start

```bash
git clone https://github.com/BioMicroCenter/NExtSEEK.git
cd NExtSEEK
./startup.sh install
```

Install generates the database passwords (kept in `docker/db.env` and
`docker/nextseek.env`) and gives the `demo` (admin) and `user` (regular) logins
random passwords, printed once at the end. `./startup.sh install --keep-demo-passwords --demo-passwords-are-public`
keeps the seed's published logins instead (a private laptop only; see `NExtSTEPS.md`).
Open http://localhost:8000 to log in.

To load your own lab's data, the sample types and assays it needs and how Nessie learns them are in
[`themes/NextSeek/docs/your-own-data.md`](themes/NextSeek/docs/your-own-data.md) (on a running site, `/docs/your-own-data/`).

`./startup.sh doctor` runs every prerequisite and health check when something is wrong.

Requirements: Docker Engine 26+ with the Compose plugin 2.26+, and [`uv`](https://docs.astral.sh/uv/).
Disk, RAM and network needs are in [`DEPLOYMENT.md`](DEPLOYMENT.md) §2.1.

> **Going beyond localhost?** Read [`NExtSTEPS.md`](NExtSTEPS.md) first. Rotating the demo
> passwords is the minimum.

## Where to read next

| You want to | Read |
|---|---|
| See how the pieces fit | [`ARCHITECTURE.md`](ARCHITECTURE.md) |
| Deploy, redeploy, roll back or verify a real instance | [`DEPLOYMENT.md`](DEPLOYMENT.md) |
| Harden an install before exposing it | [`NExtSTEPS.md`](NExtSTEPS.md) |
| Understand the repo: every folder, skill and sub-doc | [`CLAUDE.md`](CLAUDE.md) |
| Understand the AI assistant | [`NessieAI/README.md`](NessieAI/README.md) |
| Add your own sample types and assays, and teach Nessie about them | [`themes/NextSeek/docs/your-own-data.md`](themes/NextSeek/docs/your-own-data.md) |
| Read or edit the user docs (the site's `/docs/` pages) | [`themes/NextSeek/docs/README.md`](themes/NextSeek/docs/README.md) |
| Find a cross-cutting doc | [`docs/INDEX.md`](docs/INDEX.md) |
| Report a bug or request a feature | [`docs/ISSUE-CONVENTIONS.md`](docs/ISSUE-CONVENTIONS.md) |
| Look up a `./startup.sh` subcommand | [`startup/README.md`](startup/README.md) |

## License

MIT. See [`LICENSE`](LICENSE).
