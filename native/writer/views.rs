//! Summary views are part of version 1, but their definitions evolved without
//! a schema-version bump. Check on each write and repair them in its transaction.
use super::*;
use std::collections::HashSet;

const NAMES: [&str; 4] = [
    "daily_summary",
    "model_summary",
    "provider_daily_summary",
    "provider_model_summary",
];

fn definitions() -> impl Iterator<Item = (&'static str, &'static str)> {
    include_str!("schema.sql").split(';').filter_map(|sql| {
        let sql = sql.trim();
        let name = sql
            .strip_prefix("CREATE VIEW ")?
            .split_whitespace()
            .next()?;
        NAMES.contains(&name).then_some((name, sql))
    })
}

fn normalized(sql: &str) -> String {
    sql.split_whitespace().collect::<Vec<_>>().join(" ")
}

// The initial version-1 schema used this denominator. Compare the whole
// definition so a custom view with a reserved name is not overwritten.
fn legacy(expected: &str) -> Option<String> {
    let current = normalized(expected);
    let old = current.replace(
        "SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END))",
        "SUM(input_tokens)",
    );
    (old != current).then_some(old)
}

struct Repair {
    name: &'static str,
    sql: &'static str,
    replace: bool,
}

fn pending(c: &Connection) -> DbResult<Vec<Repair>> {
    // SQLite folds identifier case. Respect custom tables and views even if
    // their spelling differs from the names in our schema.
    let mut lookup = c.prepare(
        "SELECT type,sql FROM sqlite_schema WHERE name=?1 COLLATE NOCASE AND type!='trigger'",
    )?;
    let mut changes = Vec::new();
    for (name, sql) in definitions() {
        let object: Option<(String, Option<String>)> = lookup
            .query_row([name], |r| Ok((r.get(0)?, r.get(1)?)))
            .optional()?;
        let replace = match object {
            None => false,
            Some((kind, Some(current)))
                if kind == "view"
                    && current != sql
                    && legacy(sql).is_some_and(|old| normalized(&current) == old) =>
            {
                true
            }
            _ => continue,
        };
        changes.push(Repair { name, sql, replace });
    }
    Ok(changes)
}

pub(super) fn stale(c: &Connection) -> DbResult<bool> {
    Ok(!pending(c)?.is_empty())
}

pub(super) fn repair(c: &Connection) -> DbResult<()> {
    let changes = pending(c)?;
    if changes.is_empty() {
        return Ok(());
    }
    let mut stmt = c.prepare("SELECT name FROM pragma_table_info('sessions')")?;
    let columns: HashSet<String> = stmt
        .query_map([], |r| r.get(0))?
        .collect::<Result<_, _>>()?;
    for name in [
        "date",
        "model",
        "provider",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "cache_write_tokens",
        "total_tokens",
        "cost_usd",
        "cache_write_mode",
    ] {
        if !columns.contains(name) {
            return Err(format!("version 1 store lacks required sessions column {name}").into());
        }
    }
    for change in changes {
        if change.replace {
            c.execute_batch(&format!("DROP VIEW {}", change.name))?;
        }
        c.execute_batch(change.sql)?;
    }
    Ok(())
}
