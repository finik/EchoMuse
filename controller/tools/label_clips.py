#!/usr/bin/env python3
"""Listen to the unreviewed/uncertain clips and label them by keystroke.

One clip at a time: it plays, you press a key, it writes the label to the DB
and moves the archive copy into the matching directory. Progress is the DB,
so quitting and coming back resumes where you stopped.

  w  wake        — someone said the wake word
  n  not wake    — anything else
  u  unsure      — leave it for later; shown again on the next run
  r  replay
  q  quit

  python3 label_clips.py              # the 'uncertain' pile, loudest mww first
  python3 label_clips.py --device <DEVICE_ID>
  python3 label_clips.py --label unreviewed
"""
import argparse, json, os, shutil, sqlite3, subprocess, sys, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "echomuse.db"
ARCHIVE = HERE / "data" / "recordings" / "wake_samples_archive"
CLIPS = HERE / "data" / "recordings" / "wake_samples"
KEYS = {"w": "wake", "n": "not_wake", "u": "uncertain"}

ap = argparse.ArgumentParser()
ap.add_argument("--label", default="uncertain", help="which pile to work through")
ap.add_argument("--device", help="one device id only")
ap.add_argument("--order", default="mww", choices=("mww", "oww", "time"))
a = ap.parse_args()

conn = sqlite3.connect(DB, timeout=30)
conn.row_factory = sqlite3.Row
q = ("select w.id, w.device_id, d.label dev, w.ts, w.audio_file, w.score, "
     "w.threshold, w.mww_score from wake_samples w join devices d using(device_id) "
     "where w.label = ?")
args = [a.label]
if a.device:
    q += " and w.device_id = ?"; args.append(a.device)
rows = [dict(r) for r in conn.execute(q, args)]

# The offline mww rescore, if it is still around — it sorts far better than
# the live column, which is empty on everything recorded before it existed.
off = {}
for p in (HERE / "mww_offline.json", Path("/private/tmp/claude-501/-Users-finik-work-echomusehack/"
          "dd3f3b33-9bfb-4600-8c26-ff46c778e247/scratchpad/mww_offline.json")):
    if p.exists():
        off = {int(k): v for k, v in json.load(open(p)).items()}; break
for r in rows:
    r["mww"] = off.get(r["id"], r["mww_score"] if r["mww_score"] is not None else -1)
if a.order == "mww":    rows.sort(key=lambda r: -r["mww"])
elif a.order == "oww":  rows.sort(key=lambda r: -r["score"])
else:                   rows.sort(key=lambda r: r["ts"])

if not rows:
    print(f"nothing left labelled '{a.label}'"); sys.exit(0)

def getkey():
    import termios, tty
    fd = sys.stdin.fileno(); old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd); return sys.stdin.read(1).lower()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

def play(path):
    subprocess.run(["afplay", str(path)], check=False)

def move(name, to):
    for ext in (".wav", ".json"):
        src = None
        for d in ARCHIVE.iterdir():
            c = d / (name[:-4] + ext)
            if c.exists(): src = c; break
        if src is None: continue
        dst = ARCHIVE / to / (name[:-4] + ext)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src != dst: shutil.move(str(src), str(dst))

print(f"{len(rows)} clips labelled '{a.label}'.  w=wake  n=not wake  u=unsure  r=replay  q=quit\n")
done = {"wake": 0, "not_wake": 0, "uncertain": 0}
for i, r in enumerate(rows, 1):
    path = CLIPS / r["audio_file"]
    if not path.exists():
        for d in ARCHIVE.iterdir():
            if (d / r["audio_file"]).exists(): path = d / r["audio_file"]; break
    when = datetime.datetime.fromtimestamp(r["ts"]).strftime("%a %d %b %H:%M:%S")
    print(f"[{i}/{len(rows)}] {r['dev']:<12} {when}   oww {r['score']:.3f}  mww {r['mww']:.3f}", flush=True)
    play(path)
    while True:
        k = getkey()
        if k == "r": play(path); continue
        if k == "q":
            conn.commit(); print(f"\nstopped. {done}"); sys.exit(0)
        if k in KEYS: break
    lab = KEYS[k]
    conn.execute("update wake_samples set label=? where id=?", (lab, r["id"]))
    conn.commit()
    move(r["audio_file"], lab)
    done[lab] += 1
    print(f"        -> {lab}\n")
print(f"done. {done}")
