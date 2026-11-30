# CLI Reference

Complete reference for every CLI command provided by `odoo-mcp`.
All commands output JSON to stdout and are pipeable with `jq`.

!!! tip "Global options"
    All data commands accept `--profile / -p` to target a specific environment
    (uses the default profile if omitted).

---

## Profile Management

### `add-profile`

Interactive wizard to register a new Odoo instance.

```bash
# Interactive mode
odoo-mcp add-profile

# Non-interactive (all flags)
odoo-mcp add-profile \
  --name prod \
  --url https://odoo.example.com \
  --database mydb \
  --user admin \
  --password secret
```

### `list-profiles`

```bash
odoo-mcp list-profiles          # human-readable
odoo-mcp list-profiles --json   # JSON array
```

### `edit-profile`

Only the specified fields are updated; others remain unchanged.

```bash
odoo-mcp edit-profile prod --url https://new.example.com
```

### `remove-profile`

```bash
odoo-mcp remove-profile staging
```

### `set-default`

```bash
odoo-mcp set-default prod
```

### `test`

```bash
odoo-mcp test -p prod
```

### `run` — Start the MCP Server

```bash
odoo-mcp run           # all profiles available
odoo-mcp run -p prod   # locked to a single profile
```

---

## Data Operations

### `search-read`

| Flag | Short | Default | Description |
|------|-------|---------|-------------|
| `--model` | `-m` | *(required)* | Model name |
| `--domain` | `-d` | `[]` | Filter domain |
| `--fields` | `-f` | all | Comma-separated fields |
| `--limit` | `-l` | `100` | Max records |
| `--offset` | | `0` | Records to skip |
| `--order` | | `""` | Sort order |

Returns a **pagination envelope** with `records`, `total`, `has_more`, `next_offset`.

```bash
odoo-mcp search-read -m res.partner \
  --domain "[('is_company', '=', True)]" \
  --fields "name,email,phone" \
  --limit 10 \
  -p prod
```

### `read-group`

Group records and compute aggregates on the server: one row per group
instead of reading the records and adding them up. Same result keys on
Odoo 17, 18 and 19+.

| Flag | Short | Default | Description |
|------|-------|---------|-------------|
| `--model` | `-m` | *(required)* | Model name |
| `--groupby` | `-g` | *(empty)* | Comma-separated groupby specs (`partner_id,date:month`); empty returns one row with the totals |
| `--aggregates` | | `__count` | Comma-separated `field:agg` and/or `__count` |
| `--domain` | `-d` | `[]` | Filter domain |
| `--having` | | *(none)* | Domain over the aggregates, to keep only some groups. Odoo 19+ only |
| `--order` | | *(none)* | Sort over groupby specs or aggregates |
| `--limit` | `-l` | `80` | Maximum number of groups |
| `--offset` | | `0` | Groups to skip |
| `--format` | `-F` | `json` | `json`, `compact`, `table`, `html` or `csv` |
| `--profile` | `-p` | *(default)* | Profile to use |

```bash
odoo-mcp read-group -m account.move -g partner_id --aggregates "amount_total:sum,__count" \
    -d "[('state', '=', 'posted')]" --order "amount_total:sum desc" -l 10
```

### `write`

```bash
odoo-mcp write -m res.partner \
  --ids "1,2,3" \
  --values '{"phone": "+52 555 1234"}' \
  -p prod
```

### `create`

```bash
odoo-mcp create -m res.partner \
  --values '{"name": "Alice", "email": "alice@example.com"}' \
  -p prod
```

### `export-records`

Native Odoo `export_data`. Returns a **pagination envelope**.
Use `field/id` syntax for External IDs of relational fields.

| Flag | Short | Default | Description |
|------|-------|---------|-------------|
| `--model` | `-m` | *(required)* | Model name |
| `--fields` | `-f` | `id,name` | Fields to export |
| `--domain` | `-d` | `[]` | Filter domain |
| `--limit` | `-l` | `500` | Max records |
| `--offset` | | `0` | Records to skip |

```bash
odoo-mcp export-records -m res.partner \
  --fields "id,name,country_id/id" \
  --domain "[('active', '=', True)]" \
  -p prod
```

### `import-records`

Native Odoo `load`. Updates records with matching External IDs; creates new ones otherwise.

```bash
odoo-mcp import-records -m res.partner \
  --fields "id,name,phone" \
  --rows '[{"id": "base.res_partner_1", "name": "Updated", "phone": "12345"}]' \
  -p prod
```

### `execute-kw`

```bash
# Confirm a sale order
odoo-mcp execute-kw -m sale.order \
  --method action_confirm \
  --args "[[42]]" \
  -p prod

# Send an email with kwargs
odoo-mcp execute-kw -m mail.mail \
  --method send \
  --args "[[123]]" \
  --kwargs '{"force_send": true}' \
  -p prod
```

### `get-version`

```bash
odoo-mcp get-version -p prod
```

### `list-models`

```bash
odoo-mcp list-models --search partner -p prod
```

### `list-fields`

```bash
odoo-mcp list-fields -m account.move -p prod
```

### `studio-export`

```bash
# Ask before writing (terminal), or confirm with --yes in scripts
odoo-mcp studio-export -p prod -o customizations.zip
odoo-mcp studio-export -p prod -o customizations.zip --yes
```

Saves the Odoo Studio customizations as a ZIP file. Odoo serves this archive
from the `/web_studio/export` web controller, not over RPC, so the command opens
a web session with the profile's password, downloads the archive, and closes the
session. The result reports the path and the size; never the password or the
session cookie. Error messages are fixed text with secrets redacted: Odoo's
response bodies and headers are never quoted. While it runs, every DEBUG and
INFO log record of the process is dropped (`logging.disable`), because those
records of the HTTP stack carry request data such as the session cookie, also
when a single child logger is set to DEBUG; the previous setting is restored
afterwards.

- **Writes transient records.** The controller needs a `studio.export.wizard`
  id. Creating it makes Odoo fill it with `studio.export.wizard.data` rows, one
  per Studio record to export. The command deletes the wizard and exactly those
  rows after the download, and reports `leftover_wizard_id` or
  `leftover_wizard_data_ids` (also on stderr when the export fails) if a
  deletion fails. A `granular` profile needs `studio_export` in
  `allowed_operations`.
- **Refuses a database without Studio customizations.** When the
  `studio_customization` module does not exist, Studio holds nothing to export
  and the controller would create that module, so the command stops before any
  write.
- **Needs a password.** Odoo checks the web login as interactive and accepts
  only the user's password there; an API key that works for JSON-2 is refused.
  API-key-only profiles are rejected before anything is written.
- **Needs an administrator without two-factor login.** The controller answers
  403 to users without administrator rights. A two-factor login opens only a
  pre-login session, which grants no access and expires on the server; the
  result says so.
- **Reports the session close.** If Odoo does not confirm that the web session
  was destroyed, the result carries a `warning` instead of claiming it closed.
- **Atomic output.** An expired session answers with the HTML login page; the
  command refuses anything that is not a ZIP and leaves no file behind.

It is a CLI command and not an MCP tool on purpose: over `serve`, a tool would
write the archive on the server's disk, not the caller's.

---

## Plugins & Skills

Manage the agentic skills bundled with the package. `plugins` is the
canonical group; `skills` is a full alias.

### `plugins list`

```bash
odoo-mcp plugins list
```

### Claude Code (plugin — recommended)

Claude Code does not use flat skill copies: it installs `odoo-mcp` as a
standard plugin from the Vauxoo AI marketplace, which auto-discovers this
repository. Inside Claude Code run:

```text
/plugin marketplace add https://git.vauxoo.com/ai/marketplace.git
/plugin install odoo-mcp@vauxoo-ai
```

For the stable channel (latest release tag instead of `main`):

```text
/plugin marketplace add https://git.vauxoo.com/ai/marketplace.git#stable
/plugin install odoo-mcp@vauxoo-ai-stable
```

The plugin brings the skills **and** registers the `odoo` MCP server by
running `odoo-mcp run`, so the package must be installed and on `PATH`
(`uv tool install odoo-mcp-multi`, `pipx install odoo-mcp-multi` or
`pip install odoo-mcp-multi`, plus the PATH step the README describes).
Without it the skills still load; only the MCP server shows as failed in `/mcp`.

`odoo-mcp plugins install claude` no longer copies files: it offers to
remove a flat install left by earlier versions (which would duplicate the
plugin's skills) and prints the commands above.

### `plugins install`

Copies the bundled skills (and, for `antigravity`/`agy`, the
`plugin.json` manifest) into the agent's directory. Use `--force` to
overwrite an existing install — for example right after upgrading the
package — and `--symlink` to link into the package source instead of
copying (dev mode; note the Antigravity IDE does not discover symlinked
skills).

```bash
odoo-mcp plugins install antigravity          # full plugin: manifest + skills
odoo-mcp plugins install agy                  # alias of antigravity (same plugin)
odoo-mcp plugins install agents               # ~/.agents/skills (cross-agent standard)
odoo-mcp plugins install codex --force        # refresh after an upgrade
odoo-mcp plugins install codex --symlink      # dev mode
odoo-mcp plugins install claude               # migration helper: see section above
```

Supported agents: `antigravity`, `agy`, `agents`, `claude`, `codex`,
`opencode`, `kimi`, `hermes`.

`hermes` installs into `$HERMES_HOME/skills`, the directory Hermes reads,
and into `~/.hermes/skills` only when `HERMES_HOME` is unset. Hermes Agent
can also install the whole plugin, MCP server included: see the README,
"Agent Plugins clients".

`antigravity` and `agy` install the same full plugin into
`~/.gemini/config/plugins/odoo-mcp`. Earlier releases installed `agy` as
flat skills into `~/.gemini/config/skills`; plugin installs and
uninstalls now purge those legacy copies automatically so Antigravity
never loads the same skill twice.

### `plugins uninstall`

Removes the installed files. For `antigravity`/`agy` the whole plugin
directory is removed (plus any legacy flat copies in
`~/.gemini/config/skills`); for flat agents only the skills bundled with
`odoo-mcp` are removed — other skills sharing the directory are kept.

```bash
odoo-mcp plugins uninstall claude
```

---

## Practical Examples

### Pipe with `jq`

```bash
# Get only company names
odoo-mcp search-read -m res.partner \
  -d "[('is_company','=',True)]" -f "name" \
  | jq '.records[].name'
```

### Export → Import across environments

```bash
# Export from staging
odoo-mcp export-records -m product.template \
  -f "id,name,list_price" -p staging > products.json

# Import to prod
odoo-mcp import-records -m product.template \
  -f "id,name,list_price" \
  -r "$(cat products.json | jq '.records')" \
  -p prod
```

### Script: confirm all draft sale orders

```bash
#!/bin/bash
ORDERS=$(odoo-mcp search-read -m sale.order \
  -d "[('state','=','draft')]" -f "id" -p prod \
  | jq '[.records[].id]')
odoo-mcp execute-kw -m sale.order \
  --method action_confirm --args "[$ORDERS]" -p prod
```
