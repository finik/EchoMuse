"""Catalogue every unreviewed wake sample, then clear the review queue.

Three steps, all skippable with a dry run:

  1. rescore each unreviewed clip offline with microWakeWord, so the whole
     corpus shares one statistic rather than whatever the live scorer happened
     to report at capture time;
  2. label by the agreed rule and copy the clip into the permanent archive;
  3. drop the review-queue copy, but only where the archived copy hashes
     identical - the archive is the corpus and must never lose a recording.

Run from the controller directory, with the controller running or not:
everything here either reads the DB read-only or writes one short transaction.
em_db.set_wake_sample_label is deliberately avoided because it calls db.init(),
which would run migrations against the live database.

    venv/bin/python3 tools/ingest_wake_samples.py            # dry run
    venv/bin/python3 tools/ingest_wake_samples.py --apply
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import em_mww
import em_wake_samples

DB = os.environ.get("DB_PATH", "data/echomuse.db")
REC = Path(DB).resolve().parent / "recordings"
QUEUE = REC / "wake_samples"
ARCHIVE = REC / "wake_samples_archive"
HOP = 160  # 10ms at 16kHz, the hop the live scorer uses

# A clip counts as a wake only where both engines agree; one that neither
# engine puts any weight on is a negative; everything between is for a human.
WAKE_OWW = 0.5
WAKE_MWW = 0.5
NOT_WAKE_MWW = 0.1


def classify(oww: float | None, mww: float) -> str:
    if (oww or 0.0) >= WAKE_OWW and mww >= WAKE_MWW:
        return "wake"
    return "not_wake" if mww < NOT_WAKE_MWW else "uncertain"


def peak_score(scorer, path: Path) -> float:
    """Highest running-window average over the clip - the value the live
    scorer would have compared against probability_cutoff."""
    with wave.open(str(path)) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    scorer.reset()
    peak = 0.0
    for i in range(0, len(pcm) - HOP, HOP):
        peak = max(peak, scorer.feed(pcm[i:i + HOP]))
    return peak


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def score_unreviewed(con) -> tuple[list[dict], int, int]:
    scorer = em_mww.build()
    if scorer is None:
        sys.exit(f"microWakeWord unavailable: {em_mww.available()[1]}")
    rows = con.execute(
        "select id, device_id, audio_file, ts, score, mww_score "
        "from wake_samples where label = 'unreviewed' order by id"
    ).fetchall()
    print(f"[1/3] rescoring {len(rows)} unreviewed clips")

    scored, missing, failed = [], 0, 0
    for n, (sid, dev, name, ts, oww, mww) in enumerate(rows, 1):
        path = QUEUE / (name or "")
        if not name or not path.is_file():
            missing += 1
            continue
        try:
            peak = peak_score(scorer, path)
        except Exception as exc:          # a truncated clip must not stop the run
            failed += 1
            print(f"      {name}: {exc}")
            continue
        scored.append({"id": sid, "device_id": dev, "audio_file": name, "ts": ts,
                       "oww": oww, "mww_live": mww, "mww_offline": round(peak, 6),
                       "label": classify(oww, peak)})
        if n % 250 == 0:
            print(f"      {n}/{len(rows)}", flush=True)
    return scored, missing, failed


def label_and_archive(scored: list[dict], apply: bool) -> None:
    counts: dict[str, int] = {}
    for r in scored:
        counts[r["label"]] = counts.get(r["label"], 0) + 1
    print(f"[2/3] {'labelling' if apply else 'would label'}: {counts}")
    if not apply:
        return

    con = sqlite3.connect(DB, timeout=30)
    archived = failed = 0
    for r in scored:
        con.execute("update wake_samples set label=? where id=? and label='unreviewed'",
                    (r["label"], r["id"]))
        if em_wake_samples.archive(r["device_id"], r["audio_file"], r["label"], r, DB):
            archived += 1
        else:
            failed += 1
            print(f"      archive failed: {r['audio_file']}")
    con.commit()
    con.close()
    print(f"      labelled {len(scored)}, archived {archived}, failures {failed}")


def clean_queue(con, apply: bool) -> None:
    rows = con.execute("select audio_file, label from wake_samples "
                       "where label in ('wake','not_wake','uncertain')").fetchall()
    removable, unverified = [], 0
    for name, label in rows:
        src = QUEUE / (name or "")
        if not name or not src.is_file():
            continue
        dst = ARCHIVE / label / name
        if not dst.is_file() or digest(src) != digest(dst):
            unverified += 1
            continue
        removable.append(src)

    freed = sum(p.stat().st_size for p in removable)
    print(f"[3/3] {len(removable)} queue copies verified against the archive "
          f"({freed / 1e6:.0f} MB), {unverified} unverified and kept")
    if apply:
        for p in removable:
            p.unlink()
        print(f"      removed {len(removable)}")


def tally(con) -> None:
    print("\nCorpus by room")
    data: dict[str, dict[str, int]] = {}
    for room, lab, n in con.execute(
            "select d.label, w.label, count(*) from wake_samples w "
            "join devices d on d.device_id = w.device_id group by 1, 2"):
        data.setdefault(room, {})[lab] = n
    cols = ("wake", "not_wake", "uncertain", "unreviewed")
    print(f"{'':<20}" + "".join(f"{c:>11}" for c in cols) + f"{'total':>8}")
    total = dict.fromkeys(cols, 0)
    for room in sorted(data, key=lambda r: -sum(data[r].values())):
        v = data[room]
        for c in cols:
            total[c] += v.get(c, 0)
        print(f"{room:<20}" + "".join(f"{v.get(c, 0):>11}" for c in cols)
              + f"{sum(v.values()):>8}")
    print(f"{'TOTAL':<20}" + "".join(f"{total[c]:>11}" for c in cols)
          + f"{sum(total.values()):>8}")


def main() -> None:
    apply = "--apply" in sys.argv
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    scored, missing, failed = score_unreviewed(con)
    print(f"      scored {len(scored)}, missing file {missing}, failed {failed}")
    label_and_archive(scored, apply)
    con.close()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    clean_queue(con, apply)
    tally(con)
    con.close()
    if not apply:
        print("\ndry run - pass --apply")


if __name__ == "__main__":
    main()
