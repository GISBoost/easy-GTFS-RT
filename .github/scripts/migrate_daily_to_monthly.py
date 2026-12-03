"""Move daily `<city>-realized-<date>-phone` releases into monthly `<city>-realized-<YYYY-MM>` ones.

Run by .github/workflows/migrate_daily_to_monthly.yml (env: GH_TOKEN, GH_REPO). Per day, in date
order: download every asset of the daily release, upload the ones the monthly release doesn't
already hold at the same size, write `<city>_meta_<date>.json` from the daily release body, verify
names + sizes, then (real run only) upload the meta file LAST and delete the daily release + tag.

Dry run uploads the data files but neither the meta file nor any deletion: the dashboard expands a
monthly release into days only from its meta files, so a dry-run day is not shown twice, and the
build workflow's idempotency guard still sees the daily tag. Every step is idempotent - a run that
dies mid-day (rate limit, timeout) is finished by the next one.

Only closed months (before the current UTC month) are touched, so this never races the nightly
build uploading into the current month's release.
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

REPO = os.environ["GH_REPO"]
DAILY_RX = re.compile(r"^(?P<city>[a-z0-9_]+)-realized-(?P<date>\d{4}-\d{2}-\d{2})-phone$")
BODY_RX = re.compile(
    r"\((\d+) recording director(?:y|ies) merged, (\d+) observations matched, "
    r"(\d+) segments corrected\)\. Actual recorded coverage: (.+?)\. Static"
)


def gh(*args, check=True):
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        sys.exit(f"gh {' '.join(args[:3])} failed ({p.returncode}):\n{p.stderr}")
    return p


def assets_of(tag):
    """{name: size} of a release, or None if it doesn't exist."""
    p = gh("api", f"repos/{REPO}/releases/tags/{tag}", check=False)
    if p.returncode != 0:
        if "Not Found" in p.stderr or "404" in p.stderr:
            return None
        sys.exit(f"cannot read release {tag}:\n{p.stderr}")
    return {a["name"]: a["size"] for a in json.loads(p.stdout)["assets"]}


def meta_from(release, city, date):
    m = BODY_RX.search(release["body"] or "")
    if not m:
        sys.exit(f"{release['tag_name']}: body doesn't match the expected wording - refusing to guess its stats")
    dirs, matched, corrected, coverage = m.groups()
    return {"city": city, "date": date, "source": "phone", "built_at": release["published_at"],
            "recording_dirs": int(dirs), "observations_matched": int(matched),
            "segments_corrected": int(corrected), "coverage": coverage,
            "migrated_from": release["tag_name"]}


def selftest():
    body = ("Automated build from phone-recorded data (TX-2/TX-3). P50/P85 corrected GTFS from 2026-08-01's "
            "recording (1 recording directory merged, 390212 observations matched, 287241 segments corrected). "
            "Actual recorded coverage: 06:00-06:16, 16:17-22:00. Static GTFS as downloaded ...")
    m = meta_from({"body": body, "published_at": "T", "tag_name": "x-realized-2026-08-01-phone"}, "x", "2026-08-01")
    assert (m["recording_dirs"], m["observations_matched"], m["segments_corrected"], m["coverage"]) == \
        (1, 390212, 287241, "06:00-06:16, 16:17-22:00"), m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="")
    ap.add_argument("--month", default="", help="YYYY-MM; empty = every closed month")
    ap.add_argument("--max-days", type=int, default=40)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    selftest()

    cities = json.loads(pathlib.Path("config/cities.json").read_text(encoding="utf-8"))
    this_month = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
    if a.month and a.month >= this_month:
        sys.exit(f"--month {a.month} is not a closed month (current: {this_month})")

    out = gh("api", "--paginate", f"repos/{REPO}/releases?per_page=100", "--jq", ".[]").stdout
    todo = []
    for line in out.splitlines():
        r = json.loads(line)
        m = DAILY_RX.match(r["tag_name"])
        # lka-*-phone (old bus-network pipeline) is not in cities.json and is skipped here.
        if not m or r["draft"] or m["city"] not in cities or m["date"][:7] >= this_month:
            continue
        if (a.city and m["city"] != a.city) or (a.month and m["date"][:7] != a.month):
            continue
        todo.append((m["city"], m["date"], r))
    todo.sort(key=lambda t: (t[0], t[1]))
    print(f"{len(todo)} daily releases match; processing up to {a.max_days} ({'DRY RUN' if a.dry_run else 'REAL'})")

    monthly = {}
    for city, date, rel in todo[: a.max_days]:
        tag, mtag = rel["tag_name"], f"{city}-realized-{date[:7]}"
        if mtag not in monthly:
            monthly[mtag] = assets_of(mtag)
            if monthly[mtag] is None:
                name = cities[city]["display_name"]
                gh("release", "create", mtag, "--latest=false",
                   "--title", f"{name} — {date[:7]} — realized GTFS (phone, monthly)",
                   "--notes", f"Monthly collection of {name} realized GTFS built from phone-recorded GTFS-RT. "
                   "One set of files per day; filenames carry the data date. Per-day details are in the "
                   "*_meta_<date>.json files. Source: GISBoost/easy-OTP tools/family_a_reconstruction.")
                monthly[mtag] = {}
                print(f"created {mtag}")

        daily = {x["name"]: x["size"] for x in rel["assets"]}
        bad = [n for n in daily if date not in n]
        if bad:
            sys.exit(f"{tag}: asset names without the date would collide in {mtag}: {bad}")
        meta = meta_from(rel, city, date)
        missing = [n for n, s in daily.items() if monthly[mtag].get(n) != s]
        with tempfile.TemporaryDirectory() as tmp:
            if missing:
                gh("release", "download", tag, "--dir", tmp, *sum((["--pattern", n] for n in missing), []))
                gh("release", "upload", mtag, *[f"{tmp}/{n}" for n in missing], "--clobber")
            meta_name = f"{city}_meta_{date}.json"
            pathlib.Path(tmp, meta_name).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            if not a.dry_run:
                gh("release", "upload", mtag, f"{tmp}/{meta_name}", "--clobber")

        monthly[mtag] = assets_of(mtag)
        wrong = [n for n, s in daily.items() if monthly[mtag].get(n) != s]
        if wrong or (not a.dry_run and meta_name not in monthly[mtag]):
            sys.exit(f"{tag}: verification failed, NOT deleting. Mismatched in {mtag}: {wrong or [meta_name]}")
        if a.dry_run:
            print(f"[dry] {tag} -> {mtag}: {len(daily)} files ok ({len(missing)} uploaded), meta {json.dumps(meta)}")
        else:
            gh("release", "delete", tag, "--yes", "--cleanup-tag")
            print(f"{tag} -> {mtag}: {len(daily)} files + meta ok ({len(missing)} uploaded), daily release deleted")
    print(f"left after this run: {max(0, len(todo) - a.max_days)}")


if __name__ == "__main__":
    main()
