"""Read an offline SQLite backup of the PDF system. Writes the inventory to stdout."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

TABLES = {
    "jobs": "id task_id job_id line_id status source_pdf_url",
    "article_drafts": "id job_pk wechat_media_id publish_status",
    "distributions": "job_pk platform account lang publish_status wechat_media_id external_id external_url external_node_id",
    "auto_blog_tasks": "id job_pk job_id lang status",
    "blog_notifications": "id job_pk status recipient_key",
}


def read_tables(path, tables):
    # mode=ro also prevents a typo in the backup path from creating an empty database.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        result = {}
        for table, requested in tables.items():
            available = {r["name"] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if not available:
                result[table] = {"available": False}
                continue
            columns = [col for col in requested.split() if col in available]
            rows = [dict(row) for row in db.execute(f'SELECT {",".join(columns)} FROM "{table}"')]
            result[table] = {"available": True, "columns": columns, "count": len(rows), "rows": rows}
        return result


def inventory(main_db, editorial_db=None):
    report = {"legacy": read_tables(main_db, TABLES), "editorial": None,
              "auto_blog_excluded_jobs": os.getenv("AUTO_BLOG_EXCLUDED_JOBS", "免疫客文章-4-3,免疫客文章-4-4")}
    if editorial_db:
        info = read_tables(editorial_db, {"tasks": "id kind job_pk revision status payload",
                                          "heads": "job_pk job_id line revision"})
        for row in info["tasks"].get("rows", []):
            payload = json.loads(row.pop("payload", "{}"))
            row["scheduled_for"] = payload.get("scheduled_for")
            row["targets"] = {name: {k: target[k] for k in ("status", "phase", "media_id", "publish_id",
                                                             "article_id", "url") if k in target}
                              for name, target in payload.get("targets", {}).items()}
        report["editorial"] = info
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-db", type=Path, required=True)
    parser.add_argument("--editorial-db", type=Path)
    args = parser.parse_args()
    print(json.dumps(inventory(args.main_db, args.editorial_db), ensure_ascii=False, indent=2))
