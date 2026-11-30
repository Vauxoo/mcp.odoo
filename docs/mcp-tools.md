# MCP Tools Reference

Complete reference for the 14 MCP tools provided by `odoo-mcp-multi`.

!!! tip "When to use this"
    Use the MCP tools when interacting with Odoo via an AI client
    (Antigravity, Claude Desktop, Cursor, VS Code). For CLI access,
    see the [CLI Reference](cli.md).

## Pagination Envelope

`search_read` and `export_records` return a structured envelope instead
of a plain list. This lets agents handle large datasets without losing context:

```json
{
  "records": [{"id": 1, "name": "Alice"}],
  "total": 1500,
  "limit": 100,
  "offset": 0,
  "has_more": true,
  "next_offset": 100
}
```

!!! important
    Always check `has_more`. If `true`, use `next_offset` to fetch the next page.

---

## `list_available_profiles`

Lists all configured Odoo profiles with name, URL, database, and default status.

```python
list_available_profiles()
# -> {"count": 25, "profiles": [{"name": "prod", "url": "...", "database": "...", "is_default": true}, ...]}
```

`count` is the number of profiles, so an agent reports it instead of counting
the list (small models miscount). Over OAuth the list is empty: the host's
profiles belong to the operator.

---

## `search_read`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | *(required)* | Model name (e.g., `res.partner`) |
| `domain` | string | `[]` | Search domain |
| `fields` | string | `""` | Comma-separated field names. Recommended — empty returns all fields and adds an efficiency `hint` |
| `limit` | int | `25` | Max records to return; page larger sets via `next_offset` |
| `offset` | int | `0` | Records to skip (pagination) |
| `order` | string | `""` | Sort order |
| `format` | string | `json` | Output format: `json`, `compact`, `table`, `html`, `csv` |
| `profile` | string | *(default)* | Target profile name |

!!! tip "Token efficiency"
    Results stay in the agent's context for the whole session. Pass explicit `fields`,
    prefer `format='compact'` (~60% smaller) or `csv` for large/summarized reads, and
    keep `limit` small — page with `next_offset` instead of raising it.

```python
search_read(
    model="res.partner",
    domain="[('is_company', '=', True)]",
    fields="name,email",
    limit=10,
    format="table",
    profile="prod"
)
```

---

## `search_count`

Count records matching a domain without fetching data. Returns ~100 bytes
instead of potentially hundreds of KB — use it to size a result set before
a wide `search_read`.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | *(required)* | Model name |
| `domain` | string | `[]` | Search domain |
| `profile` | string | *(default)* | Target profile |

```python
search_count(model="account.move", domain="[('state', '=', 'posted')]")
```

---

## `read_group`

Group records and compute aggregates on the server: one row per group instead
of reading the records and adding them up.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | *(required)* | Model name |
| `groupby` | string | *(empty)* | Comma-separated groupby specs: a field, or `field:granularity` for a date or datetime field, with `day`, `week`, `month`, `quarter` or `year` (`partner_id`, `date:month`). Empty returns one row with the totals |
| `aggregates` | string | `__count` | Comma-separated `field:agg` (`sum`, `avg`, `min`, `max`, `count`, `count_distinct`) and/or `__count`. Only stored fields can be aggregated |
| `domain` | string | `[]` | Search domain |
| `having` | string | *(none)* | Domain over the aggregates, to keep only some groups (`[('amount_total:sum', '>', 1000)]`). Odoo 19+ only |
| `order` | string | *(none)* | Sort over groupby specs or aggregates (`amount_total:sum desc`) |
| `limit` | int | `80` | Maximum number of groups |
| `offset` | int | `0` | Groups to skip |
| `format` | string | `json` | `json`, `compact`, `table`, `html` or `csv` |
| `profile` | string | *(default)* | Target profile |

```python
read_group(model="account.move", groupby="partner_id", aggregates="amount_total:sum,__count",
           domain="[('state', '=', 'posted')]", order="amount_total:sum desc", limit=10)
# -> {"groups": [{"partner_id": [7, "Azure Interior"], "amount_total:sum": 1234.5, "__count": 3}, ...],
#     "count": 10, "limit": 10, "offset": 0, "has_more": true, "next_offset": 10, "format": "json"}
```

Each row carries the groupby specs, each aggregate under its `field:agg` name and
`__count`, on Odoo 17, 18 and 19+ alike: the server's `formatted_read_group` is used
on 19+ and `read_group` before. `__count` is the number of records in the group,
whether asked for or not; the envelope's `count` is the number of groups. Several
aggregates of one field (`amount_total:sum,amount_total:avg`) each keep their own
value, and every aggregate needs its function: `amount_total` alone is refused. The value of a group is the server's own: a date
group is a label on 17/18 (`"2026"`) and a `[start, label]` pair on 19+. Odoo does
not report how many groups exist, so `has_more` is true when the page came back full.

Allowed wherever `search_read` is allowed, and marked read-only.

---

## `write`

| Parameter | Type | Description |
|-----------|------|-------------|
| `model` | string | Model name |
| `ids` | string | Record IDs as JSON array or comma-separated |
| `values` | string | Field values as JSON object |
| `profile` | string | Target profile |

```python
write(model="res.partner", ids="[1, 2]", values='{"phone": "+52 555 1234"}')
```

---

## `unlink`

| Parameter | Type | Description |
|-----------|------|-------------|
| `model` | string | Model name |
| `ids` | string | Record IDs as JSON array or comma-separated |
| `profile` | string | Target profile |

```python
unlink(model="res.partner", ids="[42]")
```

---

## `create`

| Parameter | Type | Description |
|-----------|------|-------------|
| `model` | string | Model name |
| `values` | string | Field values as JSON object |
| `profile` | string | Target profile |

```python
create(model="res.partner", values='{"name": "Alice", "email": "alice@example.com"}')
```

---

## `export_records`

Returns a **pagination envelope** (same structure as `search_read`).
Use `field/id` syntax to export External IDs of relational fields.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | *(required)* | Model name |
| `domain` | string | `[]` | Search domain |
| `fields` | string | `id,name` | Comma-separated fields |
| `limit` | int | `500` | Max records (safety cap) |
| `offset` | int | `0` | Records to skip |
| `profile` | string | *(default)* | Target profile |

```python
export_records(
    model="res.partner",
    domain="[('active', '=', True)]",
    fields="id,name,country_id/id"
)
```

---

## `import_records`

Updates records with matching External IDs; creates new ones otherwise.

| Parameter | Type | Description |
|-----------|------|-------------|
| `model` | string | Model name |
| `fields` | string | Comma-separated field names |
| `rows` | string | JSON array of dicts |
| `profile` | string | Target profile |

```python
import_records(
    model="res.partner",
    fields="id,name,phone",
    rows='[{"id": "base.res_partner_1", "name": "Updated", "phone": "12345"}]'
)
```

---

## `execute_kw`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | *(required)* | Model name |
| `method` | string | *(required)* | Method to execute |
| `args` | string | `[]` | Positional args (JSON array) |
| `kwargs` | string | `{}` | Keyword args (JSON object) |
| `profile` | string | *(default)* | Target profile |

```python
execute_kw(model="sale.order", method="action_confirm", args="[[42]]")
```

---

## `list_models`

```python
list_models(search="partner", profile="prod")
```

---

## `list_fields`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | *(required)* | Model name |
| `attributes` | string | `""` | Comma-separated attributes: `string,type` for compact (~5KB), default returns `string,type,required,help` (~41KB) |
| `profile` | string | *(default)* | Target profile |

```python
# Full metadata (default)
list_fields(model="account.move", profile="prod")

# Compact — only field names and types (~8x smaller)
list_fields(model="account.move", attributes="string,type", profile="prod")
```

---

## `get_version`

```python
get_version(profile="prod")
```

---

## `get_financial_report`

Calculate and format Odoo financial reports (Balance Sheet, P&L, Trial
Balance, ledgers). Validated for Odoo 17.0, 18.0 and 19.0+. See the
`odoo-financial-reports` skill for the full report catalog and options.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `report_id_or_name` | string | *(required)* | Report ID, XML ID, or exact name |
| `date_from` / `date_to` | string | *(none)* | Date range (YYYY-MM-DD) |
| `date_filter` | string | *(none)* | Preset filter (e.g. `this_month`) |
| `format` | string | `json` | json, table, html, or csv |
| `company_ids` | string | *(none)* | Comma-separated company IDs |
| `profile` | string | *(default)* | Target profile |

```python
get_financial_report(report_id_or_name="Balance Sheet", date_filter="this_year", format="table")
```

---

## Domain Syntax

| Natural Language | Domain |
|------------------|--------|
| name contains "John" | `[('name', 'ilike', 'John')]` |
| state is "sale" | `[('state', '=', 'sale')]` |
| amount > 1000 | `[('amount_total', '>', 1000)]` |
| date after 2024-01-01 | `[('create_date', '>=', '2024-01-01')]` |
| Mexico or USA | `['\|', ('country_id.code', '=', 'MX'), ('country_id.code', '=', 'US')]` |

## Error Responses

All tools return JSON. On error, the response contains an `error` key:

```json
{"error": "Profile 'staging' not found."}
```
