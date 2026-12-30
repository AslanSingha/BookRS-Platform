# Koha, running it for BookRS-Platform

One Koha instance backs this project: koha-testing-docker
([ktd](https://gitlab.com/koha-community/koha-testing-docker)), OPAC on
`localhost:8080`, staff interface on `localhost:8081`, database
`koha_kohadev` in the `kohadev-db-1` container. The platform reads that
database, read-only (`bookrs/ingestion/koha_db.py`, `direct.py`); the
BookRS plugin (`koha-plugin/`) puts the recommendations in the OPAC.
This file records how to run the instance and the defects that cost time.

---

## Starting it, with the platform

After a PC restart, or whenever Koha is down. From 28 December 2026 Koha
starts through [`tools/ktd/resume.sh`](../tools/ktd/resume.sh), added with
ktd's own `-f` option by [`tools/ktd/resume.yml`](../tools/ktd/resume.yml):
a container that has been set up once starts its services only, on its
existing Zebra index, in about a minute; Docker also brings Koha back by
itself when Windows starts. Only a **new** container runs ktd's full setup
and rebuilds the index (about 3 hours), and then part 2 below is needed.

```bash
# 1. The platform, then Koha. Always this same ktd command: a ktd command
#    without resume.yml describes another container, and Docker replaces
#    this one (a full setup and re-index).
cd ~/projects/BookRS-Platform && docker compose up -d && docker compose --profile schedule up -d
BOOKRS_DIR=$PWD ktd --persistent-db -f "$PWD/tools/ktd/resume.yml" up -d
for i in $(seq 1 30); do docker exec kohadev-koha-1 test -e /ktd_ready 2>/dev/null && break; sleep 10; done
if docker exec kohadev-koha-1 test -e /ktd_ready 2>/dev/null; then
  echo "Koha ready"; tools/demo.sh check
elif docker logs kohadev-koha-1 2>&1 | grep -q "running ktd's run.sh"; then
  echo "A new container: full setup and re-index running (about 3 hours). Run part 2 when the OPAC answers."
else
  echo "Koha did not start:"; docker logs --tail 20 kohadev-koha-1 2>&1
fi
```

If Docker has already brought Koha back after a restart, part 1 finds it
running and changes nothing.

```bash
# 2. Only after a full setup (a new container): what a new container lacks
#    is the plugin's files, RESTBasicAuth, the time zone, the two search
#    settings ("Keyword search crashes on its facets" below) and the log
#    ownership. Then restart Plack, so the plugin's routes are registered.
#    Safe to run while the Zebra rebuild is still going, and safe to repeat.
D=$(docker exec kohadev-koha-1 bash -c "grep -m1 -o '<pluginsdir>[^<]*' /etc/koha/sites/kohadev/koha-conf.xml | sed 's/<pluginsdir>//'") && \
docker cp koha-plugin/Koha/. "kohadev-koha-1:$D/Koha/" && docker exec kohadev-koha-1 chown -R kohadev-koha: "$D/Koha" && \
docker exec kohadev-koha-1 koha-shell kohadev -c "perl /kohadevbox/koha/misc/devel/install_plugins.pl" && \
docker exec kohadev-koha-1 koha-mysql kohadev -e "UPDATE systempreferences SET value='1' WHERE variable='RESTBasicAuth';" && \
docker exec kohadev-koha-1 sed -i 's#<timezone>.*</timezone>#<timezone>Asia/Phnom_Penh</timezone>#' /etc/koha/sites/kohadev/koha-conf.xml && \
docker exec kohadev-koha-1 bash -c 'f=/etc/koha/sites/kohadev/koha-conf.xml; sed -i "s#<use_zebra_facets>1</use_zebra_facets>#<use_zebra_facets>0</use_zebra_facets>#" $f; grep -q zebra_connection_timeout $f || sed -i "s#<use_zebra_facets>0</use_zebra_facets>#&\n <zebra_connection_timeout>120</zebra_connection_timeout>#" $f' && \
docker restart kohadev-memcached-1 && \
docker exec kohadev-koha-1 chown -R kohadev-koha:kohadev-koha /var/log/koha/kohadev && \
docker exec kohadev-koha-1 koha-plack --restart kohadev && sleep 30 && \
tools/demo.sh check
```

All of part 2 lives in the container's own filesystem and in the database,
so a container that is only stopped and started keeps it: after a resumed
start part 2 is not needed. A plugin change (a new `koha-plugin/` version)
still needs its first three lines and the Plack restart.

`tools/demo.sh check` ends with `Ready.` when Koha, the plugin, the API and
the scheduler all answer. A plugin `HTTP 000` in the first minute after a
Plack restart is Koha still warming up: check again.

During a full setup, the OPAC answers once part 2 has fixed the log
ownership; see "A new container rebuilds the search index" below.

When the demo is hosted ([`hosting.md`](hosting.md)), nothing more is
needed: Tailscale and its two public addresses come back by themselves with
Windows.

## Bringing it down

There is no safe stop. `ktd down` removes the containers *and the volumes*,
so the database is recreated from scratch on the next `ktd up`: the UCSD
catalogue, its patrons and every rating would be gone. Never use it.

Before anything risky, dump the database, and confirm the database
container is actually running before trusting the dump:

```bash
docker ps --filter 'name=kohadev-db-1' --format '{{.Names}}\t{{.Status}}'
docker exec kohadev-db-1 mariadb-dump -uroot -ppassword koha_kohadev | gzip \
  > ~/koha-backups/koha_kohadev-$(date +%F).sql.gz
ls -lh ~/koha-backups/
```

---

## Defects and workarounds

### `docker start` on a stopped ktd container always fails

**Symptom.** The container exits within a minute of `docker start`, with
exit code 1 or 255. `docker logs` ends at "User kohadev-koha already
exists."

**Cause.** ktd's entrypoint replays the whole provisioning sequence on every
container start, and that sequence is not idempotent. `koha-create` finds
the instance already present, returns non-zero, and the container dies.

**Fix (28 December 2026).** `tools/ktd/resume.sh` replaces the entrypoint
through `tools/ktd/resume.yml`: it runs ktd's `run.sh` only in a container
with no finished setup (no `/ktd_ready`), and otherwise starts the services
alone (Docker rewrites `/etc/hosts` and the hostname at each start, so it
writes them again, and it clears pid files left by an unclean stop). Before
it, the only way through was removing the container, which cost the Zebra
rebuild below.

### MariaDB 11.8 dropped the `mysql` compatibility symlinks

**Symptom.** `docker exec kohadev-db-1 mysql ...` fails with
`exec: "mysql": executable file not found in $PATH`. Same for `mysqldump`.

**Cause.** The MariaDB image moved to 11.8, which removed the `mysql` and
`mysqldump` names in favour of `mariadb` and `mariadb-dump`.

**Workaround.** Use the new names, or use `koha-mysql` inside the Koha
container, which reads the instance config and is unaffected:

```bash
docker exec kohadev-db-1 mariadb -uroot -ppassword -N -e 'SELECT 1;'
docker exec kohadev-koha-1 koha-mysql kohadev -e 'SELECT 1;'
```

### A system preference changed in the database is served stale

Koha reads system preferences through memcached, so a value changed with
SQL can keep its old effect until the cache is flushed. Restart memcached,
then Plack, after any such change (step 2 above does).

---

## Restarting an instance that already has data

Four defects sit between a host restart and a working Koha. Each was met in
sequence on 31 October 2026, and three of the four report a cause that is not
the real one.

### `ktd up` destroys the premise, then refuses

Plain `ktd up` means *fresh instance, fresh database*. Against an instance that
already holds a catalogue it fails:

```
Database is not empty! at /kohadevbox/misc4dev/do_all_you_can_do.pl line 89.
koha-1 exited with code 11
```

The message describes the database as the problem. The database is fine; the
startup script is the one making an assumption no longer true.

**Use `ktd --persistent-db up`.** That flag pulls in
`compose/persistent_db.yml`, which sets `USE_EXISTING_DB: yes` in the
container's environment, and `run.sh` passes `--use-existing-db` through to
`do_all_you_can_do.pl`. The startup then reports `Reusing existing database`
and carries on.

Setting `USE_EXISTING_DB=yes` in `env/defaults.env` does **not** work. The
variable is read there by nothing; it reaches the container only through the
compose overlay. `docker inspect kohadev-koha-1` shows it empty despite the
file saying otherwise, which is how to tell the difference.

### A failed attempt poisons the next one

A run that fails after `koha-create` has partially executed leaves
`/etc/koha/sites/kohadev` and the `kohadev-koha` system user inside the
container. The next run — even with the right flag — fails differently:

```
User kohadev-koha already exists.
koha-1 exited with code 1
```

This is the same non-idempotent provisioning that makes `docker start` fail,
reached by another route. The container has to be removed, not restarted:

```bash
docker rm -f kohadev-koha-1
ktd --persistent-db up
```

The database volume (`kohadev_db-data`) is separate and is not touched by
removing the container.

### Two log files come back owned by root

Apache creates `opac-error.log` and `intranet-error.log` before ktd's
`[logs] Chowning logs` step runs, so those two end up root-owned while every
other file in the directory belongs to `kohadev-koha`.

Nothing fails at startup. The failure arrives later, from anything running
under `koha-shell`:

```
{UNKNOWN}: Can't open /var/log/koha/kohadev/opac-error.log (Permission denied)
at /usr/share/perl5/Log/Log4perl/Appender/File.pm line 151.
at /kohadevbox/koha/Koha/Patron.pm line 446
```

The trace points at `Koha::Patron`, which is not where the problem is.

```bash
docker exec kohadev-koha-1 chown -R kohadev-koha:kohadev-koha /var/log/koha/kohadev/
```

Worth running after every recreate, before anything that uses `koha-shell`.

### `docker cp` into `/tmp` reports success and writes nowhere

This is the worst of the four, because it does not fail.

```bash
docker cp plan.tsv kohadev-koha-1:/tmp/plan.tsv
# Successfully copied 11.4kB (transferred 13.3kB) to kohadev-koha-1:/tmp/plan.tsv
docker exec kohadev-koha-1 ls -la /tmp/plan.tsv
# ls: cannot access '/tmp/plan.tsv': No such file or directory
```

`/tmp` in the ktd container is a tmpfs mount:

```
tmpfs on /tmp type tmpfs (rw,nosuid,nodev,noexec,relatime)
```

`docker cp` writes into the container's own filesystem layer, and the mount
hides what it wrote. The copy succeeded; the file is simply not visible at
that path to anything inside the container.

**Use `/kohadevbox`.** It is a real path, and a file copied there lands owned
by `kohadev-koha`, which is the user `koha-shell` becomes:

```bash
docker cp plan.tsv kohadev-koha-1:/kohadevbox/plan.tsv
docker exec kohadev-koha-1 ls -la /kohadevbox/plan.tsv
# -rw-r--r-- 1 kohadev-koha kohadev-koha 11444 /kohadevbox/plan.tsv
```

The symptom of getting this wrong is a script that cannot open a file you
watched being copied successfully.

### The sequence that works

```bash
# 1. remove any half-provisioned container, keeping the database volume
docker rm -f kohadev-koha-1 2>/dev/null

# 2. bring the instance up against its existing database
cd ~/projects/koha-testing-docker && ktd --persistent-db up

# 3. once "koha-testing-docker has started up", fix the log ownership
docker exec kohadev-koha-1 chown -R kohadev-koha:kohadev-koha /var/log/koha/kohadev/

# 4. verify the catalogue survived and the OPAC answers
docker exec kohadev-db-1 mariadb -uroot -ppassword -N -e \
  'SELECT COUNT(*) FROM koha_kohadev.biblio; SELECT COUNT(*) FROM koha_kohadev.ratings;'
curl -s -o /dev/null -w 'opac: %{http_code}\n' http://localhost:8080/cgi-bin/koha/opac-main.pl
```

### What these four have in common

Three of the four report a cause that is not the real one: the database is
blamed for a missing flag, `Koha::Patron` for a file permission, and nothing
at all is blamed for the copy that went nowhere. Only the duplicate-user
message says what it means.

That is the ordinary condition of integrating with software of this age, and
it is why this file exists.

### A new container rebuilds the search index

A new container has an empty Zebra index, so the start-up exports and
indexes every record before Koha's own keyword search works. On 30 November
2026, with the full 883,545-record catalogue, the export took 2 h 34 min and
the indexing 23 min, just under 3 hours in all, on one CPU core; the GPU
plays no part. While it runs:

- the OPAC answers once part 2 has fixed the log ownership, and the BookRS
  rows and meaning search work, since they come from the platform;
- Koha's keyword search returns nothing or only part of the catalogue;
- a page that answers `500` with `Can't open /var/log/koha/kohadev/opac-error.log
  (Permission denied)` in `plack-error.log` is the root-owned log files again
  ("Two log files come back owned by root" above): run the `chown` and the
  Plack restart.

Until 28 December 2026 every PC restart meant a new container (the
duplicate-user defect above), so a restart cost an afternoon at this
catalogue size. With `tools/ktd/resume.sh` only a new container pays it: the
first start with `resume.yml`, or after the Koha image changes.

### Keyword search crashes on its facets

**Symptom.** Some keyword searches in the OPAC answer "No results found!",
"You did not specify any search criteria" and a yellow box: `Can't call
method "raw" on an undefined value at /kohadevbox/koha/C4/Search.pm line 784`.
The same search can work once and crash the next time. On 30 December 2026
"the school of wizard" did; "school of wizard" mostly did not.

**Cause, measured.** Line 784 is in `_get_facet_from_result_set`: Koha asks
Zebra for each "Refine your search" facet (Topics, Authors, Collections…) and
calls `->raw` on the answer before checking that there is one. With
`use_zebra_facets` 1, Zebra counts each facet over its whole index. Timed
call by call (a wrapper around ZOOM, command-line run of `opac-search.pl`):

| Zebra call | school of wizard | the school of wizard |
|---|---|---|
| the search itself | 0.22 s | 0.78 s |
| Topics facet (`su-to`) | 8.6 s | **29.0 s** |
| Authors facet (`au`) | 5.7 s | 18.7 s |
| Collection facet (`ccode`) | 2.4 s | 8.0 s |

Koha's limit for one Zebra request is `zebra_connection_timeout`, 30 s when
the config does not set it (`C4/Context.pm`). A facet at 29 s finishes or
not depending on what else Zebra is doing and how much of its index is in
memory (about 16 GB of index; WSL gives Docker half the PC's memory, 15.5 GB
of 32 GB). Past the limit Zebra hands back nothing and line 784 dies. The
query, the index and the search settings are not the cause: run directly,
both searches return 380 records and every facet.

**Fix (30 December 2026).** Two lines in the container's own
`/etc/koha/sites/kohadev/koha-conf.xml`, then a Plack restart:

- `<use_zebra_facets>0</use_zebra_facets>`: Koha counts the facets itself,
  from the records it fetched for the page (`maxRecordsForFacets`, 20).
  The results are unchanged; the sidebar counts cover those records rather
  than every match. Raise `maxRecordsForFacets` for fuller counts.
- `<zebra_connection_timeout>120</zebra_connection_timeout>`: a margin for
  the slowest searches.

After it "the school of wizard" takes 1.9 s (61 s before). Searches that are
whole sentences of common words stay slow (12-20 s for "a boy who discovers
he is a wizard"): fuzzy matching, stemming and truncation expand every word.
That is Koha's keyword search at this catalogue size; search by meaning
answers the same sentence in 0.2 s. A new container starts without the two
lines; part 2 of the start-up writes them again. To undo by hand, the copy
made on 30 December is `koha-conf.xml.bak` beside the file:

```bash
docker exec kohadev-koha-1 bash -c 'cp /etc/koha/sites/kohadev/koha-conf.xml.bak /etc/koha/sites/kohadev/koha-conf.xml && koha-plack --restart kohadev'
```

### Records deleted without indexing stay in the search index

`DelBiblio($biblionumber, { skip_record_index => 1 })` removes a record
without telling Zebra, which is much faster for a batch. It needs a full
rebuild afterwards, or Zebra keeps the deleted records. On 28 November 2026
28,000 duplicate records left by an interrupted import were deleted this way
and no rebuild followed; Koha's keyword search then gave answers the
database could not explain (a single hit for "school of wizard" on a record
that does not contain "school"). The rebuild, about 2 h 10 min for 889,501
records:

```bash
docker exec kohadev-koha-1 koha-rebuild-zebra -f -b -v kohadev
```

The platform is unaffected either way: it reads Koha's `biblio` table, not
the index. Afterwards check that Zebra's server is up, start it if not, and
only then restart Plack (Plack's workers keep the connections they opened):

```bash
docker exec kohadev-koha-1 pgrep -a zebrasrv || docker exec kohadev-koha-1 koha-zebra --start kohadev
docker exec kohadev-koha-1 koha-plack --restart kohadev
```

On 30 December the server was found stopped after the rebuild and
`koha-zebra --restart` did not start it (it printed nothing); `--start` did.
Its logs (`zebra-error.log`, `zebra-output.log`) were empty, so why it had
stopped is not known.

### The time zone does not survive a recreate

The time zone is set in the container's own
`/etc/koha/sites/kohadev/koha-conf.xml` (`<timezone>Asia/Phnom_Penh</timezone>`,
29 November 2026), and a new container starts from ktd's default. Part 2 of
the start-up sets it again. The platform reads Koha in a UTC session
whatever zone Koha is set to, so a recreate that forgets the setting changes
only the times Koha shows, never the platform's data.

### `RESTBasicAuth` does not survive a recreate

Logging in to Koha's REST routes with a username and password (as
`tools/demo.sh list` and `search` do, through the plugin's routes) needs
Koha's `RESTBasicAuth` preference enabled, and recreating the instance
resets it: `ktd --persistent-db up` reuses a database rather than
provisioning one. The symptom is a login refused with a password that
worked yesterday. Step 2 of the start-up sets it again.

```bash
docker exec kohadev-koha-1 koha-mysql kohadev -e \
  "UPDATE systempreferences SET value='1' WHERE variable='RESTBasicAuth';"
docker restart kohadev-memcached-1
docker exec kohadev-koha-1 koha-plack --restart kohadev
```

The memcached restart is not optional: Koha reads preferences through
memcached, so a correct value in the database is served stale until the cache
is cleared. `nc` is not installed in the memcached container, so a `flush_all`
over netcat fails and restarting the container is the reliable form.

This belongs in the restart sequence above, between fixing the log ownership
and verifying the endpoint.
